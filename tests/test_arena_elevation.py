"""Reopening an elevated Arena at the bot's level, with every OS call faked."""

import base64
import os
import re
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import arena_elevation


def _decode(encoded: str) -> str:
    return base64.b64decode(encoded).decode("utf-16-le")


class LevelTests(unittest.TestCase):
    def test_only_a_medium_bot_against_a_high_arena_is_fixed(self):
        self.assertTrue(arena_elevation.arena_above_us("Medium", "High"))
        self.assertFalse(arena_elevation.arena_above_us("High", "High"))     # the nightly scheduler
        self.assertFalse(arena_elevation.arena_above_us("Medium", "Medium"))
        self.assertFalse(arena_elevation.arena_above_us("Low", "Medium"))    # a Low folder: not this fix
        self.assertFalse(arena_elevation.arena_above_us(None, "High"))       # never guessed


class HelperTaskTests(unittest.TestCase):
    def test_the_task_runs_elevated_in_the_users_session(self):
        script = arena_elevation.install_script(r"PC\player")
        self.assertIn("-UserId 'PC\\player'", script)
        self.assertIn("-LogonType Interactive -RunLevel Highest", script)
        self.assertIn(f"-TaskName '{arena_elevation.TASK_NAME}'", script)
        self.assertNotIn("-Trigger", script)          # started on demand only

    def test_the_task_only_closes_arena_and_runs_no_file(self):
        script = arena_elevation.install_script("player")
        action = re.search(r"-Command (.+?)';", script).group(1)
        self.assertEqual(action, arena_elevation.CLOSE_ARENA_SCRIPT)
        self.assertIn("Get-Process -Name MTGA", action)
        # Nothing from a folder the normal level can write to.
        for marker in (".py", ".ps1", ".bat", "-File", "\\"):
            self.assertNotIn(marker, action)

    def test_a_quote_in_the_user_name_cannot_break_out(self):
        script = arena_elevation.install_script("PC\\o'brien")
        self.assertIn("-UserId 'PC\\o''brien'", script)

    def test_query_and_run_report_schtasks_exit_codes(self):
        ok = Mock(return_value=SimpleNamespace(returncode=0))
        missing = Mock(return_value=SimpleNamespace(returncode=1))
        self.assertTrue(arena_elevation.helper_installed(ok))
        self.assertFalse(arena_elevation.helper_installed(missing))
        self.assertTrue(arena_elevation.run_helper(ok))
        self.assertFalse(arena_elevation.run_helper(missing))
        self.assertEqual(ok.call_args.args[0][:3], ["schtasks.exe", "/run", "/tn"])

    def test_a_declined_admin_prompt_installs_nothing(self):
        run = Mock(return_value=SimpleNamespace(returncode=1))
        installed, message = arena_elevation.install_helper(run)
        self.assertFalse(installed)
        self.assertIn("declined", message)

    def test_install_is_confirmed_by_querying_the_task(self):
        run = Mock(return_value=SimpleNamespace(returncode=0))
        self.assertEqual(arena_elevation.install_helper(run), (True, "helper task installed"))
        self.assertIn("-Verb RunAs", run.call_args_list[0].args[0][-1])


class LowerArenaTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.exe = os.path.join(folder, "MTGA.exe")
        open(self.exe, "w").close()
        self.alive = [True]
        self.now = [0.0]
        self.start = Mock()
        self.wait = Mock(return_value=("menu", "Arena is at Home."))

    def _closes(self, grace_sec=None, **_):
        self.grace = grace_sec
        self.alive[0] = False
        return True

    def _refused(self, **_):
        return False

    def _helper_closes(self):
        self.alive[0] = False
        return True

    def lower(self, **overrides):
        options = dict(
            processes=lambda: [(7, self.exe)] if self.alive[0] else [],
            close=self._closes,
            start=self.start,
            wait_for_client=self.wait,
            window_up=lambda: True,
            still_elevated=lambda: False,
            sleep=lambda s: self.now.__setitem__(0, self.now[0] + s),
            clock=lambda: self.now[0],
        )
        options.update(overrides)
        with patch("arena_elevation.arena_process.log_identity", return_value=(1.0, 10)):
            return arena_elevation.lower_arena("Player.log", **options)

    def test_the_bot_closes_arena_itself_and_reopens_the_game(self):
        helper = Mock()
        self.assertEqual(self.lower(helper=helper), ("menu", "Arena is at Home."))
        helper.assert_not_called()       # no admin rights needed
        # Its close request cannot reach an elevated window: force soon.
        self.assertEqual(self.grace, arena_elevation.DIRECT_CLOSE_GRACE_SEC)
        # The game itself, not the launcher: the update is already installed.
        self.start.assert_called_once_with(("exe", self.exe))
        self.assertEqual(self.wait.call_args.args, ("Player.log", (1.0, 10)))

    def test_a_refused_close_without_the_helper_asks_for_it(self):
        self.assertEqual(self.lower(close=self._refused), (None, arena_elevation.NEEDS_HELPER))
        self.start.assert_not_called()

    def test_a_refused_close_falls_back_to_the_helper(self):
        state, _ = self.lower(close=self._refused, helper=self._helper_closes)
        self.assertEqual(state, "menu")
        self.start.assert_called_once_with(("exe", self.exe))

    def test_a_helper_that_will_not_start_reopens_nothing(self):
        state, message = self.lower(close=self._refused, helper=lambda: False)
        self.assertIsNone(state)
        self.assertIn("could not be started", message)
        self.start.assert_not_called()

    def test_arena_the_helper_never_closes_times_out(self):
        state, message = self.lower(close=self._refused, helper=lambda: True)
        self.assertIsNone(state)
        self.assertIn("did not close", message)
        self.start.assert_not_called()

    def test_arena_elevated_again_is_a_failure(self):
        state, message = self.lower(still_elevated=lambda: True)
        self.assertIsNone(state)
        self.assertIn("administrator again", message)

    def test_stop_during_the_close_starts_nothing(self):
        state, _ = self.lower(close=self._refused, should_stop=lambda: True)
        self.assertIsNone(state)
        self.start.assert_not_called()


class StartOfferTests(unittest.TestCase):
    """The Start button's offer, on a stand-in so no Tk window is built."""

    def setUp(self):
        from ui import MTGBotUI
        ui = Mock()
        ui._arena_restart_cancel = None
        for name in ("_offer_arena_lowering", "_begin_arena_lowering",
                     "_arena_lowering_worker", "_finish_arena_lowering"):
            setattr(ui, name, getattr(MTGBotUI, name).__get__(ui))
        ui.config_manager.get_log_path.return_value = "Player.log"
        ui.after = lambda _ms, fn: fn()
        self.ui = ui
        p = patch("ui.messagebox")
        self.messagebox = p.start()
        self.addCleanup(p.stop)
        thread = patch("ui.threading.Thread")
        self.thread = thread.start()
        self.addCleanup(thread.stop)
        installed = patch("ui.arena_elevation.helper_installed", return_value=False)
        self.installed = installed.start()
        self.addCleanup(installed.stop)

    def run_worker(self, lower_result, install=(True, "helper task installed")):
        args = self.thread.call_args.kwargs["args"]
        with patch("ui.arena_elevation.lower_arena", return_value=lower_result) as lower, \
             patch("ui.arena_elevation.install_helper", return_value=install) as installer:
            self.ui._arena_lowering_worker(*args)
        return lower, installer

    def test_declining_keeps_the_plain_error(self):
        self.messagebox.askyesno.return_value = False
        self.assertFalse(self.ui._offer_arena_lowering())
        self.thread.assert_not_called()

    def test_accepting_closes_arena_directly_and_then_starts(self):
        self.messagebox.askyesno.return_value = True
        self.assertTrue(self.ui._offer_arena_lowering())
        self.assertIsNotNone(self.ui._arena_restart_cancel)      # Start blocked, Stop cancels
        lower, installer = self.run_worker(("menu", "Arena is at Home."))
        installer.assert_not_called()                             # no admin prompt
        self.assertIsNone(lower.call_args.kwargs["helper"])
        self.ui._start_bot.assert_called_once()
        self.assertIsNone(self.ui._arena_restart_cancel)

    def test_a_refused_close_offers_the_helper_then_retries_with_it(self):
        self.messagebox.askyesno.return_value = True
        self.ui._offer_arena_lowering()
        self.run_worker((None, arena_elevation.NEEDS_HELPER))
        self.ui._start_bot.assert_not_called()
        # The second askyesno offered the install, and a new attempt began.
        self.assertEqual(self.messagebox.askyesno.call_count, 2)
        self.assertEqual(self.thread.call_args.kwargs["args"][2], True)
        self.installed.return_value = True
        lower, installer = self.run_worker(("menu", "Arena is at Home."))
        installer.assert_called_once()
        self.assertIs(lower.call_args.kwargs["helper"], arena_elevation.run_helper)
        self.ui._start_bot.assert_called_once()

    def test_a_declined_install_shows_the_error(self):
        self.messagebox.askyesno.return_value = True
        self.ui._offer_arena_lowering()
        self.run_worker((None, arena_elevation.NEEDS_HELPER),
                        install=(False, "the admin prompt was declined or failed"))
        self.run_worker((None, "unused"), install=(False, "the admin prompt was declined or failed"))
        self.messagebox.showerror.assert_called_once()
        self.ui._start_bot.assert_not_called()

    def test_a_cancelled_reopen_never_starts_the_bot(self):
        cancel = threading.Event()
        self.ui._arena_restart_cancel = cancel
        cancel.set()
        self.ui._finish_arena_lowering(cancel, True, "Arena is at Home.")
        self.ui._start_bot.assert_not_called()


if __name__ == "__main__":
    unittest.main()
