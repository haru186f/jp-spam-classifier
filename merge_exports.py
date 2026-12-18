#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
エクスポート済み DB（export_without_text.py で作ったもの）を 1 つに統合する。

  python merge_exports.py Drive上のフォルダ -o merged.db
  python merge_exports.py export_6_大川晴矢.db export_2_近藤梓.db -o merged.db
  python merge_exports.py Drive上のフォルダ -o merged.db --random "*大川*.db" --not-random "*近藤*.db"

・統合先の mails に is_random 列（ランダムに取得したメール=1、それ以外=0）を追加する
  入力 DB ごとにランダムに取得したものかを統合の前に尋ねる（--random / --not-random で指定したものは尋ねない）
  重複で 1 件にまとめたメールは、残した方の値になる（値が違えば画面に出す）

・mail_id / processed_id などの連番は衝突するので、統合先で振り直す
  （外部キー・processed_mails の親子関係もすべて付け替える）
・マスタ（workers, companies, mail_sources など）は名前で突き合わせて 1 つにまとめる
  固定 ID のマスタは、名前が同じなら既存 ID を使い、無ければ元の ID のまま追加する
・統合先のテーブル・列・制約・インデックスは元の DB と同じ（統合用のテーブルは追加しない）
  ただし mails の is_random 列だけは統合先で追加する
・件名がハッシュ値になっていない DB・本文が残っている DB（未エクスポート）は受け付けない
・mails の UNIQUE(subject, from_address)（件名はハッシュ値）に引っかかるメールは重複として 1 件だけ残す
  残すのは ① 確認済み（reviews.review_status が ok / ng / 保留）の方
          ② 同じなら mails.extracted_at が古い方
          ③ それも同じなら先に統合された方
  残さなかった方の processed_mails・ml_features・reviews は取り込まない（置き換えた場合は削除する）
  両方確認済みで確認状況が違うときは画面に警告を出す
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

# 統合先の mails にだけ追加する列: ランダムに取得したメール=1、それ以外=0
RANDOM_COL = "is_random"
ADD_RANDOM_COL_SQL = (f"ALTER TABLE mails ADD COLUMN {RANDOM_COL} INTEGER NOT NULL DEFAULT 0 "
                      f"CHECK ({RANDOM_COL} IN (0, 1))")  # ランダムに取得したメール=1，それ以外=0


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


HASHED_CHECK_SQL = """
    SELECT COUNT(*) FROM mails
    WHERE body <> '' OR (subject IS NOT NULL AND (length(subject) <> 64 OR subject GLOB '*[^0-9a-f]*'))"""

# そのメール（または、その加工済みメール）に付いた確認済みレビューの確認状況
REVIEW_STATUS_SQL = """
    SELECT DISTINCT review_status FROM reviews
    WHERE review_status IN ('ok', 'ng', '保留')
      AND (mail_id = :m
           OR processed_id IN (SELECT processed_id FROM processed_mails WHERE mail_id = :m))"""


class Dedup:
    """重複したメールの扱いを記録する（ファイルごとに skip_* を作り直す）"""

    def __init__(self):
        self.provider = {}        # 統合先 mail_id -> 提供者名
        self.skip_mails = set()   # 取り込まなかったメールの元 mail_id
        self.skip_processed = set()
        self.kept = 0             # 既存のメールを残した件数
        self.replaced = 0         # こちらのメールに置き換えた件数
        self.aug_skipped = 0
        self.random_diff = 0      # 重複したメールで is_random が異なった件数

    def reset(self):
        self.skip_mails, self.skip_processed = set(), set()
        self.kept = self.replaced = self.aug_skipped = self.random_diff = 0


def statuses(con, mail_id):
    return {r[0] for r in con.execute(REVIEW_STATUS_SQL, {"m": mail_id})}


def rank(st, extracted_at):
    """小さいほど優先: ① 確認済み ② 抽出日時が古い"""
    return (0 if st else 1, extracted_at if extracted_at else "9999")


def merge_mails(out, src, fks, idmap, label, use_cols, dd, is_random):
    count = 0
    for row in src_rows(src, "mails", use_cols, "mail_id"):
        old = row.pop("mail_id")
        map_fks(row, fks, idmap, "mails", label)
        row[RANDOM_COL] = is_random
        hit = None
        if row.get("subject") is not None and row.get("from_address") is not None:
            hit = out.execute(f"SELECT mail_id, extracted_at, {RANDOM_COL} FROM mails "
                              f"WHERE subject = ? AND from_address = ?",
                              (row["subject"], row["from_address"])).fetchone()
        if hit is None:
            new = insert(out, "mails", row)
            idmap["mails"][old] = new
            dd.provider[new] = label
            count += 1
            continue

        ex_id, ex_at, ex_random = hit
        if ex_random != is_random:
            dd.random_diff += 1
        new_st, ex_st = statuses(src, old), statuses(out, ex_id)
        ex_label = dd.provider.get(ex_id, "?")
        replace = rank(new_st, row.get("extracted_at")) < rank(ex_st, ex_at)  # 同点なら先に統合された方
        if new_st and ex_st and new_st != ex_st:
            winner = label if replace else ex_label
            print(f"  [要確認] 同じメール（統合後 mail_id={ex_id}）で確認状況が異なります: "
                 f"{ex_label}={'/'.join(sorted(ex_st))}、{label}={'/'.join(sorted(new_st))}"
                 f"（{winner} の方を残しました）")
        idmap["mails"][old] = ex_id
        if replace:
            # 既存メールの mail_id はそのまま使い、中身と付随データをこちらのものに入れ替える
            out.execute("DELETE FROM reviews WHERE mail_id = ?", (ex_id,))
            out.execute("DELETE FROM processed_mails WHERE mail_id = ?", (ex_id,))  # ml_features・reviews は CASCADE
            cols = list(row.keys())
            out.execute(f"UPDATE mails SET {', '.join(q(c) + ' = ?' for c in cols)} WHERE mail_id = ?",
                        [row[c] for c in cols] + [ex_id])
            dd.provider[ex_id] = label
            dd.replaced += 1
        else:
            dd.skip_mails.add(old)
            dd.kept += 1
    return count


def merge_data(out, src, table, pk, fks, idmap, label, use_cols, dd):
    count = 0
    parents = []
    for row in src_rows(src, table, use_cols, pk):
        old = row.pop(pk)
        # 重複で取り込まなかったメールの付随データは取り込まない
        if table == "processed_mails" and row.get("mail_id") in dd.skip_mails:
            dd.skip_processed.add(old)
            continue
        if table == "ml_features" and row.get("processed_id") in dd.skip_processed:
            continue
        if table == "reviews" and (row.get("mail_id") in dd.skip_mails
                                   or row.get("processed_id") in dd.skip_processed):
            continue
        skip = ()
        if table == "processed_mails":
            skip = ("parent_processed_id",)
            old_parent = row.get("parent_processed_id")
            row["parent_processed_id"] = None
        map_fks(row, fks, idmap, table, label, skip=skip)
        if table == "augmentation_results" and out.execute(
                "SELECT 1 FROM augmentation_results WHERE augmented_mail_id = ?",
                (row["augmented_mail_id"],)).fetchone():
            dd.aug_skipped += 1  # 生成メールが重複して既存のものにまとめられた
            continue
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


def yes_no(prompt):
    while True:
        try:
            ans = input(prompt).strip().lower()
        except EOFError:
            raise MergeError("ランダムに取得したかの入力が途中で終わりました")
        if ans in ("y", "yes", "はい", "1"):
            return 1
        if ans in ("n", "no", "いいえ", "0"):
            return 0
        print("  y（ランダム）か n（ランダムでない）で答えてください")


def ask_random(files, output, random_args, not_random_args):
    """入力 DB ごとに、ランダムに取得したものか（1/0）を決める"""
    random_set = set(expand_inputs(random_args, output))
    not_random_set = set(expand_inputs(not_random_args, output))
    both = random_set & not_random_set
    if both:
        raise MergeError("--random と --not-random の両方に指定されています: "
                         + ", ".join(os.path.basename(f) for f in sorted(both)))
    unknown = (random_set | not_random_set) - set(files)
    if unknown:
        raise MergeError("--random / --not-random に、統合する DB に含まれないファイルがあります: "
                         + ", ".join(sorted(unknown)))
    flags = {}
    todo = []
    for f in files:
        if f in random_set:
            flags[f] = 1
        elif f in not_random_set:
            flags[f] = 0
        else:
            todo.append(f)
    if todo:
        if not sys.stdin.isatty():
            raise MergeError("ランダムに取得したかが決まっていない DB があります（--random / --not-random で指定してください）: "
                             + ", ".join(os.path.basename(f) for f in todo))
        print("各 DB のメールをランダムに取得したか答えてください（y: ランダム / n: ランダムでない）")
        for f in todo:
            flags[f] = yes_no(f"  {os.path.basename(f)} はランダムに取得したものですか？ [y/n]: ")
    print("\n統合する DB:")
    for f in files:
        print(f"  {'ランダム    ' if flags[f] else 'ランダムでない'}  {os.path.basename(f)}")
    print()
    return flags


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
    ap.add_argument("--random", action="append", default=[], metavar="DB",
                    help="ランダムに取得した DB（ファイル・フォルダ・ワイルドカード。何度でも指定可）")
    ap.add_argument("--not-random", action="append", default=[], metavar="DB",
                    help="ランダムに取得していない DB（同上）")
    args = ap.parse_args()

    output = os.path.abspath(args.output)
    if os.path.exists(output) and not args.force:
        print(f"[エラー] 統合先が既に存在します: {output}（作り直すなら --force）", file=sys.stderr)
        sys.exit(1)
    files = expand_inputs(args.inputs, output)
    if not files:
        print("[エラー] 入力 DB が見つかりません", file=sys.stderr)
        sys.exit(1)
    try:
        random_flags = ask_random(files, output, args.random, args.not_random)
    except MergeError as e:
        print(f"[エラー] {e}", file=sys.stderr)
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
        dd = Dedup()
        total_kept = total_replaced = 0

        for path in files:
            name = os.path.basename(path)
            print(f"■ {name}")
            src = sqlite3.connect(pathlib.Path(path).as_uri() + "?mode=ro", uri=True)
            tables = table_names(src)
            if "mails" not in tables:
                raise MergeError(f"{name}: mails テーブルがありません")
            left = src.execute(HASHED_CHECK_SQL).fetchone()[0]
            if left:
                raise MergeError(f"{name}: 件名がハッシュ値になっていない、または本文が残っているメールが "
                                 f"{left} 件あります。最新の export_without_text.py でエクスポートしてください")
            digest = sha256_file(path)
            if digest in seen_hash:
                warn(f"{seen_hash[digest]} と同一ファイルのためスキップします")
                src.close()
                continue
            seen_hash[digest] = name
            meta = dict(src.execute("SELECT key, value FROM export_meta")) if "export_meta" in tables else {}
            label = meta.get("worker_name") or meta.get("label") or os.path.splitext(name)[0]
            if meta.get("subject") != "sha256":
                raise MergeError(f"{name}: 件名をハッシュ値にしていない古い形式のエクスポートです。"
                                 f"git pull してから export_without_text.py でエクスポートし直してください")
            if "worker_name" not in meta:
                warn("提供者（作業者）の情報がありません。最新の export_without_text.py で作り直してください")

            if later is None:
                later = create_output(out, src)
                base_sig = {t: col_signature(out, t) for t in table_names(out)}  # is_random を足す前の定義
                if RANDOM_COL in columns(out, "mails"):
                    raise MergeError(f"{name}: mails に既に {RANDOM_COL} 列があります。"
                                     f"統合済みの DB は入力にできません")
                out.execute(ADD_RANDOM_COL_SQL)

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
            dd.reset()
            for table, pk, fks in DATA:
                cols = use_cols(table)
                if cols is None:
                    counts[table] = 0
                elif table == "mails":
                    cols = [c for c in cols if c != RANDOM_COL]
                    counts[table] = merge_mails(out, src, fks, idmap, label, cols, dd, random_flags[path])
                else:
                    counts[table] = merge_data(out, src, table, pk, fks, idmap, label, cols, dd)

            if "worker_name" in meta:
                if label in providers:
                    warn(f"作業者「{label}」のファイルが複数あります（{providers[label]} と {name}）。"
                         f"古いファイルが残っていないか確認してください")
                providers.setdefault(label, name)
            out.execute("COMMIT")
            src.close()
            summary.append((label, name, counts))
            print(f"  提供者: {label}")
            print(f"  ランダムに取得: {'はい' if random_flags[path] else 'いいえ'}")
            print(f"  メール {counts['mails']} 件 / 加工済み {counts['processed_mails']} 件 / "
                  f"確認履歴 {counts['reviews']} 件 を追加")
            if dd.kept or dd.replaced:
                print(f"  重複 {dd.kept + dd.replaced} 件: 統合済みのメールを残した {dd.kept} 件 / "
                      f"このファイルのメールに置き換えた {dd.replaced} 件")
            if dd.random_diff:
                print(f"  [要確認] 重複したメールのうち {dd.random_diff} 件は、ランダムに取得したかが統合済みのメールと異なります"
                      f"（残した方の値を採用）")
            if dd.aug_skipped:
                print(f"  水増しの対応（augmentation_results）{dd.aug_skipped} 件は、生成メールが重複したため取り込みませんでした")
            total_kept += dd.kept
            total_replaced += dd.replaced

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
        n_random = out.execute(f"SELECT COUNT(*) FROM mails WHERE {RANDOM_COL} = 1").fetchone()[0]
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
    print(f"  {len(summary)} ファイル / メール合計 {remaining} 件"
          f"（ランダムに取得 {n_random} 件 / それ以外 {remaining - n_random} 件）")
    if total_kept or total_replaced:
        print(f"  重複で 1 件にまとめたメール: {total_kept + total_replaced} 件")


if __name__ == "__main__":
    main()
