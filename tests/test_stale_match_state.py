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
    return Controller(handle.name)


def age_log(controller: Controller, seconds: float) -> None:
    """Pretend Player.log was last written `seconds` ago."""
    stamp = time.time() - seconds
    os.utime(controller._log_path, (stamp, stamp))


class StaleStateTest(unittest.TestCase):
    def setUp(self):
        self.c = make_controller()
        self.addCleanup(lambda: os.path.exists(self.c._log_path) and os.unlink(self.c._log_path))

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


if __name__ == "__main__":
    unittest.main()
