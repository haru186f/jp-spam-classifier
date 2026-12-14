"""設定値。環境に合わせて変えるのはこのファイルだけ。"""
import os
from datetime import date, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# ---- 取得条件（日本時間） ----
# 開始する受信日時に指定できる最後の日（この日より後はエラー）。
# 開始日時の入力が空欄のときは、この日の 23:59:59 から取得する。
MAX_START_DATE = date(2026, 12, 11)
# 件数の入力が空欄のときの取得件数
DEFAULT_LIMIT = 250
JST = timezone(timedelta(hours=9))

# ---- 迷惑メール（迷惑メール.jp） ----
SPAM_BASE_URL = "https://meiwakumail.jp/"
# これより前の受信日時は取得しない（MAX_START_DATE から1年）
SPAM_OLDEST_DATE = date(2025, 12, 11)
# アクセスの間隔（秒）。SPAM_INTERVAL に、0〜SPAM_JITTER のばらつきを足す。短くしないこと
SPAM_INTERVAL = 3.0
SPAM_JITTER = 2.0
SPAM_TIMEOUT = 30
SPAM_RETRIES = 3           # 429・5xx・通信エラーのときに試す回数
SPAM_MAX_FAILURES = 5      # 読み取りの失敗がこの回数続いたら中断する
SPAM_USER_AGENT = "jp-spam-classifier/1.0 (university research; low-rate crawler)"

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

# label は source_mailboxes.mail_provider に保存される
PROVIDERS = {
    "gmail": {
        "label": "Gmail",
        "host": "imap.gmail.com",
        "port": 993,
        "hint": "2段階認証を有効にして発行した「アプリパスワード」を入力してください。",
    },
    "icloud": {
        "label": "iCloud",
        "host": "imap.mail.me.com",
        "port": 993,
        "hint": "Apple Accountで発行した「App用パスワード」を入力してください。",
    },
    "yahoo_jp": {
        "label": "Yahoo! JAPAN",
        "host": "imap.mail.yahoo.co.jp",
        "port": 993,
        "hint": "Yahoo!メールの設定で公式サービス以外からのIMAPアクセスを許可し、"
                "Yahoo! JAPAN IDのパスワードを入力してください。",
    },
    "yahoo_com": {
        "label": "Yahoo",
        "host": "imap.mail.yahoo.com",
        "port": 993,
        "hint": "Yahooで発行した「アプリパスワード」を入力してください。",
    },
}

# ---- DB（SQLite）----
# 環境変数 DB_PATH で保存先を変えられる。無ければ db/mails.db
DB_PATH = Path(os.getenv("DB_PATH", BASE_DIR / "db" / "mails.db"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
# DBが無い（テーブルが無い）ときは、このファイルから作る
SCHEMA_PATH = BASE_DIR / "db" / "schema.sql"

# ---- GiNZA（分類で使う） ----
GINZA_MODEL = "ja_ginza_electra"
# 解析するのは「件名 + 本文の先頭この文字数」まで。ELECTRAは重いので増やすほど遅くなる
NLP_MAX_CHARS = 1500
# CUDA対応のGPUとcupyがあるなら True（無い環境で True にしても CPU で動く）
NLP_USE_GPU = False

# ---- 個人情報・固有名詞の除去（pii_remover.py） ----
# 分類と違って件名・本文の全体を処理する。GiNZAには、この文字数ほどに区切って渡す
PII_CHUNK_CHARS = 1000
# GiNZAに一度にまとめて渡す塊の数。メモリが足りないときは減らす
PII_BATCH_SIZE = 8