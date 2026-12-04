# language: Python 3.11+, file: logic/tests/test_qt_ui.py, target: Headless PySide6 UI smoke & feature-parity tests plus app.py preflight and logic/views verification
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

LOGIC_DIR = Path(__file__).resolve().parents[1]
APP_ROOT = LOGIC_DIR.parent
if str(LOGIC_DIR) not in sys.path:
    sys.path.insert(0, str(LOGIC_DIR))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

import setup_helper
import ui as core_ui
from qt_ui.columns import BASE_COLS, build_col_catalog, format_height, parse_height_bound
from qt_ui.dialogs import ColumnsDialog, ConfigsDialog, QuickFiltersDialog, SetupWizardDialog, UpdatesDialog
from qt_ui.drawer import PlayerDrawer
from qt_ui.main_window import ScoutMainWindow
from qt_ui.settings_dialog import SettingsDialog
from qt_ui.table_model import ROLE_CELL_KIND, PlayerTableModel
from qt_ui.theme import build_qss, resolve_palette


def _qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(["test_qt_ui"])
    return app


class QtUiParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _qt_app()

    def test_views_folder_and_readme_present(self) -> None:
        uid_view = LOGIC_DIR / "views" / setup_helper.UID_VIEW_FILENAME
        self.assertTrue(uid_view.is_file(), f"Missing UID view at {uid_view}")
        self.assertEqual(setup_helper.UID_VIEW_SRC.resolve(), uid_view.resolve())

        readme = APP_ROOT / "README.md"
        self.assertTrue(readme.is_file(), "Missing root README.md next to app.py")
        txt = readme.read_text(encoding="utf-8")
        self.assertIn("https://www.python.org/downloads/", txt)
        self.assertIn("Add python.exe to PATH", txt)

    def test_app_py_preflight_checks_version_venv_and_pip(self) -> None:
        spec = importlib.util.spec_from_file_location("app_launcher_mod", APP_ROOT / "app.py")
        self.assertIsNotNone(spec)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Current Python 3.11+ with venv & pip passes preflight cleanly.
        with patch.object(mod, "_show_error") as m_err:
            self.assertTrue(mod._preflight_host_python())
            m_err.assert_not_called()

        # Older Python fails with clear message.
        with patch.object(mod, "_show_error") as m_err, patch.object(sys, "version_info", (3, 9, 0)):
            self.assertFalse(mod._preflight_host_python())
            self.assertIn("3.11", m_err.call_args[0][1])

        # Missing pip & ensurepip fails with clear message.
        def _no_pip(name: str):
            return None if name in ("pip", "ensurepip") else object()

        with patch.object(mod, "_show_error") as m_err, patch.object(importlib.util, "find_spec", side_effect=_no_pip):
            self.assertFalse(mod._preflight_host_python())
            self.assertIn("pip", m_err.call_args[0][0].lower())

        # Missing runtime package detection on current .venv reports zero missing & healthy venv.
        self.assertTrue(mod._venv_is_healthy(Path(sys.executable)))
        self.assertEqual(mod._missing_runtime_packages(Path(sys.executable)), [])

        # Minimum version enforcement from requirements.txt catches outdated packages.
        mins = mod._required_min_versions()
        self.assertGreaterEqual(mins.get("fmsave", (0,)), (0, 14, 7))
        self.assertGreaterEqual(mins.get("PySide6-Essentials", (0,)), (6, 7, 0))
        with patch.object(mod, "_required_min_versions", return_value={"fmsave": (99, 0, 0)}):
            missing_ver, errs_ver = mod._probe_runtime_packages(Path(sys.executable))
            self.assertIn("fmsave", missing_ver)
            self.assertIn("99.0.0", errs_ver.get("fmsave", ""))

        # Windows VC++ Redistributable DLL load error detection surfaces VC++ link clearly.
        if os.name == "nt":
            dll_err = {"PySide6.QtWidgets": "ImportError: DLL load failed while importing QtWidgets"}
            self.assertTrue(mod._looks_like_windows_vcredist_error(dll_err))
            with patch.object(mod, "_venv_is_healthy", return_value=True), \
                 patch.object(mod, "_probe_runtime_packages", return_value=(["PySide6-Essentials"], dll_err)), \
                 patch.object(mod, "_show_error") as m_err:
                self.assertIsNone(mod._ensure_environment())
                self.assertIn("vc_redist", m_err.call_args[0][1])

        # Broken / moved .venv directory triggers clean automatic rebuild instead of crashing.
        with tempfile.TemporaryDirectory() as tmp:
            fake_venv = Path(tmp) / ".venv"
            (fake_venv / "Scripts").mkdir(parents=True)
            (fake_venv / "Scripts" / "python.exe").write_text("broken", encoding="utf-8")
            with patch.object(mod, "VENV_DIR", fake_venv), \
                 patch.object(mod, "_create_fresh_venv", return_value=(Path(sys.executable), Path(sys.executable))) as m_create:
                res = mod._ensure_environment()
                self.assertIsNotNone(res)
                self.assertFalse(fake_venv.exists())
                m_create.assert_called_once()

    def test_table_model_formatting_and_oled_theme(self) -> None:
        pal = resolve_palette({"theme": "oled"})
        self.assertEqual(pal["key"], "oled")
        self.assertEqual(pal["bg"], "#040608")
        qss = build_qss(pal, 100)
        self.assertIn("#040608", qss)

        all_cols, by_key = build_col_catalog([{"id": "CF", "name": "Centre Forward", "phase": "ip"}])
        cols = [by_key["name"], by_key["nation"], by_key["value"], by_key["best_ip_score"], by_key["attr:Pace"], by_key["attr:Finishing"]]
        model = PlayerTableModel()
        model.set_theme_context(pal, currency="EUR", eur_rate=1.18, simplify_roles=False)
        model.set_columns_and_rows(cols, [
            {
                "uid": 1001,
                "name": "Test Wonderkid",
                "nation": "Germany",
                "nation_keys": ["DE"],
                "value_num": 15_000_000,
                "best_ip_role": "CF",
                "best_ip_score": 81.4,
                "attrs": {"Pace": 20, "Finishing": "14-17"},
                "is_masked": False,
            }
        ])
        self.assertEqual(model.rowCount(), 1)
        self.assertEqual(model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole), "Test Wonderkid")
        self.assertEqual(model.data(model.index(0, 1), ROLE_CELL_KIND), "flag")
        self.assertIn("€", model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole))
        self.assertEqual(model.data(model.index(0, 3), ROLE_CELL_KIND), "role_pill")
        self.assertEqual(model.data(model.index(0, 4), ROLE_CELL_KIND), "stat20")
        self.assertEqual(model.data(model.index(0, 5), ROLE_CELL_KIND), "masked")
        self.assertEqual(format_height(192, "cm"), "192 cm")
        self.assertEqual(format_height(192, "ft"), "6'4\"")
        self.assertAlmostEqual(parse_height_bound("6'2\"", "ft"), 188.0, places=0)
        self.assertAlmostEqual(parse_height_bound("185", "cm"), 185.0, places=0)

    def test_main_window_and_all_dialogs_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_p = tmp_p / "config.json"
            import json
            cfg_p.write_text(json.dumps({
                "dwrs": core_ui.FORMULA_DEFAULTS["dwrs"],
                "development": core_ui.FORMULA_DEFAULTS["development"],
                "currency": "EUR",
                "eur_per_gbp": 1.18,
                "ui": core_ui.UI_THEME_DEFAULTS,
                "privacy": core_ui.PRIVACY_DEFAULTS,
            }), encoding="utf-8")
            prof_d = tmp_p / "profiles"
            qf_d = tmp_p / "quick_filters"
            w_d = tmp_p / "weighings"
            games_d = tmp_p / "FM27" / "games"
            games_d.mkdir(parents=True)

            with patch.object(core_ui, "CONFIG_PATH", cfg_p), \
                 patch.object(core_ui, "PROFILES_DIR", prof_d), \
                 patch.object(core_ui, "QUICK_FILTERS_DIR", qf_d), \
                 patch.object(core_ui, "EXPORTED_WEIGHINGS_DIR", w_d):
                state = core_ui.AnalyzerState(save_override=None)
                state.config["games_dir"] = str(games_d)
                state.config["initialized"] = True
                try:
                    # 1. MainWindow instantiates cleanly + Target Roles insert right after Name
                    win = ScoutMainWindow(state, self.app)
                    self.assertEqual(win.windowTitle(), "FMPYTHONSCOUT")
                    self.assertEqual(win.width_mode, "fit")
                    self.assertTrue(win.drawer_raw_mode)
                    self.assertGreaterEqual(win.cb_currency.count(), 44)
                    win.target_roles = ["AM-OOP", "WM", "CFD-IP"]
                    eff_keys = [c.key for c in win._effective_columns()]
                    # Newly added Target Role columns must always append to the far right (never beside Name)
                    self.assertEqual(eff_keys[0], "name")
                    self.assertEqual(eff_keys[-3:], ["role:AM-OOP", "role:WM", "role:CFD-IP"])
                    win.target_roles = []

                    # 2. SettingsDialog status pill, negative pos weights, curve badges, & Set All to 0 controls
                    st = state.status_payload()
                    sdlg = SettingsDialog(state, st, win._palette, win)
                    self.assertEqual(sdlg.status_pill.text(), "Using default FM27 Positional — no custom changes made")
                    self.assertTrue(sdlg.role_share_box.isHidden())
                    self.assertTrue(sdlg.legacy_box.isHidden())
                    sdlg._set_combo_data(sdlg.cb_rating_mode, "empirical")
                    self.assertEqual(sdlg.status_pill.text(), "Using default FM27 Positional + Role Mix — no custom changes made")
                    self.assertFalse(sdlg.role_share_box.isHidden())
                    self.assertTrue(sdlg.legacy_box.isHidden())
                    self.assertEqual(sdlg.lbl_role_share_badge.text(), "1.00× (Normal 1:1)")
                    self.assertEqual(sdlg.lbl_gk_role_share_badge.text(), "1.00× (Normal 1:1)")
                    self.assertIn("Normal 1:1", sdlg.sp_role_share.toolTip())
                    sdlg.sl_role_share.setValue(0)
                    self.assertEqual(sdlg.lbl_role_share_badge.text(), "Off (No Tilts)")
                    sdlg.sl_role_share.setValue(66)
                    self.assertAlmostEqual(sdlg.sp_role_share.value(), 0.66, places=2)
                    self.assertEqual(sdlg.lbl_role_share_badge.text(), "2.00× (Max)")
                    self.assertIn("tilt scale 2.00×", sdlg.status_pill.text())
                    sdlg._reset_role_shares_1to1()
                    self.assertAlmostEqual(sdlg.sp_role_share.value(), 0.33, places=2)
                    self.assertEqual(sdlg.lbl_role_share_badge.text(), "1.00× (Normal 1:1)")
                    sdlg._set_combo_data(sdlg.cb_rating_mode, "legacy")
                    self.assertFalse(sdlg.role_share_box.isHidden())
                    self.assertFalse(sdlg.legacy_box.isHidden())
                    self.assertEqual(sdlg.lbl_role_share_badge.text(), "33% role")
                    sdlg._set_combo_data(sdlg.cb_rating_mode, "empirical")

                    # Curves list: live badges for preset, power, single point, Set All to 0, and Reset
                    from qt_ui.settings_dialog import _ROLE_CHANGE_BADGE
                    sdlg._apply_curve_preset("steep")
                    it0 = sdlg.curve_list.currentItem()
                    self.assertEqual(it0.data(_ROLE_CHANGE_BADGE), "Elite Steep")
                    self.assertIn("Outfield (1)", sdlg.btn_pool_out.text())
                    sdlg._on_power_slider(180)
                    self.assertEqual(it0.data(_ROLE_CHANGE_BADGE), "Pow 1.80")
                    sdlg._zero_selected_curve()
                    self.assertEqual(it0.data(_ROLE_CHANGE_BADGE), "All 0")
                    self.assertTrue(all(sp.value() == 0.0 for sp in sdlg._curve_spins))
                    sdlg._reset_selected_curve()
                    self.assertEqual(it0.data(_ROLE_CHANGE_BADGE), "")
                    self.assertEqual(sdlg.btn_pool_out.text(), "Outfield")

                    # Positional weights: Set All to 0 + negative values (-25.0)
                    sdlg._switch_weight_mode("pos")
                    sdlg._zero_current_weight_target()
                    cur_gid = sdlg.cb_weight_target.currentData()
                    self.assertIn("All 0", sdlg.cb_weight_target.currentText())
                    sdlg._set_pos_weight(cur_gid, "Aggression", -25.0, 0.0)
                    self.assertEqual(sdlg.custom_weights[cur_gid]["Aggression"], -25.0)
                    self.assertIn("-25", sdlg.cb_weight_target.currentText())
                    sdlg._reset_current_weight_target()
                    self.assertNotIn(cur_gid, sdlg.custom_weights)

                    # Role tilts: Set All to 0 + Reset
                    sdlg._switch_weight_mode("role")
                    cur_rid = sdlg.cb_weight_target.currentData()
                    sdlg._zero_current_weight_target()
                    sdlg._reset_current_weight_target()
                    self.assertNotIn(cur_rid, sdlg.custom_role_mods)

                    # Dev Age: Set All to 0 + Reset
                    sdlg._zero_dev_age_curve()
                    self.assertTrue(all(sp.value() == 0.0 for sp in sdlg._age_spins.values()))
                    sdlg._reset_dev_age_curve()
                    self.assertGreater(sdlg._age_spins["18"].value(), 0.5)
                    sdlg.close()

                    # 3. SetupWizardDialog Step 2 auto-installs 1-column UID view into FM27 views folder
                    setup_dlg = SetupWizardDialog(state, state.setup_payload(), win)
                    self.assertIn("UID View", setup_dlg.tabs.tabText(1))
                    with patch("qt_ui.dialogs.QMessageBox.information"):
                        setup_dlg._auto_install_uid_view()
                    installed_view = tmp_p / "FM27" / "views" / setup_helper.UID_VIEW_FILENAME
                    self.assertTrue(installed_view.is_file())
                    setup_dlg.close()

                    # 4. QuickFiltersDialog saves & loads Quick Filter Filters
                    qfdlg = QuickFiltersDialog(
                        state,
                        adv_filters={"gender_mode": "exclude_women"},
                        qf_fields={"age_max": "21"},
                        scope="all",
                        pos_str="",
                        skills_catalog=st.get("skills", []),
                        privacy=st["config"].get("privacy", {}),
                        currency="EUR",
                        parent=win,
                    )
                    state.save_quick_filter("U21 Gems", qfdlg._collect_current(), overwrite=True)
                    qfdlg._refresh_saved_list()
                    self.assertEqual(qfdlg.cb_saved.itemData(0), "U21 Gems")
                    qfdlg.close()

                    # 5. Columns, Configs, Updates dialogs & PlayerDrawer open cleanly
                    cdlg = ColumnsDialog(win.all_cols, win.visible_keys, privacy={}, simplify_roles=False, parent=win)
                    cdlg.close()
                    cfgdlg = ConfigsDialog(state, win._current_view_snapshot, win)
                    cfgdlg.close()
                    udlg = UpdatesDialog(state, win)
                    udlg.close()

                    drawer = PlayerDrawer(win)
                    drawer.set_context(palette=win._palette, currency="EUR", eur_rate=1.18, privacy={}, roles=st["roles"], wage_period="weekly")
                    drawer.show_player({
                        "uid": 999,
                        "name": "Drawer Test Player",
                        "age": 19,
                        "club": "Test FC",
                        "positions": "ST",
                        "ca": 132,
                        "pa": 176,
                        "value_num": 10_000_000,
                        "wage_wk_num": 50_000,
                        "wage_yr_num": 2_600_000,
                        "nation_keys": ["TR"],
                        "attrs": {"Finishing": 17, "Pace": 18, "Determination": 16},
                        "strict_scores": {"ST": 79.2, "AM/W": 74.5},
                        "all_scores": {"CF": 79.2},
                        "skills": ["Places Shots"],
                        "extra": {"Scout Rec": "A+"},
                    }, None, raw_mode=False)
                    self.assertEqual(drawer.title_lbl.text(), "Drawer Test Player")
                    # Wage period auto-remembers globally regardless of saving/loading config profiles!
                    state.set_drawer_wage_period("monthly")
                    self.assertEqual(state.get_drawer_wage_period(), "monthly")
                    state.save_profile("TestProf", win._current_view_snapshot(), overwrite=True)
                    state.set_drawer_wage_period("weekly")
                    state.load_profile("TestProf")
                    self.assertEqual(state.get_drawer_wage_period(), "weekly")
                    # Separate Browse… button next to saves dropdown (no __browse__ item inside combo)
                    self.assertTrue(hasattr(win, "btn_browse_save"))
                    self.assertEqual(win.btn_browse_save.text(), "Browse…")
                    combo_data = [win.cb_save.itemData(i) for i in range(win.cb_save.count())]
                    self.assertNotIn("__browse__", combo_data)
                    self.assertTrue(Path(win._default_save_browse_dir()).exists())
                    drawer._on_close()
                    win.close()
                finally:
                    state.close()


if __name__ == "__main__":
    unittest.main()
