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
CREATE INDEX IF NOT EXISTS pending_events ON events (scope) WHERE server_id IS NULL;
"""


def synchronize(client: Client, database: Path, snapshot: Snapshot) -> dict:
    account_id = client.account_id()
    scope = f"{account_id}:{snapshot.collection_id}:{snapshot.language}"
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=30)) as db:
        db.executescript(_SCHEMA)
        _flush(db, scope, client)
        _queue_events(db, scope, snapshot)
        _flush(db, scope, client)
    return client.progress()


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
        if snapshot.deck_rules is not None:
            for (key,) in db.execute("SELECT DISTINCT metric FROM seen WHERE scope = ?", (scope,)):
                metrics.setdefault(key, set())
        replaced: list[str] = []
        queued: list[int] = []
        for metric, items in metrics.items():
            initialized = db.execute(
                "INSERT OR IGNORE INTO metrics (scope, metric) VALUES (?, ?)", (scope, metric)
            ).rowcount == 1
            days = snapshot.learned_days.get(metric, {})
            baseline = snapshot.baselines.get(metric, 0) if initialized else 0
            replacing = False
            fingerprint = snapshot.deck_rules.get(metric, "") if snapshot.deck_rules is not None else None
            stored = db.execute(
                "SELECT fingerprint FROM deck_rules WHERE scope = ? AND metric = ?", (scope, metric)
            ).fetchone()
            changed = fingerprint is not None and (not stored or stored[0] != fingerprint)
            if changed and not initialized:
                seen = {row[0] for row in db.execute(
                    "SELECT item FROM seen WHERE scope = ? AND metric = ?", (scope, metric)
                )}
                if seen - items:
                    old = db.execute(
                        """SELECT rowid, server_id, payload FROM events
                           WHERE scope = ? AND json_extract(payload, '$.metric') = ?""",
                        (scope, metric),
                    ).fetchall()
                    if any(server_id is None for _, server_id, _ in old):
                        continue  # Finish uploading an earlier batch before reconciling it.
                    baseline = max(0, sum(json.loads(payload)["amount"] for _, _, payload in old) - len(seen))
                    db.executemany("DELETE FROM events WHERE rowid = ?", ((row,) for row, _, _ in old))
                    db.execute("DELETE FROM seen WHERE scope = ? AND metric = ?", (scope, metric))
                    replaced.extend(server_id for _, server_id, _ in old)
                    replacing = True

            if changed:
                db.execute(
                    """INSERT INTO deck_rules (scope, metric, fingerprint) VALUES (?, ?, ?)
                       ON CONFLICT (scope, metric) DO UPDATE SET fingerprint = excluded.fingerprint""",
                    (scope, metric, fingerprint),
                )
            by_day: Counter[str | None] = Counter()
            for item in items:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO seen (scope, metric, item) VALUES (?, ?, ?)",
                    (scope, metric, item),
                ).rowcount
                if inserted:
                    by_day[days.get(item)] += 1
            undated = by_day.pop(None, 0) + baseline
            writes = [
                queue(metric, amount, occurred_at=f"{day}T00:00:00Z")
                for day, amount in sorted(by_day.items())
            ]
            if undated:
                writes.append(queue(metric, undated, baseline=initialized or replacing))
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
