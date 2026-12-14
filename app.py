from __future__ import annotations

import argparse
import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
HTML_PATH = APP_DIR / "templates" / "index.html"
REVIEWED_BY = 4  # 自分の作業番号を入れる

RECORDS_SQL = """
SELECT
    pm.processed_id,
    pm.mail_id,
    m.malicious_label,
    m.body,
    pm.processed_body,
    pm.processed_subject,
    m.source_genre_id,
    sg.source_genre_name,
    m.subject,
    m.requirement_genre_id,
    rg.requirement_genre_name,
    r.review_status,
    r.comment
FROM processed_mails AS pm
LEFT OUTER JOIN mails AS m
    ON pm.mail_id = m.mail_id
LEFT OUTER JOIN source_genres AS sg
    ON m.source_genre_id = sg.source_genre_id
LEFT JOIN requirement_genres AS rg
    ON m.requirement_genre_id = rg.requirement_genre_id
LEFT OUTER JOIN reviews AS r
    ON r.processed_id = pm.processed_id
"""

REQUIRED_SCHEMA = {
    "processed_mails": {
        "processed_id", "mail_id", "processed_body", "processed_subject"
    },
    "mails": {
        "mail_id", "malicious_label", "body", "source_genre_id",
        "subject", "requirement_genre_id",
    },
    "source_genres": {"source_genre_id", "source_genre_name"},
    "requirement_genres": {"requirement_genre_id", "requirement_genre_name"},
    "reviews": {
        "processed_id", "review_status", "comment", "reviewed_at", "reviewed_by"
    },
}


def connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def check_schema(conn: sqlite3.Connection) -> None:
    missing: list[str] = []
    for table, required_columns in REQUIRED_SCHEMA.items():
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        actual_columns = {row["name"] for row in rows}
        if not actual_columns:
            missing.append(f"テーブル {table}")
            continue
        for column in sorted(required_columns - actual_columns):
            missing.append(f"{table}.{column}")
    if missing:
        raise RuntimeError("データベースの構造が想定と異なります。不足: " + ", ".join(missing))


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def parse_optional_genre_id(value: Any, field_name: str) -> int | None:
    """空欄はNULL、それ以外は整数のジャンルIDとして検証する。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name}は整数または未設定を指定してください。")
    text = str(value).strip()
    if not re.fullmatch(r"\d+", text):
        raise ValueError(f"{field_name}は整数または未設定を指定してください。")
    number = int(text)
    if number > 9_223_372_036_854_775_807:
        raise ValueError(f"{field_name}がSQLiteの整数上限を超えています。")
    return number


class MailReviewHandler(BaseHTTPRequestHandler):
    server_version = "MailReviewLocal/1.0"

    @property
    def db_path(self) -> Path:
        return self.server.db_path  # type: ignore[attr-defined]

    def send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            try:
                raw = HTML_PATH.read_bytes()
            except OSError as exc:
                self.send_json({"error": f"HTMLファイルを読み込めません: {exc}"}, 500)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return

        params = parse_qs(parsed.query)
        if parsed.path == "/api/records":
            self.handle_get_records(params)
        elif parsed.path == "/api/options":
            self.handle_get_options()
        else:
            self.send_json({"error": "Not found"}, 404)

    def handle_get_records(self, params: dict[str, list[str]]) -> None:
        try:
            page = max(1, int(params.get("page", ["1"])[0]))
            page_size = min(100, max(1, int(params.get("page_size", ["30"])[0])))
        except ValueError:
            self.send_json({"error": "ページ番号の指定が正しくありません。"}, 400)
            return

        keyword = params.get("q", [""])[0].strip()
        focus_id_raw = params.get("focus_id", [""])[0].strip()
        focus_id: int | None = None
        if focus_id_raw:
            try:
                focus_id = int(focus_id_raw)
            except ValueError:
                self.send_json({"error": "表示対象IDの指定が正しくありません。"}, 400)
                return

        where_sql = ""
        query_params: list[Any] = []
        if keyword:
            like = f"%{keyword}%"
            where_sql = """
            WHERE
                CAST(pm.processed_id AS TEXT) LIKE ?
                OR COALESCE(m.subject, '') LIKE ?
                OR COALESCE(pm.processed_subject, '') LIKE ?
                OR COALESCE(m.body, '') LIKE ?
                OR COALESCE(pm.processed_body, '') LIKE ?
            """
            query_params.extend([like, like, like, like, like])

        try:
            with closing(connect_db(self.db_path)) as conn:
                check_schema(conn)

                if focus_id is not None:
                    position_sql = (
                        "SELECT COUNT(*) FROM (" + RECORDS_SQL + where_sql
                        + ") AS records WHERE processed_id < ?"
                    )
                    position = conn.execute(
                        position_sql, [*query_params, focus_id]
                    ).fetchone()[0]
                    page = max(1, int(position) // page_size + 1)

                count_sql = "SELECT COUNT(*) FROM (" + RECORDS_SQL + where_sql + ") AS records"
                total = conn.execute(count_sql, query_params).fetchone()[0]
                sql = RECORDS_SQL + where_sql + " ORDER BY pm.processed_id LIMIT ? OFFSET ?"
                rows = conn.execute(
                    sql, [*query_params, page_size, (page - 1) * page_size]
                ).fetchall()

            self.send_json({
                "records": [row_to_dict(row) for row in rows],
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": max(1, (total + page_size - 1) // page_size),
            })
        except (sqlite3.Error, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def handle_get_options(self) -> None:
        try:
            with closing(connect_db(self.db_path)) as conn:
                check_schema(conn)
                status_rows = conn.execute(
                    """SELECT DISTINCT review_status
                       FROM reviews
                       WHERE review_status IS NOT NULL AND review_status != ''
                       ORDER BY review_status"""
                ).fetchall()
                source_rows = conn.execute(
                    """SELECT source_genre_id AS id, source_genre_name AS name
                       FROM source_genres ORDER BY source_genre_id"""
                ).fetchall()
                requirement_rows = conn.execute(
                    """SELECT requirement_genre_id AS id, requirement_genre_name AS name
                       FROM requirement_genres ORDER BY requirement_genre_id"""
                ).fetchall()
            self.send_json({
                "review_statuses": [row[0] for row in status_rows],
                "source_genres": [row_to_dict(row) for row in source_rows],
                "requirement_genres": [row_to_dict(row) for row in requirement_rows],
            })
        except (sqlite3.Error, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_PUT(self) -> None:
        match = re.fullmatch(r"/api/records/(\d+)", urlparse(self.path).path)
        if not match:
            self.send_json({"error": "Not found"}, 404)
            return
        processed_id = int(match.group(1))

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0 or content_length > 20 * 1024 * 1024:
                self.send_json({"error": "リクエストサイズが不正です。"}, 400)
                return
            data = json.loads(self.rfile.read(content_length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self.send_json({"error": "JSONデータを読み取れませんでした。"}, 400)
            return

        if not isinstance(data, dict):
            self.send_json({"error": "保存データの形式が正しくありません。"}, 400)
            return

        try:
            source_genre_id = parse_optional_genre_id(
                data.get("source_genre_id"), "取得元ジャンルID"
            )
            requirement_genre_id = parse_optional_genre_id(
                data.get("requirement_genre_id"), "要件ジャンルID"
            )
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return

        processed_subject = data.get("processed_subject")
        if not isinstance(processed_subject, str):
            self.send_json({"error": "加工後件名は文字列で指定してください。"}, 400)
            return

        processed_body = data.get("processed_body")
        if not isinstance(processed_body, str):
            self.send_json({"error": "加工後本文は文字列で指定してください。"}, 400)
            return

        review_status = data.get("review_status")
        if review_status is not None and not isinstance(review_status, str):
            self.send_json({"error": "確認状況は文字列で指定してください。"}, 400)
            return
        review_status = review_status.strip() if review_status else None

        comment = data.get("comment", "")
        if not isinstance(comment, str):
            self.send_json({"error": "コメントは文字列で指定してください。"}, 400)
            return

        conn: sqlite3.Connection | None = None
        try:
            conn = connect_db(self.db_path)
            check_schema(conn)
            conn.execute("BEGIN IMMEDIATE")

            record = conn.execute(
                "SELECT mail_id FROM processed_mails WHERE processed_id = ?",
                (processed_id,),
            ).fetchone()
            if not record:
                conn.rollback()
                self.send_json({"error": "指定された処理済みメールが見つかりません。"}, 404)
                return

            mail_id = record["mail_id"]
            if mail_id is None:
                conn.rollback()
                self.send_json({"error": "処理済みメールに対応するmail_idがありません。"}, 409)
                return

            # 指定されたジャンルIDがマスタに存在することを確認する。
            if source_genre_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM source_genres WHERE source_genre_id = ?",
                    (source_genre_id,),
                ).fetchone()
                if not exists:
                    conn.rollback()
                    self.send_json({"error": f"取得元ジャンルID {source_genre_id} はマスタに存在しません。"}, 400)
                    return

            if requirement_genre_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM requirement_genres WHERE requirement_genre_id = ?",
                    (requirement_genre_id,),
                ).fetchone()
                if not exists:
                    conn.rollback()
                    self.send_json({"error": f"要件ジャンルID {requirement_genre_id} はマスタに存在しません。"}, 400)
                    return

            update_mail = conn.execute(
                """UPDATE mails
                   SET source_genre_id = ?, requirement_genre_id = ?
                   WHERE mail_id = ?""",
                (source_genre_id, requirement_genre_id, mail_id),
            )
            if update_mail.rowcount == 0:
                conn.rollback()
                self.send_json({"error": "対応するmailsのレコードが見つかりません。"}, 404)
                return

            conn.execute(
                """UPDATE processed_mails
                   SET processed_subject = ?, processed_body = ?
                   WHERE processed_id = ?""",
                (processed_subject, processed_body, processed_id),
            )

            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            review_exists = conn.execute(
                "SELECT 1 FROM reviews WHERE processed_id = ? LIMIT 1",
                (processed_id,),
            ).fetchone()
            if review_exists:
                conn.execute(
                    """UPDATE reviews
                       SET review_status = ?, comment = ?, reviewed_at = ?, reviewed_by = ?
                       WHERE processed_id = ?""",
                    (review_status, comment, now, REVIEWED_BY, processed_id),
                )
            else:
                conn.execute(
                    """INSERT INTO reviews
                       (processed_id, review_status, comment, reviewed_at, reviewed_by)
                       VALUES (?, ?, ?, ?, ?)""",
                    (processed_id, review_status, comment, now, REVIEWED_BY),
                )

            conn.commit()
            self.send_json({"message": "保存しました。", "processed_id": processed_id})
        except (sqlite3.Error, RuntimeError) as exc:
            if conn is not None and conn.in_transaction:
                conn.rollback()
            self.send_json({"error": str(exc)}, 500)
        finally:
            if conn is not None:
                if conn.in_transaction:
                    conn.rollback()
                conn.close()

    def log_message(self, format: str, *args: Any) -> None:
        # アクセスログは端末に表示します。メール本文はログに出しません。
        super().log_message(format, *args)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="SQLite内のメール本文を確認・編集するローカルWebアプリ"
    )
    parser.add_argument("--db", required=True, help="SQLiteデータベースファイルのパス")
    parser.add_argument("--host", default="127.0.0.1", help="待受アドレス（既定: 127.0.0.1）")
    parser.add_argument("--port", type=int, default=5000, help="ポート番号（既定: 5000）")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser().resolve()
    if not db_path.is_file():
        parser.error(f"データベースファイルが見つかりません: {db_path}")

    try:
        with closing(connect_db(db_path)) as conn:
            check_schema(conn)
    except (sqlite3.Error, RuntimeError) as exc:
        parser.error(f"DB構造を確認できません: {exc}")

    server = ThreadingHTTPServer((args.host, args.port), MailReviewHandler)
    server.db_path = db_path  # type: ignore[attr-defined]
    print(f"使用DB: {db_path}")
    print(f"ブラウザで http://127.0.0.1:{args.port} を開いてください。")
    print("終了するには Ctrl+C を押してください。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nサーバーを終了します。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
