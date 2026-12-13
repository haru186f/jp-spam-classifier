"""
メール取得モジュール（実行するのはこのファイル）

    python mail_fetcher.py
"""
import imaplib
import re
import ssl
import sys
from datetime import date, datetime, timedelta
from getpass import getpass

import mysql.connector

import config
import db_saver
from mail_parser import parse_mail
from requirement_classifier import classify_requirement
from sender_classifier import classify_sender

# 1年分のSEARCH結果は1行が長くなるので、imaplibの上限を広げる
imaplib._MAXLINE = 10_000_000

# strftime("%b") はOSの言語設定に左右されるため、月名は自前で持つ
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


# ---------------------------------------------------------------- 1. ユーザーの入力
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


# ---------------------------------------------------------------- 3. 期間内のメールを取得
def imap_date(day: date) -> str:
    return f"{day.day:02d}-{MONTHS[day.month - 1]}-{day.year}"


def search_uids(imap: imaplib.IMAP4) -> list[bytes]:
    """
    期間内の候補をサーバ側で絞り込む。

    SEARCHはサーバの受信日（日付のみ）で判定するので前後に余裕を持たせ、
    正確な判定は後でReceivedの日時を使って行う。
    """
    since = imap_date(config.START_DATE - timedelta(days=2))
    before = imap_date(config.END_DATE + timedelta(days=3))
    status, data = imap.uid("SEARCH", None, "SINCE", since, "BEFORE", before)
    if status != "OK":
        raise imaplib.IMAP4.error(f"検索に失敗しました: {data}")
    return data[0].split() if data and data[0] else []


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

    internal_date = None
    found = re.search(rb'INTERNALDATE "([^"]+)"', meta)
    if found:
        try:
            internal_date = datetime.strptime(
                found.group(1).decode().strip(), "%d-%b-%Y %H:%M:%S %z")
        except ValueError:
            pass
    return raw, internal_date


def in_period(received_at: datetime | None) -> bool:
    return received_at is not None and config.START_DATE <= received_at.date() <= config.END_DATE


def collect(imap, conn, worker_id: int, blacklist: set[str]) -> dict[str, int]:
    count = {"保存": 0, "登録済み": 0, "ブラックリスト": 0, "期間外": 0, "失敗": 0}

    for mailbox in config.MAILBOXES:
        status, data = imap.select(f'"{mailbox}"', readonly=True)
        if status != "OK":
            print(f"フォルダを開けません: {mailbox} {data}")
            continue
        uids = search_uids(imap)
        print(f"{mailbox}: 候補 {len(uids)} 件")

        for number, uid in enumerate(uids, start=1):
            try:
                raw, internal_date = fetch_raw(imap, uid)
                if raw is None:
                    count["失敗"] += 1
                    continue

                # 4. HTMLかどうかの分岐とタグ除去は parse_mail の中で行う
                mail = parse_mail(raw, internal_date)

                if not in_period(mail["received_at"]):
                    count["期間外"] += 1
                    continue
                if (mail["from_address"] or "").lower() in blacklist:
                    count["ブラックリスト"] += 1
                    continue

                mail["malicious_label"] = 0
                mail["extracted_by"] = worker_id
                # 5. 送信元ジャンルの分類
                mail["company_genre_id"] = classify_sender(mail)
                # 6. 要件ジャンルの分類
                mail["requirement_genre_id"] = classify_requirement(mail)
                # 7. DBに保存
                saved = db_saver.save_mail(conn, mail)
                count["保存" if saved else "登録済み"] += 1

            except (imaplib.IMAP4.abort, OSError):
                # 通信が切れた場合は続けられないので中断する
                print(f"\n通信が切れました（{number}件目）。もう一度実行すると続きが保存されます。")
                return count
            except Exception as error:            # 1通の不具合で全体を止めない
                count["失敗"] += 1
                print(f"\n  UID {uid.decode()} を処理できません: {type(error).__name__}: {error}")

            if number % 20 == 0 or number == len(uids):
                print(f"\r  {number}/{len(uids)} 件処理", end="", flush=True)
        print()
    return count


def main() -> None:
    try:
        conn = db_saver.connect()
    except mysql.connector.Error as error:
        sys.exit(f"DBに接続できません: {error}")

    imap = None
    try:
        worker_id = input_worker_id(db_saver.get_workers(conn))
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

        print(f"取得期間: {config.START_DATE} 〜 {config.END_DATE}")
        count = collect(imap, conn, worker_id, blacklist)
        print("結果: " + " / ".join(f"{key} {value}件" for key, value in count.items()))
    finally:
        if imap is not None:
            try:
                imap.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\n中断しました。")
