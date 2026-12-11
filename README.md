# 良性メール取得プログラム

Python 3.10以上。

## 準備

```
pip install -r requirements.txt
mysql -u root -p < schema.sql
```

Windows PowerShellでは `<` が使えないので、`mysql -u root -p` で入ってから `source schema.sql` を実行する。

DBの接続先は環境変数 `DB_HOST` `DB_PORT` `DB_USER` `DB_NAME` `DB_PASSWORD` で変えられる。
指定がなければ `localhost` の `root`、DB名 `mail_dataset`。パスワードは実行時に入力する。

## メール側の設定

| プロバイダ | 必要なこと | 入力するパスワード |
|---|---|---|
| Gmail | 2段階認証を有効にする | アプリパスワード |
| iCloud | 2ファクタ認証を有効にする | App用パスワード |
| Yahoo! JAPAN | 設定 → IMAP/POP/SMTPアクセス → 公式以外のアクセスを許可し、IMAPを利用する | Yahoo! JAPAN IDのパスワード |

- Yahoo! JAPANはIMAPを有効にすると「Yahoo!ダイレクトオファー」に自動登録される。
- 取得が終わったら、アプリパスワードは削除し、YahooのIMAPは無効に戻す。

## 実行

```
python mail_fetcher.py
```

作業者ID → メールアドレス → パスワード → 除外アドレス（`q`で終了）の順に入力する。
パスワードは表示も保存もしない。Windowsで貼り付ける場合は右クリックを使う。

## ファイル構成

| ファイル | 役割 |
|---|---|
| mail_fetcher.py | メール取得モジュール（入力、プロバイダ分岐、取得、他モジュール呼び出し） |
| mail_parser.py | ヘッダのデコード、HTMLタグ除去 |
| sender_classifier.py | 送信元分類モジュール（今は常にNULL） |
| requirement_classifier.py | 要件分類モジュール（今は常にNULL） |
| db_saver.py | DB保存モジュール |
| config.py | 取得期間、フォルダ、URLを残すかなどの設定 |
| schema.sql | テーブル定義と作業者の登録 |

## 動作の決まりごと

- 期間は 2025-12-11 〜 2026-12-11（両端を含む、日本時間）。
- `received_at` は一番上のReceived（最後に付いたもの）。無い場合はサーバの受信日時。
- HTMLパートがあるメールは `is_html=1` とし、HTMLからタグを外した文章を保存する。
- 添付ファイルは保存しない。
- `to_address` は宛先の先頭1件。
- 取得するのは受信トレイ（INBOX）のみ。メールは既読にならない。
- 同じ内容（受信日時・送信元・宛先・件名・本文）のメールは二重登録しない。
