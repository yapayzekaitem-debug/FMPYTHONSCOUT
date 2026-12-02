# language: Python 3.14, file: tests/test_parity.py, target: Automated Empirical (default) + Legacy ElectroHugin parity verification
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dev import compute_development  # noqa: E402
from dwrs import (  # noqa: E402
    ATTR_NAMES,
    ATTR_TO_FMSAVE,
    HIDDEN_HG_ATTRS,
    DwrsEngine,
    harvestgreen_curve,
)
from exporter_io import load_export  # noqa: E402

DEFS_PATH = ROOT / "data" / "definitions_fm27.json"
HG_PATH = ROOT / "data" / "harvestgreen-comparison.json"
EMP_PATH = ROOT / "data" / "fm27_empirical_model.json"


class _Obj:
    def __init__(self, **kw: object) -> None:
        self.__dict__.update(kw)


def _base_attrs() -> dict[str, int]:
    return {
        "one_on_ones": 10, "acceleration": 15, "aerial_reach": 10, "aggression": 10,
        "agility": 14, "anticipation": 14, "balance": 14, "bravery": 12,
        "command_of_area": 10, "concentration": 14, "composure": 14, "corners": 10,
        "crossing": 14, "decisions": 14, "determination": 15, "dribbling": 16,
        "finishing": 17, "first_touch": 16, "flair": 15, "handling": 10,
        "heading": 12, "jumping_reach": 12, "kicking": 10, "leadership": 10,
        "long_shots": 14, "marking": 8, "off_the_ball": 16, "pace": 17,
        "passing": 15, "positioning": 8, "reflexes": 10, "rushing_out": 10,
        "stamina": 15, "strength": 13, "tackling": 8, "teamwork": 13,
        "technique": 16, "throwing": 10, "vision": 15, "work_rate": 14,
        "communication": 10, "eccentricity": 10, "natural_fitness": 14,
        "free_kick_taking": 12, "long_throws": 8, "penalty_taking": 14,
        "punching": 10, "consistency": 14, "important_matches": 14,
    }


def _pos_zero() -> dict[str, int]:
    return {
        "gk": 1, "sw": 1, "dl": 1, "dc": 1, "dr": 1, "dm": 1, "ml": 1, "mc": 1,
        "mr": 1, "aml": 1, "amc": 1, "amr": 1, "stc": 1, "wbl": 1, "wbr": 1,
    }


class TestDwrsEmpiricalAndLegacy(unittest.TestCase):
    """Covers both Empirical (default ON) and Legacy ElectroHugin FM27 engines."""

    def setUp(self) -> None:
        self.engine_emp = DwrsEngine(DEFS_PATH, HG_PATH, rating_mode="empirical", include_hidden_hg=True)
        self.engine_strict = DwrsEngine(DEFS_PATH, HG_PATH, rating_mode="strict", include_hidden_hg=True)
        self.engine_emp_vis = DwrsEngine(DEFS_PATH, HG_PATH, rating_mode="empirical", include_hidden_hg=False)
        self.engine_electro = DwrsEngine(DEFS_PATH, HG_PATH, rating_mode="legacy", include_hidden_hg=False)
        self.engine_full = DwrsEngine(DEFS_PATH, HG_PATH, rating_mode="legacy", include_hidden_hg=True)

    def test_79_roles_and_attribute_mappings(self) -> None:
        self.assertEqual(DwrsEngine(DEFS_PATH, HG_PATH).rating_mode, "strict")
        for eng in (self.engine_emp, self.engine_strict, self.engine_electro):
            self.assertEqual(len(eng.valid_roles), 79)
            ip = sum(1 for r in eng.valid_roles if eng.role_phases[r] == "ip")
            oop = sum(1 for r in eng.valid_roles if eng.role_phases[r] == "oop")
            self.assertEqual(ip, 40)
            self.assertEqual(oop, 39)
            self.assertEqual(len(eng.gk_roles), 6)
        for name in ATTR_NAMES:
            self.assertIn(name, ATTR_TO_FMSAVE)
        emp_json = json.loads(EMP_PATH.read_text(encoding="utf-8"))
        self.assertEqual(set(emp_json["roles"].keys()), set(self.engine_emp.valid_roles))

    def test_strict_mode_zero_role_guesses_and_zero_t5_noise(self) -> None:
        sample = {n: 10 for n in ATTR_NAMES}
        sample.update({"Pace": 17, "Acceleration": 16, "Jumping Reach": 15, "Finishing": 18, "Dribbling": 16,
                       "Heading": 19, "Determination": 19, "Decisions": 19, "Composure": 19,
                       "First Touch": 19, "Vision": 18, "Strength": 18, "Agility": 17, "Reflexes": 18,
                       "Professionalism": 14, "Sportsmanship": 14, "Left Foot": 12, "Right Foot": 20})
        # Same stratum roles MUST produce identical scores in strict mode (even if role_share=0.5 is set).
        strict_custom = DwrsEngine(DEFS_PATH, HG_PATH, rating_mode="strict", role_share=0.5, gk_role_share=0.5)
        for eng in (self.engine_strict, strict_custom):
            self.assertAlmostEqual(eng.evaluate_dict(sample, "CFD-IP"), eng.evaluate_dict(sample, "TF"), places=9)
            self.assertAlmostEqual(eng.evaluate_dict(sample, "CFD-IP"), eng.evaluate_dict(sample, "F9"), places=9)
            self.assertAlmostEqual(eng.evaluate_dict(sample, "IF"), eng.evaluate_dict(sample, "W-OOP"), places=9)
            self.assertAlmostEqual(eng.evaluate_dict(sample, "CB-OOP"), eng.evaluate_dict(sample, "OCB"), places=9)
            self.assertAlmostEqual(eng.evaluate_dict(sample, "CB-OOP"), eng.evaluate_dict(sample, "BCB"), places=9)
            self.assertAlmostEqual(eng.evaluate_dict(sample, "GK-OOP"), eng.evaluate_dict(sample, "SK"), places=9)
            self.assertAlmostEqual(eng.evaluate_dict(sample, "GK-OOP"), eng.evaluate_dict(sample, "BGK"), places=9)
            # No T5 / unconfirmed noise in outfield or BGK/NGK
            st_attrs = {a.attr for a in eng.plans["CFD-IP"].attributes}
            for t5 in ("Heading", "Determination", "Decisions", "Composure", "Important Matches"):
                self.assertNotIn(t5, st_attrs)
            bgk_attrs = {a.attr for a in eng.plans["BGK"].attributes}
            for gk_noise in ("First Touch", "Vision", "Decisions", "Composure"):
                self.assertNotIn(gk_noise, bgk_attrs)
            fb_attrs = {a.attr for a in eng.plans["FB-OOP"].attributes}
            self.assertNotIn("Finishing", fb_attrs)
            self.assertNotIn("Vision", fb_attrs)
            dm_attrs = {a.attr for a in eng.plans["DM-OOP"].attributes}
            self.assertNotIn("Long Shots", dm_attrs)
            # Bounds still 0..100
            self.assertAlmostEqual(eng.evaluate_dict({n: 1 for n in ATTR_NAMES}, "CFD-IP"), 0.0, places=9)
            self.assertAlmostEqual(eng.evaluate_dict({n: 20 for n in ATTR_NAMES}, "CFD-IP"), 100.0, places=9)

    def test_empirical_ver4_curves_thresholds_and_strata(self) -> None:
        # Work Rate strict floor: 1->4 >= 75% of gain, and 12..20 is completely flat.
        wr_plan = self.engine_emp.plans["DLF"]
        wr_c = next(a.contributions for a in wr_plan.attributes if a.attr == "Work Rate")
        self.assertGreater((wr_c[3] - wr_c[0]) / wr_c[19], 0.75)
        self.assertAlmostEqual(wr_c[11], wr_c[19], places=9)

        # Jumping Reach rises strongly in 16..20 (NO artificial plateau at 18..20).
        jr_c = self.engine_emp.base_curves["Jumping Reach"].shape
        self.assertGreater(jr_c[19] - jr_c[17], 0.05)

        # Pressure floor: 1->4 captures >50% of gain; 16..20 nearly flat.
        pres_c = self.engine_emp.base_curves["Pressure"].shape
        self.assertGreater(pres_c[3] - pres_c[0], 0.50)
        self.assertLess(pres_c[19] - pres_c[15], 0.02)

        # Dead UI attributes have zero weight; Crossing/Flair/OffTheBall have zero positive weight.
        st_active = {a.attr for a in self.engine_emp.plans["CFD-IP"].attributes}
        for dead in ("Passing", "Marking", "Tackling", "Crossing", "Flair", "Off the Ball", "Technique"):
            self.assertNotIn(dead, st_active)

        # Pace x Acceleration synergy rewards balanced speed over one-footed speed spikes.
        base10 = {n: 10 for n in ATTR_NAMES}
        fast_pair = {**base10, "Pace": 16, "Acceleration": 16}
        skewed = {**base10, "Pace": 20, "Acceleration": 12}
        self.assertGreater(
            self.engine_emp.evaluate_dict(fast_pair, "CFD-IP"),
            self.engine_emp.evaluate_dict(skewed, "CFD-IP") - 1.0,
        )

        # Position stratification: CB values JR/Acc strongly over Finishing/Dribbling;
        # ST values Pace/Acc/JR/Finishing; DM values Acceleration over Pace.
        cb_weights = {a.attr: a.weight for a in self.engine_emp.plans["CB-IP"].attributes}
        self.assertGreater(cb_weights["Jumping Reach"], cb_weights["Pace"])
        self.assertGreater(cb_weights["Acceleration"], cb_weights["Pace"])

        dm_weights = {a.attr: a.weight for a in self.engine_emp.plans["DM-IP"].attributes}
        self.assertGreater(dm_weights["Acceleration"], dm_weights["Pace"])

        # GK empirical: Agility & Reflexes dominate; Acceleration > Concentration; Positioning/1v1/Kicking = 0.
        gk_weights = {a.attr: a.weight for a in self.engine_emp.plans["GK-OOP"].attributes}
        self.assertGreater(gk_weights["Agility"], gk_weights["Aerial Reach"] * 2.0)
        self.assertGreater(gk_weights["Reflexes"], gk_weights["Aerial Reach"] * 2.0)
        self.assertNotIn("Positioning", gk_weights)
        self.assertNotIn("One vs One", gk_weights)
        self.assertNotIn("Kicking", gk_weights)

        # Sweeper Keeper rewards Acceleration more than Line Keeper.
        sk_acc = next(a.weight for a in self.engine_emp.plans["SK"].attributes if a.attr == "Acceleration")
        lhk_acc = next(a.weight for a in self.engine_emp.plans["LHK"].attributes if a.attr == "Acceleration")
        self.assertGreater(sk_acc, lhk_acc * 3.0)

        # Empirical Professionalism/Sportsmanship low-end floor <10, flat >=10, Weak Foot flat >=12.
        pro_1 = {**base10, "Professionalism": 1, "Sportsmanship": 15, "Left Foot": 15, "Right Foot": 20}
        pro_10 = {**pro_1, "Professionalism": 10}
        pro_20 = {**pro_1, "Professionalism": 20}
        self.assertGreater(self.engine_emp.evaluate_dict(pro_10, "CFD-IP"), self.engine_emp.evaluate_dict(pro_1, "CFD-IP"))
        self.assertAlmostEqual(self.engine_emp.evaluate_dict(pro_10, "CFD-IP"), self.engine_emp.evaluate_dict(pro_20, "CFD-IP"), places=9)

        wf_12 = {**base10, "Left Foot": 12, "Right Foot": 20}
        wf_20 = {**base10, "Left Foot": 20, "Right Foot": 20}
        self.assertAlmostEqual(self.engine_emp.evaluate_dict(wf_12, "CFD-IP"), self.engine_emp.evaluate_dict(wf_20, "CFD-IP"), places=9)

        # Scale bounds: all 1 -> 0.0, all 20 -> 100.0
        worst = {n: 1 for n in ATTR_NAMES}
        best = {n: 20 for n in ATTR_NAMES}
        self.assertAlmostEqual(self.engine_emp.evaluate_dict(worst, "CFD-IP"), 0.0, places=9)
        self.assertAlmostEqual(self.engine_emp.evaluate_dict(best, "CFD-IP"), 100.0, places=9)
        self.assertAlmostEqual(self.engine_emp.evaluate_dict(worst, "GK-OOP"), 0.0, places=9)
        self.assertAlmostEqual(self.engine_emp.evaluate_dict(best, "GK-OOP"), 100.0, places=9)

    def test_electrohugin_active_curves_and_cutoff(self) -> None:
        # Matches legacy TestBuiltinRatingProfiles::definitionsAndResearch:
        active_electro = sum(1 for c in self.engine_electro.base_curves.values() if c.weight > 0.0)
        self.assertEqual(active_electro, 18)
        self.assertEqual(self.engine_electro.base_curves["Passing"].weight, 0.0)
        self.assertEqual(self.engine_electro.base_curves["Penalty Taking"].weight, 0.0)
        self.assertGreater(self.engine_electro.base_curves["Crossing"].weight, 4.0)
        self.assertGreater(self.engine_electro.base_curves["Vision"].weight, 4.0)
        for c in self.engine_electro.base_curves.values():
            c18 = c.baseline + c.weight * c.shape[17]
            c19 = c.baseline + c.weight * c.shape[18]
            c20 = c.baseline + c.weight * c.shape[19]
            self.assertAlmostEqual(c18, c19, places=12)
            self.assertAlmostEqual(c18, c20, places=12)

        active_full = sum(1 for c in self.engine_full.base_curves.values() if c.weight > 0.0)
        self.assertEqual(active_full, 21)
        for hidden_attr in HIDDEN_HG_ATTRS:
            self.assertGreater(self.engine_full.base_curves[hidden_attr].weight, 4.0)

    def test_pure_role_gk_vs_outfield_separation(self) -> None:
        base_attrs = _base_attrs()
        pos_zero = _pos_zero()
        outfield = _Obj(
            attributes=_Obj(**base_attrs),
            personality=_Obj(pressure=14, professionalism=14, sportsmanship=12),
            left_foot=14,
            right_foot=20,
            positions=_Obj(**{**pos_zero, "stc": 20}),
        )
        keeper = _Obj(
            attributes=_Obj(**{**base_attrs, "handling": 18, "reflexes": 18, "positioning": 17, "aerial_reach": 16, "one_on_ones": 17}),
            personality=_Obj(pressure=14, professionalism=14, sportsmanship=12),
            left_foot=14,
            right_foot=20,
            positions=_Obj(**{**pos_zero, "gk": 20}),
        )
        for eng in (self.engine_emp, self.engine_full):
            res_out = eng.evaluate_player(outfield, 15, include_pure=True, include_all_roles=False)
            res_gk = eng.evaluate_player(keeper, 15, include_pure=True, include_all_roles=False)
            self.assertFalse(res_out["is_gk"])
            self.assertNotIn(res_out["best_pure_ip"][0], eng.gk_roles)
            self.assertNotIn(res_out["best_pure_oop"][0], eng.gk_roles)
            self.assertTrue(res_gk["is_gk"])
            self.assertIn(res_gk["best_pure_ip"][0], eng.gk_roles)
            self.assertIn(res_gk["best_pure_oop"][0], eng.gk_roles)

            # Vector vs Dict exact parity
            vec_out = eng.player_attr_vec(outfield)
            self.assertAlmostEqual(
                eng.evaluate_vec(vec_out, "CFD-IP"),
                eng.evaluate_dict(eng.player_attr_dict(outfield), "CFD-IP"),
                places=9,
            )

    def test_goalkeeper_golden_vectors(self) -> None:
        # Exact legacy goalkeeper assertions (must stay bit-for-bit identical in legacy mode).
        def make_keeper(overrides: dict[str, int]) -> dict[str, int]:
            vals = {name: 10 for name in ATTR_NAMES}
            vals.update(overrides)
            return vals

        cases = [
            (
                make_keeper(
                    {
                        "Anticipation": 16, "Handling": 17, "Reflexes": 19, "Positioning": 17,
                        "Concentration": 15, "Communication": 16, "One vs One": 19, "Agility": 17,
                        "Aerial Reach": 15, "Command of Area": 13, "Composure": 12, "Kicking": 12,
                        "Throwing": 16, "Bravery": 17, "Decisions": 14, "Passing": 9,
                        "Rushing Out (Tendency)": 12, "Acceleration": 8,
                    }
                ),
                [76.8, 80.2, 81.5, 80.2, 81.4, 78.0],
            ),
            (
                make_keeper(
                    {
                        "Anticipation": 17, "Handling": 15, "Reflexes": 15, "Positioning": 14,
                        "Concentration": 13, "Communication": 13, "One vs One": 13, "Agility": 11,
                        "Aerial Reach": 12, "Command of Area": 13, "Composure": 17, "Kicking": 20,
                        "Throwing": 17, "Bravery": 17, "Decisions": 15, "Passing": 16,
                        "Rushing Out (Tendency)": 16, "Acceleration": 8,
                    }
                ),
                [73.6, 71.9, 69.6, 69.8, 69.4, 69.3],
            ),
            (
                make_keeper(
                    {
                        "Anticipation": 15, "Handling": 16, "Reflexes": 17, "Positioning": 17,
                        "Concentration": 14, "Communication": 10, "One vs One": 14, "Agility": 16,
                        "Aerial Reach": 16, "Command of Area": 9, "Composure": 13, "Kicking": 15,
                        "Throwing": 8, "Bravery": 11, "Decisions": 13, "Passing": 7,
                        "Rushing Out (Tendency)": 3, "Acceleration": 12,
                    }
                ),
                [68.2, 70.2, 72.0, 69.1, 72.2, 66.7],
            ),
        ]
        roles = ("BGK", "GK-IP", "NGK", "GK-OOP", "LHK", "SK")
        for player_attrs, expected in cases:
            for role, target in zip(roles, expected):
                for eng in (self.engine_electro, self.engine_full):
                    score = eng.evaluate_dict(player_attrs, role)
                    self.assertIsNotNone(score, msg=role)
                    assert score is not None
                    self.assertLess(abs(score - target), 0.05, msg=f"{role}: got {score:.4f}, expected {target}")

    def test_role_share_extremes_and_monotonicity(self) -> None:
        worst = {name: 1 for name in ATTR_NAMES}
        best = {name: 20 for name in ATTR_NAMES}
        for mode, spec_attrs in (
            ("legacy", self.engine_electro.role_weights["DLF"]["key"]),
            ("empirical", ("Dribbling", "Vision", "Strength", "Balance", "Anticipation")),
        ):
            prev = -1.0
            for share in (0.0, 0.2, 0.33, 0.5, 0.6):
                eng = DwrsEngine(DEFS_PATH, HG_PATH, rating_mode=mode, role_share=share, include_hidden_hg=False)
                worst_score = eng.evaluate_dict(worst, "DLF")
                best_score = eng.evaluate_dict(best, "DLF")
                assert worst_score is not None and best_score is not None
                self.assertAlmostEqual(worst_score, 0.0, places=9)
                self.assertAlmostEqual(best_score, 100.0, places=9)
                specialist = {name: 10 for name in ATTR_NAMES}
                for k in spec_attrs:
                    specialist[k] = 18
                val = eng.evaluate_dict(specialist, "DLF")
                assert val is not None
                self.assertGreater(val, prev)
                prev = val


class TestDevAndExport(unittest.TestCase):
    def test_empirical_and_legacy_dev_modes(self) -> None:
        with open(ROOT / "config.json", encoding="utf-8") as f:
            cfg = json.load(f)["development"]

        self.assertEqual(cfg.get("dev_mode"), "empirical")
        self.assertEqual(cfg.get("injury_proneness_penalty"), 0)
        self.assertIs(cfg.get("gap_aware"), False)

        pos_out = _Obj(**{**_pos_zero(), "stc": 20})
        pos_gk = _Obj(**{**_pos_zero(), "gk": 20})

        def make_player(age: int, ca: int, pa: int, prof: int, inj: int = 5, wr: int = 12, is_gk: bool = False) -> _Obj:
            return _Obj(
                age=age,
                ability=_Obj(current=ca, potential=pa, potential_range_code=None),
                personality=_Obj(professionalism=prof, ambition=15, pressure=12),
                attributes=_Obj(determination=15, work_rate=wr, natural_fitness=14, injury_proneness=inj, consistency=12, important_matches=12),
                positions=pos_gk if is_gk else pos_out,
            )

        # Empirical mode checks (default gap_aware=False keeps dev_pct distinct from ga_dev_pct):
        high_prof = compute_development(make_player(18, 110, 160, 19), cfg)
        low_prof = compute_development(make_player(18, 110, 160, 4), cfg)
        older = compute_development(make_player(26, 110, 160, 19), cfg)
        capped = compute_development(make_player(18, 160, 160, 19), cfg)
        high_inj = compute_development(make_player(18, 110, 160, 19, inj=20), cfg)
        low_inj = compute_development(make_player(18, 110, 160, 19, inj=1), cfg)
        low_wr = compute_development(make_player(18, 110, 160, 19, wr=2), cfg)
        high_wr = compute_development(make_player(18, 110, 160, 19, wr=20), cfg)

        self.assertGreater(high_prof.dev_probability, low_prof.dev_probability)
        self.assertGreater(high_prof.dev_probability, older.dev_probability)
        self.assertEqual(capped.dev_probability, 0.0)
        self.assertEqual(capped.projected_ca, 160.0)

        # STRICT constraint: Injury Proneness has ZERO impact in Empirical mode (Dev% AND GADev%), even if config had penalty!
        even_with_inj_cfg = {**cfg, "injury_proneness_penalty": 0.4}
        p_hi_inj = compute_development(make_player(18, 110, 160, 19, inj=20), even_with_inj_cfg)
        p_lo_inj = compute_development(make_player(18, 110, 160, 19, inj=1), even_with_inj_cfg)
        self.assertEqual(p_hi_inj.dev_probability, p_lo_inj.dev_probability)
        self.assertEqual(p_hi_inj.ga_dev_probability, p_lo_inj.ga_dev_probability)
        self.assertEqual(high_inj.dev_probability, low_inj.dev_probability)
        self.assertEqual(high_inj.ga_dev_probability, low_inj.ga_dev_probability)
        # Work Rate excluded in Empirical mode
        self.assertEqual(low_wr.dev_probability, high_wr.dev_probability)
        self.assertEqual(low_wr.ga_dev_probability, high_wr.ga_dev_probability)
        # Goalkeepers age slower (+2.5yr window shift)
        gk_25 = compute_development(make_player(25, 130, 155, 16, is_gk=True), cfg)
        st_25 = compute_development(make_player(25, 130, 155, 16, is_gk=False), cfg)
        self.assertGreater(gk_25.dev_probability, st_25.dev_probability)
        self.assertGreater(gk_25.ga_dev_probability, st_25.ga_dev_probability)

        # Default (gap_aware=False): Dev% does NOT scale by gap, while GADev% DOES scale by gap!
        small_24 = compute_development(make_player(24, 170, 175, 18), cfg)
        huge_24 = compute_development(make_player(24, 100, 175, 18), cfg)
        self.assertEqual(small_24.dev_probability, huge_24.dev_probability)
        self.assertGreater(small_24.ga_dev_probability, huge_24.ga_dev_probability)
        self.assertNotEqual(huge_24.dev_probability, huge_24.ga_dev_probability)

        # When gap_aware=True, Dev% equals GADev% and respects gap size.
        gap_cfg = {**cfg, "gap_aware": True}
        small_24_ga = compute_development(make_player(24, 170, 175, 18), gap_cfg)
        huge_24_ga = compute_development(make_player(24, 100, 175, 18), gap_cfg)
        self.assertEqual(small_24_ga.dev_probability, small_24_ga.ga_dev_probability)
        self.assertGreater(small_24_ga.dev_probability, huge_24_ga.dev_probability)
        teen_same_ca_hi_pa = compute_development(make_player(17, 100, 180, 18), gap_cfg)
        teen_same_ca_lo_pa = compute_development(make_player(17, 100, 140, 18), gap_cfg)
        self.assertGreater(teen_same_ca_hi_pa.projected_ca, teen_same_ca_lo_pa.projected_ca)

        # Legacy mode toggle-back still works identically to original behavior:
        leg_cfg = {**cfg, "dev_mode": "legacy", "gap_aware": False, "det_weight": 0.15, "work_rate_weight": 0.10}
        small_off = compute_development(make_player(24, 170, 175, 18), leg_cfg)
        huge_off = compute_development(make_player(24, 100, 175, 18), leg_cfg)
        self.assertEqual(small_off.dev_probability, huge_off.dev_probability)
        leg_wr_lo = compute_development(make_player(18, 110, 160, 18, wr=2), leg_cfg)
        leg_wr_hi = compute_development(make_player(18, 110, 160, 18, wr=20), leg_cfg)
        self.assertGreater(leg_wr_hi.dev_probability, leg_wr_lo.dev_probability)

    def test_export_csv_and_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_csv = Path(tmp) / "test.csv"
            p_csv.write_text("Unique ID;Name;Transfer Interest\n27128912;Andreas Skov Olsen;Interested\n", encoding="utf-8-sig")
            res_csv = load_export(p_csv)
            self.assertEqual(res_csv.uids, {27128912})
            self.assertEqual(res_csv.rows_by_uid[27128912]["Transfer Interest"], "Interested")

            p_html = Path(tmp) / "test.html"
            p_html.write_text("<table><tr><th>UID</th><th>Name</th></tr><tr><td>59061760</td><td>Eldor</td></tr></table>", encoding="utf-8")
            res_html = load_export(p_html)
            self.assertEqual(res_html.uids, {59061760})


if __name__ == "__main__":
    unittest.main(verbosity=2)
