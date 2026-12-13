"""DB保存モジュール（SQLite）。"""
import sqlite3

import config

# mail_sources.source_category に入れる値（自分のメールボックスから取得するので「個人」）
SOURCE_CATEGORY = "個人メールアドレス"


def connect() -> sqlite3.Connection:
    """DBを開く。テーブルが無ければ schema.sql から作る。"""
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    try:
        # SQLiteは接続ごとに有効にしないと外部キー制約が効かない
        conn.execute("PRAGMA foreign_keys = ON")
        ensure_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'mails'"
    ).fetchone()
    if exists:
        return
    sql = config.SCHEMA_PATH.read_text(encoding="utf-8-sig")
    try:
        # 途中で失敗したときに作りかけのDBが残らないよう、1つのトランザクションにする
        conn.executescript("BEGIN;\n" + sql + "\nCOMMIT;")
    except sqlite3.Error:
        conn.rollback()
        raise
    print(f"DBを新規作成しました: {config.DB_PATH}")


# ---------------------------------------------------------------- マスタの読み込み
def get_workers(conn) -> dict[int, str]:
    rows = conn.execute("SELECT worker_id, worker_name FROM workers ORDER BY worker_id")
    return dict(rows.fetchall())


def load_companies(conn) -> dict[str, int]:
    """企業マスタ {企業名: 送信元ジャンルID}（送信元分類で使う）。"""
    rows = conn.execute(
        "SELECT company_name, source_genre_id FROM companies WHERE source_genre_id IS NOT NULL"
    )
    return dict(rows.fetchall())


def load_ginza_labels(conn) -> dict[str, int]:
    """Ginzaラベル対応表 {Ginzaのラベル: 正規化ラベルID}。"""
    rows = conn.execute("SELECT ginza_label, entity_label_id FROM ginza_labels")
    return dict(rows.fetchall())


# ---------------------------------------------------------------- 抽出元
def get_or_create_mail_source(conn, worker_id: int, worker_name: str,
                              address: str, provider_label: str) -> int:
    """
    取得先メールアドレスの mail_source_id を返す。無ければ作る。

    宛先（to_address）はメールごとには持たず、この抽出元が表す。
    mail_sources と source_mailboxes に1行ずつ入る。
    """
    address = address.strip().lower()
    row = conn.execute(
        "SELECT mail_source_id FROM source_mailboxes WHERE email_address = ?", (address,)
    ).fetchone()
    if row is not None:
        return row[0]

    with conn:
        cursor = conn.execute(
            "INSERT INTO mail_sources (source_category, mail_source_name, description) "
            "VALUES (?, ?, ?)",
            (SOURCE_CATEGORY, f"個人アドレス（{worker_name}）{address}",
             f"IMAPで取得（{provider_label}）"),
        )
        mail_source_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO source_mailboxes (mail_source_id, email_address, owner_worker_id, mail_provider) "
            "VALUES (?, ?, ?, ?)",
            (mail_source_id, address, worker_id, provider_label),
        )
    return mail_source_id


# ---------------------------------------------------------------- メールの保存
def _params(mail: dict) -> dict:
    received_at = mail.get("received_at")
    return {
        "malicious_label": mail.get("malicious_label"),
        "source_genre_id": mail.get("source_genre_id"),
        "requirement_genre_id": mail.get("requirement_genre_id"),
        "subject": mail.get("subject"),
        "body": mail.get("body"),
        "from_address": mail.get("from_address"),
        # 日時はTEXTのISO 8601（日本時間）で保存する
        "received_at": received_at.strftime("%Y-%m-%d %H:%M:%S") if received_at else None,
        "mail_source_id": mail.get("mail_source_id"),
        "extracted_by": mail.get("extracted_by"),
    }


def mail_exists(conn, mail: dict) -> bool:
    """
    同じメール（抽出元・受信日時・送信元・件名・本文が同じ）が登録済みか。

    同じ期間をもう一度取得しても二重登録にならないようにする。
    SQLiteの IS は NULL どうしも「等しい」と判定する。
    """
    row = conn.execute(
        """SELECT 1 FROM mails
           WHERE mail_source_id = :mail_source_id
             AND received_at IS :received_at
             AND from_address IS :from_address
             AND subject IS :subject
             AND body = :body
           LIMIT 1""",
        _params(mail),
    ).fetchone()
    return row is not None


def save_mail(conn, mail: dict) -> None:
    """
    mails に1件保存する（重複の確認は mail_exists で先に行う）。

    mail_id は自動採番、extracted_at は列の DEFAULT で自動的に入る。
    """
    with conn:                                    # 成功ならcommit、例外ならrollback
        conn.execute(
            """INSERT INTO mails (
                   malicious_label, source_genre_id, requirement_genre_id,
                   subject, body, from_address, received_at,
                   mail_source_id, extracted_by
               ) VALUES (
                   :malicious_label, :source_genre_id, :requirement_genre_id,
                   :subject, :body, :from_address, :received_at,
                   :mail_source_id, :extracted_by
               )""",
            _params(mail),
        )
