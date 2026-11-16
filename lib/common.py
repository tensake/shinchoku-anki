from __future__ import annotations

from typing import TYPE_CHECKING, Any

from aqt import mw

from .config import CATEGORY_LABELS

if TYPE_CHECKING:
    from anki.collection import Collection

PROFILE_REQUIRED = "Open a profile before changing the settings."


def collection() -> Collection:
    col = mw.col
    if col is None:
        raise RuntimeError(PROFILE_REQUIRED)
    return col


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def category_label(category: str) -> str:
    return CATEGORY_LABELS.get(category, category.title())


def quote_search(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def deck_query(deck: str, include_subdecks: bool = True) -> str:
    quoted = quote_search(deck.strip())
    query = f'deck:"{quoted}"'
    if not include_subdecks:
        query += f' -deck:"{quoted}::*"'
    return query
