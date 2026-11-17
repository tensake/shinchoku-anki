from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from aqt import mw

from .client import DEFAULT_URL

ADDON_PACKAGE = __name__.split(".")[0]
CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"

CATEGORY_LABELS = {
    "vocabulary": "Vocabulary",
    "kanji": "Kanji",
    "grammar": "Grammar",
}
CATEGORIES = tuple(CATEGORY_LABELS)
DEFAULT_CATEGORY = "vocabulary"

COUNTING_CARDS = "cards"
COUNTING_UNIQUE_FIELD = "unique_field"
COUNTING_PERCENT_COMPLETED = "percent_completed"
COUNTING_MODES = (
    (COUNTING_CARDS, "Number of cards"),
    (COUNTING_UNIQUE_FIELD, "Number of cards (unique by field)"),
    (COUNTING_PERCENT_COMPLETED, "Percentage of deck completion"),
)
COUNTING_LABELS = dict(COUNTING_MODES)
DEFAULT_COUNTING = COUNTING_CARDS
FIELD_COUNTING = (COUNTING_UNIQUE_FIELD,)


def normalize_language(value: str) -> str:
    value = value.strip().lower()
    parts = value.split("-")
    if (
        len(value) > 35
        or not value.isascii()
        or not 2 <= len(parts[0]) <= 8
        or not parts[0].isalpha()
        or any(not 1 <= len(part) <= 8 or not part.isalnum() for part in parts[1:])
    ):
        raise ValueError("Enter a language tag such as ja or en.")
    return value


def _deep_merge(defaults: dict[str, Any], user: Any) -> dict[str, Any]:
    """Merge user values over defaults without mutating the defaults."""
    result = copy.deepcopy(defaults)
    if not isinstance(user, dict):
        return result

    for key, value in user.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)

    return result


def load_defaults() -> dict[str, Any]:
    """Read the default configuration from the shipped ``config.json``."""
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Shinchoku: could not read {CONFIG_PATH.name}: {exc}")
        return {}

    return data if isinstance(data, dict) else {}


def load_config() -> dict[str, Any]:
    """Return the current configuration."""
    user_config = mw.addonManager.getConfig(ADDON_PACKAGE) or {}
    config = _deep_merge(load_defaults(), user_config)

    server = config["server"]
    if server.pop("api_path", None) and str(server.get("url", "")).rstrip("/") in {
        "https://10ku.net", "https://10ku.net/api/japanese-progress"
    }:
        server.update(url=DEFAULT_URL, username="", password="")

    # Ignore malformed deck entries
    config["decks"] = [
        entry
        for entry in config.get("decks", [])
        if isinstance(entry, dict) and entry.get("deck")
    ]

    return config


def save_config(config: dict[str, Any]) -> None:
    """Persist the configuration using Anki's add-on config system."""
    mw.addonManager.writeConfig(ADDON_PACKAGE, config)
