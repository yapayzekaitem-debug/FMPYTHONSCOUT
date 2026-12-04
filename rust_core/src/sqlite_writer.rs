// Zero-bloat dynamic SQLite3 C API writer: resolves the 13 frozen SQLite3 symbols from Python's
// already-loaded sqlite3.dll / libsqlite3.so / libsqlite3.dylib at runtime (0 KB SQLite bloat,
// 0 C cross-compilation) and bulk-inserts decoded players + meta + indexes directly from Rust.

use std::collections::HashMap;
use std::ffi::{c_char, c_double, c_int, c_void, CString};
use std::fmt::Write as FmtWrite;

use crate::club_decode::DecodedClubs;
use crate::save_decode::{OutPlayerRow, OutSeasonEntry};

const SQLITE_OK: c_int = 0;
const SQLITE_DONE: c_int = 101;
const SQLITE_OPEN_READWRITE: c_int = 0x0000_0002;
const SQLITE_OPEN_CREATE: c_int = 0x0000_0004;
// SQLITE_TRANSIENT = (void(*)(void*))-1
const SQLITE_TRANSIENT: usize = usize::MAX;
const MISSING_U32: u32 = 0xFFFF_FFFF;

const POS_LABELS: [&str; 14] = [
    "GK", "D (C)", "D (L)", "D (R)", "WB (L)", "WB (R)", "DM",
    "M (C)", "M (L)", "M (R)", "AM (C)", "AM (L)", "AM (R)", "ST (C)",
];

const SCHEMA_SQL: &str = "\
PRAGMA page_size = 8192;\
PRAGMA cache_size = -65536;\
PRAGMA temp_store = MEMORY;\
PRAGMA journal_mode = OFF;\
PRAGMA synchronous = OFF;\
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);\
CREATE TABLE IF NOT EXISTS players (\
    row_id INTEGER PRIMARY KEY,\
    uid INTEGER, save_uid INTEGER UNIQUE, name TEXT, name_l TEXT, age INTEGER,\
    birth_date TEXT, club TEXT, club_l TEXT, club_uid INTEGER, is_free INTEGER, gender INTEGER,\
    nation_flags TEXT, nation_code TEXT, nation_keys TEXT, nation_search TEXT,\
    nation_ids TEXT, hg_nation_ids TEXT, hg_club_uids TEXT, height_num INTEGER,\
    left_foot INTEGER, right_foot INTEGER, on_loan INTEGER, loan_parent_club_uid INTEGER,\
    value_num INTEGER, release_clause_num INTEGER, release_clause_info TEXT, wage_wk_num INTEGER, wage_yr_num INTEGER,\
    contract_end_str TEXT, squad_status TEXT,\
    caps INTEGER, apps INTEGER, goals INTEGER, assists INTEGER, avg_rating REAL,\
    ca INTEGER, pa INTEGER, gap INTEGER, dev_pct REAL, ga_dev_pct REAL, proj_ca REAL,\
    prof INTEGER, amb INTEGER, pres INTEGER, det INTEGER, work_rate INTEGER,\
    nat_fit INTEGER, inj INTEGER, cons INTEGER, imp_m INTEGER,\
    loyalty INTEGER, adaptability INTEGER, sportsmanship INTEGER,\
    temperament INTEGER, controversy INTEGER, versatility INTEGER, dirtiness INTEGER,\
    rep_current INTEGER, rep_home INTEGER, rep_world INTEGER, rep_bucket INTEGER, club_reputation INTEGER,\
    best_ip_role TEXT, best_ip_score REAL, best_oop_role TEXT, best_oop_score REAL,\
    pure_ip_role TEXT, pure_ip_score REAL, pure_oop_role TEXT, pure_oop_score REAL,\
    positions TEXT, is_gk INTEGER,\
    pace INTEGER, acc INTEGER, sta INTEGER, jmp INTEGER,\
    attr_vec BLOB, pos_tuple BLOB, dev_inputs BLOB, skill_ids BLOB\
);";

const INSERT_SQL: &str = "\
INSERT INTO players (\
    uid, save_uid, name, name_l, age, birth_date, club, club_l, club_uid, is_free, gender,\
    nation_flags, nation_code, nation_keys, nation_search, nation_ids, hg_nation_ids, hg_club_uids,\
    height_num, left_foot, right_foot, on_loan, loan_parent_club_uid, value_num, release_clause_num, release_clause_info, wage_wk_num, wage_yr_num,\
    contract_end_str, squad_status, caps, apps, goals, assists, avg_rating,\
    ca, pa, gap, dev_pct, ga_dev_pct, proj_ca,\
    prof, amb, pres, det, work_rate, nat_fit, inj, cons, imp_m,\
    loyalty, adaptability, sportsmanship, temperament, controversy, versatility, dirtiness,\
    rep_current, rep_home, rep_world, rep_bucket, club_reputation,\
    best_ip_role, best_ip_score, best_oop_role, best_oop_score,\
    pure_ip_role, pure_ip_score, pure_oop_role, pure_oop_score,\
    positions, is_gk, pace, acc, sta, jmp, attr_vec, pos_tuple, dev_inputs, skill_ids\
) VALUES (\
    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,\
    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,\
    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,\
    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?\
);";

const INDEXES_SQL: &str = "\
CREATE INDEX IF NOT EXISTS idx_uid ON players(uid);\
CREATE INDEX IF NOT EXISTS idx_ca ON players(ca);\
CREATE INDEX IF NOT EXISTS idx_pa ON players(pa);\
CREATE INDEX IF NOT EXISTS idx_proj_ca ON players(proj_ca);\
CREATE INDEX IF NOT EXISTS idx_dev_pct ON players(dev_pct);\
CREATE INDEX IF NOT EXISTS idx_ga_dev_pct ON players(ga_dev_pct);\
CREATE INDEX IF NOT EXISTS idx_age ON players(age);\
CREATE INDEX IF NOT EXISTS idx_club_uid ON players(club_uid);\
CREATE INDEX IF NOT EXISTS idx_loan_parent_club_uid ON players(loan_parent_club_uid);\
CREATE INDEX IF NOT EXISTS idx_is_free ON players(is_free) WHERE is_free = 1;\
CREATE INDEX IF NOT EXISTS idx_gender ON players(gender);\
CREATE INDEX IF NOT EXISTS idx_best_ip_score ON players(best_ip_score);";

type SqliteDb = c_void;
type SqliteStmt = c_void;

type FnOpenV2 = unsafe extern "C" fn(*const c_char, *mut *mut SqliteDb, c_int, *const c_char) -> c_int;
type FnCloseV2 = unsafe extern "C" fn(*mut SqliteDb) -> c_int;
type FnExec = unsafe extern "C" fn(*mut SqliteDb, *const c_char, *const c_void, *mut c_void, *mut *mut c_char) -> c_int;
type FnPrepareV2 = unsafe extern "C" fn(*mut SqliteDb, *const c_char, c_int, *mut *mut SqliteStmt, *mut *const c_char) -> c_int;
type FnStep = unsafe extern "C" fn(*mut SqliteStmt) -> c_int;
type FnReset = unsafe extern "C" fn(*mut SqliteStmt) -> c_int;
type FnFinalize = unsafe extern "C" fn(*mut SqliteStmt) -> c_int;
type FnBindInt64 = unsafe extern "C" fn(*mut SqliteStmt, c_int, i64) -> c_int;
type FnBindDouble = unsafe extern "C" fn(*mut SqliteStmt, c_int, c_double) -> c_int;
type FnBindText = unsafe extern "C" fn(*mut SqliteStmt, c_int, *const c_char, c_int, usize) -> c_int;
type FnBindBlob = unsafe extern "C" fn(*mut SqliteStmt, c_int, *const c_void, c_int, usize) -> c_int;
type FnBindNull = unsafe extern "C" fn(*mut SqliteStmt, c_int) -> c_int;

#[cfg(windows)]
mod dynload {
    use std::ffi::{c_char, c_void};

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetModuleHandleA(lpModuleName: *const c_char) -> *mut c_void;
        fn LoadLibraryA(lpLibFileName: *const c_char) -> *mut c_void;
        fn GetProcAddress(hModule: *mut c_void, lpProcName: *const c_char) -> *mut c_void;
    }

    pub unsafe fn open_sqlite_handle(hint: Option<&str>) -> Option<*mut c_void> {
        let name = b"sqlite3.dll\0";
        let h = unsafe { GetModuleHandleA(name.as_ptr() as *const c_char) };
        if !h.is_null() {
            return Some(h);
        }
        if let Some(p) = hint {
            if let Ok(cs) = std::ffi::CString::new(p) {
                let h2 = unsafe { LoadLibraryA(cs.as_ptr()) };
                if !h2.is_null() {
                    return Some(h2);
                }
            }
        }
        let h3 = unsafe { LoadLibraryA(name.as_ptr() as *const c_char) };
        if !h3.is_null() {
            return Some(h3);
        }
        None
    }

    pub unsafe fn get_sym(handle: *mut c_void, sym: &[u8]) -> Option<*mut c_void> {
        let p = unsafe { GetProcAddress(handle, sym.as_ptr() as *const c_char) };
        if p.is_null() { None } else { Some(p) }
    }
}

#[cfg(unix)]
mod dynload {
    use std::ffi::{c_char, c_int, c_void};

    const RTLD_NOW: c_int = 2;
    #[cfg(target_os = "macos")]
    const RTLD_DEFAULT: *mut c_void = (-2isize) as *mut c_void;
    #[cfg(not(target_os = "macos"))]
    const RTLD_DEFAULT: *mut c_void = std::ptr::null_mut();

    unsafe extern "C" {
        fn dlopen(filename: *const c_char, flag: c_int) -> *mut c_void;
        fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
    }

    pub unsafe fn open_sqlite_handle(hint: Option<&str>) -> Option<*mut c_void> {
        // First try symbols already loaded into the process (e.g. Python's _sqlite3).
        let probe = unsafe { dlsym(RTLD_DEFAULT, b"sqlite3_open_v2\0".as_ptr() as *const c_char) };
        if !probe.is_null() {
            return Some(RTLD_DEFAULT);
        }
        if let Some(p) = hint {
            if let Ok(cs) = std::ffi::CString::new(p) {
                let h = unsafe { dlopen(cs.as_ptr(), RTLD_NOW) };
                if !h.is_null() {
                    return Some(h);
                }
            }
        }
        #[cfg(target_os = "macos")]
        let candidates: &[&[u8]] = &[b"/usr/lib/libsqlite3.dylib\0", b"libsqlite3.dylib\0"];
        #[cfg(not(target_os = "macos"))]
        let candidates: &[&[u8]] = &[b"libsqlite3.so.0\0", b"libsqlite3.so\0"];
        for &c in candidates {
            let h = unsafe { dlopen(c.as_ptr() as *const c_char, RTLD_NOW) };
            if !h.is_null() {
                return Some(h);
            }
        }
        None
    }

    pub unsafe fn get_sym(handle: *mut c_void, sym: &[u8]) -> Option<*mut c_void> {
        let p = unsafe { dlsym(handle, sym.as_ptr() as *const c_char) };
        if p.is_null() { None } else { Some(p) }
    }
}

struct SqliteApi {
    open_v2: FnOpenV2,
    close_v2: FnCloseV2,
    exec: FnExec,
    prepare_v2: FnPrepareV2,
    step: FnStep,
    reset: FnReset,
    finalize: FnFinalize,
    bind_int64: FnBindInt64,
    bind_double: FnBindDouble,
    bind_text: FnBindText,
    bind_blob: FnBindBlob,
    bind_null: FnBindNull,
}

impl SqliteApi {
    fn load(hint: Option<&str>) -> Option<Self> {
        unsafe {
            let h = dynload::open_sqlite_handle(hint)?;
            macro_rules! load_fn {
                ($name:literal, $ty:ty) => {{
                    let ptr = dynload::get_sym(h, $name)?;
                    std::mem::transmute::<*mut c_void, $ty>(ptr)
                }};
            }
            Some(Self {
                open_v2: load_fn!(b"sqlite3_open_v2\0", FnOpenV2),
                close_v2: load_fn!(b"sqlite3_close_v2\0", FnCloseV2),
                exec: load_fn!(b"sqlite3_exec\0", FnExec),
                prepare_v2: load_fn!(b"sqlite3_prepare_v2\0", FnPrepareV2),
                step: load_fn!(b"sqlite3_step\0", FnStep),
                reset: load_fn!(b"sqlite3_reset\0", FnReset),
                finalize: load_fn!(b"sqlite3_finalize\0", FnFinalize),
                bind_int64: load_fn!(b"sqlite3_bind_int64\0", FnBindInt64),
                bind_double: load_fn!(b"sqlite3_bind_double\0", FnBindDouble),
                bind_text: load_fn!(b"sqlite3_bind_text\0", FnBindText),
                bind_blob: load_fn!(b"sqlite3_bind_blob\0", FnBindBlob),
                bind_null: load_fn!(b"sqlite3_bind_null\0", FnBindNull),
            })
        }
    }

    unsafe fn exec_str(&self, db: *mut SqliteDb, sql: &str) -> bool {
        let Ok(cs) = CString::new(sql) else {
            return false;
        };
        unsafe {
            (self.exec)(
                db,
                cs.as_ptr(),
                std::ptr::null(),
                std::ptr::null_mut(),
                std::ptr::null_mut(),
            ) == SQLITE_OK
        }
    }

    #[inline(always)]
    unsafe fn bind_str(&self, stmt: *mut SqliteStmt, col: c_int, s: &str) {
        unsafe {
            (self.bind_text)(
                stmt,
                col,
                s.as_ptr() as *const c_char,
                s.len() as c_int,
                SQLITE_TRANSIENT,
            );
        }
    }

    #[inline(always)]
    unsafe fn bind_bytes(&self, stmt: *mut SqliteStmt, col: c_int, b: &[u8]) {
        unsafe {
            (self.bind_blob)(
                stmt,
                col,
                b.as_ptr() as *const c_void,
                b.len() as c_int,
                SQLITE_TRANSIENT,
            );
        }
    }
}

pub struct NationInfo {
    pub flag: String,
    pub label: String,
    pub svg_key: String,
}

pub struct WriteExtras {
    pub nations: HashMap<u32, NationInfo>,
    pub roles: Vec<String>,
    pub squad_labels: HashMap<u16, String>,
    pub idx_pace: usize,
    pub idx_acc: usize,
    pub idx_sta: usize,
    pub idx_jmp: usize,
    pub meta_pairs: Vec<(String, String)>,
}

fn read_u16_le(b: &[u8], pos: &mut usize) -> Option<u16> {
    let s = b.get(*pos..*pos + 2)?;
    *pos += 2;
    Some(u16::from_le_bytes([s[0], s[1]]))
}

fn read_u32_le(b: &[u8], pos: &mut usize) -> Option<u32> {
    let s = b.get(*pos..*pos + 4)?;
    *pos += 4;
    Some(u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
}

fn read_str_u16(b: &[u8], pos: &mut usize) -> Option<String> {
    let n = read_u16_le(b, pos)? as usize;
    let s = b.get(*pos..*pos + n)?;
    *pos += n;
    std::str::from_utf8(s).ok().map(str::to_owned)
}

impl WriteExtras {
    pub fn parse(blob: &[u8]) -> Option<Self> {
        let mut pos = 0usize;
        if read_u32_le(blob, &mut pos)? != 0x464D_4558 {
            // 'FMEX'
            return None;
        }
        let idx_pace = *blob.get(pos)? as usize;
        let idx_acc = *blob.get(pos + 1)? as usize;
        let idx_sta = *blob.get(pos + 2)? as usize;
        let idx_jmp = *blob.get(pos + 3)? as usize;
        pos += 4;

        let n_nations = read_u32_le(blob, &mut pos)? as usize;
        let mut nations = HashMap::with_capacity(n_nations);
        for _ in 0..n_nations {
            let nid = read_u32_le(blob, &mut pos)?;
            let flag = read_str_u16(blob, &mut pos)?;
            let label = read_str_u16(blob, &mut pos)?;
            let svg_key = read_str_u16(blob, &mut pos)?;
            nations.insert(nid, NationInfo { flag, label, svg_key });
        }

        let n_roles = read_u16_le(blob, &mut pos)? as usize;
        let mut roles = Vec::with_capacity(n_roles);
        for _ in 0..n_roles {
            roles.push(read_str_u16(blob, &mut pos)?);
        }

        let n_sq = read_u16_le(blob, &mut pos)? as usize;
        let mut squad_labels = HashMap::with_capacity(n_sq);
        for _ in 0..n_sq {
            let code = read_u16_le(blob, &mut pos)?;
            let lbl = read_str_u16(blob, &mut pos)?;
            squad_labels.insert(code, lbl);
        }

        let n_meta = read_u16_le(blob, &mut pos)? as usize;
        let mut meta_pairs = Vec::with_capacity(n_meta);
        for _ in 0..n_meta {
            let k = read_str_u16(blob, &mut pos)?;
            let v = read_str_u16(blob, &mut pos)?;
            meta_pairs.push((k, v));
        }

        Some(Self {
            nations,
            roles,
            squad_labels,
            idx_pace,
            idx_acc,
            idx_sta,
            idx_jmp,
            meta_pairs,
        })
    }
}

#[inline(always)]
fn fmt_ymd(ymd: u32, out: &mut String) {
    out.clear();
    if ymd == 0 {
        return;
    }
    let y = ymd / 10_000;
    let m = (ymd / 100) % 100;
    let d = ymd % 100;
    let _ = write!(out, "{:04}-{:02}-{:02}", y, m, d);
}

#[inline(always)]
fn fmt_pos_mask(mask: u16, out: &mut String) {
    out.clear();
    if mask == 0 {
        return;
    }
    let mut first = true;
    for i in 0..14 {
        if (mask & (1u16 << i)) != 0 {
            if !first {
                out.push_str(", ");
            }
            out.push_str(POS_LABELS[i]);
            first = false;
        }
    }
}

#[inline(always)]
fn fill_trait_bytes(mut mask: u64, out: &mut Vec<u8>) {
    out.clear();
    while mask != 0 {
        let bit = mask.trailing_zeros() as u8;
        out.push(bit);
        mask &= mask - 1;
    }
}

pub fn write_save_db_direct(
    db_path: &str,
    sqlite_hint: Option<&str>,
    rows: &[OutPlayerRow],
    var_buf: &[u8],
    attr_buf: &[u8],
    pos_buf: &[u8],
    dev_buf: &[u8],
    dev_out: &[f64],
    pos_out: &[u16],
    sum_out: &[u16],
    clubs: &DecodedClubs,
    stats_map: &HashMap<u32, OutSeasonEntry>,
    extras: &WriteExtras,
    managed_club_uid: Option<u32>,
    managed_club_name: &str,
    managed_nation_id: Option<u32>,
) -> bool {
    let Some(api) = SqliteApi::load(sqlite_hint) else {
        return false;
    };
    let Ok(c_path) = CString::new(db_path) else {
        return false;
    };
    let mut db: *mut SqliteDb = std::ptr::null_mut();
    unsafe {
        if (api.open_v2)(
            c_path.as_ptr(),
            &mut db,
            SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE,
            std::ptr::null(),
        ) != SQLITE_OK
            || db.is_null()
        {
            if !db.is_null() {
                (api.close_v2)(db);
            }
            return false;
        }
    }

    let ok = unsafe {
        let mut success = api.exec_str(db, SCHEMA_SQL) && api.exec_str(db, "BEGIN");
        if success {
            let c_ins = CString::new(INSERT_SQL).unwrap();
            let mut stmt: *mut SqliteStmt = std::ptr::null_mut();
            if (api.prepare_v2)(db, c_ins.as_ptr(), -1, &mut stmt, std::ptr::null_mut()) != SQLITE_OK
                || stmt.is_null()
            {
                success = false;
            } else {
                // Reusable scratch buffers — ZERO per-row heap allocations!
                let mut s_birth = String::with_capacity(16);
                let mut s_cend = String::with_capacity(16);
                let mut s_nflags = String::with_capacity(32);
                let mut s_ncode = String::with_capacity(24);
                let mut s_nkeys = String::with_capacity(24);
                let mut s_nsearch = String::with_capacity(48);
                let mut s_nids = String::with_capacity(24);
                let mut s_hgnats = String::with_capacity(24);
                let mut s_hgclubs = String::with_capacity(32);
                let mut s_pos = String::with_capacity(48);
                let mut s_namel = String::with_capacity(64);
                let mut v_all_nats: Vec<u32> = Vec::with_capacity(8);
                let mut v_hg_clubs: Vec<i32> = Vec::with_capacity(8);
                let mut v_traits: Vec<u8> = Vec::with_capacity(16);

                let n_roles = extras.roles.len();
                let ipace = extras.idx_pace;
                let iacc = extras.idx_acc;
                let ista = extras.idx_sta;
                let ijmp = extras.idx_jmp;

                for (i, r) in rows.iter().enumerate() {
                    let name = if r.name_len > 0 {
                        let s = r.name_off as usize;
                        let e = s + r.name_len as usize;
                        std::str::from_utf8(var_buf.get(s..e).unwrap_or(&[])).unwrap_or("")
                    } else {
                        ""
                    };
                    s_namel.clear();
                    for ch in name.chars() {
                        for lc in ch.to_lowercase() {
                            s_namel.push(lc);
                        }
                    }

                    let rc_info = if r.rc_info_len > 0 {
                        let s = r.rc_info_off as usize;
                        let e = s + r.rc_info_len as usize;
                        std::str::from_utf8(var_buf.get(s..e).unwrap_or(&[])).unwrap_or("")
                    } else {
                        ""
                    };

                    // Club lookup
                    let (club_uid_opt, club_name, club_l, club_rep, is_free, club_gender) =
                        if r.club_uid == MISSING_U32 {
                            (None, "Free Agent", "free agent", None, 1i64, -1i8)
                        } else if let Some(ce) = clubs.clubs_by_uid.get(&r.club_uid) {
                            if !ce.name.is_empty() {
                                (
                                    Some(r.club_uid),
                                    ce.name.as_str(),
                                    ce.name_l.as_str(),
                                    ce.reputation,
                                    0i64,
                                    ce.gender,
                                )
                            } else {
                                (
                                    Some(r.club_uid),
                                    "Free Agent",
                                    "free agent",
                                    ce.reputation,
                                    1i64,
                                    ce.gender,
                                )
                            }
                        } else {
                            (Some(r.club_uid), "Free Agent", "free agent", None, 1i64, -1i8)
                        };

                    let loan_parent_opt = if r.loan_parent_club_uid == MISSING_U32 {
                        None
                    } else {
                        Some(r.loan_parent_club_uid)
                    };

                    // HG clubs + gender inference
                    v_hg_clubs.clear();
                    s_hgclubs.clear();
                    if r.hg_club_cnt > 0 {
                        let base = r.hg_club_off as usize;
                        for k in 0..r.hg_club_cnt as usize {
                            let off = base + k * 4;
                            let val = i32::from_le_bytes([
                                var_buf[off],
                                var_buf[off + 1],
                                var_buf[off + 2],
                                var_buf[off + 3],
                            ]);
                            v_hg_clubs.push(val);
                            if k > 0 {
                                s_hgclubs.push(',');
                            }
                            if val < 0 {
                                s_hgclubs.push_str("None");
                            } else {
                                let _ = write!(s_hgclubs, "{}", val);
                            }
                        }
                    }

                    // Player gender matching _player_gender_code_fields
                    let mut gender: i64 = -1;
                    let mut found_men = false;
                    if club_gender == 1 {
                        gender = 1;
                    } else {
                        if club_gender == 0 {
                            found_men = true;
                        }
                        if let Some(lp) = loan_parent_opt {
                            if let Some(ce) = clubs.clubs_by_uid.get(&lp) {
                                if ce.gender == 1 {
                                    gender = 1;
                                } else if ce.gender == 0 {
                                    found_men = true;
                                }
                            }
                        }
                        if gender != 1 {
                            if found_men {
                                gender = 0;
                            } else {
                                for &hgu in &v_hg_clubs {
                                    if hgu >= 0 {
                                        if let Some(ce) = clubs.clubs_by_uid.get(&(hgu as u32)) {
                                            if ce.gender == 1 {
                                                gender = 1;
                                                break;
                                            } else if ce.gender == 0 {
                                                found_men = true;
                                            }
                                        }
                                    }
                                }
                                if gender != 1 && found_men {
                                    gender = 0;
                                }
                            }
                        }
                    }

                    // Nations
                    v_all_nats.clear();
                    if r.nation_id != MISSING_U32 {
                        v_all_nats.push(r.nation_id);
                    }
                    if r.sec_nat_cnt > 0 {
                        let base = r.sec_nat_off as usize;
                        for k in 0..r.sec_nat_cnt as usize {
                            let off = base + k * 4;
                            let nid = u32::from_le_bytes([
                                var_buf[off],
                                var_buf[off + 1],
                                var_buf[off + 2],
                                var_buf[off + 3],
                            ]);
                            if !v_all_nats.contains(&nid) {
                                v_all_nats.push(nid);
                            }
                        }
                    }
                    s_nflags.clear();
                    s_ncode.clear();
                    s_nkeys.clear();
                    s_nsearch.clear();
                    s_nids.clear();
                    for (k, &nid) in v_all_nats.iter().enumerate() {
                        if k > 0 {
                            s_nflags.push_str(", ");
                            s_ncode.push_str(", ");
                            s_nkeys.push(',');
                            s_nsearch.push(' ');
                            s_nids.push(',');
                        }
                        let _ = write!(s_nids, "{}", nid);
                        if let Some(ni) = extras.nations.get(&nid) {
                            s_nflags.push_str(&ni.flag);
                            s_ncode.push_str(&ni.label);
                            s_nkeys.push_str(&ni.svg_key);
                            for ch in ni.label.chars() {
                                for lc in ch.to_lowercase() {
                                    s_nsearch.push(lc);
                                }
                            }
                            s_nsearch.push(' ');
                            for ch in ni.svg_key.chars() {
                                for lc in ch.to_lowercase() {
                                    s_nsearch.push(lc);
                                }
                            }
                        } else {
                            s_nflags.push_str("\u{1F3F3}\u{FE0F}");
                            let _ = write!(s_ncode, "#{}", nid);
                            s_nkeys.push_str("XX");
                            let _ = write!(s_nsearch, "#{} xx", nid);
                        }
                    }

                    // HG nations
                    s_hgnats.clear();
                    if r.hg_nat_cnt > 0 {
                        let base = r.hg_nat_off as usize;
                        for k in 0..r.hg_nat_cnt as usize {
                            let off = base + k * 4;
                            let nid = u32::from_le_bytes([
                                var_buf[off],
                                var_buf[off + 1],
                                var_buf[off + 2],
                                var_buf[off + 3],
                            ]);
                            if k > 0 {
                                s_hgnats.push(',');
                            }
                            let _ = write!(s_hgnats, "{}", nid);
                        }
                    }

                    fmt_ymd(r.birth_ymd, &mut s_birth);
                    fmt_ymd(r.contract_end_ymd, &mut s_cend);
                    let squad_s = if r.squad_status_raw == 0xFFFF {
                        ""
                    } else {
                        extras
                            .squad_labels
                            .get(&r.squad_status_raw)
                            .map(String::as_str)
                            .unwrap_or("")
                    };

                    let st = stats_map.get(&r.pindex);
                    let (caps, apps, goals, assists, avg_opt) = match st {
                        Some(se) => (
                            se.caps as i64,
                            se.apps as i64,
                            se.goals as i64,
                            se.assists as i64,
                            if se.has_avg != 0 {
                                Some(crate::py_round_2(se.avg_rating))
                            } else {
                                None
                            },
                        ),
                        None => (0, 0, 0, 0, None),
                    };

                    let j8 = 8 * i;
                    let bip_ri = sum_out[j8] as usize;
                    let boop_ri = sum_out[j8 + 2] as usize;
                    let pip_ri = sum_out[j8 + 4] as usize;
                    let poop_ri = sum_out[j8 + 6] as usize;

                    let (bip_r, bip_s) = if bip_ri < n_roles {
                        (extras.roles[bip_ri].as_str(), (sum_out[j8 + 1] as f64) / 10.0)
                    } else {
                        ("", 0.0)
                    };
                    let (boop_r, boop_s) = if boop_ri < n_roles {
                        (extras.roles[boop_ri].as_str(), (sum_out[j8 + 3] as f64) / 10.0)
                    } else {
                        ("", 0.0)
                    };
                    let (pip_r, pip_s) = if pip_ri < n_roles {
                        (extras.roles[pip_ri].as_str(), (sum_out[j8 + 5] as f64) / 10.0)
                    } else {
                        ("", 0.0)
                    };
                    let (poop_r, poop_s) = if poop_ri < n_roles {
                        (extras.roles[poop_ri].as_str(), (sum_out[j8 + 7] as f64) / 10.0)
                    } else {
                        ("", 0.0)
                    };

                    fmt_pos_mask(pos_out[2 * i], &mut s_pos);
                    let is_gk = pos_out[2 * i + 1] as i64;

                    let a54 = &attr_buf[i * 54..(i + 1) * 54];
                    let p14 = &pos_buf[i * 14..(i + 1) * 14];
                    let d28 = &dev_buf[i * 28..(i + 1) * 28];

                    // Bind all 80 columns
                    (api.bind_int64)(stmt, 1, r.export_id as i64);
                    (api.bind_int64)(stmt, 2, r.save_uid as i64);
                    api.bind_str(stmt, 3, name);
                    api.bind_str(stmt, 4, &s_namel);
                    if r.age < 0 {
                        (api.bind_null)(stmt, 5);
                    } else {
                        (api.bind_int64)(stmt, 5, r.age as i64);
                    }
                    api.bind_str(stmt, 6, &s_birth);
                    api.bind_str(stmt, 7, club_name);
                    api.bind_str(stmt, 8, club_l);
                    match club_uid_opt {
                        Some(cu) => (api.bind_int64)(stmt, 9, cu as i64),
                        None => (api.bind_null)(stmt, 9),
                    };
                    (api.bind_int64)(stmt, 10, is_free);
                    (api.bind_int64)(stmt, 11, gender);
                    api.bind_str(stmt, 12, &s_nflags);
                    api.bind_str(stmt, 13, &s_ncode);
                    api.bind_str(stmt, 14, &s_nkeys);
                    api.bind_str(stmt, 15, &s_nsearch);
                    api.bind_str(stmt, 16, &s_nids);
                    api.bind_str(stmt, 17, &s_hgnats);
                    api.bind_str(stmt, 18, &s_hgclubs);
                    (api.bind_int64)(stmt, 19, r.height_cm as i64);
                    (api.bind_int64)(stmt, 20, r.left_foot as i64);
                    (api.bind_int64)(stmt, 21, r.right_foot as i64);
                    (api.bind_int64)(stmt, 22, r.on_loan as i64);
                    match loan_parent_opt {
                        Some(lp) => (api.bind_int64)(stmt, 23, lp as i64),
                        None => (api.bind_null)(stmt, 23),
                    };
                    (api.bind_int64)(stmt, 24, r.value_num as i64);
                    if r.rc_num < 0 {
                        (api.bind_null)(stmt, 25);
                    } else {
                        (api.bind_int64)(stmt, 25, r.rc_num);
                    }
                    api.bind_str(stmt, 26, rc_info);
                    (api.bind_int64)(stmt, 27, r.wage_wk as i64);
                    (api.bind_int64)(stmt, 28, (r.wage_wk as i64) * 52);
                    api.bind_str(stmt, 29, &s_cend);
                    api.bind_str(stmt, 30, squad_s);
                    (api.bind_int64)(stmt, 31, caps);
                    (api.bind_int64)(stmt, 32, apps);
                    (api.bind_int64)(stmt, 33, goals);
                    (api.bind_int64)(stmt, 34, assists);
                    match avg_opt {
                        Some(v) => (api.bind_double)(stmt, 35, v),
                        None => (api.bind_null)(stmt, 35),
                    };
                    (api.bind_int64)(stmt, 36, r.ca as i64);
                    (api.bind_int64)(stmt, 37, r.pa as i64);
                    (api.bind_int64)(stmt, 38, (r.pa - (r.ca as i32)).max(0) as i64);
                    if r.age < 0 || dev_out.is_empty() {
                        (api.bind_null)(stmt, 39);
                        (api.bind_null)(stmt, 40);
                        (api.bind_null)(stmt, 41);
                    } else {
                        let d_off = 3 * i;
                        (api.bind_double)(stmt, 39, dev_out[d_off]);
                        (api.bind_double)(stmt, 40, dev_out[d_off + 1]);
                        (api.bind_double)(stmt, 41, dev_out[d_off + 2]);
                    }
                    (api.bind_int64)(stmt, 42, r.prof as i64);
                    (api.bind_int64)(stmt, 43, r.amb as i64);
                    (api.bind_int64)(stmt, 44, r.pres as i64);
                    (api.bind_int64)(stmt, 45, r.det as i64);
                    (api.bind_int64)(stmt, 46, r.work_rate as i64);
                    (api.bind_int64)(stmt, 47, r.nat_fit as i64);
                    (api.bind_int64)(stmt, 48, r.inj as i64);
                    (api.bind_int64)(stmt, 49, r.cons as i64);
                    (api.bind_int64)(stmt, 50, r.imp_m as i64);
                    (api.bind_int64)(stmt, 51, r.loyalty as i64);
                    (api.bind_int64)(stmt, 52, r.adaptability as i64);
                    (api.bind_int64)(stmt, 53, r.sportsmanship as i64);
                    (api.bind_int64)(stmt, 54, r.temperament as i64);
                    (api.bind_int64)(stmt, 55, r.controversy as i64);
                    (api.bind_int64)(stmt, 56, r.versatility as i64);
                    (api.bind_int64)(stmt, 57, r.dirtiness as i64);
                    (api.bind_int64)(stmt, 58, r.rep_current as i64);
                    (api.bind_int64)(stmt, 59, r.rep_home as i64);
                    (api.bind_int64)(stmt, 60, r.rep_world as i64);
                    (api.bind_int64)(stmt, 61, r.rep_bucket as i64);
                    match club_rep {
                        Some(cr) => (api.bind_int64)(stmt, 62, cr as i64),
                        None => (api.bind_null)(stmt, 62),
                    };
                    api.bind_str(stmt, 63, bip_r);
                    (api.bind_double)(stmt, 64, bip_s);
                    api.bind_str(stmt, 65, boop_r);
                    (api.bind_double)(stmt, 66, boop_s);
                    api.bind_str(stmt, 67, pip_r);
                    (api.bind_double)(stmt, 68, pip_s);
                    api.bind_str(stmt, 69, poop_r);
                    (api.bind_double)(stmt, 70, poop_s);
                    api.bind_str(stmt, 71, &s_pos);
                    (api.bind_int64)(stmt, 72, is_gk);
                    (api.bind_int64)(stmt, 73, a54[ipace] as i64);
                    (api.bind_int64)(stmt, 74, a54[iacc] as i64);
                    (api.bind_int64)(stmt, 75, a54[ista] as i64);
                    (api.bind_int64)(stmt, 76, a54[ijmp] as i64);
                    api.bind_bytes(stmt, 77, a54);
                    api.bind_bytes(stmt, 78, p14);
                    api.bind_bytes(stmt, 79, d28);
                    if r.has_traits != 0 {
                        fill_trait_bytes(r.trait_bits, &mut v_traits);
                        api.bind_bytes(stmt, 80, &v_traits);
                    } else {
                        (api.bind_null)(stmt, 80);
                    }

                    if (api.step)(stmt) != SQLITE_DONE {
                        success = false;
                        break;
                    }
                    (api.reset)(stmt);
                }
                (api.finalize)(stmt);
            }
        }

        // Insert meta table
        if success {
            let c_meta = CString::new("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)").unwrap();
            let mut mstmt: *mut SqliteStmt = std::ptr::null_mut();
            if (api.prepare_v2)(db, c_meta.as_ptr(), -1, &mut mstmt, std::ptr::null_mut()) != SQLITE_OK
                || mstmt.is_null()
            {
                success = false;
            } else {
                let mut all_meta: Vec<(&str, String)> = extras
                    .meta_pairs
                    .iter()
                    .map(|(k, v)| (k.as_str(), v.clone()))
                    .collect();
                all_meta.push(("player_count", rows.len().to_string()));
                all_meta.push((
                    "managed_club_uid",
                    managed_club_uid.map(|u| u.to_string()).unwrap_or_default(),
                ));
                all_meta.push(("managed_club_name", managed_club_name.to_owned()));
                all_meta.push((
                    "managed_club_nation_id",
                    managed_nation_id.map(|n| n.to_string()).unwrap_or_default(),
                ));
                for (k, v) in &all_meta {
                    api.bind_str(mstmt, 1, k);
                    api.bind_str(mstmt, 2, v);
                    if (api.step)(mstmt) != SQLITE_DONE {
                        success = false;
                        break;
                    }
                    (api.reset)(mstmt);
                }
                (api.finalize)(mstmt);
            }
        }

        // Build all 12 indexes + commit
        if success {
            success = api.exec_str(db, INDEXES_SQL) && api.exec_str(db, "COMMIT");
        }
        (api.close_v2)(db);
        success
    };

    ok
}
