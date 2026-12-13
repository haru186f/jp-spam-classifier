"""生のメール（bytes）から、DBに保存する項目を取り出す。"""
import codecs
import re
from datetime import datetime
from email import message_from_bytes
from email.header import decode_header
from email.message import Message
from email.utils import getaddresses, parseaddr, parsedate_to_datetime

from bs4 import BeautifulSoup, Comment, Declaration, Doctype, NavigableString

import config

# 日本語メールは宣言どおりの文字コードだと①や㈱が化けるため、上位互換に置き換える
ISO2022JP_NAMES = {"iso-2022-jp", "iso-2022-jp-ms", "cp50220", "cp50221"}
CHARSET_ALIASES = {
    "shift_jis": "cp932",
    "shift-jis": "cp932",
    "x-sjis": "cp932",
    "gb2312": "gb18030",
}

BLOCK_TAGS = [
    "address", "article", "aside", "blockquote", "caption", "center", "dd", "div",
    "dl", "dt", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "tr", "ul",
]

ADDRESS_RE = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+")


def decode_iso2022jp(data: bytes) -> str:
    """
    ISO-2022-JPをWindows互換（CP50220相当）で読む。

    Python標準のコーデックは①や㈱を読めないため、JISの区点を
    Shift_JISに変換してから cp932 でデコードする。
    """
    out = bytearray()
    mode, i = "ascii", 0
    escapes = {b"\x1b$B": "kanji", b"\x1b$@": "kanji", b"\x1b(I": "kana",
               b"\x1b(B": "ascii", b"\x1b(J": "ascii"}
    while i < len(data):
        if data[i:i + 3] in escapes:
            mode = escapes[data[i:i + 3]]
            i += 3
            continue
        byte = data[i]
        if byte in (0x0E, 0x0F):                  # 半角カナの切り替え(SO/SI)
            mode = "kana" if byte == 0x0E else "ascii"
        elif byte <= 0x20:
            if byte in (0x0A, 0x0D):
                mode = "ascii"
            out.append(byte)
        elif mode == "kanji" and i + 1 < len(data):
            j1, j2 = byte, data[i + 1]
            s1 = ((j1 - 0x21) >> 1) + 0x81
            if s1 > 0x9F:
                s1 += 0x40
            if j1 & 1:
                s2 = j2 + 0x1F
                if s2 >= 0x7F:
                    s2 += 1
            else:
                s2 = j2 + 0x7E
            out += bytes([s1 & 0xFF, s2 & 0xFF])
            i += 1
        elif mode == "kana":
            out.append(byte | 0x80)
        else:
            out.append(byte)
        i += 1
    return out.decode("cp932", errors="replace")


def decode_bytes(data: bytes, charset: str | None) -> str:
    """文字コードを考慮してbytesをstrにする。失敗しても例外は出さない。"""
    name = (charset or "").strip().strip("\"'").lower()
    if name in ("", "unknown-8bit", "us-ascii"):
        if b"\x1b$" in data:                      # 生のISO-2022-JP
            name = "iso-2022-jp"
        else:
            for candidate in ("utf-8", "cp932"):
                try:
                    return data.decode(candidate)
                except UnicodeDecodeError:
                    pass
            return data.decode("utf-8", errors="replace")

    if name in ISO2022JP_NAMES:
        return decode_iso2022jp(data)
    name = CHARSET_ALIASES.get(name, name)
    try:
        codecs.lookup(name)
        return data.decode(name, errors="replace")
    except (LookupError, ValueError):
        return data.decode("utf-8", errors="replace")


def clean(text: str) -> str:
    """DBに入らない文字（NULやサロゲート）を除く。"""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def decode_mime_header(value) -> str:
    """=?UTF-8?B?...?= のような件名をデコードする。"""
    if value is None:
        return ""
    try:
        chunks = decode_header(value)
    except Exception:                             # 壊れたヘッダはそのまま使う
        return clean(str(value))
    text = "".join(
        decode_bytes(chunk, charset) if isinstance(chunk, bytes) else chunk
        for chunk, charset in chunks
    )
    return clean(re.sub(r"[\r\n]+", "", text)).strip()


def extract_address(value) -> str | None:
    """From ヘッダから先頭のメールアドレスだけを取り出す。"""
    if value is None:
        return None
    raw = str(value)
    for _, address in getaddresses([raw]):
        if "@" in address:
            return clean(address)[:320]
    # 形式が崩れている場合: <...> の中を優先して探す
    bracketed = re.findall(r"<([^<>]*@[^<>]*)>", raw)
    found = ADDRESS_RE.search(bracketed[-1] if bracketed else raw)
    return found.group(0)[:320] if found else None


def extract_display_name(value) -> str:
    """Fromヘッダの表示名（"Amazon.co.jp <a@amazon.co.jp>" の Amazon.co.jp）を取り出す。"""
    if value is None:
        return ""
    name, _ = parseaddr(decode_mime_header(value))
    return name.strip()


def get_received_at(msg: Message, internal_date: datetime | None) -> datetime | None:
    """
    Receivedヘッダから受信日時（日本時間・タイムゾーン情報なし）を返す。

    Receivedは経由サーバが「上に」追記していくので、一番上が最後に付いた
    もの（＝自分のメールボックスに届いた時刻）。読めなければ下の行、
    それも無ければIMAPサーバの受信日時（INTERNALDATE）を使う。
    """
    for header in msg.get_all("Received", []):
        _, separator, date_part = str(header).rpartition(";")
        if not separator:
            continue
        try:
            parsed = parsedate_to_datetime(date_part.strip())
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(config.JST)
        return parsed.replace(tzinfo=None)

    if internal_date is not None:
        return internal_date.astimezone(config.JST).replace(tzinfo=None)
    return None


def normalize_text(text: str) -> str:
    """テキストメールとHTMLメールの本文を同じ形式にそろえる。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text)
    return clean(text).strip()


def html_to_text(html: str) -> str:
    """HTMLのタグを外してプレーンテキストにする。"""
    soup = BeautifulSoup(html, "html.parser")

    for tag in soup(["script", "style", "head", "title", "template", "noscript"]):
        tag.decompose()
    for node in soup.find_all(string=lambda s: isinstance(s, (Comment, Declaration, Doctype))):
        node.extract()

    # HTMLソース上の改行やインデントは、表示上は空白1個と同じ
    for node in list(soup.find_all(string=True)):
        if node.find_parent("pre") is None:
            node.replace_with(NavigableString(re.sub(r"[ \t\r\n]+", " ", node)))

    if config.KEEP_LINK_URLS:
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().startswith(("http://", "https://")) and href != a.get_text().strip():
                a.append(f" ({href}) ")

    for br in soup.find_all("br"):
        br.replace_with("\n")
    for cell in soup.find_all(["td", "th"]):
        cell.append(" ")
    for tag in soup.find_all(BLOCK_TAGS):
        tag.insert(0, "\n")
        tag.append("\n")

    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in soup.get_text().split("\n"))
    return normalize_text("\n".join(lines))


def iter_body_parts(msg: Message):
    """本文のパートだけを列挙する（添付ファイルや添付メールの中身は除く）。"""
    if msg.get_content_disposition() == "attachment":
        return
    if msg.get_content_maintype() == "message":
        return
    if msg.is_multipart():
        for part in msg.get_payload():
            yield from iter_body_parts(part)
    else:
        yield msg


def extract_body(msg: Message) -> tuple[str, int]:
    """(本文, is_html) を返す。HTMLパートがあればHTMLメールとして扱う。"""
    plain, html = [], []
    for part in iter_body_parts(msg):
        content_type = part.get_content_type()
        if content_type not in ("text/plain", "text/html"):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        text = decode_bytes(payload, part.get_content_charset())
        (html if content_type == "text/html" else plain).append(text)

    plain_text = normalize_text("\n".join(plain))
    if html:
        # 画像だけのHTMLなどで文字が残らない場合はテキストパートを使う
        converted = "\n".join(html_to_text(h) for h in html).strip()
        return converted or plain_text, 1
    return plain_text, 0


def parse_mail(raw: bytes, internal_date: datetime | None = None) -> dict:
    msg = message_from_bytes(raw)
    body, is_html = extract_body(msg)
    return {
        "subject": decode_mime_header(msg.get("Subject")) or None,
        "body": body,
        "from_name": extract_display_name(msg.get("From")),
        "from_address": extract_address(msg.get("From")),
        "received_at": get_received_at(msg, internal_date),
        "is_html": is_html,
    }
