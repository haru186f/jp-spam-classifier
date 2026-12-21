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
import os
import json
import random
import hashlib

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

START_AT_FILE = "./db/start_at_config.json"
CANDIDATE_DIR = "./db"
BLACKLIST_FILE = "./db/blacklist_config.txt"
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
        value = input(f"取得件数（良性メールなら好きな数値を，迷惑メールなら999999を入力）: ").strip()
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

def input_start_at(mode: int, earliest: date | None = None) -> datetime:
    """取得を開始する受信日時（日本時間）。ここから古い方へさかのぼる。"""

    MODE_LABELS = {
        1: "良性メールの開始日時",
        2: "迷惑メールの開始日時"
    }

    if mode not in MODE_LABELS:
        raise ValueError("mode は 1 または 2 を指定してください。")

    latest = datetime.combine(config.MAX_START_DATE, time(23, 59, 59))
    target_label = MODE_LABELS[mode]

    print("指定した受信日時から、古い方へさかのぼって取得します。")
    print("  入力例: 2026-10-01 または 2026-10-01 18:30")

    # 初期データ
    records = {
        label: ""
        for label in MODE_LABELS.values()
    }

    # 保存済みの日時を読み込み
    if os.path.exists(START_AT_FILE):
        with open(START_AT_FILE, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue

                try:
                    label, value = json.loads(line)
                    if label in records:
                        records[label] = value
                except (json.JSONDecodeError, ValueError):
                    print("警告: 設定ファイルに不正な行があります。")

    # modeに対応する日時を取得
    value = records[target_label]

    if value:
        start_at = parse_start_at(value)

        if start_at is not None:
            if start_at <= latest and (
                earliest is None or start_at.date() >= earliest
            ):
                return start_at

        print("保存されている日時が無効です。再入力してください。")

    # 日時を入力
    while True:
        value = input(
            f"開始する受信日時（新しい順で取得した最も古いメールの受信日時を入力）: "
        ).strip()

        if not value:
            start_at = latest
        else:
            start_at = parse_start_at(value)

        if start_at is None:
            print("エラー: 日時の形式が正しくありません。")
        elif start_at > latest:
            print(f"エラー: {config.MAX_START_DATE} より後の日時は指定できません。")
        elif earliest and start_at.date() < earliest:
            print(f"エラー: {earliest} より前の日時は指定できません。")
        else:
            # 対象の日時だけ更新
            records[target_label] = start_at.strftime("%Y-%m-%d %H:%M:%S")

            # ファイル全体を保存
            with open(START_AT_FILE, "w", encoding="utf-8") as f:
                for label, saved_value in records.items():
                    f.write(json.dumps(
                        [label, saved_value],
                        ensure_ascii=False
                    ) + "\n")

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

    # 既存のブラックリストを読み込み
    if os.path.exists(BLACKLIST_FILE):
        with open(BLACKLIST_FILE, "r", encoding="utf-8") as f:
            for line in f:
                value = line.strip().lower()
                if value:
                    blacklist.add(value)

    # 新しいアドレスを入力
    while True:
        value = input("  除外アドレス: ").strip().lower()
        if value == "q":
            break
        if "@" in value and " " not in value:
            blacklist.add(value)
        elif value:
            print("  メールアドレスの形式で入力してください。")

    # ブラックリストを保存（上書き）
    with open(BLACKLIST_FILE, "w", encoding="utf-8") as f:
        for address in sorted(blacklist):
            f.write(address + "\n")

    print(f"\nブラックリストを保存しました（{len(blacklist)} 件）")

    return blacklist


def confirm_input(count, period, blacklist):
    width = 60
    indent = 21
    item_width = 20  # ブラックリスト1項目の表示幅

    print("\n")
    print(f"{'件数':<18} | {count} 件")
    print(f"{'期間':<18} | {period}")

    print(f"{'ブラックリスト':<18} | ", end="")

    if not blacklist:
        print("なし")
    else:
        current_width = 0
        for item in blacklist:
            text = f"{item:<{item_width}}"

            if current_width + item_width > width - indent:
                print()
                print(" " * indent, end="")
                current_width = 0

            print(text, end="")
            current_width += item_width

        print()

    print()

    answer = input("この内容でよろしいですか？ [Y / その他]: ")

    return answer.strip().upper() == "Y"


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
        print("ブラックリストに登録されたメールでした")
        return "ブラックリスト"

    mail["mail_source_id"] = mail_source_id
    # GiNZAの解析は重いので、登録済みのメールは分類より前に弾く
    if db_saver.mail_exists(conn, mail):
        print("登録済みでした")
        return "登録済み"

    mail["malicious_label"] = 0
    mail["extracted_by"] = worker_id
    # 5. 送信元ジャンルの分類
    print(f"件名: {mail['subject']}, 受信日時: {mail['received_at']}")
    mail["source_genre_id"] = sender_classifier.classify_sender(mail)
    print("送信元ジャンルの分類が終わりました")
    # 6. 要件ジャンルの分類
    print(f"要件ジャンルの分類を始めます。")
    mail["requirement_genre_id"] = requirement_classifier.classify_requirement(mail)
    print(f"要件ジャンルの分類が終わりました。要件:{mail['requirement_genre_id']}")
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

def get_candidate_file(account_key: str) -> str:
    """account_key に対応する候補メール保存ファイルのパスを返す。"""
    # account_key はメールアドレスから生成した SHA-256 の16進文字列。
    # ファイル名にそのまま使う前に形式を検証し、パス traversal を防ぐ。
    if not isinstance(account_key, str) or not re.fullmatch(r"[0-9a-f]{64}", account_key):
        raise ValueError("account_key は64文字の小文字16進SHA-256文字列である必要があります。")

    return os.path.join(CANDIDATE_DIR, f"candidate_{account_key}.json")


def load_candidates(account_key: str, start_at: datetime) -> list[tuple[datetime, str, bytes]] | None:
    """指定アカウントの保存済み候補メールを読み込む。取得条件が異なる場合はNoneを返す。"""
    candidate_file = get_candidate_file(account_key)

    if not os.path.exists(candidate_file):
        return None

    try:
        with open(candidate_file, "r", encoding="utf-8") as f:
            data = json.load(f)

        # 取得条件の照合。アカウントキーはファイル単位・データ単位の両方で確認する。
        if (
            data["account_key"] != account_key
            or data["start_at"] != start_at.isoformat()
            or data["mailboxes"] != list(config.MAILBOXES)
        ):
            return None

        candidates = [
            (
                datetime.fromisoformat(item["received_at"]),
                item["mailbox"],
                item["uid"].encode("ascii")
            )
            for item in data["candidates"]
        ]

        candidates.sort(
            key=lambda c: (c[0], int(c[2])),
            reverse=True
        )

        print(f"保存済みの候補メールを読み込みました（{len(candidates)} 件）")
        return candidates

    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        print("警告: 保存データが無効です。再取得します。")
        return None


def save_candidates(
    account_key: str,
    candidates: list[tuple[datetime, str, bytes]],
    start_at: datetime
) -> None:
    """指定アカウント専用の候補ファイルに、未処理候補を保存する。"""
    candidate_file = get_candidate_file(account_key)

    data = {
        "account_key": account_key,
        "start_at": start_at.isoformat(),
        "mailboxes": list(config.MAILBOXES),
        "candidates": [
            {
                "received_at": received_at.isoformat(),
                "mailbox": mailbox,
                "uid": uid.decode("ascii")
            }
            for received_at, mailbox, uid in candidates
        ]
    }

    with open(candidate_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)

def list_candidates(imap, account_key: str, start_at: datetime) -> list[tuple[datetime, str, bytes]]:
    """開始日時以前のメールを (受信日時, フォルダ, UID) の新しい順で返す。"""

    # 保存済みデータの読み込み
    candidates = load_candidates(account_key, start_at)

    if candidates is not None:
        return candidates

    # IMAPから候補メールを取得
    candidates = []

    for mailbox in config.MAILBOXES:
        if not select_mailbox(imap, mailbox):
            continue

        uids = search_uids(imap, start_at)
        print(f"{mailbox}: 受信日時を確認しています（{len(uids)} 件）...")

        for uid, received_at in fetch_received_dates(imap, uids).items():
            if received_at is not None and received_at <= start_at and received_at >= datetime.combine(config.SPAM_OLDEST_DATE, datetime.min.time()):
                candidates.append((received_at, mailbox, uid))
        else:
            print(f"候補メールは{len(candidates)}件です")
    candidates.sort(
        key=lambda c: (c[0], int(c[2])),
        reverse=True
    )

    return candidates

def collect(imap, conn, worker_id: int, mail_source_id: int, blacklist: set[str],
            start_at: datetime, limit: int, account_key: str) -> dict[str, int]:
    """
    新しく limit 件保存するまで、ランダムな順番で処理する。

    登録済み・ブラックリストのメールは件数に数えない。
    """

    count = {"保存": 0, "登録済み": 0, "ブラックリスト": 0, "失敗": 0}
    candidates = list_candidates(imap, account_key, start_at)

    total = len(candidates)
    selected = None
    oldest = None
    current = None

    try:
        for number in range(total):
            # ランダムに1件取り出して削除
            current = candidates.pop(random.randrange(len(candidates)))
            received_at, mailbox, uid = current

            try:
                if mailbox != selected:
                    if not select_mailbox(imap, mailbox):
                        candidates.append(current)
                        current = None
                        print(f"\nフォルダを選択できません: {mailbox}")
                        break

                    selected = mailbox

                print(f"\n{count['保存']+1}件目の処理を始めます")

                result = process_mail(
                    imap, conn, uid, worker_id,
                    mail_source_id, blacklist
                )

                count[result] += 1

                if result == "保存":
                    oldest = received_at if oldest is None else min(oldest, received_at)

                # 処理完了したため、処理中のメールを解除
                current = None

                print(f"{count['保存']+1}件目の処理が完了しました")

            except (imaplib.IMAP4.abort, OSError):
                # 通信切断時は処理中のメールを戻す
                candidates.append(current)
                current = None

                print(
                    f"\n通信が切れました。残り {len(candidates)} 件は、"
                    "もう一度実行してください。"
                )
                break

            except Exception as error:
                count["失敗"] += 1
                candidates.append(current)
                current = None

                print(
                    f"\n  UID {uid.decode()} を処理できません: "
                    f"{type(error).__name__}: {error}"
                )

            done = count["保存"] >= limit
            checked = number + 1

            if done or checked % 20 == 0 or checked == total:
                print(
                    f"\r  保存 {count['保存']}/{limit} 件"
                    f"（確認 {checked}/{total} 通）",
                    end="",
                    flush=True
                )

            if done:
                break

        else:
            if count["保存"] < limit:
                print(
                    f"\n指定した日時以前のメールをすべて確認しました"
                    f"（新規は {count['保存']} 件）。"
                )

    except KeyboardInterrupt:
        # 処理中だったメールだけ候補に戻す
        if current is not None:
            candidates.append(current)

        print("\n\n処理を中断しました。候補メールを保存します...")
        save_candidates(account_key, candidates, start_at)
        raise

    print()

    # 残った候補を保存
    save_candidates(account_key, candidates, start_at)

    if oldest:
        print(f"今回保存した中で一番古い受信日時: {oldest}")

    return count

def run_benign(conn, workers: dict[int, str], worker_id: int,
               start_at: datetime, limit: int) -> None:
    """良性メール: 自分のメールボックスからIMAPで取得する。"""
    address, provider, password = input_account()
    blacklist = input_blacklist()

    if not confirm_input(limit, start_at, blacklist):
        sys.exit("入力がキャンセルされました。")

    try:
        imap = connect_imap(address, provider, password)
    except UnicodeEncodeError:
        sys.exit("パスワードに全角文字が含まれています。")
    except imaplib.IMAP4.error as error:
        sys.exit(f"ログインできません: {error}\n{config.PROVIDERS[provider]['hint']}")
    except OSError as error:
        sys.exit(f"メールサーバに接続できません: {error}")
    
    account_key = hashlib.sha256(address.lower().encode("utf-8")).hexdigest()

    try:
        # 宛先（to_address）は、取得先のメールアドレス（抽出元）として登録する
        mail_source_id = db_saver.get_or_create_mail_source(
            conn, worker_id, workers[worker_id], address, config.PROVIDERS[provider]["label"])

        print(f"取得条件: {start_at} 以前を新しい順に {limit} 件")
        try:
            count = collect(imap, conn, worker_id, mail_source_id, blacklist, start_at, limit, account_key)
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
        start_at = input_start_at(mode, config.SPAM_OLDEST_DATE if mode == 2 else None)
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
