"""
GiNZA（ja_ginza_electra）による解析と、分類モジュール共通の文字列処理。

メール1通につき解析は1回だけ行い、結果を mail["_analysis"] に入れておく。
送信元分類と要件分類は、どちらもこの結果を使う。
"""
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass

import config

_nlp = None

INSTALL_HELP = (
    "GiNZAが見つかりません。次のコマンドで入れてください。\n"
    "    pip install -U ginza ja-ginza-electra\n"
    "（spaCy/GiNZAが入らないときは、Pythonを3.10〜3.12にして試してください）"
)


# ---------------------------------------------------------------- 文字列の共通処理
def normalize(text: str) -> str:
    """
    照合用に文字列をそろえる。

    全角/半角・大文字/小文字を統一し、記号や空白の連続は半角スペース1個にする。
    例: "Yahoo!ショッピング" -> "yahoo ショッピング"
    """
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"[\W_]+", " ", text).strip()


def term_pattern(term: str) -> re.Pattern | None:
    """
    normalize 済みの語 term を探す正規表現を返す。

    英数字の途中にはマッチさせない（"ana" が "banana" に当たらないように）。
    短すぎる語（英字3文字未満・日本語1文字）は誤爆が多いので None を返す。
    None の語は「全体が完全に一致したとき」だけ使う。
    """
    if len(term) < (3 if term.isascii() else 2):
        return None
    left = r"(?<![a-z0-9])" if term[0].isascii() and term[0].isalnum() else ""
    right = r"(?![a-z0-9])" if term[-1].isascii() and term[-1].isalnum() else ""
    return re.compile(left + re.escape(term) + right)


# ---------------------------------------------------------------- GiNZAの読み込み
def load_model():
    """モデルを読み込む（2回目以降は読み込み済みのものを返す）。無ければ RuntimeError。"""
    global _nlp
    if _nlp is not None:
        return _nlp
    try:
        import spacy
    except ImportError as error:
        raise RuntimeError(INSTALL_HELP) from error
    if config.NLP_USE_GPU:
        spacy.prefer_gpu()
    try:
        _nlp = spacy.load(config.GINZA_MODEL)
    except OSError as error:                      # モデル未インストール
        raise RuntimeError(f"モデル {config.GINZA_MODEL} を読み込めません。\n{INSTALL_HELP}") from error
    return _nlp


# ---------------------------------------------------------------- メールの解析
@dataclass
class Entity:
    surface: str       # 固有表現の表層形（normalize 済み）
    label: str         # GiNZAのラベル（例: Company, City）
    in_subject: bool   # 件名の中にあったか


@dataclass
class Analysis:
    subject: str            # 件名（normalize 済み）
    body: str               # 本文の先頭 NLP_MAX_CHARS 文字（normalize 済み）
    entities: list[Entity]  # GiNZAが見つけた固有表現
    lemmas: Counter         # 見出し語（活用を原形に戻したもの）の出現回数


def analyze(mail: dict) -> Analysis:
    """件名と本文の先頭をGiNZAで解析する。同じメールでは2回目以降は結果を使い回す。"""
    cached = mail.get("_analysis")
    if cached is not None:
        return cached

    subject = mail.get("subject") or ""
    body = (mail.get("body") or "")[: config.NLP_MAX_CHARS]
    doc = load_model()(subject + "\n" + body)

    entities = []
    for ent in doc.ents:
        surface = normalize(ent.text)
        if surface:
            entities.append(Entity(surface, ent.label_, ent.start_char < len(subject)))

    lemmas = Counter(
        normalize(token.lemma_) for token in doc if not (token.is_punct or token.is_space)
    )
    lemmas.pop("", None)

    result = Analysis(normalize(subject), normalize(body), entities, lemmas)
    mail["_analysis"] = result
    return result
