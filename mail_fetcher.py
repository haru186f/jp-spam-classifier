"""
メール取得モジュール（実行するのはこのファイル）

    python mail_fetcher.py

最初に、良性メール（自分のメールボックスからIMAPで取得）か、
迷惑メール（迷惑メール.jp から取得。処理は spam_fetcher.py）かを選ぶ。
"""
import imaplib
import re
import sqlite3
import ssl
import sys
import unicodedata
from datetime import date, datetime, time, timedelta
from email import message_from_bytes
from getpass import getpass

import config
import db_saver
import ginza_nlp
import pii_remover
import requirement_classifier
import sender_classifier
import spam_fetcher
from mail_parser import get_received_at, parse_mail
from spam_categories import CATEGORIES

# 1年分のSEARCH結果は1行が長くなるので、imaplibの上限を広げる
imaplib._MAXLINE = 10_000_000

# strftime("%b") はOSの言語設定に左右されるため、月名は自前で持つ
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# 開始日時の入力形式
DATE_FORMATS = ["%Y-%m-%d", "%Y/%m/%d"]
DATETIME_FORMATS = [f"{d} {t}" for d in DATE_FORMATS for t in ("%H:%M", "%H:%M:%S")]

# 受信日時の一覧を取るときに、1回のFETCHでまとめる件数
HEADER_BATCH = 500


# ---------------------------------------------------------------- 1. ユーザーの入力
def input_number(prompt: str, choices) -> int:
    """choices にある番号が入力されるまで聞き直す。"""
    while True:
        value = input(prompt).strip()
        if value.isdecimal() and int(value) in choices:
            return int(value)
        print("一覧にある番号を入力してください。")


def input_mode() -> int:
    """1: 良性メール / 2: 迷惑メール"""
    print("--- 取得するメール ---")
    print("  1: 良性メール（自分のメールアドレスから）")
    print("  2: 迷惑メール（meiwakumail.jp から）")
    return input_number("番号を入力: ", (1, 2))


def input_category() -> tuple[int, str, str]:
    """大分類 -> 小分類の順に番号で選ぶ。(大分類の番号, 小分類名, URLのslug) を返す。"""
    print("--- 大分類 ---")
    for genre_id, (name, _) in CATEGORIES.items():
        print(f"  {genre_id:2d}: {name}")
    genre_id = input_number("大分類の番号: ", CATEGORIES)

    genre_name, items = CATEGORIES[genre_id]
    print(f"--- 小分類（{genre_name}） ---")
    for number, (name, _) in enumerate(items, start=1):
        print(f"  {number:2d}: {name}")
    name, slug = items[input_number("小分類の番号: ", range(1, len(items) + 1)) - 1]
    return genre_id, name, slug


def input_limit() -> int:
    """今回新しく保存する件数。空欄なら DEFAULT_LIMIT。"""
    while True:
        value = input(f"取得件数（空欄なら {config.DEFAULT_LIMIT} 件）: ").strip()
        if not value:
            return config.DEFAULT_LIMIT
        if value.isdecimal() and int(value) > 0:
            return int(value)
        print("エラー: 1以上の整数で入力してください。")


def parse_start_at(value: str) -> datetime | None:
    """入力文字列を日時にする。日付だけならその日の 23:59:59。読めなければ None。"""
    value = " ".join(unicodedata.normalize("NFKC", value).split())   # 全角入力も受け付ける
    for fmt in DATETIME_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.combine(datetime.strptime(value, fmt).date(), time(23, 59, 59))
        except ValueError:
            pass
    return None


def input_start_at(earliest: date | None = None) -> datetime:
    """取得を開始する受信日時（日本時間）。ここから古い方へさかのぼる。earliest より前はエラー。"""
    latest = datetime.combine(config.MAX_START_DATE, time(23, 59, 59))
    print("指定した受信日時から、古い方へさかのぼって取得します。")
    print("  入力例: 2026-10-01 または 2026-10-01 18:30")
    while True:
        value = input(f"開始する受信日時（空欄なら {config.MAX_START_DATE}）: ").strip()
        if not value:
            return latest
        start_at = parse_start_at(value)
        if start_at is None:
            print("エラー: 日時の形式が正しくありません。")
        elif start_at > latest:
            print(f"エラー: {config.MAX_START_DATE} より後の日時は指定できません。")
        elif earliest and start_at.date() < earliest:
            print(f"エラー: {earliest} より前の日時は指定できません。")
        else:
            return start_at


def input_worker_id(workers: dict[int, str]) -> int:
    print("--- 作業者一覧 ---")
    for worker_id, name in workers.items():
        print(f"  {worker_id}: {name}")
    while True:
        value = input("作業者IDを入力: ").strip()
        if value.isdecimal() and int(value) in workers:
            print(f"作業者: {workers[int(value)]}")
            return int(value)
        print("一覧にあるIDを入力してください。")


def input_account() -> tuple[str, str, str]:
    """(メールアドレス, プロバイダ名, パスワード) を返す。"""
    while True:
        address = input("メールアドレス: ").strip()
        provider = detect_provider(address)
        if provider:
            break
        print("対応しているのは icloud / gmail / yahoo のアドレスです。")

    print(config.PROVIDERS[provider]["hint"])
    password = getpass("パスワード（画面には表示されません）: ")
    if provider == "gmail":
        password = password.replace(" ", "")      # 4文字区切りで貼り付けてもよい
    return address, provider, password


def input_blacklist() -> set[str]:
    print("除外する送信元アドレスを1件ずつ入力してください（q で終了）")
    blacklist = set()
    while True:
        value = input("  除外アドレス: ").strip().lower()
        if value == "q":
            return blacklist
        if "@" in value:
            blacklist.add(value)
        elif value:
            print("  メールアドレスの形式で入力してください。")


# ---------------------------------------------------------------- 2. プロバイダごとの分岐
def detect_provider(address: str) -> str | None:
    local, separator, domain = address.rpartition("@")
    if not (local and separator):
        return None
    return config.PROVIDER_DOMAINS.get(domain.lower())


def connect_imap(address: str, provider: str, password: str) -> imaplib.IMAP4:
    settings = config.PROVIDERS[provider]
    # iCloudとYahooは「@より前だけ」がログイン名になる場合がある
    usernames = [address]
    if provider != "gmail":
        usernames.append(address.rpartition("@")[0])

    last_error = None
    for username in usernames:
        # ssl_contextを渡さないと、imaplibはサーバ証明書を検証しない
        imap = imaplib.IMAP4_SSL(
            settings["host"], settings["port"],
            ssl_context=ssl.create_default_context(), timeout=60,
        )
        try:
            imap.login(username, password)
            return imap
        except imaplib.IMAP4.error as error:
            last_error = error
            imap.shutdown()
    raise last_error


# ---------------------------------------------------------------- 3. 指定日時以前のメールを新しい順に取得
def imap_date(day: date) -> str:
    return f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year}"


def search_uids(imap: imaplib.IMAP4, start_at: datetime) -> list[bytes]:
    """
    開始日時より前の候補をサーバ側で絞り込む。

    SEARCHはサーバの受信日（日付のみ）で判定するので余裕を持たせ、
    正確な判定は後でReceivedの日時を使って行う。
    """
    before = imap_date(start_at.date() + timedelta(days=3))
    status, data = imap.uid("SEARCH", None, "BEFORE", before)
    if status != "OK":
        raise imaplib.IMAP4.error(f"検索に失敗しました: {data}")
    return data[0].split() if data and data[0] else []


def parse_internal_date(meta: bytes) -> datetime | None:
    found = re.search(rb'INTERNALDATE "([^"]+)"', meta)
    if not found:
        return None
    try:
        return datetime.strptime(found.group(1).decode().strip(), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None


def fetch_received_dates(imap: imaplib.IMAP4, uids: list[bytes]) -> dict[bytes, datetime | None]:
    """
    {UID: 受信日時} を返す。本文は取らず、Receivedヘッダだけをまとめて取得する。

    UIDの順番は受信日時の順とは限らないので、先に日時を調べて並べ替える。
    """
    dates = {}
    for start in range(0, len(uids), HEADER_BATCH):
        status, data = imap.uid(
            "FETCH", b",".join(uids[start:start + HEADER_BATCH]),
            "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (RECEIVED)])")
        if status != "OK":
            raise imaplib.IMAP4.error(f"受信日時を取得できません: {data}")

        records = []                              # 1通ごとの [付加情報, ヘッダ]
        for item in data:
            if isinstance(item, tuple):
                records.append([item[0], item[1]])
            elif isinstance(item, bytes) and records:
                records[-1][0] += b" " + item     # UIDがヘッダの後ろに来る場合
        for meta, header in records:
            found = re.search(rb"\bUID (\d+)", meta)
            if found:
                dates[found.group(1)] = get_received_at(
                    message_from_bytes(header), parse_internal_date(meta))
    return dates


def fetch_raw(imap: imaplib.IMAP4, uid: bytes) -> tuple[bytes | None, datetime | None]:
    """1通分の生データとINTERNALDATEを返す。"""
    # BODY.PEEK[] は既読にしない。iCloudはRFC822指定だと本文を返さない
    status, data = imap.uid("FETCH", uid, "(INTERNALDATE BODY.PEEK[])")
    if status != "OK":
        return None, None

    raw, meta = None, b""
    for item in data:
        if isinstance(item, tuple):
            meta += item[0]
            raw = item[1]
        elif isinstance(item, bytes):
            meta += b" " + item                   # INTERNALDATEが本文の後ろに来る場合
    return raw, parse_internal_date(meta)


def process_mail(imap, conn, uid: bytes, worker_id: int, mail_source_id: int,
                 blacklist: set[str]) -> str:
    """1通を処理して、結果の種類（collect の count のキー）を返す。"""
    raw, internal_date = fetch_raw(imap, uid)
    if raw is None:
        return "失敗"

    # 4. HTMLかどうかの分岐とタグ除去は parse_mail の中で行う
    mail = parse_mail(raw, internal_date)

    if (mail["from_address"] or "").lower() in blacklist:
        return "ブラックリスト"

    mail["mail_source_id"] = mail_source_id
    # GiNZAの解析は重いので、登録済みのメールは分類より前に弾く
    if db_saver.mail_exists(conn, mail):
        return "登録済み"

    mail["malicious_label"] = 0
    mail["extracted_by"] = worker_id
    # 5. 送信元ジャンルの分類
    mail["source_genre_id"] = sender_classifier.classify_sender(mail)
    # 6. 要件ジャンルの分類
    mail["requirement_genre_id"] = requirement_classifier.classify_requirement(mail)
    # 7. DBに保存（mails）と、個人情報・固有名詞の除去（processed_mails）。
    #    除去（正規表現 -> GiNZA）を先に終わらせてから、1つのトランザクションで両方に保存する。
    #    除去で失敗したメールは mails にも残らないので、もう一度実行すれば取り込み直せる。
    cleaned = pii_remover.remove_mail(mail)
    db_saver.save_mail(conn, mail, cleaned)
    return "保存"


def select_mailbox(imap, mailbox: str) -> bool:
    status, data = imap.select(f'"{mailbox}"', readonly=True)
    if status != "OK":
        print(f"フォルダを開けません: {mailbox} {data}")
    return status == "OK"


def list_candidates(imap, start_at: datetime) -> list[tuple[datetime, str, bytes]]:
    """開始日時以前のメールを (受信日時, フォルダ, UID) の新しい順で返す。"""
    candidates = []
    for mailbox in config.MAILBOXES:
        if not select_mailbox(imap, mailbox):
            continue
        uids = search_uids(imap, start_at)
        print(f"{mailbox}: 受信日時を確認しています（{len(uids)} 件）...")
        for uid, received_at in fetch_received_dates(imap, uids).items():
            if received_at is not None and received_at <= start_at:
                candidates.append((received_at, mailbox, uid))
    candidates.sort(key=lambda c: (c[0], int(c[2])), reverse=True)
    return candidates


def collect(imap, conn, worker_id: int, mail_source_id: int, blacklist: set[str],
            start_at: datetime, limit: int) -> dict[str, int]:
    """
    新しく limit 件保存するまで、新しい順に処理する。

    登録済み・ブラックリストのメールは件数に数えないので、
    同じ条件で再実行すると、続きの（より古い）メールが追加される。
    """
    count = {"保存": 0, "登録済み": 0, "ブラックリスト": 0, "失敗": 0}
    candidates = list_candidates(imap, start_at)
    selected = None
    oldest = None                                 # 今回保存した中で一番古い受信日時

    for number, (received_at, mailbox, uid) in enumerate(candidates, start=1):
        try:
            if mailbox != selected:
                if not select_mailbox(imap, mailbox):
                    continue
                selected = mailbox
            result = process_mail(imap, conn, uid, worker_id, mail_source_id, blacklist)
            count[result] += 1
            if result == "保存":
                oldest = received_at
        except (imaplib.IMAP4.abort, OSError):
            # 通信が切れた場合は続けられないので中断する
            print(f"\n通信が切れました。残り {limit - count['保存']} 件は、"
                  "件数を指定してもう一度実行してください。")
            print(f"\n通信が切れました（{type(error).__name__}: {error}）。…")
            break
        except Exception as error:                # 1通の不具合で全体を止めない
            count["失敗"] += 1
            print(f"\n  UID {uid.decode()} を処理できません: {type(error).__name__}: {error}")

        done = count["保存"] >= limit
        if done or number % 20 == 0 or number == len(candidates):
            print(f"\r  保存 {count['保存']}/{limit} 件（確認 {number} 通）", end="", flush=True)
        if done:
            break
    else:
        if count["保存"] < limit:
            print(f"\n指定した日時以前のメールをすべて確認しました（新規は {count['保存']} 件）。")
    print()
    if oldest:
        print(f"今回保存した中で一番古い受信日時: {oldest}")
    return count


def run_benign(conn, workers: dict[int, str], worker_id: int,
               start_at: datetime, limit: int) -> None:
    """良性メール: 自分のメールボックスからIMAPで取得する。"""
    address, provider, password = input_account()
    blacklist = input_blacklist()

    try:
        imap = connect_imap(address, provider, password)
    except UnicodeEncodeError:
        sys.exit("パスワードに全角文字が含まれています。")
    except imaplib.IMAP4.error as error:
        sys.exit(f"ログインできません: {error}\n{config.PROVIDERS[provider]['hint']}")
    except OSError as error:
        sys.exit(f"メールサーバに接続できません: {error}")

    try:
        # 宛先（to_address）は、取得先のメールアドレス（抽出元）として登録する
        mail_source_id = db_saver.get_or_create_mail_source(
            conn, worker_id, workers[worker_id], address, config.PROVIDERS[provider]["label"])

        print(f"取得条件: {start_at} 以前を新しい順に {limit} 件")
        try:
            count = collect(imap, conn, worker_id, mail_source_id, blacklist, start_at, limit)
        except (imaplib.IMAP4.error, OSError) as error:
            sys.exit(f"メールの一覧を取得できません: {error}")
        print_result(count)
    finally:
        try:
            imap.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def run_spam(conn, worker_id: int, start_at: datetime, limit: int) -> None:
    """迷惑メール: 選んだ項目のメールを meiwakumail.jp から取得する。"""
    genre_id, name, slug = input_category()
    print(f"取得条件: {name} の {start_at} 以前（{config.SPAM_OLDEST_DATE} まで）を新しい順に {limit} 件")
    print("サーバに負荷をかけないよう間隔を空けるので、時間がかかります（Ctrl+C で中断できます）。")
    print_result(spam_fetcher.collect(conn, worker_id, genre_id, slug, start_at, limit))


def print_result(count: dict[str, int]) -> None:
    print("結果: " + " / ".join(f"{key} {value}件" for key, value in count.items()))


def main() -> None:
    try:
        conn = db_saver.connect()
    except (sqlite3.Error, OSError) as error:     # OSError: schema.sql が読めない場合など
        sys.exit(f"DBを開けません: {error}")

    try:
        workers = db_saver.get_workers(conn)
        if not workers:
            sys.exit("workers テーブルが空です。schema.sql の内容を確認してください。")

        # 入力の後で失敗すると手間なので、GiNZAの準備は先に済ませる
        print(f"GiNZA ({config.GINZA_MODEL}) を読み込んでいます...")
        try:
            ginza_nlp.load_model()
        except RuntimeError as error:
            sys.exit(str(error))
        ginza_labels = db_saver.load_ginza_labels(conn)
        sender_classifier.setup(db_saver.load_companies(conn), ginza_labels)
        pii_remover.setup(ginza_labels, db_saver.load_entity_labels(conn))

        mode = input_mode()
        limit = input_limit()
        start_at = input_start_at(config.SPAM_OLDEST_DATE if mode == 2 else None)
        worker_id = input_worker_id(workers)
        if mode == 1:
            run_benign(conn, workers, worker_id, start_at, limit)
        else:
            run_spam(conn, worker_id, start_at, limit)
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\n中断しました。")
