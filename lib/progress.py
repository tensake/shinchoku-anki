from __future__ import annotations

import html
import hashlib
import json
import re
import time
from typing import Any
from uuid import uuid4

from anki.utils import strip_html
from aqt import mw
from aqt.operations import QueryOp

from .client import Client
from .common import as_int, deck_query, quote_search
from .config import (
    CATEGORIES,
    CONFIG_PATH,
    COUNTING_LABELS,
    COUNTING_CARDS,
    COUNTING_PERCENT_COMPLETED,
    DEFAULT_CATEGORY,
    DEFAULT_COUNTING,
    normalize_language,
    load_config,
)

from .sync import Snapshot, synchronize

_SYNC_PATH = CONFIG_PATH.parent / "user_files" / "sync.sqlite3"
_COLLECTION_KEY = "shinchoku_collection_id"
_REFRESH_SECONDS = 30 * 60

_cache: dict[str, Any] = {
    "data": None,
    "error": None,
    "fetched_at": 0.0,
    "running": False,
    "generation": 0,
    "dirty": True,
}

_DISPLAY_STYLE = (
    "text-align: center; margin: -0.5em 0 0.5em 0; font-size: 16px; color: inherit;"
)


def _search_query(entry: dict[str, Any]) -> str:
    deck = str(entry.get("deck") or "")
    query = deck_query(deck, bool(entry.get("include_subdecks", True)))

    notetype = str(entry.get("notetype") or "").strip()
    if notetype:
        query += f' note:"{quote_search(notetype)}"'

    return query


def _expression_filter(entry: dict[str, Any]) -> str:
    expression = str(entry.get("expression") or "").strip()
    if not expression:
        return ""

    # Anki's real search term is is:suspended. Accept the common
    # "suspended" / "-suspended" spelling too.
    expression = re.sub(
        r"(?<![:\w-])(-?)suspended\b",
        lambda match: f"{match.group(1)}is:suspended",
        expression,
    )
    return f"({expression})"


def _combine_query(entry: dict[str, Any], *filters: str) -> str:
    parts = [_search_query(entry)]
    parts.extend(part for part in filters if part)
    return " ".join(parts)


def _note_value(note, field: str) -> str:
    if field not in note:
        return ""

    value = strip_html(note[field])
    return " ".join(value.split())


def _is_kanji(character: str) -> bool:
    code = ord(character)
    return (
        0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF or 0x20000 <= code <= 0x2A6DF
        or 0x2A700 <= code <= 0x2EE5F or 0x2F800 <= code <= 0x2FA1F
        or 0x30000 <= code <= 0x3347F
    )


def _learned_items(
    col,
    entry: dict[str, Any],
    kanji_intervals: dict[str, int] | None = None,
    kanji_days: dict[str, str | None] | None = None,
    kanji_deck_characters: set[str] | None = None,
) -> dict[str, str | None]:
    """Date each matching item by its earliest recorded answer among matching cards."""
    query = _combine_query(entry, _expression_filter(entry))
    cards = sorted(set(col.find_cards(query)))
    by_card = (entry.get("counting") or DEFAULT_COUNTING) == COUNTING_CARDS
    field = str(entry.get("field") or "").strip()
    items: dict[str, str | None] = {}
    note_items: dict[int, str] = {}
    note_kanji: dict[int, set[str]] = {}
    for start in range(0, len(cards), 900):
        batch = cards[start:start + 900]
        marks = ",".join("?" for _ in batch)
        rows = col.db.all(
            f"""SELECT c.id, c.nid, c.type, c.ivl, date(min(r.id) / 1000, 'unixepoch')
                FROM cards c LEFT JOIN revlog r ON r.cid = c.id
                  AND r.ease BETWEEN 1 AND 4 AND r.type IN (0, 1, 2, 3)
                WHERE c.id IN ({marks}) GROUP BY c.id""",
            *batch,
        )
        for card_id, note_id, card_type, interval, day in rows:
            if day is None and card_type == 0:
                continue
            if by_card:
                item = f"card:{card_id}"
            elif note_id in note_items:
                item = note_items[note_id]
            else:
                value = _note_value(col.get_note(note_id), field).casefold() if field else ""
                if field:
                    item = f"field:{hashlib.sha256(value.encode()).hexdigest()}" if value else ""
                else:
                    item = f"note:{note_id}"
                note_items[note_id] = item
            if item and (item not in items or (day and (items[item] is None or day < items[item]))):
                items[item] = day
            covers_kanji = kanji_deck_characters is not None and bool(item)
            if kanji_intervals is not None and (card_type != 0 or covers_kanji):
                if note_id not in note_kanji:
                    note = col.get_note(note_id)
                    text = _note_value(note, field) if field else strip_html(note.fields[0])
                    note_kanji[note_id] = {character for character in text if _is_kanji(character)}
                characters = note_kanji[note_id]
                if kanji_deck_characters is not None and covers_kanji:
                    kanji_deck_characters.update(characters)
                if card_type == 0:
                    continue
                days = max(1, interval) if card_type == 2 else 0
                for character in characters:
                    kanji_intervals[character] = max(days, kanji_intervals.get(character, 0))
                    if kanji_days is not None and (
                        character not in kanji_days
                        or (day and (kanji_days[character] is None or day < kanji_days[character]))
                    ):
                        kanji_days[character] = day
    return items


def _grammar_cards(col, entry: dict[str, Any]) -> tuple[set[int], set[int]]:
    query = _combine_query(entry, _expression_filter(entry))
    return set(col.find_cards(query)), set(col.find_cards(f"{query} -is:new"))


def count_deck(col, entry: dict[str, Any]) -> tuple[float, int | None]:
    """Return a deck's displayed value and, for percentages, its card total."""
    if entry.get("counting") == COUNTING_PERCENT_COMPLETED:
        eligible, studied = _grammar_cards(col, entry)
        return (len(studied) / len(eligible) * 100 if eligible else 0.0), len(eligible)
    return len(_learned_items(col, entry)), None


def count_deck_safe(col, entry: dict[str, Any]) -> tuple[float, int | None] | None:
    """Count a deck, logging and returning ``None`` if it fails."""
    try:
        return count_deck(col, entry)
    except Exception as exc:  # noqa: BLE001 - one bad deck must not break the rest
        print(f"Shinchoku: could not count deck {entry.get('deck')!r}: {exc}")
        return None


def _study_time(col, decks: list[dict[str, Any]]) -> dict[str, int]:
    # A card can be covered by several rules or both a parent and child deck.
    queries = {deck_query(entry["deck"], bool(entry.get("include_subdecks", True)))
               for entry in decks}
    cards = sorted({card for query in queries for card in col.find_cards(query)})
    by_day: dict[str, int] = {}
    for start in range(0, len(cards), 900):
        batch = cards[start:start + 900]
        marks = ",".join("?" for _ in batch)
        rows = col.db.all(
            f"""SELECT date(id / 1000, 'unixepoch') AS day, sum(time)
                FROM revlog WHERE cid IN ({marks}) AND ease BETWEEN 1 AND 4
                AND type IN (0, 1, 2, 3) AND time > 0 GROUP BY day""",
            *batch,
        )
        for day, elapsed in rows:
            if day:
                by_day[day] = by_day.get(day, 0) + elapsed
    return by_day


def collect_snapshot(col, config: dict[str, Any]) -> Snapshot:
    source_id = col.get_config(_COLLECTION_KEY)
    if not source_id:
        source_id = str(uuid4())
        col.set_config(_COLLECTION_KEY, source_id)

    baselines = config.get("baselines", {})
    starting_counts = {
        metric: max(0, as_int(baselines.get(metric, 0))) for metric in ("vocabulary", "kanji")
    }
    items: dict[str, set[str]] = {
        metric: set() for metric, amount in starting_counts.items() if amount
    }
    learned_days: dict[str, dict[str, str]] = {}
    rules: dict[str, list[tuple[str, str, str]]] = {}
    eligible: set[int] = set()
    studied: set[int] = set()
    grammar_configured = False
    language = normalize_language(config["server"]["language"])
    kanji_intervals: dict[str, int] | None = {} if language.split("-")[0] == "ja" else None
    extract_vocabulary_kanji = kanji_intervals is not None and config.get("extract_vocabulary_kanji", True)
    kanji_days: dict[str, str | None] | None = {} if extract_vocabulary_kanji else None
    kanji_deck_characters: set[str] = set()

    for entry in config["decks"]:
        deck = entry["deck"]
        if col.decks.id_for_name(deck) is None:
            raise ValueError(f"Deck {deck!r} was not found. Update its Shinchoku settings.")
        category = entry.get("category") or DEFAULT_CATEGORY
        counting = entry.get("counting") or DEFAULT_COUNTING
        percentage = counting == COUNTING_PERCENT_COMPLETED
        if (
            category not in CATEGORIES
            or counting not in COUNTING_LABELS
            or (category == "grammar") != percentage
        ):
            raise ValueError(
                f"Check the category and counting mode for {deck!r}. "
                "Grammar uses deck completion."
            )
        if percentage:
            deck_eligible, deck_studied = _grammar_cards(col, entry)
            grammar_configured = True
            eligible.update(deck_eligible)
            studied.update(deck_studied)
        else:
            query = _combine_query(entry, _expression_filter(entry))
            field = str(entry.get("field") or "").strip()
            learned = _learned_items(
                col, entry, kanji_intervals if category == "kanji" or extract_vocabulary_kanji else None,
                kanji_days=kanji_days if category == "vocabulary" else None,
                kanji_deck_characters=kanji_deck_characters if category == "kanji" else None,
            )
            rules.setdefault(category, []).append((query, counting, field))
            if category == "vocabulary" and extract_vocabulary_kanji:
                rules.setdefault("kanji", []).append((query, "kanji_from_words", field))
            items.setdefault(category, set()).update(learned)
            dates = learned_days.setdefault(category, {})
            for item, day in learned.items():
                if day and (item not in dates or day < dates[item]):
                    dates[item] = day

    if kanji_days:
        # Give a character's dedicated deck item priority over earlier vocabulary reviews.
        extracted = {character: day for character, day in kanji_days.items()
                     if character not in kanji_deck_characters}
        items.setdefault("kanji", set()).update(extracted)
        learned_days.setdefault("kanji", {}).update(
            (character, day) for character, day in extracted.items() if day
        )

    grammar = None
    if grammar_configured:
        grammar = round(len(studied) / len(eligible) * 100, 2) if eligible else 0.0
    elif (baseline := as_int(baselines.get("grammar"))) > 0:
        grammar = float(min(100, baseline))
    return Snapshot(
        source_id, language, items, starting_counts, grammar,
        _study_time(col, config["decks"]), learned_days,
        {key: json.dumps(sorted(set(values))) for key, values in rules.items()},
        kanji_intervals,
    )


def _configured(server: dict[str, Any]) -> bool:
    return bool(server.get("url") and server.get("username") and server.get("password"))


def _is_stale() -> bool:
    if _cache["error"]:
        # Retry a failed upload via the menu or after the normal refresh interval.
        return time.monotonic() - _cache["fetched_at"] >= _REFRESH_SECONDS
    return bool(_cache["dirty"]) or time.monotonic() - _cache["fetched_at"] >= _REFRESH_SECONDS


def _refresh_finished(generation: int, *, result=None, error=None) -> None:
    if generation != _cache["generation"]:
        return
    _cache.update(running=False, error=error, fetched_at=time.monotonic())
    if result is not None:
        _cache["data"] = result
    if mw.state == "deckBrowser" and mw.col is not None:
        mw.deckBrowser.refresh()


def refresh_progress(force: bool = False) -> None:
    """Read Anki in a collection operation and sync over HTTP off the UI thread."""
    config = load_config()
    server = config["server"]
    if (
        _cache["running"]
        or mw.col is None
        or not server.get("enabled", True)
        or not _configured(server)
        or (not force and not _is_stale())
    ):
        return

    generation = _cache["generation"]
    _cache.update(running=True, dirty=False)

    def failed(error: Exception) -> None:
        _refresh_finished(generation, error=str(error))

    def collected(snapshot: Snapshot) -> None:
        if generation != _cache["generation"]:
            return
        QueryOp(
            parent=mw,
            op=lambda _col: synchronize(Client(server), _SYNC_PATH, snapshot),
            success=lambda result: _refresh_finished(generation, result=result),
        ).failure(failed).without_collection().run_in_background()

    QueryOp(
        parent=mw,
        op=lambda col: collect_snapshot(col, config),
        success=collected,
    ).failure(failed).run_in_background()


def mark_collection_changed(changes, _handler) -> None:
    if changes.card or changes.note or changes.deck or changes.tag or changes.notetype:
        _cache["dirty"] = True


def invalidate_progress() -> None:
    """Keep callbacks from one profile or account from repainting another."""
    _cache.update(
        data=None, error=None, fetched_at=0.0, running=False, dirty=True,
        generation=_cache["generation"] + 1,
    )


def _display_text(config: dict[str, Any]) -> str:
    server = config["server"]
    if not server.get("enabled", True):
        return "Shinchoku sync is disabled."
    if not _configured(server):
        return "Shinchoku: Connect your account under Tools > Shinchoku: Configure."
    if _cache["running"]:
        return "Shinchoku: Syncing learning activity..."
    if _cache["error"]:
        return f"Shinchoku: {_cache['error']}"
    if data := _cache["data"]:
        stage = f" ({data['stage_title']})" if data["stage_title"] else ""
        return f"Japanese Progress: {data['percentage']:.2f}%{stage}."
    return "Shinchoku: Waiting to sync."


def render_progress() -> str:
    config = load_config()
    if _is_stale():
        refresh_progress()

    text = html.escape(_display_text(config))

    description = ""
    data = _cache["data"]
    if data and data.get("description"):
        description = " ".join(str(data["description"]).split())

    title = f' title="{html.escape(description, quote=True)}"' if description else ""

    return (
        f'<div class="shinchoku-progress" style="{_DISPLAY_STYLE}"{title}>{text}</div>'
    )


def add_progress_to_deck_browser(deck_browser, content) -> None:
    content.stats += render_progress()
