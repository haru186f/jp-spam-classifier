"""企業マスタを追加し、確定した送信元ドメインを優先して分類を更新する。

    python update_companies.py

- companies は schema.sql の INSERT OR IGNORE で追加する。
- 登録済みドメインに一致するメールは、既存ラベルに関係なくジャンルを修正する。
- それ以外の NULL メールは、GiNZA が利用できる場合だけ従来ロジックで再判定する。
- メール本文・件名・受信日時・悪性ラベルなどは変更しない。
"""
from collections import Counter
from pathlib import Path
import sqlite3

import config
import db_saver
import ginza_nlp
import sender_classifier


def get_schema_path() -> Path:
    """設定先を優先し、同梱直下の schema.sql にもフォールバックする。"""
    configured = Path(config.SCHEMA_PATH)
    if configured.exists():
        return configured
    local = Path(__file__).resolve().with_name("schema.sql")
    if local.exists():
        return local
    raise FileNotFoundError(f"schema.sql が見つかりません: {configured} / {local}")


def main() -> None:
    # config.py の標準保存先 db/mails.db が無く、同じフォルダに mails.db がある場合はそちらを使う。
    if not Path(config.DB_PATH).exists():
        local_db = Path(__file__).resolve().with_name("mails.db")
        if local_db.exists():
            config.DB_PATH = local_db
    conn = db_saver.connect()
    try:
        # 1. 企業マスタを追加（既存企業は重複登録しない）
        sql = get_schema_path().read_text(encoding="utf-8-sig")
        marker = "INSERT OR IGNORE INTO companies"
        if marker not in sql:
            raise RuntimeError("schema.sql に companies の INSERT がありません")
        inserts = sql[sql.index(marker):]
        before = conn.total_changes
        conn.executescript("BEGIN;\n" + inserts + "\nCOMMIT;")
        inserted = conn.total_changes - before
        print(f"企業マスタに {inserted} 件追加しました。")

        # 2. 送信元ドメインマスタを初期化
        sender_classifier.setup(
            db_saver.load_companies(conn), db_saver.load_ginza_labels(conn)
        )

        # 3. ドメインが確定しているものは、既存分類を含めて全件修正
        rows = conn.execute(
            "SELECT mail_id, source_genre_id, from_address FROM mails ORDER BY mail_id"
        ).fetchall()
        changed_by_domain = Counter()
        unresolved_null = []
        domain_updates = 0
        with conn:
            for mail_id, old_genre, from_address in rows:
                new_genre = sender_classifier.classify_domain(from_address)
                if new_genre is None:
                    if old_genre is None:
                        unresolved_null.append((mail_id, from_address))
                    continue
                if old_genre != new_genre:
                    conn.execute(
                        "UPDATE mails SET source_genre_id = ? WHERE mail_id = ?",
                        (new_genre, mail_id),
                    )
                    domain_updates += 1
                    domain = (from_address or "").rpartition("@")[2].lower()
                    changed_by_domain[domain] += 1

        print(f"確定ドメインによる分類修正: {domain_updates} 件")

        # 4. それ以外の NULL は、GiNZA が存在するときだけ従来ロジックで判定
        if unresolved_null:
            try:
                ginza_nlp.load_model()
            except RuntimeError as error:
                print(f"GiNZAが利用できないため、残りのNULLは維持します: {error}")
            else:
                classified = 0
                remaining = Counter()
                with conn:
                    for mail_id, from_address in unresolved_null:
                        row = conn.execute(
                            "SELECT subject, body FROM mails WHERE mail_id = ?", (mail_id,)
                        ).fetchone()
                        subject, body = row
                        genre = sender_classifier.classify_sender({
                            "subject": subject,
                            "body": body,
                            "from_address": from_address,
                        })
                        if genre is None:
                            remaining[(from_address or "(不明)").rpartition("@")[2]] += 1
                            continue
                        conn.execute(
                            "UPDATE mails SET source_genre_id = ? WHERE mail_id = ?",
                            (genre, mail_id),
                        )
                        classified += 1
                print(f"GiNZAによる追加分類: {classified} 件")

        print("--- まだ未分類の送信元ドメイン ---")
        final_nulls = conn.execute(
            "SELECT from_address, COUNT(*) FROM mails WHERE source_genre_id IS NULL GROUP BY from_address ORDER BY COUNT(*) DESC"
        ).fetchall()
        for address, count in final_nulls:
            print(f"  {count:3}件  {(address or '(不明)').rpartition('@')[2]}")

        print("--- 最終ジャンル件数 ---")
        for name, count in conn.execute(
            "SELECT COALESCE(g.source_genre_name, '未分類'), COUNT(*) "
            "FROM mails m LEFT JOIN source_genres g ON g.source_genre_id=m.source_genre_id "
            "GROUP BY 1 ORDER BY COUNT(*) DESC"
        ):
            print(f"  {name}: {count}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
