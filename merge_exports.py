#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
エクスポート済み DB（export_without_text.py で作ったもの）を 1 つに統合する。

  python merge_exports.py Drive上のフォルダ -o merged.db
  python merge_exports.py export_6_大川晴矢.db export_2_近藤梓.db -o merged.db

・mail_id / processed_id などの連番は衝突するので、統合先で振り直す
  （外部キー・processed_mails の親子関係もすべて付け替える）
・マスタ（workers, companies, mail_sources など）は名前で突き合わせて 1 つにまとめる
  固定 ID のマスタは、名前が同じなら既存 ID を使い、無ければ元の ID のまま追加する
・統合先のテーブル・列・制約・インデックスは元の DB と同じ（統合用のテーブルは追加しない）
・件名・本文が残っている DB（未エクスポート）は受け付けない
・統合は毎回まっさらな出力を作り直す方式。途中で失敗したら出力は作られない
Python 3.8 以上・標準ライブラリのみ。
"""
import argparse
import glob
import hashlib
import os
import pathlib
import sqlite3
import sys
import tempfile

# 名前で突き合わせるマスタ: (テーブル, 主キー, 自然キー, {列: 参照先テーブル})
MASTERS = [
    ("workers", "worker_id", "worker_name", {}),
    ("source_genres", "source_genre_id", "source_genre_name", {}),
    ("requirement_genres", "requirement_genre_id", "requirement_genre_name", {}),
    ("entity_labels", "entity_label_id", "entity_label", {}),
    ("process_stages", "stage_id", "stage_name", {}),
    ("check_items", "check_item_id", "check_item_name", {}),
    ("error_types", "error_type_id", "error_type_name", {}),
    ("companies", "company_id", "company_name", {"source_genre_id": "source_genres"}),
    ("mail_sources", "mail_source_id", "mail_source_name", {}),
]

# ID を振り直して追加するデータ: (テーブル, 主キー, {列: 参照先テーブル})  ※この順で処理
DATA = [
    ("mails", "mail_id", {
        "source_genre_id": "source_genres",
        "requirement_genre_id": "requirement_genres",
        "mail_source_id": "mail_sources",
        "extracted_by": "workers"}),
    ("source_llm_configs", "augmentation_id", {"base_mail_id": "mails"}),
    ("augmentation_results", "augmentation_result_id", {
        "augmentation_id": "source_llm_configs",
        "augmented_mail_id": "mails"}),
    ("processed_mails", "processed_id", {
        "mail_id": "mails",
        "parent_processed_id": "processed_mails",   # 自己参照（2 段階で処理）
        "stage_id": "process_stages",
        "processed_by": "workers"}),
    ("ml_features", "ml_features_id", {
        "processed_id": "processed_mails",
        "created_by": "workers"}),
    ("reviews", "review_id", {
        "mail_id": "mails",
        "processed_id": "processed_mails",
        "check_item_id": "check_items",
        "error_type_id": "error_types",
        "reviewed_by": "workers"}),
]

SPECIAL = {"ginza_labels", "source_mailboxes"}
EXPORT_ONLY = {"export_meta", "mail_fingerprints"}  # エクスポートファイルにだけある表（統合先には作らない）
KNOWN = {t for t, *_ in MASTERS} | {t for t, *_ in DATA} | SPECIAL | EXPORT_ONLY


class MergeError(Exception):
    pass


def warn(msg):
    print(f"  [警告] {msg}")


def q(name):
    return '"' + name.replace('"', '""') + '"'


def table_names(con):
    return {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def columns(con, table):
    return [r[1] for r in con.execute(f"PRAGMA table_info({q(table)})")]


def col_signature(con, table):
    return [(r[1], (r[2] or "").upper(), r[3], r[5]) for r in con.execute(f"PRAGMA table_info({q(table)})")]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def expand_inputs(items, output):
    files = []
    for it in items:
        if os.path.isdir(it):
            files += sorted(glob.glob(os.path.join(it, "*.db")))
        else:
            hits = sorted(glob.glob(it))  # Windows ではシェルがワイルドカードを展開しないため
            files += hits if hits else [it]
    seen, result = set(), []
    for f in files:
        a = os.path.abspath(f)
        if a == os.path.abspath(output) or a in seen:
            continue
        seen.add(a)
        result.append(a)
    return result


def insert(out, table, row):
    cols = list(row.keys())
    sql = (f"INSERT INTO {q(table)} ({', '.join(q(c) for c in cols)}) "
           f"VALUES ({', '.join('?' for _ in cols)})")
    return out.execute(sql, [row[c] for c in cols]).lastrowid


def map_fks(row, fks, idmap, table, label, skip=()):
    for col, ref in fks.items():
        if col in skip or col not in row or row[col] is None:
            continue
        new = idmap[ref].get(row[col])
        if new is None:
            raise MergeError(
                f"{label}: {table}.{col} = {row[col]} の参照先（{ref}）が元 DB にありません。"
                f"元 DB で PRAGMA foreign_key_check を確認してください")
        row[col] = new


def src_rows(src, table, cols, order):
    sql = f"SELECT {', '.join(q(c) for c in cols)} FROM {q(table)} ORDER BY {q(order)}"
    for r in src.execute(sql):
        yield dict(zip(cols, r))


def merge_master(out, src, table, pk, nk, fks, idmap, label, use_cols):
    for row in src_rows(src, table, use_cols, pk):
        old = row[pk]
        map_fks(row, fks, idmap, table, label)
        hit = out.execute(f"SELECT * FROM {q(table)} WHERE {q(nk)} = ?", (row[nk],)).fetchone()
        if hit:
            existing = dict(zip(columns(out, table), hit))
            idmap[table][old] = existing[pk]
            diffs = [c for c in use_cols if c not in (pk, nk) and existing.get(c) != row[c]]
            if diffs:
                warn(f"{table}「{row[nk]}」の {', '.join(diffs)} が他の DB と異なります（先に統合した値を採用）")
            continue
        if out.execute(f"SELECT 1 FROM {q(table)} WHERE {q(pk)} = ?", (old,)).fetchone():
            del row[pk]  # ID が別の名前で使用済み → 新しい ID を振る
            new = insert(out, table, row)
            warn(f"{table}「{row[nk]}」は ID {old} が使用済みのため ID {new} で追加しました")
        else:
            new = insert(out, table, row)
        idmap[table][old] = new


def merge_ginza(out, src, idmap, label, use_cols):
    for row in src_rows(src, "ginza_labels", use_cols, "ginza_label"):
        map_fks(row, {"entity_label_id": "entity_labels"}, idmap, "ginza_labels", label)
        hit = out.execute("SELECT entity_label_id FROM ginza_labels WHERE ginza_label = ?",
                          (row["ginza_label"],)).fetchone()
        if hit:
            if hit[0] != row["entity_label_id"]:
                warn(f"ginza_labels「{row['ginza_label']}」の対応先が他の DB と異なります（先の値を採用）")
        else:
            insert(out, "ginza_labels", row)


def merge_mailboxes(out, src, idmap, label, use_cols):
    fks = {"mail_source_id": "mail_sources", "owner_worker_id": "workers"}
    for row in src_rows(src, "source_mailboxes", use_cols, "mail_source_id"):
        map_fks(row, fks, idmap, "source_mailboxes", label)
        hit = out.execute("SELECT email_address FROM source_mailboxes WHERE mail_source_id = ?",
                          (row["mail_source_id"],)).fetchone()
        if hit:
            if hit[0] != row["email_address"]:
                warn(f"source_mailboxes: mail_source_id={row['mail_source_id']} のアドレスが他の DB と異なります（先の値を採用）")
            continue
        if out.execute("SELECT 1 FROM source_mailboxes WHERE email_address = ?",
                       (row["email_address"],)).fetchone():
            warn(f"source_mailboxes: {row['email_address']} は別の抽出元に登録済みのため追加しません")
            continue
        insert(out, "source_mailboxes", row)


def merge_data(out, src, table, pk, fks, idmap, label, use_cols):
    count = 0
    parents = []
    for row in src_rows(src, table, use_cols, pk):
        old = row.pop(pk)
        skip = ()
        if table == "processed_mails":
            skip = ("parent_processed_id",)
            old_parent = row.get("parent_processed_id")
            row["parent_processed_id"] = None
        map_fks(row, fks, idmap, table, label, skip=skip)
        new = insert(out, table, row)
        idmap[table][old] = new
        count += 1
        if table == "processed_mails" and old_parent is not None:
            parents.append((new, old_parent))
    for new, old_parent in parents:  # 親子関係を張り直す
        np = idmap["processed_mails"].get(old_parent)
        if np is None:
            raise MergeError(f"{label}: processed_mails の親 ID {old_parent} が元 DB にありません")
        out.execute("UPDATE processed_mails SET parent_processed_id = ? WHERE processed_id = ?", (np, new))
    return count


def create_output(out, first):
    objs = first.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY rowid").fetchall()
    later = []
    for typ, name, sql in objs:
        if typ == "table":
            if name in EXPORT_ONLY:
                continue
            out.execute(sql)
        else:
            later.append((typ, name, sql))
    out.execute(f"PRAGMA user_version = {int(first.execute('PRAGMA user_version').fetchone()[0])}")
    return later


def main():
    ap = argparse.ArgumentParser(description="エクスポート済み DB を 1 つに統合します。")
    ap.add_argument("inputs", nargs="+", help="エクスポート済み DB ファイル、またはそれらが入ったフォルダ")
    ap.add_argument("-o", "--output", required=True, help="統合先 DB ファイル")
    ap.add_argument("--force", action="store_true", help="統合先が既にあれば作り直す")
    args = ap.parse_args()

    output = os.path.abspath(args.output)
    if os.path.exists(output) and not args.force:
        print(f"[エラー] 統合先が既に存在します: {output}（作り直すなら --force）", file=sys.stderr)
        sys.exit(1)
    files = expand_inputs(args.inputs, output)
    if not files:
        print("[エラー] 入力 DB が見つかりません", file=sys.stderr)
        sys.exit(1)

    out_dir = os.path.dirname(output)
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".merge_tmp_", suffix=".db", dir=out_dir)
    os.close(fd)
    os.remove(tmp)

    try:
        out = sqlite3.connect(tmp, isolation_level=None)
        out.execute("PRAGMA foreign_keys = ON")
        later = None
        base_sig = None
        seen_hash = {}
        providers = {}
        summary = []

        for path in files:
            name = os.path.basename(path)
            print(f"■ {name}")
            src = sqlite3.connect(pathlib.Path(path).as_uri() + "?mode=ro", uri=True)
            tables = table_names(src)
            if "mails" not in tables:
                raise MergeError(f"{name}: mails テーブルがありません")
            left = src.execute(
                "SELECT COUNT(*) FROM mails WHERE subject IS NOT NULL OR body <> ''").fetchone()[0]
            if left:
                raise MergeError(f"{name}: 件名・本文が残っているメールが {left} 件あります。"
                                 f"先に export_without_text.py でエクスポートしてください")
            digest = sha256_file(path)
            if digest in seen_hash:
                warn(f"{seen_hash[digest]} と同一ファイルのためスキップします")
                src.close()
                continue
            seen_hash[digest] = name
            meta = dict(src.execute("SELECT key, value FROM export_meta")) if "export_meta" in tables else {}
            label = meta.get("worker_name") or meta.get("label") or os.path.splitext(name)[0]
            if "worker_name" not in meta:
                warn("提供者（作業者）の情報がありません。最新の export_without_text.py で作り直してください")

            if later is None:
                later = create_output(out, src)
                base_sig = {t: col_signature(out, t) for t in table_names(out)}

            extra = tables - KNOWN
            if extra:
                warn(f"統合対象外のテーブルがあります（無視）: {', '.join(sorted(extra))}")

            def use_cols(table):
                if table not in tables:
                    return None
                sc, oc = columns(src, table), columns(out, table)
                if col_signature(src, table) != base_sig.get(table):
                    diff = sorted(set(sc) ^ set(oc))
                    warn(f"{table} の列定義が 1 つ目の DB と異なります" + (f"（差: {', '.join(diff)}）" if diff else ""))
                return [c for c in sc if c in oc]

            out.execute("BEGIN")
            idmap = {t: {} for t in [m[0] for m in MASTERS] + [d[0] for d in DATA]}
            for table, pk, nk, fks in MASTERS:
                cols = use_cols(table)
                if cols is not None:
                    merge_master(out, src, table, pk, nk, fks, idmap, label, cols)
            if use_cols("ginza_labels") is not None:
                merge_ginza(out, src, idmap, label, use_cols("ginza_labels"))
            if use_cols("source_mailboxes") is not None:
                merge_mailboxes(out, src, idmap, label, use_cols("source_mailboxes"))

            counts = {}
            for table, pk, fks in DATA:
                cols = use_cols(table)
                counts[table] = 0 if cols is None else merge_data(
                    out, src, table, pk, fks, idmap, label, cols)

            if "worker_name" in meta:
                if label in providers:
                    warn(f"作業者「{label}」のファイルが複数あります（{providers[label]} と {name}）。"
                         f"古いファイルが残っていないか確認してください")
                providers.setdefault(label, name)
            out.execute("COMMIT")
            src.close()
            summary.append((label, name, counts))
            print(f"  提供者: {label}")
            print(f"  メール {counts['mails']} 件 / 加工済み {counts['processed_mails']} 件 / "
                  f"確認履歴 {counts['reviews']} 件 を追加")

        if later is None:
            raise MergeError("統合できる DB がありませんでした")

        for typ, name, sql in later:  # インデックス・ビュー・トリガーは最後に作る
            out.execute(sql)

        fk = out.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            raise MergeError(f"統合後に外部キー違反が {len(fk)} 件あります: {fk[:5]}")
        ok = out.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise MergeError(f"integrity_check: {ok}")

        remaining = out.execute("SELECT COUNT(*) FROM mails").fetchone()[0]
        out.execute("PRAGMA journal_mode = DELETE")
        out.close()
        os.replace(tmp, output)
    except (MergeError, sqlite3.Error) as e:
        try:
            out.close()
        except Exception:
            pass
        for p in (tmp, tmp + "-journal"):
            if os.path.exists(p):
                os.remove(p)
        print(f"[エラー] {e}\n統合を中止しました（出力は作成していません）", file=sys.stderr)
        sys.exit(1)

    print(f"\n統合しました: {output}")
    print(f"  {len(summary)} ファイル / メール合計 {remaining} 件")


if __name__ == "__main__":
    main()
