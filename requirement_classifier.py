"""
要件分類モジュール。

GiNZA（ja_ginza_electra）でメールを形態素解析し、活用を原形に戻した語（見出し語）と本文の文字列を、
要件ジャンルごとのキーワード辞書（classifier_data.REQUIREMENT_KEYWORDS）と照合して要件ジャンルを決める。

GiNZAには文章を分類する機能がないため、ここで使っているのは形態素解析の結果までで、
判定そのものは辞書による点数づけ。

点数のつけ方（ジャンルごとに合計し、一番高いジャンルを返す）
    件名にキーワードがある          +2（キーワード1語につき）
    本文にキーワードがある          +1（同じ語は最大2回まで数える）
合計が MIN_SCORE 未満なら分類せず None を返す（DBではNULL）。同点のときは PRIORITY の順。
"""
import re

import ginza_nlp
from classifier_data import REQUIREMENT_KEYWORDS
from ginza_nlp import normalize, term_pattern

SUBJECT_SCORE = 2
BODY_MAX_HITS = 2
MIN_SCORE = 2
PRIORITY = [5, 3, 1, 2, 7, 4, 6]    # 同点のときに先に採用するジャンルID
FALLBACK_GENRE_ID = None            # 分類できなかったときの値。「その他」にするなら 8

_terms: dict[int, list[tuple[str, re.Pattern | None]]] | None = None


def _load_terms() -> dict[int, list[tuple[str, re.Pattern | None]]]:
    global _terms
    if _terms is None:
        _terms = {}
        for genre_id, words in REQUIREMENT_KEYWORDS.items():
            terms = {normalize(word) for word in words} - {""}
            _terms[genre_id] = [(term, term_pattern(term)) for term in sorted(terms)]
    return _terms


def classify_requirement(mail: dict) -> int | None:
    """
    要件ジャンル（requirement_genres.requirement_genre_id）を返す。分類できなければ None。

    mail には subject / body などが入っている。
    """
    analysis = ginza_nlp.analyze(mail)

    scores: dict[int, int] = {}
    for genre_id, terms in _load_terms().items():
        score = 0
        for term, pattern in terms:
            if pattern and pattern.search(analysis.subject):
                score += SUBJECT_SCORE
            hits = len(pattern.findall(analysis.body)) if pattern else 0
            hits = max(hits, analysis.lemmas.get(term, 0))    # 「届き」「届いた」→「届く」
            score += min(hits, BODY_MAX_HITS)
        scores[genre_id] = score

    def order(genre_id: int) -> tuple[int, int]:
        rank = PRIORITY.index(genre_id) if genre_id in PRIORITY else len(PRIORITY)
        return -scores[genre_id], rank

    best = min(scores, key=order)
    return best if scores[best] >= MIN_SCORE else FALLBACK_GENRE_ID
