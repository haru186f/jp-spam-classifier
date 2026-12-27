"""
迷惑メール.jp から、研究で使う小分類（spam_categories.py の項目すべて）のメールを取得するモジュール。

サイトへのアクセス（robots.txt の確認、3〜5秒の間隔、再試行）は spam_fetcher.SiteClient をそのまま使う。
spam_fetcher.collect と同じく1ページにつき1通だけを使うが、選び方が少し違う。

    ・1ページに複数の受信報告があるときは、期間内で一番新しい1通を使う
    ・一覧の日時は「一番新しい報告」の日時なので、期間の終わりより新しい日時のページも開いて確かめる
      （2026/12/14 のページに、期間内の 2026/12/06 の報告も載っていることがある）
"""
import re
from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup

import config
import db_saver
import spam_stats_db as db
from mail_parser import extract_address, html_to_text
from spam_categories import CATEGORIES
from spam_fetcher import ParseError, SiteClient, SiteError, _subject, parse_list

ALL_SERVICE_PATH = "/all-service/"
_KEYWORD_PATH_RE = re.compile(r"/keywords/([^/]+)/?$")
_MAIL_ID_RE = re.compile(r"/mail/(\d+)/?$")
_REPORT_ID_RE = re.compile(r"^mail-report-\d+$")


class Item(NamedTuple):
    slug: str
    name: str
    genre_id: int         # 大分類（送信元分類）


# ---------------------------------------------------------------- 項目（小分類）
def fetch_items(client: SiteClient) -> list[Item]:
    """
    spam_categories.py の項目を、書かれている順にすべて返す。

    https://meiwakumail.jp/all-service/ から消えた項目があれば、知らせて除く。
    """
    html = client.get(urljoin(config.SPAM_BASE_URL, ALL_SERVICE_PATH))
    links = BeautifulSoup(html or b"", "html.parser", from_encoding="utf-8").find_all("a", href=True)
    listed = {found.group(1).lower() for a in links if (found := _KEYWORD_PATH_RE.search(a["href"]))}
    if not listed:
        raise SiteError("all-service の項目を読み取れません（サイトの構造が変わった可能性があります）。")
    items = [Item(slug, name, genre_id)
             for genre_id, (_, entries) in CATEGORIES.items() for name, slug in entries]
    missing = [item.name for item in items if item.slug.lower() not in listed]
    if missing:
        print("[注意] all-service に載っていないので取得しない項目: " + "、".join(missing))
    return [item for item in items if item.name not in missing]


# ---------------------------------------------------------------- 詳細ページ
def parse_reports(html: bytes) -> list[dict]:
    """詳細ページ（/mail/<番号>/）に載っている受信報告を、すべて読み取る。"""
    soup = BeautifulSoup(html, "html.parser", from_encoding="utf-8")
    h1 = soup.find("h1")
    if h1 is None:
        raise ParseError("件名（h1）がありません")
    subject = _subject(h1.get_text())

    blocks = soup.find_all("div", id=_REPORT_ID_RE)
    if not blocks:
        raise ParseError("受信報告（mail-report-...）がありません")

    mails = []
    # 本文のHTMLが壊れていると後ろの報告が中に入り込むことがあるので、後ろから順に切り離す
    for block in reversed(blocks):
        heading = block.find_previous("h2", class_="mail-report-heading")
        source = block.find(class_="spam-source")
        if heading is None or source is None:
            raise ParseError("受信日時か送信元を読み取れません")
        found = re.search(r"(\d{4}/\d{1,2}/\d{1,2})\s*(\d{1,2}:\d{2})", heading.get_text())
        if found is None:
            raise ParseError("受信日時を読み取れません")
        sender = source.get_text().strip()
        info = block.find(class_="spam-info")
        if info is not None:
            info.extract()
        block.extract()
        heading.extract()
        mails.append({
            "received_at": datetime.strptime(" ".join(found.groups()), "%Y/%m/%d %H:%M"),
            "subject": subject,
            "from_address": extract_address(sender) or sender or None,
            "body": html_to_text(str(block)),
        })
    return mails


# ---------------------------------------------------------------- 取得
def list_pages(client: SiteClient, slug: str, since: datetime) -> dict[int, str]:
    """項目の一覧を新しい順にたどり、期間内のメールが載っている可能性のあるページを返す。"""
    base = urljoin(config.SPAM_BASE_URL, f"/keywords/{slug}/")
    pages: dict[int, str] = {}
    seen: set[str] = set()
    number = 1
    while True:
        url = base if number == 1 else f"{base}page/{number}/"
        html = client.get(url)
        rows = parse_list(html, url) if html is not None else []
        new = [row for row in rows if row[2] not in seen]
        if not new:                                 # 最後のページの次（メールが1件も無い項目もある）
            return pages
        for listed_at, _, link in new:
            seen.add(link)
            if listed_at >= since:
                pages[int(_MAIL_ID_RE.search(link).group(1))] = link
        print(f"\r    一覧 {number} ページ目（{new[-1][0]:%Y-%m-%d} まで）  対象 {len(pages)} ページ",
              end="", flush=True)
        if all(row[0] < since for row in new):
            return pages
        number += 1


def collect_lists(conn, client: SiteClient, items: list[Item], since: datetime) -> None:
    """すべての項目の一覧を読む。読み終えた項目は飛ばす。"""
    db.save_items(conn, items)
    done = db.listed_slugs(conn)
    for number, item in enumerate(items, 1):
        if item.slug in done:
            continue
        print(f"  [{number}/{len(items)}] {item.name}")
        pages = list_pages(client, item.slug, since)
        print()
        db.save_list(conn, item.slug, pages)


def collect_details(conn, client: SiteClient, since: datetime, until: datetime,
                    worker_id: int | None) -> dict[str, int]:
    """まだ読んでいない詳細ページを読み、期間内で一番新しい1通を保存する。1ページごとに保存する。"""
    mail_source_id = db_saver.get_or_create_site_source(conn)
    todo = db.unread_pages(conn)
    count = {"保存": 0, "重複": 0, "期間外": 0, "削除済み": 0, "失敗": 0}
    failures = 0
    for number, (page_id, url) in enumerate(todo, 1):
        try:
            html = client.get(url)
            if html is None:                        # 一覧を読んだ後で消えたページ（404）
                count["削除済み"] += 1
                reports = []
            else:
                reports = parse_reports(html)
        except SiteError:
            raise
        except Exception as error:                  # 1ページの不具合で全体を止めない
            count["失敗"] += 1
            failures += 1
            print(f"\n  {url} を読み取れません: {type(error).__name__}: {error}")
            if failures >= config.SPAM_MAX_FAILURES:
                raise SiteError("失敗が続いたので中断します。サイトの構造を確認してください。") from error
            continue
        failures = 0
        inside = [report for report in reports if since <= report["received_at"] <= until]
        mail = max(inside, key=lambda report: report["received_at"], default=None)
        saved = db.save_page(conn, page_id, mail, mail_source_id, worker_id)
        if mail is not None:
            count["保存" if saved else "重複"] += 1
        elif reports:
            count["期間外"] += 1
        print(f"\r  {number}/{len(todo)} ページ  保存 {count['保存']} 通", end="", flush=True)
    if todo:
        print()
    return count


def estimate(pages: int) -> str:
    """アクセスの間隔だけから見積もった所要時間。"""
    minutes = pages * (config.SPAM_INTERVAL + config.SPAM_JITTER / 2) / 60
    return f"約{minutes / 60:.1f}時間" if minutes >= 90 else f"約{max(1, round(minutes))}分"


def collect(conn, since: datetime, until: datetime, worker_id: int | None,
            confirm: Callable[[str], bool]) -> bool:
    """一覧 -> 詳細ページの順に取得する。最後まで終わったら True。"""
    client = SiteClient()
    items = fetch_items(client)
    print(f"一覧を確認します（{len(items)} 項目、{since:%Y-%m-%d} 〜 {until:%Y-%m-%d}）")
    collect_lists(conn, client, items, since)

    left = len(db.unread_pages(conn))
    if left:
        if not confirm(f"詳細ページを {left:,} ページ取得します（間隔を空けるので{estimate(left)}）。"
                       "Ctrl+C で止めても、もう一度実行すれば続きから始まります。"):
            return False
        count = collect_details(conn, client, since, until, worker_id)
        print(f"取得の結果: 保存 {count['保存']}通 / 重複 {count['重複']}通 / 期間外 {count['期間外']}ページ / "
              f"削除済み {count['削除済み']}ページ / 失敗 {count['失敗']}ページ")
        if count["失敗"]:
            print("失敗したページは、もう一度実行すると取り直します。")
    return True
