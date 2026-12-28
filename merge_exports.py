#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
エクスポート済み DB（export_without_text.py で作ったもの）を 1 つの統合 DB にまとめる。

  python merge_exports.py db/exports/non_random -o db/merged.db   # 最初: 非ランダム取得分
  python merge_exports.py db/exports/random -o db/merged.db       # その後: ランダム取得分を追加

・統合先が無ければ新しく作り、あれば追加する（--force を付けると最初から作り直す）
・最初に 1 回だけ、今回新しく追加するメールがランダム取得か非ランダム取得かを尋ねる
  （--is-random 0 / 1 で指定すれば尋ねない）
・統合先の mails に is_random 列（ランダム取得=1、非ランダム取得=0）を持たせる
  新しく追加するメール（INSERT）は、良性・迷惑とも最初に選んだ値にする
  統合先に既にあるメール（UPDATE）の is_random は変えない
  is_random 列が無い統合先には列を追加し、既にあるメールはすべて 0 にする

・同じメールかどうかは mails の UNIQUE(subject, from_address)（件名はハッシュ値）で見分ける
  件名か送信元が無いメールは、受信日時・抽出元・抽出者・抽出日時もすべて同じなら同じメールとみなす
・既にあるメールは mail_id・processed_id を変えずに、mails（ジャンルなど）・processed_mails・
  ml_features・reviews を更新する。どちらの内容を使うかは次のとおり
  - 同じ人（extracted_by が同じ）のメール: 確認日時（reviews.reviewed_at）が新しい方。同じならこのファイルの方
  - 別の人のメール: ① 確認済み（reviews.review_status が ok / ng / 保留）の方
                    ② 同じなら mails.extracted_at が古い方
                    ③ それも同じなら統合先にある方
    両方確認済みで確認状況が違うときは画面に [要確認] を出す
・入力ファイルは、エクスポートした日時が古い順に読む

・mail_id / processed_id などの連番は衝突するので、統合先で振り直す
  （外部キー・processed_mails の親子関係もすべて付け替える）
・マスタ（workers, companies, mail_sources など）は名前で突き合わせて 1 つにまとめる
  固定 ID のマスタは、名前が同じなら既存 ID を使い、無ければ元の ID のまま追加する
・統合先のテーブル・列・制約・インデックスは元の DB と同じ（mails の is_random 列だけ追加する）
・件名がハッシュ値になっていない DB・本文が残っている DB（未エクスポート）は、入力にも統合先にも使えない
・作業は一時ファイルで行い、成功したら統合先を置き換える。途中で失敗したら統合先は元のまま
  置き換える前に、元の統合先を「<名前>_backup_<日時>.db」として残す
Python 3.8 以上・標準ライブラリのみ。
"""
import argparse
import datetime
import glob
import hashlib
import os
import pathlib
import shutil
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

# ID を振り直して追加するデータ: {テーブル: {列: 参照先テーブル}}
DATA = {
    "mails": {
        "source_genre_id": "source_genres",
        "requirement_genre_id": "requirement_genres",
        "mail_source_id": "mail_sources",
        "extracted_by": "workers"},
    "source_llm_configs": {"base_mail_id": "mails"},
    "augmentation_results": {
        "augmentation_id": "source_llm_configs",
        "augmented_mail_id": "mails"},
    "processed_mails": {   # parent_processed_id（自己参照）は、全行を入れた後で付け替える
        "mail_id": "mails",
        "stage_id": "process_stages",
        "processed_by": "workers"},
    "ml_features": {
        "processed_id": "processed_mails",
        "created_by": "workers"},
    "reviews": {
        "mail_id": "mails",
        "processed_id": "processed_mails",
        "check_item_id": "check_items",
        "error_type_id": "error_types",
        "reviewed_by": "workers"},
}

SPECIAL = {"ginza_labels", "source_mailboxes"}
# 統合しない表: エクスポートの記録と、random_review.py が各自の作業用に作る表
NOT_MERGED = {"export_meta", "mail_fingerprints", "mail_review_order", "mail_auto_applied_rules"}
MERGED = {t for t, *_ in MASTERS} | set(DATA) | SPECIAL

# 統合先の mails にだけ追加する列: ランダム取得=1、非ランダム取得=0
RANDOM_COL = "is_random"
RANDOM_LABELS = {0: "非ランダム取得", 1: "ランダム取得"}
ADD_RANDOM_COL_SQL = (f"ALTER TABLE mails ADD COLUMN {RANDOM_COL} INTEGER NOT NULL DEFAULT 0 "
                      f"CHECK ({RANDOM_COL} IN (0, 1))")

# 統合中だけ使うインデックス（schema.sql に無く、メールが 1 万件を超えると遅くなるため）。最後に消す
WORK_INDEXES = [
    ("reviews", "mail_id"),
    ("reviews", "processed_id"),
    ("ml_features", "processed_id"),
    ("processed_mails", "parent_processed_id"),
    ("source_llm_configs", "base_mail_id"),
]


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


def fetch_dicts(con, sql, params=()):
    cur = con.execute(sql, params)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur]


def update_row(out, table, pk, existing, row):
    """値が違う列だけを UPDATE し、変えた列の集合を返す（同じなら空集合）"""
    diff = [c for c in row if existing.get(c) != row[c]]
    if diff:
        out.execute(f"UPDATE {q(table)} SET {', '.join(q(c) + ' = ?' for c in diff)} WHERE {q(pk)} = ?",
                    [row[c] for c in diff] + [existing[pk]])
    return set(diff)


NO_REVIEW = (frozenset(), "")


def load_reviews(con):
    """{mail_id: (確認済みの確認状況の集合, 最後に確認した日時)}（加工済みメールに付いた確認も含む）"""
    info = {}
    for mail_id, status, at in con.execute(
            "SELECT COALESCE(r.mail_id, p.mail_id), r.review_status, r.reviewed_at "
            "FROM reviews r LEFT JOIN processed_mails p ON p.processed_id = r.processed_id"):
        found, last = info.get(mail_id, NO_REVIEW)
        if status in ("ok", "ng", "保留"):
            found = found | {status}
        info[mail_id] = (found, max(last, at or ""))
    return info


def rank(found, extracted_at):
    """小さいほど優先: ① 確認済み ② 抽出日時が古い"""
    return (0 if found else 1, extracted_at or "9999")


def same_worker(a, b):
    """同じ人が取得したメールか（抽出者が空のときは、抽出日時も同じなら同じ人とみなす）"""
    if a["extracted_by"] != b["extracted_by"]:
        return False
    return a["extracted_by"] is not None or a["extracted_at"] == b["extracted_at"]


class FileMerge:
    """入力ファイル 1 つ分のメールと、その付随データを統合先に入れる"""

    def __init__(self, out, src, idmap, label, is_random):
        self.out, self.src, self.idmap, self.label = out, src, idmap, label
        self.is_random = is_random
        self.new = set()             # 新しく追加したメール（統合先の mail_id）
        self.taken = set()           # 既にあり、このファイルの内容を使うメール（統合先の mail_id）
        self.changed = set()         # そのうち、実際に内容が変わったメール
        self.skip_mails = set()      # 既にあり、統合先の内容を残すメール（元の mail_id）
        self.skip_processed = set()  # 同上（元の processed_id）
        self.mail_of = {}            # このファイルの加工済みメール（統合先の processed_id -> mail_id）
        self.file_stages = {}        # 更新するメールの mail_id -> このファイルにある stage_id
        self.text_changed = set()    # 加工後の文章が変わった加工済みメール（統合先の processed_id）
        self.with_features = set()   # このファイルに特徴量があった加工済みメール（統合先の processed_id）
        self.older = 0               # 同じ人の、確認日時が統合先より古いメール
        self.other_kept = 0          # 別の人と重複し、統合先の内容を残したメール
        self.other_taken = 0         # 別の人と重複し、このファイルの内容に置き換えたメール
        self.aug_skipped = 0
        self.added = dict.fromkeys(DATA, 0)
        self.updated = dict.fromkeys(DATA, 0)

    # ---- メール
    def find_mail(self, row, matched):
        """統合先にある同じメールを返す（無ければ None）"""
        if row["subject"] is not None and row["from_address"] is not None:
            keys = ("subject", "from_address")
        else:  # UNIQUE 制約では見分けられない
            keys = ("subject", "from_address", "received_at", "mail_source_id", "extracted_by", "extracted_at")
        for hit in fetch_dicts(self.out, f"SELECT * FROM mails WHERE {' AND '.join(q(k) + ' IS ?' for k in keys)} "
                                         f"ORDER BY mail_id", [row[k] for k in keys]):
            if hit["mail_id"] not in matched:
                return hit
        return None

    def mails(self, cols):
        src_reviews, out_reviews = load_reviews(self.src), load_reviews(self.out)
        matched = set()  # このファイルのメールと対応づけた統合先の mail_id
        for row in src_rows(self.src, "mails", cols, "mail_id"):
            old = row.pop("mail_id")
            map_fks(row, DATA["mails"], self.idmap, "mails", self.label)
            existing = self.find_mail(row, matched)
            if existing is None:
                mail_id = insert(self.out, "mails", {**row, RANDOM_COL: self.is_random})
                self.new.add(mail_id)
            else:
                mail_id = existing["mail_id"]
                if self.use_this_file(row, existing, src_reviews.get(old, NO_REVIEW),
                                      out_reviews.get(mail_id, NO_REVIEW)):
                    self.taken.add(mail_id)
                    if update_row(self.out, "mails", "mail_id", existing, row):  # row に is_random は無いので変わらない
                        self.changed.add(mail_id)
                else:
                    self.skip_mails.add(old)
            matched.add(mail_id)
            self.idmap["mails"][old] = mail_id

    def use_this_file(self, row, existing, new_review, old_review):
        """既にあるメールについて、このファイルの内容を使うなら True、統合先の内容を残すなら False"""
        (new_found, new_last), (old_found, old_last) = new_review, old_review
        if same_worker(row, existing):
            if new_last < old_last:
                self.older += 1
                return False
            return True
        use = rank(new_found, row["extracted_at"]) < rank(old_found, existing["extracted_at"])
        if new_found and old_found and new_found != old_found:
            worker = self.out.execute("SELECT worker_name FROM workers WHERE worker_id = ?",
                                      (existing["extracted_by"],)).fetchone()
            other = worker[0] if worker else "抽出者不明"
            print(f"  [要確認] 同じメール（統合後 mail_id={existing['mail_id']}）で確認状況が異なります: "
                  f"{other}={'/'.join(sorted(old_found))}、{self.label}={'/'.join(sorted(new_found))}"
                  f"（{self.label if use else other} の方を残しました）")
        if use:
            self.other_taken += 1
        else:
            self.other_kept += 1
        return use

    # ---- LLM による水増し
    def llm_configs(self, cols, result_cols):
        """水増しの条件には名前が無いので、内容が同じで、生成メールも食い違わないものを同じ条件とみなす"""
        generated = {}  # 元の augmentation_id -> 生成メール（統合先の mail_id）
        if result_cols is not None:
            for r in src_rows(self.src, "augmentation_results", result_cols, "augmentation_result_id"):
                generated.setdefault(r["augmentation_id"], set()).add(self.idmap["mails"].get(r["augmented_mail_id"]))
        matched = set()
        for row in src_rows(self.src, "source_llm_configs", cols, "augmentation_id"):
            old = row.pop("augmentation_id")
            map_fks(row, DATA["source_llm_configs"], self.idmap, "source_llm_configs", self.label)
            mine = generated.get(old, set())
            found = None
            for (cand,) in self.out.execute(
                    f"SELECT augmentation_id FROM source_llm_configs "
                    f"WHERE {' AND '.join(q(c) + ' IS ?' for c in row)} ORDER BY augmentation_id",
                    list(row.values())).fetchall():
                theirs = {r[0] for r in self.out.execute(
                    "SELECT augmented_mail_id FROM augmentation_results WHERE augmentation_id = ?", (cand,))}
                if cand not in matched and (not mine or not theirs or mine & theirs):
                    found = cand
                    break
            if found is None:
                found = insert(self.out, "source_llm_configs", row)
                self.added["source_llm_configs"] += 1
            matched.add(found)
            self.idmap["source_llm_configs"][old] = found

    def llm_results(self, cols):
        for row in src_rows(self.src, "augmentation_results", cols, "augmentation_result_id"):
            del row["augmentation_result_id"]
            map_fks(row, DATA["augmentation_results"], self.idmap, "augmentation_results", self.label)
            hits = self.out.execute(
                "SELECT augmentation_id, augmented_mail_id FROM augmentation_results "
                "WHERE augmented_mail_id = ? OR (augmentation_id = ? AND output_index = ?)",
                (row["augmented_mail_id"], row["augmentation_id"], row["output_index"])).fetchall()
            if not hits:
                insert(self.out, "augmentation_results", row)
                self.added["augmentation_results"] += 1
            elif (row["augmentation_id"], row["augmented_mail_id"]) not in hits:
                self.aug_skipped += 1  # 生成メールが重複して、既にあるものにまとめられた

    # ---- 加工済みメール
    def processed(self, cols):
        parents = []   # (統合先の processed_id, 元の親 ID)
        in_file = {}   # 更新するメールの mail_id -> このファイルにある (stage_id, version)
        for row in src_rows(self.src, "processed_mails", cols, "processed_id"):
            old = row.pop("processed_id")
            if row["mail_id"] in self.skip_mails:
                self.skip_processed.add(old)
                continue
            old_parent = row.pop("parent_processed_id", None)
            map_fks(row, DATA["processed_mails"], self.idmap, "processed_mails", self.label)
            mail_id, key = row["mail_id"], (row["stage_id"], row["version"])
            existing = None
            if mail_id in self.taken:
                in_file.setdefault(mail_id, set()).add(key)
                hits = fetch_dicts(self.out, "SELECT * FROM processed_mails "
                                             "WHERE mail_id = ? AND stage_id = ? AND version = ?", (mail_id, *key))
                existing = hits[0] if hits else None
            if existing is None:
                new = insert(self.out, "processed_mails", row)
                self.added["processed_mails"] += 1
                if mail_id in self.taken:
                    self.changed.add(mail_id)
            else:
                new = existing["processed_id"]
                diff = update_row(self.out, "processed_mails", "processed_id", existing, row)
                if diff:
                    self.updated["processed_mails"] += 1
                    self.changed.add(mail_id)
                if diff & {"processed_subject", "processed_body"}:
                    self.text_changed.add(new)
            self.idmap["processed_mails"][old] = new
            self.mail_of[new] = mail_id
            if existing is not None or old_parent is not None:
                parents.append((new, old_parent))

        for new, old_parent in parents:  # 親子関係を張り直す
            parent = None
            if old_parent is not None:
                parent = self.idmap["processed_mails"].get(old_parent)
                if parent is None:
                    raise MergeError(f"{self.label}: processed_mails の親 ID {old_parent} が元 DB にありません")
            self.out.execute("UPDATE processed_mails SET parent_processed_id = ? "
                             "WHERE processed_id = ? AND parent_processed_id IS NOT ?", (parent, new, parent))

        # このファイルに無い版は消す。このファイルに無い加工段階（統合先で作ったもの）は残す
        for mail_id, keys in in_file.items():
            stages = self.file_stages[mail_id] = {stage for stage, _ in keys}
            for pid, stage, version in self.out.execute(
                    "SELECT processed_id, stage_id, version FROM processed_mails WHERE mail_id = ?",
                    (mail_id,)).fetchall():
                if stage in stages and (stage, version) not in keys:
                    self.out.execute("UPDATE processed_mails SET parent_processed_id = NULL "
                                     "WHERE parent_processed_id = ?", (pid,))
                    self.out.execute("DELETE FROM processed_mails WHERE processed_id = ?", (pid,))
                    self.changed.add(mail_id)

    # ---- 特徴量・確認履歴
    def children(self, table, pk, key, cols):
        """新しいメールの行は追加し、更新するメールの行は key が同じ行を UPDATE する"""
        rows_of = {}  # 更新するメールの mail_id -> このファイルの行
        for row in src_rows(self.src, table, cols, pk):
            del row[pk]
            if row.get("mail_id") in self.skip_mails or row.get("processed_id") in self.skip_processed:
                continue
            map_fks(row, DATA[table], self.idmap, table, self.label)
            if table == "ml_features":
                self.with_features.add(row["processed_id"])
            mail_id = row.get("mail_id") or self.mail_of[row["processed_id"]]
            if mail_id in self.new:
                insert(self.out, table, row)
                self.added[table] += 1
            else:
                rows_of.setdefault(mail_id, []).append(row)

        for mail_id, rows in rows_of.items():
            sql = (f"SELECT * FROM {q(table)} WHERE processed_id IN "
                   f"(SELECT processed_id FROM processed_mails WHERE mail_id = :m)")
            if table == "reviews":
                sql += " OR mail_id = :m"
            left = {}
            for existing in fetch_dicts(self.out, f"{sql} ORDER BY {q(pk)}", {"m": mail_id}):
                left.setdefault(tuple(existing[k] for k in key), []).append(existing)
            for row in rows:
                same = left.get(tuple(row[k] for k in key))
                if not same:
                    insert(self.out, table, row)
                    self.added[table] += 1
                    self.changed.add(mail_id)
                elif update_row(self.out, table, pk, same.pop(0), row):
                    self.updated[table] += 1
                    self.changed.add(mail_id)
            # このファイルに無くなった行を消す（統合先で作った加工段階・特徴量に付いたものは残す）
            for existing in (e for rest in left.values() for e in rest):
                pid = existing["processed_id"]
                gone = (pid in self.with_features) if table == "ml_features" else (pid is None or pid in self.mail_of)
                if gone:
                    self.out.execute(f"DELETE FROM {q(table)} WHERE {q(pk)} = ?", (existing[pk],))
                    self.changed.add(mail_id)

    def stale_count(self):
        """加工後の文章が変わったのに、統合先で作ったデータ（特徴量・ほかの加工段階）が前の文章のままのメールの数"""
        stale = set()
        for pid in self.text_changed:
            mail_id = self.mail_of[pid]
            if pid not in self.with_features and self.out.execute(
                    "SELECT 1 FROM ml_features WHERE processed_id = ?", (pid,)).fetchone():
                stale.add(mail_id)
            stages = {r[0] for r in self.out.execute(
                "SELECT stage_id FROM processed_mails WHERE mail_id = ?", (mail_id,))}
            if stages - self.file_stages[mail_id]:
                stale.add(mail_id)
        return len(stale)

    def report(self):
        total = len(self.new) + len(self.taken) + len(self.skip_mails)
        print(f"  メール {total} 件: 新規 {len(self.new)} 件 / 更新 {len(self.changed)} 件 / "
              f"変化なし {len(self.taken) - len(self.changed)} 件 / 統合済みの内容を優先 {len(self.skip_mails)} 件")
        for table, name in (("processed_mails", "加工済み"), ("reviews", "確認履歴")):
            print(f"  {name}: 追加 {self.added[table]} 件 / 更新 {self.updated[table]} 件")
        if self.other_kept or self.other_taken:
            print(f"  ほかの人のメールと重複 {self.other_kept + self.other_taken} 件: "
                  f"統合済みの内容を優先 {self.other_kept} 件 / このファイルの内容に更新 {self.other_taken} 件")
        if self.older:
            warn(f"{self.older} 件は、統合済みの方が新しい確認内容のため更新しませんでした"
                 f"（古いエクスポートファイルではないか確認してください）")
        if self.aug_skipped:
            print(f"  水増しの対応（augmentation_results）{self.aug_skipped} 件は、生成メールが重複したため取り込みませんでした")
        stale = self.stale_count()
        if stale:
            warn(f"加工後の文章が変わったメールのうち {stale} 件は、統合DBで作った SVM・CNN 用のデータが"
                 f"前の文章のままです。作り直してください")


# ---------------------------------------------------------------- 入力ファイルと統合先の確認
def open_readonly(path):
    return sqlite3.connect(pathlib.Path(path).as_uri() + "?mode=ro", uri=True)


def load_inputs(files):
    """入力ファイルをすべて確認し、エクスポートした日時が古い順に並べて返す"""
    inputs, seen_hash = [], {}
    for path in files:
        name = os.path.basename(path)
        if not os.path.isfile(path):
            raise MergeError(f"入力 DB が見つかりません: {path}")
        src = open_readonly(path)
        try:
            tables = table_names(src)
            if "mails" not in tables:
                raise MergeError(f"{name}: mails テーブルがありません")
            if RANDOM_COL in columns(src, "mails"):
                raise MergeError(f"{name}: 統合DBは入力にできません（mails に {RANDOM_COL} 列があります）")
            left = src.execute(HASHED_CHECK_SQL).fetchone()[0]
            if left:
                raise MergeError(f"{name}: 件名がハッシュ値になっていない、または本文が残っているメールが "
                                 f"{left} 件あります。最新の export_without_text.py でエクスポートしてください")
            meta = dict(src.execute("SELECT key, value FROM export_meta")) if "export_meta" in tables else {}
            if meta.get("subject") != "sha256":
                raise MergeError(f"{name}: 件名をハッシュ値にしていない古い形式のエクスポートです。"
                                 f"git pull してから export_without_text.py でエクスポートし直してください")
        except sqlite3.DatabaseError as e:
            raise MergeError(f"{name}: 読み込めません（{e}）")
        finally:
            src.close()
        digest = sha256_file(path)
        if digest in seen_hash:
            warn(f"{name} は {seen_hash[digest]} と同一ファイルのためスキップします")
            continue
        seen_hash[digest] = name
        inputs.append({
            "path": path, "name": name, "tables": tables,
            "label": meta.get("worker_name") or meta.get("label") or os.path.splitext(name)[0],
            "has_worker": "worker_name" in meta,
            "exported_at": meta.get("exported_at") or ""})
    return sorted(inputs, key=lambda i: i["exported_at"])


def check_target(path):
    """既にある統合先が使えるか確認し、{"mails": 件数, "random": ランダム取得の件数 or None（列が無い）} を返す"""
    con = open_readonly(path)
    try:
        tables = table_names(con)
        if "mails" not in tables:
            raise MergeError(f"統合先に mails テーブルがありません: {path}")
        if "export_meta" in tables:
            raise MergeError(f"統合先がエクスポートファイルです: {path}\n"
                             f"-o には統合DB（例: db/merged.db）を指定してください")
        if con.execute(HASHED_CHECK_SQL).fetchone()[0]:
            raise MergeError(f"統合先に、加工前の件名か本文が残っています: {path}\n"
                             f"各自の mails.db ではなく、統合DB（例: db/merged.db）を指定してください")
        mails = con.execute("SELECT COUNT(*) FROM mails").fetchone()[0]
        n_random = None
        if RANDOM_COL in columns(con, "mails"):
            n_random = con.execute(f"SELECT COUNT(*) FROM mails WHERE {RANDOM_COL} = 1").fetchone()[0]
        return {"mails": mails, "random": n_random}
    except sqlite3.DatabaseError as e:
        raise MergeError(f"統合先を読み込めません: {path}（{e}）")
    finally:
        con.close()


def file_state(path):
    """統合中にほかのプログラムが書き換えていないか確かめるための目印"""
    if not os.path.exists(path):
        return None
    st = os.stat(path)
    return st.st_mtime_ns, st.st_size


def choose(prompt, answers):
    while True:
        try:
            value = input(prompt).strip().lower()
        except EOFError:
            raise MergeError("入力が途中で終わりました")
        if value in answers:
            return answers[value]
        print("  選択肢の中から入力してください")


def decide_is_random(given, target):
    """今回新しく追加するメールの is_random を決める（given が None なら画面で尋ねる）"""
    is_random = given
    if is_random is None:
        if not sys.stdin.isatty():
            raise MergeError("--is-random 0（非ランダム取得）か --is-random 1（ランダム取得）を指定してください")
        print("今回新しく追加するメールは、どちらの方法で取得したものですか？")
        print("（統合DBに既にあるメールの区別は変わりません）")
        for value, name in RANDOM_LABELS.items():
            print(f"  {value}: {name}")
        is_random = choose("番号を入力 [0/1]: ", {"0": 0, "1": 1})
    print(f"新しく追加するメール: {RANDOM_LABELS[is_random]}（{RANDOM_COL}={is_random}）")
    if is_random == 1 and target is None:
        warn("統合DBを新しく作るので、全メールがランダム取得になります。"
             "非ランダム取得分がある場合は、先にそちらを統合してください")
        if given is None and not choose("このまま続けますか？ [y/n]: ", {"y": True, "n": False}):
            raise MergeError("中止しました")
    if is_random == 0 and target is not None and target["random"]:
        warn(f"統合DBには既にランダム取得のメールが {target['random']} 件あります。"
             f"ランダム取得分を追加するときは 1 を選んでください")
    return is_random


# ---------------------------------------------------------------- 統合先の準備と仕上げ
def create_tables(out, src):
    """1 つ目の入力ファイルと同じ定義でテーブルを作る。インデックスなどの SQL は最後に実行するので返す"""
    later = []
    for typ, name, table, sql in src.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY rowid").fetchall():
        if table in NOT_MERGED:
            continue
        if typ == "table":
            out.execute(sql)
        else:
            later.append(sql)
    out.execute(f"PRAGMA user_version = {int(src.execute('PRAGMA user_version').fetchone()[0])}")
    return later


def merge_file(out, item, is_random):
    """入力ファイル 1 つを統合先に入れる"""
    print(f"■ {item['name']}")
    print(f"  提供者: {item['label']}")
    if not item["has_worker"]:
        warn("提供者（作業者）の情報がありません。最新の export_without_text.py で作り直してください")
    extra = item["tables"] - MERGED - NOT_MERGED
    if extra:
        warn(f"統合対象外のテーブルがあります（無視）: {', '.join(sorted(extra))}")

    src = open_readonly(item["path"])
    try:
        cols = {}  # 表 -> 両方にある列（入力に無い表は None）
        for table in MERGED:
            if table not in item["tables"]:
                cols[table] = None
                continue
            if table not in table_names(out):  # 前に統合したときは無かった表
                out.execute(src.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                                        (table,)).fetchone()[0])
            theirs = [c for c in col_signature(out, table) if (table, c[0]) != ("mails", RANDOM_COL)]
            mine = col_signature(src, table)
            if mine != theirs:
                diff = sorted({c[0] for c in mine} ^ {c[0] for c in theirs})
                warn(f"{table} の列定義が統合先と異なります" + (f"（差: {', '.join(diff)}）" if diff else ""))
            names = {c[0] for c in theirs}
            cols[table] = [c[0] for c in mine if c[0] in names]

        out.execute("BEGIN")
        idmap = {t: {} for t in MERGED}
        for table, pk, nk, fks in MASTERS:
            if cols[table] is not None:
                merge_master(out, src, table, pk, nk, fks, idmap, item["label"], cols[table])
        if cols["ginza_labels"] is not None:
            merge_ginza(out, src, idmap, item["label"], cols["ginza_labels"])
        if cols["source_mailboxes"] is not None:
            merge_mailboxes(out, src, idmap, item["label"], cols["source_mailboxes"])

        fm = FileMerge(out, src, idmap, item["label"], is_random)
        fm.mails(cols["mails"])
        if cols["source_llm_configs"] is not None:
            fm.llm_configs(cols["source_llm_configs"], cols["augmentation_results"])
        if cols["augmentation_results"] is not None:
            fm.llm_results(cols["augmentation_results"])
        fm.processed(cols["processed_mails"])
        if cols["ml_features"] is not None:
            fm.children("ml_features", "ml_features_id", ("processed_id",), cols["ml_features"])
        fm.children("reviews", "review_id", ("mail_id", "processed_id", "check_item_id"), cols["reviews"])
        out.execute("COMMIT")
        fm.report()
    finally:
        src.close()


def build(tmp, output, append, inputs, is_random):
    """一時ファイル tmp に統合結果を作り、集計 [(is_random, malicious_label, 件数, ok の件数)] を返す"""
    out = sqlite3.connect(tmp, isolation_level=None)
    try:
        later = []
        first = open_readonly(output if append else inputs[0]["path"])
        try:
            if append:
                first.backup(out)
            else:
                later = create_tables(out, first)
        finally:
            first.close()
        out.execute("PRAGMA foreign_keys = ON")
        if RANDOM_COL not in columns(out, "mails"):
            out.execute(ADD_RANDOM_COL_SQL)
            if append:
                print(f"統合DBに {RANDOM_COL} 列を追加しました（既にあるメールはすべて {RANDOM_LABELS[0]}=0）")
        existing_tables = table_names(out)
        work = [(f"_merge_{t}_{c}", t, c) for t, c in WORK_INDEXES if t in existing_tables]
        for name, table, col in work:
            out.execute(f"CREATE INDEX {q(name)} ON {q(table)} ({q(col)})")

        providers = {}
        for item in inputs:
            if item["has_worker"]:
                if item["label"] in providers:
                    warn(f"作業者「{item['label']}」のファイルが複数あります（{providers[item['label']]} と "
                         f"{item['name']}）。古いファイルが残っていないか確認してください")
                providers.setdefault(item["label"], item["name"])
            merge_file(out, item, is_random)

        for name, _, _ in work:
            out.execute(f"DROP INDEX {q(name)}")
        for sql in later:  # インデックス・ビュー・トリガーは最後に作る
            out.execute(sql)

        broken = out.execute("PRAGMA foreign_key_check").fetchall()
        if broken:
            raise MergeError(f"統合後に外部キー違反が {len(broken)} 件あります: {broken[:5]}")
        ok = out.execute("PRAGMA integrity_check").fetchone()[0]
        if ok != "ok":
            raise MergeError(f"integrity_check: {ok}")
        out.execute("PRAGMA journal_mode = DELETE")
        return out.execute(f"""
            WITH ok AS (
                SELECT DISTINCT COALESCE(r.mail_id, p.mail_id) AS mail_id
                FROM reviews r LEFT JOIN processed_mails p ON p.processed_id = r.processed_id
                WHERE r.review_status = 'ok')
            SELECT m.{RANDOM_COL}, m.malicious_label, COUNT(*), COUNT(ok.mail_id)
            FROM mails m LEFT JOIN ok ON ok.mail_id = m.mail_id GROUP BY 1, 2""").fetchall()
    finally:
        out.close()


def replace_output(tmp, output, state):
    """統合先を統合結果に置き換える。元の統合先があればバックアップを残し、そのパスを返す"""
    if file_state(output) != state or any(os.path.exists(output + s) for s in ("-wal", "-journal")):
        raise MergeError("統合先をほかのプログラムが使っています。確認画面などを終了してから、やり直してください")
    backup = None
    if state is not None:
        stem, ext = os.path.splitext(output)
        backup = f"{stem}_backup_{datetime.datetime.now():%Y%m%d_%H%M%S}{ext}"
        shutil.copy2(output, backup)
    os.replace(tmp, output)
    return backup


def print_totals(totals):
    count = {(r, m): (n, ok) for r, m, n, ok in totals}
    print(f"  メール合計 {sum(n for n, _ in count.values())} 件")
    for r, name in RANDOM_LABELS.items():
        parts = []
        for m, kind in ((0, "良性"), (1, "迷惑")):
            n, ok = count.get((r, m), (0, 0))
            parts.append(f"{kind} {n} 件（うち ok {ok} 件）")
        print(f"    {name}（{RANDOM_COL}={r}）: {' / '.join(parts)}")


def main():
    ap = argparse.ArgumentParser(description="エクスポート済み DB を 1 つの統合 DB にまとめます。", allow_abbrev=False)
    ap.add_argument("inputs", nargs="+", help="エクスポート済み DB ファイル、またはそれらが入ったフォルダ")
    ap.add_argument("-o", "--output", required=True, help="統合先 DB ファイル（あれば追加、無ければ新しく作る）")
    ap.add_argument("--is-random", type=int, choices=(0, 1),
                    help="新しく追加するメールの取得方法（0: 非ランダム取得 / 1: ランダム取得）。省略時は画面で尋ねる")
    ap.add_argument("--force", action="store_true", help="統合先が既にあっても、追加せずに最初から作り直す")
    args = ap.parse_args()

    output = os.path.abspath(args.output)
    tmp = None
    try:
        state = file_state(output)
        target = check_target(output) if state is not None else None
        if target is not None and args.force:
            print(f"統合先を作り直します（元の {target['mails']} 件は引き継ぎません）: {output}")
            target = None
        elif target is not None:
            print(f"統合先に追加します（現在 {target['mails']} 件）: {output}")
        else:
            print(f"統合先を新しく作ります: {output}")
        files = expand_inputs(args.inputs, output)
        if not files:
            raise MergeError(f"入力 DB が見つかりません: {', '.join(args.inputs)}")
        inputs = load_inputs(files)
        print("統合するファイル:")
        for item in inputs:
            print(f"  {item['name']}（エクスポート日時: {item['exported_at'] or '不明'}）")
        is_random = decide_is_random(args.is_random, target)
        print()

        os.makedirs(os.path.dirname(output), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".merge_tmp_", suffix=".db", dir=os.path.dirname(output))
        os.close(fd)
        totals = build(tmp, output, target is not None, inputs, is_random)
        backup = replace_output(tmp, output, state)
    except (MergeError, sqlite3.Error, OSError) as e:
        kept = "統合DBは元のままです" if os.path.exists(output) else "統合DBは作成していません"
        print(f"[エラー] {e}\n統合を中止しました（{kept}）", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit("\n中断しました（統合DBは変更していません）")
    finally:
        for p in (tmp, f"{tmp}-journal") if tmp else ():
            if os.path.exists(p):
                os.remove(p)

    print(f"\n統合しました: {output}")
    print_totals(totals)
    if backup:
        print(f"  統合前のバックアップ: {backup}")


if __name__ == "__main__":
    main()
