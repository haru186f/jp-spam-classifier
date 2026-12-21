"""
迷惑メール取得モジュール（迷惑メール.jp を BeautifulSoup で読む）。

ふだんは mail_fetcher.py から呼ばれる。読み取り結果だけを確かめたいとき（DBには保存しない）:

    python spam_fetcher.py https://meiwakumail.jp/mail/83950/

サーバに負荷をかけないように、1件ずつ順番に、間隔を空けてアクセスする。
本文に書かれたURLには一切アクセスしない。
"""
import random
import re
import sys
import time
from datetime import datetime
from typing import Iterator
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

import config
import db_saver
import pii_remover
import requirement_classifier
import sender_classifier
from mail_parser import extract_address, html_to_text

# 一覧の1行は「2026/12/14 19:11件名」
LIST_ITEM_RE = re.compile(r"^\s*(\d{4}/\d{1,2}/\d{1,2})\s*(\d{1,2}:\d{2})\s*(.*)$", re.S)
MAIL_PATH_RE = re.compile(r"/mail/\d+/?$")
RECEIVED_RE = re.compile(r"受信日時\s*[：:]\s*(\d{4}/\d{1,2}/\d{1,2})\s*(\d{1,2}:\d{2})")
SENDER_RE = re.compile(r"送信元\s*[：:]\s*([^\n]+)")
NO_SUBJECT_RE = re.compile(r"^[\[(（【]?\s*(?:件名なし|件名無し|なし|無題)\s*[\])）】]?$")
# 件名や本文に挟まれる、見えない文字（ゼロ幅文字・異体字セレクタなど）
INVISIBLE_RE = re.compile(
    "[\u00ad\u034f\u061c\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u2064"
    "\u2066-\u206f\ufe00-\ufe0f\ufeff\U000e0000-\U000e01ef]"
)
SECTION_MARK = "@@MW_SECTION@@"


class SiteError(Exception):
    """続けても意味がない、サイトへのアクセスの失敗（中断する）。"""


class ParseError(Exception):
    """ページから必要な項目を読み取れない。"""


# ---------------------------------------------------------------- サイトへのアクセス
class SiteClient:
    """前のアクセスから間隔を空けて、ページを1枚ずつ取得する。"""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = config.SPAM_USER_AGENT
        self._last = 0.0
        self._robots = None

    def _wait(self) -> None:
        interval = config.SPAM_INTERVAL + random.uniform(0, config.SPAM_JITTER)
        rest = self._last + interval - time.monotonic()
        if rest > 0:
            time.sleep(rest)

    def _request(self, url: str) -> requests.Response:
        self._wait()
        try:
            return self.session.get(url, timeout=config.SPAM_TIMEOUT)
        finally:
            self._last = time.monotonic()

    def _check_robots(self, url: str) -> None:
        """robots.txt で禁止されているURLは取得しない。"""
        if self._robots is None:
            try:
                response = self._request(urljoin(config.SPAM_BASE_URL, "/robots.txt"))
            except requests.RequestException as error:
                raise SiteError(f"サイトに接続できません: {error}") from error
            parser = RobotFileParser()
            if response.status_code == 200:
                parser.parse(response.content.decode("utf-8", "replace").splitlines())
            elif response.status_code == 404:          # robots.txt が無ければ制限なし
                parser.parse([])
            else:
                raise SiteError(f"robots.txt を確認できません（HTTP {response.status_code}）")
            self._robots = parser
        if not self._robots.can_fetch(config.SPAM_USER_AGENT, url):
            raise SiteError(f"robots.txt で禁止されています: {url}")

    def get(self, url: str) -> bytes | None:
        """ページの中身を返す。ページが無い（404）ときは None。"""
        self._check_robots(url)
        reason = ""
        for attempt in range(1, config.SPAM_RETRIES + 1):
            try:
                response = self._request(url)
            except requests.RequestException as error:
                reason = str(error)
                wait = 10 * attempt
            else:
                if response.status_code == 200:
                    return response.content
                if response.status_code == 404:
                    return None
                reason = f"HTTP {response.status_code}"
                if response.status_code != 429 and response.status_code < 500:
                    raise SiteError(f"アクセスできません（{reason}）: {url}")
                retry_after = response.headers.get("Retry-After", "")
                wait = int(retry_after) if retry_after.isdecimal() else 30 * attempt
            if attempt < config.SPAM_RETRIES:
                print(f"\n  {reason}。{wait}秒待って再試行します...")
                time.sleep(wait)
        raise SiteError(f"何度試しても取得できません（{reason}）: {url}")


# ---------------------------------------------------------------- HTMLの読み取り
def _soup(html: bytes) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser", from_encoding="utf-8")


def _subject(text: str) -> str | None:
    text = re.sub(r"[ \t\r\n]+", " ", text).strip()
    return None if not text or NO_SUBJECT_RE.match(text) else text


def _datetime(day: str, clock: str) -> datetime:
    return datetime.strptime(f"{day} {clock}", "%Y/%m/%d %H:%M")


def parse_list(html: bytes, page_url: str) -> list[tuple[datetime, str | None, str]]:
    """一覧ページから、迷惑メールの (受信日時, 件名, URL) を掲載順に返す（SMS・電話は除く）。"""
    items = []
    for a in _soup(html).find_all("a", href=True):
        url = urljoin(page_url, a["href"])
        found = LIST_ITEM_RE.match(a.get_text())
        if not (found and MAIL_PATH_RE.search(url)):
            continue
        day, clock, title = found.groups()
        try:
            items.append((_datetime(day, clock), _subject(title), url))
        except ValueError:
            continue
    return items


def parse_detail(html: bytes) -> dict:
    """
    詳細ページから1通を読み取る。

    1ページに複数のメールが載っている場合は、最初の1通だけを使う。
    ページは「h1: 件名」「h2: 受信日時」「送信元：…」「本文」の順。次の h2 の手前までが1通。
    """
    soup = _soup(html)
    h1 = soup.find("h1")
    if h1 is None:
        raise ParseError("件名（h1）がありません")
    subject = _subject(h1.get_text())

    for heading in soup.find_all("h2"):
        heading.insert_before(SECTION_MARK)
    sections = html_to_text(str(soup)).split(SECTION_MARK)
    section = next((s.strip() for s in sections[1:] if s.strip().startswith("受信日時")), None)
    if section is None:
        raise ParseError("受信日時の見出しがありません")

    received = RECEIVED_RE.search(section)
    if received is None:
        raise ParseError("受信日時を読み取れません")
    sender = SENDER_RE.search(section, received.end())
    if sender is None:
        raise ParseError("送信元を読み取れません")
    body = section[sender.end():].strip()
    if not body:
        raise ParseError("本文がありません")

    return {
        "subject": subject,
        "body": body,
        "from_address": extract_address(sender.group(1)),
        "received_at": _datetime(*received.groups()),
    }


# ---------------------------------------------------------------- 一覧をたどる
def iter_list(client: SiteClient, slug: str, start_at: datetime,
              oldest: datetime) -> Iterator[tuple[datetime, str | None, str]]:
    """一覧を1ページ目から順に読み、oldest 以上 start_at 以下のメールを返す。"""
    seen: set[str] = set()                          # 取得中に新着があると、次のページに同じ行が出る
    base = urljoin(config.SPAM_BASE_URL, f"/keywords/{slug}/")
    page = 1
    while True:
        url = base if page == 1 else f"{base}page/{page}/"
        html = client.get(url)
        items = parse_list(html, url) if html is not None else []
        if page == 1 and not items:
            raise SiteError("一覧を読み取れません（URLかサイトの構造が変わった可能性があります）。")
        new_items = [item for item in items if item[2] not in seen]
        if not new_items:
            return                                  # 最後のページまで読んだ
        for item in new_items:
            seen.add(item[2])
            if oldest <= item[0] <= start_at:
                yield item
        if all(item[0] < oldest for item in new_items):
            return
        print(f"\r  一覧 {page} ページ目まで確認（{new_items[-1][0]:%Y-%m-%d}）", end="", flush=True)
        page += 1


# ---------------------------------------------------------------- 保存
def _save(conn, mail: dict) -> None:
    """分類して mails に、個人情報・固有名詞を除去して processed_mails に保存する。"""
    print(f"件名: {mail['subject']}")
    
    mail["source_genre_id"] = sender_classifier.classify_sender(mail)
    print("送信元ジャンルの分類が終わりました")

    # 見えない文字で単語が分断されるとキーワードに一致しないので、分類にだけ取り除いた文字列を使う
    plain = {
        "subject": INVISIBLE_RE.sub("", mail["subject"] or ""),
        "body": INVISIBLE_RE.sub("", mail["body"]),
    }
    print(f"要件ジャンルの分類を始めます。")
    mail["requirement_genre_id"] = requirement_classifier.classify_requirement(plain)
    print(f"要件ジャンルの分類が終わりました。要件:{mail['requirement_genre_id']}")

    cleaned = pii_remover.remove_mail(mail)
    db_saver.save_mail(conn, mail, cleaned)


def collect(conn, worker_id: int, genre_id: int, slug: str,
            start_at: datetime, limit: int) -> dict[str, int]:
    """
    選んだ項目のメールを、start_at から古い方へ、新しく limit 件保存するまで取得する。

    登録済みのメールは件数に数えないので、同じ条件で再実行すると続きが追加される。
    """
    client = SiteClient()
    mail_source_id = db_saver.get_or_create_site_source(conn)
    oldest_allowed = datetime.combine(config.SPAM_OLDEST_DATE, datetime.min.time())
    count = {"保存": 0, "登録済み": 0, "失敗": 0}
    failures_in_a_row = 0
    oldest = None

    try:
        for listed_at, listed_subject, url in iter_list(client, slug, start_at, oldest_allowed):
            # 一覧の件名と日時が登録済みなら、詳細ページにはアクセスしない
            if db_saver.site_mail_listed(conn, mail_source_id, listed_subject, listed_at):
                count["登録済み"] += 1
                continue
            try:
                html = client.get(url)
                if html is None:
                    raise ParseError("ページがありません")
                mail = parse_detail(html)
                mail.update(malicious_label=1, mail_source_id=mail_source_id,
                            extracted_by=worker_id, site_genre_id=genre_id)
                if not oldest_allowed <= mail["received_at"] <= start_at:
                    raise ParseError(f"受信日時が一覧と合いません: {mail['received_at']}")
                if db_saver.site_mail_exists(conn, mail):
                    count["登録済み"] += 1
                else:
                    _save(conn, mail)
                    count["保存"] += 1
                    oldest = mail["received_at"]
                failures_in_a_row = 0
            except SiteError:
                raise
            except Exception as error:              # 1通の不具合で全体を止めない
                count["失敗"] += 1
                failures_in_a_row += 1
                print(f"\n  {url} を処理できません: {type(error).__name__}: {error}")
                if failures_in_a_row >= config.SPAM_MAX_FAILURES:
                    raise SiteError("失敗が続いたので中断します。サイトの構造を確認してください。")

            print(f"\r  保存 {count['保存']}/{limit} 件{' ' * 30}\n\n", end="", flush=True)
            if count["保存"] >= limit:
                break
        else:
            print(f"\n対象のメールをすべて確認しました（新規は {count['保存']} 件）。")
    except SiteError as error:
        print(f"\n{error}")
    print()
    if oldest:
        print(f"今回保存した中で一番古い受信日時: {oldest}")
    return count


# ---------------------------------------------------------------- 読み取りの確認用
def main() -> None:
    if len(sys.argv) != 2 or not sys.argv[1].startswith(config.SPAM_BASE_URL):
        sys.exit(f"使い方: python spam_fetcher.py {config.SPAM_BASE_URL}mail/<番号>/")
    url = sys.argv[1]
    try:
        html = SiteClient().get(url)
        if html is None:
            sys.exit("ページがありません。")
        if MAIL_PATH_RE.search(url):
            for key, value in parse_detail(html).items():
                print(f"----- {key} -----\n{value}")
        else:
            for received_at, subject, link in parse_list(html, url):
                print(received_at, subject, link)
    except (SiteError, ParseError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
