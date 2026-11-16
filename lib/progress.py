from __future__ import annotations

import base64
import html
import json
import re
import time
from collections.abc import Mapping
from typing import Any
from urllib import parse, request
from urllib.error import HTTPError, URLError

from anki.utils import strip_html
from aqt import mw
from aqt.operations import QueryOp

from .common import as_int, deck_query, quote_search
from .config import (
    CATEGORIES,
    COUNTING_CARDS,
    COUNTING_PERCENT_COMPLETED,
    DEFAULT_CATEGORY,
    DEFAULT_COUNTING,
    load_config,
)

_API_DEFAULT = "/api/japanese-progress"
_REQUEST_TIMEOUT = 10
_REFRESH_MINUTES = 30
_RETRY_SECONDS = 60

_cache: dict[str, Any] = {
    "data": None,
    "counts": None,
    "error": None,
    "fetched_at": 0.0,
    "running": False,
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


def count_deck(col, entry: dict[str, Any]) -> tuple[float, int | None]:
    """Return a deck's value and, for percentage modes, its card total."""
    counting = str(entry.get("counting") or DEFAULT_COUNTING)
    query = _combine_query(entry, _expression_filter(entry))

    if counting == COUNTING_PERCENT_COMPLETED:
        total = len(col.find_cards(query))
        if not total:
            return 0.0, 0

        completed = len(col.find_cards(f"{query} -is:new"))
        return min(100.0, completed / total * 100.0), total

    if counting == COUNTING_CARDS:
        return len(col.find_cards(query)), None

    note_ids = col.find_notes(query)
    field = str(entry.get("field") or "").strip()
    if not field:
        # Without a field, fall back to distinct notes.
        return len(note_ids), None

    seen: set[str] = set()
    for note_id in note_ids:
        note = col.get_note(note_id)
        value = _note_value(note, field)
        if value:
            seen.add(value.casefold())

    return len(seen), None


def count_deck_safe(col, entry: dict[str, Any]) -> tuple[float, int | None] | None:
    """Count a deck, logging and returning ``None`` if it fails."""
    try:
        return count_deck(col, entry)
    except Exception as exc:  # noqa: BLE001 - one bad deck must not break the rest
        print(f"Shinchoku: could not count deck {entry.get('deck')!r}: {exc}")
        return None


def _collect_counts(col, config: dict[str, Any]) -> dict[str, int | float]:
    baselines = config.get("baselines", {})
    counts: dict[str, int | float] = {
        category: max(0, as_int(baselines.get(category, 0))) for category in CATEGORIES
    }

    # Weighted sums of percentage decks, so multiple percentage decks in one
    # category are combined by their card counts.
    percentage_totals: dict[str, list[float]] = {}

    for entry in config.get("decks", []):
        category = str(entry.get("category") or DEFAULT_CATEGORY)
        if category not in counts:
            continue

        result = count_deck_safe(col, entry)
        if result is None:
            continue

        value, total = result
        if total is None:
            counts[category] += max(0, int(value))
        else:
            bucket = percentage_totals.setdefault(category, [0.0, 0.0])
            bucket[0] += value * total
            bucket[1] += total

    for category, (weighted_sum, total) in percentage_totals.items():
        if total:
            counts[category] = round(min(100.0, weighted_sum / total), 2)

    return counts


def _endpoint(server: dict[str, Any]) -> str | None:
    raw_url = str(server.get("url") or "").strip()
    if not raw_url:
        return None

    if "://" not in raw_url:
        raw_url = "https://" + raw_url

    parts = parse.urlsplit(raw_url)
    if parts.scheme not in ("http", "https"):
        raise ValueError("server URL must start with http:// or https://")

    if parts.path and parts.path != "/":
        # The user supplied a complete API URL.
        path = parts.path
    else:
        path = str(server.get("api_path") or _API_DEFAULT).strip()
        if not path.startswith("/"):
            path = "/" + path

    return parse.urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _api_value(value) -> int | float:
    number = round(float(value), 2)
    return int(number) if number.is_integer() else number


def _fetch_progress(
    server: dict[str, Any], counts: Mapping[str, int | float]
) -> dict[str, Any]:
    endpoint = _endpoint(server)
    if not endpoint:
        raise ValueError("server URL is empty")

    params = {category: _api_value(counts.get(category, 0)) for category in CATEGORIES}
    url = f"{endpoint}?{parse.urlencode(params)}"

    headers = {
        "Accept": "application/json",
        "User-Agent": "Shinchoku/0.1",
    }

    username = str(server.get("username") or "")
    if username:
        password = str(server.get("password") or "")
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        headers["Authorization"] = f"Basic {token}"

    req = request.Request(url, headers=headers)

    # Retry once on transient network failures. The request runs in a
    # background thread, so a short sleep does not block the UI.
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with request.urlopen(req, timeout=_REQUEST_TIMEOUT) as response:
                body = response.read().decode("utf-8")
            break
        except HTTPError as exc:
            raise RuntimeError(f"server returned HTTP {exc.code}") from exc
        except (URLError, OSError) as exc:
            last_error = exc
            if attempt == 0:
                time.sleep(1)
    else:
        raise RuntimeError(f"could not reach server ({last_error})") from last_error

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError("server returned invalid JSON") from exc

    if not isinstance(payload, dict):
        raise TypeError("server returned an unexpected response")

    try:
        percentage = float(payload["percentage"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("server response has no percentage") from exc

    stage = payload.get("stage")
    if not isinstance(stage, dict):
        stage = {}

    return {
        "percentage": percentage,
        "stage_title": str(stage.get("title") or ""),
        "jp_title": str(stage.get("jp_title") or ""),
        "description": str(stage.get("description") or ""),
        "raw": payload,
    }


def _is_stale(config: dict[str, Any]) -> bool:
    server = config.get("server", {})
    if not server.get("enabled", True):
        return False

    fetched_at = float(_cache["fetched_at"] or 0.0)
    return (time.time() - fetched_at) >= _REFRESH_MINUTES * 60


def _finish_refresh() -> None:
    _cache["running"] = False

    # Refresh the main page so the new value appears immediately.
    if mw.state == "deckBrowser" and mw.col is not None:
        mw.deckBrowser.refresh()


def _mark_fetched() -> None:
    """Record a successful refresh and repaint the deck browser."""
    _cache["error"] = None
    _cache["fetched_at"] = time.time()
    _finish_refresh()


def _mark_failed(error: str) -> None:
    """Remember a failure but retry soon instead of after a full interval."""
    _cache["error"] = error
    _cache["fetched_at"] = time.time() - _REFRESH_MINUTES * 60 + _RETRY_SECONDS


def _on_count_failure(exc: Exception) -> None:
    print(f"Shinchoku: could not calculate progress: {exc}")
    _mark_failed(str(exc))
    _finish_refresh()


def _on_fetch_failure(exc: Exception) -> None:
    print(f"Shinchoku: could not fetch progress: {exc}")
    _mark_failed(str(exc))
    _finish_refresh()


def _after_counts(config: dict[str, Any], counts: Mapping[str, int | float]) -> None:
    _cache["counts"] = counts
    server = config.get("server", {})

    if not server.get("enabled", True):
        _mark_fetched()
        return

    QueryOp(
        parent=mw,
        op=lambda _col: _fetch_progress(server, counts),
        success=_after_fetch,
    ).failure(_on_fetch_failure).without_collection().run_in_background()


def _after_fetch(result: dict[str, Any]) -> None:
    _cache["data"] = result
    _mark_fetched()


def refresh_progress(force: bool = False) -> None:
    """Recalculate deck counts and fetch a new percentage in the background."""
    if _cache["running"]:
        return

    config = load_config()
    if not force and not _is_stale(config):
        return

    _cache["running"] = True

    QueryOp(
        parent=mw,
        op=lambda col: _collect_counts(col, config),
        success=lambda counts: _after_counts(config, counts),
    ).failure(_on_count_failure).run_in_background()


def invalidate_progress() -> None:
    """Forget cached values, e.g. when a profile is opened."""
    _cache["data"] = None
    _cache["counts"] = None
    _cache["error"] = None
    _cache["fetched_at"] = 0.0
    _cache["running"] = False


def _display_text(config: dict[str, Any]) -> str:
    server = config.get("server", {})

    if not server.get("enabled", True):
        return "Japanese Progress: server synchronization is disabled."

    data = _cache["data"]
    if data:
        text = f"Japanese Progress: {data['percentage']:.2f}%."
        if data["percentage"] <= 0:
            text += " Did you configure Shinchoku correctly?"
        elif data.get("stage_title"):
            text += f" You are {data['stage_title']}."

        return text

    if _cache["error"]:
        return "Japanese Progress: unavailable (server unreachable)."

    if _cache["running"]:
        return "Japanese Progress: loading..."

    return "Japanese Progress: not loaded yet."


def render_progress() -> str:
    config = load_config()
    if _is_stale(config):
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
