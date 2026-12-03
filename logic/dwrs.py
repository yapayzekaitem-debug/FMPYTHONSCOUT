# language: Python 3.14, file: dwrs.py, target: FM27 self-contained DWRS + Empirical 79-role rating engine
# Supports both "empirical" (late-Nov FM27 ver4 / 484k / 284k GK / Study 27 model, default ON)
# and "legacy" (original ElectroHugin/FM-Player-Analyzer 4-knot port).
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property
from operator import attrgetter
from pathlib import Path
from typing import Any

from fast_kernels import compile_plan_offset_eval

# Canonical 47 visible attributes from Constants.cpp + 3 hidden HG attributes.
ATTR_NAMES: tuple[str, ...] = (
    "One vs One",
    "Acceleration",
    "Aerial Reach",
    "Aggression",
    "Agility",
    "Anticipation",
    "Balance",
    "Bravery",
    "Command of Area",
    "Concentration",
    "Composure",
    "Corners",
    "Crossing",
    "Decisions",
    "Determination",
    "Dribbling",
    "Finishing",
    "First Touch",
    "Flair",
    "Handling",
    "Heading",
    "Jumping Reach",
    "Kicking",
    "Leadership",
    "Long Shots",
    "Marking",
    "Off the Ball",
    "Pace",
    "Passing",
    "Positioning",
    "Reflexes",
    "Rushing Out (Tendency)",
    "Stamina",
    "Strength",
    "Tackling",
    "Teamwork",
    "Technique",
    "Throwing",
    "Vision",
    "Work Rate",
    "Communication",
    "Eccentricity",
    "Natural Fitness",
    "Free Kick Taking",
    "Long Throws",
    "Penalty Taking",
    "Punching",
    "Consistency",
    "Important Matches",
    "Pressure",
)

HIDDEN_HG_ATTRS: frozenset[str] = frozenset(
    {"Consistency", "Important Matches", "Pressure"}
)

HIDDEN_EMPIRICAL_ATTRS: frozenset[str] = frozenset(
    {"Consistency", "Important Matches", "Pressure", "Professionalism", "Sportsmanship"}
)

GK_ATTR_NAMES: frozenset[str] = frozenset(
    {
        "Handling",
        "Aerial Reach",
        "Command of Area",
        "Communication",
        "Kicking",
        "Throwing",
        "One vs One",
        "Reflexes",
        "Eccentricity",
        "Rushing Out (Tendency)",
        "Punching",
    }
)

# ElectroHugin FM27 GK match-stat weights (BuiltinRatingProfiles.cpp, legacy mode).
GOALKEEPER_WEIGHTS: dict[str, float] = {
    "Anticipation": 12.0,
    "Handling": 12.0,
    "Reflexes": 12.0,
    "Positioning": 12.0,
    "Concentration": 8.0,
    "Communication": 8.0,
    "One vs One": 8.0,
    "Agility": 8.0,
    "Aerial Reach": 4.0,
    "Command of Area": 4.0,
    "Composure": 4.0,
    "Kicking": 2.0,
    "Throwing": 2.0,
    "Bravery": 2.0,
    "Decisions": 2.0,
}

# Mapping from FM27 canonical attribute name to (fmsave_container, field_name).
ATTR_TO_FMSAVE: dict[str, tuple[str, str]] = {
    "One vs One": ("attributes", "one_on_ones"),
    "Acceleration": ("attributes", "acceleration"),
    "Aerial Reach": ("attributes", "aerial_reach"),
    "Aggression": ("attributes", "aggression"),
    "Agility": ("attributes", "agility"),
    "Anticipation": ("attributes", "anticipation"),
    "Balance": ("attributes", "balance"),
    "Bravery": ("attributes", "bravery"),
    "Command of Area": ("attributes", "command_of_area"),
    "Concentration": ("attributes", "concentration"),
    "Composure": ("attributes", "composure"),
    "Corners": ("attributes", "corners"),
    "Crossing": ("attributes", "crossing"),
    "Decisions": ("attributes", "decisions"),
    "Determination": ("attributes", "determination"),
    "Dribbling": ("attributes", "dribbling"),
    "Finishing": ("attributes", "finishing"),
    "First Touch": ("attributes", "first_touch"),
    "Flair": ("attributes", "flair"),
    "Handling": ("attributes", "handling"),
    "Heading": ("attributes", "heading"),
    "Jumping Reach": ("attributes", "jumping_reach"),
    "Kicking": ("attributes", "kicking"),
    "Leadership": ("attributes", "leadership"),
    "Long Shots": ("attributes", "long_shots"),
    "Marking": ("attributes", "marking"),
    "Off the Ball": ("attributes", "off_the_ball"),
    "Pace": ("attributes", "pace"),
    "Passing": ("attributes", "passing"),
    "Positioning": ("attributes", "positioning"),
    "Reflexes": ("attributes", "reflexes"),
    "Rushing Out (Tendency)": ("attributes", "rushing_out"),
    "Stamina": ("attributes", "stamina"),
    "Strength": ("attributes", "strength"),
    "Tackling": ("attributes", "tackling"),
    "Teamwork": ("attributes", "teamwork"),
    "Technique": ("attributes", "technique"),
    "Throwing": ("attributes", "throwing"),
    "Vision": ("attributes", "vision"),
    "Work Rate": ("attributes", "work_rate"),
    "Communication": ("attributes", "communication"),
    "Eccentricity": ("attributes", "eccentricity"),
    "Natural Fitness": ("attributes", "natural_fitness"),
    "Free Kick Taking": ("attributes", "free_kick_taking"),
    "Long Throws": ("attributes", "long_throws"),
    "Penalty Taking": ("attributes", "penalty_taking"),
    "Punching": ("attributes", "punching"),
    "Consistency": ("attributes", "consistency"),
    "Important Matches": ("attributes", "important_matches"),
    "Pressure": ("personality", "pressure"),
}

# Ordered tuple of all 50 canonical display attributes for SQLite/UI column indexing.
ATTR_LIST: tuple[str, ...] = tuple(ATTR_TO_FMSAVE.keys())
ATTR_INDEX: dict[str, int] = {name: i for i, name in enumerate(ATTR_LIST)}
ATTR_FMSAVE_SPECS: tuple[tuple[str, str], ...] = tuple(ATTR_TO_FMSAVE[name] for name in ATTR_LIST)

# Extra empirical slots appended at bytes 50..53 of player attr_vec (leaving 0..49 untouched).
VEC_IDX_PROF = 50
VEC_IDX_SPORT = 51
VEC_IDX_LEFT_FOOT = 52
VEC_IDX_RIGHT_FOOT = 53
ATTR_VEC_LEN = 54

_IDX_PACE = ATTR_INDEX["Pace"]
_IDX_ACC = ATTR_INDEX["Acceleration"]

# Canonical FM27 position keys in definitions_fm27.json -> fmsave Positions field.
POSITION_TO_FMSAVE: tuple[tuple[str, str], ...] = (
    ("GK", "gk"),
    ("D (C)", "dc"),
    ("D (L)", "dl"),
    ("D (R)", "dr"),
    ("WB (L)", "wbl"),
    ("WB (R)", "wbr"),
    ("DM", "dm"),
    ("M (C)", "mc"),
    ("M (L)", "ml"),
    ("M (R)", "mr"),
    ("AM (C)", "amc"),
    ("AM (L)", "aml"),
    ("AM (R)", "amr"),
    ("ST (C)", "stc"),
)
_POS_LABELS: tuple[str, ...] = tuple(label for label, _ in POSITION_TO_FMSAVE)
_POS_GETTER = attrgetter(*(field for _, field in POSITION_TO_FMSAVE))
_ATTR_49_FIELDS: tuple[str, ...] = tuple(field for container, field in ATTR_FMSAVE_SPECS if container == "attributes")
_ATTR_49_GETTER = attrgetter(*_ATTR_49_FIELDS)
_PERS_3_GETTER = attrgetter("pressure", "professionalism", "sportsmanship")
_POS_MASK_TEXT_CACHE: dict[int, str] = {}


def decode_pos_mask(mask: int) -> str:
    """O(1) cached decode of a 14-bit position bitmask into canonical comma-separated FM27 labels."""
    cached = _POS_MASK_TEXT_CACHE.get(mask)
    if cached is not None:
        return cached
    if mask == 0:
        text = ""
    else:
        text = ", ".join(_POS_LABELS[i] for i in range(14) if mask & (1 << i))
    _POS_MASK_TEXT_CACHE[mask] = text
    return text

ROLE_KEY_RATIO = 1.5
MINIMUM_COVERAGE = 0.7
VALID_RATING_MODES = ("empirical", "strict", "legacy", "positional_blank", "role_blank")
STRICT_DROP_OUTFIELD: frozenset[str] = frozenset(
    {"Determination", "Decisions", "Composure", "Heading", "Important Matches"}
)
STRICT_STRATUM_DROPS: dict[str, frozenset[str]] = {
    "FB": frozenset({"Finishing", "Vision"}),
    "WB": frozenset({"Finishing", "Vision"}),
    "FB_WB": frozenset({"Finishing", "Vision"}),
    "DM": frozenset({"Long Shots"}),
}

CANONICAL_POSITION_GROUPS: tuple[tuple[str, str, str, bool], ...] = (
    ("GK", "Goalkeeper", "GK", True),
    ("CB", "Centre-Back", "CB", False),
    ("FB/WB", "Full / Wing-Back", "FB_WB", False),
    ("DM", "Defensive Mid", "DM", False),
    ("CM", "Central Mid", "CM", False),
    ("WM", "Wide Mid", "WM", False),
    ("WM/W", "Wide Mid / Wing", "WM_W", False),
    ("CM/AM", "Central / Att Mid", "CM_AM", False),
    ("AM/W", "AM / Winger", "AM", False),
    ("ST", "Striker", "ST", False),
)
STRATUM_TO_GROUP: dict[str, str] = {
    "GK": "GK",
    "CB": "CB",
    "FB": "FB/WB",
    "WB": "FB/WB",
    "FB_WB": "FB/WB",
    "DM": "DM",
    "CM": "CM",
    "WM": "WM",
    "WM_W": "WM/W",
    "CM_AM": "CM/AM",
    "AM": "AM/W",
    "W": "AM/W",
    "ST": "ST",
}
CUSTOMIZABLE_OUTFIELD_ATTRS: tuple[str, ...] = tuple(
    [a for a in ATTR_NAMES if a not in GK_ATTR_NAMES]
    + ["PacAccSynergy", "Weak Foot", "Professionalism", "Sportsmanship"]
)
CUSTOMIZABLE_GK_ATTRS: tuple[str, ...] = tuple(
    list(GK_ATTR_NAMES)
    + [
        "Agility", "Acceleration", "Pace", "Jumping Reach", "Strength", "Balance",
        "Stamina", "Natural Fitness", "Anticipation", "Bravery", "Composure",
        "Concentration", "Decisions", "Determination", "Leadership", "Positioning",
        "Teamwork", "Vision", "Work Rate", "Passing", "First Touch", "Technique",
        "Consistency", "Important Matches", "Pressure", "Professionalism", "Sportsmanship",
    ]
)


def normalize_custom_weights(raw: Any) -> dict[str, dict[str, float]]:
    """Sanitize optional per-position-group custom attribute weight overrides."""
    if not isinstance(raw, dict):
        return {}
    valid_groups = {g[0] for g in CANONICAL_POSITION_GROUPS}
    out: dict[str, dict[str, float]] = {}
    for group_key, attr_map in raw.items():
        gk = STRATUM_TO_GROUP.get(str(group_key), str(group_key))
        if gk not in valid_groups or not isinstance(attr_map, dict):
            continue
        cleaned: dict[str, float] = {}
        for attr, val in attr_map.items():
            if not isinstance(attr, str) or isinstance(val, bool):
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if num == num and -500.0 <= num <= 500.0:  # finite and bounded (negative = penalize high attribute)
                cleaned[attr] = round(num, 4)
        if cleaned:
            out[gk] = cleaned
    return out


def normalize_custom_curves(raw: Any) -> dict[str, dict[str, list[float]]]:
    """Sanitize optional per-attribute 20-point [0..1] response curves for outfield and gk."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, list[float]]] = {}
    for pool in ("outfield", "gk"):
        sub = raw.get(pool)
        if not isinstance(sub, dict):
            continue
        cleaned_pool: dict[str, list[float]] = {}
        for attr, pts in sub.items():
            if not isinstance(attr, str) or not isinstance(pts, (list, tuple)) or len(pts) != 20:
                continue
            vals: list[float] = []
            valid = True
            for x in pts:
                if isinstance(x, bool):
                    valid = False
                    break
                try:
                    num = float(x)
                except (TypeError, ValueError):
                    valid = False
                    break
                if num != num:
                    valid = False
                    break
                vals.append(round(0.0 if num < 0.0 else (1.0 if num > 1.0 else num), 6))
            if valid:
                cleaned_pool[attr] = vals
        if cleaned_pool:
            out[pool] = cleaned_pool
    return out


def normalize_custom_role_mods(raw: Any) -> dict[str, dict[str, float]]:
    """Sanitize optional per-role attribute tilt modifiers (-2.0 .. +2.0) across all 79 roles."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for role_id, attr_map in raw.items():
        if not isinstance(role_id, str) or not role_id.strip() or not isinstance(attr_map, dict):
            continue
        cleaned: dict[str, float] = {}
        for attr, val in attr_map.items():
            if not isinstance(attr, str) or isinstance(val, bool):
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if num == num and -2.0 <= num <= 2.0:
                cleaned[attr] = round(num, 4)
        if cleaned:
            out[role_id.strip()] = cleaned
    return out


def normalize_custom_role_weights(raw: Any) -> dict[str, dict[str, float]]:
    """Sanitize optional standalone per-role direct weights (-500..+500) that bypass Position Groups & Role Share."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for role_id, attr_map in raw.items():
        rid = str(role_id).strip() if isinstance(role_id, str) else ""
        if not rid or not isinstance(attr_map, dict):
            continue
        cleaned: dict[str, float] = {}
        for attr, val in attr_map.items():
            if not isinstance(attr, str) or isinstance(val, bool):
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if num == num and -500.0 <= num <= 500.0 and abs(num) >= 1e-6:
                cleaned[attr] = round(num, 4)
        # Preserve empty dict {} when a role is explicitly enabled in standalone mode (e.g. after Set All to 0)
        out[rid] = cleaned
    return out


def normalize_rating_mode(mode: Any) -> str:
    val = str(mode or "strict").strip().lower()
    return val if val in VALID_RATING_MODES else "strict"


@dataclass(frozen=True, slots=True)
class RatingCurve:
    """Monotonic 20-point attribute curve normalized to [0, 1] shape."""

    weight: float
    shape: tuple[float, ...]
    baseline: float = 0.0

    @classmethod
    def linear(cls, weight: float) -> RatingCurve:
        return cls(weight=weight, shape=tuple(i / 19.0 for i in range(20)))


def isotonic_fit(values: list[float]) -> list[float]:
    """Pool-adjacent-violators non-decreasing regression (RatingCurve.cpp)."""
    blocks: list[list[float | int]] = []
    for v in values:
        blocks.append([float(v), 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            right_mean, right_count = blocks.pop()
            left_mean, left_count = blocks[-1]
            total_count = int(left_count) + int(right_count)
            blocks[-1][0] = (
                float(left_mean) * (int(left_count) / total_count)
                + float(right_mean) * (int(right_count) / total_count)
            )
            blocks[-1][1] = total_count
    out: list[float] = []
    for mean, count in blocks:
        out.extend([float(mean)] * int(count))
    return out


def harvestgreen_curve(points: list[float], cutoff: float = 4.0) -> RatingCurve:
    """Build 4-knot (1, 6, 12, 18) monotonic curve with plateau at 18..20 (legacy mode)."""
    fit = isotonic_fit(points)
    total = fit[-1] - fit[0]
    if total <= cutoff:
        return RatingCurve.linear(0.0)
    knots = (1, 6, 12, 18)
    shape: list[float] = []
    for x in range(1, 21):
        if x >= 18:
            shape.append(1.0)
            continue
        seg = 0
        while x > knots[seg + 1]:
            seg += 1
        frac = (x - knots[seg]) / (knots[seg + 1] - knots[seg])
        val = (fit[seg] - fit[0] + (fit[seg + 1] - fit[seg]) * frac) / total
        shape.append(val)
    return RatingCurve(weight=total, shape=tuple(shape))


@dataclass(frozen=True, slots=True)
class AttributePlan:
    """Compiled attribute weight vector across values 1..20."""

    attr: str
    weight: float
    contributions: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class RolePlan:
    """Compiled rating plan for one of the 79 FM27 roles."""

    role: str
    phase: str
    is_gk: bool
    denominator: float
    min_coverage: float
    attributes: tuple[AttributePlan, ...]
    vec_items: tuple[tuple[int, float, tuple[float, ...]], ...]
    prof_item: tuple[float, tuple[float, ...]] | None = None
    sport_item: tuple[float, tuple[float, ...]] | None = None
    weak_foot_item: tuple[float, tuple[float, ...]] | None = None
    pac_acc_synergy: tuple[float, tuple[float, ...], tuple[float, ...]] | None = None


class DwrsEngine:
    """Dual-mode FM27 rating engine covering all 79 in/out-of-possession roles."""

    def __init__(
        self,
        definitions_path: Path,
        harvestgreen_path: Path,
        *,
        rating_mode: str = "strict",
        empirical_path: Path | None = None,
        role_share: float = 0.33,
        gk_role_share: float = 0.20,
        key_factor: float = 1.5,
        preferable_factor: float = 1.2,
        cutoff_pp: float = 4.0,
        include_hidden_hg: bool = True,
        custom_weights: dict[str, dict[str, float]] | None = None,
        custom_curves: dict[str, dict[str, list[float]]] | None = None,
        custom_role_mods: dict[str, dict[str, float]] | None = None,
        custom_role_weights: dict[str, dict[str, float]] | None = None,
    ) -> None:
        self.rating_mode = normalize_rating_mode(rating_mode)
        self.role_share = float(role_share)
        self.gk_role_share = float(gk_role_share)
        self.key_factor = float(key_factor)
        self.preferable_factor = float(preferable_factor)
        self.cutoff_pp = float(cutoff_pp)
        self.include_hidden_hg = bool(include_hidden_hg)
        self.custom_weights: dict[str, dict[str, float]] = normalize_custom_weights(custom_weights)
        self.custom_curves: dict[str, dict[str, list[float]]] = normalize_custom_curves(custom_curves)
        self.custom_role_mods: dict[str, dict[str, float]] = normalize_custom_role_mods(custom_role_mods)
        self.custom_role_weights: dict[str, dict[str, float]] = normalize_custom_role_weights(custom_role_weights)

        with open(definitions_path, encoding="utf-8") as f:
            defs = json.load(f)
        self._harvestgreen_path = harvestgreen_path
        self._empirical_path = empirical_path or (definitions_path.parent / "fm27_empirical_model.json")

        self.role_display: dict[str, str] = {}
        for roles in defs["player_roles"].values():
            self.role_display.update(roles)

        self.gk_roles: frozenset[str] = frozenset(defs["player_roles"]["Goalkeepers"].keys())
        self.role_phases: dict[str, str] = dict(defs["role_phases"])
        self.role_weights: dict[str, dict[str, list[str]]] = dict(defs["role_specific_weights"])
        self.position_to_roles: dict[str, list[str]] = dict(defs["position_to_role_mapping"])
        self.valid_roles: tuple[str, ...] = tuple(sorted(self.role_weights.keys()))
        self.outfield_roles: tuple[str, ...] = tuple(r for r in self.valid_roles if r not in self.gk_roles)

    @cached_property
    def _empirical_data(self) -> dict[str, Any]:
        with open(self._empirical_path, encoding="utf-8") as f:
            return json.load(f)

    @cached_property
    def base_curves(self) -> dict[str, RatingCurve]:
        if self.rating_mode in ("empirical", "strict", "positional_blank", "role_blank"):
            emp = self._empirical_data
            st_weights = emp["strata"]["ST"]
            raw_curves = emp["outfield_curves"]
            strict = self.rating_mode == "strict"
            out: dict[str, RatingCurve] = {}
            for name in ATTR_NAMES:
                shape_list = raw_curves.get(name)
                if name in HIDDEN_EMPIRICAL_ATTRS and not self.include_hidden_hg:
                    out[name] = RatingCurve.linear(0.0)
                elif strict and name in STRICT_DROP_OUTFIELD:
                    out[name] = RatingCurve.linear(0.0)
                elif shape_list is not None and st_weights.get(name, 0.0) > 0.0:
                    out[name] = RatingCurve(
                        weight=float(st_weights[name]),
                        shape=tuple(float(v) for v in shape_list),
                    )
                else:
                    out[name] = RatingCurve.linear(0.0)
            return out

        with open(self._harvestgreen_path, encoding="utf-8") as f:
            hg = json.load(f)
        curves = {name: RatingCurve.linear(0.0) for name in ATTR_NAMES}
        for rec in hg["records"]:
            name = rec["attribute"]
            orig = rec.get("original")
            if orig is None:
                continue
            if name in HIDDEN_HG_ATTRS and not self.include_hidden_hg:
                continue
            if name in curves:
                curves[name] = harvestgreen_curve(orig, self.cutoff_pp)
        return curves

    @cached_property
    def plans(self) -> dict[str, RolePlan]:
        if self.rating_mode in ("empirical", "strict", "positional_blank", "role_blank"):
            return self._compile_empirical()
        return self._compile_legacy()

    def _compile_empirical(self) -> dict[str, RolePlan]:
        emp = self._empirical_data
        out_curves: dict[str, tuple[float, ...]] = {
            k: tuple(float(v) for v in arr) for k, arr in emp["outfield_curves"].items()
        }
        gk_curves: dict[str, tuple[float, ...]] = {
            k: tuple(float(v) for v in arr) for k, arr in emp["gk_curves"].items()
        }
        for attr, pts in self.custom_curves.get("outfield", {}).items():
            out_curves[attr] = tuple(pts)
        for attr, pts in self.custom_curves.get("gk", {}).items():
            gk_curves[attr] = tuple(pts)
        strata: dict[str, dict[str, float]] = emp["strata"]
        role_specs: dict[str, dict[str, Any]] = emp["roles"]
        linear_shape = tuple(i / 19.0 for i in range(20))
        strict = self.rating_mode == "strict"
        pos_blank = self.rating_mode == "positional_blank"
        role_blank = self.rating_mode == "role_blank"

        # Strict / blank modes disable empirical role-tilt guesses; Empirical scales by role_share.
        out_mult = 0.0 if (strict or pos_blank or role_blank) else max(0.0, min(2.0, self.role_share / 0.33))
        gk_mult = 0.0 if (strict or pos_blank or role_blank) else max(0.0, min(3.0, self.gk_role_share / 0.20))

        compiled: dict[str, RolePlan] = {}
        for role in self.valid_roles:
            is_gk = role in self.gk_roles
            spec = role_specs[role]
            base_map = dict(strata[spec["stratum"]])
            mods: dict[str, float] = dict(spec.get("mods", {}))
            role_mod_overrides = self.custom_role_mods.get(role)
            if role_mod_overrides:
                for m_attr, m_val in role_mod_overrides.items():
                    if abs(m_val) < 1e-6:
                        mods.pop(m_attr, None)
                    else:
                        mods[m_attr] = m_val
            share_mult = gk_mult if is_gk else out_mult
            ref_floor = 40.0 if is_gk else 35.0
            curves = gk_curves if is_gk else out_curves

            if role_blank:
                # Role-Only Blank: every role starts at 0 and uses 100% ONLY its own custom_role_weights.
                rw_map = self.custom_role_weights.get(role) or {}
                weights = {k: v for k, v in rw_map.items() if abs(v) >= 1e-6}
                custom_overrides = weights
            elif pos_blank:
                # Positional Blank: every position group starts at 0 and uses 100% ONLY its own custom_weights.
                group_key = STRATUM_TO_GROUP.get(spec["stratum"], spec["stratum"])
                pw_map = self.custom_weights.get(group_key) or {}
                weights = {k: v for k, v in pw_map.items() if abs(v) >= 1e-6}
                custom_overrides = weights
            elif (standalone_weights := self.custom_role_weights.get(role)) is not None:
                # Standalone role-only weights: uses ONLY this role's direct custom weights (1:1),
                # ignoring Position Group base weights, built-in role tilts, and Outfield/GK Role Share.
                weights = {k: v for k, v in standalone_weights.items() if abs(v) >= 1e-6}
                custom_overrides = weights
            else:
                weights = dict(base_map)
                if strict and not is_gk:
                    for drop in STRICT_DROP_OUTFIELD:
                        weights.pop(drop, None)
                    for drop in STRICT_STRATUM_DROPS.get(spec["stratum"], ()):
                        weights.pop(drop, None)
                group_key = STRATUM_TO_GROUP.get(spec["stratum"], spec["stratum"])
                custom_overrides = self.custom_weights.get(group_key)
                if custom_overrides:
                    for c_attr, c_val in custom_overrides.items():
                        if abs(c_val) < 1e-6:
                            weights.pop(c_attr, None)
                        else:
                            weights[c_attr] = c_val
                if share_mult > 0.0:
                    for attr, mod in mods.items():
                        if attr in HIDDEN_EMPIRICAL_ATTRS and not self.include_hidden_hg and not (custom_overrides and attr in custom_overrides):
                            continue
                        cur = weights.get(attr, 0.0)
                        is_custom = bool(
                            (role_mod_overrides and attr in role_mod_overrides)
                            or (custom_overrides and attr in custom_overrides)
                        )
                        delta = float(mod) * max(abs(cur), ref_floor) * share_mult
                        nxt = cur + delta
                        weights[attr] = nxt if is_custom else max(0.0, nxt)

            attr_map: dict[str, tuple[float, list[float]]] = {}
            prof_item: tuple[float, tuple[float, ...]] | None = None
            sport_item: tuple[float, tuple[float, ...]] | None = None
            weak_foot_item: tuple[float, tuple[float, ...]] | None = None
            pac_acc_synergy: tuple[float, tuple[float, ...], tuple[float, ...]] | None = None
            denom = 0.0

            for attr, w in weights.items():
                if abs(w) < 1e-6:
                    continue
                if attr in HIDDEN_EMPIRICAL_ATTRS and not self.include_hidden_hg and not (custom_overrides and attr in custom_overrides):
                    continue
                shape = curves.get(attr, linear_shape)
                aw = abs(w)
                if attr == "PacAccSynergy":
                    pac_shape = out_curves["Pace"]
                    acc_shape = out_curves["Acceleration"]
                    pac_acc_synergy = (w, (0.0,) + pac_shape, (0.0,) + acc_shape)
                    denom += aw
                    continue
                contribs = [aw * shape[x] for x in range(20)] if w > 0.0 else [aw * (1.0 - shape[x]) for x in range(20)]
                table = (0.0,) + tuple(max(0.0, min(aw, c)) for c in contribs)
                if attr == "Professionalism":
                    prof_item = (aw, table)
                    denom += aw
                    continue
                if attr == "Sportsmanship":
                    sport_item = (aw, table)
                    denom += aw
                    continue
                if attr == "Weak Foot":
                    weak_foot_item = (aw, table)
                    denom += aw
                    continue
                if attr in ATTR_INDEX:
                    attr_map[attr] = (aw, contribs)
                    denom += aw

            plan_attrs = tuple(
                AttributePlan(attr=a, weight=w, contributions=tuple(c))
                for a, (w, c) in attr_map.items()
            )
            vec_items = tuple(
                (
                    ATTR_INDEX[a],
                    w,
                    (0.0,) + tuple(max(0.0, min(w, float(val))) for val in c),
                )
                for a, (w, c) in attr_map.items()
                if a in ATTR_INDEX
            )
            # Optional extended attributes (Prof/Sport/WeakFoot) are scored when known
            # so partial 50-attr/CSV dicts without them still pass coverage cleanly.
            optional_w = (
                (prof_item[0] if prof_item else 0.0)
                + (sport_item[0] if sport_item else 0.0)
                + (weak_foot_item[0] if weak_foot_item else 0.0)
            )
            core_denom = max(1e-9, denom - optional_w)
            compiled[role] = RolePlan(
                role=role,
                phase=self.role_phases[role],
                is_gk=is_gk,
                denominator=denom,
                min_coverage=MINIMUM_COVERAGE * core_denom - 1e-9,
                attributes=plan_attrs,
                vec_items=vec_items,
                prof_item=prof_item,
                sport_item=sport_item,
                weak_foot_item=weak_foot_item,
                pac_acc_synergy=pac_acc_synergy,
            )
        return compiled

    def _compile_legacy(self) -> dict[str, RolePlan]:
        # Precompute per-phase GK differences over the least-marked GK role (RatingSnapshot.cpp).
        gk_diffs: dict[str, dict[str, float]] = {}
        gk_max_diff = 0.0
        if self.gk_role_share > 0.0:
            marks: dict[str, dict[str, float]] = {}
            for role in self.gk_roles:
                rw = self.role_weights[role]
                m: dict[str, float] = {}
                for attr in rw.get("preferable", []):
                    if attr != "Eccentricity":
                        m[attr] = 1.0
                for attr in rw.get("key", []):
                    if attr != "Eccentricity":
                        m[attr] = ROLE_KEY_RATIO
                marks[role] = m

            for role in self.gk_roles:
                phase = self.role_phases[role]
                group = [r for r in self.gk_roles if self.role_phases[r] == phase]
                all_attrs = {a for r in group for a in marks[r]}
                diffs: dict[str, float] = {}
                diff_sum = 0.0
                for attr in all_attrs:
                    lowest = min(marks[other].get(attr, 0.0) for other in group)
                    delta = marks[role].get(attr, 0.0) - lowest
                    if delta > 0.0:
                        diffs[attr] = delta
                        diff_sum += delta
                gk_diffs[role] = diffs
                gk_max_diff = max(gk_max_diff, diff_sum)

        compiled: dict[str, RolePlan] = {}
        for role in self.valid_roles:
            is_gk = role in self.gk_roles
            rw = self.role_weights[role]
            key_set = set(rw.get("key", []))
            pref_set = set(rw.get("preferable", []))

            attr_map: dict[str, tuple[float, list[float]]] = {}
            denom = 0.0

            for attr in ATTR_NAMES:
                curve = RatingCurve.linear(GOALKEEPER_WEIGHTS.get(attr, 0.0)) if is_gk else self.base_curves[attr]
                factor = self.key_factor if attr in key_set else (self.preferable_factor if attr in pref_set else 1.0)
                total = curve.weight * factor
                if total == 0.0:
                    continue
                custom_shape = self.custom_curves.get("gk" if is_gk else "outfield", {}).get(attr)
                shape = tuple(custom_shape) if custom_shape is not None else curve.shape
                contribs = [total * shape[x] for x in range(20)]
                attr_map[attr] = (total, contribs)
                denom += total

            if not is_gk and self.role_share > 0.0 and denom > 0.0:
                key_list = [a for a in rw.get("key", []) if a not in GK_ATTR_NAMES]
                key_seen = set(key_list)
                pref_list = [a for a in rw.get("preferable", []) if a not in GK_ATTR_NAMES and a not in key_seen]
                units = ROLE_KEY_RATIO * len(key_list) + len(pref_list)
                if units > 0.0:
                    extra_total = (self.role_share / (1.0 - self.role_share)) * denom
                    unit = extra_total / units
                    for attr in key_list:
                        self._add_linear(attr_map, attr, ROLE_KEY_RATIO * unit)
                        denom += ROLE_KEY_RATIO * unit
                    for attr in pref_list:
                        self._add_linear(attr_map, attr, unit)
                        denom += unit

            if is_gk and self.gk_role_share > 0.0 and gk_max_diff > 0.0 and denom > 0.0:
                diffs = gk_diffs.get(role, {})
                unit = (self.gk_role_share / (1.0 - self.gk_role_share)) * denom / gk_max_diff
                for attr, delta in diffs.items():
                    w = unit * delta
                    self._add_linear(attr_map, attr, w)
                    denom += w

            plan_attrs = tuple(
                AttributePlan(attr=a, weight=w, contributions=tuple(c))
                for a, (w, c) in attr_map.items()
            )
            vec_items = tuple(
                (
                    ATTR_INDEX[a],
                    w,
                    (0.0,) + tuple(max(0.0, min(w, float(val))) for val in c),
                )
                for a, (w, c) in attr_map.items()
                if a in ATTR_INDEX
            )
            compiled[role] = RolePlan(
                role=role,
                phase=self.role_phases[role],
                is_gk=is_gk,
                denominator=denom,
                min_coverage=MINIMUM_COVERAGE * denom - 1e-9,
                attributes=plan_attrs,
                vec_items=vec_items,
            )
        return compiled

    def position_weights_metadata(self) -> dict[str, Any]:
        """Return default and effective weights for all 10 canonical position groups for the Settings editor."""
        emp = self._empirical_data
        strata = emp["strata"]
        strict = self.rating_mode == "strict"
        pos_blank = self.rating_mode == "positional_blank"
        groups_out: list[dict[str, Any]] = []
        for group_id, label, stratum_key, is_gk in CANONICAL_POSITION_GROUPS:
            if pos_blank:
                defaults = {}
            else:
                base = dict(strata[stratum_key])
                if strict and not is_gk:
                    for drop in STRICT_DROP_OUTFIELD:
                        base.pop(drop, None)
                    for drop in STRICT_STRATUM_DROPS.get(stratum_key, ()):
                        base.pop(drop, None)
                if not self.include_hidden_hg:
                    for h in HIDDEN_EMPIRICAL_ATTRS:
                        base.pop(h, None)
                defaults = {k: round(float(v), 4) for k, v in base.items() if abs(float(v)) >= 1e-6}
            effective = dict(defaults)
            overrides = self.custom_weights.get(group_id, {})
            for k, v in overrides.items():
                if abs(v) < 1e-6:
                    effective.pop(k, None)
                else:
                    effective[k] = round(float(v), 4)
            groups_out.append({
                "id": group_id,
                "label": label,
                "is_gk": is_gk,
                "defaults": defaults,
                "effective": effective,
                "overrides": dict(overrides),
            })
        return {
            "groups": groups_out,
            "outfield_attrs": list(CUSTOMIZABLE_OUTFIELD_ATTRS),
            "gk_attrs": list(CUSTOMIZABLE_GK_ATTRS),
        }

    def attribute_curves_metadata(self) -> dict[str, Any]:
        """Return default and effective 20-point [0..1] response curves for outfield & GK attributes."""
        emp = self._empirical_data
        linear = [round(i / 19.0, 6) for i in range(20)]
        result: dict[str, Any] = {}
        for pool, src_key, attr_list in (
            ("outfield", "outfield_curves", [a for a in CUSTOMIZABLE_OUTFIELD_ATTRS if a != "PacAccSynergy"]),
            ("gk", "gk_curves", list(CUSTOMIZABLE_GK_ATTRS)),
        ):
            src = emp.get(src_key, {})
            overrides = self.custom_curves.get(pool, {})
            defaults: dict[str, list[float]] = {}
            effective: dict[str, list[float]] = {}
            for attr in attr_list:
                raw = src.get(attr)
                def_pts = [round(float(v), 6) for v in raw] if isinstance(raw, list) and len(raw) == 20 else list(linear)
                defaults[attr] = def_pts
                effective[attr] = list(overrides[attr]) if attr in overrides else list(def_pts)
            result[pool] = {
                "attrs": list(attr_list),
                "defaults": defaults,
                "effective": effective,
                "overrides": {k: list(v) for k, v in overrides.items()},
            }
        return result

    def role_mods_metadata(self) -> dict[str, Any]:
        """Return default and effective per-role attribute tilt modifiers and standalone weights ordered by canonical position."""
        emp = self._empirical_data
        strata = emp.get("strata", {})
        role_specs: dict[str, dict[str, Any]] = emp.get("roles", {})
        pos_order = {gid: idx for idx, (gid, _lbl, _sk, _gk) in enumerate(CANONICAL_POSITION_GROUPS)}
        role_blank = self.rating_mode == "role_blank"
        roles_out: list[dict[str, Any]] = []
        for role in self.valid_roles:
            is_gk = role in self.gk_roles
            spec = role_specs.get(role, {})
            defaults = {} if role_blank else {k: round(float(v), 4) for k, v in spec.get("mods", {}).items() if abs(float(v)) >= 1e-6}
            overrides = {} if role_blank else self.custom_role_mods.get(role, {})
            effective = dict(defaults)
            for k, v in overrides.items():
                if abs(v) < 1e-6:
                    effective.pop(k, None)
                else:
                    effective[k] = round(float(v), 4)
            stratum_key = str(spec.get("stratum", ""))
            stratum_grp = STRATUM_TO_GROUP.get(stratum_key, stratum_key)
            # Compute starting direct weights (stratum base + 1:1 default tilts) for pre-filling standalone mode
            if role_blank:
                base_w: dict[str, float] = {}
            else:
                base_w = {k: round(float(v), 1) for k, v in strata.get(stratum_key, {}).items() if abs(float(v)) >= 1e-6}
                ref_floor = 40.0 if is_gk else 35.0
                for attr, mod in defaults.items():
                    cur = base_w.get(attr, 0.0)
                    nxt = max(0.0, cur + float(mod) * max(abs(cur), ref_floor))
                    if nxt >= 1e-6:
                        base_w[attr] = round(nxt, 1)
            is_standalone = role_blank or (role in self.custom_role_weights)
            roles_out.append({
                "id": role,
                "name": self.role_display.get(role, role),
                "phase": self.role_phases.get(role, "ip"),
                "stratum": stratum_grp,
                "is_gk": is_gk,
                "defaults": defaults,
                "effective": effective,
                "overrides": dict(overrides),
                "base_weights": base_w,
                "standalone": is_standalone,
                "standalone_weights": dict(self.custom_role_weights.get(role, {})),
            })
        roles_out.sort(key=lambda r: (pos_order.get(r["stratum"], 99), 0 if r["phase"] == "ip" else 1, r["name"].lower(), r["id"]))
        return {
            "roles": roles_out,
            "outfield_attrs": list(CUSTOMIZABLE_OUTFIELD_ATTRS),
            "gk_attrs": list(CUSTOMIZABLE_GK_ATTRS),
        }

    @staticmethod
    def _add_linear(attr_map: dict[str, tuple[float, list[float]]], attr: str, weight: float) -> None:
        if attr in attr_map:
            old_w, contribs = attr_map[attr]
            for x in range(20):
                contribs[x] += weight * (x / 19.0)
            attr_map[attr] = (old_w + weight, contribs)
        else:
            attr_map[attr] = (weight, [weight * (x / 19.0) for x in range(20)])

    @staticmethod
    def _plan_to_spec(plan: RolePlan) -> tuple[Any, ...]:
        pac_acc = (
            (plan.pac_acc_synergy[0], _IDX_PACE, _IDX_ACC, plan.pac_acc_synergy[1], plan.pac_acc_synergy[2])
            if plan.pac_acc_synergy is not None
            else None
        )
        prof = (VEC_IDX_PROF, plan.prof_item[0], plan.prof_item[1]) if plan.prof_item is not None else None
        sport = (VEC_IDX_SPORT, plan.sport_item[0], plan.sport_item[1]) if plan.sport_item is not None else None
        wf = (
            (VEC_IDX_LEFT_FOOT, VEC_IDX_RIGHT_FOOT, plan.weak_foot_item[0], plan.weak_foot_item[1])
            if plan.weak_foot_item is not None
            else None
        )
        return (plan.vec_items, pac_acc, prof, sport, wf, plan.denominator, plan.min_coverage)

    @cached_property
    def _compiled_bundle(self) -> tuple[Any, ...]:
        """Deduplicate identical compiled RolePlans (79 -> 10 in strict mode) and compile fast kernels."""
        unique_specs: list[tuple[Any, ...]] = []
        spec_to_idx: dict[tuple[Any, ...], int] = {}
        role_to_plan_idx: dict[str, int] = {}
        role_to_idx: dict[str, int] = {r: i for i, r in enumerate(self.valid_roles)}
        for role in self.valid_roles:
            spec = self._plan_to_spec(self.plans[role])
            pidx = spec_to_idx.get(spec)
            if pidx is None:
                pidx = len(unique_specs)
                spec_to_idx[spec] = pidx
                unique_specs.append(spec)
            role_to_plan_idx[role] = pidx

        specs_tuple = tuple(unique_specs)
        plan_fns = tuple(compile_plan_offset_eval(sp) for sp in specs_tuple)
        role_fns = {role: plan_fns[pidx] for role, pidx in role_to_plan_idx.items()}

        pos_nat_ip: list[tuple[tuple[int, int], ...]] = []
        pos_nat_oop: list[tuple[tuple[int, int], ...]] = []
        for label in _POS_LABELS:
            mapped = self.position_to_roles.get(label, ())
            # Preserve exact valid_roles canonical tie-break order.
            ip_list = sorted(
                ((role_to_idx[r], role_to_plan_idx[r]) for r in mapped if r in role_to_idx and self.role_phases[r] == "ip"),
                key=lambda x: x[0],
            )
            oop_list = sorted(
                ((role_to_idx[r], role_to_plan_idx[r]) for r in mapped if r in role_to_idx and self.role_phases[r] == "oop"),
                key=lambda x: x[0],
            )
            pos_nat_ip.append(tuple(ip_list))
            pos_nat_oop.append(tuple(oop_list))

        gk_pure_ip = tuple(
            (role_to_idx[r], role_to_plan_idx[r])
            for r in self.valid_roles
            if r in self.gk_roles and self.role_phases[r] == "ip"
        )
        gk_pure_oop = tuple(
            (role_to_idx[r], role_to_plan_idx[r])
            for r in self.valid_roles
            if r in self.gk_roles and self.role_phases[r] == "oop"
        )
        out_pure_ip = tuple(
            (role_to_idx[r], role_to_plan_idx[r])
            for r in self.valid_roles
            if r not in self.gk_roles and self.role_phases[r] == "ip"
        )
        out_pure_oop = tuple(
            (role_to_idx[r], role_to_plan_idx[r])
            for r in self.valid_roles
            if r not in self.gk_roles and self.role_phases[r] == "oop"
        )
        summary_dispatch = (
            specs_tuple,
            tuple(pos_nat_ip),
            tuple(pos_nat_oop),
            gk_pure_ip,
            gk_pure_oop,
            out_pure_ip,
            out_pure_oop,
        )
        return (specs_tuple, role_to_plan_idx, plan_fns, role_fns, summary_dispatch)

    @property
    def plan_specs(self) -> tuple[tuple[Any, ...], ...]:
        return self._compiled_bundle[0]

    @property
    def role_to_plan_idx(self) -> dict[str, int]:
        return self._compiled_bundle[1]

    @property
    def summary_dispatch(self) -> tuple[Any, ...]:
        return self._compiled_bundle[4]

    def evaluate_vec(self, vec: tuple[int, ...] | bytes, role: str) -> float | None:
        """Fast integer-indexed role evaluation equivalent to evaluate_dict for 0..20 saves."""
        fn = self._compiled_bundle[3].get(role)
        if fn is None:
            return None
        if len(vec) >= ATTR_VEC_LEN:
            dense = (0 not in vec) if isinstance(vec, (bytes, bytearray)) else (0 not in vec[:ATTR_VEC_LEN])
            val = fn(vec, 0, 1 if dense else 0)
            return None if val < 0.0 else val
        plan = self.plans.get(role)
        if plan is None or plan.denominator <= 0.0:
            return None
        absolute = 0.0
        known = 0.0
        for idx, weight, table in plan.vec_items:
            v = vec[idx]
            if v:
                absolute += table[v]
                known += weight
        if plan.pac_acc_synergy is not None:
            vp = vec[_IDX_PACE]
            va = vec[_IDX_ACC]
            if vp and va:
                w_syn, pac_s, acc_s = plan.pac_acc_synergy
                if w_syn >= 0.0:
                    absolute += w_syn * pac_s[vp] * acc_s[va]
                    known += w_syn
                else:
                    aw_syn = -w_syn
                    absolute += aw_syn * (1.0 - pac_s[vp] * acc_s[va])
                    known += aw_syn
        if known <= 0.0 or known < plan.min_coverage:
            return None
        val = (absolute / known) * 100.0
        return 100.0 if val >= 100.0 else (0.0 if val <= 0.0 else val)

    @staticmethod
    def _clamp_1_20(raw: Any) -> int:
        v = int(raw or 0)
        return 20 if v > 20 else (v if v > 0 else 0)

    @classmethod
    def player_attr_vec(cls, player: Any) -> tuple[int, ...]:
        """Extract 50 canonical attributes + 4 empirical slots (Prof, Sport, LFoot, RFoot)."""
        attrs = player.attributes
        pers = player.personality
        clamp = cls._clamp_1_20
        if attrs is not None:
            try:
                raw49 = _ATTR_49_GETTER(attrs)
                vals = [20 if (v := int(x or 0)) > 20 else (v if v > 0 else 0) for x in raw49]
            except AttributeError:
                vals = [clamp(getattr(attrs, f, 0)) for f in _ATTR_49_FIELDS]
        else:
            vals = [0] * 49
        if pers is not None:
            try:
                p_pres, p_prof, p_sport = _PERS_3_GETTER(pers)
                vals.append(clamp(p_pres))
                vals.append(clamp(p_prof))
                vals.append(clamp(p_sport))
            except AttributeError:
                vals.append(clamp(getattr(pers, "pressure", 0)))
                vals.append(clamp(getattr(pers, "professionalism", 0)))
                vals.append(clamp(getattr(pers, "sportsmanship", 0)))
        else:
            vals.extend((0, 0, 0))
        vals.append(clamp(getattr(player, "left_foot", 0)))
        vals.append(clamp(getattr(player, "right_foot", 0)))
        return tuple(vals)

    @staticmethod
    def player_pos_tuple(player: Any) -> tuple[int, ...]:
        """Extract all 14 canonical FM27 position ratings in POSITION_TO_FMSAVE order."""
        pos = player.positions
        if pos is None:
            return (0,) * 14
        try:
            return tuple(int(x or 0) for x in _POS_GETTER(pos))
        except AttributeError:
            return tuple(int(getattr(pos, field, 0) or 0) for _, field in POSITION_TO_FMSAVE)

    @staticmethod
    def position_info(pos_tuple, min_position_rating):
        positions = [
            label
            for label, rating in zip(_POS_LABELS, pos_tuple)
            if rating >= min_position_rating
        ]
        gk = "GK" in positions or (not positions and bool(pos_tuple) and pos_tuple[0] >= 15)
        return positions, gk, any(pos != "GK" for pos in positions)

    def evaluate_player_vec(
        self,
        vec: tuple[int, ...] | bytes,
        pos_tuple: tuple[int, ...] | bytes,
        min_position_rating: int = 15,
        *,
        include_pure: bool = True,
        include_all_roles: bool = True,
        summaries: set[str] | None = None,
    ) -> dict[str, Any]:
        """Compute requested best/all roles using deduplicated unique compiled plans (7.9x faster in strict mode)."""
        positions, is_gk_player, has_outfield = self.position_info(pos_tuple, min_position_rating)
        natural_roles: set[str] = set()
        for pos in positions:
            natural_roles.update(self.position_to_roles.get(pos, ()))

        specs, role_to_plan_idx, _, _, _ = self._compiled_bundle
        n_plans = len(specs)
        plan_scores: list[float] = [-2.0] * n_plans

        all_scores: dict[str, float] = {}
        best_natural: dict[str, tuple[str, float]] = {}
        best_pure: dict[str, tuple[str, float]] = {}
        if summaries is None:
            summaries = {"best_ip", "best_oop", "pure_ip", "pure_oop"}
        natural_phases = {key[5:] for key in summaries if key.startswith("best_")}
        pure_phases = {key[5:] for key in summaries if key.startswith("pure_")}
        role_phases = self.role_phases
        gk_roles = self.gk_roles
        eval_vec = self.evaluate_vec

        for role in self.valid_roles:
            phase = role_phases[role]
            natural = phase in natural_phases and role in natural_roles
            pure = include_pure and phase in pure_phases and (
                is_gk_player if role in gk_roles else (has_outfield or not is_gk_player)
            )
            if not (include_all_roles or natural or pure):
                continue
            pidx = role_to_plan_idx[role]
            score = plan_scores[pidx]
            if score == -2.0:
                raw_opt = eval_vec(vec, role)
                score = round(raw_opt, 2) if raw_opt is not None else -1.0
                plan_scores[pidx] = score
            if score < 0.0:
                continue
            all_scores[role] = score
            if natural and (phase not in best_natural or score > best_natural[phase][1]):
                best_natural[phase] = (role, score)
            if pure and (phase not in best_pure or score > best_pure[phase][1]):
                best_pure[phase] = (role, score)

        return {
            "positions": positions,
            "is_gk": is_gk_player and not has_outfield,
            "all_scores": all_scores,
            "best_natural_ip": best_natural.get("ip"),
            "best_natural_oop": best_natural.get("oop"),
            "best_pure_ip": best_pure.get("ip"),
            "best_pure_oop": best_pure.get("oop"),
        }

    @staticmethod
    def _range_mean(raw: int | tuple[int, int] | None, table: tuple[float, ...]) -> tuple[float, bool]:
        if raw is None:
            return 0.0, False
        lo, hi = raw if isinstance(raw, tuple) else (raw, raw)
        if lo == 0 and hi == 0:
            return 0.0, False
        lo = max(1, min(20, int(lo)))
        hi = max(lo, min(20, int(hi)))
        span = hi - lo + 1
        return sum(table[x] for x in range(lo, hi + 1)) / span, True

    def evaluate_dict(self, attr_values: dict[str, int | tuple[int, int]], role: str) -> float | None:
        """Evaluate a role score (0..100) from exact values or (lo, hi) ranges."""
        plan = self.plans.get(role)
        if plan is None or plan.denominator <= 0.0:
            return None
        absolute = 0.0
        known = 0.0
        for item in plan.attributes:
            raw = attr_values.get(item.attr, 0)
            lo, hi = raw if isinstance(raw, tuple) else (raw, raw)
            if lo == 0 and hi == 0:
                continue
            lo = max(1, min(20, int(lo)))
            hi = max(lo, min(20, int(hi)))
            span = hi - lo + 1
            mean = sum(item.contributions[x - 1] for x in range(lo, hi + 1)) / span
            absolute += max(0.0, min(item.weight, mean))
            known += item.weight

        if plan.pac_acc_synergy is not None:
            w_syn, pac_s, acc_s = plan.pac_acc_synergy
            mp, ok_p = self._range_mean(attr_values.get("Pace", 0), pac_s)
            ma, ok_a = self._range_mean(attr_values.get("Acceleration", 0), acc_s)
            if ok_p and ok_a:
                if w_syn >= 0.0:
                    absolute += w_syn * mp * ma
                    known += w_syn
                else:
                    aw_syn = -w_syn
                    absolute += aw_syn * (1.0 - mp * ma)
                    known += aw_syn

        if plan.prof_item is not None:
            m, ok = self._range_mean(attr_values.get("Professionalism", 0), plan.prof_item[1])
            if ok:
                absolute += m
                known += plan.prof_item[0]

        if plan.sport_item is not None:
            m, ok = self._range_mean(attr_values.get("Sportsmanship", 0), plan.sport_item[1])
            if ok:
                absolute += m
                known += plan.sport_item[0]

        if plan.weak_foot_item is not None:
            wf_raw = attr_values.get("Weak Foot", 0)
            if wf_raw:
                m, ok = self._range_mean(wf_raw, plan.weak_foot_item[1])
            else:
                lf = attr_values.get("Left Foot", 0)
                rf = attr_values.get("Right Foot", 0)
                if lf and rf and not isinstance(lf, tuple) and not isinstance(rf, tuple):
                    m, ok = self._range_mean(min(int(lf), int(rf)), plan.weak_foot_item[1])
                else:
                    m, ok = 0.0, False
            if ok:
                absolute += m
                known += plan.weak_foot_item[0]

        if known <= 0.0 or known < plan.min_coverage:
            return None
        return max(0.0, min(100.0, (absolute / known) * 100.0))

    @classmethod
    def player_attr_dict(cls, player: Any) -> dict[str, int]:
        """Extract all 50 mapped display attributes + optional empirical fields from an fmsave Player."""
        attrs = player.attributes
        pers = player.personality
        clamp = cls._clamp_1_20
        out: dict[str, int] = {}
        for name, (container_name, field_name) in ATTR_TO_FMSAVE.items():
            container = attrs if container_name == "attributes" else pers
            out[name] = clamp(getattr(container, field_name, 0)) if container is not None else 0
        if pers is not None:
            out["Professionalism"] = clamp(getattr(pers, "professionalism", 0))
            out["Sportsmanship"] = clamp(getattr(pers, "sportsmanship", 0))
        lf = clamp(getattr(player, "left_foot", 0))
        rf = clamp(getattr(player, "right_foot", 0))
        if lf and rf:
            out["Left Foot"] = lf
            out["Right Foot"] = rf
            out["Weak Foot"] = min(lf, rf)
        return out

    @staticmethod
    def player_positions(player: Any, min_rating: int = 15) -> list[str]:
        """Return canonical FM27 position names where player rating >= min_rating."""
        pos = player.positions
        return [
            label
            for label, field in POSITION_TO_FMSAVE
            if int(getattr(pos, field, 0) or 0) >= min_rating
        ]

    def evaluate_player(
        self,
        player: Any,
        min_position_rating: int = 15,
        *,
        include_pure: bool = True,
        include_all_roles: bool = True,
    ) -> dict[str, Any]:
        """Compute role scores plus best natural and pure-rating IP/OOP picks."""
        attr_vals = self.player_attr_dict(player)
        positions = self.player_positions(player, min_position_rating)
        gk_rating = int(getattr(player.positions, "gk", 0) or 0)
        is_gk_player = "GK" in positions or (not positions and gk_rating >= 15)
        has_outfield = any(p != "GK" for p in positions)
        pure_pool: set[str] | tuple[str, ...] | frozenset[str] = (
            self.gk_roles
            if (is_gk_player and not has_outfield)
            else (self.valid_roles if (is_gk_player and has_outfield) else self.outfield_roles)
        )

        natural_roles: set[str] = set()
        for pos in positions:
            natural_roles.update(self.position_to_roles.get(pos, ()))

        target_roles = (
            self.valid_roles
            if include_all_roles
            else (tuple(sorted(set(pure_pool) | natural_roles)) if include_pure else tuple(sorted(natural_roles)))
        )
        all_scores: dict[str, float] = {}
        for role in target_roles:
            score = self.evaluate_dict(attr_vals, role)
            if score is not None:
                all_scores[role] = round(score, 2)

        def best_for(roles_subset: set[str] | tuple[str, ...] | frozenset[str], phase: str) -> tuple[str, float] | None:
            candidates = [
                (r, all_scores[r])
                for r in self.valid_roles
                if r in roles_subset and r in all_scores and self.role_phases.get(r) == phase
            ]
            if not candidates:
                return None
            return max(candidates, key=lambda item: item[1])

        return {
            "positions": positions,
            "is_gk": is_gk_player and not has_outfield,
            "all_scores": all_scores,
            "best_natural_ip": best_for(natural_roles, "ip"),
            "best_natural_oop": best_for(natural_roles, "oop"),
            "best_pure_ip": best_for(pure_pool, "ip") if include_pure else None,
            "best_pure_oop": best_for(pure_pool, "oop") if include_pure else None,
        }
