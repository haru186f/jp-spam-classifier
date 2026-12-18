#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
共有用エクスポート: mails.subject / mails.body を消した DB のコピーを作る。

  python export_without_text.py 自分のDB.db --label 大川
  -> export_大川.db ができる（これを Drive の共有フォルダに置く）

・元の DB は一切変更しない（バックアップ API で一時コピーを作ってから加工）
・subject は NULL、body は ''（NOT NULL 制約のため空文字）にする
・VACUUM INTO で書き出すので、削除した本文が空きページに残らない
・重複検出用に、件名+本文の SHA-256 だけを mail_fingerprints テーブルに残す
  （ハッシュから本文は復元できない。不要なら --no-fingerprint）
・提供者名・件数などを export_meta テーブルに記録する
Python 3.8 以上・標準ライブラリのみ。
"""
import argparse
import datetime
import hashlib
import json
import os
import sqlite3
import sys
import tempfile

TOOL_VERSION = "1"

# 件名・本文以外にも元メールの文面が入りうる列（警告表示のみ・削除はしない）
WATCH_COLUMNS = [
    ("processed_mails", "processed_subject"),
    ("processed_mails", "processed_body"),
    ("reviews", "comment"),
    ("source_llm_configs", "prompt_template"),
]


def die(msg):
    print(f"[エラー] {msg}", file=sys.stderr)
    sys.exit(1)


def normalize(s):
    if s is None:
        return ""
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()


def fingerprint(subject, body):
    h = hashlib.sha256()
    h.update(normalize(subject).encode("utf-8"))
    h.update(b"\x00")
    h.update(normalize(body).encode("utf-8"))
    return h.hexdigest()


def table_names(con):
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def columns(con, table):
    return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]


def remove_quietly(path):
    for p in (path, path + "-journal", path + "-wal", path + "-shm"):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def main():
    ap = argparse.ArgumentParser(
        description="mails の件名(subject)と本文(body)を除いた共有用 DB を作成します。")
    ap.add_argument("src", help="自分の DB ファイル")
    ap.add_argument("-o", "--output", help="出力ファイル（省略時: export_<label>.db）")
    ap.add_argument("--label", help="提供者名（例: 大川）。省略時は元ファイル名")
    ap.add_argument("--no-fingerprint", action="store_true",
                    help="重複検出用ハッシュ（mail_fingerprints）を作らない")
    args = ap.parse_args()

    src = os.path.abspath(args.src)
    if not os.path.isfile(src):
        die(f"ファイルが見つかりません: {src}")
    label = args.label or os.path.splitext(os.path.basename(src))[0]
    out = os.path.abspath(args.output or f"export_{label}.db")
    if out == src:
        die("出力先が元ファイルと同じです")
    if os.path.exists(out):
        die(f"出力先が既に存在します（上書きしません）: {out}")

    out_dir = os.path.dirname(out)
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".export_tmp_", suffix=".db", dir=out_dir)
    os.close(fd)

    try:
        # 1) 元 DB を一時ファイルへ丸ごとコピー（元 DB には書き込まない）
        s = sqlite3.connect(src)
        t = sqlite3.connect(tmp)
        s.backup(t)
        s.close()

        tables = table_names(t)
        if "mails" not in tables:
            die("mails テーブルがありません。対象の DB か確認してください")
        mcols = columns(t, "mails")
        for c in ("mail_id", "subject", "body"):
            if c not in mcols:
                die(f"mails.{c} 列がありません")
        if "export_meta" in tables:
            die("この DB は既にエクスポート済みのファイルです")

        t.execute("PRAGMA secure_delete = ON")
        t.execute("PRAGMA foreign_keys = OFF")  # 加工中に CASCADE 等が走らないように

        # 2) 重複検出用ハッシュ
        use_fp = not args.no_fingerprint
        if use_fp:
            t.execute("""CREATE TABLE mail_fingerprints (
                mail_id      INTEGER PRIMARY KEY REFERENCES mails (mail_id) ON DELETE CASCADE,
                fingerprint  TEXT    NOT NULL)""")
            rows = t.execute("SELECT mail_id, subject, body FROM mails").fetchall()
            t.executemany("INSERT INTO mail_fingerprints VALUES (?, ?)",
                          [(mid, fingerprint(sub, body)) for mid, sub, body in rows])

        # 3) 件名・本文を消す
        t.execute("UPDATE mails SET subject = NULL, body = ''")

        # 4) メタ情報
        counts = {tb: t.execute(f'SELECT COUNT(*) FROM "{tb}"').fetchone()[0]
                  for tb in sorted(table_names(t))}
        meta = {
            "label": label,
            "source_file": os.path.basename(src),
            "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "fingerprint": "sha256(subject\\0body)" if use_fp else "none",
            "row_counts": json.dumps(counts, ensure_ascii=False),
            "tool_version": TOOL_VERSION,
            "sqlite_version": sqlite3.sqlite_version,
        }
        t.execute("CREATE TABLE export_meta (key TEXT PRIMARY KEY, value TEXT)")
        t.executemany("INSERT INTO export_meta VALUES (?, ?)", meta.items())
        t.commit()

        fk_errors = t.execute("PRAGMA foreign_key_check").fetchall()

        # 5) 生きているデータだけを新ファイルへ書き出す（消した本文は残らない）
        try:
            t.execute("VACUUM INTO ?", (out,))
            t.close()
        except sqlite3.OperationalError:
            # 古い SQLite (<3.27) 向け: 一時ファイル自体を VACUUM して改名
            t.execute("VACUUM")
            t.close()
            os.replace(tmp, out)
    finally:
        remove_quietly(tmp)

    # 6) 検証
    v = sqlite3.connect(out)
    v.execute("PRAGMA journal_mode = DELETE")  # 1 ファイルで完結させる（Drive 同期向け）
    left = v.execute(
        "SELECT COUNT(*) FROM mails WHERE subject IS NOT NULL OR body <> ''").fetchone()[0]
    ok = v.execute("PRAGMA integrity_check").fetchone()[0]
    v.close()
    if left != 0 or ok != "ok":
        remove_quietly(out)
        die(f"検証に失敗しました（残存 {left} 件 / integrity: {ok}）。出力を削除しました")

    print(f"作成しました: {out}")
    print(f"  提供者ラベル: {label}")
    for tb in ("mails", "processed_mails", "reviews", "ml_features",
               "source_llm_configs", "augmentation_results"):
        if tb in counts:
            print(f"  {tb:22s} {counts[tb]:>7d} 件")
    if fk_errors:
        print(f"[警告] 元 DB に外部キー違反が {len(fk_errors)} 件あります。"
              f"統合時にエラーになるため、元 DB で PRAGMA foreign_key_check を確認してください。")
        for r in fk_errors[:10]:
            print(f"    {r}")
    print("[注意] 次の列はそのまま残っています。未加工の個人情報が残っていないか確認してください: "
          + ", ".join(f"{a}.{b}" for a, b in WATCH_COLUMNS))


if __name__ == "__main__":
    main()
