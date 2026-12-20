"""Opt-in session report upload: same switch as sharing, one report per session.

No network and no runtime/: the module points at a temporary directory, the
HTTP sender, clock and record source are fakes, the thread never starts.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import analytics.data_log as data_log
import analytics.session_upload as session_upload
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
            return 200
        status = self.statuses.pop(0)
        if isinstance(status, Exception):
            raise status
        return status


def match(epoch, result="won", match_id="m-1", deck="WB"):
    return {"ts": "", "epoch": epoch, "match_id": match_id, "mode": "starter", "deck": deck,
            "opponent_deck": "inferred WU", "opponent_colours": "WU", "opponent_cards": ["Opt"],
            "duration_sec": 300.0, "result": result, "turns": 9, "safety_concede": False,
            "on_play": True}


def concede(epoch, match_id="m-1"):
    return {"ts": "", "epoch": epoch, "match_id": match_id, "reason": "stall", "mode": "starter",
            "deck": "WB", "opponent_deck": "unknown", "hand": [{"grp_id": 1, "name": "x" * 400}],
            "outside_hand": [], "top_revealed": False, "battlefield": [], "opponent_battlefield": [],
            "stack": [], "opponent_stack": [], "target_in_progress": False, "choice_on_stack": False}


class SessionUploadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.now = _epoch("2026-12-20T10:00:00")
        self.sender = FakeSender()
        self.matches, self.concedes = [], []
        self._patches = [
            mock.patch.object(stats_share, "_DIR_OVERRIDE", self.dir),
            mock.patch.object(session_upload, "_SENDER_OVERRIDE", self.sender),
            mock.patch.object(session_upload, "_CLOCK", lambda: self.now),
            mock.patch.object(session_upload, "_RECORDS_OVERRIDE", lambda: (self.matches, self.concedes)),
            mock.patch.object(session_upload, "ensure_started", lambda: None),
        ]
        for patch in self._patches:
            patch.start()
        stats_share._FLAG_CACHE.update({"path": None, "mtime": None, "value": False})

    def tearDown(self):
        for patch in reversed(self._patches):
            patch.stop()
        stats_share._FLAG_CACHE.update({"path": None, "mtime": None, "value": False})
        self._tmp.cleanup()

    def config(self, **values):
        (self.dir / "calibration_config.json").write_text(json.dumps(values), encoding="utf-8")
        stats_share._FLAG_CACHE.update({"path": None, "mtime": None, "value": False})

    def outbox(self):
        return json.loads(session_upload.outbox_path().read_text(encoding="utf-8"))

    # -- switch ----------------------------------------------------------
    def test_nothing_happens_while_sharing_is_off(self):
        self.config(stats_sharing_enabled=False)
        session_upload.start_session()
        session_upload.process_once()
        self.assertFalse(session_upload.outbox_path().exists())
        self.assertEqual(self.sender.payloads, [])

    def test_switching_off_deletes_the_queue(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.assertTrue(session_upload.outbox_path().exists())
        self.config(stats_sharing_enabled=False)
        session_upload.process_once()
        self.assertFalse(session_upload.outbox_path().exists())

    def test_sharing_records_both_local_datasets(self):
        with mock.patch.object(data_log, "_flags", lambda: {d: False for d in data_log.DATASETS}):
            self.config(stats_sharing_enabled=False)
            self.assertFalse(data_log.is_enabled())
            self.config(stats_sharing_enabled=True)
            self.assertTrue(data_log.is_enabled())
            for dataset in data_log.DATASETS:
                self.assertTrue(data_log.is_enabled(dataset))
            self.assertFalse(data_log.is_enabled("nonsense"))

    # -- sessions --------------------------------------------------------
    def test_the_previous_session_is_sent_at_the_next_start(self):
        self.config(stats_sharing_enabled=True)
        start = self.now
        session_upload.start_session()
        first = self.outbox()["current"]["session"]
        self.matches = [match(start + 60, "won"), match(start + 600, "lost", "m-2")]
        self.concedes = [concede(start + 590, "m-2")]
        self.now = start + 3600
        session_upload.start_session()
        session_upload.process_once()

        self.assertEqual(len(self.sender.payloads), 1)
        payload = self.sender.payloads[0]
        self.assertEqual(payload["session"], first)
        self.assertEqual(payload["install"], session_upload.install_id())
        self.assertRegex(payload["install"], r"^[0-9a-f]{32}$")
        report = payload["report"]
        self.assertEqual(len(report["matches"]), 2)
        self.assertEqual(len(report["concedes"]), 1)
        self.assertEqual(set(report["summary"]), {"matches", "concedes"})
        self.assertEqual(self.outbox()["pending"], [])
        self.assertNotEqual(self.outbox()["current"]["session"], first)

    def test_match_ids_are_hashed_but_still_join(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.matches = [match(self.now + 10, match_id="arena-guid")]
        self.concedes = [concede(self.now + 9, match_id="arena-guid")]
        self.now += 100
        session_upload.start_session()
        session_upload.process_once()
        report = self.sender.payloads[0]["report"]
        text = json.dumps(self.sender.payloads[0])
        self.assertNotIn("arena-guid", text)
        self.assertEqual(report["matches"][0]["match_id"], report["concedes"][0]["match_id"])

    def test_records_outside_the_session_are_not_sent(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.matches = [match(self.now - 50, match_id="before"), match(self.now + 50, match_id="in")]
        self.now += 100
        session_upload.start_session()
        session_upload.process_once()
        self.assertEqual(len(self.sender.payloads[0]["report"]["matches"]), 1)

    def test_an_empty_session_sends_nothing_and_is_dequeued(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.now += 100
        session_upload.start_session()
        session_upload.process_once()
        self.assertEqual(self.sender.payloads, [])
        self.assertEqual(self.outbox()["pending"], [])

    def test_a_network_error_keeps_the_session_for_a_retry(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [OSError("offline")]
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += 100
        session_upload.start_session()
        session_upload.process_once()
        pending = self.outbox()["pending"]
        self.assertEqual(len(pending), 1)
        self.assertGreater(pending[0]["next_try"], self.now)
        self.now = pending[0]["next_try"] + 1
        session_upload.process_once()
        self.assertEqual(self.outbox()["pending"], [])
        self.assertEqual(self.sender.payloads[0]["session"], self.sender.payloads[1]["session"])

    def test_a_429_pauses_until_the_next_utc_day(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [429]
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += 100
        session_upload.start_session()
        session_upload.process_once()
        self.assertEqual(len(self.outbox()["pending"]), 1)
        self.assertEqual(self.outbox()["paused_until"], _epoch("2026-12-21T00:00:00"))
        session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 1)

    def test_a_running_session_is_sent_live_after_the_interval(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        current = self.outbox()["current"]["session"]
        self.matches = [match(self.now + 10)]
        self.now += 60
        session_upload.process_once()
        self.assertEqual(self.sender.payloads, [])
        self.now += session_upload.LIVE_INTERVAL_SEC
        session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.assertEqual(self.sender.payloads[0]["session"], current)

    def test_an_oversized_session_drops_old_concedes_to_fit(self):
        self.config(stats_sharing_enabled=True)
        with mock.patch.object(session_upload, "MAX_BODY_BYTES", 20_000):
            session_upload.start_session()
            self.matches = [match(self.now + i, match_id=f"m{i}") for i in range(5)]
            self.concedes = [concede(self.now + i, match_id=f"m{i}") for i in range(200)]
            self.now += 1000
            session_upload.start_session()
            session_upload.process_once()
        payload = self.sender.payloads[0]
        self.assertLessEqual(len(json.dumps(payload, separators=(",", ":"))), 20_000)
        self.assertEqual(len(payload["report"]["matches"]), 5)
        self.assertLess(len(payload["report"]["concedes"]), 200)

    def test_no_account_name_or_path_leaves(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += 100
        session_upload.start_session()
        session_upload.process_once()
        keys = set(self.sender.payloads[0])
        self.assertEqual(keys, {"v", "install", "session", "started", "ended", "bot_version", "report"})


if __name__ == "__main__":
    unittest.main()
