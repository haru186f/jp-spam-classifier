"""
集計用DB。テーブルは db/schema.sql（mails.db と同じ定義）から作り、メールは mails・processed_mails に保存する。

研究用の db/mails.db に大量の迷惑メールが混ざらないように、既定では別のファイル（db/spam_stats.db）を使う。
schema.sql に無い情報（小分類、取得の進み具合、文字数）は、stats_ で始まるテーブルに分けて持つ。
"""
import sqlite3
from datetime import datetime
from pathlib import Path

import config
import db_saver

STATS_SCHEMA = """
CREATE TABLE IF NOT EXISTS stats_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- 取得する項目（小分類）
CREATE TABLE IF NOT EXISTS stats_items (
    slug            TEXT PRIMARY KEY,
    item_name       TEXT NOT NULL,
    source_genre_id INTEGER NOT NULL REFERENCES source_genres (source_genre_id),
    item_order      INTEGER NOT NULL,     -- 取得する順番
    listed_at       TEXT                  -- 一覧を最後まで読み終えた日時
);
-- 迷惑メールの詳細ページ（https://meiwakumail.jp/mail/<page_id>/）
CREATE TABLE IF NOT EXISTS stats_pages (
    page_id    INTEGER PRIMARY KEY,
    url        TEXT NOT NULL,
    fetched_at TEXT,                      -- 詳細ページを読み終えた日時
    -- このページから使ったメール（期間内のメールが無ければ NULL）。
    -- 件名と送信元が同じページは、同じ mail_id を指す（mails の UNIQUE 制約のため）
    mail_id    INTEGER REFERENCES mails (mail_id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS stats_page_items (
    page_id INTEGER NOT NULL REFERENCES stats_pages (page_id),
    slug    TEXT    NOT NULL REFERENCES stats_items (slug),
    PRIMARY KEY (page_id, slug)
);
-- メール1通の小分類と文字数
CREATE TABLE IF NOT EXISTS stats_mails (
    mail_id         INTEGER PRIMARY KEY REFERENCES mails (mail_id) ON DELETE CASCADE,
    page_id         INTEGER NOT NULL REFERENCES stats_pages (page_id),
    slug            TEXT    NOT NULL REFERENCES stats_items (slug),
    counted_body    TEXT,                 -- 文字数を数えたときの processed_body（後から直されたら数え直す）
    hiragana_body   TEXT,
    char_count      INTEGER,
    codebook_count  INTEGER,
    tag_count       INTEGER
);
"""
# 個人情報・固有名詞の除去（stage 1）の一番新しい版
_LATEST = """(SELECT processed_id FROM processed_mails p
              WHERE p.mail_id = s.mail_id AND p.stage_id = 1 ORDER BY version DESC LIMIT 1)"""


def connect(path: Path) -> sqlite3.Connection:
    """DBを開く。無ければ schema.sql から作る。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    config.DB_PATH = path                           # db_saver.connect が使う保存先
    conn = db_saver.connect()
    conn.row_factory = sqlite3.Row
    conn.executescript(STATS_SCHEMA)
    return conn


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_meta(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM stats_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO stats_meta VALUES (?, ?)", (key, value))


def source_genres(conn) -> dict[int, str]:
    return dict(conn.execute("SELECT source_genre_id, source_genre_name FROM source_genres").fetchall())


# ---------------------------------------------------------------- 取得
def save_items(conn, items) -> None:
    """取得対象の項目を登録する（登録済みの項目はそのまま）。"""
    start = conn.execute("SELECT COALESCE(MAX(item_order), 0) + 1 FROM stats_items").fetchone()[0]
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO stats_items (slug, item_name, source_genre_id, item_order) "
            "VALUES (?, ?, ?, ?)",
            [(item.slug, item.name, item.genre_id, order) for order, item in enumerate(items, start)])


def listed_slugs(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT slug FROM stats_items WHERE listed_at IS NOT NULL")}


def save_list(conn, slug: str, pages: dict[int, str]) -> None:
    """1項目分の一覧 {page_id: url} を保存し、読み終えた印をつける。"""
    with conn:
        conn.executemany("INSERT OR IGNORE INTO stats_pages (page_id, url) VALUES (?, ?)", pages.items())
        conn.executemany("INSERT OR IGNORE INTO stats_page_items VALUES (?, ?)",
                         [(page_id, slug) for page_id in pages])
        conn.execute("UPDATE stats_items SET listed_at = ? WHERE slug = ?", (_now(), slug))


def unread_pages(conn) -> list[sqlite3.Row]:
    return conn.execute("SELECT page_id, url FROM stats_pages WHERE fetched_at IS NULL "
                        "ORDER BY page_id DESC").fetchall()


def save_page(conn, page_id: int, mail: dict | None, mail_source_id: int, worker_id: int | None) -> bool:
    """
    詳細ページ1枚から選んだメールを保存する。新しく保存したら True、登録済み（重複）なら False。

    mail が None（期間内のメールが無い）なら、読み終えた印だけをつける。
    送信元ジャンルは、小分類が属する大分類。複数の小分類に載っているページは、取得する順番が一番早い小分類で決める。
    """
    saved = False
    mail_id = None
    with conn:                                      # 途中で止めても、片方だけが保存されないようにする
        if mail is not None:
            received_at = f"{mail['received_at']:%Y-%m-%d %H:%M:%S}"
            same = conn.execute("SELECT mail_id FROM mails WHERE subject = ? AND from_address = ?",
                                (mail["subject"], mail["from_address"])).fetchone()
            if same is not None:
                mail_id = same[0]
            else:
                item = conn.execute(
                    "SELECT slug, source_genre_id FROM stats_page_items JOIN stats_items USING (slug) "
                    "WHERE page_id = ? ORDER BY item_order LIMIT 1", (page_id,)).fetchone()
                mail_id = conn.execute(
                    "INSERT INTO mails (malicious_label, source_genre_id, subject, body, from_address, "
                    "received_at, mail_source_id, extracted_by) VALUES (1, ?, ?, ?, ?, ?, ?, ?)",
                    (item["source_genre_id"], mail["subject"], mail["body"], mail["from_address"],
                     received_at, mail_source_id, worker_id)).lastrowid
                conn.execute("INSERT INTO stats_mails (mail_id, page_id, slug) VALUES (?, ?, ?)",
                             (mail_id, page_id, item["slug"]))
                saved = True
        conn.execute("UPDATE stats_pages SET fetched_at = ?, mail_id = ? WHERE page_id = ?",
                     (_now(), mail_id, page_id))
    return saved


# ---------------------------------------------------------------- 分類と文字数
def unclassified_mails(conn) -> list[sqlite3.Row]:
    """要件分類と固有名詞の除去がまだのメール。"""
    return conn.execute(f"""
        SELECT m.mail_id, m.subject, m.body, m.extracted_by
        FROM stats_mails s JOIN mails m USING (mail_id)
        WHERE {_LATEST} IS NULL ORDER BY m.mail_id""").fetchall()


def save_classification(conn, mail: sqlite3.Row, requirement: int | None, cleaned: dict) -> None:
    """要件ジャンルを mails に、固有名詞を除去した件名・本文を processed_mails（stage 1）に保存する。"""
    with conn:
        conn.execute("UPDATE mails SET requirement_genre_id = ? WHERE mail_id = ?",
                     (requirement, mail["mail_id"]))
        db_saver._insert_processed(conn, mail["mail_id"], cleaned, mail["extracted_by"])


def uncounted_mails(conn) -> list[sqlite3.Row]:
    """文字数をまだ数えていないメールと、数えた後で processed_body が直されたメール。"""
    return conn.execute(f"""
        SELECT s.mail_id, p.processed_body
        FROM stats_mails s JOIN processed_mails p ON p.processed_id = {_LATEST}
        WHERE s.counted_body IS NOT p.processed_body""").fetchall()


def save_counts(conn, rows: list[tuple]) -> None:
    """rows は (processed_body, ひらがなの本文, 文字数, 対応表にある文字数, タグの個数, mail_id)。"""
    with conn:
        conn.executemany("UPDATE stats_mails SET counted_body = ?, hiragana_body = ?, char_count = ?, "
                         "codebook_count = ?, tag_count = ? WHERE mail_id = ?", rows)


# ---------------------------------------------------------------- 集計
def load_counted(conn) -> list[sqlite3.Row]:
    """文字数まで数え終わったメール（受信日時の古い順）。分類は mails の値なので、目視で直した結果も反映される。"""
    return conn.execute("""
        SELECT m.mail_id, m.received_at, m.from_address, sp.url, i.item_name,
               m.source_genre_id, COALESCE(g.source_genre_name, '未分類') AS source_name,
               COALESCE(r.requirement_genre_name, '未分類') AS requirement_name,
               s.char_count, s.codebook_count, s.tag_count,
               (SELECT COUNT(*) FROM stats_page_items x WHERE x.page_id = s.page_id) AS item_count,
               (SELECT COUNT(*) FROM stats_pages x WHERE x.mail_id = s.mail_id) AS page_count
        FROM stats_mails s
        JOIN mails m USING (mail_id)
        JOIN stats_pages sp ON sp.page_id = s.page_id
        JOIN stats_items i ON i.slug = s.slug
        LEFT JOIN source_genres g ON g.source_genre_id = m.source_genre_id
        LEFT JOIN requirement_genres r ON r.requirement_genre_id = m.requirement_genre_id
        WHERE s.char_count IS NOT NULL
        ORDER BY m.received_at, m.mail_id""").fetchall()
