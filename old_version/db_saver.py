"""DB保存モジュール。"""
from getpass import getpass

import mysql.connector

import config


def connect():
    password = config.DB_PASSWORD
    if password is None:
        password = getpass(f"DB({config.DB_CONFIG['user']})のパスワード: ")
    return mysql.connector.connect(
        **config.DB_CONFIG,
        password=password,
        charset="utf8mb4",
        collation="utf8mb4_unicode_ci",
        time_zone="+09:00",                       # extracted_atも日本時間にする
    )


def get_workers(conn) -> dict[int, str]:
    cursor = conn.cursor()
    cursor.execute("SELECT worker_id, worker_name FROM Workers ORDER BY worker_id")
    workers = dict(cursor.fetchall())
    cursor.close()
    return workers


def save_mail(conn, mail: dict) -> bool:
    """
    Mailsに1件保存する。保存したら True、登録済みなら False。

    extracted_at は列のDEFAULT CURRENT_TIMESTAMPで自動的に入る。
    """
    cursor = conn.cursor()
    try:
        # 同じ期間をもう一度取得しても二重登録にならないようにする
        cursor.execute(
            """SELECT 1 FROM Mails
               WHERE received_at <=> %(received_at)s
                 AND from_address <=> %(from_address)s
                 AND to_address <=> %(to_address)s
                 AND subject <=> %(subject)s
                 AND body = %(body)s
               LIMIT 1""",
            mail,
        )
        if cursor.fetchone() is not None:
            return False

        cursor.execute(
            """INSERT INTO Mails (
                   malicious_label, company_genre_id, requirement_genre_id,
                   subject, body, to_address, from_address, received_at,
                   is_html, extracted_by
               ) VALUES (
                   %(malicious_label)s, %(company_genre_id)s, %(requirement_genre_id)s,
                   %(subject)s, %(body)s, %(to_address)s, %(from_address)s, %(received_at)s,
                   %(is_html)s, %(extracted_by)s
               )""",
            mail,
        )
        conn.commit()
        return True
    except mysql.connector.Error:
        conn.rollback()
        raise
    finally:
        cursor.close()
