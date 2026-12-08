"""LIKE / ILIKE 樣式跳脫工具。"""

LIKE_ESCAPE = "\\"


def escape_like(term: str) -> str:
    """
    跳脫使用者輸入中的 LIKE 萬用字元（% _）與跳脫字元本身，讓它們只比對字面值。
    搭配 `.ilike(pattern, escape=LIKE_ESCAPE)` 使用；PostgreSQL 的預設跳脫字元也是反斜線。
    """
    return (
        term.replace(LIKE_ESCAPE, LIKE_ESCAPE * 2)
        .replace("%", LIKE_ESCAPE + "%")
        .replace("_", LIKE_ESCAPE + "_")
    )


def contains_pattern(term: str) -> str:
    return f"%{escape_like(term)}%"


def prefix_pattern(term: str) -> str:
    return f"{escape_like(term)}%"
