"""メールの件名・本文から要件ジャンルIDを返す分類モジュール。

使用例:
    from classify_refactored import classify_mail

    mail = {"subject": subject, "body": body}
    genre_id = classify_mail(mail)

返り値:
    1～7: 判定された要件ジャンルID
    None: 件名・本文から分類可能な文章を取得できなかった場合

分類には、意味的類似度・特徴語一致度・KeyBERTによる重要語スコアを使用する。
モデルなどの初期化は最初の classify_mail() 呼び出し時に行い、
同一プロセス内では初期化済みのモデルと特徴量を再利用する。
"""

# ============================================================================
# 1. ライブラリ
# ============================================================================

import math
import re
import unicodedata
from functools import lru_cache
from collections import Counter

import numpy as np
from janome.tokenizer import Tokenizer
from keybert import KeyBERT
from keybert.backend import BaseEmbedder
from sentence_transformers import SentenceTransformer
from sklearn.feature_extraction.text import CountVectorizer

__all__ = ["classify_mail"]


# ============================================================================
# 2. 分類設定
# ============================================================================

# 文ベクトル化に使用するモデル
MODEL_NAME = "intfloat/multilingual-e5-base"

# 各分類スコアの統合時の重み
SEMANTIC_WEIGHT = 0.6
KEYWORD_WEIGHT = 0.2
IMPORTANT_WEIGHT = 0.2

# 重要語を抽出できなかった場合に使用する従来方式の重み
FALLBACK_SEMANTIC_WEIGHT = 0.7
FALLBACK_KEYWORD_WEIGHT = 0.3

# KeyBERTの重要語抽出設定
KEYWORD_TOP_N = 10
KEYWORD_DIVERSITY = 0.3
# KeyBERTがE5でベクトル化する候補語数の上限。
# 候補を絞ることで、長文メールの重要語抽出を軽量化する。
KEYWORD_MAX_FEATURES = 200
KEYWORD_EMBED_BATCH_SIZE = 64

# 意味的類似度の計算設定。
# 文を個別に処理せず、最大文字数ごとにまとめてベクトル化する。
SEMANTIC_CHUNK_MAX_CHARS = 250
SEMANTIC_BATCH_SIZE = 32

# ============================================================================
# 3. ジャンル定義
# ============================================================================

# 各ジャンルの説明文を意味的類似度の比較対象として使用する。
# 同じ説明文群から Janome で特徴語も抽出する。
GENRES = {
    1: {
        "name": "アカウント・認証",
        "descriptions": [
            "会員登録、新規アカウント作成、登録情報の変更に関する案内",
            "ログイン、パスワード変更、パスワード再設定に関する手続き",
            "本人確認、二段階認証、認証コード、認証情報の確認に関する通知",
            "メールアドレス、電話番号、住所などの会員情報の変更や更新に関する案内",
            "アカウントの有効化、登録解除、退会、アカウント情報の確認に関する通知",
        ],
    },
    2: {
        "name": "金銭・決済",
        "descriptions": [
            "商品やサービスの利用料金、請求金額、支払い期限に関する通知",
            "料金の支払い、決済完了、入金確認、口座振替に関する案内",
            "未払い料金、支払い遅延、請求残高、残高不足に関する通知",
            "返金、払い戻し、送金、振込、入金予定に関する案内",
            "クレジットカード決済、電子マネー、ポイント残高、利用明細に関する通知",
        ],
    },
    3: {
        "name": "注文・契約",
        "descriptions": [
            "商品の注文、購入、申込み、注文受付の完了に関する通知",
            "商品の購入内容、注文内容、申込内容の確認に関する案内",
            "サービスや商品の予約受付、予約完了、予約変更、予約キャンセルに関する通知",
            "契約の成立、契約更新、契約内容の変更、契約解除に関する案内",
            "商品の購入手続き、サービスの申込手続き、契約手続きの進捗に関する通知",
        ],
    },
    4: {
        "name": "配送・提供状況",
        "descriptions": [
            "商品の発送、出荷完了、配送開始に関する通知",
            "荷物の配送状況、配達予定日、配送状況の追跡に関する案内",
            "商品のお届け、配達完了、受取状況、配送先の確認に関する通知",
            "サービスの提供開始、利用開始可能時期、サービス提供完了に関する案内",
            "商品の到着遅延、配送トラブル、配送先変更、再配達に関する通知",
        ],
    },
    5: {
        "name": "セキュリティ・利用制限",
        "descriptions": [
            "不正アクセス、不審なログイン、通常と異なるアクセスの検知に関する警告",
            "アカウントの利用停止、アカウント制限、サービス利用制限に関する通知",
            "セキュリティ上の問題、情報漏洩、アカウント保護に関する重要な警告",
            "不審な取引、異常な操作、不正利用の疑いに関する注意喚起",
            "安全確認、緊急の本人確認、利用再開のための対応要求に関する通知",
        ],
    },
    6: {
        "name": "広告・勧誘",
        "descriptions": [
            "商品やサービスの宣伝、広告、販売促進を目的とした案内",
            "期間限定キャンペーン、割引、クーポン、特別価格に関する案内",
            "新商品、新サービス、新機能、セール、イベントの告知",
            "商品購入やサービス申込み、会員登録を促す営業や勧誘のメール",
            "ポイントプレゼント、特典、プレゼント企画、懸賞、無料提供に関する案内",
        ],
    },
    7: {
        "name": "その他の手続き・案内",
        "descriptions": [
            "特定のジャンルに分類されない一般的なお知らせや事務的な連絡",
            "各種手続き、申請、届出、登録内容の確認に関する案内",
            "問い合わせへの回答、質問への返答、一般的なカスタマーサポートに関するメール",
            "相談窓口、サポート対応、苦情や依頼の受付に関する案内",
            "サービスや取引の具体的な内容に該当しない規約変更、運営方針、一般通知に関する案内",
        ],
    },
}

# Janomeの形態素解析器は全処理で共通して使用する。
tokenizer = Tokenizer()

# ジャンル間で共通しやすく、特徴としての寄与が小さい語
STOPWORDS = {
    "関する", "案内", "通知", "メール",
    "お客様", "ユーザー", "各種",
    "内容", "情報", "一般", "対象",
    "提供", "説明", "方法",
}


# ============================================================================
# 4. メール本文の前処理
# ============================================================================

def clean_invisible_characters(text):
    """不可視文字や制御文字を除去し、Unicode表記と改行を整える。

    維持するもの:
        通常の日本語・英数字、半角/全角スペース、改行、タブ

    除去するもの:
        ゼロ幅文字、BOM、双方向制御文字、制御文字、書式制御文字など
    """
    if text is None:
        return ""

    if not isinstance(text, str):
        # float('nan') などの欠損値は空文字として扱う。
        if isinstance(text, float) and math.isnan(text):
            return ""
        text = str(text)

    cleaned = []

    for char in text:
        category = unicodedata.category(char)

        # 制御・書式制御・サロゲート・私用領域・未割当文字を除去する。
        # ただし、改行とタブは文章構造を保つため残す。
        if category in ("Cc", "Cf", "Cs", "Co", "Cn"):
            if char in ("\n", "\r", "\t"):
                cleaned.append(char)
            continue

        # Unicodeカテゴリだけでは除去できない不可視文字も除去する。
        if char in (
            "\u034f",  # Combining Grapheme Joiner
            "\u115f",  # Hangul Choseong Filler
            "\u1160",  # Hangul Jungseong Filler
            "\u3164",  # Hangul Filler
            "\u2800",  # Braille Pattern Blank
            "\u180e",  # Mongolian Vowel Separator
            "\u00ad",  # Soft Hyphen
        ):
            continue

        cleaned.append(char)

    text = "".join(cleaned)

    # 全角・半角などの互換文字を正規化する。
    text = unicodedata.normalize("NFKC", text)

    # 改行コードをLFに統一し、連続する半角スペース/タブを整理する。
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)

    return text.strip()


def split_sentences(text):
    """メール本文を文単位に分割し、短すぎる文を除外する。"""
    if text is None:
        return []

    sentences = re.split(r"[\n\r。！？!?]+", str(text))
    return [
        sentence.strip()
        for sentence in sentences
        if len(sentence.strip()) >= 5
    ]


def build_semantic_chunks(text, max_chars=SEMANTIC_CHUNK_MAX_CHARS):
    """複数の文をまとめ、意味的類似度計算用のチャンクを作る。

    従来は文ごとにE5でベクトル化していたため、短い文が多いメールほど
    ベクトル化対象が増えていた。ここでは隣接する文を最大 max_chars
    文字程度にまとめ、E5に渡す入力数を減らす。

    max_charsを超える長い一文は、文字数で分割して処理する。
    """
    sentences = split_sentences(text)
    chunks = []
    current_parts = []
    current_length = 0

    def flush():
        if current_parts:
            chunks.append("。".join(current_parts))
            current_parts.clear()

    for sentence in sentences:
        # 単独で上限を超える文は、先に現在のチャンクを確定して分割する。
        if len(sentence) > max_chars:
            flush()
            for start in range(0, len(sentence), max_chars):
                part = sentence[start:start + max_chars].strip()
                if len(part) >= 5:
                    chunks.append(part)
            current_length = 0
            continue

        added_length = len(sentence) + (1 if current_parts else 0)
        if current_parts and current_length + added_length > max_chars:
            flush()
            current_length = 0

        current_parts.append(sentence)
        current_length += len(sentence) + (1 if len(current_parts) > 1 else 0)

    flush()
    return chunks


# ============================================================================
# 5. Janomeによる名詞・特徴語の抽出
# ============================================================================

def janome_tokenize(text):
    """KeyBERT用に、本文から2文字以上の名詞を抽出する。"""
    tokens = tokenizer.tokenize(text)
    words = []

    for token in tokens:
        pos = token.part_of_speech.split(",")[0]

        # 名詞以外、1文字の語、ストップワードは候補から除外する。
        if pos != "名詞":
            continue

        word = token.surface.strip()
        if len(word) < 2 or word in STOPWORDS:
            continue

        words.append(word)

    return words


def extract_feature_words(text):
    """説明文またはメール本文から、単独名詞と複合名詞を抽出する。

    連続する名詞をまとめ、単独名詞に加えて2語・3語の連結語も候補にする。
    """
    tokens = tokenizer.tokenize(text)
    words = []
    noun_run = []

    def flush_nouns():
        """連続した名詞を単独語・複合語として words に追加する。"""
        if not noun_run:
            return

        # 連続名詞を構成する単独の名詞
        for word in noun_run:
            if len(word) >= 2:
                words.append(word)

        # 連続名詞から2語・3語の複合名詞を作る。
        for n in (2, 3):
            for i in range(len(noun_run) - n + 1):
                phrase = "".join(noun_run[i:i + n])
                if len(phrase) >= 2:
                    words.append(phrase)

        noun_run.clear()

    for token in tokens:
        pos = token.part_of_speech.split(",")[0]

        if pos == "名詞":
            noun_run.append(token.surface)
        else:
            flush_nouns()

    # 文末が名詞で終わる場合に残った名詞列を処理する。
    flush_nouns()

    return [word for word in words if word not in STOPWORDS]


# ============================================================================
# 6. ジャンルごとの特徴語と特徴語一致度
# ============================================================================

def build_genre_features(genres):
    """ジャンル説明文から特徴語を抽出し、TF-IDF形式の重みを付ける。

    TFはジャンル内での語の出現頻度、IDFは語が出現するジャンル数を基にする。
    最後にジャンルごとに重みの合計が1になるよう正規化する。
    """
    genre_counts = {}
    document_frequency = Counter()

    # 各ジャンルの説明文から特徴語の出現回数を取得する。
    for genre_id, genre in genres.items():
        text = " ".join(genre["descriptions"])
        counts = Counter(extract_feature_words(text))
        genre_counts[genre_id] = counts

        # 1ジャンル内で同じ語が何回出ても、DFには1回だけ加算する。
        document_frequency.update(counts.keys())

    num_genres = len(genres)
    genre_features = {}

    for genre_id, counts in genre_counts.items():
        weights = {}

        for word, frequency in counts.items():
            tf = 1 + math.log(frequency)
            idf = math.log(
                (num_genres + 1) / (document_frequency[word] + 1)
            ) + 1
            weights[word] = tf * idf

        # ジャンル内で重みを合計1にそろえる。
        total = sum(weights.values())
        if total > 0:
            weights = {
                word: weight / total
                for word, weight in weights.items()
            }

        genre_features[genre_id] = weights

    return genre_features


def calculate_keyword_score(text, genre_features):
    """メール本文と各ジャンルの特徴語を照合し、一致度を計算する。

    一致した特徴語の重みを合計する。結果にはスコアと一致語一覧を含める。
    """
    mail_words = set(extract_feature_words(text))
    results = {}

    for genre_id, features in genre_features.items():
        matched = [word for word in features if word in mail_words]
        score = sum(features[word] for word in matched)

        results[genre_id] = {
            "keyword_score": score,
            "matched_words": matched,
        }

    return results


# ============================================================================
# 7. KeyBERTによるメール内の重要語抽出
# ============================================================================

class E5KeyBERTBackend(BaseEmbedder):
    """KeyBERTからE5モデルを利用するための埋め込みバックエンド。

    E5の入力形式に合わせ、文書側の入力に "query: " を付けてベクトル化する。
    """

    def __init__(self, embedding_model):
        super().__init__()
        self.embedding_model = embedding_model

    def embed(self, documents, verbose=False):
        """文書群をE5でベクトル化し、正規化済み埋め込みを返す。"""
        if isinstance(documents, str):
            documents = [documents]

        inputs = ["query: " + str(document) for document in documents]

        return self.embedding_model.encode(
            inputs,
            batch_size=KEYWORD_EMBED_BATCH_SIZE,
            normalize_embeddings=True,
            show_progress_bar=verbose,
        )


def create_keyword_vectorizer():
    """KeyBERT用の日本語ベクトライザーを作成する。

    Janomeの名詞抽出をトークナイザーとして使い、単語と2語の組み合わせを候補にする。
    """
    return CountVectorizer(
        tokenizer=janome_tokenize,
        token_pattern=None,
        lowercase=False,
        ngram_range=(1, 2),
        max_features=KEYWORD_MAX_FEATURES,
    )


def extract_important_words(keyword_model, vectorizer, text):
    """KeyBERTでメール本文から重要語と重要度を抽出する。"""
    if not text.strip():
        return []

    return keyword_model.extract_keywords(
        text,
        vectorizer=vectorizer,
        top_n=KEYWORD_TOP_N,
        use_mmr=True,
        diversity=KEYWORD_DIVERSITY,
    )


def normalize_keyword(word):
    """重要語と特徴語を照合しやすくするため、語中の空白を除去する。"""
    return re.sub(r"[\s　]+", "", word)


def calculate_important_keyword_scores(important_words, genre_features):
    """KeyBERTの重要語と各ジャンルの特徴語を照合し、ジャンル別スコアを計算する。

    KeyBERTの重要度を合計1に正規化する。
    特徴語との完全一致は1.0、2文字以上の部分一致は0.5として扱い、
    さらにジャンル内の特徴語重みによる特異性を反映する。
    """
    scores = {genre_id: 0.0 for genre_id in genre_features}

    if not important_words:
        return scores

    importance_total = sum(
        max(float(score), 0.0)
        for word, score in important_words
    )
    if importance_total <= 0:
        return scores

    normalized_words = [
        (
            normalize_keyword(word),
            max(float(score), 0.0) / importance_total,
        )
        for word, score in important_words
    ]

    for genre_id, features in genre_features.items():
        max_feature_weight = max(features.values(), default=0)
        if max_feature_weight <= 0:
            continue

        for important_word, importance in normalized_words:
            best_match = 0.0

            for feature_word, feature_weight in features.items():
                normalized_feature = normalize_keyword(feature_word)

                # 完全一致を優先し、次に部分一致を評価する。
                if important_word == normalized_feature:
                    match = 1.0
                elif (
                    len(important_word) >= 2
                    and len(normalized_feature) >= 2
                    and (
                        important_word in normalized_feature
                        or normalized_feature in important_word
                    )
                ):
                    match = 0.5
                else:
                    continue

                # ジャンル内で相対的に重要な特徴語ほど一致度への寄与を大きくする。
                specificity = feature_weight / max_feature_weight
                best_match = max(best_match, match * specificity)

            scores[genre_id] += importance * best_match

    return scores


# ============================================================================
# 8. 文ベクトルモデルの読み込みとジャンル説明文のベクトル化
# ============================================================================

def load_model():
    """SentenceTransformerモデルを読み込む。"""
    return SentenceTransformer(MODEL_NAME)


def encode_genres(model):
    """全ジャンルの説明文を passage 形式でベクトル化する。

    戻り値は {genre_id: 説明文ベクトル群} の辞書。
    """
    genre_vectors = {}

    for genre_id, genre in GENRES.items():
        descriptions = [
            "passage: " + description
            for description in genre["descriptions"]
        ]
        vectors = model.encode(
            descriptions,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
        genre_vectors[genre_id] = vectors

    return genre_vectors


# ============================================================================
# 9. 分類器の初期化とメール分類
# ============================================================================

@lru_cache(maxsize=1)
def _load_classifier_resources():
    """分類に必要なモデル・特徴量を初期化して保持する。

    lru_cache により、最初の呼び出し時だけモデルを読み込む。
    2通目以降のメールでは、同じモデル・特徴量を再利用する。
    """
    model = load_model()
    genre_vectors = encode_genres(model)
    genre_features = build_genre_features(GENRES)

    keyword_model = KeyBERT(model=E5KeyBERTBackend(model))
    keyword_vectorizer = create_keyword_vectorizer()

    return (
        model,
        genre_vectors,
        genre_features,
        keyword_model,
        keyword_vectorizer,
    )


def classify_requirement(mail):
    """メール辞書を受け取り、要件ジャンルID（整数）を返す。

    Args:
        mail (dict): 次の形式のメール情報。
            {
                "subject": "メールの件名",
                "body": "メールの本文",
            }

    Returns:
        int | None:
            1～7の要件ジャンルID。
            分類可能な文章がない場合は None。

    Note:
        3種類のスコアと統合比率は維持するが、処理速度向上のため、
        意味的類似度は文単位ではなく最大250文字程度のチャンク単位で計算する。
        また、KeyBERTの候補語数を最大200に制限する。
        中間スコアやジャンル名は返さない。
    """
    if not isinstance(mail, dict):
        raise TypeError(
            "mail は {'subject': 件名, 'body': 本文} 形式の辞書で指定してください。"
        )

    # 件名・本文の欠損値や不可視文字を整えて分類対象の文章を作る。
    subject = clean_invisible_characters(mail.get("subject", ""))
    body = clean_invisible_characters(mail.get("body", ""))
    full_text = subject + "\n" + body

    semantic_chunks = build_semantic_chunks(full_text)
    if not semantic_chunks:
        return None

    # モデル等は初回だけロードし、以降のメールでは再利用する。
    (
        model,
        genre_vectors,
        genre_features,
        keyword_model,
        keyword_vectorizer,
    ) = _load_classifier_resources()

    # E5のクエリ形式で、複数文をまとめたチャンクを一括ベクトル化する。
    # チャンク化により、長文メールでもE5に渡す入力数を抑える。
    queries = ["query: " + chunk for chunk in semantic_chunks]
    sentence_vectors = model.encode(
        queries,
        batch_size=SEMANTIC_BATCH_SIZE,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )

    # 特徴語一致度と、KeyBERTによる重要語スコアを計算する。
    keyword_results = calculate_keyword_score(full_text, genre_features)
    important_words = extract_important_words(
        keyword_model,
        keyword_vectorizer,
        full_text,
    )
    important_scores = calculate_important_keyword_scores(
        important_words,
        genre_features,
    )

    # 全ジャンルの説明文ベクトルを連結し、類似度行列を一度だけ計算する。
    # その後、ジャンルごとの範囲に分けて従来と同じ最大類似度を取得する。
    genre_ids = list(genre_vectors.keys())
    prototype_counts = [len(genre_vectors[genre_id]) for genre_id in genre_ids]
    all_prototypes = np.concatenate(
        [genre_vectors[genre_id] for genre_id in genre_ids],
        axis=0,
    )
    all_similarities = sentence_vectors @ all_prototypes.T

    # 各ジャンルについて3種類のスコアを統合する。
    combined_scores = {}
    start = 0

    for genre_id, prototype_count in zip(genre_ids, prototype_counts):
        end = start + prototype_count
        genre_similarities = all_similarities[:, start:end]
        start = end

        # 各チャンクについて、最も類似するジャンル説明文との類似度を採用。
        chunk_scores = genre_similarities.max(axis=1)

        # 意味的類似度は上位3チャンクの平均を使用する。
        top_scores = np.sort(chunk_scores)[-3:]
        semantic_score = float(np.mean(top_scores))
        semantic_score = (semantic_score + 1) / 2

        keyword_score = keyword_results[genre_id]["keyword_score"]
        important_score = important_scores[genre_id]

        if important_words:
            # 重要語を抽出できた場合は3種類のスコアを統合。
            combined_score = (
                SEMANTIC_WEIGHT * semantic_score
                + KEYWORD_WEIGHT * keyword_score
                + IMPORTANT_WEIGHT * important_score
            )
        else:
            # 重要語を抽出できない場合は従来方式の2種類で統合。
            combined_score = (
                FALLBACK_SEMANTIC_WEIGHT * semantic_score
                + FALLBACK_KEYWORD_WEIGHT * keyword_score
            )

        combined_scores[genre_id] = combined_score

    # 最も統合スコアが高いジャンルのIDだけを返す。
    return max(combined_scores, key=combined_scores.get)
