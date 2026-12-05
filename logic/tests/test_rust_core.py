from __future__ import annotations

import importlib.util
import random
import struct
import sys
import unittest
from array import array
from pathlib import Path

LOGIC_DIR = Path(__file__).resolve().parents[1]
APP_ROOT = LOGIC_DIR.parent
if str(LOGIC_DIR) not in sys.path:
    sys.path.insert(0, str(LOGIC_DIR))

from dwrs import ATTR_VEC_LEN, DwrsEngine  # noqa: E402
from parallel_eval import CancelToken, ParallelEvaluator, PlayerSlab  # noqa: E402
import rust_bridge as rb  # noqa: E402


def _make_synthetic_rows(count: int, *, non_contiguous: bool = False) -> list[tuple[int, int | None, bytes, bytes, bytes]]:
    rng = random.Random(2027)
    rows: list[tuple[int, int | None, bytes, bytes, bytes]] = []
    for i in range(1, count + 1):
        rid = (i * 3 + 5) if non_contiguous else i
        sparse = (i % 13 == 0)
        if sparse:
            avec = bytes(0 if rng.random() < 0.35 else rng.randint(1, 20) for _ in range(ATTR_VEC_LEN))
        else:
            avec = bytes(rng.randint(1, 20) for _ in range(ATTR_VEC_LEN))
        if i % 8 == 0:
            pvec = bytes([rng.randint(15, 20)] + [rng.randint(1, 4) for _ in range(13)])
        else:
            pvec = bytes([1] + [rng.randint(1, 20) for _ in range(13)])
        age = None if (i % 29 == 0) else rng.choice([15, 17, 19, 22, 26, 31, 37, 66])
        ca = rng.randint(45, 185)
        pa = rng.choice([-1, ca, ca + 4, ca + 18, ca + 42, 200])
        dblob = struct.pack(
            "<14h",
            ca,
            pa,
            ca,
            -1 if age is None else age,
            26,
            rng.randint(0, 21),
            rng.randint(0, 21),
            12,
            rng.randint(0, 21),
            rng.randint(0, 21),
            rng.randint(0, 21),
            rng.randint(0, 21),
            12,
            12,
        )
        rows.append((rid, age, avec, pvec, dblob))
    return rows


class TestRustCoreIntegration(unittest.TestCase):
    def test_native_core_loaded_and_exact_math_parity(self) -> None:
        self.assertTrue(rb.HAS_RUST_CORE, "Expected fm_rust_core native binary to load")
        defs = LOGIC_DIR / "data" / "definitions_fm27.json"
        hg = LOGIC_DIR / "data" / "harvestgreen-comparison.json"

        for non_contig in (False, True):
            slab = PlayerSlab.from_sql_rows("test", _make_synthetic_rows(600, non_contiguous=non_contig))
            pe_rs = ParallelEvaluator(prefer_rust=True)
            pe_py = ParallelEvaluator(prefer_rust=False)
            self.assertEqual(pe_rs.backend_name, "rust")
            try:
                engines = [
                    DwrsEngine(defs, hg, rating_mode="strict"),
                    DwrsEngine(defs, hg, rating_mode="empirical", role_share=0.33, gk_role_share=0.20),
                    DwrsEngine(defs, hg, rating_mode="legacy", role_share=0.33, gk_role_share=0.20),
                    DwrsEngine(
                        defs,
                        hg,
                        rating_mode="empirical",
                        custom_weights={
                            "ST": {"Finishing": -110.0, "PacAccSynergy": -75.0, "Pace": 135.0, "Weak Foot": -35.0}
                        },
                        custom_role_weights={
                            "pressing_forward": {"Work Rate": 190.0, "Aggression": -80.0, "PacAccSynergy": 55.0}
                        },
                    ),
                    DwrsEngine(
                        defs,
                        hg,
                        rating_mode="positional_blank",
                        custom_weights={"CB": {"Tackling": 140.0, "Jumping Reach": 115.0}},
                    ),
                    DwrsEngine(
                        defs,
                        hg,
                        rating_mode="role_blank",
                        custom_role_weights={"ball_playing_defender": {"Passing": 175.0, "Vision": -45.0}},
                    ),
                ]
                all_groups = {"development", "position", "best_ip", "best_oop", "pure_ip", "pure_oop"}
                dev_cfgs = [
                    {"dev_mode": "empirical", "gap_aware": False, "annual_ca_scale": 15.0, "gk_age_shift": 2.5},
                    {"dev_mode": "empirical", "gap_aware": True, "annual_ca_scale": 17.5, "gk_age_shift": 3.0},
                    {"dev_mode": "legacy", "gap_aware": False, "natural_fitness_bonus": 0.06, "injury_proneness_penalty": 0.04},
                    {"dev_mode": "legacy", "gap_aware": True, "natural_fitness_bonus": 0.08, "injury_proneness_penalty": 0.02},
                ]
                sub_idx = array("I", range(0, slab.count, 3))

                for eng in engines:
                    specs = {i: sp for i, sp in enumerate(eng.plan_specs)}
                    rs_scores = pe_rs.compute_slab_plan_scores(slab, specs)
                    py_scores = pe_py.compute_slab_plan_scores(slab, specs)
                    self.assertEqual(rs_scores.keys(), py_scores.keys())
                    for pidx in specs:
                        for rid in slab.row_ids:
                            self.assertAlmostEqual(rs_scores[pidx][rid], py_scores[pidx][rid], places=12)

                    for dcfg in dev_cfgs:
                        for targets in (None, sub_idx):
                            rd, rp, rs = pe_rs.compute_slab_groups(slab, targets, eng, dcfg, all_groups, 15)
                            pd, pp, ps = pe_py.compute_slab_groups(slab, targets, eng, dcfg, all_groups, 15)
                            self.assertEqual(rd, pd)
                            self.assertEqual(rp, pp)
                            self.assertEqual(rs, ps)

                # Cooperative cancellation token & clean worker pool release
                tok = CancelToken()
                tok.cancel()
                with self.assertRaises(InterruptedError):
                    pe_rs.compute_slab_plan_scores(slab, {0: engines[0].plan_specs[0]}, cancel=tok)
                with self.assertRaises(InterruptedError):
                    pe_rs.compute_slab_groups(slab, None, engines[0], dev_cfgs[0], all_groups, 15, cancel=tok)

                self.assertTrue(pe_rs.release_if_idle())
                self.assertFalse(pe_rs.release_if_idle())
            finally:
                pe_rs.close()
                pe_py.close()

    def test_slim_venv_bloat_is_idempotent_and_preserves_runtime(self) -> None:
        spec = importlib.util.spec_from_file_location("app_slim_test_mod", APP_ROOT / "app.py")
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        venv_dir = LOGIC_DIR / ".venv"
        if venv_dir.is_dir():
            # Running slim_venv_bloat again on an already-slimmed venv must not break required imports.
            mod.slim_venv_bloat(venv_dir, drop_pip=False)
            self.assertEqual(mod._missing_runtime_packages(Path(sys.executable)), [])

    def test_save_parser_abi_and_bidirectional_auto_fallback(self) -> None:
        import json
        import tempfile
        from unittest import mock
        import ui as core_ui

        self.assertTrue(rb.HAS_RUST_CORE)
        self.assertIsNotNone(rb._LIB)
        self.assertGreaterEqual(int(rb._LIB.fm_core_version()), rb._EXPECTED_CORE_VERSION)
        compat = rb.check_save_parser_compatibility()
        if importlib.util.find_spec("fmsave") is not None:
            self.assertTrue(compat["compatible"], f"Expected compatible Rust save decoder, got: {compat}")
        else:
            self.assertGreaterEqual(compat["core_version"], rb._EXPECTED_CORE_VERSION)
            self.assertEqual(compat["reason"], "fmsave_layout_api_changed")

        with tempfile.TemporaryDirectory() as td:
            tmp_cfg = Path(td) / "config.json"
            tmp_db = Path(td) / "save.db"
            tmp_cfg.write_text(
                json.dumps(core_ui.core_analyze.default_universal_config()),
                encoding="utf-8",
            )
            with (
                mock.patch.object(core_ui, "CONFIG_PATH", tmp_cfg),
                mock.patch.object(core_ui, "SAVE_DB_PATH", tmp_db),
            ):
                state = core_ui.AnalyzerState()
                try:
                    # 1. Default is rust
                    self.assertEqual(state.config.get("save_parser_mode"), "rust")
                    self.assertFalse(bool(state.config.get("save_parser_auto_switched")))

                    # 2. If Rust becomes outdated vs fmsave -> auto-switch to python
                    with mock.patch.object(
                        rb,
                        "check_save_parser_compatibility",
                        return_value={
                            "compatible": False,
                            "reason": "rust_outdated",
                            "detail": "Simulated layout bump in fmsave",
                            "core_version": 102,
                            "fmsave_version": "0.99.0",
                        },
                    ):
                        st_fb = state._run_startup_parser_compat_check(
                            persist=True, allow_subproc=False, check_layouts=True
                        )
                    self.assertEqual(st_fb["configured_mode"], "python")
                    self.assertEqual(st_fb["effective_mode"], "python")
                    self.assertTrue(st_fb["auto_switched"])
                    self.assertIn("Simulated layout bump", st_fb["reason"])
                    saved = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                    self.assertEqual(saved["save_parser_mode"], "python")
                    self.assertTrue(saved["save_parser_auto_switched"])

                    # 3. Vice versa: once Rust update makes it compatible again -> auto-restore rust
                    with mock.patch.object(
                        rb,
                        "check_save_parser_compatibility",
                        return_value={
                            "compatible": True,
                            "reason": "ok",
                            "detail": "Rust multi-core v103 compatible",
                            "core_version": 103,
                            "fmsave_version": "0.99.0",
                        },
                    ):
                        st_ok = state._run_startup_parser_compat_check(
                            persist=True, allow_subproc=False, check_layouts=True
                        )
                    self.assertEqual(st_ok["configured_mode"], "rust")
                    self.assertEqual(st_ok["effective_mode"], "rust")
                    self.assertFalse(st_ok["auto_switched"])
                    saved2 = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                    self.assertEqual(saved2["save_parser_mode"], "rust")
                    self.assertFalse(saved2["save_parser_auto_switched"])

                    # 4. Manual switch to python must NOT be overridden back to rust
                    state.update_config({"save_parser_mode": "python", "persist": True})
                    self.assertEqual(state.config["save_parser_mode"], "python")
                    self.assertFalse(bool(state.config.get("save_parser_auto_switched")))
                    with mock.patch.object(
                        rb,
                        "check_save_parser_compatibility",
                        return_value={
                            "compatible": True,
                            "reason": "ok",
                            "detail": "Compatible",
                            "core_version": 102,
                            "fmsave_version": "0.17.1",
                        },
                    ):
                        st_pin = state._run_startup_parser_compat_check(
                            persist=True, allow_subproc=False, check_layouts=True
                        )
                    self.assertEqual(st_pin["configured_mode"], "python")
                    self.assertEqual(st_pin["effective_mode"], "python")
                    self.assertFalse(st_pin["auto_switched"])
                finally:
                    state.close()

    def test_release_clause_extraction_extended_codes(self) -> None:
        from types import SimpleNamespace
        from save_importer import _extract_release_clause

        def _mk(raw: int, val: int, lname: str = "UNKNOWN") -> SimpleNamespace:
            return SimpleNamespace(
                kind=SimpleNamespace(label=SimpleNamespace(name=lname), raw=raw),
                value=val,
            )

        # Continental Competition Release (raw=31, Jakob Schöller case)
        rc_num, rc_info = _extract_release_clause(SimpleNamespace(clauses=[_mk(31, 8_112_696)]))
        self.assertEqual(rc_num, 8_112_696)
        self.assertEqual(rc_info, "Continental Competition Release=8112696")

        # Champions League Release (raw=27, Bassey / Colwill case)
        rc_num, rc_info = _extract_release_clause(SimpleNamespace(clauses=[_mk(27, 54_501_496)]))
        self.assertEqual(rc_num, 54_501_496)
        self.assertEqual(rc_info, "Champions League Release=54501496")

        # Active Relegation Release (raw=55) takes priority-0 minimum alongside raw=0 (Dolan / El Hilali case)
        rc_num, rc_info = _extract_release_clause(
            SimpleNamespace(clauses=[_mk(0, 111_078_192, "MINIMUM_FEE_RELEASE"), _mk(55, 27_866_306)])
        )
        self.assertEqual(rc_num, 27_866_306)
        self.assertEqual(rc_info, "Active Relegation Release=27866306|Min Fee Release=111078192")

        # Inactive Relegation Release (raw=1) stays tooltip-only (priority 2)
        rc_num, rc_info = _extract_release_clause(
            SimpleNamespace(clauses=[_mk(1, 1_288_547, "RELEGATION_RELEASE")])
        )
        self.assertIsNone(rc_num)
        self.assertEqual(rc_info, "Relegation Release=1288547")

    def test_familiarity_boost_and_custom_synergies_rust_parity(self) -> None:
        import dwrs

        self.assertTrue(rb.HAS_RUST_CORE)
        defs = LOGIC_DIR / "data" / "definitions_fm27.json"
        hg = LOGIC_DIR / "data" / "harvestgreen-comparison.json"
        slab = PlayerSlab.from_sql_rows("fam_syn", _make_synthetic_rows(120, non_contiguous=False))
        pe_rs = ParallelEvaluator(prefer_rust=True)
        pe_py = ParallelEvaluator(prefer_rust=False)
        self.assertEqual(pe_rs.backend_name, "rust")

        steep = [round((k / 19.0) ** 2.1, 6) for k in range(20)]
        flat_hi = [round((k / 19.0) ** 0.55, 6) for k in range(20)]
        custom_syns = [
            {"name": "Pressing Engine", "attrs": ["Pace", "Acceleration", "Stamina"], "pool": "outfield"},
            {"name": "FamFootMix", "attrs": ["Position Familiarity", "Weak Foot", "Finishing"], "pool": "outfield"},
            {"name": "FamAgility", "attrs": ["Position Familiarity", "Agility"], "pool": "both"},
        ]

        try:
            for mode, scope in (
                ("strict", "both"),
                ("strict", "positions"),
                ("strict", "roles"),
                ("empirical", "both"),
                ("empirical", "roles"),
                ("empirical", "positions"),
            ):
                eng = dwrs.DwrsEngine(
                    defs,
                    hg,
                    rating_mode=mode,
                    pos_familiarity_boost=30.0,
                    pos_familiarity_scope=scope,
                    custom_weights={
                        "ST": {"Position Familiarity": 0.0, "Pressing Engine": 45.0, "FamFootMix": 20.0},
                        "CB": {"Position Familiarity": 55.0},
                        "GK": {"FamAgility": 35.0},
                    },
                    custom_role_familiarity={"DLF": 75.0, "P": 0.0},
                    custom_curves={
                        "outfield": {
                            "PacAccSynergy": steep,
                            "Position Familiarity": flat_hi,
                            "Pressing Engine": steep,
                            "FamFootMix": flat_hi,
                        },
                        "gk": {"Position Familiarity": steep, "FamAgility": flat_hi},
                    },
                    custom_synergies=custom_syns,
                )

                # Verify custom synergies & extras appear in both weights and curves metadata
                c_meta = eng.attribute_curves_metadata()
                self.assertIn("PacAccSynergy", c_meta["outfield"]["attrs"])
                self.assertIn("Position Familiarity", c_meta["outfield"]["attrs"])
                self.assertIn("Pressing Engine", c_meta["outfield"]["attrs"])
                self.assertIn("FamFootMix", c_meta["outfield"]["attrs"])
                self.assertIn("FamAgility", c_meta["gk"]["attrs"])

                # Verify scope & override precedence
                if mode == "strict":
                    # ST has explicit 0.0 override -> cancels global 30.0
                    self.assertIsNone(eng.plans["P"].pos_fam_item)
                    # DLF has explicit per-role override 75.0 -> wins over ST's 0.0
                    self.assertIsNotNone(eng.plans["DLF"].pos_fam_item)
                    self.assertAlmostEqual(eng.plans["DLF"].pos_fam_item[1], 75.0, places=6)

                # Exact Rust <-> Python parity on role plans
                pidx_map = {
                    eng.role_to_plan_idx[r]: eng.plan_specs[eng.role_to_plan_idx[r]]
                    for r in ("DLF", "P", "CD", "W", "GK")
                    if r in eng.role_to_plan_idx
                }
                rs_roles = pe_rs.compute_slab_plan_scores(slab, pidx_map)
                py_roles = pe_py.compute_slab_plan_scores(slab, pidx_map)
                self.assertEqual(set(rs_roles), set(py_roles))
                for pidx in pidx_map:
                    for a, b in zip(rs_roles[pidx], py_roles[pidx]):
                        self.assertAlmostEqual(a, b, places=12)

                # Exact Rust <-> Python parity on groups
                gset = {"position", "best_ip", "best_oop", "pure_ip", "pure_oop"}
                rd, rp, rs = pe_rs.compute_slab_groups(slab, None, eng, {}, gset, 15)
                pd, pp, ps = pe_py.compute_slab_groups(slab, None, eng, {}, gset, 15)
                self.assertEqual(rd, pd)
                self.assertEqual(rp, pp)
                self.assertEqual(rs, ps)

            # Verify PacAccSynergy custom curve actually changes evaluation score!
            eng_lin = dwrs.DwrsEngine(defs, hg, rating_mode="strict")
            eng_crv = dwrs.DwrsEngine(defs, hg, rating_mode="strict", custom_curves={"outfield": {"PacAccSynergy": steep}})
            vec_mid = [12] * dwrs.ATTR_VEC_LEN
            ptup = (1,) * 13 + (20,)
            self.assertNotAlmostEqual(
                eng_lin.evaluate_vec(vec_mid, "DLF", ptup),
                eng_crv.evaluate_vec(vec_mid, "DLF", ptup),
                places=3,
            )
        finally:
            pe_rs.close()
            pe_py.close()


if __name__ == "__main__":
    unittest.main()

