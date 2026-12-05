# language: Python 3.12+, file: logic/save_importer.py, target: Fast Rust-first save importer with seamless Python fmsave fallback and precomputed ratings/dev
from __future__ import annotations

import hashlib
import json
import sqlite3
import struct
import sys
import warnings
from array import array
from collections.abc import Iterable, Iterator
from contextlib import closing
from functools import lru_cache
from itertools import islice
from pathlib import Path
from typing import Any

import analyze as core_analyze
from dev import compute_development_from_inputs, is_gk_pos_tuple
from dwrs import ATTR_INDEX, DwrsEngine, decode_pos_mask
from exporter_io import player_export_id

LOGIC_DIR = Path(__file__).resolve().parent
_PACK_DEV_14H = struct.Struct("<14h").pack
_UNPACK_U32 = struct.Struct("<I").unpack_from
_UNPACK_I32 = struct.Struct("<i").unpack_from

_SAVE_DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS players (
    row_id INTEGER PRIMARY KEY,
    uid INTEGER, save_uid INTEGER UNIQUE, name TEXT, name_l TEXT, age INTEGER,
    birth_date TEXT, club TEXT, club_l TEXT, club_uid INTEGER, is_free INTEGER, gender INTEGER,
    nation_flags TEXT, nation_code TEXT, nation_keys TEXT, nation_search TEXT,
    nation_ids TEXT, hg_nation_ids TEXT, hg_club_uids TEXT, height_num INTEGER,
    left_foot INTEGER, right_foot INTEGER, on_loan INTEGER, loan_parent_club_uid INTEGER,
    value_num INTEGER, release_clause_num INTEGER, release_clause_info TEXT, wage_wk_num INTEGER, wage_yr_num INTEGER,
    contract_end_str TEXT, squad_status TEXT,
    caps INTEGER, apps INTEGER, goals INTEGER, assists INTEGER, avg_rating REAL,
    ca INTEGER, pa INTEGER, gap INTEGER, dev_pct REAL, ga_dev_pct REAL, proj_ca REAL,
    prof INTEGER, amb INTEGER, pres INTEGER, det INTEGER, work_rate INTEGER,
    nat_fit INTEGER, inj INTEGER, cons INTEGER, imp_m INTEGER,
    loyalty INTEGER, adaptability INTEGER, sportsmanship INTEGER,
    temperament INTEGER, controversy INTEGER, versatility INTEGER, dirtiness INTEGER,
    rep_current INTEGER, rep_home INTEGER, rep_world INTEGER, rep_bucket INTEGER, club_reputation INTEGER,
    best_ip_role TEXT, best_ip_score REAL, best_oop_role TEXT, best_oop_score REAL,
    pure_ip_role TEXT, pure_ip_score REAL, pure_oop_role TEXT, pure_oop_score REAL,
    positions TEXT, is_gk INTEGER,
    pace INTEGER, acc INTEGER, sta INTEGER, jmp INTEGER,
    attr_vec BLOB, pos_tuple BLOB, dev_inputs BLOB, skill_ids BLOB
);
"""

_SAVE_DB_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_uid ON players(uid)",
    "CREATE INDEX IF NOT EXISTS idx_ca ON players(ca)",
    "CREATE INDEX IF NOT EXISTS idx_pa ON players(pa)",
    "CREATE INDEX IF NOT EXISTS idx_proj_ca ON players(proj_ca)",
    "CREATE INDEX IF NOT EXISTS idx_dev_pct ON players(dev_pct)",
    "CREATE INDEX IF NOT EXISTS idx_ga_dev_pct ON players(ga_dev_pct)",
    "CREATE INDEX IF NOT EXISTS idx_age ON players(age)",
    "CREATE INDEX IF NOT EXISTS idx_club_uid ON players(club_uid)",
    "CREATE INDEX IF NOT EXISTS idx_loan_parent_club_uid ON players(loan_parent_club_uid)",
    "CREATE INDEX IF NOT EXISTS idx_is_free ON players(is_free) WHERE is_free = 1",
    "CREATE INDEX IF NOT EXISTS idx_gender ON players(gender)",
    "CREATE INDEX IF NOT EXISTS idx_best_ip_score ON players(best_ip_score)",
]

_SAVE_DB_INSERT_COLS = (
    "uid, save_uid, name, name_l, age, birth_date, club, club_l, club_uid, is_free, gender,"
    " nation_flags, nation_code, nation_keys, nation_search, nation_ids, hg_nation_ids, hg_club_uids,"
    " height_num, left_foot, right_foot, on_loan, loan_parent_club_uid, value_num, release_clause_num, release_clause_info, wage_wk_num, wage_yr_num,"
    " contract_end_str, squad_status, caps, apps, goals, assists, avg_rating,"
    " ca, pa, gap, dev_pct, ga_dev_pct, proj_ca,"
    " prof, amb, pres, det, work_rate, nat_fit, inj, cons, imp_m,"
    " loyalty, adaptability, sportsmanship, temperament, controversy, versatility, dirtiness,"
    " rep_current, rep_home, rep_world, rep_bucket, club_reputation,"
    " best_ip_role, best_ip_score, best_oop_role, best_oop_score,"
    " pure_ip_role, pure_ip_score, pure_oop_role, pure_oop_score,"
    " positions, is_gk, pace, acc, sta, jmp, attr_vec, pos_tuple, dev_inputs, skill_ids"
)
_SAVE_DB_INSERT_PH = ",".join("?" for _ in _SAVE_DB_INSERT_COLS.split(","))
_COLS = tuple(c.strip() for c in _SAVE_DB_INSERT_COLS.split(","))
_IDX_AGE = _COLS.index("age")
_IDX_DEV = _COLS.index("dev_pct")
_IDX_SUMMARY = _COLS.index("best_ip_role")
_IDX_ATTR = _COLS.index("attr_vec")

_SUMMARY_COLS = (
    "best_ip_role", "best_ip_score", "best_oop_role", "best_oop_score",
    "pure_ip_role", "pure_ip_score", "pure_oop_role", "pure_oop_score", "positions", "is_gk",
)
_EMPTY_SUMMARY = (None,) * len(_SUMMARY_COLS)

_GROUP_COLUMNS = {
    "development": ("dev_pct", "proj_ca", "ga_dev_pct"),
    "position": ("positions", "is_gk"),
    **{key: (key + "_role", key + "_score") for key in ("best_ip", "best_oop", "pure_ip", "pure_oop")},
}
_COLUMN_GROUP = {col: group for group, cols in _GROUP_COLUMNS.items() for col in cols}

# Bump when imported schema or rating formulas change.
_SAVE_DB_VERSION = "15"
_RATING_DATA_HASH = hashlib.sha256(
    (LOGIC_DIR / "data" / "definitions_fm27.json").read_bytes()
    + (LOGIC_DIR / "data" / "harvestgreen-comparison.json").read_bytes()
    + (LOGIC_DIR / "data" / "fm27_empirical_model.json").read_bytes()
).hexdigest()

IDX_PACE = ATTR_INDEX["Pace"]
IDX_ACC = ATTR_INDEX["Acceleration"]
IDX_STA = ATTR_INDEX["Stamina"]
IDX_JMP = ATTR_INDEX["Jumping Reach"]


def source_key(path: Path, reader: Any = core_analyze.fmsave) -> str:
    st = path.stat()
    return json.dumps([
        _SAVE_DB_VERSION,
        str(path.resolve()),
        st.st_size,
        st.st_mtime_ns,
        st.st_dev,
        st.st_ino,
        getattr(reader, "__version__", ""),
    ])


def _rating_keys(config: dict[str, Any]) -> dict[str, str]:
    return {
        "dwrs_key": json.dumps([_SAVE_DB_VERSION, _RATING_DATA_HASH, config["dwrs"]], sort_keys=True),
        "dev_key": json.dumps([_SAVE_DB_VERSION, config["development"]], sort_keys=True),
    }


def _cache_signatures(config: dict[str, Any]) -> dict[str, str]:
    keys = _rating_keys(config)
    signatures = {"lazy_" + group: keys["dwrs_key"] for group in _GROUP_COLUMNS}
    signatures["lazy_development"] = keys["dev_key"]
    signatures["lazy_position"] = str(int(config["dwrs"].get("min_position_rating", 15)))
    return signatures


def _summary_values(ev: dict[str, Any]) -> tuple[Any, ...]:
    values: list[Any] = []
    for key in ("best_natural_ip", "best_natural_oop", "best_pure_ip", "best_pure_oop"):
        role, score = ev[key] or ("", 0.0)
        values.extend((role, round(score, 1)))
    return (*values, ", ".join(ev["positions"]), int(ev["is_gk"]))


def build_engine(dwrs_cfg: dict[str, Any]) -> DwrsEngine:
    return DwrsEngine(
        LOGIC_DIR / "data" / "definitions_fm27.json",
        LOGIC_DIR / "data" / "harvestgreen-comparison.json",
        rating_mode=str(dwrs_cfg.get("rating_mode", "strict")),
        role_share=float(dwrs_cfg.get("role_share", 0.33)),
        gk_role_share=float(dwrs_cfg.get("gk_role_share", 0.20)),
        key_factor=float(dwrs_cfg.get("key_factor", 1.5)),
        preferable_factor=float(dwrs_cfg.get("preferable_factor", 1.2)),
        cutoff_pp=float(dwrs_cfg.get("cutoff_pp", 4.0)),
        include_hidden_hg=bool(dwrs_cfg.get("include_hidden_hg", True)),
        custom_weights=dwrs_cfg.get("custom_weights"),
        custom_curves=dwrs_cfg.get("custom_curves"),
        custom_role_mods=dwrs_cfg.get("custom_role_mods"),
        custom_role_weights=dwrs_cfg.get("custom_role_weights"),
        pos_familiarity_boost=float(dwrs_cfg.get("pos_familiarity_boost", 0.0)),
        pos_familiarity_scope=str(dwrs_cfg.get("pos_familiarity_scope", "both")),
        custom_role_familiarity=dwrs_cfg.get("custom_role_familiarity"),
        custom_synergies=dwrs_cfg.get("custom_synergies"),
    )


@lru_cache(maxsize=512)
def _nat_meta(nid: int) -> tuple[str, str, str]:
    return (
        core_analyze.nation_flag(nid),
        core_analyze.nation_label(nid),
        core_analyze.nation_svg_key(nid),
    )


@lru_cache(maxsize=2048)
def _nations_tuple_meta(all_ids: tuple[int, ...]) -> tuple[str, str, str, str, str]:
    if not all_ids:
        return "", "", "", "", ""
    flags: list[str] = []
    codes: list[str] = []
    keys: list[str] = []
    search_parts: list[str] = []
    for nid in all_ids:
        flag, lbl, key = _nat_meta(nid)
        flags.append(flag)
        codes.append(lbl)
        keys.append(key)
        search_parts.append(lbl)
        search_parts.append(key)
    return (
        ", ".join(flags),
        ", ".join(codes),
        ",".join(keys),
        " ".join(search_parts).lower(),
        ",".join(map(str, dict.fromkeys(all_ids))),
    )


@lru_cache(maxsize=4096)
def _ymd_iso(ymd: int) -> str:
    if ymd <= 0:
        return ""
    y = ymd // 10_000
    m = (ymd // 100) % 100
    d = ymd % 100
    return f"{y:04d}-{m:02d}-{d:02d}"


@lru_cache(maxsize=64)
def _trait_bytes(mask: int) -> bytes:
    if mask == 0:
        return b""
    bits: list[int] = []
    rem = mask
    while rem:
        lsb = rem & -rem
        bits.append(lsb.bit_length() - 1)
        rem ^= lsb
    return bytes(bits)


def _season_stats_py(save: Any) -> dict[int, dict[str, Any]]:
    stats_map: dict[int, dict[str, Any]] = {}
    for st in save.player_season_stats():
        uid = int(st.player_uid)
        entry = stats_map.setdefault(
            uid, {"caps": 0, "apps": 0, "goals": 0, "assists": 0, "avg_rating": None, "_overall": False}
        )
        apps_cnt = int(st.starts or 0) + int(st.substitute_appearances or 0)
        kind_val = str(getattr(st.kind, "value", st.kind)).lower()
        if kind_val == "international":
            entry["caps"] += apps_cnt
        elif kind_val == "overall":
            entry["apps"] += apps_cnt
            entry["goals"] += int(st.goals or 0)
            entry["assists"] += int(st.assists or 0)
            if st.average_rating is not None:
                entry["avg_rating"] = float(st.average_rating)
            entry["_overall"] = True
        elif not entry["_overall"] and kind_val in ("league", "cup", "continental"):
            entry["apps"] += apps_cnt
            entry["goals"] += int(st.goals or 0)
            entry["assists"] += int(st.assists or 0)
    return stats_map


def _club_gender_value(club: Any) -> int | None:
    g = getattr(club, "gender", None)
    if g is None:
        return None
    lbl = getattr(getattr(g, "label", None), "name", "")
    if lbl == "MEN":
        return 0
    if lbl == "WOMEN":
        return 1
    raw = getattr(g, "raw", g)
    if not isinstance(raw, bool) and raw in (0, 1):
        return int(raw)
    return None


def _player_gender_code_fields(
    club_uid: int | None,
    loan_parent_uid: int | None,
    hg_club_uids: Iterable[int | None],
    club_genders: dict[int, int],
    team_club_uid: int | None = None,
) -> int:
    found_men = False
    for u in (club_uid, loan_parent_uid, team_club_uid):
        if u is not None:
            g = club_genders.get(u)
            if g == 1:
                return 1
            if g == 0:
                found_men = True
    if found_men:
        return 0
    for u in hg_club_uids:
        if u is not None:
            g = club_genders.get(u)
            if g == 1:
                return 1
            if g == 0:
                found_men = True
    return 0 if found_men else -1


_RELEASE_CLAUSE_LABELS: dict[int, tuple[str, int]] = {
    0: ("Min Fee Release", 0),
    55: ("Active Relegation Release", 0),
    16: ("Foreign Clubs Release", 1),
    17: ("Higher Division Release", 1),
    18: ("Domestic Clubs Release", 1),
    27: ("Champions League Release", 1),
    31: ("Continental Competition Release", 1),
    1: ("Relegation Release", 2),
    2: ("Non-Promotion Release", 2),
}
_RELEASE_CLAUSE_NAME_TO_RAW: dict[str, int] = {
    "MINIMUM_FEE_RELEASE": 0,
    "RELEGATION_RELEASE": 1,
    "NON_PROMOTION_RELEASE": 2,
    "MINIMUM_FEE_RELEASE_FOREIGN": 16,
    "MINIMUM_FEE_RELEASE_DOMESTIC_HIGHER_DIVISION": 17,
    "MINIMUM_FEE_RELEASE_DOMESTIC": 18,
    "MINIMUM_FEE_RELEASE_CHAMPIONS_LEAGUE": 27,
    "MINIMUM_FEE_RELEASE_CONTINENTAL": 31,
    "ACTIVE_RELEGATION_RELEASE": 55,
}


def _extract_release_clause(contract: Any) -> tuple[int | None, str]:
    if contract is None:
        return None, ""
    clauses = getattr(contract, "clauses", None)
    if not clauses:
        return None, ""
    universal: list[int] = []
    scoped: list[int] = []
    info_entries: list[tuple[int, str, int]] = []
    for cl in clauses:
        val = getattr(cl, "value", None)
        if not isinstance(val, (int, float)) or val <= 0:
            continue
        kind = getattr(cl, "kind", None)
        lbl = getattr(kind, "label", None)
        lname = getattr(lbl, "name", "") if lbl is not None else ""
        raw = _RELEASE_CLAUSE_NAME_TO_RAW.get(lname)
        if raw is None:
            raw_cand = getattr(kind, "raw", None)
            if isinstance(raw_cand, int) and raw_cand in _RELEASE_CLAUSE_LABELS:
                raw = raw_cand
        if raw is None:
            continue
        disp, prio = _RELEASE_CLAUSE_LABELS[raw]
        ival = int(val)
        info_entries.append((prio, disp, ival))
        if prio == 0:
            universal.append(ival)
        elif prio == 1:
            scoped.append(ival)
    if universal:
        rc_num: int | None = min(universal)
    elif scoped:
        rc_num = min(scoped)
    else:
        rc_num = None
    info_entries.sort(key=lambda t: (t[0], t[2], t[1]))
    info_str = "|".join(f"{disp}={ival}" for _, disp, ival in info_entries)
    return rc_num, info_str


def _player_db_rows_py(
    players: Iterable[Any],
    stats_by_uid: dict[int, dict[str, Any]],
    club_genders: dict[int, int] | None = None,
) -> Iterator[tuple]:
    player_attr_vec = DwrsEngine.player_attr_vec
    player_pos_tuple = DwrsEngine.player_pos_tuple
    genders = club_genders or {}
    for p in players:
        save_uid = int(p.uid)
        uid = player_export_id(p)
        club_raw = p.club_name or ""
        club = club_raw or "Free Agent"
        club_uid = p.club_uid
        is_free = (not club_raw) or (club_uid is None) or (int(club_uid) < 0)

        prim_id = getattr(p, "nation_id", None)
        sec_ids = getattr(p, "second_nation_ids", ()) or ()
        all_nat_ids = tuple(([int(prim_id)] if prim_id is not None else []) + [
            int(n) for n in sec_ids if n is not None and n != prim_id
        ])
        nat_flags_s, nat_code_s, nat_keys_s, nat_search_s, nat_ids_s = _nations_tuple_meta(all_nat_ids)

        contract = p.contract
        wage_wk = int(contract.wage) if (contract is not None and contract.wage is not None) else 0
        cend = contract.end if contract is not None else None
        squad_status = ""
        if contract is not None and getattr(contract, "squad_status", None) is not None:
            lbl = getattr(contract.squad_status, "label", None)
            if lbl is not None and getattr(lbl, "name", "UNKNOWN") != "UNKNOWN":
                squad_status = lbl.name.replace("_", " ").title()

        raw_val = p.transfer_value
        val_num = int(raw_val) if isinstance(raw_val, (int, float)) else -1
        rc_num, rc_info = _extract_release_clause(contract)

        st = stats_by_uid.get(save_uid)
        avg_r = round(float(st["avg_rating"]), 2) if (st and st.get("avg_rating") is not None) else None
        pers = p.personality
        raw_attrs = p.attributes
        ab = p.ability
        bdate = getattr(p, "birth_date", None)
        age_i = p.age
        ca_i = max(0, min(65535, int(ab.current)))
        pa_raw = max(-1, min(32767, int(ab.potential))) if ab.potential is not None else -1
        pc_raw = max(-32767, min(32767, int(ab.potential_range_code))) if ab.potential_range_code is not None else -32768
        pers_known = 1 if pers is not None else 0
        prof_i = max(0, min(255, int(pers.professionalism) if pers is not None else 10))
        amb_i = max(0, min(255, int(pers.ambition) if pers is not None else 10))
        pres_i = max(0, min(255, int(pers.pressure) if pers is not None else 10))
        det_i = max(0, min(255, int(raw_attrs.determination) if raw_attrs is not None else 10))
        wr_i = max(0, min(255, int(raw_attrs.work_rate) if raw_attrs is not None else 10))
        nf_i = max(0, min(255, int(raw_attrs.natural_fitness) if raw_attrs is not None else 10))
        inj_i = max(0, min(255, int(raw_attrs.injury_proneness) if raw_attrs is not None else 10))
        cons_i = max(0, min(255, int(raw_attrs.consistency) if raw_attrs is not None else 10))
        imp_i = max(0, min(255, int(raw_attrs.important_matches) if raw_attrs is not None else 10))
        inputs = (
            ca_i, pa_raw, pc_raw, age_i if age_i is not None else -1, pers_known,
            prof_i, amb_i, pres_i, det_i, wr_i, nf_i, inj_i, cons_i, imp_i,
        )
        vec = bytes(player_attr_vec(p))
        pos = bytes(player_pos_tuple(p))
        name = p.name or ""
        on_loan = bool(getattr(p, "on_loan", False))
        loan_parent_raw = getattr(p, "loan_parent_club_uid", None)
        if loan_parent_raw is None and on_loan and contract is not None:
            loan_parent_raw = getattr(contract, "club_uid", None)
        loan_parent_uid = int(loan_parent_raw) if loan_parent_raw is not None else None
        hg_clubs = getattr(p, "home_grown_club_uids", ()) or ()
        rep = getattr(p, "reputation", None)
        rep_curr = int(rep.current) if getattr(rep, "current", None) is not None else None
        rep_home = int(rep.home) if getattr(rep, "home", None) is not None else None
        rep_world = int(rep.world) if getattr(rep, "world", None) is not None else None
        rep_bucket = int(rep.bucket) if getattr(rep, "bucket", None) is not None else None
        club_rep_raw = getattr(p, "club_reputation", None)
        club_rep = int(club_rep_raw) if club_rep_raw is not None else None
        gender = _player_gender_code_fields(
            club_uid, loan_parent_uid, hg_clubs, genders, getattr(p, "team_club_uid", None)
        )
        yield (
            uid, save_uid, name, name.lower(), age_i, bdate.isoformat() if bdate is not None else "",
            club, club.lower(), club_uid, int(is_free), gender, nat_flags_s, nat_code_s,
            nat_keys_s, nat_search_s, nat_ids_s,
            ",".join(map(str, getattr(p, "home_grown_nation_ids", ()) or ())),
            ",".join(map(str, hg_clubs)),
            int(getattr(p, "height_cm", 0) or 0), int(getattr(p, "left_foot", 0) or 0),
            int(getattr(p, "right_foot", 0) or 0), int(on_loan), loan_parent_uid,
            val_num, rc_num, rc_info, wage_wk, wage_wk * 52, cend.isoformat() if cend is not None else "", squad_status,
            int(st["caps"]) if st else 0, int(st["apps"]) if st else 0,
            int(st["goals"]) if st else 0, int(st["assists"]) if st else 0, avg_r,
            ca_i, pa_raw, max(0, pa_raw - ca_i), None, None, None,
            prof_i, amb_i, pres_i, det_i, wr_i, nf_i, inj_i, cons_i, imp_i,
            int(pers.loyalty) if pers is not None else 10, int(pers.adaptability) if pers is not None else 10,
            int(pers.sportsmanship) if pers is not None else 10, int(pers.temperament) if pers is not None else 10,
            int(pers.controversy) if pers is not None else 10, int(raw_attrs.versatility) if raw_attrs is not None else 10,
            int(raw_attrs.dirtiness) if raw_attrs is not None else 10,
            rep_curr, rep_home, rep_world, rep_bucket, club_rep,
            *_EMPTY_SUMMARY,
            vec[IDX_PACE], vec[IDX_ACC], vec[IDX_STA], vec[IDX_JMP], vec, pos, _PACK_DEV_14H(*inputs),
            bytes(t.raw for t in p.traits) if getattr(p, "trait_bits", None) is not None else None,
        )


def _with_precomputed_groups(rows: Iterable[tuple], config: dict[str, Any]) -> Iterator[tuple]:
    """Compute Dev% + Positions + Best/Pure IP/OOP summaries BEFORE building SQLite indexes."""
    from parallel_eval import PlayerSlab
    from rust_bridge import HAS_RUST_CORE, eval_groups_rust

    engine = build_engine(config["dwrs"])
    minimum = int(config["dwrs"].get("min_position_rating", 15))
    development = config["development"]
    roles = engine.valid_roles
    n_roles = len(roles)
    all_groups = set(_GROUP_COLUMNS)
    it = iter(rows)
    while batch := list(islice(it, 4096)):
        if HAS_RUST_CORE:
            slab = PlayerSlab.from_cursor(
                "",
                len(batch),
                ((i + 1, row[_IDX_AGE], row[_IDX_ATTR], row[_IDX_ATTR + 1], row[_IDX_ATTR + 2]) for i, row in enumerate(batch)),
            )
            dev, pos, summaries = eval_groups_rust(slab, None, engine, development, all_groups, minimum)
            for i, row in enumerate(batch):
                dev_vals = (dev[3 * i], dev[3 * i + 1], dev[3 * i + 2]) if row[_IDX_AGE] is not None else (None, None, None)
                summary: list[Any] = []
                j8 = 8 * i
                for j in (j8, j8 + 2, j8 + 4, j8 + 6):
                    ri = summaries[j]
                    summary.extend((roles[ri], round(summaries[j + 1] * 0.1, 1)) if ri < n_roles else ("", 0.0))
                summary.extend((decode_pos_mask(pos[2 * i]), int(pos[2 * i + 1])))
                yield (*row[:_IDX_DEV], *dev_vals, *row[_IDX_DEV + 3:_IDX_SUMMARY], *summary, *row[_IDX_SUMMARY + len(_SUMMARY_COLS):])
        else:
            for row in batch:
                attrs, positions, packed = row[_IDX_ATTR:_IDX_ATTR + 3]
                summary_t = _summary_values(engine.evaluate_player_vec(attrs, positions, minimum, include_all_roles=False))
                if row[_IDX_AGE] is not None:
                    proj = compute_development_from_inputs(
                        struct.unpack("<14h", packed), development, is_gk=is_gk_pos_tuple(positions)
                    )
                    dev_vals = (proj.dev_probability, proj.ga_dev_probability, proj.projected_ca)
                else:
                    dev_vals = (None, None, None)
                yield (*row[:_IDX_DEV], *dev_vals, *row[_IDX_DEV + 3:_IDX_SUMMARY], *summary_t, *row[_IDX_SUMMARY + len(_SUMMARY_COLS):])


def _rust_import_rows_and_count(
    save: Any,
    clubs: list[Any],
    club_genders: dict[int, int],
    include_stats: bool,
    config: dict[str, Any],
) -> tuple[Iterator[tuple], int]:
    """Decode game_db + season stats + derived ratings in Rust, returning (row_iter, count)."""
    from fmsave._layouts import (
        ContractLayout,
        PersonBlockLayout,
        PlayerRecordLayout,
        SeasonStatsLayout,
        find_layout,
    )
    from fmsave.models.contracts import SquadStatus
    from fmsave.readers._common import GAME_DB_SECTION, SPAN_REGION
    from parallel_eval import PlayerSlab
    from rust_bridge import (
        HAS_RUST_CORE,
        PLAYER_ROW_STRUCT,
        check_save_parser_compatibility,
        decode_save_players_rust,
        decode_season_stats_rust,
        eval_groups_rust,
        pack_save_layout_blob,
    )

    if not HAS_RUST_CORE:
        raise RuntimeError("Rust core unavailable")
    info = save.info
    compat = check_save_parser_compatibility(core_analyze.fmsave, info)
    if not compat.get("compatible"):
        raise RuntimeError(compat.get("detail") or "Rust save decoder incompatible")

    schema = info.section_schemas.get(GAME_DB_SECTION)
    build = info.build
    p_lay = find_layout(PlayerRecordLayout, GAME_DB_SECTION, schema, build).layout
    per_lay = find_layout(PersonBlockLayout, GAME_DB_SECTION, schema, build).layout
    c_lay = find_layout(ContractLayout, GAME_DB_SECTION, schema, build).layout
    s_lay = find_layout(SeasonStatsLayout, SPAN_REGION, None, build).layout
    layout_blob = pack_save_layout_blob(p_lay, per_lay, c_lay)

    ctx = save._context
    club_idx = ctx.club_index()
    name_pools = ctx.name_pools()
    stats_by_pindex: dict[int, tuple[int, int, int, int, float | None]] = (
        decode_season_stats_rust(save, s_lay) if include_stats else {}
    )
    with ctx.section(GAME_DB_SECTION) as game_db:
        rows_b, var_b, attr_b, pos_b, dev_b, age_b, dense_b, count = decode_save_players_rust(
            game_db, name_pools, layout_blob, info.game_date, club_idx
        )

    # Run vectorized group evaluation ONCE in memory across the contiguous slabs (~19ms for 123k)
    engine = build_engine(config["dwrs"])
    minimum = int(config["dwrs"].get("min_position_rating", 15))
    roles = engine.valid_roles
    n_roles = len(roles)
    row_ids = array("I", range(1, count + 1))
    slab = PlayerSlab(
        source_key="",
        count=count,
        max_row_id=count,
        row_ids=row_ids,
        row_id_contiguous=True,
        row_id_to_idx=None,
        attr_buf=attr_b,
        pos_buf=pos_b,
        dev_buf=dev_b,
        age_known=age_b,
        dense_attr=dense_b,
    )
    dev_arr, pos_arr, sum_arr = eval_groups_rust(
        slab, None, engine, config["development"], set(_GROUP_COLUMNS), minimum
    )

    # Club lookup (with affiliate registration check matching PlayerDecoder.team_fields)
    club_by_uid: dict[int, tuple[str, str, int | None]] = {}
    for c in clubs:
        cuid = int(c.uid)
        cname = c.name or ""
        crep = getattr(c, "reputation", None)
        club_by_uid[cuid] = (cname, cname.lower(), int(crep) if crep is not None else None)
    squad_labels = {
        int(m.value): m.name.replace("_", " ").title()
        for m in SquadStatus
        if int(m.value) >= 0
    }

    var_mv = memoryview(var_b)

    def _iter_rows() -> Iterator[tuple]:
        empty_stats = (0, 0, 0, 0, None)
        MISSING = 0xFFFFFFFF
        _nat_meta_fn = _nations_tuple_meta
        _ymd_fn = _ymd_iso
        _trait_fn = _trait_bytes
        _pos_fn = decode_pos_mask
        _u32 = _UNPACK_U32
        _i32 = _UNPACK_I32
        _stats_get = stats_by_pindex.get
        _club_get = club_by_uid.get
        _sq_get = squad_labels.get
        for i, rec in enumerate(PLAYER_ROW_STRUCT.iter_unpack(memoryview(rows_b))):
            (
                trait_bits, rc_num_raw, export_id, save_uid, pindex,
                club_uid_raw, loan_parent_raw, val_num, wage_wk,
                birth_ymd, contract_end_ymd, ca_i, pa_val, pc_raw,
                nation_id_raw, rep_curr, rep_home, rep_world,
                name_off, name_len, rc_info_off, rc_info_len,
                sec_nat_off, hg_nat_off, hg_club_off, age_i,
                sec_nat_cnt, hg_nat_cnt, hg_club_cnt, height_cm,
                squad_status_raw, rep_bucket, left_foot, right_foot,
                on_loan, pers_known, has_traits, prof_i, amb_i, pres_i,
                det_i, wr_i, nf_i, inj_i, cons_i, imp_i,
                loyalty_i, adapt_i, sport_i, temper_i, controv_i, vers_i, dirt_i,
            ) = rec

            name = var_b[name_off:name_off + name_len].decode("utf-8") if name_len else ""
            rc_info = var_b[rc_info_off:rc_info_off + rc_info_len].decode("utf-8") if rc_info_len else ""

            if club_uid_raw == MISSING:
                club_uid = None
                club_name = "Free Agent"
                club_l = "free agent"
                club_rep = None
                is_free = 1
            else:
                club_uid = club_uid_raw
                cinfo = _club_get(club_uid)
                if cinfo is not None and cinfo[0]:
                    club_name, club_l, club_rep = cinfo
                    is_free = 0
                else:
                    club_name = "Free Agent"
                    club_l = "free agent"
                    club_rep = cinfo[2] if cinfo is not None else None
                    is_free = 1

            loan_parent_uid = None if loan_parent_raw == MISSING else loan_parent_raw

            sec_list = [
                _u32(var_mv, sec_nat_off + k * 4)[0]
                for k in range(sec_nat_cnt)
            ] if sec_nat_cnt else ()
            if nation_id_raw != MISSING:
                prim = nation_id_raw
                all_nat_ids = (prim,) if not sec_list else tuple([prim] + [n for n in sec_list if n != prim])
            else:
                all_nat_ids = tuple(sec_list)
            nat_flags_s, nat_code_s, nat_keys_s, nat_search_s, nat_ids_s = _nat_meta_fn(all_nat_ids)

            hg_nats_s = (
                ",".join(str(_u32(var_mv, hg_nat_off + k * 4)[0]) for k in range(hg_nat_cnt))
                if hg_nat_cnt else ""
            )
            if hg_club_cnt:
                hg_club_vals = [
                    None if (v := _i32(var_mv, hg_club_off + k * 4)[0]) < 0 else v
                    for k in range(hg_club_cnt)
                ]
                hg_clubs_s = ",".join("None" if v is None else str(v) for v in hg_club_vals)
            else:
                hg_club_vals = ()
                hg_clubs_s = ""

            gender = _player_gender_code_fields(club_uid, loan_parent_uid, hg_club_vals, club_genders)
            caps, apps, goals, assists, avg_r = _stats_get(pindex, empty_stats)
            squad_status = _sq_get(squad_status_raw, "") if squad_status_raw != 0xFFFF else ""

            age_out = None if age_i < 0 else age_i
            if age_out is not None and dev_arr is not None:
                d_off = 3 * i
                dp, gdp, pca = dev_arr[d_off], dev_arr[d_off + 1], dev_arr[d_off + 2]
            else:
                dp = gdp = pca = None

            j8 = 8 * i
            bip_ri = sum_arr[j8]
            boop_ri = sum_arr[j8 + 2]
            pip_ri = sum_arr[j8 + 4]
            poop_ri = sum_arr[j8 + 6]

            o54 = i * 54
            o14 = i * 14
            o28 = i * 28
            a54 = attr_b[o54:o54 + 54]
            p14 = pos_b[o14:o14 + 14]
            d28 = dev_b[o28:o28 + 28]

            yield (
                export_id, save_uid, name, name.lower(), age_out, _ymd_fn(birth_ymd),
                club_name, club_l, club_uid, is_free, gender, nat_flags_s, nat_code_s,
                nat_keys_s, nat_search_s, nat_ids_s, hg_nats_s, hg_clubs_s,
                height_cm, left_foot, right_foot, on_loan, loan_parent_uid,
                val_num, None if rc_num_raw < 0 else rc_num_raw, rc_info, wage_wk, wage_wk * 52,
                _ymd_fn(contract_end_ymd), squad_status,
                caps, apps, goals, assists, avg_r,
                ca_i, pa_val, max(0, pa_val - ca_i), dp, gdp, pca,
                prof_i, amb_i, pres_i, det_i, wr_i, nf_i, inj_i, cons_i, imp_i,
                loyalty_i, adapt_i, sport_i, temper_i, controv_i, vers_i, dirt_i,
                rep_curr, rep_home, rep_world, rep_bucket, club_rep,
                roles[bip_ri] if bip_ri < n_roles else "", round(sum_arr[j8 + 1] * 0.1, 1) if bip_ri < n_roles else 0.0,
                roles[boop_ri] if boop_ri < n_roles else "", round(sum_arr[j8 + 3] * 0.1, 1) if boop_ri < n_roles else 0.0,
                roles[pip_ri] if pip_ri < n_roles else "", round(sum_arr[j8 + 5] * 0.1, 1) if pip_ri < n_roles else 0.0,
                roles[poop_ri] if poop_ri < n_roles else "", round(sum_arr[j8 + 7] * 0.1, 1) if poop_ri < n_roles else 0.0,
                _pos_fn(pos_arr[2 * i]), int(pos_arr[2 * i + 1]),
                a54[IDX_PACE], a54[IDX_ACC], a54[IDX_STA], a54[IDX_JMP], a54, p14, d28,
                _trait_fn(trait_bits) if has_traits else None,
            )

    return _iter_rows(), count


def _write_save_db(rows: Iterable[tuple], meta: dict[str, Any], path: Path, database: Path, reader: Any) -> None:
    import tempfile
    with tempfile.NamedTemporaryFile(dir=database.parent, prefix="save-", suffix=".db", delete=False) as f:
        staging = Path(f.name)
    try:
        with closing(sqlite3.connect(staging)) as conn:
            conn.execute("PRAGMA page_size = 8192")
            conn.execute("PRAGMA cache_size = -65536")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA journal_mode = OFF")
            conn.execute("PRAGMA synchronous = OFF")
            conn.executescript(_SAVE_DB_SCHEMA)
            conn.executemany(f"INSERT INTO players ({_SAVE_DB_INSERT_COLS}) VALUES ({_SAVE_DB_INSERT_PH})", rows)
            for sql in _SAVE_DB_INDEXES:
                conn.execute(sql)
            conn.executemany("INSERT INTO meta VALUES (?, ?)", meta.items())
            conn.commit()
        if source_key(path, reader) != meta["source_key"]:
            raise OSError(f"Save changed during import: {path}")
        staging.replace(database)
    finally:
        staging.unlink(missing_ok=True)


def _try_rust_direct_sqlite_import(
    save: Any,
    p: Path,
    expected_key: str,
    include_stats: bool,
    config: dict[str, Any],
    database: Path,
    reader: Any,
) -> tuple[Any, int, int | None, str, int | None, str]:
    """Tier 1+2+3 fast path: concurrent Rust clubs + AVX2/NEON players + stats + direct SQLite write."""
    import tempfile
    from fmsave._container import read_chosen_region_frames, region_frame_heads
    from fmsave._layouts import (
        FULL_SAVE_MINIMUM_GAME_DB_BYTES,
        ContractLayout,
        PersonBlockLayout,
        PlayerRecordLayout,
        SaveSummaryLayout,
        SeasonStatsLayout,
        find_layout,
    )
    from fmsave._save import read_structured_summary
    from fmsave.models.contracts import SquadStatus
    from fmsave.readers._common import GAME_DB_SECTION, SAVE_SUMMARY_SECTION, SPAN_REGION
    from fmsave.readers.clubs import find_club_layouts
    from rust_bridge import (
        HAS_RUST_CORE,
        check_save_parser_compatibility,
        import_save_direct_rust,
        pack_club_layouts_blob,
        pack_save_layout_blob,
        pack_season_layout_blob,
        pack_write_extras_blob,
    )

    if not HAS_RUST_CORE:
        raise RuntimeError("Rust core unavailable")
    info = save.info
    compat = check_save_parser_compatibility(core_analyze.fmsave, info)
    if not compat.get("compatible"):
        raise RuntimeError(compat.get("detail") or "Rust save decoder incompatible")

    schema = info.section_schemas.get(GAME_DB_SECTION)
    build = info.build
    p_lay = find_layout(PlayerRecordLayout, GAME_DB_SECTION, schema, build).layout
    per_lay = find_layout(PersonBlockLayout, GAME_DB_SECTION, schema, build).layout
    c_lay = find_layout(ContractLayout, GAME_DB_SECTION, schema, build).layout
    club_lays = find_club_layouts(schema, build)
    save_blob = pack_save_layout_blob(p_lay, per_lay, c_lay)
    club_blob = pack_club_layouts_blob(club_lays, FULL_SAVE_MINIMUM_GAME_DB_BYTES)

    season_frames_blob = b""
    season_layout_blob = b""
    if include_stats:
        s_lay = find_layout(SeasonStatsLayout, SPAN_REGION, None, build).layout
        season_layout_blob = pack_season_layout_blob(s_lay)
        hdr = b"\x03\x01tad." + struct.pack("<H", int(s_lay.section_schema))
        idx = save._container_index
        spans = [sp for sp, hd in region_frame_heads(idx, SPAN_REGION, len(hdr)) if hd == hdr]
        if not spans:
            raise RuntimeError("Missing season-statistics frame")
        frames = list(read_chosen_region_frames(idx, SPAN_REGION, spans))
        season_frames_blob = struct.pack("<I", len(frames)) + b"".join(
            struct.pack("<I", len(f)) + f for f in frames
        )

    ctx = save._context
    managed_db_id_hint: int | None = None
    managed_uid_override: int | None = None
    try:
        if info.game == "FM27":
            with ctx.section(SAVE_SUMMARY_SECTION) as ss:
                sum_lay = find_layout(
                    SaveSummaryLayout,
                    SAVE_SUMMARY_SECTION,
                    info.section_schemas.get(SAVE_SUMMARY_SECTION),
                    build,
                ).layout
                structured = read_structured_summary(ss, sum_lay, build)
                if structured is not None and structured.profiles:
                    managed_db_id_hint = int(structured.profiles[0][2])
    except Exception:
        managed_db_id_hint = None

    if managed_db_id_hint is None:
        # Non-FM27 or empty structured summary: use fmsave managed_clubs() as safe fallback
        mc = save.managed_clubs()
        if mc:
            managed_uid_override = int(mc[0].club_uid)

    engine = build_engine(config["dwrs"])
    minimum = int(config["dwrs"].get("min_position_rating", 15))
    nations_map = {
        int(nid): _nat_meta(int(nid))
        for nid in core_analyze.NATION_CODES.keys()
    }
    squad_labels = {
        int(m.value): m.name.replace("_", " ").title()
        for m in SquadStatus
        if int(m.value) >= 0
    }
    base_meta = [
        ("source_key", expected_key),
        ("save_path", str(p)),
        ("save_name", p.name),
        ("game", str(info.game)),
        ("build", str(info.build)),
        ("game_date", str(info.game_date)),
        ("stats_ready", "1" if include_stats else "0"),
        ("parser_used", "rust"),
        *((k, str(v)) for k, v in _cache_signatures(config).items()),
    ]
    extras_blob = pack_write_extras_blob(
        nations_map,
        engine.valid_roles,
        squad_labels,
        (IDX_PACE, IDX_ACC, IDX_STA, IDX_JMP),
        base_meta,
    )

    with tempfile.NamedTemporaryFile(dir=database.parent, prefix="save-", suffix=".db", delete=False) as f:
        staging = Path(f.name)
    try:
        # Hold game_db loan FIRST so name_pools() reuses the already-decompressed buffer (0 double decompress!)
        with ctx.section(GAME_DB_SECTION) as game_db:
            name_pools = ctx.name_pools()
            count, managed_uid, club_name, nation_id = import_save_direct_rust(
                game_db,
                name_pools,
                save_blob,
                club_blob,
                season_frames_blob,
                season_layout_blob,
                info.game_date,
                engine,
                config["development"],
                minimum,
                extras_blob,
                staging,
                managed_db_id_hint=managed_db_id_hint,
                managed_uid_override=managed_uid_override,
            )
        if source_key(p, reader) != expected_key:
            raise OSError(f"Save changed during import: {p}")
        staging.replace(database)
    finally:
        staging.unlink(missing_ok=True)

    return info, count, managed_uid, club_name, nation_id, "rust"


def import_save(
    p: Path,
    expected_key: str,
    include_stats: bool,
    config: dict[str, Any],
    database: Path,
    reader: Any = core_analyze.fmsave,
    *,
    parser_mode: str | None = None,
) -> tuple[Any, int, int | None, str, int | None, str]:
    """Import save into staging SQLite DB with precomputed ratings/dev.

    Returns (save_info, player_count, managed_club_uid, managed_club_name, managed_nation_id, used_parser).
    """
    req_mode = str(parser_mode or config.get("save_parser_mode") or "rust").strip().lower()
    if req_mode not in ("rust", "python"):
        req_mode = "rust"

    used_parser = "python"
    rows_iter: Iterable[tuple]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with core_analyze.open_save_in_memory(p, reader) as save:
            info = save.info
            can_try_rust = (
                req_mode == "rust"
                and hasattr(save, "_context")
                and hasattr(save, "_container_index")
            )
            if can_try_rust:
                try:
                    return _try_rust_direct_sqlite_import(
                        save, p, expected_key, include_stats, config, database, reader
                    )
                except OSError:
                    raise
                except Exception:
                    pass

            managed = save.managed_clubs()
            managed_uid = managed[0].club_uid if managed else None
            clubs = list(save.clubs())
            club_genders = {
                int(c.uid): g for c in clubs if (g := _club_gender_value(c)) is not None
            }
            club = next((c for c in clubs if c.uid == managed_uid), None)
            club_name = club.name if club is not None else ""
            nation_id = getattr(club, "nation_id", None)

            if can_try_rust:
                try:
                    rows_iter, count = _rust_import_rows_and_count(
                        save, clubs, club_genders, include_stats, config
                    )
                    used_parser = "rust"
                except Exception:
                    can_try_rust = False

            if not can_try_rust:
                players = save.players()
                count = len(players)
                stats_map = _season_stats_py(save) if include_stats else {}
                base_rows = _player_db_rows_py(players, stats_map, club_genders)
                rows_iter = _with_precomputed_groups(base_rows, config) if count >= 500 else base_rows
                used_parser = "python"

    meta = {
        "source_key": expected_key,
        "save_path": str(p),
        "save_name": p.name,
        "game": info.game,
        "build": info.build,
        "game_date": str(info.game_date),
        "managed_club_uid": "" if managed_uid is None else str(managed_uid),
        "managed_club_name": club_name,
        "managed_club_nation_id": "" if nation_id is None else str(nation_id),
        "player_count": str(count),
        "stats_ready": "1" if include_stats else "0",
        "parser_used": used_parser,
        **_cache_signatures(config),
    }
    _write_save_db(rows_iter, meta, p, database, reader)
    return info, count, managed_uid, club_name, nation_id, used_parser


def ensure_season_stats_db(conn: sqlite3.Connection, meta: dict[str, str], parser_mode: str = "rust") -> None:
    if meta.get("stats_ready") != "0":
        return
    path = Path(meta["save_path"])
    if not path.is_file() or source_key(path) != meta["source_key"]:
        raise ValueError("Reload the save to read season statistics for this version.")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with core_analyze.open_save_in_memory(path, core_analyze.fmsave) as save:
            used_rust = False
            if str(parser_mode).lower() == "rust" and hasattr(save, "_context") and hasattr(save, "_container_index"):
                try:
                    from fmsave._layouts import SeasonStatsLayout, find_layout
                    from fmsave.readers._common import SPAN_REGION
                    from rust_bridge import HAS_RUST_CORE, decode_season_stats_rust

                    if HAS_RUST_CORE:
                        s_lay = find_layout(SeasonStatsLayout, SPAN_REGION, None, save.info.build).layout
                        p_stats = decode_season_stats_rust(save, s_lay)
                        records = save._context.player_records()
                        uids = records.uids
                        pidxs = records.pindexes
                        amb = records.ambiguous_positions
                        updates = []
                        empty = (0, 0, 0, 0, None)
                        for pos, pidx in enumerate(pidxs):
                            if pos in amb:
                                continue
                            st = p_stats.get(int(pidx))
                            if st is not None:
                                caps, apps, goals, assists, avg_r = st
                                updates.append((caps, apps, goals, assists, avg_r, int(uids[pos])))
                        if updates:
                            conn.executemany(
                                "UPDATE players SET caps=?, apps=?, goals=?, assists=?, avg_rating=? WHERE save_uid=?",
                                updates,
                            )
                        used_rust = True
                except Exception:
                    used_rust = False
            if not used_rust:
                stats = _season_stats_py(save)
                conn.executemany(
                    "UPDATE players SET caps=?, apps=?, goals=?, assists=?, avg_rating=? WHERE save_uid=?",
                    (
                        (v["caps"], v["apps"], v["goals"], v["assists"],
                         round(v["avg_rating"], 2) if v["avg_rating"] is not None else None, uid)
                        for uid, v in stats.items()
                    ),
                )
    if source_key(path) != meta["source_key"]:
        raise ValueError("The save changed while reading season statistics. Reload the save.")
    conn.execute("UPDATE meta SET value='1' WHERE key='stats_ready'")


def main(args: list[str]) -> int:
    if args and args[0] == "--check-compat":
        import rust_bridge

        sys.dont_write_bytecode = bool(sys.flags.dont_write_bytecode)
        res = rust_bridge.check_save_parser_compatibility()
        print(json.dumps(res))
        return 0
    path_s, inc_flag, db_s = args[:3]
    parser_mode = args[3] if len(args) > 3 else None
    stdin_txt = sys.stdin.read()
    config = json.loads(stdin_txt) if stdin_txt.strip() else core_analyze.load_config(LOGIC_DIR / "config.json")
    save_path = Path(path_s).expanduser()
    reader = core_analyze.fmsave
    sys.dont_write_bytecode = bool(sys.flags.dont_write_bytecode)
    import_save(
        save_path,
        source_key(save_path, reader),
        inc_flag == "1",
        config,
        Path(db_s),
        reader,
        parser_mode=parser_mode,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

