"""Recover blocking overlays using specific text and survey-face templates."""
import json
import os
import threading
import time

import bot_logger
from vision.vision import VisionEngine, cv2
from vision.window_locator import focus_mtga_window


class PopupRecoveryMixin:
    _POPUP_IDLE_SEC = 5.0
    _RECONNECT_IDLE_SEC = 15.0
    # How long navigation waits for the watcher's in-flight probe (~1.6 s).
    _POPUP_NAV_LOCK_WAIT_SEC = 4.0
    # Search regions are normalized to 1920x1080. Claim's lettering distinguishes
    # it from orange Play pills; the survey uses its smiling face directly.
    _POPUP_TARGETS = (
        ("reconnect_text.png", "POPUP_RECONNECT", (600, 430, 720, 300), 0.85),
        # Happy scores 0.994 on the supplied survey; sad alone scores 0.937.
        ("happy_face.png", "POPUP_HAPPY_FACE", (720, 400, 480, 300), 0.97),
        ("claim_rewards_text.png", "POPUP_CLAIM_REWARDS", (1300, 850, 620, 230), 0.85),
        ("claim_text.png", "POPUP_CLAIM", (1300, 850, 620, 230), 0.85),
        ("click_to_continue_text.png", "POPUP_CONTINUE", (520, 940, 880, 140), 0.70),
    )
    # Arena shows two disconnect modals with the same Reconnect button: the
    # in-match "You have been disconnected..." one and the "Connection Lost /
    # You have lost your connection to the server." one (menus and matches,
    # measured 2026-10-30). Either message gates the Reconnect click.
    _DISCONNECT_TEXTS = ("disconnected_text.png", "connection_lost_text.png")
    # "Network Error / Unable to join event. Please try again later." with a
    # single OK, shown when the server refuses EventEnterPairing (Player.log:
    # "Error joining event queue: Error : 8000 ... Match Creation is
    # Unavailable"). On 2026-12-17 nothing recognised it: it swallowed every
    # click for 90 minutes while the starter went Home 81 times and never
    # queued again. Its outlined OK pill looks like Reconnect and Log In, so
    # it is only searched for once the title has been found, in the modal band
    # alone (overlays at the screen edges never enter the match).
    _NETWORK_ERROR_TEXT = "network_error_text.png"
    _NETWORK_ERROR_OK = ("network_error_ok.png", "POPUP_NETWORK_ERROR_OK", (660, 560, 600, 130), 0.85)
    # Wait before queueing again after each refusal in a row; the last value
    # repeats. A finished match ends the streak (reset_for_new_game).
    _NETWORK_ERROR_BACKOFF_SEC = (60.0, 120.0, 300.0, 600.0, 900.0)
    # Two lines of evidence: the modal on screen, and Player.log's refusal
    # with nothing newer after it (a later join, scene change or match). With
    # both, OK is pressed after the usual 5s; on sight alone only after 30s,
    # so a missed log line can delay the click but never strand the bot.
    _NETWORK_ERROR_LOG_MARKER = "Error joining event queue"
    _NETWORK_ERROR_LOG_SUPERSEDED = (
        "==> EventEnterPairing", "Client.SceneChange", "GREMessageType_ConnectResp",
    )
    _NETWORK_ERROR_SIGHT_ONLY_IDLE_SEC = 30.0
    # After this many refusals in a row (about 8 minutes of 60 + 120 + 300 s
    # holds) ask the UI to restart Arena: an out-of-date client keeps being
    # refused until the launcher installs its update. The UI owns the restart
    # and its budget; without a UI (tests, scripts) the backoff simply goes on.
    _ARENA_RESTART_AFTER_REFUSALS = 4
    _POPUP_SCALES = tuple(round(0.45 + 0.05 * i, 2) for i in range(32))
    # Home's login notifications (season rewards, "New Season Placement", ...)
    # are bracketed in Player.log. A BEGIN with no END after it means one is
    # still on screen. Each one has its button in the same bottom-right spot
    # (Claim, Continue, a set promo's "Get Started!"), and the "[Click to
    # Continue]" pages accept a click there too. Backdrops and promo texts vary
    # too much for templates, so click the spot itself.
    _NOTIFICATION_FLOW_BEGIN = "BEGIN home page notification flow"
    _NOTIFICATION_FLOW_END = "END home page notification flow"
    _NOTIFICATION_CONTINUE_POINT = (1735, 1005)

    def _init_popup_recovery(self):
        self._popup_recovery_lock = threading.Lock()
        self._popup_recovery_stop = threading.Event()
        self._popup_recovery_thread = None
        self._popup_recovery_active = False
        # Keep captures independent of concurrent gameplay's per-tick cache.
        self._popup_vision = VisionEngine()
        self._popup_signature = None
        self._popup_since = 0.0
        self._popup_modal_present = False
        self._network_error_streak = 0
        self._queue_hold_until = 0.0
        self._queue_hold_logged = False
        self._arena_restart_callback = None
        self._arena_restart_requested = False

    def set_arena_restart_callback(self, method) -> None:
        """UI hook: method(reason) -> bool. True means it will stop the session,
        restart Arena and resume; False (over its budget) means carry on."""
        self._arena_restart_callback = method

    def _note_network_error_dismissed(self):
        """Arena refused to join the event: hold the queue, longer each time."""
        self._network_error_streak += 1
        steps = self._NETWORK_ERROR_BACKOFF_SEC
        hold = steps[min(self._network_error_streak, len(steps)) - 1]
        self._queue_hold_until = time.monotonic() + hold
        self._queue_hold_logged = False
        bot_logger.log_error(
            f"NETWORK_ERROR: Arena could not join the event ({self._network_error_streak} in a row); "
            f"holding the queue for {hold:.0f}s before trying again."
        )
        try:
            import runtime_status
            runtime_status.set_intentional_wait(hold + 5.0, "network_error_backoff")
            runtime_status.set_recovery_reason("network_error")
        except Exception:
            pass
        if (self._network_error_streak >= self._ARENA_RESTART_AFTER_REFUSALS
                and not self._arena_restart_requested):
            self._request_arena_restart(
                f"Arena refused to join the event {self._network_error_streak} times in a row"
            )

    def _request_arena_restart(self, reason):
        callback = self._arena_restart_callback
        if callback is None:
            bot_logger.log_info(
                "NETWORK_ERROR: no restart handler is attached; continuing to back off."
            )
            return
        try:
            accepted = bool(callback(reason))
        except Exception as exc:
            bot_logger.log_error(f"ARENA_RESTART: the restart handler failed: {exc}")
            return
        if not accepted:
            # Over its budget: the handler has said why; keep backing off.
            return
        self._arena_restart_requested = True
        self._stop_queue_spam = True
        bot_logger.log_error(f"ARENA_RESTART requested: {reason}.")

    def _network_error_in_log(self):
        """True when Player.log's latest event-join refusal is still current."""
        if not self._log_path:
            return False
        # Read only while the modal is on screen, so a wide window is cheap.
        # Discord SDK warnings alone added 280 KB in the 90 minutes after the
        # 2026-12-17 refusal; 2 MB keeps the refusal in view for hours.
        tail = self._read_log_tail(self._log_path, max_bytes=2_000_000)
        at = tail.rfind(self._NETWORK_ERROR_LOG_MARKER)
        if at == -1:
            return False
        after = tail[at:]
        return not any(marker in after for marker in self._NETWORK_ERROR_LOG_SUPERSEDED)

    def _reset_network_error_streak(self):
        if self._network_error_streak:
            bot_logger.log_info(
                f"NETWORK_ERROR: a match completed; clearing the streak of {self._network_error_streak}."
            )
        self._network_error_streak = 0
        self._queue_hold_until = 0.0

    def _network_hold_active(self):
        return self._queue_hold_until > time.monotonic()

    def _network_hold_blocks_play(self, label):
        """True (and logged) when a Play press must wait out the backoff."""
        if not self._network_hold_active():
            return False
        bot_logger.log_info(f"{label}: network-error backoff is running; not pressing Play.")
        return True

    def _queue_on_network_hold(self):
        """True (after a short sleep) while a network-error backoff is running.

        Only ever reads the deadline. Clearing it here raced the popup thread:
        a new hold written between this read and a reset would have been lost.
        """
        remaining = self._queue_hold_until - time.monotonic()
        if remaining <= 0:
            if self._queue_hold_logged:
                self._queue_hold_logged = False
                bot_logger.log_info("NETWORK_ERROR: backoff over; queueing again.")
            return False
        if not self._queue_hold_logged:
            self._queue_hold_logged = True
            bot_logger.log_info(f"NETWORK_ERROR: waiting {remaining:.0f}s before the next queue attempt.")
        time.sleep(min(3.0, remaining))
        return True

    def _start_popup_recovery(self):
        # A controller constructed for tests/read-only scripts must never see
        # the screen merely because begin_session() was called.
        from Controller.Utilities.input_controller import NullInputController
        from runtime_paths import _running_under_test_runner
        if isinstance(self.input, NullInputController) or _running_under_test_runner():
            return
        if self._popup_recovery_thread is not None and self._popup_recovery_thread.is_alive():
            if not self._popup_recovery_stop.is_set():
                return
        self._popup_signature = None
        self._popup_recovery_active = True
        stop = threading.Event()
        self._popup_recovery_stop = stop

        def watch():
            while not stop.wait(1.0):
                if self._stop_requested:
                    return
                recover = self._recover_blocking_popup
                worker_target = getattr(self.input, "worker_target", None)
                if callable(worker_target):
                    recover = worker_target(recover)
                recover(stop_event=stop)

        self._popup_recovery_thread = threading.Thread(
            target=watch, name="popup-recovery", daemon=True,
        )
        self._popup_recovery_thread.start()

    def _popup_progress_signature(self):
        # Mouse attempts, hover annotations, log traffic, and ticking ropes are
        # not progress. Actual game/scene/account changes restart the wait.
        game = self.updated_game_state.get_full_state()
        return json.dumps([
            str(self._get_state_from_log()),
            getattr(self, "_current_account_screen_name", None),
            {key: game.get(key) for key in ("turnInfo", "players", "gameObjects", "zones")},
        ], sort_keys=True, default=str)

    def _find_blocking_popup(self):
        self._popup_modal_present = False
        if cv2 is None:
            return None
        arena = self._ensure_arena_region(force_reacquire=True)
        detection = self._arena_region_provider.last_detection_result
        # Seasonal rewards and disconnect modals hide every normal UI anchor.
        # The OS still supplies a fresh, visible client rectangle. Use that
        # rectangle for template verification only, never stale cached geometry.
        if detection is not None:
            if detection.code in {"window_wrong_size", "window_off_screen", "window_not_found"}:
                return None
            if detection.code == "anchor_not_found" and detection.region is not None:
                arena = detection.region
        if arena is None:
            return None
        self._popup_vision.begin_tick()
        frame = self._popup_vision.capture(arena)
        if frame is None or not frame.size or frame.shape[:2] != (arena[3], arena[2]):
            return None
        image = cv2.resize(frame, (1920, 1080), interpolation=cv2.INTER_LINEAR)
        # Text correlation also matches dimmed controls behind a modal. Detect
        # the disconnect message first and block all other popup clicks until it is
        # gone, even if the Reconnect button itself cannot be recognized yet.
        disconnected = any(
            self._popup_vision.find_template(
                image[380:610, 300:1620],
                os.path.join(self._buttons_dir(), name),
                threshold=0.85, scales=self._POPUP_SCALES,
            ) is not None
            for name in self._DISCONNECT_TEXTS
        )
        self._popup_modal_present = disconnected
        if not disconnected:
            text = os.path.join(self._buttons_dir(), self._NETWORK_ERROR_TEXT)
            if os.path.exists(text) and self._popup_vision.find_template(
                image[380:610, 300:1620], text, threshold=0.85, scales=self._POPUP_SCALES,
            ) is not None:
                # Block every other popup click and Home navigation behind it.
                self._popup_modal_present = True
                filename, label, roi, confidence = self._NETWORK_ERROR_OK
                path = os.path.join(self._buttons_dir(), filename)
                if not os.path.exists(path):
                    return None
                x, y, w, h = roi
                match = self._popup_vision.find_template(
                    image[y:y + h, x:x + w], path, threshold=confidence, scales=self._POPUP_SCALES,
                )
                if match is None:
                    return None
                region = self._scale_base_region_to_arena(arena, roi)
                point = (region[0] + round(match.x * region[2] / roi[2]),
                         region[1] + round(match.y * region[3] / roi[3]))
                return label, point, tuple(arena)
        for filename, label, roi, confidence in self._POPUP_TARGETS:
            if disconnected != (label == "POPUP_RECONNECT"):
                continue
            path = os.path.join(self._buttons_dir(), filename)
            if not os.path.exists(path):
                continue
            region = self._scale_base_region_to_arena(arena, roi)
            x, y, w, h = roi
            match = self._popup_vision.find_template(
                image[y:y + h, x:x + w], path, threshold=confidence, scales=self._POPUP_SCALES,
            )
            if match is not None:
                point = (region[0] + round(match.x * region[2] / roi[2]),
                         region[1] + round(match.y * region[3] / roi[3]))
                return label, point, tuple(arena)
        if not disconnected and self._home_notification_flow_open():
            nx, ny = self._NOTIFICATION_CONTINUE_POINT
            return ("POPUP_NOTIFICATION_CONTINUE",
                    (arena[0] + round(nx * arena[2] / 1920), arena[1] + round(ny * arena[3] / 1080)),
                    tuple(arena))
        return None

    def _home_notification_flow_open(self):
        """True while Player.log's last Home notification flow has not ended."""
        if not self._log_path:
            return False
        tail = self._read_log_tail(self._log_path, max_bytes=250000)
        begin = tail.rfind(self._NOTIFICATION_FLOW_BEGIN)
        if begin == -1:
            return False
        after = tail[begin:]
        # Leaving Home (or logging out) also closes the flow without an END.
        return not any(marker in after for marker in (
            self._NOTIFICATION_FLOW_END, "Client.SceneChange", "LoadWrapperScene",
        ))

    def _popup_may_act(self):
        return (getattr(self, "_popup_recovery_active", False) and not self._stop_requested
                and not self._popup_recovery_stop.is_set()
                and (not self._account_switch_in_progress
                     or self._switch_owner_ident == threading.get_ident()))

    def _recover_blocking_popup(self, *, stop_event=None, block_navigation=False):
        """Verified reward/continue/survey clicks after 5s; Reconnect after 15s idle.

        Also called by Home navigation so the thread owning login/quest work
        can clear its own overlay. Never steal that thread's UI or an input
        transaction. Re-search under ownership before pressing anything.
        """
        def may_act():
            return self._popup_may_act() and (stop_event is None or not stop_event.is_set())

        if not may_act():
            return False
        # Navigation waits for a competing probe to finish rather than yielding
        # at once. The watcher scans for ~1.6 s every 1 s, so it holds this lock
        # most of the time, and a non-blocking try made Home navigation give up
        # silently on most attempts: on 2026-11-02 the starter dead-end recovery
        # never clicked Home in 4 tries and the bot sat on the event page. The
        # probe below runs again under our own ownership, so waiting cannot race
        # the watcher's click.
        wait = self._POPUP_NAV_LOCK_WAIT_SEC if block_navigation and stop_event is None else 0
        if not (self._popup_recovery_lock.acquire(timeout=wait) if wait > 0
                else self._popup_recovery_lock.acquire(False)):
            if block_navigation:
                bot_logger.log_info("Popup recovery: another popup probe is still running; navigation yields.")
            return block_navigation
        try:
            candidate = self._find_blocking_popup()
            if candidate is None:
                self._popup_signature = None
                return block_navigation and self._popup_modal_present
            if not may_act():
                return False
            label, point, arena = candidate
            signature = (label, arena, self._popup_progress_signature())
            now = time.monotonic()
            if signature != self._popup_signature:
                self._popup_signature, self._popup_since = signature, now
                return block_navigation
            idle_sec = self._RECONNECT_IDLE_SEC if label == "POPUP_RECONNECT" else self._POPUP_IDLE_SEC
            evidence = ""
            if label == self._NETWORK_ERROR_OK[1]:
                if self._network_error_in_log():
                    evidence = " Evidence: modal on screen and Player.log's join refusal."
                else:
                    idle_sec = self._NETWORK_ERROR_SIGHT_ONLY_IDLE_SEC
                    evidence = " Evidence: modal on screen only; no current refusal in Player.log."
            if now - self._popup_since < idle_sec:
                return block_navigation
            if not self._home_navigation_lock.acquire(False):
                return block_navigation
            try:
                if not self._Controller__decision_exec_lock.acquire(False):
                    return block_navigation
                try:
                    transaction = getattr(self.input, "input_transaction", None)
                    if not callable(transaction):
                        return False
                    with transaction(timeout=0.0) as acquired:
                        if not acquired or not may_act():
                            return block_navigation
                        if not focus_mtga_window():
                            return block_navigation
                        # Focus can change what is visible. No stale second click.
                        fresh = self._find_blocking_popup()
                        if (fresh is None or fresh[0] != label or fresh[2] != arena
                                or max(abs(a - b) for a, b in zip(point, fresh[1])) > 8
                                or self._popup_progress_signature() != signature[2]
                                or not may_act()):
                            self._popup_signature = None
                            return block_navigation
                        self._click_abs(*fresh[1], label)
                        self._popup_signature = None
                        if label == self._NETWORK_ERROR_OK[1]:
                            self._note_network_error_dismissed()
                        bot_logger.log_info(f"{label}: confirmed popup persisted for {idle_sec:.0f}s without progress; clicked target.{evidence}")
                        return True
                finally:
                    self._Controller__decision_exec_lock.release()
            finally:
                self._home_navigation_lock.release()
        except Exception as exc:
            bot_logger.log_error(f"Popup recovery failed: {exc}")
            return block_navigation
        finally:
            self._popup_recovery_lock.release()
