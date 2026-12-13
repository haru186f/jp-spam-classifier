"""DB保存モジュール（SQLite）。"""
import sqlite3

import config

# mail_sources.source_category に入れる値（自分のメールボックスから取得するので「個人」）
SOURCE_CATEGORY = "個人メールアドレス"

# processed_mails.stage_id（process_stages）
STAGE_ORIGINAL = 1       # 加工前
STAGE_ANONYMIZED = 2     # 個人情報＆固有名詞加工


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


def load_entity_labels(conn) -> dict[int, str]:
    """正規化ラベル {正規化ラベルID: タグ}。例: {1: "<__PERSON__>"}（個人情報・固有名詞の除去で使う）。"""
    rows = conn.execute("SELECT entity_label_id, entity_label FROM entity_labels")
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


def save_mail(conn, mail: dict, cleaned: dict | None = None) -> int:
    """
    mails に1件保存して mail_id を返す（重複の確認は mail_exists で先に行う）。

    cleaned（pii_remover.remove_mail の結果）を渡すと、processed_mails にも同じトランザクションで保存する。
    片方だけ保存された状態が残らない。

    mail_id は自動採番、extracted_at は列の DEFAULT で自動的に入る。
    """
    with conn:                                    # 成功ならcommit、例外ならrollback
        cursor = conn.execute(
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
        mail_id = cursor.lastrowid
        if cleaned is not None:
            _insert_processed(conn, mail_id, mail.get("subject"), mail.get("body"),
                              cleaned, mail.get("extracted_by"))
    return mail_id


# ---------------------------------------------------------------- 加工済みメールの保存
def _insert_processed(conn, mail_id: int, subject: str | None, body: str | None,
                      cleaned: dict, worker_id: int | None) -> None:
    """
    processed_mails に、加工前（stage 1）と個人情報＆固有名詞加工（stage 2）を入れる。commit はしない。

    stage 2 の parent_processed_id は stage 1 のレコード。加工前がすでにあればそれを使う。
    stage 2 の version は、すでに加工済みなら次の番号（NGで再加工したときの +1）。
    """
    row = conn.execute(
        "SELECT processed_id FROM processed_mails WHERE mail_id = ? AND stage_id = ? AND version = 1",
        (mail_id, STAGE_ORIGINAL),
    ).fetchone()
    if row is not None:
        original_id = row[0]
    else:
        original_id = conn.execute(
            """INSERT INTO processed_mails
                   (mail_id, parent_processed_id, stage_id, version,
                    processed_subject, processed_body, processed_by)
               VALUES (?, NULL, ?, 1, ?, ?, ?)""",
            (mail_id, STAGE_ORIGINAL, subject, body or "", worker_id),
        ).lastrowid

    version = conn.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 FROM processed_mails WHERE mail_id = ? AND stage_id = ?",
        (mail_id, STAGE_ANONYMIZED),
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO processed_mails
               (mail_id, parent_processed_id, stage_id, version,
                processed_subject, processed_body, processed_by)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (mail_id, original_id, STAGE_ANONYMIZED, version,
         cleaned["subject"], cleaned["body"], worker_id),
    )


def save_processed_mail(conn, mail_id: int, subject: str | None, body: str | None,
                        cleaned: dict, worker_id: int | None) -> None:
    """保存済みのメールの加工結果だけを processed_mails に保存する（process_mails.py が使う）。"""
    with conn:
        _insert_processed(conn, mail_id, subject, body, cleaned, worker_id)


def load_unprocessed_mails(conn) -> list[tuple]:
    """個人情報＆固有名詞加工（stage 2）がまだのメール (mail_id, subject, body, extracted_by)。"""
    return conn.execute(
        """SELECT mail_id, subject, body, extracted_by FROM mails
           WHERE NOT EXISTS (SELECT 1 FROM processed_mails
                             WHERE processed_mails.mail_id = mails.mail_id AND stage_id = ?)
           ORDER BY mail_id""",
        (STAGE_ANONYMIZED,),
    ).fetchall()
