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


class _FakeState:
    """Just the GameState accessors data_log reads, over plain dicts."""

    def __init__(self, objects, zones, players=None, turn=None, actions=None, extra_zones=None):
        self.objects, self.zones = objects, zones
        self.players, self.turn = players or [], turn
        self.actions = actions or []
        # Zones only reachable through the full state (per-seat ones), as in Arena.
        self.extra_zones = extra_zones or []

    def get_full_state(self):
        return {"gameStateId": 101, "zones": list(self.zones.values()) + self.extra_zones}

    def get_actions(self):
        return self.actions

    def get_game_objects(self):
        return self.objects

    def get_zone(self, zone_type, seat=None):
        return self.zones.get(zone_type)

    def get_players(self):
        return self.players

    def get_turn_info(self):
        return self.turn


TEMPLE = 94126  # in the local card database: "Temple of Enlightenment"


def _concede_state(turn=None):
    objects = [
        {"instanceId": 280, "grpId": 175808, "type": "GameObjectType_Ability", "zoneId": 27,
         "ownerSeatId": 2, "controllerSeatId": 2, "objectSourceGrpId": TEMPLE, "parentId": 279},
        {"instanceId": 300, "grpId": 999998, "type": "GameObjectType_Token", "zoneId": 28,
         "ownerSeatId": 1, "controllerSeatId": 1, "subtypes": ["SubType_Cat"],
         "cardTypes": ["CardType_Creature"], "power": {"value": 1}, "toughness": {"value": 1},
         "objectSourceGrpId": TEMPLE, "name": 414359},
        {"instanceId": 301, "grpId": TEMPLE, "type": "GameObjectType_Card", "zoneId": 28,
         "ownerSeatId": 1, "controllerSeatId": 1},
    ]
    zones = {
        data_log.ZONE_STACK: {"zoneId": 27, "type": "ZoneType_Stack", "objectInstanceIds": [280]},
        data_log.ZONE_BATTLEFIELD: {"zoneId": 28, "type": "ZoneType_Battlefield",
                                    "objectInstanceIds": [300, 301]},
    }
    players = [{"systemSeatNumber": 1, "lifeTotal": 14}, {"systemSeatNumber": 2, "lifeTotal": 9}]
    if turn is None:
        turn = {"turnNumber": 7, "phase": "Phase_Combat", "step": "Step_FirstStrikeDamage",
                "activePlayer": 1, "priorityPlayer": 1, "decisionPlayer": 1}
    return _FakeState(objects, zones, players, turn)


class RicherConcedeRecordTest(unittest.TestCase):
    """Schema 2: abilities and tokens named, plus prompt, turn, life and request."""

    def setUp(self):
        _write_config(True)
        try:
            os.unlink(data_log.safety_path())
        except FileNotFoundError:
            pass

    def tearDown(self):
        _write_config(False)

    def _record(self, **kwargs):
        self.assertTrue(data_log.record_safety_concede(reason="stall", my_seat=1, **kwargs))
        return json.loads(data_log.safety_path().read_text(encoding="utf-8").splitlines()[-1])

    def test_an_ability_on_the_stack_is_named_after_its_source_card(self):
        record = self._record(state=_concede_state())
        [ability] = record["opponent_stack"]
        self.assertEqual(ability["kind"], "ability")
        self.assertEqual(ability["grp_id"], 175808)
        self.assertEqual(ability["source_grp_id"], TEMPLE)
        self.assertEqual(ability["name"], "Temple of Enlightenment (ability)")
        self.assertEqual(ability["instance_id"], 280)

    def test_a_token_is_named_from_its_subtypes_and_stats(self):
        record = self._record(state=_concede_state())
        names = [c["name"] for c in record["battlefield"]]
        self.assertIn("Cat token 1/1 (from Temple of Enlightenment)", names)
        self.assertIn("Temple of Enlightenment", names)
        plain = next(c for c in record["battlefield"] if c["instance_id"] == 301)
        self.assertNotIn("kind", plain)

    def test_turn_and_life_are_recorded(self):
        record = self._record(state=_concede_state())
        self.assertEqual(record["schema"], 3)
        self.assertEqual(record["turn"]["turn_number"], 7)
        self.assertEqual(record["turn"]["step"], "Step_FirstStrikeDamage")
        self.assertEqual(record["turn"]["decision_player"], 1)
        self.assertEqual(record["life"], {"me": 14, "opponent": 9})

    def test_the_turn_number_falls_back_to_the_players(self):
        state = _concede_state(turn={"phase": "Phase_Main1", "activePlayer": 2})
        state.players[0]["turnNumber"] = 4
        state.players[1]["turnNumber"] = 5
        self.assertEqual(self._record(state=state)["turn"]["turn_number"], 5)

    def test_the_stalled_prompt_is_recorded(self):
        record = self._record(state=_concede_state(), watchdog={
            "decision": "select_n", "evidence": "local SelectNReq",
            "reason": "new local decision: local SelectNReq", "age_sec": 30.0328})
        self.assertEqual(record["prompt"]["decision"], "select_n")
        self.assertEqual(record["prompt"]["evidence"], "local SelectNReq")
        self.assertEqual(record["prompt"]["age_sec"], 30.0)

    def test_the_pending_request_is_kept_with_its_objects_named(self):
        request = {"type": "GREMessageType_SelectTargetsReq", "systemSeatIds": [1],
                   "msgId": 140, "gameStateId": 100, "prompt": {"promptId": 10},
                   "selectTargetsReq": {"sourceId": 301, "targets": [{"targetIdx": 1, "targets": [
                       {"targetInstanceId": 300, "legalAction": "SelectAction_Select",
                        "highlight": "HighlightType_Tepid"}]}]}}
        record = self._record(state=_concede_state(), pending_request=request)
        req = record["pending_request"]
        self.assertEqual(req["type"], "SelectTargetsReq")
        self.assertEqual((req["msg_id"], req["game_state_id"], req["prompt_id"]), (140, 100, 10))
        target = req["body"]["targets"][0]["targets"][0]
        self.assertEqual(target["targetInstanceId"], 300)
        self.assertNotIn("highlight", target)
        self.assertEqual(req["objects"]["300"]["name"], "Cat token 1/1 (from Temple of Enlightenment)")
        self.assertEqual(req["objects"]["301"]["name"], "Temple of Enlightenment")

    def test_a_prompt_request_keeps_its_parameters(self):
        # Shape copied from a live Player.log: PromptReq has no promptReq body.
        request = {"type": "GREMessageType_PromptReq", "systemSeatIds": [1, 2],
                   "msgId": 11, "gameStateId": 3,
                   "prompt": {"promptId": 37, "parameters": [
                       {"parameterName": "PlayerId", "type": "ParameterType_Reference",
                        "reference": {"type": "ReferenceType_PlayerSeatId", "id": 2}}]}}
        req = self._record(state=_concede_state(), pending_request=request)["pending_request"]
        self.assertEqual(req["prompt_id"], 37)
        self.assertEqual(req["body"]["parameters"][0]["reference"]["id"], 2)

    def test_a_priority_request_lists_the_castable_cards_by_name(self):
        actions = [{"actionType": "ActionType_Cast", "grpId": TEMPLE, "instanceId": 301,
                    "manaCost": [{"color": ["ManaColor_White"], "count": 1}]}] * 50
        request = {"type": "GREMessageType_ActionsAvailableReq", "msgId": 5,
                   "actionsAvailableReq": {"actions": actions}}
        req = self._record(state=_concede_state(), pending_request=request)["pending_request"]
        self.assertEqual(len(req["body"]["actions"]), data_log._REQ_MAX_ITEMS)
        first = req["body"]["actions"][0]
        self.assertEqual((first["action"], first["name"]), ("Cast", "Temple of Enlightenment"))
        self.assertNotIn("manaCost", first)

    def test_an_oversized_request_is_cut_to_an_outline(self):
        huge = {"type": "GREMessageType_SelectNReq",
                "selectNReq": {"options": [{"text": "x" * 199} for _ in range(30)],
                               "more": [{"text": "y" * 199} for _ in range(30)]}}
        req = self._record(pending_request=huge)["pending_request"]
        self.assertEqual(req["body"], {"truncated": True, "keys": ["more", "options"]})

    def test_old_callers_without_the_new_fields_still_write(self):
        record = self._record()
        for field in ("prompt", "turn", "life", "pending_request", "game_state_id"):
            self.assertIsNone(record[field], field)
        self.assertEqual((record["zones"], record["zone_counts"], record["castable"]), ({}, {}, []))


def _zones_state():
    """Seat 1 is us. A flashback card in our graveyard, an adventure card in exile,
    a revealed top card, a hidden library card, a spell mid-cast, and the opponent's
    graveyard."""
    def card(iid, grp, zone, owner=1, **extra):
        return {"instanceId": iid, "grpId": grp, "type": "GameObjectType_Card", "zoneId": zone,
                "visibility": "Visibility_Public", "ownerSeatId": owner, "controllerSeatId": owner,
                **extra}

    objects = [
        card(401, TEMPLE, 33),                        # our graveyard, castable
        card(402, TEMPLE, 33),                        # our graveyard, not castable
        card(410, TEMPLE, 29),                        # exile, castable
        {**card(420, TEMPLE, 32), "type": "GameObjectType_RevealedCard"},  # top of library
        {**card(421, TEMPLE, 32), "visibility": "Visibility_Hidden"},     # unseen library card
        card(430, TEMPLE, 25),                        # pending (mid-cast)
        card(440, TEMPLE, 37, owner=2),               # opponent graveyard
        card(450, TEMPLE, 31),                        # our hand, castable
        card(460, TEMPLE, 28),                        # our land: mana ability only
        card(411, TEMPLE, 29, owner=2),               # the opponent's card in exile
        card(461, TEMPLE, 28, owner=2),               # the opponent's permanent
        {**card(462, TEMPLE, 28, owner=2), "controllerSeatId": 1},  # stolen: ours now
    ]
    extra = [
        {"zoneId": 31, "type": "ZoneType_Hand", "ownerSeatId": 1, "objectInstanceIds": [450]},
        {"zoneId": 35, "type": "ZoneType_Hand", "ownerSeatId": 2, "objectInstanceIds": [501, 502, 503]},
        {"zoneId": 32, "type": "ZoneType_Library", "ownerSeatId": 1,
         "objectInstanceIds": [420, 421, 422, 423]},
        {"zoneId": 36, "type": "ZoneType_Library", "ownerSeatId": 2, "objectInstanceIds": [601, 602]},
        {"zoneId": 33, "type": "ZoneType_Graveyard", "ownerSeatId": 1, "objectInstanceIds": [401, 402]},
        {"zoneId": 37, "type": "ZoneType_Graveyard", "ownerSeatId": 2, "objectInstanceIds": [440]},
        {"zoneId": 29, "type": "ZoneType_Exile", "objectInstanceIds": [410, 411, 412]},
        {"zoneId": 25, "type": "ZoneType_Pending", "objectInstanceIds": [430]},
        {"zoneId": 30, "type": "ZoneType_Limbo", "objectInstanceIds": [999]},
        {"zoneId": 28, "type": "ZoneType_Battlefield", "objectInstanceIds": [460, 461, 462]},
    ]
    actions = [
        {"seatId": 1, "action": {"actionType": "ActionType_Cast", "instanceId": 401, "grpId": TEMPLE}},
        {"seatId": 1, "action": {"actionType": "ActionType_Cast", "instanceId": 410, "grpId": TEMPLE}},
        {"seatId": 1, "action": {"actionType": "ActionType_Cast", "instanceId": 450, "grpId": TEMPLE}},
        {"seatId": 1, "action": {"actionType": "ActionType_Activate_Mana", "instanceId": 460}},
        {"seatId": 1, "action": {"actionType": "ActionType_Play", "instanceId": 470, "grpId": TEMPLE}},
        {"seatId": 2, "action": {"actionType": "ActionType_Cast", "instanceId": 440}},
    ]
    players = [{"systemSeatNumber": 1, "lifeTotal": 20}, {"systemSeatNumber": 2, "lifeTotal": 20}]
    return _FakeState(objects, {}, players, {"turnNumber": 3}, actions, extra)


class ZoneBreakdownTest(unittest.TestCase):
    """Schema 3: "outside the hand" split per zone, with Arena's castable flags."""

    def setUp(self):
        _write_config(True)
        try:
            os.unlink(data_log.safety_path())
        except FileNotFoundError:
            pass
        self.assertTrue(data_log.record_safety_concede(reason="stall", my_seat=1,
                                                       state=_zones_state()))
        self.record = json.loads(data_log.safety_path().read_text(encoding="utf-8").splitlines()[-1])
        self.zones = self.record["zones"]

    def tearDown(self):
        _write_config(False)

    def test_graveyard_cards_say_which_can_be_cast(self):
        graveyard = {c["instance_id"]: c for c in self.zones["graveyard"]}
        self.assertEqual(graveyard[401]["can"], ["Cast"])
        self.assertNotIn("can", graveyard[402])

    def test_exile_cards_say_which_can_be_cast(self):
        [card] = self.zones["exile"]
        self.assertEqual((card["instance_id"], card["can"]), (410, ["Cast"]))

    def test_only_visible_library_cards_are_listed_with_their_position(self):
        [top] = self.zones["library_known"]
        self.assertEqual((top["instance_id"], top["position"]), (420, 0))
        self.assertEqual(top["name"], "Temple of Enlightenment")
        self.assertTrue(self.record["top_revealed"])

    def test_a_spell_mid_cast_is_in_pending_with_its_seat(self):
        [pending] = self.zones["pending"]
        self.assertEqual((pending["instance_id"], pending["seat"]), (430, 1))

    def test_the_opponents_zones_are_prefixed(self):
        self.assertEqual([c["instance_id"] for c in self.zones["opponent_graveyard"]], [440])
        self.assertNotIn("can", self.zones["opponent_graveyard"][0])

    def test_limbo_is_left_out(self):
        self.assertFalse(any("limbo" in key for key in self.zones))

    def test_shared_exile_is_split_by_owner(self):
        # Arena's one exile zone holds both players' cards (no ownerSeatId).
        self.assertEqual([c["instance_id"] for c in self.zones["exile"]], [410])
        self.assertEqual([c["instance_id"] for c in self.zones["opponent_exile"]], [411])
        counts = self.record["zone_counts"]
        self.assertEqual((counts["exile"], counts["opponent_exile"]), (1, 1))
        # 412 was never described (face down): counted, but for nobody.
        self.assertEqual(counts["exile_unknown_owner"], 1)

    def test_shared_battlefield_is_split_by_controller(self):
        counts = self.record["zone_counts"]
        # 462 belongs to the opponent but we control it.
        self.assertEqual((counts["battlefield"], counts["opponent_battlefield"]), (2, 1))

    def test_zone_counts_cover_both_players(self):
        counts = self.record["zone_counts"]
        self.assertEqual(counts["hand"], 1)
        self.assertEqual(counts["opponent_hand"], 3)
        self.assertEqual(counts["library"], 4)
        self.assertEqual(counts["opponent_library"], 2)
        self.assertEqual(counts["graveyard"], 2)

    def test_castable_lists_our_options_from_every_zone_without_mana_abilities(self):
        by_id = {c["instance_id"]: c for c in self.record["castable"]}
        self.assertEqual(by_id[401]["zone"], "graveyard")
        self.assertEqual(by_id[410]["zone"], "exile")
        self.assertEqual(by_id[450]["zone"], "hand")
        self.assertNotIn(460, by_id)      # mana ability only
        self.assertNotIn(440, by_id)      # the opponent's action
        # An action whose object Arena never sent is still named from its grpId.
        self.assertEqual(by_id[470]["name"], "Temple of Enlightenment")
        self.assertEqual(by_id[470]["can"], ["Play"])
        self.assertIsNone(by_id[470]["zone"])

    def test_the_game_state_id_is_recorded(self):
        self.assertEqual(self.record["game_state_id"], 101)

    def test_outside_hand_is_kept_for_old_reports(self):
        self.assertIn("outside_hand", self.record)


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

    def test_a_typed_historic_preference_drops_the_path(self):
        # The Historic combobox is free text, so a typed path can get here.
        self.c._game_mode = "historic"
        self.c._starter_selected_deck = None
        self.c._historic_selected_deck = {}
        self.c._preferred_historic_deck = os.path.join(ROOT, "Accounts", "someone", "Deck.png")
        self.assertEqual(self.c.current_deck_label(), "Deck.png")

    def test_an_unknown_seat_and_choice_state_are_safe(self):
        self.assertIsNone(self.c.local_seat_id())
        self.assertFalse(self.c.pending_choice_prompt())
        self.assertFalse(self.c.safety_conceded_for("match-1"))

    def test_the_stall_snapshot_is_read_only_and_safe_without_a_tracker(self):
        self.c._Controller__decision_watchdog = None
        self.assertEqual(self.c._Controller__stall_snapshot_for_data_log(), (None, None))
        self.assertIsNone(self.c._Controller__decision_watchdog)

    def test_the_stall_snapshot_carries_the_watchdog_and_last_request(self):
        from decision_watchdog import DecisionWatchdog

        tracker = DecisionWatchdog(clock=lambda: 100.0)
        request = {"type": "GREMessageType_SelectNReq", "systemSeatIds": [1], "msgId": 3,
                   "gameStateId": 9, "selectNReq": {"sourceId": 5}}
        tracker.observe_requests({"greToClientEvent": {"greToClientMessages": [request]}},
                                 "match-1", 1, {"turnNumber": 3})
        self.c._Controller__decision_watchdog = tracker
        watchdog, last = self.c._Controller__stall_snapshot_for_data_log()
        self.assertEqual(watchdog["decision"], "select_n")
        self.assertEqual(last["msgId"], 3)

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
