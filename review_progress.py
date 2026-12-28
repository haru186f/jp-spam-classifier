#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
確認状況が ok のメールの件数を、1 人あたりの目標件数と比べて表示する（DB は変更しない）。

  python review_progress.py
  python review_progress.py --since "2026-12-29 09:00:00"                # この日時以降に取得したメールだけ
  python review_progress.py --db db/merged.db --random --worker-id 6     # 統合DBで、ランダム取得・1 人分だけ

目標は、要件ジャンルごとに良性 8 件・悪性 45 件（7 ジャンルで良性 56 件・悪性 315 件）。
要件ジャンルが未設定のメールは数えない。
Python 3.8 以上・標準ライブラリのみ。
"""
import argparse
import pathlib
import sqlite3
import sys
import unicodedata

import config

SQL = """
WITH
target(malicious_label, label, goal) AS (
    VALUES (0, '良性', 8), (1, '悪性', 45)
),
ok_mails AS (
    SELECT m.mail_id, m.malicious_label, m.requirement_genre_id
    FROM mails AS m
    WHERE EXISTS (
        SELECT 1
        FROM processed_mails AS p
        JOIN reviews AS r ON r.processed_id = p.processed_id
        WHERE p.mail_id = m.mail_id AND r.review_status = 'ok'
    )
    {conditions}
),
progress AS (
    SELECT t.malicious_label, t.label, g.requirement_genre_id AS genre_id,
           g.requirement_genre_name AS genre, COUNT(o.mail_id) AS ok_count, t.goal
    FROM target AS t
    CROSS JOIN requirement_genres AS g
    LEFT JOIN ok_mails AS o
           ON o.malicious_label = t.malicious_label
          AND o.requirement_genre_id = g.requirement_genre_id
    GROUP BY t.malicious_label, g.requirement_genre_id
)
SELECT label AS 種別,
       genre AS 要件ジャンル,
       ok_count AS ok件数,
       goal AS 目標,
       remaining AS 残り
FROM (
    SELECT malicious_label, label, genre_id, genre, ok_count, goal,
           MAX(goal - ok_count, 0) AS remaining
    FROM progress
    UNION ALL
    SELECT malicious_label, label, 999, '【合計】', SUM(ok_count), SUM(goal),
           SUM(MAX(goal - ok_count, 0))
    FROM progress
    GROUP BY malicious_label, label
)
ORDER BY malicious_label, genre_id;
"""


def width(s):
    return sum(2 if unicodedata.east_asian_width(c) in "FWA" else 1 for c in str(s))


def pad(s, w):
    s = str(s)
    return s + " " * (w - width(s))


def print_table(cols, rows):
    widths = [max(width(c), *(width(r[i]) for r in rows)) for i, c in enumerate(cols)]

    def line(l, m, r, f="─"):
        return l + m.join(f * (w + 2) for w in widths) + r

    print(line("┌", "┬", "┐"))
    print("│" + "│".join(f" {pad(c, w)} " for c, w in zip(cols, widths)) + "│")
    print(line("├", "┼", "┤"))
    for row in rows:
        print("│" + "│".join(f" {pad(v, w)} " for v, w in zip(row, widths)) + "│")
    print(line("└", "┴", "┘"))


def main():
    ap = argparse.ArgumentParser(description="確認状況が ok のメールの件数を、目標件数と比べて表示します。")
    ap.add_argument("--db", default=str(config.DB_PATH), help="DB ファイル（既定: db/mails.db）")
    ap.add_argument("--since", metavar="日時", help="この日時以降に取得したメールだけを数える（例: \"2026-12-29 09:00:00\"）")
    ap.add_argument("--random", action="store_true", help="ランダム取得のメールだけを数える（is_random 列がある統合DB用）")
    ap.add_argument("--worker-id", type=int, metavar="ID", help="この作業者が取得したメールだけを数える（統合DB用）")
    args = ap.parse_args()

    conditions, params = [], []
    if args.since:
        conditions.append("AND m.extracted_at >= ?")
        params.append(args.since)
    if args.random:
        conditions.append("AND m.is_random = 1")
    if args.worker_id is not None:
        conditions.append("AND m.extracted_by = ?")
        params.append(args.worker_id)

    path = pathlib.Path(args.db).resolve()
    if not path.is_file():
        sys.exit(f"[エラー] DB が見つかりません: {path}")
    con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)  # 読み取り専用
    try:
        if args.random and "is_random" not in {r[1] for r in con.execute("PRAGMA table_info(mails)")}:
            sys.exit("[エラー] この DB には is_random 列がありません。--random は統合DBで使ってください"
                     "（各自の mails.db では --since を使ってください）")
        cur = con.execute(SQL.format(conditions=" ".join(conditions)), params)
        cols, rows = [d[0] for d in cur.description], cur.fetchall()
    except sqlite3.Error as e:
        sys.exit(f"[エラー] 集計できません: {e}")
    finally:
        con.close()
    if not rows:
        sys.exit("[エラー] requirement_genres テーブルが空です")
    print_table(cols, rows)


if __name__ == "__main__":
    main()
