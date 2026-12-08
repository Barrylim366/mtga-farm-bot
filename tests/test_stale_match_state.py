"""A quiet Player.log must not keep the bot believing it is mid-match.

Measured 2026-11-30: the client stopped producing game-state traffic at ~00:30
but the last GameStateMessage kept `_get_state_from_log()` reporting IN_GAME. The
controller therefore kept reusing a cached arena rectangle whose window had moved
(584,183 instead of 579,74) for six hours -- no matches, no rotation, no
round-complete check. These tests pin the two guards that break that deadlock:

  * IN_GAME read from a log that has not grown for STALE_STATE_SECONDS is treated
    as UNKNOWN, so the existing queue/home recovery can run;
  * cached arena geometry older than CACHED_REGION_MAX_AGE_SECONDS is refused, so
    the next action re-acquires real coordinates.

Pure logic: a temp log file, its mtime, and the tracker -- no screen, no input.
"""
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from Controller.MTGAController.Controller import Controller
from state.state_machine import BotState

# A line the tracker turns into IN_GAME: a game-state message with nothing
# after it that means "left the match".
IN_GAME_LINE = (
    '{"greToClientEvent": {"greToClientMessages": [{"type": '
    '"GREMessageType_GameStateMessage", "msgId": 1}]}}'
)


def make_controller() -> Controller:
    handle = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
    handle.close()
    controller = Controller(handle.name)
    # Fixture rule: a test controller must never touch the screen.
    controller._locate_image_center_in_scaled_arena_region = lambda *args, **kwargs: None
    controller._click_image_in_scaled_arena_region = lambda *args, **kwargs: False
    return controller


def age_log(controller: Controller, seconds: float) -> None:
    """Pretend Player.log was last written `seconds` ago."""
    stamp = time.time() - seconds
    os.utime(controller._log_path, (stamp, stamp))


class StaleStateTest(unittest.TestCase):
    def setUp(self):
        self.c = make_controller()
        self.addCleanup(lambda: os.path.exists(self.c._log_path) and os.unlink(self.c._log_path))
        # Stale recovery would otherwise start the real queue thread in these
        # pure-logic tests; the targeted tests below assert the call themselves.
        self.c.start_queueing = Mock()
        self.c.check_play_time_limit = Mock(return_value=False)

    def test_a_fresh_log_still_reports_in_game(self):
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, 5)
        self.assertEqual(self.c._get_state_from_log(), BotState.IN_GAME)

    def test_a_quiet_log_is_not_evidence_of_a_match(self):
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, Controller.STALE_STATE_SECONDS + 60)
        self.assertEqual(self.c._get_state_from_log(), BotState.UNKNOWN)

    def test_the_tail_fallback_is_gated_too(self):
        # No tracker state at all: the reader falls back to the file tail, which
        # still contains the old game-state message.
        with open(self.c._log_path, "w", encoding="utf-8") as handle:
            handle.write(IN_GAME_LINE + "\n")
        age_log(self.c, Controller.STALE_STATE_SECONDS + 60)
        self.assertEqual(self.c._get_state_from_log(), BotState.UNKNOWN)

    def test_a_menu_state_is_not_gated(self):
        # Only IN_GAME is dangerous; a stale HOME just means navigation retries.
        self.c._state_tracker.push_line('"toSceneName": "HomePage"')
        age_log(self.c, Controller.STALE_STATE_SECONDS + 60)
        self.assertEqual(self.c._get_state_from_log(), BotState.HOME)

    def test_a_stale_match_restarts_an_idle_queue_loop(self):
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, Controller.STALE_STATE_SECONDS + 60)
        self.c.check_play_time_limit = Mock(return_value=False)
        self.c.start_queueing = Mock()
        self.assertEqual(self.c._get_state_from_log(), BotState.UNKNOWN)
        self.c.start_queueing.assert_called_once_with()

    def test_a_fresh_match_does_not_restart_queueing(self):
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, 5)
        self.c.check_play_time_limit = Mock(return_value=False)
        self.c.start_queueing = Mock()
        self.assertEqual(self.c._get_state_from_log(), BotState.IN_GAME)
        self.c.start_queueing.assert_not_called()

    def test_stop_prevents_stale_recovery(self):
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, Controller.STALE_STATE_SECONDS + 60)
        self.c._stop_requested = True
        self.c.check_play_time_limit = Mock(return_value=False)
        self.c.start_queueing = Mock()
        self.assertEqual(self.c._get_state_from_log(), BotState.UNKNOWN)
        self.c.start_queueing.assert_not_called()

    def test_a_live_queue_loop_is_not_duplicated(self):
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, Controller.STALE_STATE_SECONDS + 60)
        self.c._queue_spam_thread = SimpleNamespace(is_alive=lambda: True)
        self.c.check_play_time_limit = Mock(return_value=False)
        self.c.start_queueing = Mock()
        self.assertEqual(self.c._get_state_from_log(), BotState.UNKNOWN)
        self.c.start_queueing.assert_not_called()

    def test_stale_recovery_is_throttled(self):
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, Controller.STALE_STATE_SECONDS + 60)
        self.c.check_play_time_limit = Mock(return_value=False)
        self.c.start_queueing = Mock()
        self.c._get_state_from_log()
        self.c._get_state_from_log()
        self.c.start_queueing.assert_called_once_with()


class CachedRegionAgeTest(unittest.TestCase):
    def setUp(self):
        self.c = make_controller()
        self.addCleanup(lambda: os.path.exists(self.c._log_path) and os.unlink(self.c._log_path))
        self.c._state_tracker.push_line(IN_GAME_LINE)
        age_log(self.c, 5)  # log is live, so IN_GAME holds
        self.c._remember_arena_region((579, 74, 1920, 1080))

    def test_fresh_geometry_is_reused(self):
        self.c._last_good_arena_region_ts = time.time() - 30
        self.assertTrue(self.c._should_reuse_cached_arena_region())

    def test_geometry_older_than_the_cap_is_refused(self):
        self.c._last_good_arena_region_ts = time.time() - (Controller.CACHED_REGION_MAX_AGE_SECONDS + 1)
        self.assertFalse(self.c._should_reuse_cached_arena_region())

    def test_refusing_the_cache_does_not_lose_the_last_good_region(self):
        # The rectangle is still remembered for the re-acquire log; it is only
        # reuse that is refused.
        self.c._last_good_arena_region_ts = time.time() - (Controller.CACHED_REGION_MAX_AGE_SECONDS + 1)
        self.assertFalse(self.c._should_reuse_cached_arena_region())
        self.assertEqual(self.c._last_good_arena_region, (579, 74, 1920, 1080))

    def test_a_fresh_populated_region_is_returned_without_a_detection(self):
        cached = (579, 74, 1920, 1080)
        self.c._arena_region = cached
        self.c._last_good_arena_region_ts = time.time() - 30
        calls = []
        self.c._arena_region_provider = SimpleNamespace(
            acquire=lambda: calls.append("acquire"),
            reacquire=lambda: calls.append("reacquire"),
            last_detection_result=None,
        )
        before = self.c._last_good_arena_region_ts
        self.assertEqual(self.c._ensure_arena_region(), cached)
        self.assertEqual(calls, [])
        self.assertEqual(self.c._last_good_arena_region_ts, before,
                         "a cache hit must not refresh the verification timestamp")

    def test_an_old_populated_region_forces_a_new_detection(self):
        self.c._arena_region = self.c._last_good_arena_region
        self.c._last_good_arena_region_ts = time.time() - (Controller.CACHED_REGION_MAX_AGE_SECONDS + 1)
        calls = []
        fresh = (100, 200, 1600, 900)
        self.c._arena_region_provider = SimpleNamespace(
            acquire=lambda: calls.append("acquire") or fresh,
            reacquire=lambda: calls.append("reacquire") or fresh,
            last_detection_result=None,
        )
        self.assertEqual(self.c._ensure_arena_region(), fresh)
        self.assertEqual(calls, ["reacquire"])
        self.assertEqual(self.c._last_good_arena_region, fresh)

    def test_an_old_region_is_not_reused_when_reacquisition_fails(self):
        self.c._arena_region = self.c._last_good_arena_region
        self.c._last_good_arena_region_ts = time.time() - (Controller.CACHED_REGION_MAX_AGE_SECONDS + 1)
        self.c._arena_region_provider = SimpleNamespace(
            acquire=lambda: None,
            reacquire=lambda: None,
            last_detection_result=None,
        )
        self.assertIsNone(self.c._ensure_arena_region())


class HomeFallbackAgeTest(unittest.TestCase):
    def setUp(self):
        self.c = make_controller()
        self.addCleanup(lambda: os.path.exists(self.c._log_path) and os.unlink(self.c._log_path))
        self.c._dismiss_reward_popup = Mock(return_value=False)
        self.c._ensure_arena_region = Mock(return_value=None)
        self.c._get_ui_action_arena_region = Mock(return_value=None)
        self.c._click_abs = Mock()
        self.c._last_good_arena_region = (579, 74, 1920, 1080)
        self.c._last_good_arena_region_ts = time.time() - (
            Controller.CACHED_REGION_MAX_AGE_SECONDS + 1
        )

    def test_an_expired_cached_region_is_not_restored_or_clicked(self):
        # _ensure_arena_region refused the cache; the Home fallback must not put
        # the same old rectangle back and click it.
        self.assertFalse(self.c._navigate_to_home())
        self.c._click_abs.assert_not_called()


if __name__ == "__main__":
    unittest.main()
