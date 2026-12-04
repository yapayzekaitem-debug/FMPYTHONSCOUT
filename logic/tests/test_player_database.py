"""Regression tests for the SQLite player list and save cache."""
import datetime as dt
import http.client
import importlib.util
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dwrs import ATTR_FMSAVE_SPECS, ATTR_LIST

# The UI can run this suite while serving requests. Give fixtures their own module globals.
spec = importlib.util.spec_from_file_location("database_test_ui", Path(__file__).resolve().parents[1] / "ui.py")
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)


def player(uid, rating):
    attrs = {name: rating for source, name in ATTR_FMSAVE_SPECS if source == "attributes"}
    attrs.update(injury_proneness=5, versatility=10, dirtiness=10)
    return SimpleNamespace(
        uid=uid, unique_id=uid + 1000, name=f"Player {uid}", club_uid=4, club_name="Club",
        age=19, contract=None, transfer_value=None, ability=SimpleNamespace(
            current=90 + uid, potential=170, potential_range_code=None,
        ),
        attributes=SimpleNamespace(**attrs), personality=None,
        positions=SimpleNamespace(dc=15, stc=19 if uid % 2 else 1),
    )


class TestPlayerDatabase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.fm"
        self.path.write_bytes(b"save revision one")
        self.db = self.path.with_suffix(".db")
        db_patch = patch.object(ui, "SAVE_DB_PATH", self.db)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        self.save = Mock()
        self.save.info = SimpleNamespace(game="FM27", build="test", game_date=dt.date(2026, 7, 6))
        self.save.managed_clubs.return_value = [SimpleNamespace(club_uid=4)]
        self.save.clubs.return_value = [SimpleNamespace(uid=4, name="Club", nation_id=2)]
        self.save.players.return_value = [player(uid, 5 + uid) for uid in range(1, 9)]
        self.save.player_season_stats.return_value = []
        reader = patch.object(ui, "fmsave", SimpleNamespace(open=lambda _: nullcontext(self.save)))
        reader.start()
        self.addCleanup(reader.stop)
        self.state = ui.AnalyzerState()
        self.addCleanup(self.state.close)
        self.state.load_save(self.path)

    def isolate_settings(self):
        settings_path = self.path.with_name("config.json")
        settings_path.write_bytes(ui.CONFIG_PATH.read_bytes())
        profiles = self.path.parent / "profiles"
        for key, path in (("CONFIG_PATH", settings_path), ("PROFILES_DIR", profiles)):
            change = patch.object(ui, key, path)
            change.start()
            self.addCleanup(change.stop)
        export_dirs = patch.object(ui.AnalyzerState, "_export_dirs", return_value=[self.path.parent])
        export_dirs.start()
        self.addCleanup(export_dirs.stop)
        disk = ui.core_analyze.load_config(settings_path)
        disk.update(default_profile="", games_dir=str(self.path.parent), exports_dir=str(self.path.parent))
        disk.pop("last_view", None)
        ui._write_json(settings_path, disk)
        self.state = ui.AnalyzerState()
        self.addCleanup(self.state.close)
        return settings_path

    def test_saved_view_restart_and_latest_revision_wins(self):
        settings_path = self.isolate_settings()
        view = {"visible": ["name", "ca"], "widths": {"name": 136}, "freeze": False,
                "fitMode": "fit", "sortKey": "ca", "sortDir": "asc",
                "query": {"scope": "all", "search": "Player", "limit": "100"},
                "adv_filters": {"loan_mode": "exclude"}, "col_filters": {"age": {"max": "20"}}}
        self.state.remember_view({"client": "tab", "revision": 2, "view": view})
        self.state.remember_view({"client": "tab", "revision": 1, "view": {**view, "visible": ["apps"]}})
        self.assertEqual(ui.core_analyze.load_config(settings_path)["last_view"], view)
        self.path.write_bytes(b"fresh import using custom settings")
        self.save.player_season_stats.reset_mock()
        with patch.object(ui, "compute_development_from_inputs", side_effect=AssertionError("hidden development")), \
                patch.object(ui.DwrsEngine, "evaluate_player_vec", side_effect=AssertionError("hidden roles")):
            restarted = ui.AnalyzerState(str(self.path))
            self.addCleanup(restarted.close)
            self.assertEqual(restarted.status_payload(include_auto=True)["active_view"], view)
            restarted.query({"scope": "all", "sort_by": "ca", "columns": view["visible"]})
        self.save.player_season_stats.assert_not_called()

    def test_profile_manual_and_auto_load_all_formula_fields(self):
        settings_path = self.isolate_settings()
        base = ui.core_analyze.load_config(settings_path)
        view = {"visible": ["role:DLF", "ca"], "sortKey": "role:DLF", "sortDir": "asc",
                "col_filters": {"apps": {"min": "0"}}, "query": {"scope": "all", "limit": "100"}}
        changes = {"currency": "GBP", "eur_per_gbp": 1.41,
                   "dwrs": {"include_hidden_hg": False, "role_share": 0, "cutoff_pp": 6.5},
                   "development": {"age_factors": {"19": 0.7}, "post_peak_age_factor": 0.0, "amb_weight": 0}}
        self.state.update_config(changes)
        self.state.save_profile("Scouting", view)
        expected = {key: self.state.config[key] for key in changes}
        saved = ui.core_analyze.load_config(ui._profile_path("Scouting"))
        for key, val in {**view, **expected}.items():
            self.assertEqual(saved[key], val)
        self.state.update_config({"dwrs": {"cutoff_pp": 8}, "development": {"post_peak_age_factor": 0.2}})
        self.state.load_profile("Scouting")
        self.state.set_default_profile("Scouting")
        self.path.write_bytes(b"auto-profile stats")
        self.save.player_season_stats.reset_mock()
        restarted = ui.AnalyzerState(str(self.path))
        self.addCleanup(restarted.close)
        self.save.player_season_stats.assert_called_once()
        st = restarted.status_payload(include_auto=True)
        self.assertEqual(st["active_view"], {**view, "currency": "GBP"})
        self.assertEqual(st["active_profile"], "Scouting")
        for key in changes:
            self.assertEqual(st["config"][key], expected[key])
        # Browser refresh in the same process must keep the edited live config and view together.
        restarted.remember_view({"client": "next", "revision": 1, "view": {"visible": ["name"]}})
        restarted.update_config({"dwrs": {"role_share": 0.43}})
        self.assertEqual(restarted.status_payload(include_auto=True)["active_view"], {"visible": ["name"]})
        self.assertEqual(restarted.engine.role_share, 0.43)
        ui._write_json(ui._profile_path("Legacy"), {"visible": ["ca"], "dwrs": {"role_share": 0.11}})
        restarted.load_profile("Legacy")
        self.assertEqual(restarted.engine.cutoff_pp, base["dwrs"]["cutoff_pp"])
        self.assertEqual(restarted.config["development"], base["development"])

    def test_live_settings_disk_save_reset_and_failure(self):
        settings_path = self.isolate_settings()
        original = ui.core_analyze.load_config(settings_path)
        self.state.update_config({"development": {"prof_weight": 0.8}})
        self.state.update_config({"currency": "GBP", "persist": True})
        self.assertEqual(ui.core_analyze.load_config(settings_path)["development"], original["development"])
        self.state.update_config({"dwrs": {"role_share": 0.42}, "persist": True})
        new = ui.AnalyzerState()
        self.addCleanup(new.close)
        self.assertEqual(new.engine.role_share, 0.42)
        new.update_config({"reset": True, "persist": True})
        disk = ui.core_analyze.load_config(settings_path)
        self.assertEqual(disk["dwrs"]["role_share"], 0.33)
        self.assertEqual(disk["currency"], "GBP")
        self.assertEqual(disk["games_dir"], original["games_dir"])
        with patch.object(ui.os, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            new.update_config({"dwrs": {"role_share": 0.55}, "persist": True})
        self.assertEqual(new.engine.role_share, 0.33)
        self.assertEqual(ui.core_analyze.load_config(settings_path), disk)

    def test_formula_persist_to_active_and_autoload_profile_restart(self):
        settings_path = self.isolate_settings()
        base = ui.core_analyze.load_config(settings_path)
        self.state.update_config({"dwrs": {"cutoff_pp": 6.5}, "development": {"age_factors": {"19": 0.7}}})
        self.state.save_profile("Scouting", {"visible": ["name", "dev_pct", "role:DLF"], "currency": "GBP"})
        self.state.set_default_profile("Scouting")

        self.state.update_config({
            "dwrs": {"role_share": 0.12},
            "development": {"prof_weight": 0.85},
            "persist": True,
            "profile": "Scouting",
        })
        self.assertEqual(ui.core_analyze.load_config(settings_path)["dwrs"]["role_share"], base["dwrs"]["role_share"])
        saved_prof = ui.core_analyze.load_config(ui._profile_path("Scouting"))
        self.assertEqual(saved_prof["dwrs"]["role_share"], 0.12)
        self.assertEqual(saved_prof["development"]["prof_weight"], 0.85)

        restarted = ui.AnalyzerState(str(self.path))
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.active_profile, "Scouting")
        self.assertEqual(restarted.engine.role_share, 0.12)
        self.assertEqual(restarted.config["development"]["prof_weight"], 0.85)

        with self.assertRaises(ValueError):
            restarted.update_config({"dwrs": {"role_share": 0.5}, "persist": True, "profile": ""})
        with self.assertRaises(ValueError):
            restarted.update_config({"dwrs": {"role_share": 0.5}, "persist": True, "profile": "Other"})
        self.assertEqual(restarted.engine.role_share, 0.12)

        restarted.update_config({"dwrs": {"role_share": 0.44}, "persist": True})
        self.assertEqual(ui.core_analyze.load_config(settings_path)["dwrs"]["role_share"], 0.44)
        self.assertEqual(ui.core_analyze.load_config(ui._profile_path("Scouting"))["dwrs"]["role_share"], 0.12)

        restarted.update_config({"reset": True, "persist": True, "profile": "Scouting"})
        after_reset = ui.core_analyze.load_config(ui._profile_path("Scouting"))
        self.assertEqual(after_reset["dwrs"]["role_share"], 0.33)
        self.assertEqual(after_reset["dwrs"]["cutoff_pp"], 6.5)
        self.assertEqual(after_reset["development"]["prof_weight"], 0.5)
        self.assertEqual(after_reset["development"]["age_factors"]["19"], 0.7)
        self.assertEqual(after_reset["currency"], "GBP")

        ui._write_json(ui._profile_path("Legacy"), {"visible": ["ca"]})
        restarted.load_profile("Legacy")
        restarted.update_config({
            "dwrs": {"role_share": 0.21},
            "development": {"amb_weight": 0.4},
            "persist": True,
            "profile": "Legacy",
        })
        legacy = ui.core_analyze.load_config(ui._profile_path("Legacy"))
        self.assertEqual(legacy["dwrs"]["role_share"], 0.21)
        self.assertEqual(legacy["dwrs"]["key_factor"], base["dwrs"]["key_factor"])
        self.assertEqual(legacy["development"]["amb_weight"], 0.4)
        self.assertEqual(legacy["development"]["prof_weight"], base["development"]["prof_weight"])

    def test_http_save_and_apply_survives_server_restart(self):
        self.isolate_settings()

        def call_server(state, method, path, body=None):
            srv_ref = {"lock": threading.Lock(), "activity": {"connected": False, "last_seen": 0.0, "closing_at": None, "busy": 0}}
            srv = ui._DaemonThreadingServer(("127.0.0.1", 0), ui.make_handler(state, srv_ref))
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                headers = {"Content-Type": "application/json"} if body is not None else {}
                conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

        status, _ = call_server(self.state, "POST", "/api/config", {
            "dwrs": {"role_share": 0.19},
            "development": {"prof_weight": 0.75},
            "persist": True,
            "profile": "",
        })
        self.assertEqual(status, 200)

        restarted_global = ui.AnalyzerState()
        self.addCleanup(restarted_global.close)
        status, init_data = call_server(restarted_global, "GET", "/api/init")
        self.assertEqual(status, 200)
        self.assertEqual(init_data["config"]["dwrs"]["role_share"], 0.19)
        self.assertEqual(init_data["config"]["development"]["prof_weight"], 0.75)

        status, _ = call_server(restarted_global, "POST", "/api/profiles/save", {
            "name": "AutoTest",
            "overwrite": True,
            "data": {"visible": ["name", "ca"], "dwrs": restarted_global.config["dwrs"], "development": restarted_global.config["development"]},
        })
        self.assertEqual(status, 200)
        status, _ = call_server(restarted_global, "POST", "/api/profiles/set_default", {"name": "AutoTest"})
        self.assertEqual(status, 200)
        status, _ = call_server(restarted_global, "POST", "/api/config", {
            "dwrs": {"role_share": 0.27},
            "development": {"amb_weight": 0.45},
            "persist": True,
            "profile": "AutoTest",
        })
        self.assertEqual(status, 200)

        restarted_auto = ui.AnalyzerState()
        self.addCleanup(restarted_auto.close)
        status, auto_init = call_server(restarted_auto, "GET", "/api/init")
        self.assertEqual(status, 200)
        self.assertEqual(auto_init["active_profile"], "AutoTest")
        self.assertEqual(auto_init["config"]["dwrs"]["role_share"], 0.27)
        self.assertEqual(auto_init["config"]["development"]["amb_weight"], 0.45)

    def test_gap_and_mode_options_persist_reset_and_recalculate(self):
        settings_path = self.isolate_settings()
        self.state.load_save(self.path)
        base = ui.core_analyze.load_config(settings_path)
        self.assertEqual(base["dwrs"]["rating_mode"], "strict")
        self.assertEqual(base["development"]["dev_mode"], "empirical")
        self.assertIs(base["development"]["gap_aware"], False)

        params = {"scope": "all", "sort_by": "ca", "columns": ["name", "ca", "dev_pct", "ga_dev_pct", "proj_ca", "best_ip_score"], "limit": 8}
        def_rows = self.state.query(params)["rows"]
        self.assertTrue(def_rows)
        # In default Empirical mode with gap_aware=False, Dev% and GADev% are distinct calculations!
        self.assertNotEqual([r["dev_pct"] for r in def_rows], [r["ga_dev_pct"] for r in def_rows])

        self.state.save_profile("ModeTest", {"visible": ["name", "ca", "dev_pct", "ga_dev_pct", "proj_ca", "best_ip_score"]})
        self.state.set_default_profile("ModeTest")
        self.state.update_config({
            "dwrs": {"rating_mode": "legacy"},
            "development": {"dev_mode": "legacy", "gap_aware": True},
            "persist": True,
            "profile": "ModeTest",
        })

        self.assertEqual(ui.core_analyze.load_config(settings_path)["dwrs"]["rating_mode"], "strict")
        self.assertEqual(ui.core_analyze.load_config(settings_path)["development"]["dev_mode"], "empirical")
        self.assertIs(ui.core_analyze.load_config(settings_path)["development"]["gap_aware"], False)

        prof_saved = ui.core_analyze.load_config(ui._profile_path("ModeTest"))
        self.assertEqual(prof_saved["dwrs"]["rating_mode"], "legacy")
        self.assertEqual(prof_saved["development"]["dev_mode"], "legacy")
        self.assertIs(prof_saved["development"]["gap_aware"], True)

        restarted = ui.AnalyzerState(str(self.path))
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.config["dwrs"]["rating_mode"], "legacy")
        self.assertEqual(restarted.engine.rating_mode, "legacy")
        self.assertEqual(restarted.config["development"]["dev_mode"], "legacy")
        self.assertIs(restarted.config["development"]["gap_aware"], True)
        leg_rows = restarted.query(params)["rows"]
        self.assertNotEqual(
            [(r["dev_pct"], r["proj_ca"], r["best_ip_score"]) for r in leg_rows],
            [(r["dev_pct"], r["proj_ca"], r["best_ip_score"]) for r in def_rows],
        )

        restarted.update_config({"reset": True, "persist": True, "profile": "ModeTest"})
        prof_reset = ui.core_analyze.load_config(ui._profile_path("ModeTest"))
        self.assertEqual(prof_reset["dwrs"]["rating_mode"], "strict")
        self.assertEqual(prof_reset["development"]["dev_mode"], "empirical")
        self.assertIs(prof_reset["development"]["gap_aware"], False)
        reset_rows = restarted.query(params)["rows"]
        self.assertEqual(
            [(r["dev_pct"], r["proj_ca"], r["best_ip_score"]) for r in reset_rows],
            [(r["dev_pct"], r["proj_ca"], r["best_ip_score"]) for r in def_rows],
        )

        # Empirical (with role tilts) also persists per profile and updates engine cleanly.
        restarted.update_config({"dwrs": {"rating_mode": "empirical"}, "persist": True, "profile": "ModeTest"})
        self.assertEqual(restarted.engine.rating_mode, "empirical")
        emp_prof = ui.core_analyze.load_config(ui._profile_path("ModeTest"))
        self.assertEqual(emp_prof["dwrs"]["rating_mode"], "empirical")
        emp_rows = restarted.query(params)["rows"]
        self.assertNotEqual([r["best_ip_score"] for r in emp_rows], [r["best_ip_score"] for r in leg_rows])

    def test_limited_list_skips_hidden_summaries_and_counts_all_matches(self):
        with patch.object(self.state.engine, "evaluate_vec", side_effect=AssertionError("unexpected role evaluation")):
            result = self.state.query({"scope": "all", "columns": ["ca", "positions"], "limit": 2, "sort_by": "ca", "pos": "ST"})
        self.assertEqual(result["total_matched"], 4)
        self.assertEqual([r["uid"] for r in result["rows"]], [1007, 1005])

    def test_role_and_attribute_ranking_before_limit(self):
        all_rows = self.state.query({"scope": "all", "limit": 0}, full_roles=True)["rows"]
        for row in all_rows:
            self.assertEqual(row["all_scores"], self.state.player_detail(row["uid"])["all_scores"])
        expected = [r for r in all_rows if r["attrs"]["Pace"] >= 9]
        expected.sort(key=lambda r: r["all_scores"]["DLF"], reverse=True)
        result = self.state.query({"scope": "all", "sort_by": "role:DLF", "limit": 2,
                                   "col_filters": {"attr:Pace": {"min": 9}}})
        self.assertEqual(result["total_matched"], len(expected))
        self.assertEqual([r["uid"] for r in result["rows"]], [r["uid"] for r in expected[:2]])

    def test_position_header_matches_any_exact_position_before_pagination(self):
        players = self.save.players.return_value
        for p, field in zip(players, ("mc", "amc", "stc", "dc", "dl", "dr", "wbl", "dm"), strict=True):
            p.positions = SimpleNamespace(**{field: 17})
        players[0].positions.stc = 18
        self.path.write_bytes(b"position picker fixture")
        self.state.load_save(self.path, include_stats=False)
        params = {"scope": "all", "columns": ["name"], "sort_by": "ca", "limit": 1,
                  "col_filters": {"positions": {"codes": ["M (C)", "ST (C)"]}}}
        result = self.state.query(params)
        self.assertEqual(result["total_matched"], 2)
        self.assertEqual(result["rows"][0]["save_uid"], 3)
        self.assertEqual(self.state.query({**params, "offset": 1})["rows"][0]["save_uid"], 1)
        self.assertEqual(self.state.query({**params, "pos": "ST"})["total_matched"], 2)
        self.assertEqual(self.state.query({**params, "pos": "DM"})["total_matched"], 0)
        legacy = {**params, "col_filters": {"positions": {"text": "m (c)"}}}
        self.assertEqual(self.state.query(legacy)["total_matched"], 2)
        self.assertEqual(self.state.query({**params, "col_filters": {}})["total_matched"], 8)

    def test_optional_calculations_follow_columns_and_reuse_rows(self):
        params = {"scope": "all", "sort_by": "ca", "limit": 2, "columns": ["name", "ca"]}
        engine = self.state.engine
        self.assertNotIn("plans", engine.__dict__)
        with patch.object(engine, "evaluate_player_vec", wraps=engine.evaluate_player_vec) as role, patch.object(
            ui, "compute_development_from_inputs", wraps=ui.compute_development_from_inputs
        ) as development:
            basic = self.state.query(params)
            self.assertEqual((role.call_count, development.call_count), (0, 0))
            self.assertNotIn("proj_ca", basic["rows"][0])
            self.assertEqual(basic["rows"][0]["attrs"], {})
            params["columns"] += ["best_ip_score", "dev_pct", "attr:Pace"]
            first = self.state.query(params)
            self.assertEqual((role.call_count, development.call_count), (2, 2))
            self.assertEqual(role.call_args.kwargs["summaries"], {"best_ip"})
            self.assertEqual(set(first["rows"][0]["attrs"]), {"Pace"})
            self.assertEqual(first["rows"], self.state.query(params)["rows"])
            self.assertEqual((role.call_count, development.call_count), (2, 2))
            with patch.object(self.state, "status_payload", return_value={}):
                self.state.update_config({"development": {"age_factors": {"19": 0.05}}})
            self.state.query({**params, "columns": ["ca"]})
            self.assertEqual(development.call_count, 2)
            changed = self.state.query(params)
            self.assertNotEqual(changed["rows"][0]["dev_pct"], first["rows"][0]["dev_pct"])
            self.assertEqual((role.call_count, development.call_count), (2, 4))

    def test_rank_only_matching_candidates_and_only_requested_roles(self):
        params = {"scope": "all", "columns": ["ca"], "sort_by": "pure_oop", "limit": 1,
                  "col_filters": {"ca": {"min": 96}}}
        with patch.object(self.state.engine, "evaluate_vec", wraps=self.state.engine.evaluate_vec) as score:
            result = self.state.query(params)
            self.assertEqual(result["total_matched"], 3)
            self.assertTrue(score.call_count)
            self.assertTrue(all(self.state.engine.role_phases[c.args[1]] == "oop" for c in score.call_args_list))
            old_count = score.call_count
            self.assertEqual(self.state.query(params)["rows"], result["rows"])
            self.assertEqual(score.call_count, old_count)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(pure_oop_score), count(best_ip_score), count(dev_pct) FROM players").fetchone(), (3, 0, 0))

    def test_deferred_season_stats_and_drawer(self):
        self.path.write_bytes(b"another revision for lazy stats")
        self.save.player_season_stats.reset_mock()
        self.save.player_season_stats.return_value = [SimpleNamespace(
            player_uid=8, kind="overall", starts=3, substitute_appearances=1, goals=2, assists=1, average_rating=7.123)]
        self.state.load_save(self.path, include_stats=False)
        base = {"scope": "all", "sort_by": "ca", "columns": ["name"], "limit": 1}
        self.state.query(base)
        with patch.object(ui, "compute_development_from_inputs", side_effect=AssertionError("hidden projection")):
            card = self.state.player_detail(1008, drawer="drawer")
        self.assertNotIn("dev_detail", card)
        self.assertTrue(card["all_scores"])
        self.assertTrue(self.state.engine.gk_roles.isdisjoint(card["all_scores"]))
        self.save.player_season_stats.assert_not_called()
        result = self.state.query({**base, "columns": ["apps", "avg_rating"], "sort_by": "apps"})
        self.assertEqual((result["rows"][0]["apps"], result["rows"][0]["avg_rating"]), (4, 7.12))
        self.assertEqual(self.state.player_detail(1008)["goals"], 2)
        self.save.player_season_stats.assert_called_once()

    def test_overwritten_save_with_unknown_player_age(self):
        self.path.write_bytes(b"later in the season")
        players = self.save.players.return_value
        players[0].age = None
        self.state.load_save(self.path, include_stats=False)
        params = {"scope": "all", "sort_by": "proj_ca", "columns": ["age", "dev_pct", "ga_dev_pct", "proj_ca"]}
        result = self.state.query(params)
        self.assertEqual(result["total_matched"], len(players))
        unknown = next(row for row in result["rows"] if row["save_uid"] == players[0].uid)
        detail = self.state.player_detail(unknown["uid"])
        for field in params["columns"]:
            self.assertIsNone(unknown[field])
            self.assertIsNone(detail[field])
        self.assertIsNone(detail["dev_detail"]["age_factor"])
        self.assertGreater(result["rows"][0]["proj_ca"], 0)
        for field in ("age", "dev_pct"):
            filtered = self.state.query({**params, "col_filters": {field: {"min": 0}}})
            self.assertEqual(filtered["total_matched"], len(players) - 1)

    def test_backup_import_and_stats_release_source_before_parsing(self):
        backup = self.path.with_name("last save overwrite backup.fm")
        backup.write_bytes(self.path.read_bytes())
        copies = []

        def open_snapshot(snapshot):
            self.assertNotEqual(snapshot, backup)
            self.assertEqual(snapshot.name, backup.name)
            self.assertEqual(snapshot.read_bytes(), backup.read_bytes())
            copies.append(snapshot)
            return nullcontext(self.save)

        with patch.object(ui.fmsave, "open", side_effect=open_snapshot):
            self.state.load_save(backup, include_stats=False)
            self.assertEqual(self.state.save_path, backup)
            self.state.load_save(backup, include_stats=False)
            self.assertEqual(len(copies), 1)
            self.assertEqual(self.state.save_info.game_date, self.save.info.game_date)
            self.state.query({"scope": "all", "columns": ["apps"], "limit": 1})
            self.assertEqual(len(copies), 2)
        self.assertTrue(all(not p.parent.exists() for p in copies))

    def test_replace_backup_during_copy_leaves_previous_import_usable(self):
        backup = self.path.with_name("last save overwrite backup.fm")
        backup.write_bytes(b"old backup")
        copy_bytes = ui.core_analyze.shutil.copyfileobj
        snapshots = []

        def rotate_while_reading(source, dest, length):
            snapshots.append(Path(dest.name))
            replacement = backup.with_suffix(".new")
            replacement.write_bytes(b"new backup")
            backup.rename(backup.with_suffix(".old"))
            replacement.replace(backup)
            copy_bytes(source, dest, length)

        with patch.object(ui.core_analyze.shutil, "copyfileobj", side_effect=rotate_while_reading):
            with self.assertRaisesRegex(OSError, "Save changed while copying"):
                self.state.load_save(backup)
        self.assertEqual(backup.read_bytes(), b"new backup")
        self.assertEqual(self.state.save_path, self.path)
        self.assertEqual(self.state.query({})["total_matched"], 8)
        self.assertFalse(snapshots[0].parent.exists())

    def test_fm_can_overwrite_backup_while_parser_is_reading_stats(self):
        backup = self.path.with_name("last save overwrite backup.fm")
        backup.write_bytes(b"before FM saved")
        self.state.load_save(backup, include_stats=False)

        def overwrite_during_stats(snapshot):
            with snapshot.open("rb") as parsing:
                replacement = backup.with_suffix(".new")
                replacement.write_bytes(b"after FM saved")
                replacement.replace(backup)
                self.assertEqual(parsing.read(), b"before FM saved")
            return nullcontext(self.save)

        with patch.object(ui.fmsave, "open", side_effect=overwrite_during_stats):
            with self.assertRaisesRegex(ValueError, "save changed"):
                self.state.query({"scope": "all", "columns": ["apps"], "limit": 1})
        self.assertEqual(backup.read_bytes(), b"after FM saved")
        self.state.load_save(backup)
        self.assertEqual(self.state._player_count, len(self.save.players.return_value))

    def test_reloading_and_failed_replacement(self):
        self.state.load_save(self.path)
        self.assertEqual(self.save.players.call_count, 1)
        self.path.write_bytes(b"updated save")
        self.save.players.return_value = [player(1, 9), player(1, 8)]
        with self.assertRaises(sqlite3.IntegrityError):
            self.state.load_save(self.path)
        self.assertEqual(self.state.query({})["total_matched"], 8)
        self.assertEqual(list(self.db.parent.glob("save-*.db")), [])
        self.save.players.return_value = [player(9, 9)]
        self.state.load_save(self.path)
        self.assertEqual([r["uid"] for r in self.state.query({})["rows"]], [1009])

    def test_legacy_cache_and_changed_settings(self):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("DELETE FROM meta WHERE key IN ('dwrs_key','dev_key')")
            c.execute("UPDATE players SET proj_ca=0, best_ip_score=0")
        with patch.object(self.state, "status_payload", return_value={}):
            self.state.update_config({"dwrs": {"min_position_rating": 18}, "development": {"age_factors": {"19": 0.1}}})
        reference = [self.state.player_detail(1000 + i) for i in range(1, 9)]
        expected = [r for r in reference if r["best_ip_score"] > 0 and r["proj_ca"] > 90]
        expected.sort(key=lambda r: r["proj_ca"], reverse=True)
        result = self.state.query({"scope": "all", "sort_by": "proj_ca",
                                   "col_filters": {"best_ip_score": {"min": 0.1}, "proj_ca": {"min": 90.1}}})
        self.assertTrue(expected)
        self.assertEqual([r["uid"] for r in result["rows"]], [r["uid"] for r in expected])
        self.assertEqual(self.state.query({"scope": "all", "pos": "DC"})["total_matched"], 0)
        for r, ref in zip(result["rows"], expected):
            for key in ("proj_ca", "dev_pct", "best_ip_score", "pure_oop_role", "positions"):
                self.assertEqual(r[key], ref[key])

    def test_export_larger_than_sql_variable_limit(self):
        self.state.active_export = SimpleNamespace(uids=set(range(40000)), rows_by_uid={1008: {"Note": "watch"}})
        result = self.state.query({"scope": "all", "sort_by": "ca", "limit": 1})
        self.assertEqual(result["total_matched"], 8)
        self.assertEqual(result["rows"][0]["extra"], {"Note": "watch"})

    def test_http_shutdown_destroys_pywebview_window(self):
        self.isolate_settings()
        destroyed = threading.Event()
        fake_win = SimpleNamespace(destroy=destroyed.set)
        srv_ref = {
            "lock": threading.Lock(),
            "activity": {"connected": False, "last_seen": 0.0, "closing_at": None, "busy": 0},
            "win": fake_win,
        }
        srv = ui._DaemonThreadingServer(("127.0.0.1", 0), ui.make_handler(self.state, srv_ref))
        srv_ref["srv"] = srv
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            conn.request("POST", "/api/shutdown", body=b"{}", headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertTrue(body["ok"])
            self.assertTrue(destroyed.wait(timeout=2.0))
            srv_thread.join(timeout=2.0)
            self.assertFalse(srv_thread.is_alive())
        finally:
            srv.shutdown()
            srv.server_close()
            srv_thread.join(timeout=2.0)

    def test_desktop_window_config_and_clean_shutdown(self):
        self.isolate_settings()
        shown_handlers = []

        class _Event:
            def __iadd__(self, fn):
                shown_handlers.append(fn)
                return self

        created = {}

        def fake_create_window(title, **kwargs):
            created["title"] = title
            created["kwargs"] = kwargs
            return SimpleNamespace(events=SimpleNamespace(shown=_Event()), destroy=lambda: None)

        started = {}

        def fake_start(**kwargs):
            started.update(kwargs)
            for fn in shown_handlers:
                fn()

        fake_webview = SimpleNamespace(
            settings={"ALLOW_DOWNLOADS": False},
            create_window=fake_create_window,
            start=fake_start,
        )
        srv_ref = {
            "lock": threading.Lock(),
            "activity": {"connected": False, "last_seen": 0.0, "closing_at": None, "busy": 0},
        }
        srv = ui._DaemonThreadingServer(("127.0.0.1", 0), ui.make_handler(self.state, srv_ref))
        srv_ref["srv"] = srv
        url = f"http://127.0.0.1:{srv.server_address[1]}/"
        try:
            with patch.dict(sys.modules, {"webview": fake_webview}):
                ok = ui._run_desktop_window(self.state, srv, srv_ref, url)
            self.assertTrue(ok)
            self.assertTrue(fake_webview.settings["ALLOW_DOWNLOADS"])
            self.assertEqual(created["kwargs"]["background_color"], "#040608")
            self.assertTrue(created["kwargs"]["text_select"])
            self.assertTrue(created["kwargs"]["zoomable"])
            self.assertTrue(started["private_mode"])
            self.assertEqual(started["gui"], "edgechromium" if ui.os.name == "nt" else None)
            self.assertNotIn("win", srv_ref)
            self.assertNotIn("srv_thread", srv_ref)
        finally:
            srv.server_close()

    def test_desktop_window_never_opens_browser_on_qt_launch_or_failure(self):
        self.isolate_settings()
        opened_urls = []

        # 1) Normal launch delegates directly to native PySide6 desktop UI and never opens a browser.
        with patch.object(ui, "_run_qt_desktop", return_value=True) as m_qt, \
             patch.object(ui.webbrowser, "open", side_effect=opened_urls.append):
            code = ui.main(["--port", "0", "--auto-exit"])
        self.assertEqual(code, 0)
        self.assertEqual(m_qt.call_count, 1)
        self.assertEqual(opened_urls, [])

        # 2) If PySide6 is unavailable, exit cleanly with error code 1 and still NEVER open a browser.
        with patch.object(ui, "_run_qt_desktop", return_value=False), \
             patch.object(ui.webbrowser, "open", side_effect=opened_urls.append):
            code_fail = ui.main(["--port", "0", "--auto-exit"])
        self.assertEqual(code_fail, 1)
        self.assertEqual(opened_urls, [])

    def test_query_pagination_offset_covers_all_rows_deterministically(self):
        # Give players equal CA so ties verify row_id ordering stability across pages.
        with closing(ui.sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE players SET ca = 100")
        base = {"scope": "all", "sort_by": "ca", "sort_dir": "desc", "columns": ["name", "ca"]}
        all_rows = self.state.query({**base, "limit": 0})["rows"]
        self.assertEqual(len(all_rows), 8)

        p1 = self.state.query({**base, "limit": 3, "offset": 0})
        p2 = self.state.query({**base, "limit": 3, "offset": 3})
        p3 = self.state.query({**base, "limit": 3, "offset": 6})
        p_empty = self.state.query({**base, "limit": 3, "offset": 99})

        self.assertEqual((p1["total_matched"], p1["returned"], p1["offset"]), (8, 3, 0))
        self.assertEqual((p2["total_matched"], p2["returned"], p2["offset"]), (8, 3, 3))
        self.assertEqual((p3["total_matched"], p3["returned"], p3["offset"]), (8, 2, 6))
        self.assertEqual((p_empty["total_matched"], p_empty["returned"], p_empty["offset"]), (8, 0, 99))
        paged_uids = [r["uid"] for page in (p1, p2, p3) for r in page["rows"]]
        self.assertEqual(paged_uids, [r["uid"] for r in all_rows])

    def test_http_pin_ephemeral_and_never_saved_to_config(self):
        settings_path = self.isolate_settings()
        disk_before = settings_path.read_text(encoding="utf-8")
        fake_win = SimpleNamespace(on_top=False, uid="master", gui=None)
        srv_ref = {
            "lock": threading.Lock(),
            "activity": {"connected": False, "last_seen": 0.0, "closing_at": None, "busy": 0},
            "win": fake_win,
            "pinned": False,
        }
        srv = ui._DaemonThreadingServer(("127.0.0.1", 0), ui.make_handler(self.state, srv_ref))
        srv_ref["srv"] = srv
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                headers = {"Content-Type": "application/json"} if body is not None else {}
                conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            st_code, init_data = req("GET", "/api/init")
            self.assertEqual(st_code, 200)
            self.assertTrue(init_data["can_pin"])
            self.assertFalse(init_data["pinned"])

            pin_code, pin_on = req("POST", "/api/pin", {"pinned": True})
            self.assertEqual(pin_code, 200)
            self.assertTrue(pin_on["pinned"])
            self.assertTrue(fake_win.on_top)

            pin_code, pin_off = req("POST", "/api/pin", {"pinned": False})
            self.assertEqual(pin_code, 200)
            self.assertFalse(pin_off["pinned"])
            self.assertFalse(fake_win.on_top)

            # Without a desktop window (browser mode), pinning reports 409 cleanly.
            srv_ref.pop("win")
            no_win_code, no_win_init = req("GET", "/api/init")
            self.assertEqual(no_win_code, 200)
            self.assertFalse(no_win_init["can_pin"])
            err_code, _ = req("POST", "/api/pin", {"pinned": True})
            self.assertEqual(err_code, 409)
            self.assertEqual(settings_path.read_text(encoding="utf-8"), disk_before)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_zoom_persists_in_last_view_and_profile_and_syncs_webview(self):
        self.isolate_settings()
        eval_calls = []
        eval_done = threading.Event()

        class _DotNetEvent:
            def __init__(self):
                self.handlers = []
            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

        fake_wv = SimpleNamespace(ZoomFactor=1.0, ZoomFactorChanged=_DotNetEvent())
        fake_form = SimpleNamespace(webview=fake_wv, InvokeRequired=False)
        fake_gui = SimpleNamespace(BrowserView=SimpleNamespace(instances={"master": fake_form}))

        def fake_eval(script):
            eval_calls.append(script)
            eval_done.set()

        fake_win = SimpleNamespace(on_top=False, uid="master", gui=fake_gui, evaluate_js=fake_eval)
        srv_ref = {
            "lock": threading.Lock(),
            "activity": {"connected": False, "last_seen": 0.0, "closing_at": None, "busy": 0},
            "win": fake_win,
            "pinned": False,
            "zoom_pct": 100,
        }
        ui._attach_zoom_listener(fake_win, srv_ref)

        srv = ui._DaemonThreadingServer(("127.0.0.1", 0), ui.make_handler(self.state, srv_ref))
        srv_ref["srv"] = srv
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def req(method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                headers = {"Content-Type": "application/json"} if body is not None else {}
                conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            self.assertEqual(req("POST", "/api/zoom", {"zoom": 10})[1]["zoom"], 25)
            self.assertEqual(req("POST", "/api/zoom", {"zoom": 999})[1]["zoom"], 300)
            self.assertEqual(req("POST", "/api/zoom", {"zoom": 125})[1]["zoom"], 125)
            self.assertAlmostEqual(fake_wv.ZoomFactor, 1.25)

            # Programmatic ZoomFactorChanged echo for 1.25 must not trigger JS bounce-back.
            for fn in fake_wv.ZoomFactorChanged.handlers:
                fn(fake_wv, None)
            self.assertEqual(eval_calls, [])

            # Native Ctrl+Wheel / shortcut zoom change must notify UI controls cleanly.
            fake_wv.ZoomFactor = 0.8
            for fn in fake_wv.ZoomFactorChanged.handlers:
                fn(fake_wv, None)
            self.assertTrue(eval_done.wait(timeout=2.0))
            self.assertIn("80", eval_calls[-1])

            # Zoom saves in last_view and in saved profiles across restarts.
            self.assertEqual(req("POST", "/api/view", {
                "client": "z1",
                "revision": 1,
                "view": {"visible": ["name", "ca"], "zoom": 85},
            })[0], 200)
            restarted = ui.AnalyzerState()
            self.addCleanup(restarted.close)
            self.assertEqual(restarted.active_view["zoom"], 85)

            self.assertEqual(req("POST", "/api/profiles/save", {
                "name": "ZoomProf",
                "overwrite": True,
                "data": {"visible": ["name", "ca"], "zoom": 130, "dwrs": self.state.config["dwrs"], "development": self.state.config["development"]},
            })[0], 200)
            loaded = req("POST", "/api/profiles/load", {"name": "ZoomProf"})[1]
            self.assertEqual(loaded["profile"]["zoom"], 130)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_multi_column_sum_sort_roles_lazy_groups_and_persistence(self):
        self.isolate_settings()
        self.state.load_save(self.path)
        # 1) Multi-role combined sum sort (desc & asc) + exact pagination parity.
        roles = ["AWB", "FB-OOP", "DLP"]
        q_desc = self.state.query({
            "scope": "all",
            "columns": ["name", "role:AWB", "role:FB-OOP", "role:DLP"],
            "roles": roles,
            "sort_by": "role:AWB",
            "sort_bys": ["role:AWB", "role:FB-OOP"],
            "sort_dir": "desc",
            "limit": 0,
        })
        sums_desc = [round(r["role_scores"]["AWB"] + r["role_scores"]["FB-OOP"], 4) for r in q_desc["rows"]]
        self.assertEqual(len(sums_desc), 8)
        self.assertEqual(sums_desc, sorted(sums_desc, reverse=True))

        q_asc = self.state.query({
            "scope": "all",
            "columns": ["name", "role:AWB", "role:FB-OOP"],
            "roles": ["AWB", "FB-OOP"],
            "sort_by": "role:AWB",
            "sort_bys": ["role:AWB", "role:FB-OOP"],
            "sort_dir": "asc",
            "limit": 0,
        })
        sums_asc = [round(r["role_scores"]["AWB"] + r["role_scores"]["FB-OOP"], 4) for r in q_asc["rows"]]
        self.assertEqual(sums_asc, sorted(sums_asc))

        # 3-role combined sum across pages matches full order deterministically.
        base3 = {
            "scope": "all",
            "columns": ["name", "role:AWB", "role:FB-OOP", "role:DLP"],
            "roles": roles,
            "sort_by": "role:AWB",
            "sort_bys": ["role:AWB", "role:FB-OOP", "role:DLP"],
            "sort_dir": "desc",
        }
        full3 = self.state.query({**base3, "limit": 0})["rows"]
        sums3 = [round(r["role_scores"]["AWB"] + r["role_scores"]["FB-OOP"] + r["role_scores"]["DLP"], 4) for r in full3]
        self.assertEqual(sums3, sorted(sums3, reverse=True))
        paged3 = [
            r["uid"]
            for off in (0, 3, 6)
            for r in self.state.query({**base3, "limit": 3, "offset": off})["rows"]
        ]
        self.assertEqual(paged3, [r["uid"] for r in full3])

        # 2) Multi-column sum across lazy groups (best_ip + dev_pct) and attributes.
        q_lazy = self.state.query({
            "scope": "all",
            "columns": ["name", "best_ip_score", "dev_pct"],
            "sort_by": "best_ip",
            "sort_bys": ["best_ip", "dev_pct"],
            "sort_dir": "desc",
            "limit": 4,
        })
        lazy_sums = [round((r["best_ip_score"] or 0.0) + (r["dev_pct"] or 0.0), 4) for r in q_lazy["rows"]]
        self.assertEqual(lazy_sums, sorted(lazy_sums, reverse=True))

        # Non-summable / bogus entries inside sort_bys are safely ignored (do not inject proj_ca).
        q_only_awb = self.state.query({
            "scope": "all",
            "columns": ["name", "role:AWB"],
            "roles": ["AWB"],
            "sort_by": "role:AWB",
            "sort_bys": ["role:AWB"],
            "sort_dir": "desc",
            "limit": 0,
        })
        q_mixed_bogus = self.state.query({
            "scope": "all",
            "columns": ["name", "role:AWB"],
            "roles": ["AWB"],
            "sort_by": "role:AWB",
            "sort_bys": ["role:AWB", "name", "not_a_real_col"],
            "sort_dir": "desc",
            "limit": 0,
        })
        self.assertEqual([r["uid"] for r in q_mixed_bogus["rows"]], [r["uid"] for r in q_only_awb["rows"]])

        # 3) sortKeys persists in last_view and saved profiles across restarts.
        self.state.remember_view({
            "client": "ms1",
            "revision": 1,
            "view": {"visible": ["name", "role:AWB", "role:FB-OOP"], "sortKey": "role:AWB", "sortKeys": ["role:AWB", "role:FB-OOP"], "sortDir": "desc"},
        })
        restarted = ui.AnalyzerState()
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.active_view["sortKeys"], ["role:AWB", "role:FB-OOP"])

        self.state.save_profile(
            "MultiSortProf",
            {
                "visible": ["name", "role:AWB", "role:FB-OOP"],
                "sortKey": "role:AWB",
                "sortKeys": ["role:AWB", "role:FB-OOP"],
                "sortDir": "asc",
                "dwrs": self.state.config["dwrs"],
                "development": self.state.config["development"],
            },
            overwrite=True,
        )
        loaded = self.state.load_profile("MultiSortProf")
        self.assertEqual(loaded["profile"]["sortKeys"], ["role:AWB", "role:FB-OOP"])
        self.assertEqual(loaded["profile"]["sortDir"], "asc")

    def test_skill_column_sorting_specific_filters_and_persistence(self):
        self.isolate_settings()
        players = self.save.players.return_value
        for person, ids in zip(players, [(), (0,), (4, 22), (0, 4, 22, 63)]):
            person.trait_bits = sum(1 << i for i in ids)
            person.traits = tuple(SimpleNamespace(raw=i) for i in ids)
        self.path.write_bytes(b"players with special skills")
        self.state.load_save(self.path)

        self.assertNotIn("display", ui.FORMULA_DEFAULTS)
        catalog = self.state.status_payload()["skills"]
        self.assertEqual(len(catalog), len(ui._TRAIT_NAMES))
        self.assertEqual([s["name"] for s in catalog], sorted((s["name"] for s in catalog), key=str.lower))
        self.assertIn({"id": 0, "name": "Runs With Ball Down Left"}, catalog)

        # Skills payload follows the Special Skills (skill_count) column rather than Name.
        name_only = self.state.query({"scope": "all", "columns": ["name"], "sort_by": "uid", "sort_dir": "asc"})["rows"]
        self.assertNotIn("skills", name_only[0])
        self.assertNotIn("skill_count", name_only[0])

        params = {"scope": "all", "columns": ["name", "skill_count"], "sort_by": "uid", "sort_dir": "asc"}
        def filtered(**bounds):
            return self.state.query({**params, "col_filters": {"skill_count": bounds}})["rows"]
        self.assertEqual([r["uid"] for r in filtered(max=0)], [1001])
        self.assertEqual([r["uid"] for r in filtered(min=1, max=2)], [1002, 1003])
        self.assertEqual([r["uid"] for r in filtered(min=3)], [1004])
        row = filtered(min=2, max=2)[0]
        self.assertEqual(row["name"], "Player 3")
        self.assertEqual(row["skill_count"], 2)
        self.assertEqual([s.lower() for s in row["skills"]], ["moves into channels", "dictates tempo"])
        for view in ("drawer", "raw", ""):
            self.assertEqual(self.state.player_detail(row["uid"], drawer=view)["skills"], row["skills"])
            self.assertEqual(self.state.player_detail(row["uid"], drawer=view)["skill_count"], 2)
        self.assertIsNone(self.state.player_detail(1005, drawer="drawer")["skills"])
        self.assertIsNone(self.state.player_detail(1005, drawer="drawer")["skill_count"])

        # Sorting by Special Skills (SS) places unavailable skills last in both directions.
        desc_rows = self.state.query({**params, "sort_by": "skill_count", "sort_dir": "desc"})["rows"]
        self.assertEqual([r["skill_count"] for r in desc_rows[:4]], [4, 2, 1, 0])
        self.assertTrue(all(r["skill_count"] is None for r in desc_rows[4:]))
        asc_rows = self.state.query({**params, "sort_by": "skill_count", "sort_dir": "asc"})["rows"]
        self.assertEqual([r["skill_count"] for r in asc_rows[:4]], [0, 1, 2, 4])
        self.assertTrue(all(r["skill_count"] is None for r in asc_rows[4:]))

        # Specific skill filtering: trait ID 0 (NUL byte), AND (default), OR (any), and combined with min/max count.
        def by_skills(skill_ids, mode=None, extra_col=None):
            adv = {"skill_ids": skill_ids}
            if mode is not None:
                adv["skill_mode"] = mode
            q = {**params, "adv_filters": adv}
            if extra_col:
                q["col_filters"] = extra_col
            return [r["uid"] for r in self.state.query(q)["rows"]]

        self.assertEqual(by_skills([0]), [1002, 1004])
        self.assertEqual(by_skills([4, 22]), [1003, 1004])
        self.assertEqual(by_skills([0, 22]), [1004])
        self.assertEqual(by_skills([0, 22], mode="any"), [1002, 1003, 1004])
        self.assertEqual(by_skills([4, 22], extra_col={"skill_count": {"min": 3}}), [1004])
        self.assertEqual(by_skills([63]), [1004])
        self.assertEqual(by_skills([True, "bad", 22]), [1003, 1004])

        # View and profile persistence for SS column and specific skill filter.
        self.state.save_profile("Traits", {
            "visible": ["name", "skill_count"],
            "col_filters": {"skill_count": {"min": "1"}},
            "adv_filters": {"skill_ids": [0, 22], "skill_mode": "any"},
        })
        loaded = self.state.load_profile("Traits")
        self.assertEqual(loaded["profile"]["visible"], ["name", "skill_count"])
        self.assertEqual(loaded["profile"]["adv_filters"], {"skill_ids": [0, 22], "skill_mode": "any"})

    def test_rank_sum_high_roles_and_low_price_across_pages(self):
        for person, value in zip(self.save.players.return_value, [0, 500, 750, 250_000, None, 5_000_000, 100, 5_000_000]):
            person.transfer_value = value
        self.path.write_bytes(b"players with transfer values")
        self.state.load_save(self.path)
        keys = ["role:AWB", "role:FB-OOP", "value"]
        dirs = dict(zip(keys, ["desc", "desc", "asc"]))
        params = {"scope": "all", "columns": ["name", "value", *keys[:2]], "sort_bys": keys,
                  "sort_dirs": dirs, "col_filters": {"ca": {"min": 93}}, "limit": 0}
        rows = self.state.query(params)["rows"]
        def rank_total(row):
            price = row["value_num"] if row["value_num"] >= 0 else float("inf")
            cheaper = sum(0 <= other["value_num"] < price for other in rows)
            return cheaper + sum(other["role_scores"][key] > row["role_scores"][key]
                                 for other in rows for key in ("AWB", "FB-OOP"))
        expected = [r["uid"] for r in sorted(rows, key=lambda r: (rank_total(r), r["uid"]))]
        self.assertEqual([r["uid"] for r in rows], expected)
        self.assertEqual(len(rows), 6)
        self.assertEqual([r["uid"] for off in (0, 2, 4)
                          for r in self.state.query({**params, "limit": 2, "offset": off})["rows"]], expected)

    def test_simplify_roles_view_and_profile_persistence(self):
        self.isolate_settings()

        # 1) HTML & JS expose the pinned dropdown checkbox and exact 10 Strict Empirical equivalence groups.
        ui_dir = Path(ui.__file__).resolve().parent / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="roleSimplifyBar"', index_html)
        self.assertLess(index_html.index('id="roleSimplifyBar"'), index_html.index('id="selectionPopList"'))
        self.assertIn('id="chkSimplifyRoles"', index_html)
        for token in ("function roleDisplayLabel(", "function toggleSimplifyRoles(", "simplify_roles:"):
            self.assertIn(token, app_js)

        group_matches = re.findall(r'members:\s*\[([^\]]+)\]', app_js)
        self.assertEqual(len(group_matches), 10)
        js_groups = [frozenset(re.findall(r'"([^"]+)"', m)) for m in group_matches]
        self.assertEqual(sum(len(g) for g in js_groups), 79)

        # Verify each JS group matches the exact equivalence classes computed by DwrsEngine(rating_mode='strict').
        rng = random.Random(123)
        sample_dicts = [
            {a: rng.randint(1, 20) for a in ATTR_LIST}
            | {"Professionalism": rng.randint(1, 20), "Sportsmanship": rng.randint(1, 20),
               "Left Foot": rng.randint(1, 20), "Right Foot": rng.randint(1, 20)}
            for _ in range(4)
        ]
        by_sig: dict[tuple[float, ...], set[str]] = {}
        for role_id in self.state.engine.valid_roles:
            sig = tuple(round(self.state.engine.evaluate_dict(d, role_id), 6) for d in sample_dicts)
            by_sig.setdefault(sig, set()).add(role_id)
        self.assertEqual(set(js_groups), {frozenset(g) for g in by_sig.values()})

        # 2) simplify_roles persists in remember_view (config.json last_view) across restarts.
        self.state.remember_view({
            "client": "sr1",
            "revision": 1,
            "view": {"visible": ["name", "role:GK-IP"], "simplify_roles": False},
        })
        restarted = ui.AnalyzerState()
        self.addCleanup(restarted.close)
        self.assertFalse(restarted.active_view["simplify_roles"])

        # 3) simplify_roles persists in save_profile / load_profile and Auto-Load across restarts.
        self.state.save_profile(
            "FullRolesStrict",
            {
                "visible": ["name", "role:BCB"],
                "simplify_roles": False,
                "dwrs": {**self.state.config["dwrs"], "rating_mode": "strict"},
                "development": self.state.config["development"],
            },
            overwrite=True,
        )
        loaded = self.state.load_profile("FullRolesStrict")
        self.assertFalse(loaded["profile"]["simplify_roles"])
        self.state.set_default_profile("FullRolesStrict")
        restarted_auto = ui.AnalyzerState()
        self.addCleanup(restarted_auto.close)
        self.assertEqual(restarted_auto.active_profile, "FullRolesStrict")
        self.assertFalse(restarted_auto.active_view["simplify_roles"])

        self.state.save_profile(
            "SimpleRolesStrict",
            {
                "visible": ["name", "role:GK-IP"],
                "simplify_roles": True,
                "dwrs": {**self.state.config["dwrs"], "rating_mode": "strict"},
                "development": self.state.config["development"],
            },
            overwrite=True,
        )
        loaded_true = self.state.load_profile("SimpleRolesStrict")
        self.assertTrue(loaded_true["profile"]["simplify_roles"])

    def test_gender_filter_from_fmsave_fields_and_persistence(self):
        self.isolate_settings()
        self.save.clubs.return_value = [
            SimpleNamespace(uid=4, name="Men Club", nation_id=2,
                            gender=SimpleNamespace(label=SimpleNamespace(name="MEN"), raw=0)),
            SimpleNamespace(uid=5, name="Women Club", nation_id=2,
                            gender=SimpleNamespace(label=SimpleNamespace(name="WOMEN"), raw=1)),
            SimpleNamespace(uid=6, name="Unknown Club", nation_id=2, gender=None),
        ]
        p1 = player(1, 10)  # Men club -> 0
        p2 = player(2, 10)  # Women club -> 1
        p2.club_uid = 5
        p2.club_name = "Women Club"
        p3 = player(3, 10)  # Loaned from women club -> 1
        p3.club_uid = 6
        p3.club_name = "Unknown Club"
        p3.loan_parent_club_uid = 5
        p4 = player(4, 10)  # Free agent with women HG club -> 1
        p4.club_uid = None
        p4.club_name = ""
        p4.home_grown_club_uids = (5,)
        p5 = player(5, 10)  # Free agent with men HG club -> 0
        p5.club_uid = None
        p5.club_name = ""
        p5.home_grown_club_uids = (4,)
        p6 = player(6, 10)  # Unaffiliated free agent -> -1
        p6.club_uid = None
        p6.club_name = ""
        p6.home_grown_club_uids = ()
        self.save.players.return_value = [p1, p2, p3, p4, p5, p6]
        self.path.write_bytes(b"gender save revision")
        self.state.load_save(self.path)

        def uids_for(gender_mode):
            q = {"scope": "all", "columns": ["name"], "sort_by": "uid", "sort_dir": "asc", "limit": 0}
            if gender_mode:
                q["adv_filters"] = {"gender_mode": gender_mode}
            return [r["uid"] for r in self.state.query(q)["rows"]]

        self.assertEqual(uids_for(""), [1001, 1005, 1006])
        self.assertEqual(uids_for("all"), [1001, 1002, 1003, 1004, 1005, 1006])
        self.assertEqual(uids_for("exclude_women"), [1001, 1005, 1006])
        self.assertEqual(uids_for("men"), [1001, 1005])
        self.assertEqual(uids_for("women"), [1002, 1003, 1004])

        # Verify UI controls and persistence in last_view + saved profiles
        ui_dir = Path(ui.__file__).resolve().parent / "ui"
        self.assertIn('id="afGender"', (ui_dir / "index.html").read_text(encoding="utf-8"))
        self.assertIn("gender_mode", (ui_dir / "app.js").read_text(encoding="utf-8"))
        self.state.save_profile("AllGenderScouting", {
            "visible": ["name", "ca"],
            "adv_filters": {"gender_mode": "all", "loan_mode": "exclude"},
        }, overwrite=True)
        loaded = self.state.load_profile("AllGenderScouting")
        self.assertEqual(loaded["profile"]["adv_filters"]["gender_mode"], "all")

    def test_player_detail_always_includes_all_10_strict_positions(self):
        self.isolate_settings()
        self.state.load_save(self.path)
        expected_labels = {"GK", "CB", "FB/WB", "DM", "CM", "WM", "WM/W", "CM/AM", "AM/W", "ST"}
        for mode in ("strict", "empirical", "legacy"):
            self.state.update_config({"dwrs": {"rating_mode": mode}})
            for view in ("drawer", "raw", ""):
                card = self.state.player_detail(1001, drawer=view)
                self.assertEqual(set(card["strict_scores"].keys()), expected_labels)

    def test_reputation_columns_query_filter_sort_rebuild_and_ui(self):
        self.isolate_settings()
        # Simulate an older save.db snapshot missing the reputation schema version.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta VALUES ('source_key', ?)",
                (ui._source_key(self.path).replace(f'"{ui._SAVE_DB_VERSION}"', '"10"', 1),),
            )

        players = self.save.players.return_value
        samples = [
            (9478, 9273, 9600, 169, 9134),
            (4809, 5000, 3150, 112, 5200),
            (2715, 3159, 3630, 118, None),   # free agent / no club reputation
            (1337, 1337, 0, 0, None),        # zero world/bucket preserved, NULL club rep
            (750, 800, 450, 69, 1600),
        ]
        for person, (curr, home, world, bucket, club_rep) in zip(players, samples):
            person.reputation = SimpleNamespace(current=curr, home=home, world=world, bucket=bucket)
            person.club_reputation = club_rep

        # Same file bytes, but _SAVE_DB_VERSION changed -> rebuilds save.db cleanly.
        self.state.load_save(self.path, include_stats=False)

        rep_cols = ["rep_current", "rep_home", "rep_world", "rep_bucket", "club_reputation"]
        rows = self.state.query({
            "scope": "all",
            "columns": ["name", *rep_cols],
            "sort_by": "uid",
            "sort_dir": "asc",
            "limit": 0,
        })["rows"]
        self.assertEqual(
            (rows[0]["rep_current"], rows[0]["rep_home"], rows[0]["rep_world"], rows[0]["rep_bucket"], rows[0]["club_reputation"]),
            (9478, 9273, 9600, 169, 9134),
        )
        self.assertEqual(
            (rows[3]["rep_current"], rows[3]["rep_home"], rows[3]["rep_world"], rows[3]["rep_bucket"], rows[3]["club_reputation"]),
            (1337, 1337, 0, 0, None),
        )
        self.assertIsNone(rows[5]["rep_current"])
        self.assertIsNone(rows[5]["club_reputation"])

        # player_detail returns all reputation fields in both full and drawer modes.
        for view in ("", "drawer", "raw"):
            detail = self.state.player_detail(1001, drawer=view)
            self.assertEqual(detail["rep_current"], 9478)
            self.assertEqual(detail["club_reputation"], 9134)

        # Sorting by club_reputation puts NULLs last in BOTH asc and desc directions.
        desc_club = self.state.query({"scope": "all", "columns": ["name", "club_reputation"], "sort_by": "club_reputation", "sort_dir": "desc"})["rows"]
        self.assertEqual([r["club_reputation"] for r in desc_club[:3]], [9134, 5200, 1600])
        self.assertTrue(all(r["club_reputation"] is None for r in desc_club[3:]))
        asc_club = self.state.query({"scope": "all", "columns": ["name", "club_reputation"], "sort_by": "club_reputation", "sort_dir": "asc"})["rows"]
        self.assertEqual([r["club_reputation"] for r in asc_club[:3]], [1600, 5200, 9134])
        self.assertTrue(all(r["club_reputation"] is None for r in asc_club[3:]))

        # Range filters work across all 5 reputation columns.
        self.assertEqual([r["uid"] for r in self.state.query({"scope": "all", "col_filters": {"rep_current": {"min": 4000, "max": 9500}}, "sort_by": "rep_current", "sort_dir": "desc"})["rows"]], [1001, 1002])
        self.assertEqual([r["uid"] for r in self.state.query({"scope": "all", "col_filters": {"rep_home": {"min": 4500}}, "sort_by": "rep_home", "sort_dir": "desc"})["rows"]], [1001, 1002])
        self.assertEqual([r["uid"] for r in self.state.query({"scope": "all", "col_filters": {"rep_world": {"max": 500}}, "sort_by": "uid", "sort_dir": "asc"})["rows"]], [1004, 1005])
        self.assertEqual([r["uid"] for r in self.state.query({"scope": "all", "col_filters": {"rep_bucket": {"min": 115}}, "sort_by": "rep_bucket", "sort_dir": "desc"})["rows"]], [1001, 1003])
        self.assertEqual([r["uid"] for r in self.state.query({"scope": "all", "col_filters": {"club_reputation": {"min": 1, "max": 6000}}, "sort_by": "club_reputation", "sort_dir": "desc"})["rows"]], [1002, 1005])

        # View & profile persistence keep reputation columns.
        self.state.save_profile("RepView", {"visible": ["name", *rep_cols], "sortKey": "rep_current", "sortDir": "desc"})
        loaded = self.state.load_profile("RepView")
        self.assertEqual(loaded["profile"]["visible"], ["name", *rep_cols])

        # Edit Columns modal exposes the Reputation category and all 5 reputation columns.
        app_js = (Path(ui.__file__).resolve().parent / "ui" / "app.js").read_text(encoding="utf-8")
        self.assertIn('"Reputation"', app_js)
        for col_key in rep_cols:
            self.assertIn(f'key:"{col_key}"', app_js)
            self.assertIn(f'"{col_key}"', app_js)

    def test_query_rebuilds_if_external_process_overwrites_shared_save_db(self):
        self.isolate_settings()
        first_path = self.path.with_name("first.fm")
        other_path = self.path.with_name("other.fm")
        first_path.write_bytes(b"first save file bytes")
        other_path.write_bytes(b"second save file bytes")
        p_first = player(1, 12)
        p_first.name = "First Save Player"
        p_second = player(2, 15)
        p_second.name = "Second Save Player"

        self.save.players.return_value = [p_first]
        self.state.load_save(first_path, include_stats=False)
        self.assertEqual([r["name"] for r in self.state.query({"scope": "all"})["rows"]], ["First Save Player"])

        # Another window/process loads a different save into the shared SAVE_DB_PATH.
        other_state = ui.AnalyzerState()
        self.addCleanup(other_state.close)
        self.save.players.return_value = [p_second]
        other_state.load_save(other_path, include_stats=False)

        # First instance must detect the mismatched save.db and reload its own save instead of serving other.fm.
        self.save.players.return_value = [p_first]
        res = self.state.query({"scope": "all"})
        self.assertEqual(res["save_path"], str(first_path))
        self.assertEqual([r["name"] for r in res["rows"]], ["First Save Player"])
        self.assertEqual(self.state.player_detail(1001)["name"], "First Save Player")

    def test_fetch_saves_endpoint_and_350ms_tooltip(self):
        self.isolate_settings()
        games_dir = self.path.parent
        older = games_dir / "older.fm"
        older.write_bytes(b"old")
        os.utime(older, (1_700_000_000, 1_700_000_000))

        srv_ref = {
            "lock": threading.Lock(),
            "activity": {"connected": False, "last_seen": 0.0, "closing_at": None, "busy": 0},
            "win": None,
            "pinned": False,
        }
        srv = ui._DaemonThreadingServer(("127.0.0.1", 0), ui.make_handler(self.state, srv_ref))
        srv_ref["srv"] = srv
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def get_saves():
                conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                conn.request("GET", "/api/saves")
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                conn.close()
                return resp.status, data

            code, before = get_saves()
            self.assertEqual(code, 200)
            self.assertNotIn("brand_new.fm", [s["name"] for s in before["saves"]])

            newer = games_dir / "brand_new.fm"
            newer.write_bytes(b"new")
            os.utime(newer, (1_900_000_000, 1_900_000_000))

            code, after = get_saves()
            self.assertEqual(code, 200)
            self.assertEqual(after["saves"][0]["name"], "brand_new.fm")
            self.assertIn("older.fm", [s["name"] for s in after["saves"]])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

        ui_dir = Path(ui.__file__).resolve().parent / "ui"
        index_html = (ui_dir / "index.html").read_text(encoding="utf-8")
        app_js = (ui_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn('id="saveDropBtn"', index_html)
        self.assertIn('id="savePop"', index_html)
        self.assertIn('onclick="toggleSavePop(event)"', index_html)
        self.assertIn('data-tip-delay="350"', index_html)
        self.assertNotIn("btnFetchSaves", index_html)
        self.assertNotIn("btnBrowseSave", index_html)
        self.assertNotIn("btnBrowseSave", app_js)
        self.assertIn("tipTarget.dataset.tipDelay", app_js)
        self.assertIn('api("/api/saves")', app_js)


if __name__ == "__main__":
    unittest.main()
