"""
迷惑メール.jp の迷惑メールを取得し、分類・集計・統計を行うプログラム。

対象は、spam_categories.py にある項目（小分類）すべてと、config.py の期間。

    python spam_stats.py run        取得 -> 分類と文字数の計算 -> 集計 をまとめて行う
    python spam_stats.py collect    取得だけを行う
    python spam_stats.py classify   保存済みのメールの分類と文字数の計算だけを行う
    python spam_stats.py report     集計（表・グラフ・HTMLレポート）だけをやり直す

メールは db/schema.sql の定義で作ったDB（既定は db/spam_stats.db）の mails・processed_mails に保存する。
どの段階も1件ごとに保存するので、Ctrl+C で止めても、同じコマンドで続きから始まる。
"""
import argparse
import contextlib
import io
import sqlite3
import sys
from datetime import date, datetime, time
from pathlib import Path

import config
import db_saver
import spam_stats_db as db

DEFAULT_DB = config.BASE_DIR / "db" / "spam_stats.db"
DEFAULT_OUT = config.BASE_DIR / "data" / "spam_stats"


# ---------------------------------------------------------------- 入力
def ask_yes(message: str) -> bool:
    print(message)
    return input("始めますか？ [Y / その他]: ").strip().upper() == "Y"


def check_period(conn, since: date, until: date) -> None:
    """1つのDBに違う期間のメールが混ざらないようにする。"""
    period = f"{since}/{until}"
    saved = db.get_meta(conn, "period")
    if saved is None:
        db.set_meta(conn, "period", period)
    elif saved != period:
        sys.exit(f"このDBには期間 {saved.replace('/', ' 〜 ')} のメールが入っています。"
                 "期間を変えるときは --db で別のファイルを指定してください。")


# ---------------------------------------------------------------- 各段階
def run_collect(conn, args) -> None:
    from spam_fetcher import SiteError
    import spam_stats_collect as collector
    check_period(conn, args.since, args.until)
    workers = db_saver.get_workers(conn)
    if args.worker_id is not None and args.worker_id not in workers:
        sys.exit(f"作業者ID {args.worker_id} は workers に登録されていません（登録済み: "
                 + "、".join(map(str, workers)) + "）。")
    try:
        finished = collector.collect(
            conn, datetime.combine(args.since, time.min), datetime.combine(args.until, time.max),
            args.worker_id, confirm=(lambda message: print(message) or True) if args.yes else ask_yes)
    except SiteError as error:
        sys.exit(f"\n{error}")
    if not finished:
        sys.exit("取得をやめました。一覧は保存してあるので、次は詳細ページの取得から始まります。")


def run_classify(conn) -> None:
    """要件分類（requirement_classifier.py）と、個人情報・固有名詞の除去（pii_remover.py）を行う。"""
    mails = db.unclassified_mails(conn)
    if not mails:
        print("分類がまだのメールはありません。")
        return

    print(f"モデルを読み込んでいます（GiNZA: {config.GINZA_MODEL}）...")
    import ginza_nlp
    import pii_remover
    import requirement_classifier
    from spam_fetcher import INVISIBLE_RE
    try:
        ginza_nlp.load_model()
    except RuntimeError as error:
        sys.exit(str(error))
    pii_remover.setup(db_saver.load_ginza_labels(conn), db_saver.load_entity_labels(conn))

    print(f"要件分類と固有名詞の除去: {len(mails):,} 通")
    failed = 0
    started = datetime.now()
    for number, mail in enumerate(mails, 1):
        # 見えない文字で単語が分断されると、固有名詞もキーワードも見つからないので先に取り除く
        plain = {"subject": INVISIBLE_RE.sub("", mail["subject"]) if mail["subject"] else None,
                 "body": INVISIBLE_RE.sub("", mail["body"])}
        try:
            with contextlib.redirect_stdout(io.StringIO()):      # 1通ごとの途中経過の表示を止める
                requirement = requirement_classifier.classify_requirement(plain)
            db.save_classification(conn, mail, requirement, pii_remover.remove_mail(plain))
        except Exception as error:                               # 1通の不具合で全体を止めない
            failed += 1
            print(f"\n  mail_id {mail['mail_id']} を処理できません: {type(error).__name__}: {error}")
        left = (datetime.now() - started).total_seconds() / number * (len(mails) - number)
        print(f"\r  {number}/{len(mails)} 通（残り約{left / 60:.0f}分）   ", end="", flush=True)
    print(f"\n分類の結果: 完了 {len(mails) - failed}通 / 失敗 {failed}通")


def update_counts(conn) -> None:
    """ひらがな化後の文字数を数える（まだのメールと、processed_body が後から直されたメールだけ）。"""
    mails = db.uncounted_mails(conn)
    if not mails:
        return
    from spam_stats_text import count_chars, to_hiragana
    print(f"文字数の計算: {len(mails):,} 通")
    rows = []
    for mail in mails:
        hiragana = to_hiragana(mail["processed_body"])
        rows.append((mail["processed_body"], hiragana, *count_chars(hiragana), mail["mail_id"]))
    db.save_counts(conn, rows)


def run_report(conn, args) -> None:
    import spam_stats_report
    update_counts(conn)
    period = db.get_meta(conn, "period")
    rows = db.load_counted(conn)
    if not rows or period is None:
        sys.exit("集計できるメールがありません。先に collect と classify を実行してください。")
    path = spam_stats_report.build(conn, rows, tuple(period.split("/")), args.out,
                                   count=args.count, bin_width=args.bin_width)
    print(f"集計結果を保存しました: {path}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="迷惑メール.jp のメールを取得・分類・集計する")
    parser.add_argument("command", choices=["run", "collect", "classify", "report"])
    parser.add_argument("--since", type=date.fromisoformat, default=config.SPAM_OLDEST_DATE,
                        help="受信日の始まり（この日を含む。既定 %(default)s）")
    parser.add_argument("--until", type=date.fromisoformat, default=config.MAX_START_DATE,
                        help="受信日の終わり（この日を含む。既定 %(default)s）")
    parser.add_argument("--worker-id", type=int, help="作業者ID（mails.extracted_by に入れる。省略すると NULL）")
    parser.add_argument("--yes", action="store_true", help="取得を始める前の確認を省く")
    parser.add_argument("--count", choices=["all", "codebook"], default="all",
                        help="文字数の数え方。all: ひらがな化後の全文字（既定）/ "
                             "codebook: 8bit対応表にある文字とタグだけ")
    parser.add_argument("--bin-width", type=int, help="ヒストグラムの階級の幅（省略すると自動）")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="保存先のDB")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="集計結果の出力先フォルダ")
    args = parser.parse_args()
    if args.since > args.until:
        parser.error("--since は --until 以前の日付にしてください。")
    if args.bin_width is not None and args.bin_width < 1:
        parser.error("--bin-width は1以上にしてください。")
    return args


def main() -> None:
    for stream in (sys.stdout, sys.stderr):         # 文字コードがcp932の画面やファイルでも止まらないようにする
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parse_args()
    try:
        conn = db.connect(args.db)
    except (OSError, sqlite3.Error) as error:       # schema.sql が無い場合など
        sys.exit(f"DBを開けません: {error}\ndb/schema.sql があるか確認してください。")
    try:
        if args.command in ("run", "collect"):
            run_collect(conn, args)
        if args.command in ("run", "classify"):
            run_classify(conn)
            update_counts(conn)
        if args.command in ("run", "report"):
            run_report(conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\n中断しました。同じコマンドをもう一度実行すると、続きから始まります。")
