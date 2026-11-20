import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from urllib.parse import urlencode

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

    def account_id(self):
        return "test-account"

    def add_event(self, payload):
        self.attempts.append(payload)
        stored = self.events.setdefault(payload["external_id"], payload)
        assert payload == stored
        if self.disconnect_once:
            self.disconnect_once = False
            raise RuntimeError("Connection dropped after the write")
        return str(len(self.events))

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
            self.assertNotIn("metadata", events[2])
            self.assertEqual(
                [(event["metric"], event["amount"]) for event in events],
                [("vocabulary", 12), ("grammar", 25.0), ("vocabulary", 1), ("grammar", 0.0)],
            )

    def test_learned_days_backfill_new_items_without_replaying_existing_uploads(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "sync.sqlite3"
            client = FakeClient()
            old = Snapshot("profile", "ja", {"vocabulary": {"sent"}}, {}, None)
            synchronize(client, db, old)
            snapshot = Snapshot(
                "profile", "ja",
                {"vocabulary": {"sent", "first", "second"}, "kanji": {"card:7"}},
                {}, None,
                learned_days={
                    "vocabulary": dict.fromkeys(("sent", "first", "second"), "2026-11-18"),
                    "kanji": {"card:7": "2026-11-19"},
                },
            )
            client.disconnect_once = True
            with self.assertRaisesRegex(RuntimeError, "Connection dropped"):
                synchronize(client, db, snapshot)
            synchronize(client, db, snapshot)
            self.assertEqual(client.attempts[1], client.attempts[2])
            events = list(client.events.values())
            self.assertEqual(len(events), 3)
            self.assertEqual(
                [(event["metric"], event["amount"], event["occurred_at"]) for event in events[1:]],
                [("vocabulary", 2, "2026-11-18T00:00:00Z"), ("kanji", 1, "2026-11-19T00:00:00Z")],
            )
            self.assertNotIn("metadata", events[1])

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
                collection.db.execute(
                    "INSERT INTO revlog (id,cid,usn,ease,ivl,lastIvl,factor,time,type) "
                    "VALUES (1795046400000, ?, 0, 3, 1, 0, 2500, 3600, 0)",
                    card_id,
                )
                snapshot = collect_snapshot(collection, config)
                db = Path(directory) / "sync.sqlite3"
                first = synchronize(client, db, snapshot)
                self.assertEqual(first["percentage"], 3.51)
                self.assertEqual(synchronize(client, db, snapshot), first)
                logs = client._json("/logs?" + urlencode({"source":"anki", "language":"ja"}))["logs"]
                self.assertEqual(
                    sorted((event["metric"], event["amount"]) for event in logs),
                    [("grammar", 50.0), ("study_time", 0.001), ("vocabulary", 1)],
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
                self.assertEqual(synchronize(client, db, collect_snapshot(collection, config)), after)
                logs = client._json("/logs?" + urlencode({"source":"anki", "language":"ja"}))["logs"]
                self.assertEqual(sorted(event["metric"] for event in logs), ["grammar", "study_time"])
            finally:
                collection.close()


if __name__ == "__main__":
    unittest.main()
