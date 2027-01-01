"""Opt-in starter winrate sharing: its own flag, batched, never double counted.

No network and no runtime/: every test points the module at its own temporary
directory and replaces the HTTP sender and the clock with fakes. The background
thread is never started; the tests drive ``process_once`` directly.
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import analytics.stats_share as stats_share


def _epoch(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc).timestamp()


class FakeSender:
    def __init__(self, statuses=None):
        self.statuses = list(statuses or [])
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(json.loads(json.dumps(payload)))
        if not self.statuses:
            return 201
        status = self.statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        return status


class StatsShareTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.now = _epoch("2026-12-19T10:00:00")
        self.sender = FakeSender()
        self._patches = [
            mock.patch.object(stats_share, "_DIR_OVERRIDE", self.dir),
            mock.patch.object(stats_share, "_SENDER_OVERRIDE", self.sender),
            mock.patch.object(stats_share, "_CLOCK", lambda: self.now),
            mock.patch.object(stats_share, "ensure_started", lambda: None),
            mock.patch.object(stats_share, "_PROCESS_TOKEN", "session-1"),
        ]
        for patch in self._patches:
            patch.start()
        stats_share._FLAG_CACHE.update({"path": None, "mtime": None, "value": False})

    def tearDown(self):
        for patch in reversed(self._patches):
            patch.stop()
        stats_share._FLAG_CACHE.update({"path": None, "mtime": None, "value": False})
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def config(self, **values):
        path = self.dir / "calibration_config.json"
        path.write_text(json.dumps(values), encoding="utf-8")
        stats_share._FLAG_CACHE.update({"path": None, "mtime": None, "value": False})

    def record(self, deck="WB", result="won", match_id=None, mode="starter"):
        return stats_share.record_match(match_id=match_id, mode=mode, deck=deck, result=result)

    def outbox(self):
        return json.loads(stats_share.outbox_path().read_text(encoding="utf-8"))

    def new_session(self):
        stats_share._PROCESS_TOKEN = "session-2"

    # -- the opt-in ------------------------------------------------------
    def test_off_by_default_records_and_sends_nothing(self):
        self.assertFalse(stats_share.is_enabled())
        self.assertFalse(self.record())
        stats_share.process_once()
        self.assertFalse(stats_share.outbox_path().exists())
        self.assertEqual(self.sender.payloads, [])

    def test_local_data_logging_alone_never_shares(self):
        self.config(data_logging_enabled=True, data_logging_matches_enabled=True,
                    data_logging_safety_enabled=True)
        self.assertFalse(stats_share.is_enabled())
        self.assertFalse(self.record())

    def test_only_a_literal_true_enables_it(self):
        self.config(stats_sharing_enabled="yes")
        self.assertFalse(stats_share.is_enabled())
        self.config(stats_sharing_enabled=True)
        self.assertTrue(stats_share.is_enabled())

    def test_switching_off_deletes_unsent_results(self):
        self.config(stats_sharing_enabled=True)
        self.assertTrue(self.record())
        self.assertTrue(stats_share.outbox_path().exists())
        self.config(stats_sharing_enabled=False)
        stats_share.process_once()
        self.assertFalse(stats_share.outbox_path().exists())
        self.assertEqual(self.sender.payloads, [])

    # -- what is counted -------------------------------------------------
    def test_only_known_starter_codes_and_won_or_lost(self):
        self.config(stats_sharing_enabled=True)
        self.assertFalse(self.record(deck=""))
        self.assertFalse(self.record(deck="BW"))
        self.assertFalse(self.record(deck="Merfolk"))
        self.assertFalse(self.record(result="unknown"))
        self.assertFalse(self.record(mode="historic"))
        self.assertTrue(self.record(deck="wb"))
        self.assertEqual(self.outbox()["open"]["decks"], {"WB": {"w": 1, "l": 0}})

    def test_the_same_match_is_counted_once(self):
        self.config(stats_sharing_enabled=True)
        self.assertTrue(self.record(match_id="m-1"))
        self.assertFalse(self.record(match_id="m-1"))
        self.assertTrue(self.record(match_id="m-2", result="lost"))
        self.assertEqual(self.outbox()["open"]["decks"], {"WB": {"w": 1, "l": 1}})

    # -- batching --------------------------------------------------------
    def test_open_batch_is_not_sent_until_due(self):
        self.config(stats_sharing_enabled=True)
        self.record()
        stats_share.process_once()
        self.assertEqual(self.sender.payloads, [])
        self.now += stats_share.BATCH_MAX_AGE_SEC
        stats_share.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.assertEqual(self.outbox()["pending"], [])

    def test_payload_holds_only_the_agreed_fields(self):
        self.config(stats_sharing_enabled=True)
        self.record(deck="WB", result="won")
        self.record(deck="WB", result="lost")
        self.record(deck="RG", result="won")
        self.new_session()
        stats_share.process_once()
        (payload,) = self.sender.payloads
        self.assertEqual(set(payload), {"v", "id", "day", "batch", "mode", "decks"})
        self.assertEqual(payload["mode"], "starter")
        self.assertEqual(payload["day"], "2026-12-19")
        self.assertRegex(payload["id"], r"^[0-9a-f]{64}$")
        self.assertEqual(payload["decks"], {"WB": {"w": 1, "l": 1}, "RG": {"w": 1, "l": 0}})

    def test_a_new_session_sends_the_previous_sessions_batch(self):
        self.config(stats_sharing_enabled=True)
        self.record()
        self.new_session()
        self.record(deck="UR")
        box = self.outbox()
        self.assertEqual(len(box["pending"]), 1)
        self.assertEqual(box["pending"][0]["decks"], {"WB": {"w": 1, "l": 0}})
        self.assertEqual(box["open"]["decks"], {"UR": {"w": 1, "l": 0}})

    def test_midnight_utc_splits_the_batch_and_the_id(self):
        self.config(stats_sharing_enabled=True)
        self.now = _epoch("2026-12-19T23:59:00")
        self.record()
        self.now = _epoch("2026-12-20T00:01:00")
        self.record(deck="UR")
        self.new_session()
        stats_share.process_once()
        days = [p["day"] for p in self.sender.payloads]
        self.assertEqual(days, ["2026-12-19", "2026-12-20"])
        self.assertNotEqual(self.sender.payloads[0]["id"], self.sender.payloads[1]["id"])

    def test_daily_id_is_stable_within_a_day(self):
        self.assertEqual(stats_share.daily_id("2026-12-19"), stats_share.daily_id("2026-12-19"))
        self.assertNotEqual(stats_share.daily_id("2026-12-19"), stats_share.daily_id("2026-12-20"))

    def test_a_full_counter_seals_the_batch(self):
        self.config(stats_sharing_enabled=True)
        for _ in range(stats_share.MAX_PER_FIELD):
            self.record()
        box = self.outbox()
        self.assertIsNone(box["open"])
        self.assertEqual(box["pending"][0]["decks"]["WB"]["w"], stats_share.MAX_PER_FIELD)

    # -- failures --------------------------------------------------------
    def test_network_error_retries_the_same_batch_id_with_backoff(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [OSError("offline")]
        self.record()
        self.new_session()
        stats_share.process_once()
        stats_share.process_once()  # still backing off
        self.assertEqual(len(self.sender.payloads), 1)
        self.now += stats_share.BACKOFF_BASE_SEC
        stats_share.process_once()
        self.assertEqual(len(self.sender.payloads), 2)
        self.assertEqual(self.sender.payloads[0]["batch"], self.sender.payloads[1]["batch"])
        self.assertEqual(self.outbox()["pending"], [])

    def test_429_or_5xx_stops_until_the_next_utc_day(self):
        for status in (429, 503, 500):
            with self.subTest(status=status):
                stats_share._clear()
                self.sender.payloads.clear()
                self.now = _epoch("2026-12-19T10:00:00")
                self.config(stats_sharing_enabled=True)
                self.sender.statuses = [status]
                self.record()
                self.new_session()
                stats_share.process_once()
                self.now += 3600
                stats_share.process_once()
                self.assertEqual(len(self.sender.payloads), 1)
                self.now = _epoch("2026-12-20T00:00:30")
                stats_share.process_once()
                self.assertEqual(len(self.sender.payloads), 2)
                stats_share._PROCESS_TOKEN = "session-1"

    def test_an_unreadable_config_neither_sends_nor_deletes(self):
        self.config(stats_sharing_enabled=True)
        self.record()
        self.new_session()
        (self.dir / "calibration_config.json").write_text('{"stats_sharing', encoding="utf-8")
        stats_share._FLAG_CACHE.update({"path": None, "mtime": None, "value": False})
        stats_share.process_once()
        self.assertTrue(stats_share.outbox_path().exists())
        self.assertEqual(self.sender.payloads, [])
        self.config(stats_sharing_enabled=True)
        stats_share.process_once()
        self.assertEqual(len(self.sender.payloads), 1)

    def test_a_redirect_is_retried_not_dropped(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [301]
        self.record()
        self.new_session()
        stats_share.process_once()
        self.assertEqual(len(self.outbox()["pending"]), 1)

    def test_a_4xx_drops_the_batch(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [400]
        self.record()
        self.new_session()
        stats_share.process_once()
        self.assertEqual(self.outbox()["pending"], [])

    def test_batches_older_than_yesterday_expire(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [OSError("offline")]
        self.record()
        self.new_session()
        stats_share.process_once()
        self.now = _epoch("2026-12-21T12:00:00")
        stats_share.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.assertEqual(self.outbox()["pending"], [])

    def test_a_damaged_outbox_never_raises(self):
        self.config(stats_sharing_enabled=True)
        stats_share.outbox_path().write_text("{not json", encoding="utf-8")
        self.assertTrue(self.record())
        stats_share.process_once()

    def test_record_never_raises(self):
        self.config(stats_sharing_enabled=True)
        with mock.patch.object(stats_share, "_save", side_effect=OSError("disk full")):
            self.assertFalse(self.record())

    # -- switching off during a send, and the shared secret ----------------
    def queue_two_batches(self):
        self.config(stats_sharing_enabled=True)
        self.record("WB")
        self.new_session()
        self.record("UG")  # seals the first batch
        stats_share._PROCESS_TOKEN = "session-3"

    def test_switching_off_during_a_send_stops_the_remaining_batches(self):
        for back_on in (False, True):
            with self.subTest(back_on=back_on):
                self.sender.payloads.clear()
                self.queue_two_batches()

                def sender(payload):
                    self.sender(payload)
                    self.config(stats_sharing_enabled=False)
                    stats_share.process_once()
                    if back_on:
                        self.config(stats_sharing_enabled=True)
                    return 201

                with mock.patch.object(stats_share, "_SENDER_OVERRIDE", sender):
                    stats_share.process_once()
                self.assertEqual(len(self.sender.payloads), 1)
                self.assertFalse(stats_share.outbox_path().exists())

    def test_parallel_first_use_creates_one_secret(self):
        barrier = threading.Barrier(8)
        values = []
        writes = []
        write_text = Path.write_text

        def slow_write(path, *args, **kwargs):
            writes.append(path)
            time.sleep(0.05)  # without the lock the others read "missing" now
            return write_text(path, *args, **kwargs)

        def work():
            barrier.wait()
            values.append(stats_share._secret())

        threads = [threading.Thread(target=work) for _ in range(8)]
        with mock.patch.object(Path, "write_text", slow_write):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(values), 8)
        self.assertEqual(set(values), {stats_share._secret()})

    def test_an_unreadable_secret_is_never_replaced(self):
        secret = stats_share._secret()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                stats_share._secret()
        self.assertEqual(stats_share._secret(), secret)


if __name__ == "__main__":
    unittest.main()
