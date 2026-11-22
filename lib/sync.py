"""Persist observed items and pending event writes before contacting Shinchoku."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .client import Client


@dataclass
class Snapshot:
    collection_id: str
    language: str
    items: dict[str, set[str]]
    baselines: dict[str, int]
    grammar: float | None
    study_ms: dict[str, int] = field(default_factory=dict)
    learned_days: dict[str, dict[str, str]] = field(default_factory=dict)
    deck_rules: dict[str, str] | None = None
    kanji_intervals: dict[str, int] | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    scope TEXT NOT NULL,
    metric TEXT NOT NULL,
    snapshot REAL,
    PRIMARY KEY (scope, metric)
);
CREATE TABLE IF NOT EXISTS seen (
    scope TEXT NOT NULL,
    metric TEXT NOT NULL,
    item TEXT NOT NULL,
    learned_day TEXT,
    PRIMARY KEY (scope, metric, item)
);
CREATE TABLE IF NOT EXISTS study_time (
    scope TEXT NOT NULL,
    day TEXT NOT NULL,
    sent_millionths INTEGER NOT NULL,
    PRIMARY KEY (scope, day)
);
CREATE TABLE IF NOT EXISTS events (
    scope TEXT NOT NULL,
    payload TEXT NOT NULL,
    server_id TEXT
);
CREATE TABLE IF NOT EXISTS deck_rules (
    scope TEXT NOT NULL,
    metric TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    PRIMARY KEY (scope, metric)
);
CREATE TABLE IF NOT EXISTS replacements (
    scope TEXT PRIMARY KEY,
    removed TEXT NOT NULL,
    queued TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS learning_data_revisions (
    scope TEXT PRIMARY KEY,
    revision INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_events ON events (scope) WHERE server_id IS NULL;
"""


def synchronize(client: Client, database: Path, snapshot: Snapshot) -> dict:
    account_id = client.account_id()
    scope = f"{account_id}:{snapshot.collection_id}:{snapshot.language}"
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=30)) as db:
        db.executescript(_SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not any(column[1] == "learned_day" for column in db.execute("PRAGMA table_info(seen)")):
                db.execute("ALTER TABLE seen ADD COLUMN learned_day TEXT")
        _recover_deleted_history(db, scope, client, snapshot.language)
        _flush(db, scope, client)
        _queue_events(db, scope, snapshot)
        _flush(db, scope, client)
        if snapshot.kanji_intervals is not None:
            client.replace_kanji_maturity(snapshot.collection_id, snapshot.language, snapshot.kanji_intervals)
    return client.progress()


def _recover_deleted_history(db: sqlite3.Connection, scope: str, client: Client, language: str) -> None:
    revision = client.learning_data_revision()
    with db:
        db.execute("BEGIN IMMEDIATE")
        known = db.execute(
            "SELECT revision FROM learning_data_revisions WHERE scope = ?", (scope,)
        ).fetchone()
        if known is not None and (revision is None or revision <= known[0]):
            return

        reset = revision is not None and revision > (known[0] if known else 0)
        if not reset and db.execute(
            "SELECT 1 FROM events WHERE scope = ? AND server_id IS NOT NULL LIMIT 1", (scope,)
        ).fetchone():
            # A wipe on a server without reset tracking can leave only the local history.
            reset = not client.has_anki_history(language)
        if reset:
            db.execute("UPDATE events SET server_id = NULL WHERE scope = ?", (scope,))
        if revision is not None:
            db.execute(
                """INSERT INTO learning_data_revisions (scope, revision) VALUES (?, ?)
                   ON CONFLICT (scope) DO UPDATE SET revision = excluded.revision""",
                (scope, revision),
            )


def _flush(db: sqlite3.Connection, scope: str, client: Client) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        replacement = db.execute(
            "SELECT removed, queued FROM replacements WHERE scope = ?", (scope,)
        ).fetchone()
        if replacement:
            removed, queued = map(json.loads, replacement)
            events = [
                json.loads(db.execute(
                    "SELECT payload FROM events WHERE scope = ? AND rowid = ?", (scope, row)
                ).fetchone()[0]) for row in queued
            ]
            ids = client.replace_events(removed, events)
            db.executemany(
                "UPDATE events SET server_id = ? WHERE scope = ? AND rowid = ?",
                ((event_id, scope, row) for event_id, row in zip(ids, queued, strict=True)),
            )
            db.execute("DELETE FROM replacements WHERE scope = ?", (scope,))

    while True:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM replacements WHERE scope = ?", (scope,)).fetchone():
                # Another worker staged a replacement while we were draining regular writes.
                break
            pending = db.execute(
                "SELECT rowid, payload FROM events WHERE scope = ? AND server_id IS NULL ORDER BY rowid LIMIT 1",
                (scope,),
            ).fetchone()
            if pending is None:
                return
            row, payload = pending
            event_id = client.add_event(json.loads(payload))
            db.execute("UPDATE events SET server_id = ? WHERE rowid = ?", (event_id, row))
    _flush(db, scope, client)



def _queue_events(db: sqlite3.Connection, scope: str, snapshot: Snapshot) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()

    def queue(metric: str, amount: int | float, *, baseline: bool = False, occurred_at: str = timestamp) -> int:
        payload = {
            "metric": metric,
            "amount": amount,
            "source": "anki",
            "language": snapshot.language,
            "occurred_at": occurred_at,
            "external_id": str(uuid4()),
        }
        if baseline:
            payload["metadata"] = {"baseline": True}
        cursor = db.execute(
            "INSERT INTO events (scope, payload) VALUES (?, ?)", (scope, json.dumps(payload))
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    with db:
        # Serialize preparation before reading state, even when two windows sync.
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM replacements WHERE scope = ?", (scope,)).fetchone():
            return
        metrics = dict(snapshot.items)
        for (key,) in db.execute("SELECT metric FROM metrics WHERE scope = ? AND metric != 'grammar'", (scope,)):
            metrics.setdefault(key, set())
        replaced: list[str] = []
        queued: list[int] = []
        for metric, items in metrics.items():
            initialized = db.execute(
                "INSERT OR IGNORE INTO metrics (scope, metric) VALUES (?, ?)", (scope, metric)
            ).rowcount == 1
            seen_count = db.execute(
                "SELECT count(*) FROM seen WHERE scope = ? AND metric = ?", (scope, metric)
            ).fetchone()[0]
            old = db.execute(
                """SELECT rowid, server_id, payload FROM events
                   WHERE scope = ? AND json_extract(payload, '$.metric') = ?""",
                (scope, metric),
            ).fetchall()
            if any(server_id is None for _, server_id, _ in old):
                continue  # Finish uploading an earlier batch before reconciling it.

            sent: Counter[tuple[str, bool]] = Counter()
            for _, _, raw in old:
                payload = json.loads(raw)
                key = (payload["occurred_at"][:10], bool(payload.get("metadata", {}).get("baseline")))
                sent[key] += payload["amount"]
            baseline = snapshot.baselines.get(metric, 0) if initialized else max(0, sent.total() - seen_count)

            fingerprint = snapshot.deck_rules.get(metric, "") if snapshot.deck_rules is not None else None
            stored = db.execute(
                "SELECT fingerprint FROM deck_rules WHERE scope = ? AND metric = ?", (scope, metric)
            ).fetchone()
            changed = fingerprint is not None and (not stored or stored[0] != fingerprint)
            prune = changed or (metric == "kanji" and snapshot.kanji_intervals is not None)
            if prune:
                db.executemany(
                    "DELETE FROM seen WHERE scope = ? AND metric = ? AND item = ?",
                    ((scope, metric, item) for (item,) in db.execute(
                        "SELECT item FROM seen WHERE scope = ? AND metric = ?", (scope, metric)
                    ).fetchall() if item not in items),
                )
            if changed:
                db.execute(
                    """INSERT INTO deck_rules (scope, metric, fingerprint) VALUES (?, ?, ?)
                       ON CONFLICT (scope, metric) DO UPDATE SET fingerprint = excluded.fingerprint""",
                    (scope, metric, fingerprint),
                )
            days = snapshot.learned_days.get(metric, {})
            db.executemany(
                """INSERT INTO seen (scope, metric, item, learned_day) VALUES (?, ?, ?, ?)
                   ON CONFLICT (scope, metric, item) DO UPDATE SET learned_day = excluded.learned_day
                   WHERE excluded.learned_day IS NOT NULL AND seen.learned_day IS NOT excluded.learned_day""",
                ((scope, metric, item, days.get(item)) for item in items),
            )
            by_day = dict(db.execute(
                """SELECT learned_day, count(*) FROM seen WHERE scope = ? AND metric = ?
                   GROUP BY learned_day""",
                (scope, metric),
            ))
            undated = by_day.pop(None, 0)
            earliest = min(by_day, default=None) or min(snapshot.study_ms, default=None)
            if earliest is None:
                earliest = min((day for day, _ in sent), default=timestamp[:10])
            desired = Counter({(day, False): amount for day, amount in by_day.items()})
            if baseline or undated:
                desired[earliest, True] = baseline + undated

            # Keep existing event IDs when all changes can be represented as additions.
            replacing = bool(sent - desired)
            if replacing:
                db.executemany("DELETE FROM events WHERE rowid = ?", ((row,) for row, _, _ in old))
                replaced.extend(server_id for _, server_id, _ in old)
            writes = [
                queue(metric, amount, baseline=opening, occurred_at=f"{day}T00:00:00Z")
                for (day, opening), amount in sorted((desired if replacing else desired - sent).items())
            ]
            if replacing:
                queued.extend(writes)
        if replaced:
            db.execute(
                "INSERT INTO replacements (scope, removed, queued) VALUES (?, ?, ?)",
                (scope, json.dumps(replaced), json.dumps(queued)),
            )

        if snapshot.grammar is not None:
            changed = db.execute(
                """INSERT INTO metrics (scope, metric, snapshot) VALUES (?, 'grammar', ?)
                   ON CONFLICT (scope, metric) DO UPDATE SET snapshot = excluded.snapshot
                   WHERE metrics.snapshot IS NOT excluded.snapshot""",
                (scope, snapshot.grammar),
            ).rowcount
            if changed:
                queue("grammar", snapshot.grammar)

        for day, milliseconds in sorted(snapshot.study_ms.items()):
            recorded = db.execute(
                "SELECT sent_millionths FROM study_time WHERE scope = ? AND day = ?",
                (scope, day),
            ).fetchone()
            previous = recorded[0] if recorded else 0
            total = (milliseconds * 1_000_000 + 1_800_000) // 3_600_000
            if total <= previous:
                continue
            queue("study_time", (total - previous) / 1_000_000,
                  occurred_at=f"{day}T00:00:00Z")
            db.execute(
                """INSERT INTO study_time (scope, day, sent_millionths) VALUES (?, ?, ?)
                   ON CONFLICT (scope, day) DO UPDATE SET sent_millionths = excluded.sent_millionths""",
                (scope, day, total),
            )
