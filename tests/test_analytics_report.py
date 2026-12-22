"""The report is a self-contained offline page; these tests pin that.

No browser is used: the assertions check the generated document is complete
(no placeholders left), carries the data, and that the statistics behind it are
right for a known sample.
"""
import json
import os
import sys
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import analytics.data_log as data_log
from analytics import report


def _seed(records, concedes=()):
    from runtime_paths import runtime_file

    config = runtime_file("config", "calibration_config.json")
    config.write_text(json.dumps({"data_logging_enabled": True}), encoding="utf-8")
    data_log._ENABLED_CACHE.update({"path": None, "mtime": None, "value": False})
    for path in (data_log.matches_path(), data_log.safety_path()):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    for record in records:
        data_log._append(data_log.MATCHES_FILE, record, data_log.DATASET_MATCHES)
    for record in concedes:
        data_log._append(data_log.SAFETY_FILE, record, data_log.DATASET_SAFETY)


def match(day="2026-12-01", result="won", deck="WB", duration=300.0, conceded=False):
    return {"ts": f"{day}T22:00:00+13:00", "match_id": "m",
            "mode": "starter", "deck": deck, "opponent_deck": "inferred WU",
            "duration_sec": duration, "result": result, "turns": 8,
            "safety_concede": conceded}


def concede(day="2026-12-01", reason="stall"):
    return {"ts": f"{day}T22:30:00+13:00", "match_id": "m", "reason": reason,
            "mode": "starter", "deck": "WB", "hand": [{"grp_id": 1, "name": "Island"}],
            "outside_hand": [], "battlefield": [], "opponent_battlefield": [],
            "stack": [], "opponent_stack": [], "target_in_progress": True,
            "choice_on_stack": False, "top_revealed": False}


class ReportTest(unittest.TestCase):
    def tearDown(self):
        from runtime_paths import runtime_file

        runtime_file("config", "calibration_config.json").write_text(
            json.dumps({"data_logging_enabled": False}), encoding="utf-8")
        data_log._ENABLED_CACHE.update({"path": None, "mtime": None, "value": False})

    def test_statistics_for_a_known_sample(self):
        records = [match(result="won"), match(result="lost"), match(result="won", conceded=True)]
        summary = report.summarise_matches(records)
        self.assertEqual(summary["matches"], 3)
        self.assertEqual(summary["won"], 2)
        self.assertEqual(summary["lost"], 1)
        self.assertEqual(summary["win_rate"], 66.7)
        self.assertEqual(summary["safety_concedes"], 1)
        self.assertEqual(summary["avg_duration_min"], 5.0)

    def test_win_rate_is_not_diluted_by_unknown_results(self):
        records = [match(result="won"), match(result="unknown")]
        self.assertEqual(report.summarise_matches(records)["win_rate"], 100.0)

    def test_the_page_percentage_helper_divides_by_the_supplied_total(self):
        # The page computes win/deck/concede rates in JavaScript; the helper must
        # take a part and a total, not add them together.
        html = report.build_report(dataset="matches")
        self.assertIn("const pct = (part, total) =>", html)
        self.assertNotIn("const pct = (a, b) => (a + b)", html)

    def test_deck_keyed_dictionaries_are_prototype_free(self):
        # A deck literally named "constructor" must be a key, not Object.prototype.
        html = report.build_report(dataset="matches")
        for marker in (
            "const by = Object.create(null);",
            "const cells = Object.create(null);",
            "cells[own] = cells[own] || Object.create(null);",
            "const byDeck = Object.create(null);",
        ):
            self.assertIn(marker, html)

    def test_recorded_labels_cannot_close_the_embedded_script(self):
        _seed([match(deck="</script><b>not markup</b>")])
        html = report.build_report(dataset="matches")
        self.assertNotIn("</script><b>not markup</b>", html)
        self.assertIn("\\u003c/script\\u003e", html)

    def test_concede_summary_counts_reasons_and_flags(self):
        summary = report.summarise_concedes([concede(reason="stall"), concede(reason="stall"),
                                             concede(reason="timeout")])
        self.assertEqual(summary["events"], 3)
        self.assertEqual(summary["by_reason"][0], {"name": "stall", "count": 2, "share": 66.7})
        self.assertEqual(summary["with_target"], 3)
        self.assertEqual(summary["top_hand_cards"][0]["name"], "Island")

    def test_range_filtering_keeps_only_the_window(self):
        records = [match(day="2026-11-30"), match(day="2026-12-01"), match(day="2026-12-02")]
        kept = report.filter_range(records, date(2026, 12, 1), date(2026, 12, 1))
        self.assertEqual([r["ts"][:10] for r in kept], ["2026-12-01"])

    def test_the_page_is_self_contained_and_carries_the_data(self):
        _seed([match(), match(result="lost", deck="BR")], [concede()])
        html = report.build_report()
        self.assertNotIn("__DATA__", html)
        self.assertNotIn("__RANGE__", html)
        self.assertIn("<style>", html)
        self.assertIn("<script>", html)
        self.assertNotIn("http://", html)   # offline: no external assets
        self.assertNotIn("https://", html)
        self.assertIn("Safety concedes", html)

    def test_writing_a_report_creates_a_file_in_the_analytics_folder(self):
        _seed([match()])
        path = report.write_report()
        self.assertTrue(path.exists())
        self.assertIn("runtime", str(path))
        self.assertIn("farm-report-", path.name)
        text = path.read_text(encoding="utf-8")
        self.assertIn("MTGA farm report", text)

    def test_the_concede_table_can_show_actual_card_names(self):
        _seed([match()], [concede()])
        html = report.build_report(dataset="concedes")
        # The names live in the payload; the table renders them client-side.
        self.assertIn("function cardsCell", html)
        self.assertIn("cards:Cards", html)
        self.assertIn("Island", html)
        self.assertIn("Outside hand", html)

    def test_a_concedes_only_export_does_not_show_match_tiles_as_zero(self):
        # Regression: the concedes export carries no match rows, yet the summary
        # row showed "0 Matches / 0% Concede rate" beside "80 Concede events".
        _seed([match(), match(result="lost")], [concede(), concede()])
        html = report.build_report(dataset="concedes")
        payload = json.loads(html.split("const DATA = ", 1)[1].split(";\nconst $", 1)[0])
        self.assertEqual(payload["matches"], [])
        self.assertFalse(payload["show"]["matches"])
        self.assertEqual(len(payload["concedes"]), 2)
        # The tile row branches on the dataset before building any match tile.
        kpis = html.split("function kpis(", 1)[1]
        self.assertLess(kpis.index("if (!DATA.show.matches)"), kpis.index("['Matches'"))
        self.assertIn("function concedeKpis", html)
        concede_tiles = html.split("function concedeKpis", 1)[1].split("function kpis(", 1)[0]
        for label in ("Concede events", "With target prompt", "Top reason"):
            self.assertIn(label, concede_tiles)
        for label in ("'Matches'", "'Win rate'", "'Concede rate'"):
            self.assertNotIn(label, concede_tiles)

    def test_matchup_matrix_splits_by_deck_pair(self):
        records = [
            match(deck="WB", result="won", day="2026-12-01"),
            match(deck="WB", result="lost", day="2026-12-02"),
            match(deck="WU", result="won", day="2026-12-02"),
        ]
        records[0]["opponent_deck"] = "inferred BR"
        records[1]["opponent_deck"] = "inferred BR"
        records[2]["opponent_deck"] = "inferred WB"
        matrix = report.summarise_matchups(records)
        self.assertEqual(matrix["own_decks"], ["WB", "WU"])
        self.assertEqual(matrix["opp_decks"], ["BR", "WB"])
        wb_br = matrix["cells"]["WB"]["BR"]
        self.assertEqual((wb_br["n"], wb_br["won"], wb_br["lost"]), (2, 1, 1))
        self.assertEqual(wb_br["win_rate"], 50.0)
        self.assertNotIn("WB", matrix["cells"]["WB"])   # no self-play invented
        self.assertEqual(matrix["cells"]["WU"]["WB"]["win_rate"], 100.0)

    def test_matchup_ignores_unknown_as_a_colour(self):
        records = [match(deck="WB", result="won")]
        records[0]["opponent_deck"] = "unknown"
        matrix = report.summarise_matchups(records)
        self.assertEqual(matrix["opp_decks"], ["unknown"])

    def test_game_length_splits_by_result_and_deck(self):
        records = [match(result="won", duration=300.0), match(result="lost", duration=600.0)]
        lengths = report.summarise_lengths(records)
        self.assertEqual(lengths["by_result"]["won"]["avg_min"], 5.0)
        self.assertEqual(lengths["by_result"]["lost"]["avg_min"], 10.0)
        self.assertEqual(lengths["by_deck"][0]["name"], "WB")
        self.assertEqual(lengths["by_deck"][0]["n"], 2)
    def test_play_vs_draw_splits_and_keeps_unknown_separate(self):
        records = [match(result="won"), match(result="lost"), match(result="won")]
        records[0]["on_play"] = True
        records[1]["on_play"] = True
        records[2]["on_play"] = None
        openings = report.summarise_openings(records)
        self.assertEqual(openings["play"]["n"], 2)
        self.assertEqual(openings["play"]["win_rate"], 50.0)
        self.assertEqual(openings["draw"]["n"], 0)
        self.assertEqual(openings["unknown"]["n"], 1)

    def test_the_match_table_carries_the_opening_column(self):
        _seed([match()])
        html = report.build_report(dataset="matches")
        self.assertIn("on_play:Opening", html)

if __name__ == "__main__":
    unittest.main()
