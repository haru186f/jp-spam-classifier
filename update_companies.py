"""
追加した企業マスタを既存のDBに反映し、送信元ジャンルが NULL のメールだけを分類し直す。

    python update_companies.py

schema.sql は新しくDBを作るときにしか使われないため、既存のDBにはこのスクリプトで反映する。
NULL 以外の分類や、ほかの列は変更しない。
"""

from collections import Counter

import config
import db_saver
import ginza_nlp
import sender_classifier


def main() -> None:
    ginza_nlp.load_model()
    conn = db_saver.connect()
    try:
        # 1. schema.sql の companies の INSERT だけを実行する（登録済みの企業は無視される）
        sql = config.SCHEMA_PATH.read_text(encoding="utf-8-sig")
        inserts = sql[sql.index("INSERT OR IGNORE INTO companies") :]
        before = conn.total_changes
        conn.executescript("BEGIN;\n" + inserts + "\nCOMMIT;")
        print(f"企業マスタに {conn.total_changes - before} 件追加しました。")

        # 2. NULL のメールを分類し直す（Fromの表示名はDBに無いので、ドメイン・件名・本文で判定）
        sender_classifier.setup(
            db_saver.load_companies(conn), db_saver.load_ginza_labels(conn)
        )
        rows = conn.execute(
            "SELECT mail_id, subject, body, from_address FROM mails WHERE source_genre_id IS NULL"
        ).fetchall()
        remaining = Counter()
        updated = 0
        with conn:
            for mail_id, subject, body, from_address in rows:
                genre = sender_classifier.classify_sender(
                    {"subject": subject, "body": body, "from_address": from_address}
                )
                if genre is None:
                    remaining[(from_address or "(不明)").rpartition("@")[2]] += 1
                    continue
                conn.execute(
                    "UPDATE mails SET source_genre_id = ? WHERE mail_id = ?",
                    (genre, mail_id),
                )
                updated += 1
        print(f"NULL {len(rows)} 件のうち {updated} 件を分類しました。")

        # 3. まだ分類できない送信元（企業・別名を追加するときの手がかり）
        if remaining:
            print("--- 残りのNULLの送信元ドメイン ---")
            for domain, count in remaining.most_common():
                print(f"  {count:3d}件  {domain}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
