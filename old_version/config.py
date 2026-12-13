"""設定値。環境に合わせて変えるのはこのファイルだけ。"""
import os
from datetime import date, timedelta, timezone

# ---- 取得期間（両端の日を含む。日本時間） ----
END_DATE = date(2026, 12, 11)
START_DATE = date(2025, 12, 11)
JST = timezone(timedelta(hours=9))

# ---- 取得するフォルダ ----
MAILBOXES = ["INBOX"]

# ---- HTMLメールのリンク先URLを本文に残すか ----
# True : 「こちら (https://example.com/)」のように残す
# False: タグと一緒に捨てる
KEEP_LINK_URLS = True

# ---- ドメイン -> プロバイダ ----
PROVIDER_DOMAINS = {
    "gmail.com": "gmail",
    "googlemail.com": "gmail",
    "icloud.com": "icloud",
    "me.com": "icloud",
    "mac.com": "icloud",
    "yahoo.co.jp": "yahoo_jp",
    "ymail.ne.jp": "yahoo_jp",
    "yahoo.com": "yahoo_com",
}

PROVIDERS = {
    "gmail": {
        "host": "imap.gmail.com",
        "port": 993,
        "hint": "2段階認証を有効にして発行した「アプリパスワード」を入力してください。",
    },
    "icloud": {
        "host": "imap.mail.me.com",
        "port": 993,
        "hint": "Apple Accountで発行した「App用パスワード」を入力してください。",
    },
    "yahoo_jp": {
        "host": "imap.mail.yahoo.co.jp",
        "port": 993,
        "hint": "Yahoo!メールの設定で公式サービス以外からのIMAPアクセスを許可し、"
                "Yahoo! JAPAN IDのパスワードを入力してください。",
    },
    "yahoo_com": {
        "host": "imap.mail.yahoo.com",
        "port": 993,
        "hint": "Yahooで発行した「アプリパスワード」を入力してください。",
    },
}

# ---- DB接続（環境変数で上書き可能。パスワードは未設定なら実行時に入力） ----
DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "3306")),
    "user": os.getenv("DB_USER", "root"),
    "database": os.getenv("DB_NAME", "mail_dataset"),
}
DB_PASSWORD = os.getenv("DB_PASSWORD")
