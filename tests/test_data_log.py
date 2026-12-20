"""The local data log: off by default, append-only, and never able to break a match.

No screen, no network, no model: these tests write to the redirected runtime
directory the suite already uses and read the JSON lines back.
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import analytics.data_log as data_log
from Controller.MTGAController.Controller import Controller


def _write_config(enabled: bool) -> None:
    from runtime_paths import runtime_file

    path = runtime_file("config", "calibration_config.json")
    path.write_text(json.dumps({"data_logging_enabled": enabled}), encoding="utf-8")
    # The flag is cached by mtime; make the test's write always visible.
    data_log._ENABLED_CACHE.update({"path": None, "mtime": None, "value": False})


class DataLogTest(unittest.TestCase):
    def setUp(self):
        _write_config(False)
        for path in (data_log.matches_path(), data_log.safety_path()):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    def tearDown(self):
        _write_config(False)

    def test_disabled_by_default_and_writes_nothing(self):
        self.assertFalse(data_log.is_enabled())
        self.assertFalse(data_log.record_match(mode="starter", deck="WB", result="won"))
        self.assertFalse(data_log.matches_path().exists())

    def test_enabled_writes_one_json_line_per_match(self):
        _write_config(True)
        self.assertTrue(data_log.record_match(mode="starter", deck="WB", result="won",
                                              duration_sec=412.34, turns=12, safety_concede=True))
        lines = data_log.matches_path().read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(record["mode"], "starter")
        self.assertEqual(record["deck"], "WB")
        self.assertEqual(record["result"], "won")
        self.assertEqual(record["duration_sec"], 412.3)
        self.assertTrue(record["safety_concede"])
        self.assertIsNone(record["on_play"])
        self.assertTrue(record["ts"])

    def test_records_append_and_survive_a_bad_line(self):
        _write_config(True)
        data_log.record_match(mode="starter", deck="WB", result="won")
        with open(data_log.matches_path(), "a", encoding="utf-8") as handle:
            handle.write("{not json\n")
        data_log.record_match(mode="historic", deck="Merfolk", result="lost")
        records = data_log.read_matches()
        self.assertEqual([r["result"] for r in records], ["won", "lost"])

    def test_a_safety_concede_records_the_board(self):
        _write_config(True)
        self.assertTrue(data_log.record_safety_concede(
            reason="stall", mode="starter", deck="WB",
            state=None, my_seat=1,
        ))
        record = json.loads(data_log.safety_path().read_text(encoding="utf-8").splitlines()[0])
        for field in ("hand", "outside_hand", "battlefield", "opponent_battlefield",
                      "stack", "opponent_stack"):
            self.assertEqual(record[field], [], field)
        self.assertFalse(record["top_revealed"])
        self.assertFalse(record["target_in_progress"])
        self.assertFalse(record["choice_on_stack"])
        self.assertEqual(record["reason"], "stall")

    def test_card_labels_come_from_the_local_database(self):
        known = data_log.card_label(94126)
        self.assertEqual(known["grp_id"], 94126)
        self.assertEqual(known["name"], "Temple of Enlightenment")
        unknown = data_log.card_label(999999)
        self.assertIsNone(unknown["name"])

    def test_a_failure_inside_the_logger_is_swallowed(self):
        _write_config(True)
        original = data_log.analytics_dir
        data_log.analytics_dir = lambda: (_ for _ in ()).throw(OSError("disk gone"))
        try:
            self.assertFalse(data_log.record_match(mode="starter", deck="WB", result="won"))
        finally:
            data_log.analytics_dir = original


class ControllerTelemetryTest(unittest.TestCase):
    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
        handle.close()
        self.c = Controller(handle.name)
        self.addCleanup(lambda: os.path.exists(handle.name) and os.unlink(handle.name))

    def test_the_starter_deck_label_is_the_selected_code(self):
        self.c._game_mode = "starter"
        self.c._starter_selected_deck = ("mycoides", "WB")
        self.assertEqual(self.c.current_deck_label(), "WB")

    def _write_courses(self, *codes):
        # One EventGetCoursesV2 answer per code, shaped like a live Player.log.
        with open(self.c._log_path, "a", encoding="utf-8") as f:
            for code in codes:
                f.write("<== EventGetCoursesV2(abc)\n")
                f.write(json.dumps({"Courses": [
                    {"CourseId": "1", "InternalEventName": "SparkyStarterDeckDuel",
                     "CourseDeckSummary": {"Name": "?=?Loc/Decks/Precon/Precon_EPPFDN_RG"}},
                    {"CourseId": "2", "InternalEventName": "DualColorPrecons",
                     "CourseDeckSummary": {"Name": f"?=?Loc/Decks/Precon/Precon_EPPFDN_{code}"}},
                ]}, separators=(",", ":")) + "\n")

    def test_a_starter_match_without_a_bot_pick_reads_the_event_course(self):
        # 2026-12-20: Arena kept the event's deck, the bot never picked one, and
        # 8 of 9 matches went unlabelled (and unshared).
        self.c._game_mode = "starter"
        self.c._starter_selected_deck = None
        self.c._preferred_historic_deck = "[HIS] UG Merfolk"
        self._write_courses("UG", "WG")
        self.assertEqual(self.c.current_deck_label(), "WG")

    def test_the_course_colour_pair_is_mapped_by_colours(self):
        self.c._game_mode = "starter"
        self.c._starter_selected_deck = None
        self._write_courses("RB")
        self.assertEqual(self.c.current_deck_label(), "BR")
        self._write_courses("UW")
        self.assertEqual(self.c.current_deck_label(), "WU")

    def test_a_starter_match_with_no_course_has_no_label(self):
        self.c._game_mode = "starter"
        self.c._starter_selected_deck = None
        self.c._preferred_historic_deck = "[HIS] UG Merfolk"
        self.assertEqual(self.c.current_deck_label(), "")

    def test_a_course_from_before_the_account_switch_is_ignored(self):
        self.c._game_mode = "starter"
        self.c._starter_selected_deck = None
        self._write_courses("WB")
        self.c._quests_valid_from_offset = os.path.getsize(self.c._log_path)
        self.assertEqual(self.c.current_deck_label(), "")
        self._write_courses("UR")
        self.assertEqual(self.c.current_deck_label(), "UR")

    def test_the_course_is_found_behind_megabytes_of_match_traffic(self):
        self.c._game_mode = "starter"
        self.c._starter_selected_deck = None
        self._write_courses("WR")
        with open(self.c._log_path, "a", encoding="utf-8") as f:
            line = '{ "greToClientEvent": ' + "x" * 1000 + " }\n"
            f.write(line * 5000)  # ~5 MB after the course line
        self.assertEqual(self.c.current_deck_label(), "WR")

    def test_a_course_without_a_deck_does_not_read_the_next_line(self):
        self.c._game_mode = "starter"
        self.c._starter_selected_deck = None
        with open(self.c._log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"Courses": [
                {"CourseId": "2", "InternalEventName": "DualColorPrecons",
                 "CourseDeckSummary": None},
            ]}, separators=(",", ":")) + "\n")
            f.write('{"PreconDecks":[{"Name":"?=?Loc/Decks/Precon/Precon_EPPFDN_UB"}]}\n')
        self.assertEqual(self.c.current_deck_label(), "")

    def test_another_accounts_remembered_deck_is_not_used(self):
        self.c._game_mode = "starter"
        self.c._current_account_screen_name = "teubat"
        self.c._starter_selected_deck = ("mycoides", "WB")
        self._write_courses("RG")
        self.assertEqual(self.c.current_deck_label(), "RG")

    def test_the_historic_deck_label_falls_back_to_the_preference(self):
        self.c._game_mode = "historic"
        self.c._starter_selected_deck = None
        self.c._historic_selected_deck = {}
        self.c._preferred_historic_deck = "[HIS] UG Merfolk"
        self.assertEqual(self.c.current_deck_label(), "[HIS] UG Merfolk")

    def test_a_historic_deck_label_keeps_only_the_thumbnail_filename(self):
        # The stored value lives under Accounts/<screen name>/; the account name
        # and install path must never reach the datasets.
        self.c._game_mode = "historic"
        self.c._starter_selected_deck = None
        self.c._current_account_screen_name = "mycoides"
        self.c._historic_selected_deck = {
            "mycoides": os.path.join(ROOT, "Accounts", "mycoides", "[HIS] UG Merfolk.png"),
        }
        self.assertEqual(self.c.current_deck_label(), "[HIS] UG Merfolk.png")

    def test_the_historic_fallback_also_drops_the_path(self):
        self.c._game_mode = "historic"
        self.c._starter_selected_deck = None
        self.c._current_account_screen_name = "not-configured"
        self.c._historic_selected_deck = {
            "someone": os.path.join(ROOT, "Accounts", "someone", "Deck.png"),
        }
        self.assertEqual(self.c.current_deck_label(), "Deck.png")

    def test_an_unknown_seat_and_choice_state_are_safe(self):
        self.assertIsNone(self.c.local_seat_id())
        self.assertFalse(self.c.pending_choice_prompt())
        self.assertFalse(self.c.safety_conceded_for("match-1"))

    def test_a_conceded_match_is_recognised(self):
        self.c._Controller__conceded_match_id = "match-7"
        self.assertTrue(self.c.safety_conceded_for("match-7"))
        self.assertFalse(self.c.safety_conceded_for("match-8"))


class SeparateDatasetsTest(unittest.TestCase):
    """Each dataset has its own flag, its own file and its own export."""

    def setUp(self):
        from runtime_paths import runtime_file

        self.config = runtime_file("config", "calibration_config.json")
        for path in (data_log.matches_path(), data_log.safety_path()):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    def tearDown(self):
        self.config.write_text(json.dumps({"data_logging_enabled": False}), encoding="utf-8")
        data_log._ENABLED_CACHE.update({"path": None, "mtime": None, "value": {}})

    def _set(self, payload):
        self.config.write_text(json.dumps(payload), encoding="utf-8")
        data_log._ENABLED_CACHE.update({"path": None, "mtime": None, "value": {}})

    def test_matches_can_be_on_while_concedes_are_off(self):
        self._set({"data_logging_matches_enabled": True, "data_logging_safety_enabled": False})
        self.assertTrue(data_log.is_enabled(data_log.DATASET_MATCHES))
        self.assertFalse(data_log.is_enabled(data_log.DATASET_SAFETY))
        self.assertTrue(data_log.record_match(mode="starter", deck="WB", result="won"))
        self.assertFalse(data_log.record_safety_concede(reason="stall"))
        self.assertTrue(data_log.matches_path().exists())
        self.assertFalse(data_log.safety_path().exists())

    def test_concedes_can_be_on_while_matches_are_off(self):
        self._set({"data_logging_matches_enabled": False, "data_logging_safety_enabled": True})
        self.assertFalse(data_log.record_match(mode="starter", deck="WB", result="won"))
        self.assertTrue(data_log.record_safety_concede(reason="stall"))
        self.assertTrue(data_log.safety_path().exists())
        self.assertFalse(data_log.matches_path().exists())

    def test_the_old_single_flag_still_turns_both_on(self):
        self._set({"data_logging_enabled": True})
        self.assertTrue(data_log.is_enabled(data_log.DATASET_MATCHES))
        self.assertTrue(data_log.is_enabled(data_log.DATASET_SAFETY))

class MatchIdSurvivesResetTest(unittest.TestCase):
    """The id is cleared before on_match_end runs; the record must still get it."""

    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
        handle.close()
        self.c = Controller(handle.name)
        self.addCleanup(lambda: os.path.exists(handle.name) and os.unlink(handle.name))

    def test_the_last_known_id_outlives_the_live_ids(self):
        self.c._Controller__last_known_match_id = "match-42"
        self.c._Controller__live_match_id = None
        self.c._Controller__last_seen_match_id = None
        self.assertEqual(self.c.last_match_id(), "match-42")

    def test_the_live_id_still_wins_when_present(self):
        self.c._Controller__live_match_id = "live-1"
        self.c._Controller__last_known_match_id = "older"
        self.assertEqual(self.c.last_match_id(), "live-1")

    def test_the_concede_flag_resolves_without_being_handed_an_id(self):
        self.c._Controller__conceded_match_id = "match-42"
        self.c._Controller__last_known_match_id = "match-42"
        self.assertTrue(self.c.safety_conceded_for(None))

    def test_a_different_match_is_not_flagged(self):
        self.c._Controller__conceded_match_id = "match-41"
        self.c._Controller__last_known_match_id = "match-42"
        self.assertFalse(self.c.safety_conceded_for(None))

class OnPlayTest(unittest.TestCase):
    """On the play is derived from who owns turn 1; unknown stays unknown."""

    def setUp(self):
        handle = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
        handle.close()
        self.c = Controller(handle.name)
        self.addCleanup(lambda: os.path.exists(handle.name) and os.unlink(handle.name))

    @staticmethod
    def _state(turn, active, seat, *, with_turn_number=True):
        player = {"systemSeatNumber": 1, "status": "PlayerStatus_InGame"}
        if with_turn_number:
            player["turnNumber"] = turn
        payload = {
            "greToClientEvent": {
                "greToClientMessages": [{
                    "type": "GREMessageType_GameStateMessage",
                    "systemSeatIds": [seat],
                    "gameStateMessage": {
                        "turnInfo": {"activePlayer": active, "decisionPlayer": active},
                        "players": [player],
                    },
                }]
            }
        }
        import json as _json
        return _json.dumps(payload)

    def test_taking_turn_one_is_on_the_play(self):
        self.c._Controller__note_opening_turn(self._state(1, active=2, seat=2))
        self.assertIs(self.c.on_play(), True)

    def test_the_opponent_taking_turn_one_is_on_the_draw(self):
        self.c._Controller__note_opening_turn(self._state(1, active=1, seat=2))
        self.assertIs(self.c.on_play(), False)

    def test_the_turn_number_comes_from_the_players_array(self):
        # turnInfo carries only activePlayer/decisionPlayer; turnNumber lives on
        # the player entry. Reading turnInfo alone left every record null.
        self.c._Controller__note_opening_turn(self._state(1, active=2, seat=2))
        self.assertIs(self.c.on_play(), True)
        self.assertTrue(self.c._Controller__opening_seen)

    def test_a_match_joined_late_stays_unknown_and_stops_asking(self):
        self.c._Controller__note_opening_turn(self._state(5, active=2, seat=2))
        self.assertIsNone(self.c.on_play())
        self.assertTrue(self.c._Controller__opening_seen)

    def test_a_payload_without_a_turn_number_keeps_waiting(self):
        self.c._Controller__note_opening_turn(self._state(1, active=2, seat=2,
                                                         with_turn_number=False))
        self.assertIsNone(self.c.on_play())
        self.assertFalse(self.c._Controller__opening_seen)

    def test_the_answer_sticks_for_the_match(self):
        self.c._Controller__note_opening_turn(self._state(1, active=2, seat=2))
        self.c._Controller__note_opening_turn(self._state(4, active=1, seat=2))
        self.assertIs(self.c.on_play(), True)


if __name__ == "__main__":
    unittest.main()
