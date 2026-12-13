"""要件分類モジュール。"""


def classify_requirement(mail: dict) -> int | None:
    """
    要件ジャンル（requirement_genres.requirement_genre_id）を返す。

    mail には subject / body / from_address などが入っている。
    現段階では分類しないため、常に None（DBではNULL）。
    """
    return None
