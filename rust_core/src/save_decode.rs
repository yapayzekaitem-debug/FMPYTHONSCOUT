// Multi-core Rayon FM save scanner & binary decoder for FMPYTHONSCOUT.
// Reads layout offsets dynamically from fmsave's resolved layout structs (zero hardcoded FM offsets)
// and emits packed fixed rows + UTF-8 variable arena + PlayerSlab SoA slices cleanly.

use crate::with_worker_pool;
use rayon::prelude::*;
use std::collections::{HashMap, HashSet};
use std::slice;

const SAVE_LAYOUT_WIRE_VERSION: u32 = 1;
const SEASON_LAYOUT_WIRE_VERSION: u32 = 1;
const MISSING_U32: u32 = u32::MAX;
const LAST_PERSON_ID: u32 = u32::MAX;
const STAFF_OBJECT_KIND: u8 = 1;
const EARLIEST_GAME_YEAR: u32 = 1901;
const LATEST_GAME_YEAR: u32 = 2200;
const DAY_OF_YEAR_MASK: u16 = 0x1FF;
const TIME_SLOT_SHIFT: u16 = 9;
const ATTR_STRIDE: usize = 54;
const POS_STRIDE: usize = 14;
const DEV_BYTES_STRIDE: usize = 28;

// -----------------------------------------------------------------------------
// Compile-time verified C-ABI fixed row layout (exact 152 bytes, 0 padding gap)
// -----------------------------------------------------------------------------
#[repr(C)]
#[derive(Clone, Copy)]
pub struct OutPlayerRow {
    pub trait_bits: u64,
    pub rc_num: i64,
    pub export_id: u32,
    pub save_uid: u32,
    pub pindex: u32,
    pub club_uid: u32,
    pub loan_parent_club_uid: u32,
    pub value_num: i32,
    pub wage_wk: u32,
    pub birth_ymd: u32,
    pub contract_end_ymd: u32,
    pub ca: u32,
    pub pa: i32,
    pub pc_raw: i32,
    pub nation_id: u32,
    pub rep_current: u32,
    pub rep_home: u32,
    pub rep_world: u32,
    pub name_off: u32,
    pub name_len: u32,
    pub rc_info_off: u32,
    pub rc_info_len: u32,
    pub sec_nat_off: u32,
    pub hg_nat_off: u32,
    pub hg_club_off: u32,
    pub age: i32,
    pub sec_nat_cnt: u16,
    pub hg_nat_cnt: u16,
    pub hg_club_cnt: u16,
    pub height_cm: u16,
    pub squad_status_raw: u16,
    pub rep_bucket: u16,
    pub left_foot: u16,
    pub right_foot: u16,
    pub on_loan: u8,
    pub pers_known: u8,
    pub has_traits: u8,
    pub prof: u8,
    pub amb: u8,
    pub pres: u8,
    pub det: u8,
    pub work_rate: u8,
    pub nat_fit: u8,
    pub inj: u8,
    pub cons: u8,
    pub imp_m: u8,
    pub loyalty: u8,
    pub adaptability: u8,
    pub sportsmanship: u8,
    pub temperament: u8,
    pub controversy: u8,
    pub versatility: u8,
    pub dirtiness: u8,
    pub _pad: [u8; 5],
}

const _: [(); 152] = [(); std::mem::size_of::<OutPlayerRow>()];

impl Default for OutPlayerRow {
    fn default() -> Self {
        // SAFETY: Zeroed POD struct matches safe defaults before filling fields.
        unsafe { std::mem::zeroed() }
    }
}

pub struct DecodedSaveResult {
    pub count: usize,
    pub rows: Vec<OutPlayerRow>,
    pub var_buf: Vec<u8>,
    pub attr_buf: Vec<u8>,
    pub pos_buf: Vec<u8>,
    pub dev_buf: Vec<u8>,
    pub age_buf: Vec<u8>,
    pub dense_buf: Vec<u8>,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct OutSeasonEntry {
    pub key: u32,
    pub caps: u32,
    pub apps: u32,
    pub goals: u32,
    pub assists: u32,
    pub has_avg: u32,
    pub avg_rating: f64,
}

const _: [(); 32] = [(); std::mem::size_of::<OutSeasonEntry>()];

// -----------------------------------------------------------------------------
// Bounds-checked cursor for binary layout headers and save buffers
// -----------------------------------------------------------------------------
struct Wire<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> Wire<'a> {
    fn new(buf: &'a [u8]) -> Self {
        Self { buf, pos: 0 }
    }
    fn u8(&mut self) -> Option<u8> {
        let v = *self.buf.get(self.pos)?;
        self.pos += 1;
        Some(v)
    }
    fn u16(&mut self) -> Option<u16> {
        let s = self.buf.get(self.pos..self.pos + 2)?;
        self.pos += 2;
        Some(u16::from_le_bytes([s[0], s[1]]))
    }
    fn i32(&mut self) -> Option<i32> {
        let s = self.buf.get(self.pos..self.pos + 4)?;
        self.pos += 4;
        Some(i32::from_le_bytes([s[0], s[1], s[2], s[3]]))
    }
    fn u32(&mut self) -> Option<u32> {
        let s = self.buf.get(self.pos..self.pos + 4)?;
        self.pos += 4;
        Some(u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
    }
    fn bytes_u16(&mut self) -> Option<Vec<u8>> {
        let n = self.u16()? as usize;
        let s = self.buf.get(self.pos..self.pos + n)?;
        self.pos += n;
        Some(s.to_vec())
    }
    fn fixed<const N: usize>(&mut self) -> Option<[u8; N]> {
        let s = self.buf.get(self.pos..self.pos + N)?;
        self.pos += N;
        s.try_into().ok()
    }
}

#[inline(always)]
fn r_u16(buf: &[u8], off: usize) -> Option<u16> {
    let s = buf.get(off..off + 2)?;
    Some(u16::from_le_bytes([s[0], s[1]]))
}

#[inline(always)]
fn r_i16(buf: &[u8], off: usize) -> Option<i16> {
    let s = buf.get(off..off + 2)?;
    Some(i16::from_le_bytes([s[0], s[1]]))
}

#[inline(always)]
fn r_u32(buf: &[u8], off: usize) -> Option<u32> {
    let s = buf.get(off..off + 4)?;
    Some(u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
}

#[inline(always)]
fn r_u64(buf: &[u8], off: usize) -> Option<u64> {
    let s = buf.get(off..off + 8)?;
    Some(u64::from_le_bytes([
        s[0], s[1], s[2], s[3], s[4], s[5], s[6], s[7],
    ]))
}

#[inline(always)]
fn is_leap(y: u32) -> bool {
    (y % 4 == 0) && (y % 100 != 0 || y % 400 == 0)
}

#[inline(always)]
fn year_doy_to_ymd(year: u32, doy: u16) -> Option<(u32, u8, u8)> {
    if !(EARLIEST_GAME_YEAR..=LATEST_GAME_YEAR).contains(&year) {
        return None;
    }
    let leap = is_leap(year);
    let max_doy = if leap { 366 } else { 365 };
    if doy < 1 || doy > max_doy {
        return None;
    }
    const DAYS_NORM: [u16; 12] = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    let mut rem = doy;
    for (idx, &md_norm) in DAYS_NORM.iter().enumerate() {
        let md = if idx == 1 && leap { 29 } else { md_norm };
        if rem <= md {
            return Some((year, (idx + 1) as u8, rem as u8));
        }
        rem -= md;
    }
    None
}

#[inline(always)]
fn decode_game_date(buf: &[u8], off: usize) -> Option<u32> {
    let packed = r_u16(buf, off)?;
    let year = r_u16(buf, off + 2)? as u32;
    let doy = packed & DAY_OF_YEAR_MASK;
    let (y, m, d) = year_doy_to_ymd(year, doy)?;
    Some(y * 10_000 + (m as u32) * 100 + (d as u32))
}

#[inline(always)]
fn decode_birth_ymd_unchecked(raw_word: u32) -> Option<(u32, u8, u8)> {
    let packed = (raw_word & 0xFFFF) as u16;
    let year = raw_word >> 16;
    let doy = packed & DAY_OF_YEAR_MASK;
    year_doy_to_ymd(year, doy)
}

#[inline(always)]
fn ymd_pack(y: u32, m: u8, d: u8) -> u32 {
    y * 10_000 + (m as u32) * 100 + (d as u32)
}

#[inline(always)]
fn find_subslice(hay: &[u8], start: usize, end: usize, needle: &[u8]) -> Option<usize> {
    crate::simd_scan::find_subslice(hay, start, end.min(hay.len()), needle)
}

#[inline(always)]
fn rfind_subslice(hay: &[u8], start: usize, end: usize, needle: &[u8]) -> Option<usize> {
    let end = end.min(hay.len());
    if start >= end || needle.is_empty() || end - start < needle.len() {
        return None;
    }
    memchr::memmem::rfind(&hay[start..end], needle).map(|rel| start + rel)
}

// -----------------------------------------------------------------------------
// Layout Spec parsed dynamically from fmsave._layouts
// -----------------------------------------------------------------------------
struct PlayerLayoutSpec {
    marker: Vec<u8>,
    marker_offset: isize,
    pindex_offset: isize,
    uid_offset: isize,
    uid_copy_offset: isize,
    object_kind_offset: isize,
    allocated_uid_minimum: u32,
    player_kinds_mask: u32,
    home_rep_offset: isize,
    current_rep_offset: isize,
    world_rep_offset: isize,
    ca_offset: isize,
    pa_offset: isize,
    rep_bucket_offset: isize,
    team_id_offset: isize,
    ca_lo: i32,
    ca_hi: i32,
    pa_lo: i32,
    pa_hi: i32,
    bucket_lo: u8,
    bucket_hi: u8,
    edited_ability_max: i32,
    edited_attr_max: i32,
    ratings_offset: isize,
    ratings_count: usize,
    rating_lo: u8,
    rating_hi: u8,
    attributes_offset: isize,
    attribute_count: usize,
    attr_lo: u8,
    attr_hi: u8,
    left_foot_index: usize,
    right_foot_index: usize,
    transfer_value_offset: isize,
    transfer_value_placeholder: u32,
    height_offset: isize,
    decode_extent: usize,
    pos_src: [u8; POS_STRIDE],
    attr_49_src: [u8; 49],
    dev_attr_src: [u8; 8], // det, wr, nf, inj, cons, imp_m, vers, dirt
}

#[allow(dead_code)]
struct PersonLayoutSpec {
    window_start_offset: usize,
    personality_offset_from_birth: usize,
    personality_count: usize,
    pers_lo: u8,
    pers_hi: u8,
    date_zero_bytes_offset_from_birth: usize,
    date_zero_bytes_count: usize,
    legal_name_len_min: usize,
    legal_name_len_max: usize,
    name_id_limit: u32,
    first_name_id_off: usize,
    surname_id_off: usize,
    common_name_id_off: usize,
    legal_len_off: usize,
    legal_name_off: usize,
    trait_bits_off: isize,
    nation_id_off: usize,
    rel_present_off: usize,
    rel_count_off: usize,
    rel_entries_off: usize,
    rel_entry_bytes: usize,
    rel_ref_off: usize,
    rel_kind_role_off: usize,
    _rel_qual_off: usize,
    second_nation_key: u16,
    hg_nation_key: u16,
    hg_club_key: u16,
    require_unique_candidate: bool,
}

#[allow(dead_code)]
struct ContractLayoutSpec {
    tag: Vec<u8>,
    chain_win_start: isize,
    chain_win_end: isize,
    selector_off: usize,
    start_off: isize,
    team_id_off: usize,
    wage_off: usize,
    tail_base_off: usize,
    tail_step_bytes: usize,
    tail_max_event_count: usize,
    tail_sig: Vec<u8>,
    tail_sig_off: usize,
    tail_e24_off: usize,
    tail_end_off: usize,
    tail_printed_start_off: usize,
    tail_squad_status_off: usize,
    tail_event_count_off: usize,
    tail_min_size: usize,
    loan_block_max_event_count: usize,
    nonterms_block_prefix: Vec<u8>,
    clause_step_bytes: usize,
    clause_max_count: usize,
    clause_ff_off: isize,
    clause_ff_count: usize,
    clause_zero_off: isize,
    clause_zero_count: usize,
    clause_count_off: isize,
    clause_entries_off: isize,
    clause_entry_bytes: usize,
    clause_value_off: usize,
    clause_param_off: usize,
    clause_kind_off: usize,
    clause_team_marker_id_bytes: usize,
    clause_comp_count_bytes: usize,
    clause_comp_item_bytes: usize,
    clause_comp_item_prefix: Vec<u8>,
    clause_comp_max_count: usize,
    clause_award_flag_bytes: usize,
    clause_award_count_bytes: usize,
    clause_award_item_bytes: usize,
    clause_award_item_prefix: Vec<u8>,
    clause_award_max_count: usize,
    clause_trailer_bytes: usize,
    head_gate_off: isize,
    head_gate_val: u16,
    head_type_off: isize,
    head_end_off: isize,
    head_min_off: isize,
    fb_start_from_rec: usize,
    fb_end_margin: usize,
    fb_gate_len: usize,
    fb_nz_off: usize,
    fb_nz_len: usize,
    fb_end_off: usize,
    fb_start_off: usize,
}

struct FullLayoutSpec {
    player: PlayerLayoutSpec,
    person: PersonLayoutSpec,
    contract: ContractLayoutSpec,
}

impl FullLayoutSpec {
    fn parse(blob: &[u8]) -> Option<Self> {
        let mut w = Wire::new(blob);
        if w.u32()? != SAVE_LAYOUT_WIRE_VERSION {
            return None;
        }
        // PlayerRecordLayout
        let marker = w.bytes_u16()?;
        if marker.is_empty() {
            return None;
        }
        let marker_offset = w.i32()? as isize;
        let pindex_offset = w.i32()? as isize;
        let uid_offset = w.i32()? as isize;
        let uid_copy_offset = w.i32()? as isize;
        let object_kind_offset = w.i32()? as isize;
        let allocated_uid_minimum = w.u32()?;
        let pk_len = w.u8()? as usize;
        let mut player_kinds_mask = 0u32;
        for _ in 0..pk_len {
            let k = w.u8()?;
            if k < 32 {
                player_kinds_mask |= 1u32 << k;
            } else {
                return None;
            }
        }
        let home_rep_offset = w.i32()? as isize;
        let current_rep_offset = w.i32()? as isize;
        let world_rep_offset = w.i32()? as isize;
        let ca_offset = w.i32()? as isize;
        let pa_offset = w.i32()? as isize;
        let rep_bucket_offset = w.i32()? as isize;
        let team_id_offset = w.i32()? as isize;
        let ca_lo = w.i32()?;
        let ca_hi = w.i32()?;
        let pa_lo = w.i32()?;
        let pa_hi = w.i32()?;
        let bucket_lo = w.u8()?;
        let bucket_hi = w.u8()?;
        let edited_ability_max = w.i32()?;
        let edited_attr_max = w.i32()?;
        let ratings_offset = w.i32()? as isize;
        let ratings_count = w.u16()? as usize;
        let rating_lo = w.u8()?;
        let rating_hi = w.u8()?;
        let attributes_offset = w.i32()? as isize;
        let attribute_count = w.u16()? as usize;
        let attr_lo = w.u8()?;
        let attr_hi = w.u8()?;
        let left_foot_index = w.u16()? as usize;
        let right_foot_index = w.u16()? as usize;
        let transfer_value_offset = w.i32()? as isize;
        let transfer_value_placeholder = w.u32()?;
        let height_offset = w.i32()? as isize;
        let decode_extent = w.u16()? as usize;
        let pos_src: [u8; POS_STRIDE] = w.fixed()?;
        let attr_49_src: [u8; 49] = w.fixed()?;
        let dev_attr_src: [u8; 8] = w.fixed()?;

        if ratings_count > 64 || attribute_count > 128 {
            return None;
        }
        if left_foot_index >= attribute_count || right_foot_index >= attribute_count {
            return None;
        }
        if pos_src.iter().any(|&idx| (idx as usize) >= ratings_count) {
            return None;
        }
        if attr_49_src.iter().any(|&idx| (idx as usize) >= attribute_count) {
            return None;
        }
        if dev_attr_src.iter().any(|&idx| (idx as usize) >= attribute_count) {
            return None;
        }

        // PersonBlockLayout
        let window_start_offset = usize::try_from(w.i32()?).ok()?;
        let personality_offset_from_birth = usize::try_from(w.i32()?).ok()?;
        let personality_count = w.u8()? as usize;
        let pers_lo = w.u8()?;
        let pers_hi = w.u8()?;
        if personality_count != 8 || pers_lo == 0 {
            return None;
        }
        let date_zero_bytes_offset_from_birth = usize::try_from(w.i32()?).ok()?;
        let date_zero_bytes_count = w.u8()? as usize;
        if date_zero_bytes_count > 64 {
            return None;
        }
        let legal_name_len_min = w.u16()? as usize;
        let legal_name_len_max = w.u16()? as usize;
        let name_id_limit = w.u32()?;
        let first_name_id_off = usize::try_from(w.i32()?).ok()?;
        let surname_id_off = usize::try_from(w.i32()?).ok()?;
        let common_name_id_off = usize::try_from(w.i32()?).ok()?;
        let legal_len_off = usize::try_from(w.i32()?).ok()?;
        let legal_name_off = usize::try_from(w.i32()?).ok()?;
        let trait_bits_off = w.i32()? as isize;
        let nation_id_off = usize::try_from(w.i32()?).ok()?;
        let rel_present_off = usize::try_from(w.i32()?).ok()?;
        let rel_count_off = usize::try_from(w.i32()?).ok()?;
        let rel_entries_off = usize::try_from(w.i32()?).ok()?;
        let rel_entry_bytes = w.u16()? as usize;
        let rel_ref_off = w.u16()? as usize;
        let rel_kind_role_off = w.u16()? as usize;
        let _rel_qual_off = w.u16()? as usize;
        if rel_ref_off + 4 > rel_entry_bytes || rel_kind_role_off + 2 > rel_entry_bytes {
            return None;
        }
        let second_nation_key = w.u16()?;
        let hg_nation_key = w.u16()?;
        let hg_club_key = w.u16()?;
        let require_unique_candidate = w.u8()? != 0;

        // ContractLayout
        let tag = w.bytes_u16()?;
        if tag.is_empty() {
            return None;
        }
        let chain_win_start = w.i32()? as isize;
        let chain_win_end = w.i32()? as isize;
        let selector_off = usize::try_from(w.i32()?).ok()?;
        let start_off = w.i32()? as isize;
        let team_id_off = usize::try_from(w.i32()?).ok()?;
        let wage_off = usize::try_from(w.i32()?).ok()?;
        let tail_base_off = usize::try_from(w.i32()?).ok()?;
        let tail_step_bytes = w.u16()? as usize;
        let tail_max_event_count = w.u16()? as usize;
        let tail_sig = w.bytes_u16()?;
        let tail_sig_off = w.u16()? as usize;
        let tail_e24_off = w.u16()? as usize;
        let tail_end_off = w.u16()? as usize;
        let tail_printed_start_off = w.u16()? as usize;
        let tail_squad_status_off = w.u16()? as usize;
        let tail_event_count_off = w.u16()? as usize;
        let tail_min_size = w.u16()? as usize;
        let loan_block_max_event_count = w.u16()? as usize;
        let nonterms_block_prefix = w.bytes_u16()?;
        let clause_step_bytes = w.u16()? as usize;
        let clause_max_count = w.u16()? as usize;
        let clause_ff_off = w.i32()? as isize;
        let clause_ff_count = w.u16()? as usize;
        let clause_zero_off = w.i32()? as isize;
        let clause_zero_count = w.u16()? as usize;
        let clause_count_off = w.i32()? as isize;
        let clause_entries_off = w.i32()? as isize;
        let clause_entry_bytes = w.u16()? as usize;
        let clause_value_off = w.u16()? as usize;
        let clause_param_off = w.u16()? as usize;
        let clause_kind_off = w.u16()? as usize;
        let clause_team_marker_id_bytes = w.u16()? as usize;
        let clause_comp_count_bytes = w.u8()? as usize;
        let clause_comp_item_bytes = w.u16()? as usize;
        let clause_comp_item_prefix = w.bytes_u16()?;
        let clause_comp_max_count = w.u16()? as usize;
        let clause_award_flag_bytes = w.u8()? as usize;
        let clause_award_count_bytes = w.u8()? as usize;
        let clause_award_item_bytes = w.u16()? as usize;
        let clause_award_item_prefix = w.bytes_u16()?;
        let clause_award_max_count = w.u16()? as usize;
        let clause_trailer_bytes = w.u16()? as usize;
        if clause_step_bytes == 0 || clause_entry_bytes != clause_step_bytes {
            return None;
        }
        let empty_lists =
            (clause_comp_count_bytes + clause_award_flag_bytes + clause_trailer_bytes) as isize;
        if clause_entries_off != -empty_lists
            || clause_zero_off != clause_ff_off + (clause_ff_count as isize)
            || clause_count_off != clause_zero_off + (clause_zero_count as isize)
            || clause_value_off + 4 > clause_entry_bytes
            || clause_param_off + 2 > clause_entry_bytes
            || clause_kind_off + 2 > clause_entry_bytes
        {
            return None;
        }
        let head_gate_off = w.i32()? as isize;
        let head_gate_val = w.u16()?;
        let head_type_off = w.i32()? as isize;
        let head_end_off = w.i32()? as isize;
        let head_min_off = head_gate_off.min(head_type_off);
        let fb_start_from_rec = usize::try_from(w.i32()?).ok()?;
        let fb_end_margin = usize::try_from(w.i32()?).ok()?;
        let fb_gate_len = w.u16()? as usize;
        let fb_nz_off = w.u16()? as usize;
        let fb_nz_len = w.u16()? as usize;
        let fb_end_off = w.u16()? as usize;
        let fb_start_off = w.u16()? as usize;
        if fb_nz_len == 0 {
            return None;
        }

        Some(Self {
            player: PlayerLayoutSpec {
                marker,
                marker_offset,
                pindex_offset,
                uid_offset,
                uid_copy_offset,
                object_kind_offset,
                allocated_uid_minimum,
                player_kinds_mask,
                home_rep_offset,
                current_rep_offset,
                world_rep_offset,
                ca_offset,
                pa_offset,
                rep_bucket_offset,
                team_id_offset,
                ca_lo,
                ca_hi,
                pa_lo,
                pa_hi,
                bucket_lo,
                bucket_hi,
                edited_ability_max,
                edited_attr_max,
                ratings_offset,
                ratings_count,
                rating_lo,
                rating_hi,
                attributes_offset,
                attribute_count,
                attr_lo,
                attr_hi,
                left_foot_index,
                right_foot_index,
                transfer_value_offset,
                transfer_value_placeholder,
                height_offset,
                decode_extent,
                pos_src,
                attr_49_src,
                dev_attr_src,
            },
            person: PersonLayoutSpec {
                window_start_offset,
                personality_offset_from_birth,
                personality_count,
                pers_lo,
                pers_hi,
                date_zero_bytes_offset_from_birth,
                date_zero_bytes_count,
                legal_name_len_min,
                legal_name_len_max,
                name_id_limit,
                first_name_id_off,
                surname_id_off,
                common_name_id_off,
                legal_len_off,
                legal_name_off,
                trait_bits_off,
                nation_id_off,
                rel_present_off,
                rel_count_off,
                rel_entries_off,
                rel_entry_bytes,
                rel_ref_off,
                rel_kind_role_off,
                _rel_qual_off,
                second_nation_key,
                hg_nation_key,
                hg_club_key,
                require_unique_candidate,
            },
            contract: ContractLayoutSpec {
                tag,
                chain_win_start,
                chain_win_end,
                selector_off,
                start_off,
                team_id_off,
                wage_off,
                tail_base_off,
                tail_step_bytes,
                tail_max_event_count,
                tail_sig,
                tail_sig_off,
                tail_e24_off,
                tail_end_off,
                tail_printed_start_off,
                tail_squad_status_off,
                tail_event_count_off,
                tail_min_size,
                loan_block_max_event_count,
                nonterms_block_prefix,
                clause_step_bytes,
                clause_max_count,
                clause_ff_off,
                clause_ff_count,
                clause_zero_off,
                clause_zero_count,
                clause_count_off,
                clause_entries_off,
                clause_entry_bytes,
                clause_value_off,
                clause_param_off,
                clause_kind_off,
                clause_team_marker_id_bytes,
                clause_comp_count_bytes,
                clause_comp_item_bytes,
                clause_comp_item_prefix,
                clause_comp_max_count,
                clause_award_flag_bytes,
                clause_award_count_bytes,
                clause_award_item_bytes,
                clause_award_item_prefix,
                clause_award_max_count,
                clause_trailer_bytes,
                head_gate_off,
                head_gate_val,
                head_type_off,
                head_end_off,
                head_min_off,
                fb_start_from_rec,
                fb_end_margin,
                fb_gate_len,
                fb_nz_off,
                fb_nz_len,
                fb_end_off,
                fb_start_off,
            },
        })
    }
}

// -----------------------------------------------------------------------------
// Stage 1: Rayon Parallel Player Scanner (matching player_scan.py 100%)
// -----------------------------------------------------------------------------
#[inline(always)]
fn accept_candidate(
    db: &[u8],
    rec_off: isize,
    pl: &PlayerLayoutSpec,
    check_pattern: bool,
    scan_attr_hi: u8,
) -> Option<(usize, u32, u32)> {
    let min_rel = pl
        .pindex_offset
        .min(pl.uid_offset)
        .min(pl.uid_copy_offset)
        .min(pl.object_kind_offset)
        .min(pl.home_rep_offset)
        .min(pl.current_rep_offset)
        .min(pl.world_rep_offset)
        .min(pl.ca_offset)
        .min(pl.pa_offset)
        .min(pl.rep_bucket_offset)
        .min(pl.team_id_offset)
        .min(pl.ratings_offset)
        .min(pl.attributes_offset);
    if rec_off + min_rel < 0 {
        return None;
    }
    let rec = rec_off as usize;
    let max_rel = (pl.attributes_offset + pl.attribute_count as isize)
        .max(pl.object_kind_offset + 1)
        .max(pl.team_id_offset + 4);
    if rec + (max_rel as usize) > db.len() {
        return None;
    }

    let uid = r_u32(db, (rec_off + pl.uid_offset) as usize)?;
    let uid_copy = r_u32(db, (rec_off + pl.uid_copy_offset) as usize)?;
    if uid == 0 || uid == MISSING_U32 || uid_copy == 0 || uid_copy == MISSING_U32 {
        return None;
    }
    let kind_byte = db[(rec_off + pl.object_kind_offset) as usize];
    let is_player_kind = (kind_byte < 32) && ((pl.player_kinds_mask & (1u32 << kind_byte)) != 0);
    if uid != uid_copy && (uid < pl.allocated_uid_minimum || !is_player_kind) {
        return None;
    }

    let ca = r_u16(db, (rec_off + pl.ca_offset) as usize)? as i32;
    let pa = r_i16(db, (rec_off + pl.pa_offset) as usize)? as i32;
    let attr_start = (rec_off + pl.attributes_offset) as usize;
    let raw_attrs = &db[attr_start..attr_start + pl.attribute_count];
    let max_raw_attr = raw_attrs.iter().copied().max().unwrap_or(0);

    let needs_edited = ca > pl.ca_hi || pa > pl.pa_hi || max_raw_attr > pl.attr_hi;
    let mut hi_ca = pl.ca_hi;
    let mut hi_pa = pl.pa_hi;
    if needs_edited {
        if pl.edited_ability_max < 0
            || pl.edited_attr_max < 0
            || uid != uid_copy
            || !is_player_kind
        {
            return None;
        }
        if max_raw_attr > scan_attr_hi {
            return None;
        }
        hi_ca = pl.edited_ability_max;
        hi_pa = pl.edited_ability_max;
    }
    if !(pl.ca_lo <= ca && ca <= hi_ca && pl.pa_lo <= pa && pa <= hi_pa) {
        return None;
    }
    let bucket = db[(rec_off + pl.rep_bucket_offset) as usize];
    if bucket < pl.bucket_lo || bucket > pl.bucket_hi {
        return None;
    }
    if check_pattern {
        let rat_start = (rec_off + pl.ratings_offset) as usize;
        if rat_start + pl.ratings_count > db.len() {
            return None;
        }
        if !db[rat_start..rat_start + pl.ratings_count]
            .iter()
            .all(|&b| b >= pl.rating_lo && b <= pl.rating_hi)
        {
            return None;
        }
        if !raw_attrs
            .iter()
            .all(|&b| b >= pl.attr_lo && b <= scan_attr_hi)
        {
            return None;
        }
    }
    let pindex = r_u32(db, (rec_off + pl.pindex_offset) as usize)?;
    Some((rec, pindex, uid))
}

#[derive(Clone, Copy)]
struct ScannedRec {
    offset: usize,
    pindex: u32,
    uid: u32,
    next_offset: usize,
    next_uid: u32,
    is_last: bool,
    ambiguous: bool,
    next_ambiguous: bool,
}

fn scan_player_records(
    db: &[u8],
    name_pools_end: usize,
    pl: &PlayerLayoutSpec,
) -> Option<Vec<ScannedRec>> {
    let n = db.len();
    let scan_attr_hi = if pl.edited_attr_max >= 0 {
        pl.attr_hi.max(pl.edited_attr_max as u8)
    } else {
        pl.attr_hi
    };
    let marker = &pl.marker;
    let mlen = marker.len();
    let chunk_bytes: usize = 2 * 1024 * 1024;

    // 1. Parallel marker anchor scan
    let marker_chunks: Vec<(usize, usize)> = (0..n)
        .step_by(chunk_bytes)
        .map(|s| (s, (s + chunk_bytes).min(n)))
        .collect();

    let finder = crate::simd_scan::build_finder(marker);
    let marker_hits_res: Result<Vec<Vec<(usize, u32, u32)>>, ()> = with_worker_pool(|| {
        marker_chunks
            .par_iter()
            .map(|&(cs, ce)| {
                let mut local = Vec::new();
                let search_end = (ce + mlen - 1).min(n);
                let mut pos = cs;
                while pos < search_end {
                    let Some(rel) = finder.find(&db[pos..search_end]) else {
                        break;
                    };
                    let hit = pos + rel;
                    if hit >= ce {
                        break;
                    }
                    let rec_off = (hit as isize) - pl.marker_offset;
                    if let Some(cand) = accept_candidate(db, rec_off, pl, true, scan_attr_hi) {
                        if cand.0 + pl.decode_extent > n {
                            return Err(());
                        }
                        local.push(cand);
                    }
                    pos = hit + 1;
                }
                Ok(local)
            })
            .collect()
    });
    let marker_chunks_vecs = marker_hits_res.ok()?;
    let mut marker_offsets = HashSet::new();
    let mut merged: Vec<(usize, u32, u32)> = Vec::new();
    for chunk in marker_chunks_vecs {
        for cand in chunk {
            marker_offsets.insert(cand.0);
            merged.push(cand);
        }
    }

    // 2. Parallel completeness scan after name pools (exact non-overlapping match per maximal run)
    let hull_lo = pl.rating_lo.min(pl.attr_lo);
    let hull_hi = pl.rating_hi.max(scan_attr_hi);
    let min_run_len = pl.ratings_count + pl.attribute_count;
    let comp_start = name_pools_end.min(n);
    if comp_start + min_run_len <= n {
        let comp_chunks: Vec<(usize, usize)> = (comp_start..n)
            .step_by(chunk_bytes)
            .map(|s| (s, (s + chunk_bytes).min(n)))
            .collect();

        // Find flagged runs per chunk in parallel using runtime-dispatched AVX2/NEON SIMD,
        // then merge runs spanning chunk boundaries.
        let chunk_runs: Vec<Vec<(usize, usize)>> = with_worker_pool(|| {
            comp_chunks
                .par_iter()
                .map(|&(cs, ce)| {
                    crate::simd_scan::find_flagged_runs_simd(&db[cs..ce], cs, hull_lo, hull_hi)
                })
                .collect()
        });

        let mut merged_runs: Vec<(usize, usize)> = Vec::new();
        for runs in chunk_runs {
            for (rs, re) in runs {
                if let Some(last) = merged_runs.last_mut() {
                    if last.1 == rs {
                        last.1 = re;
                        continue;
                    }
                }
                merged_runs.push((rs, re));
            }
        }
        let qual_runs: Vec<(usize, usize)> = merged_runs
            .into_iter()
            .filter(|&(rs, re)| re - rs >= min_run_len)
            .collect();

        let comp_res: Result<Vec<Vec<(usize, u32, u32)>>, ()> = with_worker_pool(|| {
            qual_runs
                .par_iter()
                .map(|&(rs, re)| {
                    let mut local = Vec::new();
                    let mut pos = rs;
                    while pos + min_run_len <= re {
                        let rat_ok = db[pos..pos + pl.ratings_count]
                            .iter()
                            .all(|&v| v >= pl.rating_lo && v <= pl.rating_hi);
                        if rat_ok
                            && db[pos + pl.ratings_count..pos + min_run_len]
                                .iter()
                                .all(|&v| v >= pl.attr_lo && v <= scan_attr_hi)
                        {
                            let rec_off = (pos as isize) - pl.ratings_offset;
                            if rec_off >= 0 && !marker_offsets.contains(&(rec_off as usize)) {
                                if let Some(cand) = accept_candidate(
                                    db,
                                    rec_off,
                                    pl,
                                    false,
                                    scan_attr_hi,
                                ) {
                                    if cand.0 + pl.decode_extent > n {
                                        return Err(());
                                    }
                                    local.push(cand);
                                }
                            }
                            pos += min_run_len;
                        } else {
                            pos += 1;
                        }
                    }
                    Ok(local)
                })
                .collect()
        });
        let comp_vecs = comp_res.ok()?;
        for chunk in comp_vecs {
            merged.extend(chunk);
        }
    }

    if merged.is_empty() {
        return None;
    }
    merged.sort_unstable_by_key(|c| c.0);

    // Reject duplicate pindex, mark duplicate UIDs as ambiguous
    let mut seen_pindex = HashSet::with_capacity(merged.len());
    let mut seen_uid = HashSet::with_capacity(merged.len());
    let mut dup_uid = HashSet::new();
    for &(_off, pindex, uid) in &merged {
        if !seen_pindex.insert(pindex) {
            return None;
        }
        if !seen_uid.insert(uid) {
            dup_uid.insert(uid);
        }
    }

    let total = merged.len();
    let mut out = Vec::with_capacity(total);
    for i in 0..total {
        let (off, pindex, uid) = merged[i];
        let is_last = i + 1 == total;
        let next_off = if is_last { n } else { merged[i + 1].0 };
        let next_uid = if is_last { 0 } else { merged[i + 1].2 };
        let amb = dup_uid.contains(&uid);
        let next_amb = !is_last && dup_uid.contains(&next_uid);
        out.push(ScannedRec {
            offset: off,
            pindex,
            uid,
            next_offset: next_off,
            next_uid,
            is_last,
            ambiguous: amb,
            next_ambiguous: next_amb,
        });
    }
    Some(out)
}

// -----------------------------------------------------------------------------
// Stage 2 helpers: Closing Header, Person Block, Name Pools, Contracts
// -----------------------------------------------------------------------------
#[inline(always)]
fn closing_person_header(
    db: &[u8],
    person_id: u32,
    search_start: usize,
    search_end: usize,
    uid_floor: u32,
    uid_ceiling: Option<u32>,
    allocated_uid_minimum: u32,
) -> Option<(Option<usize>, u32)> {
    if person_id >= LAST_PERSON_ID {
        return None;
    }
    let needle = (person_id + 1).to_le_bytes();
    let last_start = db.len().checked_sub(12)?;
    let eff_end = search_end.min(last_start + 1);
    let mut pos = search_start;
    let mut bounded: Option<(Option<usize>, u32)> = None;
    let mut cand_uid = 0u32;
    let mut cand_count = 0usize;

    while let Some(hit) = find_subslice(db, pos, eff_end, &needle) {
        let uid = r_u32(db, hit + 4)?;
        let uid_copy = r_u32(db, hit + 8)?;
        if uid == uid_copy && uid != 0 && uid != MISSING_U32 {
            cand_uid = uid;
            cand_count += 1;
            let in_bounds = uid > uid_floor && uid_ceiling.map_or(true, |c| uid <= c);
            if in_bounds {
                if bounded.is_some() {
                    return None;
                }
                bounded = Some((Some(hit), uid));
            }
        }
        pos = hit + 1;
    }
    if bounded.is_some() {
        return bounded;
    }
    if cand_count == 1 && cand_uid >= allocated_uid_minimum && cand_uid != uid_floor {
        return Some((None, cand_uid));
    }
    None
}

#[inline(always)]
fn unordered_staff_boundary(
    db: &[u8],
    person_id: u32,
    search_start: usize,
    search_end: usize,
    opening_uid: u32,
    allocated_uid_minimum: u32,
) -> Option<usize> {
    let hdr = closing_person_header(
        db,
        person_id,
        search_start,
        search_end,
        0,
        None,
        allocated_uid_minimum,
    )?;
    let off = hdr.0?;
    if hdr.1 == opening_uid {
        return None;
    }
    let kind_at = off + 12;
    if kind_at >= search_end || db.get(kind_at).copied()? != STAFF_OBJECT_KIND {
        return None;
    }
    Some(off)
}

#[inline(always)]
fn resolve_pool_name<'a>(db: &'a [u8], pool_offsets: &[u64], id: u32) -> Option<&'a str> {
    if id == MISSING_U32 {
        return None;
    }
    let idx = id as usize;
    let len_word_off = *pool_offsets.get(idx)? as usize;
    let text_start = len_word_off.checked_add(4)?;
    if text_start > db.len() {
        return None;
    }
    let nlen = r_u32(db, len_word_off)? as usize;
    if nlen == 0 {
        return None;
    }
    let slice = db.get(text_start..text_start.checked_add(nlen)?)?;
    std::str::from_utf8(slice).ok()
}

struct PersonDecoded<'a> {
    first: Option<&'a str>,
    last: Option<&'a str>,
    common: Option<&'a str>,
    legal: Option<&'a str>,
    birth_ymd: u32,
    age: i32,
    nation_id: u32,
    personality: [u8; 8],
    trait_bits: u64,
    second_nations: Vec<u32>,
    hg_nations: Vec<u32>,
    hg_clubs: Vec<i32>,
}

fn find_legal_name_len(
    db: &[u8],
    birth_off: usize,
    min_len: usize,
    max_len: usize,
) -> Option<usize> {
    for cand in min_len..=max_len {
        let len_at = birth_off.checked_sub(4 + cand)?;
        if r_u32(db, len_at)? == cand as u32 {
            return Some(cand);
        }
    }
    None
}

fn try_person_candidate<'a>(
    db: &'a [u8],
    birth_off: usize,
    win_end: usize,
    pl: &PersonLayoutSpec,
    first_pool: &[u64],
    surname_pool: &[u64],
    common_pool: &[u64],
    club_idx_keys: &[u32],
    club_idx_vals: &[u32],
    clock_y: u32,
    clock_m: u8,
    clock_d: u8,
) -> Result<Option<PersonDecoded<'a>>, ()> {
    let raw_birth = match r_u32(db, birth_off) {
        Some(v) => v,
        None => return Ok(None),
    };
    let packed = (raw_birth & 0xFFFF) as u16;
    let year = raw_birth >> 16;
    if (packed >> TIME_SLOT_SHIFT) != 0 {
        return Ok(None);
    }
    let doy = packed & DAY_OF_YEAR_MASK;
    if !(1..=366).contains(&doy) || year < EARLIEST_GAME_YEAR || year > clock_y {
        return Ok(None);
    }

    let z_start = birth_off + pl.date_zero_bytes_offset_from_birth;
    let z_end = z_start + pl.date_zero_bytes_count;
    if z_end > db.len() || db[z_start..z_end].iter().any(|&b| b != 0) {
        return Ok(None);
    }

    let z_len_word_at = match birth_off.checked_sub(4) {
        Some(v) => v,
        None => return Ok(None),
    };
    let legal_len = if r_u32(db, z_len_word_at) == Some(0) {
        0usize
    } else if let Some(found) =
        find_legal_name_len(db, birth_off, pl.legal_name_len_min, pl.legal_name_len_max)
    {
        found
    } else {
        return Ok(None);
    };

    let block_start = match birth_off.checked_sub(pl.legal_name_off + legal_len) {
        Some(v) => v,
        None => return Ok(None),
    };
    let name_block_rel = (block_start as isize) + pl.trait_bits_off;
    if name_block_rel < 0 {
        return Ok(None);
    }
    let nb = name_block_rel as usize;
    let trait_bits = match r_u64(db, nb) {
        Some(v) => v,
        None => return Ok(None),
    };
    // fmsave reads <QIBIBIB starting at trait_bits_off (q-8), where q+0..15 hold first/surname/common ids + zero guard bytes.
    // Specifically check first_name_id_off, surname_id_off, common_name_id_off relative to block_start:
    let f_off = block_start + pl.first_name_id_off;
    let s_off = block_start + pl.surname_id_off;
    let c_off = block_start + pl.common_name_id_off;
    if s_off + 5 > db.len() || c_off + 5 > db.len() || f_off + 5 > db.len() {
        return Ok(None);
    }
    let first_id = r_u32(db, f_off).unwrap();
    let surname_id = r_u32(db, s_off).unwrap();
    let common_id = r_u32(db, c_off).unwrap();
    if db[f_off + 4] != 0 || db[s_off + 4] != 0 || db[c_off + 4] != 0 {
        return Ok(None);
    }
    let lim = pl.name_id_limit;
    if (first_id != MISSING_U32 && first_id >= lim)
        || (surname_id != MISSING_U32 && surname_id >= lim)
        || (common_id != MISSING_U32 && common_id >= lim)
    {
        return Ok(None);
    }

    // Validated! Read nation, personality, relations
    let nation_off = birth_off + pl.nation_id_off;
    let pers_start = birth_off + pl.personality_offset_from_birth;
    let present_off = birth_off + pl.rel_present_off;
    let count_off = birth_off + pl.rel_count_off;
    if present_off + 1 > win_end || nation_off + 2 > win_end || pers_start + 8 > win_end {
        return Err(());
    }
    let nation_id = r_u16(db, nation_off).unwrap() as u32;
    let mut personality = [10u8; 8];
    personality.copy_from_slice(&db[pers_start..pers_start + 8]);

    let present = db[present_off];
    let rel_count = if present == 0 {
        0usize
    } else {
        if count_off + 1 > win_end {
            return Err(());
        }
        db[count_off] as usize
    };

    let mut second_nations: Vec<u32> = Vec::new();
    let mut hg_nations: Vec<u32> = Vec::new();
    let mut hg_clubs: Vec<i32> = Vec::new();
    let mut seen_hg_club_refs: Vec<u32> = Vec::new();

    if rel_count > 0 {
        let ent_start = birth_off + pl.rel_entries_off;
        let ent_end = ent_start + rel_count * pl.rel_entry_bytes;
        if ent_end > win_end {
            return Err(());
        }
        for k in 0..rel_count {
            let ea = ent_start + k * pl.rel_entry_bytes;
            let referenced = r_u32(db, ea + pl.rel_ref_off).unwrap();
            let pair_key = r_u16(db, ea + pl.rel_kind_role_off).unwrap();
            if pair_key == pl.second_nation_key {
                if !second_nations.contains(&referenced) {
                    second_nations.push(referenced);
                }
            } else if pair_key == pl.hg_nation_key {
                if !hg_nations.contains(&referenced) {
                    hg_nations.push(referenced);
                }
            } else if pair_key == pl.hg_club_key && !seen_hg_club_refs.contains(&referenced) {
                seen_hg_club_refs.push(referenced);
                let cuid = match club_idx_keys.binary_search(&referenced) {
                    Ok(pos) => club_idx_vals[pos] as i32,
                    Err(_) => -1i32,
                };
                hg_clubs.push(cuid);
            }
        }
    }

    let first = resolve_pool_name(db, first_pool, first_id);
    let last = resolve_pool_name(db, surname_pool, surname_id);
    let common = if common_id == MISSING_U32 {
        None
    } else {
        resolve_pool_name(db, common_pool, common_id)
            .or_else(|| resolve_pool_name(db, first_pool, common_id))
            .or_else(|| resolve_pool_name(db, surname_pool, common_id))
    };
    let legal = if legal_len == 0 {
        None
    } else {
        let ls = block_start + pl.legal_name_off;
        let slice = match db.get(ls..ls + legal_len) {
            Some(v) => v,
            None => return Err(()),
        };
        match std::str::from_utf8(slice) {
            Ok(s) => Some(s),
            Err(_) => return Err(()),
        }
    };

    let (birth_ymd, age) = match decode_birth_ymd_unchecked(raw_birth) {
        Some((by, bm, bd)) => {
            let mut a = (clock_y as i32) - (by as i32);
            if (clock_m, clock_d) < (bm, bd) {
                a -= 1;
            }
            (ymd_pack(by, bm, bd), a)
        }
        None => (0, -1),
    };

    Ok(Some(PersonDecoded {
        first,
        last,
        common,
        legal,
        birth_ymd,
        age,
        nation_id,
        personality,
        trait_bits,
        second_nations,
        hg_nations,
        hg_clubs,
    }))
}

fn decode_person_block<'a>(
    db: &'a [u8],
    win_start: usize,
    win_end: usize,
    pl: &PersonLayoutSpec,
    first_pool: &[u64],
    surname_pool: &[u64],
    common_pool: &[u64],
    club_idx_keys: &[u32],
    club_idx_vals: &[u32],
    clock_y: u32,
    clock_m: u8,
    clock_d: u8,
) -> Result<Option<PersonDecoded<'a>>, ()> {
    let zero_from_birth = pl.personality_offset_from_birth.saturating_sub(1);
    let needle_len = 1 + pl.personality_count;
    let search_start = win_start + zero_from_birth;
    if search_start + needle_len > win_end || win_end > db.len() {
        return Ok(None);
    }

    let mut selected: Option<PersonDecoded<'a>> = None;
    let slice = &db[search_start..win_end];
    let max_i = slice.len() - needle_len;
    let mut i = 0;
    while i <= max_i {
        if slice[i] == 0
            && slice[i + 1..i + needle_len]
                .iter()
                .all(|&v| v >= pl.pers_lo && v <= pl.pers_hi)
        {
            let zero_pos = search_start + i;
            let birth_off = zero_pos - zero_from_birth;
            if let Some(p) = try_person_candidate(
                db,
                birth_off,
                win_end,
                pl,
                first_pool,
                surname_pool,
                common_pool,
                club_idx_keys,
                club_idx_vals,
                clock_y,
                clock_m,
                clock_d,
            )? {
                if !pl.require_unique_candidate {
                    return Ok(Some(p));
                }
                if selected.is_some() {
                    return Ok(None);
                }
                selected = Some(p);
            }
        }
        i += 1;
    }
    Ok(selected)
}

// -----------------------------------------------------------------------------
// Stage 2 helpers: Contract Decoder (matching fmsave/readers/contracts.py)
// -----------------------------------------------------------------------------
#[inline(always)]
fn lookup_team_club(team_ids: &[u32], club_uids: &[u32], tid: u32) -> Option<u32> {
    let idx = team_ids.binary_search(&tid).ok()?;
    let c = club_uids[idx];
    if c == MISSING_U32 {
        None
    } else {
        Some(c)
    }
}

#[derive(Clone)]
#[allow(dead_code)]
struct ChainRec {
    club_uid: Option<u32>,
    team_id: u32,
    wage: u32,
    start: u32, // packed yyyymmdd or 0
    end: u32,   // packed yyyymmdd or 0
    has_terms: bool,
    squad_status: u16, // 0xFFFF if None
    has_type: bool,
    clauses: Vec<(u16, u32)>, // (kind_raw, value)
}

impl ChainRec {
    #[inline(always)]
    fn carries_no_contract(&self) -> bool {
        self.has_terms && self.wage == 0 && self.end == 0 && !self.has_type
    }
}

fn locate_tail(db: &[u8], tag_off: usize, cl: &ContractLayoutSpec) -> Option<usize> {
    let first = tag_off.checked_sub(cl.tail_base_off)?;
    let dblen = db.len();
    if first + cl.tail_min_size <= dblen
        && db[first] == 0
        && db[first + 1] == 0
        && db[first + cl.tail_sig_off..].starts_with(&cl.tail_sig)
        && r_u32(db, first + cl.tail_event_count_off) == Some(0)
    {
        return Some(first);
    }
    let step = cl.tail_step_bytes;
    let lowest = first.saturating_sub(step * cl.tail_max_event_count);
    let search_end = (first.checked_sub(step)? + cl.tail_sig_off + cl.tail_sig.len()).min(dblen);
    let sig_start = lowest + cl.tail_sig_off;
    if search_end <= sig_start {
        return None;
    }
    let mut r_end = search_end;
    while let Some(hit) = rfind_subslice(db, sig_start, r_end, &cl.tail_sig) {
        let cand = hit - cl.tail_sig_off;
        let dist = first - cand;
        if dist % step == 0
            && cand + cl.tail_min_size <= dblen
            && db[cand] == 0
            && db[cand + 1] == 0
        {
            let ec = (dist / step) as u32;
            if r_u32(db, cand + cl.tail_event_count_off) == Some(ec) {
                return Some(cand);
            }
        }
        r_end = hit + cl.tail_sig.len().min(4);
        if r_end <= sig_start {
            break;
        }
    }
    None
}

fn locate_clause_base_fast(db: &[u8], tail_off: usize, cl: &ContractLayoutSpec) -> Option<(usize, usize)> {
    let dblen = db.len();
    for count in 0..=cl.clause_max_count {
        let base = tail_off.checked_sub(cl.clause_step_bytes * count)?;
        let ff_start = (base as isize) + cl.clause_ff_off;
        let count_at = (base as isize) + cl.clause_count_off;
        if ff_start < 0 || count_at < 0 {
            return None;
        }
        let ff_s = ff_start as usize;
        let ca = count_at as usize;
        if ca < dblen && db[ca] == count as u8 {
            let need_len = cl.clause_ff_count + cl.clause_zero_count + 1;
            if ff_s + need_len <= dblen
                && db[ff_s..ff_s + cl.clause_ff_count].iter().all(|&b| b == 0xFF)
                && db[ff_s + cl.clause_ff_count..ff_s + cl.clause_ff_count + cl.clause_zero_count]
                    .iter()
                    .all(|&b| b == 0)
            {
                return Some((base, count));
            }
        }
    }
    None
}

fn read_unsigned(db: &[u8], off: usize, width: usize) -> Option<u32> {
    match width {
        1 => db.get(off).map(|&b| b as u32),
        2 => r_u16(db, off).map(|v| v as u32),
        4 => r_u32(db, off),
        _ => None,
    }
}

fn locate_clause_base_fallback(
    db: &[u8],
    tail_off: usize,
    cl: &ContractLayoutSpec,
) -> Option<(usize, usize)> {
    let trailer_start = tail_off.checked_sub(cl.clause_trailer_bytes)?;
    if !db.get(trailer_start..)?.iter().take(cl.clause_trailer_bytes).all(|&b| b == 0) {
        return None;
    }
    let flag_bytes = cl.clause_award_flag_bytes;
    let absent_flag = trailer_start.checked_sub(flag_bytes)?;

    let mut award_starts: Vec<(usize, usize)> = Vec::new();
    if read_unsigned(db, absent_flag, flag_bytes) == Some(0) {
        award_starts.push((absent_flag, trailer_start));
    }
    let ac_bytes = cl.clause_award_count_bytes;
    let ai_bytes = cl.clause_award_item_bytes;
    for ac in 0..=cl.clause_award_max_count {
        let items_start = match trailer_start.checked_sub(ai_bytes * ac) {
            Some(v) => v,
            None => break,
        };
        let count_off = match items_start.checked_sub(ac_bytes) {
            Some(v) => v,
            None => break,
        };
        let flag_off = match count_off.checked_sub(flag_bytes) {
            Some(v) => v,
            None => break,
        };
        if read_unsigned(db, count_off, ac_bytes) == Some(ac as u32)
            && read_unsigned(db, flag_off, flag_bytes) == Some(1)
            && (0..ac).all(|idx| {
                db.get(items_start + ai_bytes * idx..)
                    .map_or(false, |s| s.starts_with(&cl.clause_award_item_prefix))
            })
        {
            award_starts.push((flag_off, items_start));
        }
    }

    let cc_bytes = cl.clause_comp_count_bytes;
    let ci_bytes = cl.clause_comp_item_bytes;
    let empty_marker_at = ((tail_off as isize) + cl.clause_ff_off) as usize;
    let mut empty_cand: Option<(usize, usize)> = None;
    let mut empty_in_bonus = false;
    let mut best: Option<(usize, usize)> = None;
    let team_id_bytes = cl.clause_team_marker_id_bytes;
    let team_zero_run = cl.clause_ff_count - team_id_bytes;

    for (award_start, award_items_start) in award_starts {
        for cc in 0..=cl.clause_comp_max_count {
            let comp_items_start = match award_start.checked_sub(ci_bytes * cc) {
                Some(v) => v,
                None => break,
            };
            let entries_end = match comp_items_start.checked_sub(cc_bytes) {
                Some(v) => v,
                None => break,
            };
            if read_unsigned(db, entries_end, cc_bytes) != Some(cc as u32) {
                continue;
            }
            if !(0..cc).all(|idx| {
                db.get(comp_items_start + ci_bytes * idx..)
                    .map_or(false, |s| s.starts_with(&cl.clause_comp_item_prefix))
            }) {
                continue;
            }
            for clause_count in 0..=cl.clause_max_count {
                let base_rel = (entries_end as isize)
                    - cl.clause_entries_off
                    - ((cl.clause_entry_bytes * clause_count) as isize);
                if base_rel < 0 {
                    break;
                }
                let base = base_rel as usize;
                let marker_rel = base_rel + cl.clause_ff_off;
                if marker_rel < 0 {
                    break;
                }
                let marker_off = marker_rel as usize;
                let z_off = (base_rel + cl.clause_zero_off) as usize;
                if z_off + cl.clause_zero_count + 1 > db.len() {
                    continue;
                }
                if !db[z_off..z_off + cl.clause_zero_count].iter().all(|&b| b == 0)
                    || db[z_off + cl.clause_zero_count] != clause_count as u8
                {
                    continue;
                }
                if marker_off + cl.clause_ff_count > db.len() {
                    continue;
                }
                let ff_slice = &db[marker_off..marker_off + cl.clause_ff_count];
                let is_all_ff = ff_slice.iter().all(|&b| b == 0xFF);
                if !is_all_ff {
                    let id_s = &ff_slice[..team_id_bytes];
                    if id_s.iter().all(|&b| b == 0xFF)
                        || id_s.iter().all(|&b| b == 0)
                        || !ff_slice[team_id_bytes..team_id_bytes + team_zero_run]
                            .iter()
                            .all(|&b| b == 0)
                    {
                        continue;
                    }
                }
                let cand = (base, clause_count);
                if marker_off == empty_marker_at {
                    empty_cand = Some(cand);
                    continue;
                }
                if (comp_items_start <= empty_marker_at && empty_marker_at < award_start)
                    || (award_items_start <= empty_marker_at && empty_marker_at < trailer_start)
                {
                    empty_in_bonus = true;
                }
                if best.map_or(true, |b| base > b.0) {
                    best = Some(cand);
                }
                break;
            }
        }
    }
    if !empty_in_bonus {
        if let Some(c) = empty_cand {
            return Some(c);
        }
    }
    best
}

fn read_clauses_vec(db: &[u8], base: usize, count: usize, cl: &ContractLayoutSpec) -> Vec<(u16, u32)> {
    if count == 0 {
        return Vec::new();
    }
    let start = ((base as isize) + cl.clause_entries_off) as usize;
    let mut out = Vec::with_capacity(count);
    for idx in 0..count {
        let eo = start + idx * cl.clause_entry_bytes;
        if eo + cl.clause_entry_bytes > db.len() {
            break;
        }
        let val = r_u32(db, eo + cl.clause_value_off).unwrap_or(MISSING_U32);
        let kind = r_u16(db, eo + cl.clause_kind_off).unwrap_or(u16::MAX);
        if val != MISSING_U32 {
            out.push((kind, val));
        }
    }
    out
}

fn decode_chain_record(
    db: &[u8],
    tag_off: usize,
    cl: &ContractLayoutSpec,
    team_ids: &[u32],
    club_uids: &[u32],
) -> Option<ChainRec> {
    let tid = r_u32(db, tag_off + cl.team_id_off)?;
    let wage = r_u32(db, tag_off + cl.wage_off)?;
    let club_uid = lookup_team_club(team_ids, club_uids, tid);

    let start_rel = (tag_off as isize) + cl.start_off;
    let start = if start_rel >= 0 {
        decode_game_date(db, start_rel as usize).unwrap_or(0)
    } else {
        0
    };

    let Some(tail_off) = locate_tail(db, tag_off, cl) else {
        return Some(ChainRec {
            club_uid,
            team_id: tid,
            wage,
            start,
            end: 0,
            has_terms: false,
            squad_status: u16::MAX,
            has_type: false,
            clauses: Vec::new(),
        });
    };

    let end = decode_game_date(db, tail_off + cl.tail_end_off).unwrap_or(0);
    let squad_status = db.get(tail_off + cl.tail_squad_status_off).copied()? as u16;
    let clause_base = locate_clause_base_fast(db, tail_off, cl)
        .or_else(|| locate_clause_base_fallback(db, tail_off, cl));
    let Some((base, count)) = clause_base else {
        return Some(ChainRec {
            club_uid,
            team_id: tid,
            wage,
            start,
            end,
            has_terms: true,
            squad_status,
            has_type: false,
            clauses: Vec::new(),
        });
    };
    let clauses = read_clauses_vec(db, base, count, cl);
    let head_min = (base as isize) + cl.head_min_off;
    let head_end = (base as isize) + cl.head_end_off;
    let mut has_type = false;
    if head_min >= 0 && (head_end as usize) <= db.len() {
        let g_at = ((base as isize) + cl.head_gate_off) as usize;
        if r_u16(db, g_at) == Some(cl.head_gate_val) {
            has_type = true;
        }
    }
    Some(ChainRec {
        club_uid,
        team_id: tid,
        wage,
        start,
        end,
        has_terms: true,
        squad_status,
        has_type,
        clauses,
    })
}

fn is_date_marked_record(
    db: &[u8],
    tag_off: usize,
    cl: &ContractLayoutSpec,
    team_ids: &[u32],
    club_uids: &[u32],
) -> bool {
    let start_rel = (tag_off as isize) + cl.start_off;
    if start_rel < 0 || tag_off + 4 > db.len() {
        return false;
    }
    if decode_game_date(db, tag_off).is_none() || decode_game_date(db, start_rel as usize).is_none()
    {
        return false;
    }
    let Some(tid) = r_u32(db, tag_off + cl.team_id_off) else {
        return false;
    };
    lookup_team_club(team_ids, club_uids, tid).is_some()
}

fn latest_started_idx(
    records: &[ChainRec],
    player_club_uid: Option<u32>,
    with_tail: bool,
    clock_ymd: u32,
) -> Option<usize> {
    let mut at_own_idx: Option<usize> = None;
    let mut at_own_key: (u32, u32) = (0, 0);
    let mut latest_idx: Option<usize> = None;
    let mut latest_key: (u32, u32) = (0, 0);
    let mut earliest_run_club: Option<u32> = None;
    let mut earliest_run_key: (u32, u32) = (u32::MAX, u32::MAX);
    let mut earliest_fill_club: Option<u32> = None;
    let mut earliest_fill_key: (u32, u32) = (u32::MAX, u32::MAX);
    let mut any_running = false;
    let mut any_filled = false;

    for (idx, r) in records.iter().enumerate() {
        if r.has_terms != with_tail || r.start == 0 || r.start > clock_ymd {
            continue;
        }
        let end_eff = if r.end == 0 { r.start } else { r.end };
        let key = (r.start, end_eff);
        if latest_idx.is_none() || key > latest_key {
            latest_idx = Some(idx);
            latest_key = key;
        }
        if r.end != 0 && r.end < clock_ymd {
            continue;
        }
        if let Some(p_cuid) = player_club_uid {
            if r.club_uid == Some(p_cuid) {
                if at_own_idx.is_none() || key > at_own_key {
                    at_own_idx = Some(idx);
                    at_own_key = key;
                }
                continue;
            }
        }
        if !any_running || key < earliest_run_key {
            any_running = true;
            earliest_run_key = key;
            earliest_run_club = r.club_uid;
        }
        if !r.carries_no_contract() && (!any_filled || key < earliest_fill_key) {
            any_filled = true;
            earliest_fill_key = key;
            earliest_fill_club = r.club_uid;
        }
    }
    if at_own_idx.is_some() {
        return at_own_idx;
    }
    if player_club_uid.is_none() || !any_running {
        return latest_idx;
    }
    let target_club = if any_filled {
        earliest_fill_club
    } else {
        earliest_run_club
    };
    let mut chosen: Option<usize> = None;
    let mut chosen_key: (u32, u32) = (0, 0);
    for (idx, r) in records.iter().enumerate() {
        if r.has_terms != with_tail || r.club_uid != target_club || r.start == 0 || r.start > clock_ymd
        {
            continue;
        }
        if r.end != 0 && r.end < clock_ymd {
            continue;
        }
        let end_eff = if r.end == 0 { r.start } else { r.end };
        let key = (r.start, end_eff);
        if chosen.is_none() || key > chosen_key {
            chosen = Some(idx);
            chosen_key = key;
        }
    }
    chosen
}

fn locate_block_for_loan(db: &[u8], tag_off: usize, cl: &ContractLayoutSpec) -> Option<(u32, u32)> {
    let first = tag_off.checked_sub(cl.tail_base_off)?;
    if first + cl.tail_event_count_off + 4 > db.len() {
        return None;
    }
    for bc in 0..=cl.loan_block_max_event_count {
        let block_off = first.checked_sub(cl.tail_step_bytes * bc)?;
        if r_u32(db, block_off + cl.tail_event_count_off) != Some(bc as u32) {
            continue;
        }
        let end_at = block_off + cl.tail_end_off;
        let raw_end = r_u32(db, end_at)?;
        let block_end = decode_game_date(db, end_at).unwrap_or(0);
        if block_end == 0 && raw_end != MISSING_U32 {
            continue;
        }
        let marker = r_u32(db, block_off + cl.tail_e24_off)?;
        return Some((marker, block_end));
    }
    None
}

fn find_fallback_dates(
    db: &[u8],
    rec_off: usize,
    win_end: usize,
    obj_end: Option<usize>,
    cl: &ContractLayoutSpec,
) -> (u32, u32) {
    let start = rec_off + cl.fb_start_from_rec;
    let mut lim = win_end.saturating_sub(cl.fb_end_margin);
    if let Some(oe) = obj_end {
        lim = lim.min(oe);
    }
    lim = lim.max(start).min(db.len());
    let mut best_s = 0u32;
    let mut best_e = 0u32;
    let mut pos = start;
    while let Some(hit) = find_subslice(db, pos, lim, &[0xFF, 0xFF, 0xFF, 0xFF]) {
        let d_off = hit + 8;
        let nz_start = d_off + cl.fb_nz_off;
        if d_off + cl.fb_gate_len <= lim
            && nz_start + cl.fb_nz_len <= db.len()
            && !db[nz_start..nz_start + cl.fb_nz_len].iter().all(|&b| b == 0)
        {
            if let Some(ed) = decode_game_date(db, d_off + cl.fb_end_off) {
                if ed > best_e {
                    if let Some(sd) = decode_game_date(db, d_off + cl.fb_start_off) {
                        if ed > sd {
                            best_e = ed;
                            best_s = sd;
                        }
                    }
                }
            }
        }
        pos = hit + 1;
    }
    (best_s, best_e)
}

fn is_retained_nonterms_block(
    db: &[u8],
    chain_off: usize,
    rec: &ChainRec,
    rec_start: usize,
    rec_end: usize,
    cl: &ContractLayoutSpec,
) -> bool {
    if rec.has_terms {
        return false;
    }
    let Some(base) = chain_off.checked_sub(cl.tail_base_off) else {
        return false;
    };
    if base < rec_start {
        return false;
    }
    let need = cl
        .nonterms_block_prefix
        .len()
        .max(cl.tail_end_off + 4)
        .max(cl.tail_printed_start_off + cl.tag.len())
        .max(cl.tail_event_count_off + 4);
    if base + need > rec_end.min(db.len()) {
        return false;
    }
    db[base..].starts_with(&cl.nonterms_block_prefix)
        && db[base + cl.tail_printed_start_off..].starts_with(&cl.tag)
        && r_u32(db, base + cl.tail_event_count_off) == Some(0)
        && decode_game_date(db, base + cl.tail_end_off).is_some()
}

struct ContractDecoded {
    has_contract: bool,
    club_uid: Option<u32>,
    wage: u32,
    end_ymd: u32,
    squad_status: u16,
    on_loan: bool,
    loan_parent_uid: Option<u32>,
    rc_num: i64,
    rc_info: String,
}

fn decode_contract_info(
    db: &[u8],
    rec_off: usize,
    win_end: usize,
    is_last: bool,
    pindex: u32,
    player_club_uid: Option<u32>,
    reg_missing: bool,
    obj_end: Option<usize>,
    clock_ymd: u32,
    cl: &ContractLayoutSpec,
    team_ids: &[u32],
    club_uids: &[u32],
) -> ContractDecoded {
    let search_start = ((rec_off as isize) + cl.chain_win_start).max(0) as usize;
    let search_end = (if is_last {
        win_end as isize
    } else {
        (win_end as isize) + cl.chain_win_end
    })
    .max(search_start as isize) as usize;
    let sel = (pindex + 1).to_le_bytes();
    let s_off = cl.selector_off;

    let mut offsets: Vec<usize> = Vec::new();
    let mut records: Vec<ChainRec> = Vec::new();
    let mut pos = search_start + s_off;
    let end_limit = (search_end + s_off).min(db.len());
    while let Some(hit) = find_subslice(db, pos, end_limit, &sel) {
        let tag_off = hit - s_off;
        if search_start <= tag_off && tag_off < search_end {
            if db[tag_off..].starts_with(&cl.tag)
                || is_date_marked_record(db, tag_off, cl, team_ids, club_uids)
            {
                if let Some(cr) = decode_chain_record(db, tag_off, cl, team_ids, club_uids) {
                    offsets.push(tag_off);
                    records.push(cr);
                }
            }
        }
        pos = hit + 1;
    }

    let any_tail = records.iter().any(|r| r.has_terms);
    let (fb_start, fb_end) = if records.is_empty() || !any_tail {
        find_fallback_dates(db, rec_off, win_end, obj_end, cl)
    } else {
        (0, 0)
    };

    if records.is_empty() && fb_start == 0 && fb_end == 0 {
        return ContractDecoded {
            has_contract: false,
            club_uid: None,
            wage: 0,
            end_ymd: 0,
            squad_status: u16::MAX,
            on_loan: false,
            loan_parent_uid: None,
            rc_num: -1,
            rc_info: String::new(),
        };
    }

    if records.is_empty() {
        let end_ymd = if fb_end != 0 && fb_end >= clock_ymd {
            fb_end
        } else {
            0
        };
        return ContractDecoded {
            has_contract: true,
            club_uid: None,
            wage: 0,
            end_ymd,
            squad_status: u16::MAX,
            on_loan: false,
            loan_parent_uid: None,
            rc_num: -1,
            rc_info: String::new(),
        };
    }

    let only_nonterms = reg_missing
        && (fb_end == 0 || fb_end < clock_ymd)
        && offsets
            .iter()
            .zip(records.iter())
            .all(|(&o, r)| is_retained_nonterms_block(db, o, r, rec_off, win_end, cl));

    let in_eff_idx = if only_nonterms {
        None
    } else {
        latest_started_idx(&records, player_club_uid, true, clock_ymd)
            .or_else(|| latest_started_idx(&records, player_club_uid, false, clock_ymd))
    };

    let (c_club_uid, wage, in_eff_end, squad_status, clauses) = match in_eff_idx {
        None => (None, 0, 0, u16::MAX, &[][..]),
        Some(idx) => {
            let r = &records[idx];
            if r.has_terms {
                (r.club_uid, r.wage, r.end, r.squad_status, r.clauses.as_slice())
            } else {
                (r.club_uid, r.wage, r.end, u16::MAX, &[][..])
            }
        }
    };

    let end_ymd = if in_eff_end != 0 {
        in_eff_end
    } else if !any_tail && fb_end != 0 && fb_end >= clock_ymd {
        fb_end
    } else {
        0
    };

    let mut on_loan = false;
    let mut loan_parent_uid: Option<u32> = None;
    if let (Some(p_cuid), Some(cc_uid)) = (player_club_uid, c_club_uid) {
        if cc_uid != p_cuid {
            // Loan check (_loan_dates in contracts.py:1245-1284)
            let mut cur: Option<(usize, usize)> = None;
            let mut cur_key: (u32, usize) = (0, 0);
            for (idx, (&co, cr)) in offsets.iter().zip(records.iter()).enumerate() {
                if cr.club_uid != Some(p_cuid) {
                    continue;
                }
                if cr.start != 0 && cr.start > clock_ymd {
                    continue;
                }
                let s_eff = if cr.start == 0 { clock_ymd } else { cr.start };
                let key = (s_eff, co);
                if cur.is_none() || key > cur_key {
                    cur = Some((co, idx));
                    cur_key = key;
                }
            }
            if let Some((cur_off, cur_idx)) = cur {
                if !records[cur_idx].has_terms {
                    if let Some((b_marker, b_end)) = locate_block_for_loan(db, cur_off, cl) {
                        if b_marker == MISSING_U32 && b_end != 0 && b_end >= clock_ymd {
                            on_loan = true;
                            loan_parent_uid = Some(cc_uid);
                        }
                    }
                }
            }
        }
    }

    // Release clause summary matching ui.py:_extract_release_clause
    let mut univ_min: Option<i64> = None;
    let mut scoped_min: Option<i64> = None;
    let mut info_entries: Vec<(u8, i64, &'static str)> = Vec::new();
    for &(kraw, val) in clauses {
        if val == 0 {
            continue;
        }
        let (disp, prio): (&'static str, u8) = match kraw {
            0 => ("Min Fee Release", 0),
            55 => ("Active Relegation Release", 0),
            16 => ("Foreign Clubs Release", 1),
            17 => ("Higher Division Release", 1),
            18 => ("Domestic Clubs Release", 1),
            27 => ("Champions League Release", 1),
            31 => ("Continental Competition Release", 1),
            1 => ("Relegation Release", 2),
            2 => ("Non-Promotion Release", 2),
            _ => continue,
        };
        let v = val as i64;
        info_entries.push((prio, v, disp));
        if prio == 0 {
            univ_min = Some(univ_min.map_or(v, |m| m.min(v)));
        } else if prio == 1 {
            scoped_min = Some(scoped_min.map_or(v, |m| m.min(v)));
        }
    }
    let rc_num = univ_min.or(scoped_min).unwrap_or(-1);
    let mut rc_info = String::new();
    if !info_entries.is_empty() {
        info_entries.sort_unstable_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)).then(a.2.cmp(b.2)));
        for (i, &(_, v, disp)) in info_entries.iter().enumerate() {
            if i > 0 {
                rc_info.push('|');
            }
            use std::fmt::Write;
            let _ = write!(&mut rc_info, "{}={}", disp, v);
        }
    }

    ContractDecoded {
        has_contract: true,
        club_uid: c_club_uid,
        wage,
        end_ymd,
        squad_status,
        on_loan,
        loan_parent_uid,
        rc_num,
        rc_info,
    }
}

// -----------------------------------------------------------------------------
// Stage 3: Multi-core Player Decode + Packing + Inline SoA Buffers
// -----------------------------------------------------------------------------
fn build_scale_table() -> [u8; 256] {
    let mut lut = [0u8; 256];
    for raw in 0..256u16 {
        lut[raw as usize] = ((raw + 2) / 5).max(1) as u8;
    }
    lut
}

#[inline(always)]
fn push_u32_slice(arena: &mut Vec<u8>, vals: &[u32]) -> (u32, u16) {
    if vals.is_empty() {
        return (0, 0);
    }
    let off = arena.len() as u32;
    for &v in vals {
        arena.extend_from_slice(&v.to_le_bytes());
    }
    (off, vals.len().min(u16::MAX as usize) as u16)
}

#[inline(always)]
fn push_i32_slice(arena: &mut Vec<u8>, vals: &[i32]) -> (u32, u16) {
    if vals.is_empty() {
        return (0, 0);
    }
    let off = arena.len() as u32;
    for &v in vals {
        arena.extend_from_slice(&v.to_le_bytes());
    }
    (off, vals.len().min(u16::MAX as usize) as u16)
}

#[inline(always)]
fn push_str(arena: &mut Vec<u8>, s: &str) -> (u32, u32) {
    if s.is_empty() {
        return (0, 0);
    }
    let off = arena.len() as u32;
    arena.extend_from_slice(s.as_bytes());
    (off, s.len() as u32)
}

#[no_mangle]
pub unsafe extern "C" fn fm_decode_save_players(
    db_ptr: *const u8,
    db_len: usize,
    name_pools_end: usize,
    first_ptr: *const u64,
    first_len: usize,
    surname_ptr: *const u64,
    surname_len: usize,
    common_ptr: *const u64,
    common_len: usize,
    layout_ptr: *const u8,
    layout_len: usize,
    clock_year: u32,
    clock_month: u8,
    clock_day: u8,
    team_ids_ptr: *const u32,
    team_club_uids_ptr: *const u32,
    team_len: usize,
    hg_idx_keys_ptr: *const u32,
    hg_idx_vals_ptr: *const u32,
    hg_idx_len: usize,
    out_status: *mut i32,
) -> *mut DecodedSaveResult {
    let set_st = |code: i32| {
        if !out_status.is_null() {
            *out_status = code;
        }
    };
    if db_ptr.is_null() || layout_ptr.is_null() || db_len == 0 {
        set_st(-1);
        return std::ptr::null_mut();
    }
    let db = slice::from_raw_parts(db_ptr, db_len);
    let layout_blob = slice::from_raw_parts(layout_ptr, layout_len);
    let Some(spec) = FullLayoutSpec::parse(layout_blob) else {
        set_st(-2);
        return std::ptr::null_mut();
    };
    let first_pool = if first_len == 0 || first_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(first_ptr, first_len)
    };
    let surname_pool = if surname_len == 0 || surname_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(surname_ptr, surname_len)
    };
    let common_pool = if common_len == 0 || common_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(common_ptr, common_len)
    };
    let team_ids = if team_len == 0 || team_ids_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(team_ids_ptr, team_len)
    };
    let team_club_uids = if team_len == 0 || team_club_uids_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(team_club_uids_ptr, team_len)
    };
    let hg_idx_keys = if hg_idx_len == 0 || hg_idx_keys_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(hg_idx_keys_ptr, hg_idx_len)
    };
    let hg_idx_vals = if hg_idx_len == 0 || hg_idx_vals_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(hg_idx_vals_ptr, hg_idx_len)
    };

    let Some(records) = scan_player_records(db, name_pools_end, &spec.player) else {
        set_st(-2);
        return std::ptr::null_mut();
    };

    let Some(res) = decode_players_from_records(
        db,
        &spec,
        &records,
        first_pool,
        surname_pool,
        common_pool,
        clock_year,
        clock_month,
        clock_day,
        team_ids,
        team_club_uids,
        hg_idx_keys,
        hg_idx_vals,
    ) else {
        set_st(-2);
        return std::ptr::null_mut();
    };

    set_st(0);
    Box::into_raw(Box::new(res))
}

#[allow(clippy::too_many_arguments)]
fn decode_players_from_records(
    db: &[u8],
    spec: &FullLayoutSpec,
    records: &[ScannedRec],
    first_pool: &[u64],
    surname_pool: &[u64],
    common_pool: &[u64],
    clock_year: u32,
    clock_month: u8,
    clock_day: u8,
    team_ids: &[u32],
    team_club_uids: &[u32],
    hg_idx_keys: &[u32],
    hg_idx_vals: &[u32],
) -> Option<DecodedSaveResult> {
    let clock_ymd = ymd_pack(clock_year, clock_month, clock_day);
    let scale_lut = build_scale_table();
    let unambiguous: Vec<&ScannedRec> = records.iter().filter(|r| !r.ambiguous).collect();
    let total = unambiguous.len();
    let chunk_size = 256usize;
    let pl = &spec.player;
    let pnl = &spec.person;
    let ctl = &spec.contract;

    struct ChunkOut {
        rows: Vec<OutPlayerRow>,
        vars: Vec<u8>,
        attrs: Vec<u8>,
        poss: Vec<u8>,
        devs: Vec<u8>,
        ages: Vec<u8>,
        denses: Vec<u8>,
    }

    let chunks_res: Result<Vec<ChunkOut>, ()> = with_worker_pool(|| {
        unambiguous
            .par_chunks(chunk_size)
            .map(|batch| {
                let b_len = batch.len();
                let mut out_rows = Vec::with_capacity(b_len);
                let mut out_vars = Vec::with_capacity(b_len * 32);
                let mut out_attrs = Vec::with_capacity(b_len * ATTR_STRIDE);
                let mut out_poss = Vec::with_capacity(b_len * POS_STRIDE);
                let mut out_devs = Vec::with_capacity(b_len * DEV_BYTES_STRIDE);
                let mut out_ages = Vec::with_capacity(b_len);
                let mut out_denses = Vec::with_capacity(b_len);

                for &rec in batch {
                    let ro = rec.offset;
                    let ro_i = ro as isize;
                    let win_end = rec.next_offset;

                    let ca = r_u16(db, (ro_i + pl.ca_offset) as usize).unwrap_or(0) as u32;
                    let pa_raw = r_i16(db, (ro_i + pl.pa_offset) as usize).unwrap_or(-1);
                    let home_rep = r_u16(db, (ro_i + pl.home_rep_offset) as usize).unwrap_or(0) as u32;
                    let cur_rep = r_u16(db, (ro_i + pl.current_rep_offset) as usize).unwrap_or(0) as u32;
                    let world_rep = r_u16(db, (ro_i + pl.world_rep_offset) as usize).unwrap_or(0) as u32;
                    let rep_bucket = db[(ro_i + pl.rep_bucket_offset) as usize] as u16;
                    let stored_tid = r_u32(db, (ro_i + pl.team_id_offset) as usize).unwrap_or(MISSING_U32);
                    let club_uid_opt = if stored_tid == MISSING_U32 {
                        None
                    } else {
                        lookup_team_club(team_ids, team_club_uids, stored_tid)
                    };

                    let rat_start = (ro_i + pl.ratings_offset) as usize;
                    let ratings = &db[rat_start..rat_start + pl.ratings_count];
                    let mut pos14 = [0u8; POS_STRIDE];
                    for (dst_i, &src_i) in pl.pos_src.iter().enumerate() {
                        pos14[dst_i] = ratings[src_i as usize];
                    }

                    let attr_start = (ro_i + pl.attributes_offset) as usize;
                    let raw_attr = &db[attr_start..attr_start + pl.attribute_count];
                    let left_foot = scale_lut[raw_attr[pl.left_foot_index] as usize];
                    let right_foot = scale_lut[raw_attr[pl.right_foot_index] as usize];

                    let raw_tval = r_u32(db, (ro_i + pl.transfer_value_offset) as usize).unwrap_or(MISSING_U32);
                    let val_num = if raw_tval == MISSING_U32 || raw_tval == pl.transfer_value_placeholder || raw_tval == 0 {
                        -1i32
                    } else {
                        raw_tval.min(i32::MAX as u32) as i32
                    };
                    let height_cm = db[(ro_i + pl.height_offset) as usize] as u16;

                    let closing_search_end = if rec.next_ambiguous {
                        ((win_end as isize) + pl.pindex_offset).max(0) as usize
                    } else {
                        win_end
                    };
                    let closing_hdr = closing_person_header(
                        db,
                        rec.pindex,
                        ro + pl.decode_extent,
                        closing_search_end,
                        rec.uid,
                        if rec.is_last || rec.next_ambiguous { None } else { Some(rec.next_uid) },
                        pl.allocated_uid_minimum,
                    );
                    let unique_id = closing_hdr.map(|h| h.1);
                    let mut closing_off = closing_hdr.and_then(|h| h.0);
                    if closing_off.is_none()
                        && pnl.require_unique_candidate
                        && rec.uid >= pl.allocated_uid_minimum
                    {
                        closing_off = unordered_staff_boundary(
                            db,
                            rec.pindex,
                            ro + pl.decode_extent,
                            win_end,
                            rec.uid,
                            pl.allocated_uid_minimum,
                        );
                    }

                    let person_win_end = closing_off.unwrap_or(win_end);
                    let person = decode_person_block(
                        db,
                        ro + pnl.window_start_offset,
                        person_win_end,
                        pnl,
                        first_pool,
                        surname_pool,
                        common_pool,
                        hg_idx_keys,
                        hg_idx_vals,
                        clock_year,
                        clock_month,
                        clock_day,
                    )?;

                    let contract = decode_contract_info(
                        db,
                        ro,
                        win_end,
                        rec.is_last,
                        rec.pindex,
                        club_uid_opt,
                        stored_tid == MISSING_U32,
                        closing_hdr.and_then(|h| h.0),
                        clock_ymd,
                        ctl,
                        team_ids,
                        team_club_uids,
                    );

                    // Build 54-byte attr_vec (clamped 0..=20)
                    let mut attr54 = [0u8; ATTR_STRIDE];
                    for (dst_i, &src_i) in pl.attr_49_src.iter().enumerate() {
                        attr54[dst_i] = scale_lut[raw_attr[src_i as usize] as usize].min(20);
                    }
                    let pers_arr = person.as_ref().map(|p| p.personality);
                    if let Some(p) = pers_arr {
                        attr54[49] = p[3].min(20); // pressure
                        attr54[50] = p[4].min(20); // professionalism
                        attr54[51] = p[5].min(20); // sportsmanship
                    }
                    attr54[52] = left_foot.min(20);
                    attr54[53] = right_foot.min(20);
                    let is_dense = u8::from(!attr54.contains(&0));

                    let det_s = scale_lut[raw_attr[pl.dev_attr_src[0] as usize] as usize];
                    let wr_s = scale_lut[raw_attr[pl.dev_attr_src[1] as usize] as usize];
                    let nf_s = scale_lut[raw_attr[pl.dev_attr_src[2] as usize] as usize];
                    let inj_s = scale_lut[raw_attr[pl.dev_attr_src[3] as usize] as usize];
                    let cons_s = scale_lut[raw_attr[pl.dev_attr_src[4] as usize] as usize];
                    let imp_s = scale_lut[raw_attr[pl.dev_attr_src[5] as usize] as usize];
                    let vers_s = scale_lut[raw_attr[pl.dev_attr_src[6] as usize] as usize];
                    let dirt_s = scale_lut[raw_attr[pl.dev_attr_src[7] as usize] as usize];

                    let (pers_known, prof, amb, pres, loyalty, adapt, sport, temper, controv) =
                        match pers_arr {
                            Some(p) => (1u8, p[4], p[1], p[3], p[2], p[0], p[5], p[6], p[7]),
                            None => (0u8, 10u8, 10u8, 10u8, 10u8, 10u8, 10u8, 10u8, 10u8),
                        };

                    let (birth_ymd, age_i, nation_id, has_traits, trait_bits) =
                        match &person {
                            Some(p) => (p.birth_ymd, p.age, p.nation_id, 1u8, p.trait_bits),
                            None => (0u32, -1i32, MISSING_U32, 0u8, 0u64),
                        };

                    // Display name matching PersonBlockDecoder
                    let mut name_buf = String::new();
                    if let Some(p) = &person {
                        if let Some(cm) = p.common {
                            name_buf.push_str(cm);
                        } else if let (Some(fn_), Some(ln_)) = (p.first, p.last) {
                            name_buf.push_str(fn_);
                            name_buf.push(' ');
                            name_buf.push_str(ln_);
                        } else if let Some(fn_) = p.first {
                            name_buf.push_str(fn_);
                        } else if let Some(ln_) = p.last {
                            name_buf.push_str(ln_);
                        } else if let Some(leg) = p.legal {
                            name_buf.push_str(leg);
                        }
                    }

                    let pa_val = if pa_raw < 0 { -1i32 } else { pa_raw as i32 };
                    let pc_raw = if pa_raw < 0 { pa_raw as i32 } else { -32768i32 };
                    let dev14: [i16; 14] = [
                        ca.min(65535) as i16,
                        pa_val.clamp(-1, 32767) as i16,
                        pc_raw.clamp(-32768, 32767) as i16,
                        age_i as i16,
                        pers_known as i16,
                        prof as i16,
                        amb as i16,
                        pres as i16,
                        det_s as i16,
                        wr_s as i16,
                        nf_s as i16,
                        inj_s as i16,
                        cons_s as i16,
                        imp_s as i16,
                    ];

                    let (name_off, name_len) = push_str(&mut out_vars, &name_buf);
                    let (rc_info_off, rc_info_len) = push_str(&mut out_vars, &contract.rc_info);
                    let (sec_nat_off, sec_nat_cnt) = match &person {
                        Some(p) => push_u32_slice(&mut out_vars, &p.second_nations),
                        None => (0, 0),
                    };
                    let (hg_nat_off, hg_nat_cnt) = match &person {
                        Some(p) => push_u32_slice(&mut out_vars, &p.hg_nations),
                        None => (0, 0),
                    };
                    let (hg_club_off, hg_club_cnt) = match &person {
                        Some(p) => push_i32_slice(&mut out_vars, &p.hg_clubs),
                        None => (0, 0),
                    };

                    let loan_parent = if contract.loan_parent_uid.is_some() {
                        contract.loan_parent_uid.unwrap()
                    } else if contract.on_loan && contract.has_contract {
                        contract.club_uid.unwrap_or(MISSING_U32)
                    } else {
                        MISSING_U32
                    };

                    out_rows.push(OutPlayerRow {
                        trait_bits,
                        rc_num: contract.rc_num,
                        export_id: unique_id.unwrap_or(rec.uid),
                        save_uid: rec.uid,
                        pindex: rec.pindex,
                        club_uid: club_uid_opt.unwrap_or(MISSING_U32),
                        loan_parent_club_uid: loan_parent,
                        value_num: val_num,
                        wage_wk: if contract.has_contract { contract.wage } else { 0 },
                        birth_ymd,
                        contract_end_ymd: if contract.has_contract { contract.end_ymd } else { 0 },
                        ca,
                        pa: pa_val,
                        pc_raw,
                        nation_id,
                        rep_current: cur_rep,
                        rep_home: home_rep,
                        rep_world: world_rep,
                        name_off,
                        name_len,
                        rc_info_off,
                        rc_info_len,
                        sec_nat_off,
                        hg_nat_off,
                        hg_club_off,
                        age: age_i,
                        sec_nat_cnt,
                        hg_nat_cnt,
                        hg_club_cnt,
                        height_cm,
                        squad_status_raw: contract.squad_status,
                        rep_bucket,
                        left_foot: left_foot as u16,
                        right_foot: right_foot as u16,
                        on_loan: u8::from(contract.on_loan),
                        pers_known,
                        has_traits,
                        prof,
                        amb,
                        pres,
                        det: det_s,
                        work_rate: wr_s,
                        nat_fit: nf_s,
                        inj: inj_s,
                        cons: cons_s,
                        imp_m: imp_s,
                        loyalty,
                        adaptability: adapt,
                        sportsmanship: sport,
                        temperament: temper,
                        controversy: controv,
                        versatility: vers_s,
                        dirtiness: dirt_s,
                        _pad: [0; 5],
                    });

                    out_attrs.extend_from_slice(&attr54);
                    out_poss.extend_from_slice(&pos14);
                    for dv in dev14 {
                        out_devs.extend_from_slice(&dv.to_le_bytes());
                    }
                    out_ages.push(u8::from(age_i >= 0));
                    out_denses.push(is_dense);
                }
                Ok(ChunkOut {
                    rows: out_rows,
                    vars: out_vars,
                    attrs: out_attrs,
                    poss: out_poss,
                    devs: out_devs,
                    ages: out_ages,
                    denses: out_denses,
                })
            })
            .collect()
    });

    let Ok(chunks) = chunks_res else {
        return None;
    };

    let total_vars: usize = chunks.iter().map(|c| c.vars.len()).sum();
    let mut rows = Vec::with_capacity(total);
    let mut var_buf = Vec::with_capacity(total_vars);
    let mut attr_buf = Vec::with_capacity(total * ATTR_STRIDE);
    let mut pos_buf = Vec::with_capacity(total * POS_STRIDE);
    let mut dev_buf = Vec::with_capacity(total * DEV_BYTES_STRIDE);
    let mut age_buf = Vec::with_capacity(total);
    let mut dense_buf = Vec::with_capacity(total);

    for ch in chunks {
        let base_off = var_buf.len() as u32;
        var_buf.extend_from_slice(&ch.vars);
        for mut r in ch.rows {
            if r.name_len > 0 {
                r.name_off += base_off;
            }
            if r.rc_info_len > 0 {
                r.rc_info_off += base_off;
            }
            if r.sec_nat_cnt > 0 {
                r.sec_nat_off += base_off;
            }
            if r.hg_nat_cnt > 0 {
                r.hg_nat_off += base_off;
            }
            if r.hg_club_cnt > 0 {
                r.hg_club_off += base_off;
            }
            rows.push(r);
        }
        attr_buf.extend_from_slice(&ch.attrs);
        pos_buf.extend_from_slice(&ch.poss);
        dev_buf.extend_from_slice(&ch.devs);
        age_buf.extend_from_slice(&ch.ages);
        dense_buf.extend_from_slice(&ch.denses);
    }

    Some(DecodedSaveResult {
        count: rows.len(),
        rows,
        var_buf,
        attr_buf,
        pos_buf,
        dev_buf,
        age_buf,
        dense_buf,
    })
}

#[no_mangle]
pub unsafe extern "C" fn fm_save_result_buf(
    handle: *const DecodedSaveResult,
    kind: u32,
    out_ptr: *mut *const u8,
    out_len: *mut usize,
) -> usize {
    if handle.is_null() || out_ptr.is_null() || out_len.is_null() {
        return 0;
    }
    let r = &*handle;
    match kind {
        0 => {
            *out_ptr = r.rows.as_ptr().cast();
            *out_len = r.rows.len() * std::mem::size_of::<OutPlayerRow>();
        }
        1 => {
            *out_ptr = r.var_buf.as_ptr();
            *out_len = r.var_buf.len();
        }
        2 => {
            *out_ptr = r.attr_buf.as_ptr();
            *out_len = r.attr_buf.len();
        }
        3 => {
            *out_ptr = r.pos_buf.as_ptr();
            *out_len = r.pos_buf.len();
        }
        4 => {
            *out_ptr = r.dev_buf.as_ptr();
            *out_len = r.dev_buf.len();
        }
        5 => {
            *out_ptr = r.age_buf.as_ptr();
            *out_len = r.age_buf.len();
        }
        6 => {
            *out_ptr = r.dense_buf.as_ptr();
            *out_len = r.dense_buf.len();
        }
        _ => {
            *out_ptr = std::ptr::null();
            *out_len = 0;
        }
    }
    r.count
}

#[no_mangle]
pub unsafe extern "C" fn fm_free_save_result(handle: *mut DecodedSaveResult) {
    if !handle.is_null() {
        drop(Box::from_raw(handle));
    }
}

// -----------------------------------------------------------------------------
// Stage 4: Dynamic Season-Stats Decoder (matching readers/season_stats.py 100%)
// -----------------------------------------------------------------------------
struct SeasonLayoutSpec {
    section_schema: u16,
    line_marker: Vec<u8>,
    line_bytes: usize,
    header_bytes: usize,
    block_bytes: usize,
    footer_bytes: usize,
    own_slots: usize,
    other_team_slots: usize,
    other_team_lead_bytes: usize,
    max_other_teams: usize,
    max_rating_items: usize,
    rating_item_bytes: usize,
    max_form_entries: usize,
    form_entry_bytes: usize,
    require_unique_keys: bool,
    slot_kinds: Vec<u8>, // 0=intl, 1=league, 2=cup, 3=cont, 4=overall, 255=other
    starts_off: usize,
    starts_w: u8,
    subs_off: usize,
    subs_w: u8,
    goals_off: usize,
    goals_w: u8,
    assists_off: usize,
    assists_w: u8,
    rating_sum_off: usize,
    rating_sum_w: u8,
    rated_apps_off: usize,
    rated_apps_w: u8,
    rating_scale: u32,
}

impl SeasonLayoutSpec {
    fn parse(blob: &[u8]) -> Option<Self> {
        let mut w = Wire::new(blob);
        if w.u32()? != SEASON_LAYOUT_WIRE_VERSION {
            return None;
        }
        let section_schema = w.u16()?;
        let line_marker = w.bytes_u16()?;
        let line_bytes = w.u16()? as usize;
        let header_bytes = w.u16()? as usize;
        let block_bytes = w.u16()? as usize;
        let footer_bytes = w.u16()? as usize;
        let own_slots = w.u16()? as usize;
        let other_team_slots = w.u16()? as usize;
        let other_team_lead_bytes = w.u16()? as usize;
        let max_other_teams = w.u16()? as usize;
        let max_rating_items = w.u16()? as usize;
        let rating_item_bytes = w.u16()? as usize;
        let max_form_entries = w.u16()? as usize;
        let form_entry_bytes = w.u16()? as usize;
        let require_unique_keys = w.u8()? != 0;
        let slot_kinds = w.bytes_u16()?;
        let starts_off = w.u16()? as usize;
        let starts_w = w.u8()?;
        let subs_off = w.u16()? as usize;
        let subs_w = w.u8()?;
        let goals_off = w.u16()? as usize;
        let goals_w = w.u8()?;
        let assists_off = w.u16()? as usize;
        let assists_w = w.u8()?;
        let rating_sum_off = w.u16()? as usize;
        let rating_sum_w = w.u8()?;
        let rated_apps_off = w.u16()? as usize;
        let rated_apps_w = w.u8()?;
        let rating_scale = w.u32()?;
        if rating_scale == 0 || slot_kinds.len() < own_slots.max(other_team_slots) {
            return None;
        }
        Some(Self {
            section_schema,
            line_marker,
            line_bytes,
            header_bytes,
            block_bytes,
            footer_bytes,
            own_slots,
            other_team_slots,
            other_team_lead_bytes,
            max_other_teams,
            max_rating_items,
            rating_item_bytes,
            max_form_entries,
            form_entry_bytes,
            require_unique_keys,
            slot_kinds,
            starts_off,
            starts_w,
            subs_off,
            subs_w,
            goals_off,
            goals_w,
            assists_off,
            assists_w,
            rating_sum_off,
            rating_sum_w,
            rated_apps_off,
            rated_apps_w,
            rating_scale,
        })
    }
}

fn read_stat_slots(
    body: &[u8],
    pos: &mut usize,
    count: usize,
    sl: &SeasonLayoutSpec,
    entry: &mut OutSeasonEntry,
    has_overall: &mut bool,
    overall_avg: &mut Option<f64>,
) -> Option<()> {
    for slot in 0..count {
        let at = *pos;
        if at >= body.len() {
            return None;
        }
        if body[at] == 0 {
            *pos += 1;
            continue;
        }
        if !body[at..].starts_with(&sl.line_marker) || at + sl.line_bytes > body.len() {
            return None;
        }
        let line = &body[at..at + sl.line_bytes];
        *pos += sl.line_bytes;

        let starts = read_unsigned(line, sl.starts_off, sl.starts_w as usize)?;
        let subs = read_unsigned(line, sl.subs_off, sl.subs_w as usize)?;
        let goals = read_unsigned(line, sl.goals_off, sl.goals_w as usize)?;
        let assists = read_unsigned(line, sl.assists_off, sl.assists_w as usize)?;
        let apps_cnt = starts + subs;
        let kind = sl.slot_kinds[slot];
        if kind == 0 {
            entry.caps += apps_cnt;
        } else if kind == 4 {
            entry.apps += apps_cnt;
            entry.goals += goals;
            entry.assists += assists;
            let rated = read_unsigned(line, sl.rated_apps_off, sl.rated_apps_w as usize)?;
            if rated != 0 {
                let rsum = read_unsigned(line, sl.rating_sum_off, sl.rating_sum_w as usize)?;
                *overall_avg = Some((rsum as f64) / ((rated as f64) * (sl.rating_scale as f64)));
            }
            *has_overall = true;
        } else if !*has_overall && (1..=3).contains(&kind) {
            entry.apps += apps_cnt;
            entry.goals += goals;
            entry.assists += assists;
        }
    }
    Some(())
}

#[no_mangle]
pub unsafe extern "C" fn fm_decode_season_stats(
    body_ptr: *const u8,
    body_len: usize,
    layout_ptr: *const u8,
    layout_len: usize,
    out_ptr: *mut OutSeasonEntry,
    out_cap: usize,
) -> i64 {
    if body_ptr.is_null() || layout_ptr.is_null() {
        return -1;
    }
    let body = slice::from_raw_parts(body_ptr, body_len);
    let Some(sl) = SeasonLayoutSpec::parse(slice::from_raw_parts(layout_ptr, layout_len)) else {
        return -2;
    };
    let mut header = [0u8; 8];
    header[..6].copy_from_slice(b"\x03\x01tad.");
    header[6..8].copy_from_slice(&sl.section_schema.to_le_bytes());
    if !body.starts_with(&header) {
        return -2;
    }

    let mut pos = 8usize;
    let end = body.len();
    let mut keys_seen: HashSet<u32> = HashSet::new();
    let mut results: Vec<OutSeasonEntry> = Vec::new();
    let mut agg: HashMap<u32, (OutSeasonEntry, bool, Option<f64>)> = HashMap::new();

    while pos < end {
        let marker = body[pos];
        if marker == 0 {
            break;
        }
        if marker != 1 || pos + 5 + sl.header_bytes > end {
            return -2;
        }
        let Some(key) = r_u32(body, pos + 1) else {
            return -2;
        };
        if sl.require_unique_keys && !keys_seen.insert(key) {
            return -2;
        }
        let is_dup_key = !sl.require_unique_keys && !keys_seen.insert(key);
        pos += 5 + sl.header_bytes;

        let mut dummy = OutSeasonEntry {
            key,
            ..Default::default()
        };
        let mut dummy_ov = false;
        let mut dummy_avg: Option<f64> = None;

        if read_stat_slots(
            body,
            &mut pos,
            sl.own_slots,
            &sl,
            &mut dummy,
            &mut dummy_ov,
            &mut dummy_avg,
        )
        .is_none()
        {
            return -2;
        }
        pos += sl.block_bytes;
        let Some(other_teams) = r_u32(body, pos) else {
            return -2;
        };
        let ot = other_teams as usize;
        if ot > sl.max_other_teams {
            return -2;
        }
        pos += 4;
        for _ in 0..ot {
            let team_at = pos + sl.other_team_lead_bytes;
            if team_at + 4 > end {
                return -2;
            }
            pos = team_at + 4;
            if read_stat_slots(
                body,
                &mut pos,
                sl.other_team_slots,
                &sl,
                &mut dummy,
                &mut dummy_ov,
                &mut dummy_avg,
            )
            .is_none()
            {
                return -2;
            }
        }
        let Some(items) = r_u32(body, pos) else {
            return -2;
        };
        if (items as usize) > sl.max_rating_items {
            return -2;
        }
        pos += 4 + (items as usize) * sl.rating_item_bytes;
        if pos >= end {
            return -2;
        }
        let form = body[pos] as usize;
        if form > sl.max_form_entries {
            return -2;
        }
        pos += 1 + form * sl.form_entry_bytes;

        if !is_dup_key {
            let e = agg.entry(key).or_insert((
                OutSeasonEntry {
                    key,
                    ..Default::default()
                },
                false,
                None,
            ));
            // Merge own+other slots cleanly in order
            let mut cur_e = dummy;
            cur_e.key = key;
            if let Some(a) = dummy_avg {
                e.0.avg_rating = a;
                e.0.has_avg = 1;
            }
            e.0.caps += cur_e.caps;
            e.0.apps += cur_e.apps;
            e.0.goals += cur_e.goals;
            e.0.assists += cur_e.assists;
        }
    }

    if pos + 1 + sl.footer_bytes != end {
        return -2;
    }

    results.extend(agg.into_values().map(|v| v.0));
    let count = results.len();
    if !out_ptr.is_null() && out_cap >= count {
        let out_slice = slice::from_raw_parts_mut(out_ptr, count);
        out_slice.copy_from_slice(&results);
    }
    count as i64
}

fn decode_season_frames_blob(
    frames_blob: &[u8],
    sl_blob: &[u8],
) -> Option<HashMap<u32, OutSeasonEntry>> {
    if frames_blob.is_empty() {
        return Some(HashMap::new());
    }
    let sl = SeasonLayoutSpec::parse(sl_blob)?;
    let n_frames = r_u32(frames_blob, 0)? as usize;
    let mut pos = 4usize;
    let mut valid_map: Option<HashMap<u32, OutSeasonEntry>> = None;

    for _ in 0..n_frames {
        let flen = r_u32(frames_blob, pos)? as usize;
        pos += 4;
        let body = frames_blob.get(pos..pos + flen)?;
        pos += flen;

        let mut header = [0u8; 8];
        header[..6].copy_from_slice(b"\x03\x01tad.");
        header[6..8].copy_from_slice(&sl.section_schema.to_le_bytes());
        if !body.starts_with(&header) {
            continue;
        }
        let mut cur = 8usize;
        let end = body.len();
        let mut keys_seen: HashSet<u32> = HashSet::new();
        let mut agg: HashMap<u32, (OutSeasonEntry, bool, Option<f64>)> = HashMap::new();
        let mut frame_ok = true;

        while cur < end {
            let marker = body[cur];
            if marker == 0 {
                break;
            }
            if marker != 1 || cur + 5 + sl.header_bytes > end {
                frame_ok = false;
                break;
            }
            let Some(key) = r_u32(body, cur + 1) else {
                frame_ok = false;
                break;
            };
            let is_dup = !keys_seen.insert(key);
            if is_dup && sl.require_unique_keys {
                frame_ok = false;
                break;
            }
            cur += 5 + sl.header_bytes;

            let mut dummy = OutSeasonEntry {
                key,
                ..Default::default()
            };
            let mut dummy_ov = false;
            let mut dummy_avg: Option<f64> = None;
            if read_stat_slots(
                body,
                &mut cur,
                sl.own_slots,
                &sl,
                &mut dummy,
                &mut dummy_ov,
                &mut dummy_avg,
            )
            .is_none()
            {
                frame_ok = false;
                break;
            }
            cur += sl.block_bytes;
            let Some(other_teams) = r_u32(body, cur) else {
                frame_ok = false;
                break;
            };
            let ot = other_teams as usize;
            if ot > sl.max_other_teams {
                frame_ok = false;
                break;
            }
            cur += 4;
            for _ in 0..ot {
                let team_at = cur + sl.other_team_lead_bytes;
                if team_at + 4 > end {
                    frame_ok = false;
                    break;
                }
                cur = team_at + 4;
                if read_stat_slots(
                    body,
                    &mut cur,
                    sl.other_team_slots,
                    &sl,
                    &mut dummy,
                    &mut dummy_ov,
                    &mut dummy_avg,
                )
                .is_none()
                {
                    frame_ok = false;
                    break;
                }
            }
            if !frame_ok {
                break;
            }
            let Some(items) = r_u32(body, cur) else {
                frame_ok = false;
                break;
            };
            if (items as usize) > sl.max_rating_items {
                frame_ok = false;
                break;
            }
            cur += 4 + (items as usize) * sl.rating_item_bytes;
            if cur >= end {
                frame_ok = false;
                break;
            }
            let form = body[cur] as usize;
            if form > sl.max_form_entries {
                frame_ok = false;
                break;
            }
            cur += 1 + form * sl.form_entry_bytes;

            if !is_dup && key > 0 {
                let pindex = key - 1;
                let e = agg.entry(pindex).or_insert((
                    OutSeasonEntry {
                        key,
                        ..Default::default()
                    },
                    false,
                    None,
                ));
                if let Some(a) = dummy_avg {
                    e.0.avg_rating = a;
                    e.0.has_avg = 1;
                }
                e.0.caps += dummy.caps;
                e.0.apps += dummy.apps;
                e.0.goals += dummy.goals;
                e.0.assists += dummy.assists;
            }
        }
        if !frame_ok || cur + 1 + sl.footer_bytes != end {
            continue;
        }
        if valid_map.is_some() {
            return None; // ambiguous multiple season frames
        }
        let mut out_m = HashMap::with_capacity(agg.len());
        for (pidx, (entry, _, _)) in agg {
            out_m.insert(pidx, entry);
        }
        valid_map = Some(out_m);
    }
    valid_map
}

/// All-in-one concurrent multi-core save importer:
/// 1) Runs Rust clubs + AVX2/NEON player scan + season stats concurrently via rayon::join.
/// 2) Decodes all players/persons/contracts in parallel.
/// 3) Evaluates Dev% + Positions + Best/Pure IP/OOP summaries directly on Rust SoA buffers.
/// 4) Writes all 80 SQLite columns + meta + 12 indexes directly via dynamic sqlite3 symbols.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn fm_import_save_to_sqlite(
    db_ptr: *const u8,
    db_len: usize,
    name_pools_end: usize,
    first_ptr: *const u64,
    first_len: usize,
    surname_ptr: *const u64,
    surname_len: usize,
    common_ptr: *const u64,
    common_len: usize,
    clock_year: u32,
    clock_month: u8,
    clock_day: u8,
    save_layout_ptr: *const u8,
    save_layout_len: usize,
    club_layout_ptr: *const u8,
    club_layout_len: usize,
    season_frames_ptr: *const u8,
    season_frames_len: usize,
    season_layout_ptr: *const u8,
    season_layout_len: usize,
    min_pos_rating: u8,
    dev_blob_ptr: *const u8,
    dev_blob_len: usize,
    sum_blob_ptr: *const u8,
    sum_blob_len: usize,
    extras_ptr: *const u8,
    extras_len: usize,
    sqlite_path_ptr: *const u8,
    sqlite_path_len: usize,
    sqlite_hint_ptr: *const u8,
    sqlite_hint_len: usize,
    managed_db_id_hint: u32,
    managed_uid_override: u32,
    out_managed_uid: *mut i64,
    out_managed_nation_id: *mut i64,
    out_managed_name_ptr: *mut u8,
    out_managed_name_cap: usize,
    out_managed_name_len: *mut usize,
) -> i64 {
    if db_ptr.is_null()
        || db_len == 0
        || save_layout_ptr.is_null()
        || club_layout_ptr.is_null()
        || dev_blob_ptr.is_null()
        || sum_blob_ptr.is_null()
        || extras_ptr.is_null()
        || sqlite_path_ptr.is_null()
    {
        return -1;
    }

    let db = slice::from_raw_parts(db_ptr, db_len);
    let Some(save_spec) = FullLayoutSpec::parse(slice::from_raw_parts(save_layout_ptr, save_layout_len)) else {
        return -21;
    };
    let Some(club_spec) = crate::club_decode::ClubLayoutsSpec::parse(
        slice::from_raw_parts(club_layout_ptr, club_layout_len),
    ) else {
        return -22;
    };
    let Some(extras) = crate::sqlite_writer::WriteExtras::parse(
        slice::from_raw_parts(extras_ptr, extras_len),
    ) else {
        return -23;
    };
    let Ok(db_path_str) = std::str::from_utf8(slice::from_raw_parts(sqlite_path_ptr, sqlite_path_len)) else {
        return -1;
    };
    let sqlite_hint = if sqlite_hint_ptr.is_null() || sqlite_hint_len == 0 {
        None
    } else {
        std::str::from_utf8(slice::from_raw_parts(sqlite_hint_ptr, sqlite_hint_len)).ok()
    };

    let first_pool = if first_len == 0 || first_ptr.is_null() { &[] } else { slice::from_raw_parts(first_ptr, first_len) };
    let surname_pool = if surname_len == 0 || surname_ptr.is_null() { &[] } else { slice::from_raw_parts(surname_ptr, surname_len) };
    let common_pool = if common_len == 0 || common_ptr.is_null() { &[] } else { slice::from_raw_parts(common_ptr, common_len) };
    let season_frames = if season_frames_len == 0 || season_frames_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(season_frames_ptr, season_frames_len)
    };
    let season_layout = if season_layout_len == 0 || season_layout_ptr.is_null() {
        &[]
    } else {
        slice::from_raw_parts(season_layout_ptr, season_layout_len)
    };
    let dev_blob = slice::from_raw_parts(dev_blob_ptr, dev_blob_len);
    let sum_blob = slice::from_raw_parts(sum_blob_ptr, sum_blob_len);

    // Stage 1: Run Clubs + AVX2/NEON Player Scan + Season Stats CONCURRENTLY across all cores!
    let ((clubs_opt, recs_opt), stats_opt) = with_worker_pool(|| {
        rayon::join(
            || {
                rayon::join(
                    || crate::club_decode::decode_clubs(db, &club_spec),
                    || scan_player_records(db, name_pools_end, &save_spec.player),
                )
            },
            || decode_season_frames_blob(season_frames, season_layout),
        )
    });

    let Some(clubs) = clubs_opt else { return -24; };
    let Some(records) = recs_opt else { return -25; };
    let Some(stats_map) = stats_opt else { return -26; };

    // Build sorted team_id -> club_uid (affiliate-aware) and club_index -> club_uid lookup arrays
    let mut team_pairs: Vec<(u32, u32)> = clubs
        .team_to_club
        .iter()
        .map(|(&tid, &(storing_cuid, _))| {
            let eff_cuid = clubs
                .affiliate_team_to_club
                .get(&tid)
                .map(|&(ctrl_uid, _)| ctrl_uid)
                .unwrap_or(storing_cuid);
            (tid, eff_cuid)
        })
        .collect();
    team_pairs.sort_unstable_by_key(|&(tid, _)| tid);
    let team_ids: Vec<u32> = team_pairs.iter().map(|&(k, _)| k).collect();
    let team_club_uids: Vec<u32> = team_pairs.iter().map(|&(_, v)| v).collect();

    let mut hg_pairs = clubs.uid_by_club_index.clone();
    hg_pairs.sort_unstable_by_key(|&(k, _)| k);
    let hg_idx_keys: Vec<u32> = hg_pairs.iter().map(|&(k, _)| k).collect();
    let hg_idx_vals: Vec<u32> = hg_pairs.iter().map(|&(_, v)| v).collect();

    // Stage 2: Parallel player/person/contract decoding
    let Some(decoded) = decode_players_from_records(
        db,
        &save_spec,
        &records,
        first_pool,
        surname_pool,
        common_pool,
        clock_year,
        clock_month,
        clock_day,
        &team_ids,
        &team_club_uids,
        &hg_idx_keys,
        &hg_idx_vals,
    ) else {
        return -27;
    };

    // Stage 3: Parallel Dev% + Positions + Best/Pure IP/OOP evaluation directly on SoA buffers
    let Some((dev_out, pos_out, sum_out)) = crate::eval_all_groups_rust(
        &decoded.attr_buf,
        &decoded.pos_buf,
        &decoded.dev_buf,
        &decoded.age_buf,
        &decoded.dense_buf,
        decoded.count,
        min_pos_rating,
        dev_blob,
        sum_blob,
    ) else {
        return -28;
    };

    // Resolve managed club metadata from hint
    let managed_uid_opt: Option<u32> = if managed_uid_override != MISSING_U32 {
        Some(managed_uid_override)
    } else if managed_db_id_hint != MISSING_U32 {
        clubs.uid_by_unique_id.get(&managed_db_id_hint).copied()
    } else {
        None
    };
    let (managed_name, managed_nation_opt) = match managed_uid_opt.and_then(|u| clubs.clubs_by_uid.get(&u)) {
        Some(ce) => (ce.name.as_str(), ce.nation_id),
        None => ("", None),
    };

    // Stage 4: Write all 80 columns + meta + 12 indexes directly into SQLite
    let wrote = crate::sqlite_writer::write_save_db_direct(
        db_path_str,
        sqlite_hint,
        &decoded.rows,
        &decoded.var_buf,
        &decoded.attr_buf,
        &decoded.pos_buf,
        &decoded.dev_buf,
        &dev_out,
        &pos_out,
        &sum_out,
        &clubs,
        &stats_map,
        &extras,
        managed_uid_opt,
        managed_name,
        managed_nation_opt,
    );
    if !wrote {
        return -10;
    }

    if !out_managed_uid.is_null() {
        *out_managed_uid = managed_uid_opt.map(|u| u as i64).unwrap_or(-1);
    }
    if !out_managed_nation_id.is_null() {
        *out_managed_nation_id = managed_nation_opt.map(|n| n as i64).unwrap_or(-1);
    }
    if !out_managed_name_ptr.is_null() && !out_managed_name_len.is_null() {
        let nb = managed_name.as_bytes();
        let copy_n = nb.len().min(out_managed_name_cap);
        std::ptr::copy_nonoverlapping(nb.as_ptr(), out_managed_name_ptr, copy_n);
        *out_managed_name_len = copy_n;
    }

    decoded.count as i64
}

