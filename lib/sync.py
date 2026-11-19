"""Persist observed items and pending event writes before contacting Shinchoku."""

from __future__ import annotations

import json
import sqlite3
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
CREATE INDEX IF NOT EXISTS pending_events ON events (scope) WHERE server_id IS NULL;
"""


def synchronize(client: Client, database: Path, snapshot: Snapshot) -> dict:
    account_id = client.account_id()
    scope = f"{account_id}:{snapshot.collection_id}:{snapshot.language}"
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as db:
        db.executescript(_SCHEMA)
        _queue_events(db, scope, snapshot)
        pending = db.execute(
            "SELECT rowid, payload FROM events "
            "WHERE scope = ? AND server_id IS NULL ORDER BY rowid",
            (scope,),
        ).fetchall()
        for row, payload in pending:
            event_id = client.add_event(json.loads(payload))
            with db:
                db.execute("UPDATE events SET server_id = ? WHERE rowid = ?", (event_id, row))
    return client.progress()


def _queue_events(db: sqlite3.Connection, scope: str, snapshot: Snapshot) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()

    def queue(metric: str, amount: int | float, *, baseline: bool = False, occurred_at: str = timestamp) -> None:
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
        db.execute(
            "INSERT INTO events (scope, payload) VALUES (?, ?)", (scope, json.dumps(payload))
        )

    with db:
        # Serialize preparation before reading state, even when two windows sync.
        db.execute("BEGIN IMMEDIATE")
        for metric, items in snapshot.items.items():
            initialized = db.execute(
                "INSERT OR IGNORE INTO metrics (scope, metric) VALUES (?, ?)", (scope, metric)
            ).rowcount == 1
            before = db.total_changes
            db.executemany(
                "INSERT OR IGNORE INTO seen (scope, metric, item) VALUES (?, ?, ?)",
                ((scope, metric, item) for item in items),
            )
            amount = db.total_changes - before
            if initialized:
                amount += snapshot.baselines.get(metric, 0)
            if amount:
                queue(metric, amount, baseline=initialized)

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
