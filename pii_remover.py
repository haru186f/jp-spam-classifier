"""
個人情報・固有名詞の除去モジュール。

メールの件名・本文から個人情報と固有名詞を取り除き、<__PHONE_NUMBER__> のようなタグに置き換える。
元のメール（mails）は変えない。このモジュールが返す文字列を processed_mails に保存する。

処理は2段階。

    1. 正規表現   形式が決まっているもの（URL・メールアドレス・IPアドレス・カード番号・
                  電話番号・郵便番号・ID番号）。タグはこのファイルの _RULES で決める。
    2. GiNZA      それ以外の固有表現（人名・企業名・地名・日時・金額など）。
                  GiNZAのラベル -> ginza_labels -> 正規化ラベルID -> entity_labels の順にたどり、
                  entity_labels の正規化ラベル（<__PERSON__> など）に置き換える。
                  ginza_labels に無いラベルの固有表現は置き換えない。
                  例外として、企業名（<__COMPANY__>）・商品名（<__PRODUCT__>）になる固有表現に
                  記号が混ざっているときは、<__COMPANY_WITH_AVOIDANCE__>・<__PRODUCT_WITH_AVOIDANCE__> にする。

1 のあとの文字列を 2 に渡す。1 で入れたタグの上は 2 で触らない。
分類（送信元・要件）は元の文字列で行うので、このモジュールの結果は分類に影響しない。

分類と違って先頭だけでなく、件名・本文の全体を処理する（残った個人情報が processed_mails に入るのを防ぐため）。
GiNZAには PII_CHUNK_CHARS 文字ごとに区切って渡す。
"""

import re
import unicodedata
from typing import Callable, NamedTuple

import config
import ginza_nlp

# ---------------------------------------------------------------- 1. 正規表現で置き換えるもの
# 全角の英数字・記号と、ハイフンに見える記号を半角のハイフンにそろえる。
# 1文字を1文字に変えるだけなので、文字の位置は変わらない（照合だけに使い、本文は書き換えない）。
_FOLD = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}
_FOLD[0x3000] = 0x20
_FOLD.update({ord(dash): ord("-") for dash in "‐‑‒–—―−"})


class _Rule(NamedTuple):
    tag: str
    regex: re.Pattern
    group: int = 0  # 置き換える範囲（0 ならマッチ全体）
    check: Callable[[str], bool] | None = None  # False を返したら、そのマッチは使わない


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _luhn(text: str) -> bool:
    """カード番号のチェックディジット（Luhn）。桁が13〜19で、検算が合えば True。"""
    digits = _digits(text)
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for index, char in enumerate(reversed(digits)):
        number = int(char)
        if index % 2:
            number *= 2
            if number > 9:
                number -= 9
        total += number
    return total % 10 == 0


def _is_masked_card(text: str) -> bool:
    return any(char in text for char in "*●○•")


def _is_domestic_phone(text: str) -> bool:
    return len(_digits(text)) in (10, 11)  # 日本の電話番号は10桁か11桁


def _has_digit(text: str) -> bool:
    return any(char.isdigit() for char in text)


_URL_CHARS = r"A-Za-z0-9\-._~:/?#@!$&'*+,;=%"
_URL_LAST = (
    r"[A-Za-z0-9\-_~/#@$&*+=%]"  # URLの最後の1文字（文末の . , ) などは含めない）
)
_URL_PATH = rf"(?::\d+)?(?:/[{_URL_CHARS}]*{_URL_LAST})?"
# 「amazon.co.jp」のように http:// の無いドメイン。誤爆を避けるため、よく使うTLDだけ対象にする
_TLDS = (
    "com|net|org|info|biz|jp|io|me|tv|us|uk|de|fr|cn|kr|app|dev|ai|xyz|site|shop|online|"
    "tokyo|co|ne|or|ac|go|ed"
)
_NO_ALNUM_BEFORE = r"(?<![A-Za-z0-9@./_\-])"
_NO_ALNUM_AFTER = r"(?![A-Za-z0-9\-]|\.[A-Za-z0-9])"
_PHONE_BEFORE = r"(?<![0-9A-Za-z\-+])"
_PHONE_AFTER = r"(?![0-9\-])"
_MASK = "*●○•"
_ID_KEYWORDS = (
    "ご?注文番号|受付番号|予約番号|申込番号|会員番号|お客(?:様|さま)番号|お?問い?合わせ番号|"
    "伝票番号|ご?契約番号|口座番号|お支払い番号|マイナンバー|ユーザーID|ログインID|会員ID"
)


def _rule(
    tag: str,
    pattern: str,
    flags: int = 0,
    group: int = 0,
    check: Callable[[str], bool] | None = None,
) -> _Rule:
    return _Rule(tag, re.compile(pattern, flags), group, check)


# 上にあるルールほど優先する（同じ場所に複数当たったら上のものを使う）
_RULES = [
    # URL（括弧は含めない: 「こちら (https://...)」の閉じ括弧を巻き込まないため）
    _rule("<__URL__>", rf"(?:https?|ftp)://[{_URL_CHARS}]*{_URL_LAST}", re.I),
    _rule(
        "<__URL__>",
        rf"{_NO_ALNUM_BEFORE}www\.[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+{_URL_PATH}"
        rf"{_NO_ALNUM_AFTER}",
        re.I,
    ),
    _rule(
        "<__URL__>",
        rf"{_NO_ALNUM_BEFORE}(?:[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?\.)+"
        rf"(?:{_TLDS}){_NO_ALNUM_AFTER}{_URL_PATH}",
        re.I,
    ),
    # メールアドレス（URLの中のものは URL として先に置き換わる）
    _rule(
        "<__EMAIL__>",
        r"(?:mailto:)?[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+",
        re.I,
    ),
    # IPv4アドレス
    _rule(
        "<__IP_ADDRESS__>",
        r"(?<![0-9.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}"
        r"(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![0-9]|\.[0-9])",
    ),
    # クレジットカード番号: 4-4-4-4 / 4-6-5 の区切りつき、伏せ字つき、区切りなし（Luhnで検算）
    _rule(
        "<__CARD_NUMBER__>",
        r"(?<![0-9\-])(?:\d{4}[ \-]\d{4}[ \-]\d{4}[ \-]\d{4}|"
        r"\d{4}[ \-]\d{6}[ \-]\d{4,5})(?![0-9\-])",
    ),
    _rule(
        "<__CARD_NUMBER__>",
        rf"(?<![0-9\-])(?:[0-9{_MASK}]{{4}}[ \-]?){{3}}[0-9]{{4}}(?![0-9\-])",
        check=_is_masked_card,
    ),
    _rule("<__CARD_NUMBER__>", r"(?<![0-9])\d{13,19}(?![0-9])", check=_luhn),
    # 電話番号（国内の10〜11桁、フリーダイヤル、+81 の国際表記）
    _rule(
        "<__PHONE_NUMBER__>",
        rf"{_PHONE_BEFORE}\+81[ \-]?\d{{1,4}}[ \-]?\d{{1,4}}[ \-]?\d{{3,4}}(?![0-9])",
    ),
    _rule(
        "<__PHONE_NUMBER__>",
        rf"{_PHONE_BEFORE}0(?:[5789]0|120|800|570)[ \-]?\d{{3,4}}[ \-]?\d{{3,4}}{_PHONE_AFTER}",
        check=_is_domestic_phone,
    ),
    _rule(
        "<__PHONE_NUMBER__>",
        rf"{_PHONE_BEFORE}0\d{{1,4}}-\d{{1,4}}-\d{{3,4}}{_PHONE_AFTER}",
        check=_is_domestic_phone,
    ),
    _rule(
        "<__PHONE_NUMBER__>",
        rf"{_PHONE_BEFORE}\(0\d{{1,4}}\)[ \-]?\d{{1,4}}-\d{{3,4}}{_PHONE_AFTER}",
        check=_is_domestic_phone,
    ),
    _rule(
        "<__PHONE_NUMBER__>",
        rf"{_PHONE_BEFORE}0\d{{1,4}}\(\d{{1,4}}\)\d{{3,4}}{_PHONE_AFTER}",
        check=_is_domestic_phone,
    ),
    # 郵便番号（〒つき、または 123-4567）
    _rule(
        "<__POSTAL_CODE__>",
        r"(?<![0-9A-Za-z\-])(?:〒[ ]?\d{3}-?\d{4}|\d{3}-\d{4})(?![0-9A-Za-z\-])",
    ),
    # ID番号: 「注文番号: 249-1234567-1234567」の値の部分だけを置き換える（見出しは残す）
    _rule(
        "<__ID_NUMBER__>",
        rf"(?:{_ID_KEYWORDS})[】\]」』]?[\s:]*"
        r"([A-Za-z0-9][A-Za-z0-9\-]{4,})(?![A-Za-z0-9\-])",
        group=1,
        check=_has_digit,
    ),
]


def remove_by_regex(text: str) -> str:
    """形式が決まった個人情報（URL・電話番号など）をタグに置き換える。"""
    return _apply_rules(text)[0]


def _apply_rules(text: str) -> tuple[str, list[tuple[int, int]]]:
    """(置き換えた文字列, その中でタグが入っている範囲の一覧) を返す。"""
    folded = text.translate(_FOLD)
    taken = bytearray(len(text))  # すでに置き換えると決めた位置
    found: list[tuple[int, int, str]] = []
    for rule in _RULES:
        for match in rule.regex.finditer(folded):
            start, end = match.span(rule.group)
            if start >= end or any(taken[start:end]):
                continue
            if rule.check and not rule.check(match.group(rule.group)):
                continue
            taken[start:end] = b"\x01" * (end - start)
            found.append((start, end, rule.tag))

    found.sort()
    pieces: list[str] = []
    tag_spans: list[tuple[int, int]] = []
    position = length = 0
    for start, end, tag in found:
        pieces.append(text[position:start])
        length += start - position
        pieces.append(tag)
        tag_spans.append((length, length + len(tag)))
        length += len(tag)
        position = end
    pieces.append(text[position:])
    return "".join(pieces), tag_spans


# ---------------------------------------------------------------- 2. GiNZAで置き換えるもの
_label_ids: dict[str, int] | None = (
    None  # Ginzaのラベル -> 正規化ラベルID（ginza_labels）
)
_entity_labels: dict[int, str] = {}  # 正規化ラベルID -> タグ（entity_labels）
_id_cache: dict[str, int | None] = {}
_TAG_RE = re.compile(r"<__[A-Z_]+__>")

# 企業名・商品名に記号が混ざっているときの例外（entity_labels の正規化ラベルID）。
#   2 <__COMPANY__> -> 9 <__COMPANY_WITH_AVOIDANCE__>
#   5 <__PRODUCT__> -> 10 <__PRODUCT_WITH_AVOIDANCE__>
# 9・10 が entity_labels に無いときは、個人情報を残さないよう、ふつうのタグ（2・5）にする。
_AVOIDANCE_LABEL_IDS = {2: 9, 5: 10}


def setup(ginza_labels: dict[str, int], entity_labels: dict[int, str]) -> None:
    """DBから読んだマスタを渡して準備する。起動時に1回だけ呼ぶ。"""
    global _label_ids, _entity_labels
    _label_ids, _entity_labels = dict(ginza_labels), dict(entity_labels)
    _id_cache.clear()


def _has_symbol(text: str) -> bool:
    """
    記号が1文字でも含まれるか。

    句読点・約物（Unicodeの区分が P: ! . - ・ など）と、各種記号（区分が S: ★ & ® など）が対象。
    文字・数字・空白・長音（ー）は含まない。
    """
    return any(unicodedata.category(char)[0] in "PS" for char in text)


def _label_id_for(ginza_label: str) -> int | None:
    """GiNZAのラベルに対応する正規化ラベルID。対応表に無ければ None（置き換えない）。"""
    if ginza_label not in _id_cache:
        found = None
        label = ginza_label
        while label and found is None:
            # "Product_Other" のように細かいラベルは、後ろを削って "Product" として探す
            entity_label_id = _label_ids.get(label)
            if entity_label_id in _entity_labels:
                found = entity_label_id
            label = label.rpartition("_")[0]
        _id_cache[ginza_label] = found
    return _id_cache[ginza_label]


def _tag_for(ginza_label: str, surface: str) -> str | None:
    """
    GiNZAの固有表現（ラベルと表層形）に対応するタグ。対応表に無ければ None（置き換えない）。

    企業名・商品名で、表層形に記号が混ざっているときは AVOIDANCE のタグにする。
    """
    entity_label_id = _label_id_for(ginza_label)
    if entity_label_id is None:
        return None
    if entity_label_id in _AVOIDANCE_LABEL_IDS and _has_symbol(surface):
        tag = _entity_labels.get(_AVOIDANCE_LABEL_IDS[entity_label_id])
        if tag is not None:
            return tag
    return _entity_labels[entity_label_id]


def _split_chunks(text: str, limit: int) -> list[str]:
    """
    text を limit 文字ほどの塊に分ける（つなげると元の text に戻る）。

    改行・句点で区切る。それでも limit 文字を超える長い文は、読点か空白で区切る
    （どれも無ければ limit 文字で強制的に区切る）。
    """
    chunks: list[str] = []
    current = ""
    for piece in re.split(r"(?<=[\n。！？!?])", text):
        while len(piece) > limit:
            if current:
                chunks.append(current)
                current = ""
            cut = max(piece.rfind(mark, 0, limit) for mark in "、，, 　") + 1
            if cut < limit // 2:
                cut = limit
            chunks.append(piece[:cut])
            piece = piece[cut:]
        if current and len(current) + len(piece) > limit:
            chunks.append(current)
            current = ""
        current += piece
    if current:
        chunks.append(current)
    return chunks


def _find_entities(text: str) -> list[tuple[int, int, str]]:
    """GiNZAが見つけた固有表現を (開始位置, 終了位置, GiNZAのラベル) で返す。"""
    jobs: list[tuple[int, str]] = []
    offset = 0
    for chunk in _split_chunks(text, config.PII_CHUNK_CHARS):
        if chunk.strip():
            jobs.append((offset, chunk))
        offset += len(chunk)

    entities = []
    docs = ginza_nlp.load_model().pipe(
        (chunk for _, chunk in jobs), batch_size=config.PII_BATCH_SIZE
    )
    for (offset, chunk), doc in zip(jobs, docs):
        if doc.text != chunk:  # 位置がずれると別の場所を消してしまうので止める
            raise RuntimeError("GiNZAの解析結果の文字列が、元の文字列と一致しません。")
        for ent in doc.ents:
            entities.append(
                (offset + ent.start_char, offset + ent.end_char, ent.label_)
            )
    return entities


def remove_by_ginza(text: str, protected: list[tuple[int, int]] | None = None) -> str:
    """
    GiNZAの固有表現を、正規化ラベルのタグに置き換える。

    企業名・商品名に記号が混ざっているものは、<__COMPANY_WITH_AVOIDANCE__>・<__PRODUCT_WITH_AVOIDANCE__> にする。
    protected は触らない範囲（正規表現で入れたタグの位置）。省略すると text の中の <__...__> を使う。
    """
    if _label_ids is None:
        raise RuntimeError("pii_remover.setup() を先に呼んでください。")
    if not text.strip():
        return text
    if protected is None:
        protected = [match.span() for match in _TAG_RE.finditer(text)]
    locked = bytearray(len(text))
    for start, end in protected:
        locked[start:end] = b"\x01" * (end - start)

    spans: list[tuple[int, int, str]] = []
    for start, end, label in sorted(_find_entities(text)):
        tag = _tag_for(label, text[start:end])
        if tag is None or any(locked[start:end]):
            continue
        previous = spans[-1] if spans else None
        # 同じタグが隣り合うとき（空白だけを挟むときも）は1つにまとめる。
        if (
            previous
            and previous[2] == tag
            and not text[previous[1] : start].strip(" \t　")
        ):
            spans[-1] = (previous[0], end, tag)
        else:
            spans.append((start, end, tag))

    pieces: list[str] = []
    position = 0
    for start, end, tag in spans:
        pieces.append(text[position:start])
        pieces.append(tag)
        position = end
    pieces.append(text[position:])
    return "".join(pieces)


# ---------------------------------------------------------------- 呼び出し口
def remove(text: str) -> str:
    """正規表現 -> GiNZA の順に処理した文字列を返す。"""
    replaced, tag_spans = _apply_rules(text)
    return remove_by_ginza(replaced, tag_spans)


def remove_mail(mail: dict) -> dict:
    """
    メール1通の件名・本文を処理する。

    mail には subject / body が入っている。{"subject": 加工後の件名, "body": 加工後の本文} を返す
    （件名が無いメールは None のまま）。
    """
    subject = mail.get("subject")
    return {
        "subject": remove(subject) if subject else subject,
        "body": remove(mail.get("body") or ""),
    }
