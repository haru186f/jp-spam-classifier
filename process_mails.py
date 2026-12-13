"""
個人情報・固有名詞の除去がまだのメールを処理して、processed_mails に保存する。

    python process_mails.py

mail_fetcher.py は取得のたびに除去まで行うので、ふだんはこのスクリプトを使わない。
使うのは、除去モジュールを追加する前に保存したメールがあるときや、除去を飛ばして保存したメールがあるとき。

processed_mails に「個人情報＆固有名詞加工」（stage_id=2）が無いメールだけが対象。
mails の内容は変えない。1通ごとに保存するので、途中で止めても、もう一度実行すれば続きから始まる。
"""
import sys

import config
import db_saver
import ginza_nlp
import pii_remover


def main() -> None:
    conn = db_saver.connect()
    try:
        print(f"GiNZA ({config.GINZA_MODEL}) を読み込んでいます...")
        try:
            ginza_nlp.load_model()
        except RuntimeError as error:
            sys.exit(str(error))
        pii_remover.setup(db_saver.load_ginza_labels(conn), db_saver.load_entity_labels(conn))

        rows = db_saver.load_unprocessed_mails(conn)
        print(f"個人情報・固有名詞の除去がまだのメール: {len(rows)} 件")

        saved = failed = 0
        for number, (mail_id, subject, body, worker_id) in enumerate(rows, start=1):
            try:
                cleaned = pii_remover.remove_mail({"subject": subject, "body": body})
                db_saver.save_processed_mail(conn, mail_id, subject, body, cleaned, worker_id)
                saved += 1
            except Exception as error:            # 1通の不具合で全体を止めない
                failed += 1
                print(f"\n  mail_id {mail_id} を処理できません: {type(error).__name__}: {error}")
            if number % 10 == 0 or number == len(rows):
                print(f"\r  {number}/{len(rows)} 通", end="", flush=True)
        print(f"\n結果: 保存 {saved}件 / 失敗 {failed}件")
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\n中断しました。")
