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

    # -- failures and switching while a send is running --------------------
    def queue_two_sessions(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        for name in ("a", "b"):
            self.matches.append(match(self.now + 10, match_id=name))
            self.now += 100
            session_upload.start_session()

    def test_a_failed_record_read_keeps_the_session(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += 100
        session_upload.start_session()
        with mock.patch.object(session_upload, "_RECORDS_OVERRIDE", side_effect=PermissionError("locked")):
            session_upload.process_once()
        pending = self.outbox()["pending"]
        self.assertEqual(len(pending), 1)
        self.now = pending[0]["next_try"] + 1
        session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.assertEqual(self.outbox()["pending"], [])

    def test_the_uploader_reads_the_records_strictly(self):
        with mock.patch.object(session_upload, "_RECORDS_OVERRIDE", None), \
                mock.patch.object(data_log, "analytics_dir", lambda: self.dir):
            self.assertEqual(session_upload._read_records(), ([], []))  # missing = empty
            with mock.patch("builtins.open", side_effect=PermissionError("locked")):
                self.assertEqual(data_log.read_matches(), [])
                with self.assertRaises(PermissionError):
                    session_upload._read_records()

    def test_switching_off_during_a_send_stops_the_rest(self):
        self.queue_two_sessions()
        self.now += session_upload.LIVE_INTERVAL_SEC  # the live send is due too
        self.matches.append(match(self.now - 5, match_id="live"))

        def sender(payload):
            self.sender(payload)
            self.config(stats_sharing_enabled=False)
            session_upload.process_once()
            return 200

        with mock.patch.object(session_upload, "_SENDER_OVERRIDE", sender):
            session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.assertFalse(session_upload.outbox_path().exists())

    def test_off_and_on_again_during_a_send_does_not_revive_old_sessions(self):
        self.queue_two_sessions()

        def sender(payload):
            self.sender(payload)
            self.config(stats_sharing_enabled=False)
            session_upload.process_once()
            self.config(stats_sharing_enabled=True)
            session_upload.open_session()
            return 200

        with mock.patch.object(session_upload, "_SENDER_OVERRIDE", sender):
            session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.assertEqual(self.outbox()["pending"], [])

    def test_switching_off_during_a_live_send_leaves_no_outbox(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += session_upload.LIVE_INTERVAL_SEC

        def sender(payload):
            self.sender(payload)
            self.config(stats_sharing_enabled=False)
            session_upload.process_once()
            return 200

        with mock.patch.object(session_upload, "_SENDER_OVERRIDE", sender):
            session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.assertFalse(session_upload.outbox_path().exists())

    def test_a_failed_live_send_backs_off_and_resets_after_success(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [OSError("offline"), OSError("offline")]
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += session_upload.LIVE_INTERVAL_SEC
        session_upload.process_once()
        self.now += session_upload.TICK_SEC
        session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 1)
        self.now += session_upload.BACKOFF_BASE_SEC
        session_upload.process_once()
        current = self.outbox()["current"]
        self.assertEqual(current["attempts"], 2)
        self.assertEqual(current["next_try"], self.now + 2 * session_upload.BACKOFF_BASE_SEC)
        self.now = current["next_try"]
        session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), 3)
        self.assertNotIn("next_try", self.outbox()["current"])
        self.assertEqual(self.outbox()["last_live"], self.now)

    def test_a_new_session_does_not_inherit_the_live_backoff(self):
        self.config(stats_sharing_enabled=True)
        self.sender.statuses = [OSError("offline")]
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += session_upload.LIVE_INTERVAL_SEC
        session_upload.process_once()
        session_upload.start_session()
        box = self.outbox()
        self.assertNotIn("next_try", box["current"])
        self.assertNotIn("next_try", box["pending"][0])

    def test_switching_on_opens_a_session_at_once_and_keeps_an_open_one(self):
        self.config(stats_sharing_enabled=False)
        session_upload.open_session()
        self.assertFalse(session_upload.outbox_path().exists())
        self.config(stats_sharing_enabled=True)
        session_upload.open_session()
        current = self.outbox()["current"]
        self.assertEqual(current["started"], self.now)
        self.now += 30
        session_upload.open_session()
        self.assertEqual(self.outbox()["current"], current)

    def test_a_locked_outbox_is_not_overwritten(self):
        self.queue_two_sessions()
        before = self.outbox()
        with mock.patch("builtins.open", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                session_upload._load()
        with mock.patch.object(session_upload, "_load", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                session_upload.process_once()
        self.assertEqual(self.outbox(), before)

    def test_a_torn_character_does_not_lose_the_other_records(self):
        path = self.dir / "records.jsonl"
        path.write_bytes(b'{"epoch": 1}\n{"deck": "\xc3\n{"epoch": 2}\n')
        self.assertEqual(data_log.read_jsonl(path, strict=True), [{"epoch": 1}, {"epoch": 2}])

    def test_the_toggle_never_revives_a_queue_that_could_not_be_deleted(self):
        import ui

        self.queue_two_sessions()
        old = {self.outbox()["current"]["session"], *(p["session"] for p in self.outbox()["pending"])}
        state = {"on": True}
        window = mock.Mock()
        window._sharing.get.side_effect = lambda: state["on"]
        window._sharing.set.side_effect = lambda value: state.update(on=value)
        window._config_manager.set_stats_sharing_enabled.side_effect = (
            lambda value: self.config(stats_sharing_enabled=value))
        window._discard_unsent_statistics = ui.DataLoggingWindow._discard_unsent_statistics
        shown = lambda: window._status.set.call_args.args[0]
        # A failing first cleanup must not skip the second one.
        with mock.patch.object(stats_share, "_clear", side_effect=PermissionError("locked")):
            ui.DataLoggingWindow._toggle_sharing(window)
        self.assertFalse(session_upload.outbox_path().exists())
        ui.DataLoggingWindow._toggle_sharing(window)
        self.queue_two_sessions()
        old |= {self.outbox()["current"]["session"], *(p["session"] for p in self.outbox()["pending"])}
        # The session outbox itself is locked during the switch-off.
        with mock.patch.object(session_upload, "_clear", side_effect=PermissionError("locked")):
            ui.DataLoggingWindow._toggle_sharing(window)
            self.assertIn("could not be deleted", shown())
            # Still locked: sharing must stay off, in the config and the toggle.
            ui.DataLoggingWindow._toggle_sharing(window)
        self.assertFalse(state["on"])
        self.assertFalse(stats_share.is_enabled())
        self.assertIn("stays off", shown())
        self.assertTrue(session_upload.outbox_path().exists())
        ui.DataLoggingWindow._toggle_sharing(window)
        self.assertTrue(state["on"])
        self.assertEqual(shown(), "")
        self.assertEqual(self.outbox()["pending"], [])
        self.assertNotIn(self.outbox()["current"]["session"], old)

    def test_the_toggle_reports_a_session_that_could_not_be_opened(self):
        import ui

        self.config(stats_sharing_enabled=False)
        window = mock.Mock()
        window._sharing.get.return_value = False
        window._config_manager.set_stats_sharing_enabled.side_effect = (
            lambda value: self.config(stats_sharing_enabled=value))
        window._discard_unsent_statistics = ui.DataLoggingWindow._discard_unsent_statistics
        with mock.patch.object(session_upload, "_save", side_effect=PermissionError("locked")):
            ui.DataLoggingWindow._toggle_sharing(window)
        # Matches before a later retry would be lost, so sharing goes back off.
        self.assertFalse(stats_share.is_enabled())
        self.assertFalse(window._sharing.set.call_args.args[0])
        self.assertFalse(session_upload.outbox_path().exists())
        self.assertIn("stays off: no session", window._status.set.call_args.args[0])

    def test_the_toggle_stays_on_when_a_failed_opt_in_cannot_be_reverted(self):
        import ui

        self.config(stats_sharing_enabled=False)
        window = mock.Mock()
        window._sharing.get.return_value = False

        def save(value):
            if not value:
                raise PermissionError("locked")
            self.config(stats_sharing_enabled=value)

        window._config_manager.set_stats_sharing_enabled.side_effect = save
        window._discard_unsent_statistics = ui.DataLoggingWindow._discard_unsent_statistics
        with mock.patch.object(session_upload, "_save", side_effect=PermissionError("locked")):
            ui.DataLoggingWindow._toggle_sharing(window)
        self.assertTrue(stats_share.is_enabled())
        window._sharing.set.assert_called_once_with(True)
        self.assertIn("Sharing is on", window._status.set.call_args.args[0])

    def test_the_toggle_does_not_move_when_the_setting_cannot_be_saved(self):
        import ui

        for was_on, message in ((True, "STILL ON"), (False, "stays off")):
            with self.subTest(was_on=was_on):
                self.config(stats_sharing_enabled=was_on)
                window = mock.Mock()
                window._sharing.get.return_value = was_on
                window._config_manager.set_stats_sharing_enabled.side_effect = PermissionError("locked")
                window._discard_unsent_statistics = ui.DataLoggingWindow._discard_unsent_statistics
                ui.DataLoggingWindow._toggle_sharing(window)
                window._sharing.set.assert_not_called()
                self.assertEqual(stats_share.is_enabled(), was_on)
                self.assertIn(message, window._status.set.call_args.args[0])

    def test_a_failed_save_keeps_the_saved_sharing_value_in_memory(self):
        import ui

        manager = ui.ConfigManager.__new__(ui.ConfigManager)
        for was_on in (True, False):
            with self.subTest(was_on=was_on):
                manager.config = {"stats_sharing_enabled": was_on}
                with mock.patch.object(manager, "_save_config", side_effect=PermissionError("locked")):
                    with self.assertRaises(PermissionError):
                        manager.set_stats_sharing_enabled(not was_on)
                self.assertEqual(manager.get_stats_sharing_enabled(), was_on)

    def test_switched_back_on_before_the_cleanup_keeps_the_new_session(self):
        self.config(stats_sharing_enabled=True)
        for module, prepare in ((session_upload, session_upload.open_session),
                                (stats_share, lambda: stats_share._save(stats_share._empty_outbox()))):
            with self.subTest(module=module.__name__):
                prepare()
                before = module.outbox_path().read_bytes()
                # The first read still says off, the one under the lock says on.
                with mock.patch.object(stats_share, "_flag_state", side_effect=[False, True]):
                    module.process_once()
                self.assertEqual(module.outbox_path().read_bytes(), before)

    def test_an_unreadable_outbox_before_the_send_backs_off(self):
        self.config(stats_sharing_enabled=True)
        session_upload.start_session()
        self.matches = [match(self.now + 10)]
        self.now += 100
        session_upload.start_session()
        locked = mock.patch.object(session_upload, "_still_wanted", side_effect=PermissionError("locked"))
        with locked:
            session_upload.process_once()
        self.assertEqual(self.sender.payloads, [])
        self.assertEqual(self.outbox()["pending"][0]["next_try"],
                         self.now + session_upload.BACKOFF_BASE_SEC)
        self.now += session_upload.LIVE_INTERVAL_SEC
        session_upload.process_once()  # the queued session goes out
        self.matches.append(match(self.now - 5, match_id="live"))
        self.now += session_upload.LIVE_INTERVAL_SEC
        sent = len(self.sender.payloads)
        with locked:
            session_upload.process_once()
        self.assertEqual(len(self.sender.payloads), sent)
        self.assertEqual(self.outbox()["current"]["next_try"],
                         self.now + session_upload.BACKOFF_BASE_SEC)


if __name__ == "__main__":
    unittest.main()
