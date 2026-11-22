import json
import os
import sqlite3
import sys
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from urllib.parse import urlencode
from urllib.request import Request
from zipfile import ZipFile

from anki.collection import Collection
from anki.lang import set_lang

# Load the add-on modules without executing the menu setup in Anki's GUI.
package = ModuleType("test_addon")
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
set_lang("en_US")

from test_addon.lib.client import Client, _account_key, server_origin
from test_addon.lib.progress import collect_snapshot
from test_addon.lib.sync import Snapshot, synchronize


class FakeClient(Client):
    def __init__(self):
        self.events = {}
        self.attempts = []
        self.disconnect_once = False
        self.revision = 0
        self.maturity = {}
        self.disconnect_replacement_once = False

    def account_id(self):
        return "test-account"

    def learning_data_revision(self):
        return self.revision

    def replace_kanji_maturity(self, collection_id, language, intervals):
        self.maturity[(collection_id, language)] = intervals.copy()

    def has_anki_history(self, language):
        return any(event["language"] == language for event in self.events.values())

    def add_event(self, payload):
        self.attempts.append(payload)
        stored = self.events.setdefault(payload["external_id"], payload)
        assert payload == stored
        if self.disconnect_once:
            self.disconnect_once = False
            raise RuntimeError("Connection dropped after the write")
        return payload["external_id"]

    def replace_events(self, removed, events):
        for event_id in removed:
            self.events.pop(event_id, None)
        ids = [self.add_event(event) for event in events]
        if self.disconnect_replacement_once:
            self.disconnect_replacement_once = False
            raise RuntimeError("Connection dropped after the replacement")
        return ids

    def progress(self):
        return {"percentage": 0.0}


class SyncTests(unittest.TestCase):
    def test_origin_and_basic_auth_transport(self):
        self.assertEqual(server_origin("localhost:1040"), "http://localhost:1040")
        self.assertEqual(server_origin("learn.example.org"), "https://learn.example.org")
        self.assertEqual(server_origin("https://learn.example.org/api/japanese-progress"), "https://learn.example.org")
        for url in ("http://learn.example.org", "https://user@learn.example.org", "https://learn.example.org/other"):
            with self.assertRaises(ValueError):
                server_origin(url)

    def test_password_derivation_matches_miiru(self):
        credential, wrapping_key = _account_key(
            "fixture password 日本語", "AAECAwQFBgcICQoLDA0ODw=="
        )
        self.assertEqual(
            credential,
            "sk1.166af7075aabed68c89ce6fb0ea5bc3f2110a0cfd57ae27b455ec75e885270d8",
        )
        self.assertEqual(
            wrapping_key.hex(),
            "9b3f1c8998bf0eba6526bea95e0bb9b040f28855a371226e838e9033b628b1b9",
        )

    def test_sync_counts_each_item_once_and_only_sends_changed_grammar(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "sync.sqlite3"
            client = FakeClient()
            snapshot = Snapshot("profile", "ja", {"vocabulary": {"a", "b"}}, {"vocabulary": 10}, 25.0)
            synchronize(client, db, snapshot)
            synchronize(client, db, snapshot)
            snapshot.items["vocabulary"] = {"b", "c"}
            snapshot.grammar = 0.0
            synchronize(client, db, snapshot)
            snapshot.items["vocabulary"] = {"a", "b", "c"}
            synchronize(client, db, snapshot)
            events = list(client.events.values())
            self.assertEqual(events[0]["metadata"], {"baseline": True})
            self.assertEqual(
                [(event["metric"], event["amount"]) for event in events],
                [("vocabulary", 12), ("grammar", 25.0), ("vocabulary", 1), ("grammar", 0.0)],
            )

    def test_review_history_corrects_existing_vocabulary_and_kanji(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "sync.sqlite3"
            client = FakeClient()
            old = Snapshot(
                "profile", "ja", {"vocabulary": {"sent", "second"}, "kanji": {"card:7"}},
                {"vocabulary": 10, "kanji": 2}, None, {"2026-11-17": 1800000},
            )
            synchronize(client, db, old)
            # Emulate a journal from before per-item review dates were persisted.
            with sqlite3.connect(db) as connection:
                connection.execute("ALTER TABLE seen DROP COLUMN learned_day")
            study = next(event for event in client.events.values() if event["metric"] == "study_time")
            snapshot = Snapshot(
                "profile", "ja",
                {"vocabulary": {"sent", "first", "second"}, "kanji": {"card:7"}},
                old.baselines, None, old.study_ms,
                learned_days={
                    "vocabulary": {"sent": "2026-11-18", "second": "2026-11-19", "first": "2026-11-19"},
                    "kanji": {"card:7": "2026-11-19"},
                },
            )
            client.disconnect_replacement_once = True
            with self.assertRaisesRegex(RuntimeError, "Connection dropped"):
                synchronize(client, db, snapshot)
            synchronize(client, db, snapshot)
            attempts = len(client.attempts)
            synchronize(client, db, snapshot)
            self.assertEqual(len(client.attempts), attempts)
            self.assertEqual(client.events[study["external_id"]], study)
            self.assertEqual(
                sorted((event["metric"], event["occurred_at"][:10], event["amount"],
                        event.get("metadata", {}).get("baseline", False))
                       for event in client.events.values() if event["metric"] != "study_time"),
                [("kanji", "2026-11-19", 1, False), ("kanji", "2026-11-19", 2, True),
                 ("vocabulary", "2026-11-18", 1, False), ("vocabulary", "2026-11-18", 10, True),
                 ("vocabulary", "2026-11-19", 2, False)],
            )

    def test_study_time_sends_only_new_answer_time_for_each_utc_day(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "sync.sqlite3"
            client = FakeClient()
            snapshot = Snapshot("profile", "ja", {}, {}, None, {"2026-11-19": 1800000})
            synchronize(client, db, snapshot)
            synchronize(client, db, snapshot)
            snapshot.study_ms["2026-11-19"] = 2700000
            synchronize(client, db, snapshot)
            self.assertEqual(
                [(event["metric"], event["amount"], event["occurred_at"])
                 for event in client.events.values()],
                [("study_time", 0.5, "2026-11-19T00:00:00Z"),
                 ("study_time", 0.25, "2026-11-19T00:00:00Z")],
            )

    def test_data_reset_restores_history_and_retries_without_duplicates(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "sync.sqlite3"
            client = FakeClient()
            snapshot = Snapshot(
                "profile", "ja", {"vocabulary": {"word"}}, {}, 25.0,
                study_ms={"2026-11-18": 1800000, "2026-11-19": 900000},
                learned_days={"vocabulary": {"word": "2026-11-18"}},
            )
            synchronize(client, db, snapshot)
            history = dict(client.events)

            client.events.clear()
            client.revision += 1
            # A record synced from another collection after the wipe doesn't hide the reset.
            other = Snapshot("other", "ja", {"kanji": {"card:1"}}, {}, None)
            synchronize(client, db, other)
            existing = dict(client.events)
            client.disconnect_once = True
            with self.assertRaisesRegex(RuntimeError, "Connection dropped"):
                synchronize(client, db, snapshot)
            synchronize(client, db, snapshot)
            self.assertEqual(client.events, existing | history)
            attempts = len(client.attempts)
            synchronize(client, db, snapshot)
            synchronize(client, db, other)
            self.assertEqual(len(client.attempts), attempts)

    def test_sync_recovers_a_wipe_on_a_server_without_reset_tracking(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "sync.sqlite3"
            client = FakeClient()
            client.revision = None
            snapshot = Snapshot("profile", "ja", {}, {}, None, {"2026-11-19": 1800000})
            synchronize(client, db, snapshot)
            history = dict(client.events)
            synchronize(client, db, snapshot)
            self.assertEqual(len(client.attempts), 1)

            client.events.clear()
            synchronize(client, db, snapshot)
            synchronize(client, db, snapshot)
            self.assertEqual(client.events, history)
            self.assertEqual(len(client.attempts), 2)

    def test_retry_keeps_exact_payload_after_server_commits(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "sync.sqlite3"
            client = FakeClient()
            client.disconnect_once = True
            snapshot = Snapshot("profile", "ja", {"kanji": {"card:1"}}, {}, None)
            with self.assertRaisesRegex(RuntimeError, "Connection dropped"):
                synchronize(client, db, snapshot)
            synchronize(client, db, snapshot)
            self.assertEqual(len(client.events), 1)
            self.assertEqual(client.attempts[0], client.attempts[1])

    def test_an_anki_collection_honors_rules_and_deduplicates(self):
        with TemporaryDirectory() as directory:
            collection = Collection(str(Path(directory) / "collection.anki2"))
            try:
                config = self.populate_collection(collection)
                card_id, duplicate = collection.find_cards('deck:"Japanese"')
                collection.db.executemany(
                    "INSERT INTO revlog (id,cid,usn,ease,ivl,lastIvl,factor,time,type) "
                    "VALUES (?, ?, 0, 3, 1, 0, 12400, 12400, 0)",
                    [(1795046400000, card_id), (1794960000000, duplicate)],
                )
                snapshot = collect_snapshot(collection, config)
                self.assertEqual(len(snapshot.items["vocabulary"]), 1)
                self.assertEqual(snapshot.grammar, 50.0)
                self.assertEqual(snapshot.study_ms, {"2026-11-18": 12400, "2026-11-19": 12400})
                self.assertEqual(list(snapshot.learned_days["vocabulary"].values()), ["2026-11-18"])
                self.assertEqual(collect_snapshot(collection, config).collection_id, snapshot.collection_id)
            finally:
                collection.close()

    def test_kanji_maturity_uses_best_current_interval_from_both_decks(self):
        with TemporaryDirectory() as directory:
            collection = Collection(str(Path(directory) / "collection.anki2"))
            try:
                vocabulary = collection.decks.id("Vocabulary")
                kanji = collection.decks.id("Kanji")
                notetype = collection.models.by_name("Basic")
                for deck, front, back, card_type, interval, rev_ms in (
                    (vocabulary, "<b>日本海空川</b>", "説明", 2, 45, 1795046400000),
                    (vocabulary, "木", "tree", 1, 0, 1795132800000),
                    (vocabulary, "新", "new", 0, 0, None),
                    (kanji, "prompt", "日", 2, 10, 1794960000000),
                    (kanji, "prompt", "鬱", 2, 90, 1794873600000),
                    (kanji, "prompt", "海", 2, 10, 1795219200000),
                    (kanji, "prompt", "空", 2, 10, 1795219200001),
                    (kanji, "prompt", "川", 2, 10, 1795219200002),
                    (kanji, "prompt", "星", 2, 10, 1795219200003),
                    (kanji, "prompt", "山", 2, 10, 1795219200004),
                ):
                    note = collection.new_note(notetype)
                    note["Front"] = front
                    note["Back"] = back
                    collection.add_note(note, deck)
                    card = note.cards()[0]
                    card.type = card.queue = card_type
                    card.ivl = interval
                    collection.update_card(card)
                    if rev_ms is not None:
                        collection.db.execute(
                            "INSERT INTO revlog (id,cid,usn,ease,ivl,lastIvl,factor,time,type) "
                            "VALUES (?, ?, 0, 3, 1, 0, 2500, 1000, 0)",
                            rev_ms,
                            card.id,
                        )
                config = {
                    "server": {"language": "ja"},
                    "decks": [
                        {"deck": "Vocabulary", "category": "vocabulary", "counting": "cards"},
                        {"deck": "Kanji", "category": "kanji", "counting": "cards", "field": "Back"},
                    ],
                }
                snapshot = collect_snapshot(collection, config)
                self.assertEqual(snapshot.kanji_intervals, {
                    "日": 45, "本": 45, "海": 45, "空": 45, "川": 45, "木": 0,
                    "鬱": 90, "星": 10, "山": 10,
                })
                self.assertEqual(
                    {item for item in snapshot.items["kanji"] if not item.startswith("card:")},
                    {"本", "木"},
                )
                client = FakeClient()
                db = Path(directory) / "sync.sqlite3"
                synchronize(client, db, snapshot)
                self.assertEqual(client.maturity[(snapshot.collection_id, "ja")], snapshot.kanji_intervals)
                kanji_events = sorted(
                    (event["occurred_at"][:10], event["amount"], event.get("metadata", {}).get("baseline", False))
                    for event in client.events.values()
                    if event["metric"] == "kanji"
                )
                self.assertEqual(
                    kanji_events,
                    [("2026-11-17", 1, False), ("2026-11-18", 1, False),
                     ("2026-11-19", 1, False), ("2026-11-20", 1, False), ("2026-11-21", 5, False)],
                )
                attempts = len(client.attempts)
                synchronize(client, db, snapshot)
                self.assertEqual(len(client.attempts), attempts)
                config["extract_vocabulary_kanji"] = False
                dedicated_only = collect_snapshot(collection, config)
                self.assertEqual(dedicated_only.items["vocabulary"], snapshot.items["vocabulary"])
                self.assertEqual(dedicated_only.kanji_intervals, {
                    "日": 10, "海": 10, "空": 10, "川": 10, "鬱": 90, "星": 10, "山": 10,
                })
                synchronize(client, db, dedicated_only)
                self.assertEqual(sum(e["amount"] for e in client.events.values() if e["metric"] == "kanji"), 7)
                config["extract_vocabulary_kanji"] = True
                synchronize(client, db, collect_snapshot(collection, config))
                self.assertEqual(sum(e["amount"] for e in client.events.values() if e["metric"] == "kanji"), 9)
                config["decks"] = []
                synchronize(client, db, collect_snapshot(collection, config))
                self.assertEqual(client.maturity[(snapshot.collection_id, "ja")], {})
                self.assertFalse(any(event["metric"] == "kanji" for event in client.events.values()))
            finally:
                collection.close()

    def test_vocabulary_only_deck_populates_kanji_metric_and_prunes_reset_cards(self):
        with TemporaryDirectory() as directory:
            collection = Collection(str(Path(directory) / "collection.anki2"))
            try:
                deck_id = collection.decks.id("Vocabulary")
                notetype = collection.models.by_name("Basic")
                cards = []
                for word, rev_ms in (("日本", 1794960000000), ("日本語", 1795046400000)):
                    note = collection.new_note(notetype)
                    note["Front"] = word
                    note["Back"] = "meaning"
                    collection.add_note(note, deck_id)
                    card = note.cards()[0]
                    card.type = card.queue = 2
                    card.ivl = 30
                    collection.update_card(card)
                    collection.db.execute(
                        "INSERT INTO revlog (id,cid,usn,ease,ivl,lastIvl,factor,time,type) "
                        "VALUES (?, ?, 0, 3, 1, 0, 2500, 1000, 0)",
                        rev_ms,
                        card.id,
                    )
                    cards.append(card)
                config = {
                    "server": {"language": "ja"},
                    "decks": [
                        {"deck": "Vocabulary", "category": "vocabulary", "counting": "cards", "field": "Front"},
                    ],
                }
                client = FakeClient()
                db = Path(directory) / "sync.sqlite3"
                snapshot = collect_snapshot(collection, config)
                synchronize(client, db, snapshot)
                kanji_total = sum(e["amount"] for e in client.events.values() if e["metric"] == "kanji")
                self.assertEqual(kanji_total, 3)
                self.assertEqual(len(client.maturity[(snapshot.collection_id, "ja")]), 3)
                attempts = len(client.attempts)
                synchronize(client, db, snapshot)
                self.assertEqual(len(client.attempts), attempts)

                cards[1].type = cards[1].queue = 0
                cards[1].ivl = 0
                collection.update_card(cards[1])
                updated = collect_snapshot(collection, config)
                synchronize(client, db, updated)
                kanji_total = sum(e["amount"] for e in client.events.values() if e["metric"] == "kanji")
                self.assertEqual(kanji_total, 2)
                self.assertEqual(len(client.maturity[(updated.collection_id, "ja")]), 2)
            finally:
                collection.close()

    @staticmethod
    def populate_collection(collection):
        deck_id = collection.decks.id("Japanese")
        notetype = collection.models.by_name("Basic")
        for word in ("<b>Word</b>", " word "):
            note = collection.new_note(notetype)
            note["Front"] = word
            note["Back"] = "Definition"
            collection.add_note(note, deck_id)
        (card_id, _) = collection.find_cards('deck:"Japanese"')
        card = collection.get_card(card_id)
        card.type = 2
        card.queue = 2
        collection.update_card(card)
        vocab = {"deck": "Japanese", "category": "vocabulary", "counting": "unique_field", "field": "Front"}
        grammar = {"deck": "Japanese", "category": "grammar", "counting": "percent_completed"}
        return {
            "server": {"language": "ja"},
            "decks": [vocab, dict(vocab), grammar, dict(grammar)],
            "baselines": {},
        }

    @unittest.skipUnless(os.getenv("SHINCHOKU_E2E_URL"), "requires a disposable Shinchoku server")
    def test_anki_collection_posts_events_to_real_server(self):
        client = Client({
            "url": os.environ["SHINCHOKU_E2E_URL"],
            "username": os.environ["SHINCHOKU_E2E_USERNAME"],
            "password": os.environ["SHINCHOKU_E2E_PASSWORD"],
        })
        with TemporaryDirectory() as directory:
            collection = Collection(str(Path(directory) / "collection.anki2"))
            try:
                config = self.populate_collection(collection)
                card_id = collection.find_cards('deck:"Japanese" is:review')[0]
                card = collection.get_card(card_id)
                card.ivl = 42
                collection.update_card(card)
                note = collection.get_note(card.nid)
                note["Front"] = "<b>日本</b>"
                collection.update_note(note)
                collection.db.execute(
                    "INSERT INTO revlog (id,cid,usn,ease,ivl,lastIvl,factor,time,type) "
                    "VALUES (1795046400000, ?, 0, 3, 1, 0, 2500, 3600, 0)",
                    card_id,
                )
                snapshot = collect_snapshot(collection, config)
                db = Path(directory) / "sync.sqlite3"
                first = synchronize(client, db, snapshot)
                self.assertEqual(first["percentage"], 3.52)
                self.assertEqual(synchronize(client, db, snapshot), first)
                def exported_intervals():
                    request = Request(client.origin + "/api/v1/me/export", headers=client.headers)
                    with client.opener.open(request, timeout=10) as response:
                        with ZipFile(BytesIO(response.read())) as archive:
                            snapshots = json.loads(archive.read("kanji-maturity.json"))
                            return next(row["intervals"] for row in snapshots
                                        if row["collection_id"] == snapshot.collection_id)

                self.assertEqual(exported_intervals(), {"日": 42, "本": 42})
                logs = client._json("/logs?" + urlencode({"source":"anki", "language":"ja"}))["logs"]
                self.assertEqual(
                    sorted((event["metric"], event["amount"]) for event in logs),
                    [("grammar", 50.0), ("kanji", 2), ("study_time", 0.001), ("vocabulary", 1)],
                    json.dumps(logs),
                )
                self.assertTrue(all(event["id"] and event["external_id"] for event in logs))
                vocab = next(event for event in logs if event["metric"] == "vocabulary")
                self.assertEqual(vocab["occurred_at"][:10], "2026-11-19")
                self.assertFalse(vocab["metadata"].get("baseline"))
                daily = client._json("/metrics/daily?" + urlencode({
                    "metric": "vocabulary", "language": "ja", "from": "2026-11-18", "to": "2026-11-21",
                }))
                self.assertEqual([point["value"] for point in daily["points"]], [0, 1, 0])
                for rule in config["decks"]:
                    if rule.get("category") == "vocabulary":
                        rule["expression"] = "-is:review"
                after = synchronize(client, db, collect_snapshot(collection, config))
                self.assertEqual(after["percentage"], 3.5)
                self.assertEqual(exported_intervals(), {})
                self.assertEqual(synchronize(client, db, collect_snapshot(collection, config)), after)
                logs = client._json("/logs?" + urlencode({"source":"anki", "language":"ja"}))["logs"]
                self.assertEqual(sorted(event["metric"] for event in logs), ["grammar", "study_time"])
            finally:
                collection.close()


if __name__ == "__main__":
    unittest.main()
