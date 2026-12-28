from __future__ import annotations

import argparse
import json
import re
import random
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
HTML_PATH = APP_DIR / "templates" / "random.html"
RULES_PATH = APP_DIR / "replacement_rules.json"
REVIEWED_BY = 4  # 自分の作業番号を入れる
MAX_REQUEST_BYTES = 20 * 1024 * 1024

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

FILTER_COLUMNS = {
    "source_genre_id": "m.source_genre_id",
    "requirement_genre_id": "m.requirement_genre_id",
    "review_status": "r.review_status",
    "malicious_label": "m.malicious_label",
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


def ensure_workflow_schema(conn: sqlite3.Connection) -> None:
    """編集完了順と常時適用ルールの適用済みIDを管理するテーブルを用意します。"""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mail_review_order (
            sequence_no INTEGER PRIMARY KEY AUTOINCREMENT,
            processed_id INTEGER NOT NULL UNIQUE,
            completed_at TEXT NOT NULL,
            FOREIGN KEY (processed_id)
                REFERENCES processed_mails(processed_id) ON DELETE CASCADE
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS mail_auto_applied_rules (
            processed_id INTEGER NOT NULL,
            rule_id TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            PRIMARY KEY (processed_id, rule_id),
            FOREIGN KEY (processed_id)
                REFERENCES processed_mails(processed_id) ON DELETE CASCADE
        )"""
    )
    conn.commit()


def row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def parse_optional_genre_id(value: Any, field_name: str) -> int | None:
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


def read_json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    try:
        content_length = int(handler.headers.get("Content-Length", "0"))
        if content_length <= 0 or content_length > MAX_REQUEST_BYTES:
            raise ValueError("リクエストサイズが不正です。")
        data = json.loads(handler.rfile.read(content_length).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("JSONデータを読み取れませんでした。") from exc
    if not isinstance(data, dict):
        raise ValueError("送信データの形式が正しくありません。")
    return data


def load_replacement_rules() -> list[dict[str, Any]]:
    if not RULES_PATH.exists():
        return []
    try:
        data = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"修正ルールファイルを読み込めません: {exc}") from exc
    if not isinstance(data, list):
        raise RuntimeError("修正ルールファイルの形式が正しくありません。")
    return [item for item in data if isinstance(item, dict)]


def save_replacement_rules(rules: list[dict[str, Any]]) -> None:
    temporary = RULES_PATH.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary.replace(RULES_PATH)


def validate_rule(data: dict[str, Any]) -> dict[str, Any]:
    name = data.get("name", "")
    rule_type = data.get("rule_type", "processed_replace")
    mode = data.get("mode", "phrase")
    pattern = data.get("pattern", "")
    replacement = data.get("replacement", "")
    expected_processed = data.get("expected_processed", "")
    target = data.get("target", "body")
    always_apply = data.get("always_apply", False)

    if not isinstance(name, str) or not name.strip() or len(name) > 100:
        raise ValueError("ルール名は1〜100文字で入力してください。")
    if rule_type not in {"processed_replace", "source_expected"}:
        raise ValueError("ルールの種類が正しくありません。")
    if mode not in {"phrase", "regex"}:
        raise ValueError("一致方法はフレーズまたは正規表現を指定してください。")
    if not isinstance(pattern, str) or not pattern or len(pattern) > 2000:
        raise ValueError("検索フレーズ／正規表現は1〜2000文字で入力してください。")
    if target not in {"subject", "body", "both"}:
        raise ValueError("適用先は件名・本文・両方から選択してください。")
    if not isinstance(always_apply, bool):
        raise ValueError("常時適用はチェック状態（true/false）で指定してください。")

    if rule_type == "source_expected":
        if not isinstance(expected_processed, str) or len(expected_processed) > 10000:
            raise ValueError("加工後の想定テキストは10000文字以内で入力してください。")
        replacement = ""
    else:
        if not isinstance(replacement, str) or len(replacement) > 10000:
            raise ValueError("置換後の文字列は10000文字以内で入力してください。")
        if always_apply and target == "subject":
            raise ValueError("従来型の常時適用は本文を対象とするため、適用先は本文または件名・本文を選択してください。")
        expected_processed = ""

    if mode == "regex":
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"正規表現に誤りがあります: {exc}") from exc

        # 誤操作による極端な処理負荷を避けるため、典型的なネスト量指定を警告的に拒否。
        risky_patterns = [r"\([^)]*[+*][^)]*\)[+*{]", r"\([^)]*\|[^)]*\)[+*{]"]
        if any(re.search(risky, pattern) for risky in risky_patterns):
            raise ValueError("繰り返しの中に繰り返し／選択肢を含む正規表現は登録できません。パターンを簡潔にしてください。")

    result = {
        "rule_type": rule_type,
        "name": name.strip(),
        "mode": mode,
        "pattern": pattern,
        "replacement": replacement,
        "target": target,
        "always_apply": always_apply,
    }
    if rule_type == "source_expected":
        result["expected_processed"] = expected_processed
    return result


def apply_rule_to_text(rule: dict[str, Any], text: str) -> tuple[str, int]:
    if rule["mode"] == "phrase":
        count = text.count(rule["pattern"])
        return text.replace(rule["pattern"], rule["replacement"]), count
    compiled = re.compile(rule["pattern"])
    return compiled.subn(rule["replacement"], text)


class MailReviewHandler(BaseHTTPRequestHandler):
    server_version = "MailReviewLocal/1.2"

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

        params = parse_qs(parsed.query, keep_blank_values=True)
        if parsed.path == "/api/records":
            self.handle_get_records(params)
        elif parsed.path == "/api/next":
            self.handle_get_next(params)
        elif re.fullmatch(r"/api/record/\d+", parsed.path):
            self.handle_get_record(int(parsed.path.rsplit("/", 1)[1]))
        elif parsed.path == "/api/completed":
            self.handle_get_completed(params)
        elif parsed.path == "/api/options":
            self.handle_get_options()
        elif parsed.path == "/api/rules":
            self.handle_get_rules()
        else:
            self.send_json({"error": "Not found"}, 404)

    def handle_get_next(self, params: dict[str, list[str]]) -> None:
        """要件ジャンルの完了件数を優先し、送信元ジャンルは緩やかな重み付けで抽選します。"""
        malicious_filter = params.get("malicious_label", ["all"])[-1]
        if malicious_filter not in {"all", "0", "1"}:
            self.send_json({"error": "悪性・良性メールの抽選条件が不正です。"}, 400)
            return
        try:
            with closing(connect_db(self.db_path)) as conn:
                check_schema(conn)
                ensure_workflow_schema(conn)

                genre_rows = conn.execute(
                    """SELECT
                           COALESCE(CAST(m.requirement_genre_id AS TEXT), '__NULL__') AS genre_key,
                           m.requirement_genre_id AS genre_id,
                           COALESCE(rg.requirement_genre_name, CASE
                               WHEN m.requirement_genre_id IS NULL THEN '未設定'
                               ELSE 'マスタ未登録'
                           END) AS genre_name,
                           SUM(CASE WHEN ro.processed_id IS NOT NULL THEN 1 ELSE 0 END) AS completed_count,
                           SUM(CASE WHEN ro.processed_id IS NULL THEN 1 ELSE 0 END) AS remaining_count
                       FROM processed_mails AS pm
                       INNER JOIN mails AS m ON m.mail_id = pm.mail_id
                       LEFT JOIN mail_review_order AS ro ON ro.processed_id = pm.processed_id
                       LEFT JOIN requirement_genres AS rg
                           ON rg.requirement_genre_id = m.requirement_genre_id
                       WHERE (? = 'all' OR TRIM(CAST(m.malicious_label AS TEXT)) = ?)
                       GROUP BY genre_key, m.requirement_genre_id, genre_name
                       ORDER BY genre_key""",
                    (malicious_filter, malicious_filter),
                ).fetchall()

                available = [row_to_dict(row) for row in genre_rows if int(row["remaining_count"] or 0) > 0]
                remaining_total = sum(int(row["remaining_count"] or 0) for row in available)
                if not available:
                    self.send_json({
                        "record": None,
                        "remaining": 0,
                        "genre_balance": [row_to_dict(row) for row in genre_rows],
                    })
                    return

                lowest_completed = min(int(row["completed_count"] or 0) for row in available)
                priority_genres = [
                    row for row in available
                    if int(row["completed_count"] or 0) == lowest_completed
                ]
                chosen_genre = random.choice(priority_genres)

                # 送信元ジャンルの完了件数を、現在の抽選条件（正常・悪性）全体で集計します。
                # ただし候補にするのは、今回選んだ要件ジャンル内に未編集メールが残っている送信元だけです。
                source_rows = conn.execute(
                    """SELECT
                           COALESCE(CAST(m.source_genre_id AS TEXT), '__NULL__') AS source_key,
                           m.source_genre_id AS source_id,
                           COALESCE(sg.source_genre_name, CASE
                               WHEN m.source_genre_id IS NULL THEN '未設定'
                               ELSE 'マスタ未登録'
                           END) AS source_name,
                           SUM(CASE WHEN ro.processed_id IS NOT NULL THEN 1 ELSE 0 END) AS completed_count,
                           SUM(CASE
                               WHEN ro.processed_id IS NULL
                                AND COALESCE(CAST(m.requirement_genre_id AS TEXT), '__NULL__') = ?
                               THEN 1 ELSE 0 END) AS remaining_count
                       FROM processed_mails AS pm
                       INNER JOIN mails AS m ON m.mail_id = pm.mail_id
                       LEFT JOIN mail_review_order AS ro ON ro.processed_id = pm.processed_id
                       LEFT JOIN source_genres AS sg
                           ON sg.source_genre_id = m.source_genre_id
                       WHERE (? = 'all' OR TRIM(CAST(m.malicious_label AS TEXT)) = ?)
                       GROUP BY source_key, m.source_genre_id, source_name
                       ORDER BY source_key""",
                    (chosen_genre["genre_key"], malicious_filter, malicious_filter),
                ).fetchall()

                available_sources = [
                    row_to_dict(row) for row in source_rows
                    if int(row["remaining_count"] or 0) > 0
                ]
                if not available_sources:
                    self.send_json({"error": "選択した要件ジャンルに抽選可能な送信元ジャンルがありません。再読み込みしてください。"}, 500)
                    return

                # 1 / sqrt(完了件数 + 1) の重みで抽選します。
                # 件数の少ない送信元が選ばれやすくなりますが、同数に揃える強制力はありません。
                source_weights = [
                    1.0 / ((int(source["completed_count"] or 0) + 1) ** 0.5)
                    for source in available_sources
                ]
                chosen_source = random.choices(
                    available_sources, weights=source_weights, k=1
                )[0]

                selected = conn.execute(
                    RECORDS_SQL + """ WHERE COALESCE(CAST(m.requirement_genre_id AS TEXT), '__NULL__') = ?
                       AND COALESCE(CAST(m.source_genre_id AS TEXT), '__NULL__') = ?
                       AND NOT EXISTS (
                           SELECT 1 FROM mail_review_order AS ro
                           WHERE ro.processed_id = pm.processed_id
                       )
                       AND (? = 'all' OR TRIM(CAST(m.malicious_label AS TEXT)) = ?)
                       ORDER BY RANDOM() LIMIT 1""",
                    (chosen_genre["genre_key"], chosen_source["source_key"], malicious_filter, malicious_filter),
                ).fetchone()

                if selected is None:
                    self.send_json({"error": "抽選対象のメールを取得できませんでした。再読み込みしてください。"}, 500)
                    return

                selected_record = row_to_dict(selected)
                applied_rule_rows = conn.execute(
                    "SELECT rule_id FROM mail_auto_applied_rules WHERE processed_id = ? ORDER BY rule_id",
                    (selected["processed_id"],),
                ).fetchall()
                selected_record["auto_applied_rule_ids"] = [row["rule_id"] for row in applied_rule_rows]
                self.send_json({
                    "record": selected_record,
                    "remaining": remaining_total,
                    "selected_genre": {
                        "id": chosen_genre["genre_id"],
                        "name": chosen_genre["genre_name"],
                        "completed_count": int(chosen_genre["completed_count"] or 0),
                        "remaining_count": int(chosen_genre["remaining_count"] or 0),
                    },
                    "selected_source_genre": {
                        "id": chosen_source["source_id"],
                        "name": chosen_source["source_name"],
                        "completed_count": int(chosen_source["completed_count"] or 0),
                        "remaining_count": int(chosen_source["remaining_count"] or 0),
                    },
                    "genre_balance": [row_to_dict(row) for row in genre_rows],
                    "source_genre_balance": [row_to_dict(row) for row in source_rows],
                })
        except (sqlite3.Error, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def handle_get_record(self, processed_id: int) -> None:
        """過去に登録された処理済みメールを1件取得します。"""
        try:
            with closing(connect_db(self.db_path)) as conn:
                check_schema(conn)
                ensure_workflow_schema(conn)
                row = conn.execute(
                    RECORDS_SQL + """
                    LEFT JOIN mail_review_order AS ro ON ro.processed_id = pm.processed_id
                    WHERE pm.processed_id = ?""",
                    (processed_id,),
                ).fetchone()
                if row is None:
                    self.send_json({"error": "指定された処理済みメールが見つかりません。"}, 404)
                    return
                record = row_to_dict(row)
                completed = conn.execute(
                    "SELECT sequence_no FROM mail_review_order WHERE processed_id = ?",
                    (processed_id,),
                ).fetchone()
                record["completed_sequence_no"] = completed["sequence_no"] if completed else None
                applied_rule_rows = conn.execute(
                    "SELECT rule_id FROM mail_auto_applied_rules WHERE processed_id = ? ORDER BY rule_id",
                    (processed_id,),
                ).fetchall()
                record["auto_applied_rule_ids"] = [row["rule_id"] for row in applied_rule_rows]
            self.send_json({"record": record})
        except (sqlite3.Error, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def handle_get_completed(self, params: dict[str, list[str]]) -> None:
        """mail_review_order登録済みメールを、確認状況・分類・ジャンルで絞り込みます。"""
        filters = {
            "malicious_label": ("TRIM(CAST(m.malicious_label AS TEXT))", "exact"),
            "requirement_genre_id": ("m.requirement_genre_id", "exact"),
            "source_genre_id": ("m.source_genre_id", "exact"),
        }
        clauses: list[str] = []
        values: list[Any] = []

        # 確認状況は指定された3種類だけを受け付ける。
        review_status = params.get("review_status", ["all"])[-1].strip()
        if review_status not in {"", "all", "ok", "ng", "保留"}:
            self.send_json({"error": "確認状況の指定が正しくありません。"}, 400)
            return
        if review_status not in {"", "all"}:
            clauses.append("TRIM(COALESCE(r.review_status, '')) = ?")
            values.append(review_status)

        for key, (column, _) in filters.items():
            raw = params.get(key, [""])[-1].strip()
            if not raw or raw == "all":
                continue
            if raw == "__NULL__":
                clauses.append(f"({column} IS NULL OR TRIM(CAST({column} AS TEXT)) = '')")
            else:
                clauses.append(f"{column} = ?")
                values.append(raw)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        try:
            with closing(connect_db(self.db_path)) as conn:
                check_schema(conn)
                ensure_workflow_schema(conn)
                rows = conn.execute(
                    """SELECT
                           ro.sequence_no,
                           ro.completed_at,
                           pm.processed_id,
                           pm.processed_subject,
                           m.subject,
                           r.review_status,
                           m.malicious_label,
                           m.requirement_genre_id,
                           m.source_genre_id,
                           COALESCE(rg.requirement_genre_name, CASE
                               WHEN m.requirement_genre_id IS NULL THEN '未設定'
                               ELSE 'マスタ未登録'
                           END) AS requirement_genre_name,
                           COALESCE(sg.source_genre_name, CASE
                               WHEN m.source_genre_id IS NULL THEN '未設定'
                               ELSE 'マスタ未登録'
                           END) AS source_genre_name
                       FROM mail_review_order AS ro
                       INNER JOIN processed_mails AS pm ON pm.processed_id = ro.processed_id
                       INNER JOIN mails AS m ON m.mail_id = pm.mail_id
                       LEFT JOIN reviews AS r ON r.processed_id = pm.processed_id
                       LEFT JOIN requirement_genres AS rg
                           ON rg.requirement_genre_id = m.requirement_genre_id
                       LEFT JOIN source_genres AS sg
                           ON sg.source_genre_id = m.source_genre_id"""
                    + where_sql + " ORDER BY ro.sequence_no ASC",
                    values,
                ).fetchall()
            records = [row_to_dict(row) for row in rows]
            self.send_json({"records": records, "total": len(records), "completed_total": len(records)})
        except (sqlite3.Error, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def handle_get_records(self, params: dict[str, list[str]]) -> None:
        try:
            page = max(1, int(params.get("page", ["1"])[0]))
            page_size = min(100, max(1, int(params.get("page_size", ["30"])[0])))
        except ValueError:
            self.send_json({"error": "ページ番号の指定が正しくありません。"}, 400)
            return

        focus_id_raw = params.get("focus_id", [""])[0].strip()
        focus_id: int | None = None
        if focus_id_raw:
            try:
                focus_id = int(focus_id_raw)
            except ValueError:
                self.send_json({"error": "表示対象IDの指定が正しくありません。"}, 400)
                return

        where_clauses: list[str] = []
        query_params: list[Any] = []

        # ID項目と文字列項目を区別して比較し、NULL選択は空欄も含める。
        for parameter_name, column_name in FILTER_COLUMNS.items():
            raw_values = params.get(parameter_name, [])
            if not raw_values:
                continue
            value = raw_values[-1].strip()
            if value == "":
                continue
            if value == "__NULL__":
                where_clauses.append(
                    f"({column_name} IS NULL OR TRIM(CAST({column_name} AS TEXT)) = '')"
                )
            else:
                # malicious_label は INTEGER / TEXT のどちらで保存されていても
                # 余分な空白を無視して 0 / 1 を正しく比較できるようにする。
                if parameter_name == "malicious_label":
                    where_clauses.append(f"TRIM(CAST({column_name} AS TEXT)) = ?")
                else:
                    where_clauses.append(f"CAST({column_name} AS TEXT) = ?")
                query_params.append(value)

        where_sql = " WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        try:
            with closing(connect_db(self.db_path)) as conn:
                check_schema(conn)

                if focus_id is not None:
                    position_sql = (
                        "SELECT COUNT(*) FROM (" + RECORDS_SQL + where_sql
                        + ") AS filtered_records WHERE processed_id < ?"
                    )
                    position = conn.execute(
                        position_sql, [*query_params, focus_id]
                    ).fetchone()[0]
                    page = max(1, int(position) // page_size + 1)

                count_sql = "SELECT COUNT(*) FROM (" + RECORDS_SQL + where_sql + ") AS filtered_records"
                total = conn.execute(count_sql, query_params).fetchone()[0]
                sql = RECORDS_SQL + where_sql + " ORDER BY pm.processed_id LIMIT ? OFFSET ?"
                rows = conn.execute(
                    sql, [*query_params, page_size, (page - 1) * page_size]
                ).fetchall()

            applied_filters = {
                key: params[key][-1]
                for key in FILTER_COLUMNS
                if key in params and params[key][-1] != ""
            }
            self.send_json({
                "records": [row_to_dict(row) for row in rows],
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": max(1, (total + page_size - 1) // page_size),
                "applied_filters": applied_filters,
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
                       WHERE review_status IS NOT NULL AND TRIM(review_status) != ''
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
                label_rows = conn.execute(
                    """SELECT DISTINCT malicious_label
                       FROM mails
                       WHERE malicious_label IS NOT NULL
                       ORDER BY CAST(malicious_label AS TEXT)"""
                ).fetchall()

                # マスタ未登録IDがメール表に存在する場合も絞り込み候補に含める。
                source_known = {str(row["id"]) for row in source_rows}
                source_extra = conn.execute(
                    """SELECT DISTINCT source_genre_id AS id
                       FROM mails WHERE source_genre_id IS NOT NULL
                       ORDER BY CAST(source_genre_id AS TEXT)"""
                ).fetchall()
                requirement_known = {str(row["id"]) for row in requirement_rows}
                requirement_extra = conn.execute(
                    """SELECT DISTINCT requirement_genre_id AS id
                       FROM mails WHERE requirement_genre_id IS NOT NULL
                       ORDER BY CAST(requirement_genre_id AS TEXT)"""
                ).fetchall()

            source_options = [row_to_dict(row) for row in source_rows]
            for row in source_extra:
                if str(row["id"]) not in source_known:
                    source_options.append({"id": row["id"], "name": "マスタ未登録"})
            requirement_options = [row_to_dict(row) for row in requirement_rows]
            for row in requirement_extra:
                if str(row["id"]) not in requirement_known:
                    requirement_options.append({"id": row["id"], "name": "マスタ未登録"})

            # 通常の 0 / 1 はDB内にその値がまだなくても常に選択肢へ表示する。
            # 0=正常メール、1=悪性（迷惑）メール。その他の値も必要に応じて残す。
            malicious_label_options: list[str] = ["0", "1"]
            for row in label_rows:
                value = str(row[0]).strip()
                if value and value not in malicious_label_options:
                    malicious_label_options.append(value)

            self.send_json({
                "review_statuses": [row[0] for row in status_rows],
                "source_genres": source_options,
                "requirement_genres": requirement_options,
                "malicious_labels": malicious_label_options,
            })
        except (sqlite3.Error, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def handle_get_rules(self) -> None:
        try:
            self.send_json({"rules": load_replacement_rules()})
        except RuntimeError as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            data = read_json_body(self)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return

        if path == "/api/rules":
            self.handle_create_rule(data)
            return

        always_match = re.fullmatch(r"/api/rules/([a-f0-9]{12})/always", path)
        if always_match:
            self.handle_set_rule_always(always_match.group(1), data)
            return

        apply_match = re.fullmatch(r"/api/rules/([a-f0-9]{12})/apply", path)
        if apply_match:
            self.handle_apply_rule(apply_match.group(1), data)
            return

        self.send_json({"error": "Not found"}, 404)

    def handle_create_rule(self, data: dict[str, Any]) -> None:
        try:
            rule_fields = validate_rule(data)
            rules = load_replacement_rules()
            rule = {"id": uuid.uuid4().hex[:12], **rule_fields}
            rules.append(rule)
            save_replacement_rules(rules)
            self.send_json({"message": "修正ルールを登録しました。", "rule": rule}, 201)
        except (ValueError, OSError, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 400)

    def handle_set_rule_always(self, rule_id: str, data: dict[str, Any]) -> None:
        """登録済み置換ルールの常時適用設定だけを変更します。"""
        always_apply = data.get("always_apply")
        if not isinstance(always_apply, bool):
            self.send_json({"error": "常時適用は true または false で指定してください。"}, 400)
            return

        try:
            rules = load_replacement_rules()
            rule = next((item for item in rules if item.get("id") == rule_id), None)
            if rule is None:
                self.send_json({"error": "修正ルールが見つかりません。再読み込みしてください。"}, 404)
                return

            if (
                always_apply
                and rule.get("rule_type", "processed_replace") != "source_expected"
                and rule.get("target", "body") == "subject"
            ):
                self.send_json({
                    "error": "従来型の加工後置換ルールで、加工後件名のみを対象にする場合は常時適用できません。"
                }, 400)
                return

            rule["always_apply"] = always_apply
            save_replacement_rules(rules)
            state = "ON" if always_apply else "OFF"
            self.send_json({
                "message": f"常時適用を{state}にしました。",
                "rule": rule,
            })
        except (OSError, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def handle_apply_rule(self, rule_id: str, data: dict[str, Any]) -> None:
        subject = data.get("processed_subject", "")
        body = data.get("processed_body", "")
        if not isinstance(subject, str) or not isinstance(body, str):
            self.send_json({"error": "加工後件名・加工後本文は文字列で指定してください。"}, 400)
            return
        try:
            rules = load_replacement_rules()
            rule = next((item for item in rules if item.get("id") == rule_id), None)
            if rule is None:
                self.send_json({"error": "修正ルールが見つかりません。再読み込みしてください。"}, 404)
                return

            if rule.get("rule_type", "processed_replace") == "source_expected":
                self.send_json({"error": "このルールは加工前との対応を使うため、画面上の「適用」から実行してください。"}, 400)
                return

            subject_count = 0
            body_count = 0
            if rule["target"] in {"subject", "both"}:
                subject, subject_count = apply_rule_to_text(rule, subject)
            if rule["target"] in {"body", "both"}:
                body, body_count = apply_rule_to_text(rule, body)

            self.send_json({
                "processed_subject": subject,
                "processed_body": body,
                "subject_count": subject_count,
                "body_count": body_count,
            })
        except (re.error, KeyError, TypeError, RuntimeError) as exc:
            self.send_json({"error": f"修正ルールを適用できません: {exc}"}, 400)

    def do_DELETE(self) -> None:
        match = re.fullmatch(r"/api/rules/([a-f0-9]{12})", urlparse(self.path).path)
        if not match:
            self.send_json({"error": "Not found"}, 404)
            return
        rule_id = match.group(1)
        try:
            rules = load_replacement_rules()
            new_rules = [item for item in rules if item.get("id") != rule_id]
            if len(new_rules) == len(rules):
                self.send_json({"error": "修正ルールが見つかりません。"}, 404)
                return
            save_replacement_rules(new_rules)
            self.send_json({"message": "修正ルールを削除しました。"})
        except (OSError, RuntimeError) as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_PUT(self) -> None:
        match = re.fullmatch(r"/api/records/(\d+)", urlparse(self.path).path)
        if not match:
            self.send_json({"error": "Not found"}, 404)
            return
        processed_id = int(match.group(1))

        try:
            data = read_json_body(self)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return

        try:
            source_genre_id = parse_optional_genre_id(data.get("source_genre_id"), "取得元ジャンルID")
            requirement_genre_id = parse_optional_genre_id(data.get("requirement_genre_id"), "要件ジャンルID")
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
            return

        processed_subject = data.get("processed_subject")
        processed_body = data.get("processed_body")
        if not isinstance(processed_subject, str) or not isinstance(processed_body, str):
            self.send_json({"error": "加工後件名・加工後本文は文字列で指定してください。"}, 400)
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
        auto_applied_rule_ids = data.get("auto_applied_rule_ids", [])
        if (
            not isinstance(auto_applied_rule_ids, list)
            or any(not isinstance(rule_id, str) or not re.fullmatch(r"[a-f0-9]{12}", rule_id)
                   for rule_id in auto_applied_rule_ids)
        ):
            self.send_json({"error": "常時適用ルールのID一覧が正しくありません。"}, 400)
            return

        conn: sqlite3.Connection | None = None
        try:
            conn = connect_db(self.db_path)
            check_schema(conn)
            ensure_workflow_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            record = conn.execute(
                "SELECT mail_id FROM processed_mails WHERE processed_id = ?", (processed_id,)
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

            already_completed = conn.execute(
                "SELECT sequence_no FROM mail_review_order WHERE processed_id = ?",
                (processed_id,),
            ).fetchone()

            if source_genre_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM source_genres WHERE source_genre_id = ?", (source_genre_id,)
                ).fetchone()
                if not exists:
                    conn.rollback()
                    self.send_json({"error": f"取得元ジャンルID {source_genre_id} はマスタに存在しません。"}, 400)
                    return
            if requirement_genre_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM requirement_genres WHERE requirement_genre_id = ?", (requirement_genre_id,)
                ).fetchone()
                if not exists:
                    conn.rollback()
                    self.send_json({"error": f"要件ジャンルID {requirement_genre_id} はマスタに存在しません。"}, 400)
                    return

            update_mail = conn.execute(
                "UPDATE mails SET source_genre_id = ?, requirement_genre_id = ? WHERE mail_id = ?",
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
            for rule_id in set(auto_applied_rule_ids):
                conn.execute(
                    """INSERT OR IGNORE INTO mail_auto_applied_rules
                       (processed_id, rule_id, applied_at) VALUES (?, ?, ?)""",
                    (processed_id, rule_id, now),
                )

            review_exists = conn.execute(
                "SELECT 1 FROM reviews WHERE processed_id = ? LIMIT 1", (processed_id,)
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

            if already_completed:
                # 再編集では完了順を維持し、mail_review_orderに重複登録しません。
                sequence_no = int(already_completed["sequence_no"])
                message = "過去メールの変更を保存しました。"
            else:
                cursor = conn.execute(
                    "INSERT INTO mail_review_order (processed_id, completed_at) VALUES (?, ?)",
                    (processed_id, now),
                )
                sequence_no = int(cursor.lastrowid)
                message = "保存しました。"
            conn.commit()
            self.send_json({
                "message": message,
                "processed_id": processed_id,
                "sequence_no": sequence_no,
                "was_completed": bool(already_completed),
            })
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
        # アクセスログは端末に表示します。メール本文や検索語はログに出しません。
        super().log_message(format, *args)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="SQLite内のメールをジャンル均等のランダム順で確認・編集するローカルWebアプリ"
    )
    parser.add_argument("--db", required=True, help="SQLiteデータベースファイルのパス")
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"], help="待受アドレス（個人情報保護のため127.0.0.1固定）")
    parser.add_argument("--port", type=int, default=5000, help="ポート番号（既定: 5000）")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser().resolve()
    if not db_path.is_file():
        parser.error(f"データベースファイルが見つかりません: {db_path}")
    try:
        with closing(connect_db(db_path)) as conn:
            check_schema(conn)
            ensure_workflow_schema(conn)
    except (sqlite3.Error, RuntimeError) as exc:
        parser.error(f"DB構造を確認できません: {exc}")

    server = ThreadingHTTPServer((args.host, args.port), MailReviewHandler)
    server.db_path = db_path  # type: ignore[attr-defined]
    print(f"使用DB: {db_path}")
    print(f"修正ルール保存先: {RULES_PATH}")
    print("編集順はDB内の mail_review_order テーブルに保存します。")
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
