"""
固有名詞を除去した本文をひらがなにして、文字数を数えるモジュール。

    1. pykakasi で漢字・カタカナをひらがなにする（<__COMPANY__> などのタグには触らない）
    2. 文字数を数える。タグは1個を1文字とする

pykakasi 2.3 は、改行や辞書に無い漢字（髙・﨑 など）を含む文字列をそのまま渡すと、
直前の語を二重に出力したり、文字を落としたりする
（例: "ご利用\\nください" -> "ごりようりようください"）。文字数が狂うので、
日本語の文字が続く部分だけを切り出して渡し、元の文字列と対応が取れているかを毎回確かめる。
"""
import re
import unicodedata

import pykakasi

TAG_RE = re.compile(r"<__[A-Z_]+__>")

# 半角カタカナ（濁点が別の文字になっているので、先に全角へまとめる）
_HALF_KANA_RE = re.compile("[\uff66-\uff9f]+")
# pykakasi に渡す部分: ひらがな・カタカナ・長音・漢字・々〆・数字（「12月」を「がつ」と読ませるため）
_JAPANESE_RE = re.compile("[ぁ-ゖァ-ヺー\u4e00-\u9fa0々〆0-9０-９]+")
_NEEDS_READING_RE = re.compile("[ァ-ヺ\u4e00-\u9fa0々〆]")
# pykakasi の辞書に無い異体字
_VARIANTS = str.maketrans({"髙": "高", "﨑": "崎", "𠮷": "吉", "德": "徳", "濵": "浜", "瀨": "瀬"})

# 8bit対応表（表5）にある文字。改行を含む。タグは別に1個=1文字で数える
CODEBOOK_CHARS = frozenset(
    "あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん"
    "がぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽぁぃぅぇぉヵヶゕゖっゃゅょゎゔー、。"
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789\n"
)


_kakasi = None


def _convert(text: str) -> str | None:
    """pykakasi の結果。元の文字列と対応が取れない（重複・欠落がある）ときは None。"""
    global _kakasi
    if _kakasi is None:
        _kakasi = pykakasi.kakasi()
    parts = _kakasi.convert(text)
    if "".join(part["orig"] for part in parts) != text:
        return None
    # 読みが空の部分（辞書に無い字）は、元の字を残す
    return "".join(part["hira"] or part["orig"] for part in parts)


def _reading(match: re.Match) -> str:
    text = match.group()
    if not _NEEDS_READING_RE.search(text):
        return text
    converted = _convert(text)
    if converted is None:                           # 1文字ずつ変換し、読めない字はそのまま残す
        converted = "".join(_convert(char) or char for char in text)
    return converted


def to_hiragana(text: str) -> str:
    """漢字・カタカナをひらがなにする。タグ・英数字・記号・改行・空白はそのまま残す。"""
    pieces, position = [], 0
    for tag in TAG_RE.finditer(text):
        pieces += [_plain_to_hiragana(text[position:tag.start()]), tag.group()]
        position = tag.end()
    pieces.append(_plain_to_hiragana(text[position:]))
    return "".join(pieces)


def _plain_to_hiragana(text: str) -> str:
    text = _HALF_KANA_RE.sub(lambda m: unicodedata.normalize("NFKC", m.group()), text)
    return _JAPANESE_RE.sub(_reading, text.translate(_VARIANTS))


def count_chars(hiragana: str) -> tuple[int, int, int]:
    """
    (文字数, 8bit対応表にある文字だけの数, タグの個数) を返す。

    文字数は、改行・空白・記号も1文字とする。8bit対応表にある文字だけの数は、8bit値の列の長さにあたる。
    どちらもタグは1個を1文字とする。
    """
    rest, tags = TAG_RE.subn("", hiragana)
    return len(rest) + tags, sum(char in CODEBOOK_CHARS for char in rest) + tags, tags
