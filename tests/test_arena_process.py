"""Arena restart decisions, without touching a real process, window or screen."""
import os
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch

import arena_process


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class LaunchPlanTests(unittest.TestCase):
    def test_standalone_install_uses_its_launcher(self):
        # Host-native paths, so this holds on macOS and Linux as well.
        folder = os.path.join(tempfile.gettempdir(), "Games", "MTGA")
        exe = os.path.join(folder, "MTGA.exe")
        launcher = os.path.join(folder, "MTGALauncher", "MTGALauncher.exe")
        plan = arena_process.launch_plan(exe, exists=lambda p: p == launcher)
        self.assertEqual(plan, ("launcher", launcher))

    def test_steam_install_goes_through_steam(self):
        exe = r"C:\Program Files (x86)\Steam\steamapps\common\MTGA\MTGA.exe"
        plan = arena_process.launch_plan(exe, exists=lambda p: p == exe)
        self.assertEqual(plan, ("steam", "steam://rungameid/2141910"))

    def test_unknown_layout_falls_back_to_the_game(self):
        exe = r"C:\Program Files\Epic Games\MagicTheGathering\MTGA.exe"
        self.assertEqual(arena_process.launch_plan(exe, exists=lambda p: p == exe), ("exe", exe))

    def test_arena_not_running_uses_the_standard_launcher(self):
        std = arena_process.STANDALONE_LAUNCHER
        self.assertEqual(arena_process.launch_plan("", exists=lambda p: p == std), ("launcher", std))
        self.assertIsNone(arena_process.launch_plan("", exists=lambda p: False))


class LogEvidenceTests(unittest.TestCase):
    def test_new_log_by_creation_time_or_size(self):
        self.assertFalse(arena_process.is_new_log((100.0, 5000), None))
        self.assertFalse(arena_process.is_new_log((100.0, 5000), (100.0, 6000)))
        self.assertTrue(arena_process.is_new_log((100.0, 5000), (200.0, 6000)))
        # Windows can carry a renamed file's creation time over to its
        # replacement; the new log is still far smaller than the old one.
        self.assertTrue(arena_process.is_new_log((100.0, 136_000_000), (100.0, 2_000)))
        self.assertTrue(arena_process.is_new_log(None, (1.0, 1)))

    def test_client_state_from_log(self):
        self.assertIsNone(arena_process.client_state("Initializing localization database\n"))
        self.assertEqual(arena_process.client_state(
            "Scene loaded: Login\nALT_Prefab.LoginPanelPrefab\n"), "login")
        self.assertEqual(arena_process.client_state(
            "[Accounts - Login] Logged in successfully. Display Name: x#1\nMainNav load in\n"), "menu")
        # Signed in but Home not loaded yet: keep waiting.
        self.assertIsNone(arena_process.client_state(
            "[Accounts - Login] Logged in successfully. Display Name: x#1\n"))


class CloseArenaTests(unittest.TestCase):
    def test_polite_close(self):
        clock = FakeClock()
        alive = {"left": 3}

        def processes():
            alive["left"] -= 1
            return [(42, "MTGA.exe")] if alive["left"] > 0 else []

        terminate = Mock()
        self.assertTrue(arena_process.close_arena(
            processes=processes, post_close=Mock(return_value=1), terminate=terminate,
            sleep=clock.sleep, clock=clock))
        terminate.assert_not_called()

    def test_forced_after_grace(self):
        clock = FakeClock()
        state = {"killed": False}

        def processes():
            return [] if state["killed"] else [(42, "MTGA.exe")]

        def terminate(pid):
            state["killed"] = True
            return True

        self.assertTrue(arena_process.close_arena(
            grace_sec=30, processes=processes, post_close=Mock(return_value=1),
            terminate=terminate, sleep=clock.sleep, clock=clock))
        self.assertGreaterEqual(clock.now, 30)

    def test_nothing_running(self):
        post = Mock()
        self.assertTrue(arena_process.close_arena(processes=lambda: [], post_close=post))
        post.assert_not_called()


class WaitForClientTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()

    def wait(self, **kw):
        defaults = dict(
            window_up=lambda: True, sleep=self.clock.sleep, clock=self.clock,
            identity=lambda path: (200.0, 10), tail=lambda path: "",
        )
        defaults.update(kw)
        return arena_process.wait_for_client("Player.log", (100.0, 5000), **defaults)

    def test_window_never_appears(self):
        state, message = self.wait(window_up=lambda: False, window_timeout_sec=60)
        self.assertIsNone(state)
        self.assertIn("window did not appear", message)

    def test_reaches_home(self):
        state, _ = self.wait(tail=lambda p: "Logged in successfully\nMainNav load in\n")
        self.assertEqual(state, "menu")

    def test_reaches_login(self):
        state, _ = self.wait(tail=lambda p: "ALT_Prefab.LoginPanelPrefab\n")
        self.assertEqual(state, "login")

    def test_old_log_is_never_evidence(self):
        # The previous client's Home records must not count before the new log exists.
        state, message = self.wait(
            identity=lambda p: (100.0, 6000), ready_timeout_sec=60,
            tail=lambda p: "Logged in successfully\nMainNav load in\n")
        self.assertIsNone(state)
        self.assertIn("did not reach Home", message)


class RestartOwnershipTests(unittest.TestCase):
    """The restart's hold on the UI, on a stand-in so no Tk window is built."""

    def setUp(self):
        from ui import MTGBotUI
        self.UI = MTGBotUI
        ui = Mock()
        ui.bot_running = False
        ui._arena_restart_cancel = None
        ui._arena_restart_login = None
        ui._arena_restart_play_deadline = None
        ui._resuming_after_arena_restart = False
        for name in ("_cancel_arena_restart", "_finish_arena_restart",
                     "_resume_after_arena_restart", "_stop_bot", "_start_bot",
                     "_on_start_bot_setup_check_done"):
            setattr(ui, name, getattr(MTGBotUI, name).__get__(ui))
        ui.__dict__["_play_limit_job"] = None
        ui._manual_login_in_progress = Mock(return_value=False)
        self.ui = ui
        status = patch("ui.runtime_status")
        self.status = status.start()
        self.addCleanup(status.stop)
        integrity = patch("ui.arena_integrity_problem", return_value=None)
        integrity.start()
        self.addCleanup(integrity.stop)

    def test_stop_cancels_a_running_restart(self):
        cancel = threading.Event()
        login = Mock(_stop_requested=False)
        self.ui._arena_restart_cancel = cancel
        self.ui._arena_restart_login = login
        self.ui.game = Mock()
        self.ui._stop_bot()
        self.assertTrue(cancel.is_set())
        self.assertTrue(login._stop_requested)
        self.assertIsNone(self.ui._arena_restart_cancel)
        self.ui.game.stop.assert_not_called()
        self.status.set_mode.assert_called_with("stopped", bot_state="arena_restart_cancelled")

    def test_start_is_refused_while_a_restart_owns_the_ui(self):
        self.ui._arena_restart_cancel = threading.Event()
        self.ui._start_bot()
        self.ui._run_arena_setup_check_async.assert_not_called()

    def test_a_cancelled_restart_never_reports_back(self):
        cancel = threading.Event()
        self.ui._arena_restart_cancel = cancel
        self.ui._cancel_arena_restart()
        self.ui._set_running_state.reset_mock()
        self.ui._finish_arena_restart(cancel, True, "Arena is back at Home.")
        self.ui._set_running_state.assert_not_called()
        self.ui._run_arena_setup_check_async.assert_not_called()

    def test_success_resumes_with_the_sessions_deadline(self):
        cancel = threading.Event()
        self.ui._arena_restart_cancel = cancel
        with patch("ui.time.monotonic", return_value=1000.0):
            self.ui._arena_restart_play_deadline = 5000.0
            self.ui._finish_arena_restart(cancel, True, "Arena is back at Home.")
        self.assertTrue(self.ui._resuming_after_arena_restart)
        self.ui._run_arena_setup_check_async.assert_called_once()
        with patch("ui.threading.Thread"):
            self.ui._on_start_bot_setup_check_done(True)
        self.assertEqual(self.ui._play_deadline, 5000.0)
        self.ui.config_manager.get_max_play_hours.assert_not_called()

    def test_a_users_start_gets_a_fresh_deadline(self):
        self.ui.config_manager.get_max_play_hours.return_value = 2
        with patch("ui.threading.Thread"), patch("ui.time.monotonic", return_value=100.0):
            self.ui._on_start_bot_setup_check_done(True)
        self.assertEqual(self.ui._play_deadline, 100.0 + 2 * 3600)

    def test_deadline_spent_during_the_restart_ends_the_session(self):
        cancel = threading.Event()
        self.ui._arena_restart_cancel = cancel
        self.ui._arena_restart_play_deadline = 500.0
        with patch("ui.time.monotonic", return_value=1000.0):
            self.ui._finish_arena_restart(cancel, True, "Arena is back at Home.")
        self.ui._announce_round_complete.assert_called_once_with(time_limit=True)
        self.ui._run_arena_setup_check_async.assert_not_called()

    def test_failure_leaves_the_bot_stopped(self):
        cancel = threading.Event()
        self.ui._arena_restart_cancel = cancel
        self.ui._finish_arena_restart(cancel, False, "Arena could not be closed.")
        self.ui._set_running_state.assert_called_with(False)
        self.ui._run_arena_setup_check_async.assert_not_called()
        self.status.set_mode.assert_called_with("stopped", bot_state="arena_restart_failed")


class RestartBudgetTests(unittest.TestCase):
    """MTGBotUI._accept_arena_restart on a stand-in, so no Tk window is built."""

    def setUp(self):
        from ui import MTGBotUI
        self.accept = MTGBotUI._accept_arena_restart
        self.token = object()
        self.ui = types.SimpleNamespace(
            bot_running=True, _play_run_token=self.token,
            _arena_restart_times=[], _arena_restart_lock=threading.Lock(),
            _ARENA_RESTART_BUDGET=MTGBotUI._ARENA_RESTART_BUDGET,
            _ARENA_RESTART_WINDOW_SEC=MTGBotUI._ARENA_RESTART_WINDOW_SEC,
            after=Mock(),
        )

    def test_two_restarts_per_six_hours(self):
        with patch("ui.time.monotonic", return_value=1000.0):
            self.assertTrue(self.accept(self.ui, None, self.token, "r"))
            self.assertTrue(self.accept(self.ui, None, self.token, "r"))
            self.assertFalse(self.accept(self.ui, None, self.token, "r"))
        self.assertEqual(self.ui.after.call_count, 2)
        with patch("ui.time.monotonic", return_value=1000.0 + 6 * 3600):
            self.assertTrue(self.accept(self.ui, None, self.token, "r"))

    def test_retired_run_is_ignored(self):
        self.assertFalse(self.accept(self.ui, None, object(), "r"))
        self.ui.bot_running = False
        self.assertFalse(self.accept(self.ui, None, self.token, "r"))
        self.ui.after.assert_not_called()


if __name__ == "__main__":
    unittest.main()
