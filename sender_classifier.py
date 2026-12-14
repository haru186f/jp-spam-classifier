"""
送信元分類モジュール。

GiNZA（ja_ginza_electra）の固有表現抽出で、件名・本文から企業名・サービス名らしき語を拾い、
DBの企業マスタ（companies）と照合して、送信元ジャンル（source_genres）を決める。

点数のつけ方（企業ごとに合計し、一番高い企業のジャンルを返す）
    Fromの表示名・ドメインに企業名がある   +3
    件名の固有表現に企業名がある           +2
    本文の固有表現に企業名がある           +1（1社につき最大3回まで）
合計が MIN_SCORE 未満なら分類せず None を返す（DBではNULL）。
"""
import re
from collections import defaultdict
from typing import NamedTuple

import classifier_data
import ginza_nlp
from ginza_nlp import normalize, term_pattern

HEADER_SCORE = 3
SUBJECT_SCORE = 2
BODY_SCORE = 1
BODY_MAX_MENTIONS = 3
MIN_SCORE = 2
FALLBACK_GENRE_ID = None            # 分類できなかったときの値。「その他」にするなら 13

# 企業名・サービス名として扱う固有表現（entity_labels.entity_label_id）
#   2: <__COMPANY__>  3: <__ORGANIZATION__>  5: <__PRODUCT__>
COMPANY_LIKE_ENTITY_LABEL_IDS = {2, 3, 5}


class _Alias(NamedTuple):
    text: str                       # normalize 済みの名前
    pattern: re.Pattern | None      # 文中から探す正規表現（None なら完全一致のみ）
    company: str                    # companies.company_name


_aliases: list[_Alias] | None = None
_genre_of: dict[str, int] = {}      # 企業名 -> 送信元ジャンルID
_label_ids: dict[str, int] = {}     # Ginzaのラベル -> 正規化ラベルID
_domain_companies: dict[str, str] = {}  # 送信元ドメイン -> 企業名


def setup(companies: dict[str, int], ginza_labels: dict[str, int]) -> None:
    """DBから読んだマスタを渡して準備する。起動時に1回だけ呼ぶ。"""
    global _aliases, _genre_of, _label_ids, _domain_companies
    owners = defaultdict(set)                       # 別名 -> その別名を持つ企業
    for name in companies:
        for alias in _variants(name):
            owners[alias].add(name)

    aliases = []
    for text, names in owners.items():
        if len({companies[name] for name in names}) > 1:
            continue                                # 別ジャンルの企業と取り違えるので使わない
        aliases.append(_Alias(text, term_pattern(text), sorted(names)[0]))

    _aliases, _genre_of, _label_ids = aliases, dict(companies), dict(ginza_labels)
    _domain_companies = dict(classifier_data.SENDER_DOMAIN_COMPANIES)


def _variants(name: str) -> set[str]:
    """企業名から、照合に使う名前の一覧を作る。"""
    variants = {normalize(name)}
    for part in re.split(r"[()（）\[\]【】]", name):            # "au (KDDI)" -> au / KDDI
        variants.add(normalize(part))
    variants.update(normalize(alias) for alias in classifier_data.COMPANY_ALIASES.get(name, []))
    variants.discard("")
    return variants


def _find(text: str) -> dict[str, int]:
    """text に出てくる企業を {企業名: 一致した名前の長さ} で返す。"""
    found: dict[str, int] = {}
    if not text:
        return found
    for alias in _aliases:
        if text == alias.text or (alias.pattern and alias.pattern.search(text)):
            found[alias.company] = max(found.get(alias.company, 0), len(alias.text))
    return found


def _is_company_like(ginza_label: str) -> bool:
    entity_label_id = _label_ids.get(ginza_label)
    if entity_label_id is None:                     # "Product_Other" などは "Product" として見る
        entity_label_id = _label_ids.get(ginza_label.split("_")[0])
    return entity_label_id in COMPANY_LIKE_ENTITY_LABEL_IDS


def classify_domain(from_address: str | None) -> int | None:
    """登録済みの送信元ドメインに一致した場合、その企業のジャンルを返す。

    送信元ドメインは本文中に登場する第三者企業より信頼できるため、
    完全一致またはサブドメイン一致を本文解析より優先する。
    """
    if not from_address:
        return None
    domain = from_address.rpartition("@")[2].strip().rstrip(".").casefold()
    if not domain or "@" in domain:
        return None
    matches = [
        (base, company)
        for base, company in _domain_companies.items()
        if domain == base or domain.endswith("." + base)
    ]
    if not matches:
        return None
    _base, company = max(matches, key=lambda item: len(item[0]))
    return _genre_of.get(company)


def classify_sender(mail: dict) -> int | None:
    """
    送信元ジャンル（source_genres.source_genre_id）を返す。分類できなければ None。

    mail には subject / body / from_name / from_address が入っている。
    """
    if _aliases is None:
        raise RuntimeError("sender_classifier.setup() を先に呼んでください。")
    # 送信元ドメインの確定情報を、本文に出てくる他社名より優先する。
    domain_genre = classify_domain(mail.get("from_address"))
    if domain_genre is not None:
        return domain_genre

    analysis = ginza_nlp.analyze(mail)

    score: dict[str, int] = defaultdict(int)
    longest: dict[str, int] = defaultdict(int)      # 同点のときは長い名前で一致した企業を優先

    def credit(company: str, points: int, length: int) -> None:
        score[company] += points
        longest[company] = max(longest[company], length)

    # 1. Fromの表示名
    for company, length in _find(normalize(mail.get("from_name") or "")).items():
        credit(company, HEADER_SCORE, length)

    # 2. Fromのドメイン（"mail.amazon.co.jp" -> mail / amazon / co / jp の各部分）
    in_domain: dict[str, int] = {}
    domain = (mail.get("from_address") or "").rpartition("@")[2]
    for label in domain.split("."):
        for company, length in _find(normalize(label)).items():
            in_domain[company] = max(in_domain.get(company, 0), length)
    for company, length in in_domain.items():
        credit(company, HEADER_SCORE, length)

    # 3. GiNZAが件名・本文から見つけた、企業名らしき固有表現
    in_subject: dict[str, int] = {}
    mentions: dict[str, int] = defaultdict(int)
    for entity in analysis.entities:
        if not _is_company_like(entity.label):
            continue
        for company, length in _find(entity.surface).items():
            if entity.in_subject:
                in_subject[company] = max(in_subject.get(company, 0), length)
            else:
                mentions[company] += 1
                longest[company] = max(longest[company], length)
    for company, length in in_subject.items():
        credit(company, SUBJECT_SCORE, length)
    for company, count in mentions.items():
        score[company] += BODY_SCORE * min(count, BODY_MAX_MENTIONS)

    if not score:
        return FALLBACK_GENRE_ID
    best = max(score, key=lambda company: (score[company], longest[company]))
    if score[best] < MIN_SCORE:
        return FALLBACK_GENRE_ID
    return _genre_of[best]
