"""送信元分類モジュール。"""


def classify_sender(mail: dict) -> int | None:
    """
    送信元ジャンル（company_genres.company_genre_id）を返す。

    mail には subject / body / from_address などが入っている。
    現段階では分類しないため、常に None（DBではNULL）。
    """
    return None
