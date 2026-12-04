// Dynamic-layout multi-core FM club, team-list, affiliate, and club-status (reputation) decoder.
// Driven 100% by packed layout blobs from fmsave._layouts (ClubRecordLayout, ClubTableLayout,
// TeamListLayout, ClubStatusLayout) — zero hardcoded FM builds or offsets.

use std::collections::{HashMap, HashSet};

use rayon::prelude::*;

use crate::simd_scan::{build_finder, find_subslice};
use crate::with_worker_pool;

const MISSING_U32: u32 = 0xFFFF_FFFF;

#[inline(always)]
fn r_u16(b: &[u8], off: usize) -> Option<u16> {
    let s = b.get(off..off + 2)?;
    Some(u16::from_le_bytes([s[0], s[1]]))
}

#[inline(always)]
fn r_u32(b: &[u8], off: usize) -> Option<u32> {
    let s = b.get(off..off + 4)?;
    Some(u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
}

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
        let v = r_u16(self.buf, self.pos)?;
        self.pos += 2;
        Some(v)
    }
    fn u32(&mut self) -> Option<u32> {
        let v = r_u32(self.buf, self.pos)?;
        self.pos += 4;
        Some(v)
    }
    fn i32(&mut self) -> Option<i32> {
        Some(self.u32()? as i32)
    }
    fn bytes_u16(&mut self) -> Option<Vec<u8>> {
        let n = self.u16()? as usize;
        let s = self.buf.get(self.pos..self.pos + n)?;
        self.pos += n;
        Some(s.to_vec())
    }
}

#[derive(Clone, Copy)]
struct RecordStepSpec {
    count_bytes: u8,
    lead_bytes: usize,
    tail_bytes: usize,
}

struct ClubRecordLayoutSpec {
    anchor: Vec<u8>,
    anchor_offset: isize,
    club_index_offset: isize,
    uid_offset: isize,
    uid_copy_offset: isize,
    zero_byte_offset: isize,
    nation_offset: isize,
    fa_nation_offset: isize,
    nation_copy_offset: isize,
    city_offset: isize,
    long_name_offset: isize,
    nation_lo: u32,
    nation_hi: u32,
    max_name_bytes: usize,
    stop_gap_bytes: usize,
}

struct ClubTableLayoutSpec {
    header_bytes: usize,
    count_lo: u32,
    count_hi: u32,
    ordinary_variant: u8,
    extended_variant: u8,
    extended_prefix_bytes: usize,
    prefix_bytes: usize,
    max_name_bytes: usize,
    after_names: Vec<RecordStepSpec>,
    base_finance_tag: u8,
    full_finance_tag: u8,
    empty_finance_tag: u8,
    base_finance_bytes: usize,
    full_finance: Vec<RecordStepSpec>,
    after_finance: Vec<RecordStepSpec>,
    max_entries: usize,
}

struct TeamListLayoutSpec {
    null_date_triple: Vec<u8>,
    float_anchor: Vec<u8>,
    float_anchor_offset: isize,
    min_float_anchor_rec_off: usize,
    counts_offset: isize,
    first_entry_bytes: usize,
    first_entry_lead_byte: u8,
    second_entry_bytes: usize,
    second_entry_lead_byte: u8,
    filler_bytes: usize,
    gender_offset_from_team_count: isize,
    team_count_lo: u8,
    team_count_hi: u8,
    team_id_lo: u32,
    team_id_hi: u32,
    aff_count_lo: u8,
    aff_count_hi: u8,
}

struct ClubStatusLayoutSpec {
    ordinal_offset: isize,
    ordinal_limit: u32,
    kind_offset: isize,
    normal_kind: u8,
    stub_kind: u8,
    reputation_offset: isize,
    rep_lo: u16,
    rep_hi: u16,
    search_window_bytes: usize,
    max_leading_misses: usize,
}

pub struct ClubLayoutsSpec {
    full_save_min_bytes: usize,
    records: ClubRecordLayoutSpec,
    table: ClubTableLayoutSpec,
    fallback_table: Option<ClubTableLayoutSpec>,
    team_lists: TeamListLayoutSpec,
    statuses: ClubStatusLayoutSpec,
}

fn read_steps(w: &mut Wire<'_>) -> Option<Vec<RecordStepSpec>> {
    let n = w.u16()? as usize;
    let mut out = Vec::with_capacity(n);
    for _ in 0..n {
        let count_bytes = w.u8()?;
        let lead_bytes = w.u16()? as usize;
        let tail_bytes = w.u16()? as usize;
        out.push(RecordStepSpec {
            count_bytes,
            lead_bytes,
            tail_bytes,
        });
    }
    Some(out)
}

fn read_table_layout(w: &mut Wire<'_>) -> Option<ClubTableLayoutSpec> {
    let header_bytes = w.u16()? as usize;
    let count_lo = w.u32()?;
    let count_hi = w.u32()?;
    let ordinary_variant = w.u8()?;
    let extended_variant = w.u8()?;
    let extended_prefix_bytes = w.u16()? as usize;
    let prefix_bytes = w.u16()? as usize;
    let max_name_bytes = w.u32()? as usize;
    let after_names = read_steps(w)?;
    let base_finance_tag = w.u8()?;
    let full_finance_tag = w.u8()?;
    let empty_finance_tag = w.u8()?;
    let base_finance_bytes = w.u32()? as usize;
    let full_finance = read_steps(w)?;
    let after_finance = read_steps(w)?;
    let max_entries = w.u32()? as usize;
    Some(ClubTableLayoutSpec {
        header_bytes,
        count_lo,
        count_hi,
        ordinary_variant,
        extended_variant,
        extended_prefix_bytes,
        prefix_bytes,
        max_name_bytes,
        after_names,
        base_finance_tag,
        full_finance_tag,
        empty_finance_tag,
        base_finance_bytes,
        full_finance,
        after_finance,
        max_entries,
    })
}

impl ClubLayoutsSpec {
    pub fn parse(blob: &[u8]) -> Option<Self> {
        let mut w = Wire::new(blob);
        if w.u32()? != 0x464D_4342 {
            // 'FMCB'
            return None;
        }
        if w.u16()? != 1 {
            return None;
        }
        let full_save_min_bytes = w.u32()? as usize;

        // ClubRecordLayout
        let anchor = w.bytes_u16()?;
        let anchor_offset = w.i32()? as isize;
        let club_index_offset = w.i32()? as isize;
        let uid_offset = w.i32()? as isize;
        let uid_copy_offset = w.i32()? as isize;
        let zero_byte_offset = w.i32()? as isize;
        let nation_offset = w.i32()? as isize;
        let fa_nation_offset = w.i32()? as isize;
        let nation_copy_offset = w.i32()? as isize;
        let city_offset = w.i32()? as isize;
        let long_name_offset = w.i32()? as isize;
        let nation_lo = w.u32()?;
        let nation_hi = w.u32()?;
        let max_name_bytes = w.u32()? as usize;
        let stop_gap_bytes = w.u32()? as usize;

        let table = read_table_layout(&mut w)?;
        let has_fb = w.u8()? != 0;
        let fallback_table = if has_fb {
            Some(read_table_layout(&mut w)?)
        } else {
            None
        };

        // TeamListLayout
        let null_date_triple = w.bytes_u16()?;
        let float_anchor = w.bytes_u16()?;
        let float_anchor_offset = w.i32()? as isize;
        let min_float_anchor_rec_off = w.u32()? as usize;
        let counts_offset = w.i32()? as isize;
        let first_entry_bytes = w.u16()? as usize;
        let first_entry_lead_byte = w.u8()?;
        let second_entry_bytes = w.u16()? as usize;
        let second_entry_lead_byte = w.u8()?;
        let filler_bytes = w.u16()? as usize;
        let gender_offset_from_team_count = w.i32()? as isize;
        let team_count_lo = w.u8()?;
        let team_count_hi = w.u8()?;
        let team_id_lo = w.u32()?;
        let team_id_hi = w.u32()?;
        let aff_count_lo = w.u8()?;
        let aff_count_hi = w.u8()?;

        // ClubStatusLayout
        let ordinal_offset = w.i32()? as isize;
        let ordinal_limit = w.u32()?;
        let kind_offset = w.i32()? as isize;
        let normal_kind = w.u8()?;
        let stub_kind = w.u8()?;
        let reputation_offset = w.i32()? as isize;
        let rep_lo = w.u16()?;
        let rep_hi = w.u16()?;
        let search_window_bytes = w.u32()? as usize;
        let max_leading_misses = w.u32()? as usize;

        Some(Self {
            full_save_min_bytes,
            records: ClubRecordLayoutSpec {
                anchor,
                anchor_offset,
                club_index_offset,
                uid_offset,
                uid_copy_offset,
                zero_byte_offset,
                nation_offset,
                fa_nation_offset,
                nation_copy_offset,
                city_offset,
                long_name_offset,
                nation_lo,
                nation_hi,
                max_name_bytes,
                stop_gap_bytes,
            },
            table,
            fallback_table,
            team_lists: TeamListLayoutSpec {
                null_date_triple,
                float_anchor,
                float_anchor_offset,
                min_float_anchor_rec_off,
                counts_offset,
                first_entry_bytes,
                first_entry_lead_byte,
                second_entry_bytes,
                second_entry_lead_byte,
                filler_bytes,
                gender_offset_from_team_count,
                team_count_lo,
                team_count_hi,
                team_id_lo,
                team_id_hi,
                aff_count_lo,
                aff_count_hi,
            },
            statuses: ClubStatusLayoutSpec {
                ordinal_offset,
                ordinal_limit,
                kind_offset,
                normal_kind,
                stub_kind,
                reputation_offset,
                rep_lo,
                rep_hi,
                search_window_bytes,
                max_leading_misses,
            },
        })
    }
}

pub struct ClubEntry {
    pub name: String,
    pub name_l: String,
    pub nation_id: Option<u32>,
    pub reputation: Option<u16>,
    /// -1 = unknown, 0 = men, 1 = women
    pub gender: i8,
}

pub struct DecodedClubs {
    pub clubs_by_uid: HashMap<u32, ClubEntry>,
    pub uid_by_unique_id: HashMap<u32, u32>,
    pub uid_by_club_index: Vec<(u32, u32)>,
    pub team_to_club: HashMap<u32, (u32, u32)>,
    pub affiliate_team_to_club: HashMap<u32, (u32, u32)>,
}

#[derive(Clone, Copy)]
struct TableRow {
    body_start: usize,
    footer_start: usize,
    unique_id: u32,
    team_counts_start: usize,
}

#[derive(Clone)]
struct RawClubRec {
    record_start: usize,
    club_index: u32,
    uid: u32,
    nation_id: Option<u32>,
    fa_nation_missing: bool,
    add_nation_missing: bool,
    name: String,
    closing_header_at: Option<usize>,
    team_counts_start: Option<usize>,
}

struct RawTeamList {
    present: bool,
    team_ids: Vec<u32>,
    affiliate_team_ids: Vec<u32>,
    gender: Option<u8>,
}

fn walk_steps(data: &[u8], mut pos: usize, steps: &[RecordStepSpec], max_entries: usize) -> Option<usize> {
    let n = data.len();
    for s in steps {
        let count: usize = match s.count_bytes {
            0 => 1,
            1 => {
                if pos + 1 > n {
                    return None;
                }
                let c = data[pos] as usize;
                pos += 1;
                if c > max_entries {
                    return None;
                }
                c
            }
            2 => {
                let c = r_u16(data, pos)? as usize;
                pos += 2;
                if c > max_entries {
                    return None;
                }
                c
            }
            4 => {
                let c = r_u32(data, pos)? as usize;
                pos += 4;
                if c > max_entries {
                    return None;
                }
                c
            }
            _ => return None,
        };
        let stride = s.lead_bytes.checked_add(s.tail_bytes)?;
        let advance = count.checked_mul(stride)?;
        pos = pos.checked_add(advance)?;
        if pos > n {
            return None;
        }
    }
    Some(pos)
}

fn walk_one_club_row(data: &[u8], body: usize, layout: &ClubTableLayoutSpec) -> Option<TableRow> {
    let n = data.len();
    if body >= n {
        return None;
    }
    let kind = data[body];
    if kind != layout.ordinary_variant && kind != layout.extended_variant {
        return None;
    }
    let mut cursor = body + 1 + layout.prefix_bytes;
    if kind == layout.extended_variant {
        cursor += layout.extended_prefix_bytes;
    }
    for _ in 0..2 {
        let length = r_u32(data, cursor)? as usize;
        if length > layout.max_name_bytes {
            return None;
        }
        cursor = cursor.checked_add(4 + length)?;
        if cursor > n {
            return None;
        }
    }
    cursor = walk_steps(data, cursor, &layout.after_names, layout.max_entries)?;
    if cursor >= n {
        return None;
    }
    let finance = data[cursor];
    cursor += 1;
    if finance == layout.base_finance_tag {
        cursor = cursor.checked_add(layout.base_finance_bytes)?;
    } else if finance == layout.full_finance_tag {
        cursor = walk_steps(data, cursor, &layout.full_finance, layout.max_entries)?;
    } else if finance != layout.empty_finance_tag {
        return None;
    }
    if cursor > n {
        return None;
    }
    let team_counts_start = cursor;
    cursor = walk_steps(data, cursor, &layout.after_finance, layout.max_entries)?;
    if cursor + 12 > n {
        return None;
    }
    let uid = r_u32(data, cursor + 4)?;
    Some(TableRow {
        body_start: body,
        footer_start: cursor,
        unique_id: uid,
        team_counts_start,
    })
}

fn walk_club_table(data: &[u8], header: usize, layout: &ClubTableLayoutSpec) -> Option<Vec<TableRow>> {
    let n = data.len();
    if header + layout.header_bytes > n {
        return None;
    }
    let count = r_u32(data, header)?;
    if count < layout.count_lo || count > layout.count_hi {
        return None;
    }
    if data[header + 4] != 0 || (count as usize) > n / 12 {
        return None;
    }
    let mut cursor = header + layout.header_bytes;
    let mut rows = Vec::with_capacity(count as usize);
    let mut seen = HashSet::with_capacity(count as usize);
    for ordinal in 0..count {
        let row = walk_one_club_row(data, cursor, layout)?;
        let stored = r_u32(data, row.footer_start)?;
        let uid = r_u32(data, row.footer_start + 4)?;
        if stored != ordinal || uid == 0 || uid == MISSING_U32 || !seen.insert(uid) {
            return None;
        }
        rows.push(row);
        cursor = row.footer_start + 12;
    }
    Some(rows)
}

fn read_club_names(
    data: &[u8],
    record_start: isize,
    layout: &ClubRecordLayoutSpec,
    limit: usize,
) -> Option<String> {
    let long_len_at = record_start + layout.long_name_offset;
    if long_len_at < 0 {
        return None;
    }
    let long_len_u = long_len_at as usize;
    if long_len_u + 4 > limit {
        return None;
    }
    let long_len = r_u32(data, long_len_u)? as usize;
    if long_len < 1 || long_len > layout.max_name_bytes {
        return None;
    }
    let long_start = long_len_u + 4;
    let short_len_at = long_start + long_len;
    if short_len_at + 4 > limit {
        return None;
    }
    let short_len = r_u32(data, short_len_at)? as usize;
    if short_len < 1 || short_len > layout.max_name_bytes {
        return None;
    }
    let short_start = short_len_at + 4;
    let short_end = short_start + short_len;
    if short_end > limit {
        return None;
    }
    let name_s = std::str::from_utf8(&data[long_start..short_len_at]).ok()?;
    let _short_s = std::str::from_utf8(&data[short_start..short_end]).ok()?;
    Some(name_s.to_owned())
}

fn accepted_club_record(
    data: &[u8],
    record_start: isize,
    layout: &ClubRecordLayoutSpec,
    limit: usize,
    identity: Option<(u32, u32)>,
    allow_missing_nations: bool,
) -> Option<RawClubRec> {
    let min_off = layout
        .club_index_offset
        .min(layout.uid_offset)
        .min(layout.uid_copy_offset)
        .min(layout.nation_offset)
        .min(layout.fa_nation_offset)
        .min(layout.nation_copy_offset)
        .min(layout.city_offset)
        .min(layout.long_name_offset);
    if record_start + min_off < 0 {
        return None;
    }
    let max_off = layout
        .club_index_offset
        .max(layout.uid_offset)
        .max(layout.uid_copy_offset)
        .max(layout.nation_offset)
        .max(layout.fa_nation_offset)
        .max(layout.nation_copy_offset)
        .max(layout.city_offset)
        .max(layout.long_name_offset);
    if (record_start + max_off) as usize + 4 > limit {
        return None;
    }

    let stored_nat = r_u32(data, (record_start + layout.nation_offset) as usize)?;
    let main_missing = allow_missing_nations && stored_nat == MISSING_U32;
    if !main_missing && !(layout.nation_lo <= stored_nat && stored_nat <= layout.nation_hi) {
        return None;
    }
    let add_nat = r_u32(data, (record_start + layout.nation_copy_offset) as usize)?;
    let add_missing = allow_missing_nations && add_nat == MISSING_U32;
    if !add_missing && !(layout.nation_lo <= add_nat && add_nat <= layout.nation_hi) {
        return None;
    }
    let fa_nat = r_u32(data, (record_start + layout.fa_nation_offset) as usize)?;
    let fa_missing = allow_missing_nations && fa_nat == MISSING_U32;
    if !fa_missing && !(layout.nation_lo <= fa_nat && fa_nat <= layout.nation_hi) {
        return None;
    }

    let (club_index, uid) = if identity.is_none() || main_missing {
        let stored_uid = r_u32(data, (record_start + layout.uid_offset) as usize)?;
        let stored_uid_copy = r_u32(data, (record_start + layout.uid_copy_offset) as usize)?;
        if stored_uid_copy != stored_uid {
            return None;
        }
        match identity {
            Some(id) => id,
            None => {
                let stored_idx = r_u32(data, (record_start + layout.club_index_offset) as usize)?;
                (stored_idx.wrapping_add(1), stored_uid.wrapping_add(1))
            }
        }
    } else {
        identity.unwrap()
    };

    let name = read_club_names(data, record_start, layout, limit)?;
    Some(RawClubRec {
        record_start: record_start.max(0) as usize,
        club_index,
        uid,
        nation_id: if main_missing { None } else { Some(stored_nat) },
        fa_nation_missing: fa_missing,
        add_nation_missing: add_missing,
        name,
        closing_header_at: None,
        team_counts_start: None,
    })
}

fn scan_club_records(data: &[u8], layout: &ClubRecordLayoutSpec) -> (Vec<RawClubRec>, usize) {
    let n = data.len();
    let finder = build_finder(&layout.anchor);
    let anchor_off = layout.anchor_offset;
    let zero_off = layout.zero_byte_offset;
    let stop_gap = layout.stop_gap_bytes;

    let mut records: Vec<RawClubRec> = Vec::new();
    let mut last_accepted_start = 0usize;
    let start_pos = anchor_off.max(0) as usize;
    let mut pos = start_pos;
    while pos < n {
        let Some(rel) = finder.find(&data[pos..]) else {
            break;
        };
        let hit = pos + rel;
        let rec_start = (hit as isize) - anchor_off;
        if rec_start >= 0 {
            let rs = rec_start as usize;
            if !records.is_empty() && rs.saturating_sub(last_accepted_start) >= stop_gap {
                break;
            }
            let z_at = rec_start + zero_off;
            if z_at >= 0 && (z_at as usize) < n && data[z_at as usize] == 0 {
                if let Some(rec) = accepted_club_record(data, rec_start, layout, n, None, false) {
                    last_accepted_start = rs;
                    records.push(rec);
                }
            }
        }
        pos = hit + 1;
    }
    if records.is_empty() {
        return (records, n);
    }
    let scan_end = last_accepted_start.saturating_add(stop_gap).min(n);
    (records, scan_end)
}

fn parse_affiliate_ids(
    data: &[u8],
    count_offset: usize,
    record_end: usize,
    layout: &TeamListLayoutSpec,
) -> Vec<u32> {
    if count_offset >= record_end {
        return Vec::new();
    }
    let aff_cnt = data[count_offset];
    if aff_cnt == 0 || aff_cnt < layout.aff_count_lo || aff_cnt > layout.aff_count_hi {
        return Vec::new();
    }
    let ids_start = count_offset + 1;
    let byte_len = (aff_cnt as usize) * 4;
    if ids_start + byte_len > record_end {
        return Vec::new();
    }
    let mut out = Vec::with_capacity(aff_cnt as usize);
    for k in 0..aff_cnt as usize {
        let tid = r_u32(data, ids_start + k * 4).unwrap_or(0);
        if tid < layout.team_id_lo || tid > layout.team_id_hi {
            return Vec::new();
        }
        out.push(tid);
    }
    out
}

fn parse_team_list(
    data: &[u8],
    team_list_start: isize,
    record_end: usize,
    layout: &TeamListLayoutSpec,
) -> Option<RawTeamList> {
    let c0 = team_list_start + layout.counts_offset;
    if c0 < 0 {
        return None;
    }
    let mut cursor = c0 as usize;
    for &(entry_bytes, lead_byte) in &[
        (layout.first_entry_bytes, layout.first_entry_lead_byte),
        (layout.second_entry_bytes, layout.second_entry_lead_byte),
    ] {
        if cursor >= record_end {
            return None;
        }
        let entries_start = cursor + 1;
        let cnt = data[cursor] as usize;
        let entries_end = entries_start.checked_add(cnt.checked_mul(entry_bytes)?)?;
        if entries_end > record_end {
            return None;
        }
        let mut p = entries_start;
        while p < entries_end {
            if data[p] != lead_byte {
                return None;
            }
            p += entry_bytes;
        }
        cursor = entries_end;
    }
    let team_count_at = cursor + layout.filler_bytes;
    if team_count_at >= record_end {
        return None;
    }
    let team_count = data[team_count_at];
    if team_count < layout.team_count_lo || team_count > layout.team_count_hi {
        return None;
    }
    let team_ids_start = team_count_at + 1;
    let byte_len = (team_count as usize) * 4;
    if team_ids_start + byte_len > record_end {
        return None;
    }
    let mut team_ids = Vec::with_capacity(team_count as usize);
    for k in 0..team_count as usize {
        let tid = r_u32(data, team_ids_start + k * 4)?;
        if tid < layout.team_id_lo || tid > layout.team_id_hi {
            return None;
        }
        team_ids.push(tid);
    }
    let aff_off = team_ids_start + byte_len;
    let gender_at = (team_count_at as isize) + layout.gender_offset_from_team_count;
    let gender = if gender_at >= team_list_start && gender_at >= 0 && (gender_at as usize) < record_end {
        Some(data[gender_at as usize])
    } else {
        None
    };
    let affiliate_team_ids = parse_affiliate_ids(data, aff_off, record_end, layout);
    Some(RawTeamList {
        present: true,
        team_ids,
        affiliate_team_ids,
        gender,
    })
}

fn read_team_list(
    data: &[u8],
    record_start: usize,
    record_end: usize,
    layout: &TeamListLayoutSpec,
    counts_start: Option<usize>,
) -> RawTeamList {
    if let Some(cs) = counts_start {
        return parse_team_list(data, (cs as isize) - layout.counts_offset, record_end, layout)
            .unwrap_or(RawTeamList {
                present: false,
                team_ids: Vec::new(),
                affiliate_team_ids: Vec::new(),
                gender: None,
            });
    }
    if let Some(hit) = find_subslice(data, record_start, record_end, &layout.null_date_triple) {
        if let Some(tl) = parse_team_list(data, hit as isize, record_end, layout) {
            return tl;
        }
    }
    let mut pos = record_start.saturating_add(layout.min_float_anchor_rec_off);
    while let Some(hit) = find_subslice(data, pos, record_end, &layout.float_anchor) {
        if let Some(tl) = parse_team_list(data, (hit as isize) - layout.float_anchor_offset, record_end, layout) {
            return tl;
        }
        pos = hit + 1;
    }
    RawTeamList {
        present: false,
        team_ids: Vec::new(),
        affiliate_team_ids: Vec::new(),
        gender: None,
    }
}

fn find_counted_club_tables(
    data: &[u8],
    records: &[RawClubRec],
    rec_lay: &ClubRecordLayoutSpec,
    tab_lay: &ClubTableLayoutSpec,
) -> (bool, Vec<Vec<TableRow>>) {
    let n = data.len();
    let prefix_end = if let Some(first) = records.first() {
        ((first.record_start as isize) + rec_lay.anchor_offset + rec_lay.anchor.len() as isize)
            .clamp(0, n as isize) as usize
    } else {
        n
    };
    let anchor_dist = rec_lay.anchor_offset - rec_lay.zero_byte_offset;
    let mut headers = HashSet::new();
    let finder = build_finder(&rec_lay.anchor);
    let mut pos = 0usize;
    while pos < prefix_end {
        let Some(rel) = finder.find(&data[pos..prefix_end]) else {
            break;
        };
        let hit = pos + rel;
        for &extra in &[0usize, tab_lay.extended_prefix_bytes] {
            let body_i = (hit as isize) - anchor_dist - (extra as isize);
            let head_i = body_i - (tab_lay.header_bytes as isize);
            if head_i < 0 || body_i < 0 {
                continue;
            }
            let head = head_i as usize;
            let body = body_i as usize;
            if head + 5 > n || body >= n || data[head + 4] != 0 {
                continue;
            }
            let variant = if extra > 0 {
                tab_lay.extended_variant
            } else {
                tab_lay.ordinary_variant
            };
            if data[body] != variant {
                continue;
            }
            let Some(row) = walk_one_club_row(data, body, tab_lay) else {
                continue;
            };
            let count = r_u32(data, head).unwrap_or(0);
            let plausible = count >= tab_lay.count_lo && count <= tab_lay.count_hi;
            let closes_first = records
                .first()
                .map(|r| row.footer_start == r.record_start)
                .unwrap_or(false);
            if (plausible || closes_first) && row.unique_id != 0 && row.unique_id != MISSING_U32 {
                headers.insert(head);
            }
        }
        pos = hit + 1;
    }

    let mut sorted_headers: Vec<usize> = headers.into_iter().collect();
    sorted_headers.sort_unstable();
    let has_header = !sorted_headers.is_empty();
    let mut tables = Vec::new();
    for head in sorted_headers {
        let Some(rows) = walk_club_table(data, head, tab_lay) else {
            continue;
        };
        let Some(first_row) = rows.first() else {
            continue;
        };
        let Some(last_row) = rows.last() else {
            continue;
        };
        let table_end = last_row.footer_start + 12;
        let encloses_all = records.iter().all(|rec| {
            let z = (rec.record_start as isize) + rec_lay.zero_byte_offset;
            z >= 0 && (z as usize) >= first_row.body_start && (z as usize) < table_end
        });
        if encloses_all {
            tables.push(rows);
        }
    }
    (has_header, tables)
}

fn bind_club_table(
    data: &[u8],
    records: Vec<RawClubRec>,
    layouts: &ClubLayoutsSpec,
) -> Option<Vec<RawClubRec>> {
    let rec_lay = &layouts.records;
    let mut tab_lay = &layouts.table;
    let (mut has_header, mut tables) = find_counted_club_tables(data, &records, rec_lay, tab_lay);
    if tables.is_empty() {
        if let Some(fb) = layouts.fallback_table.as_ref() {
            let (fb_hdr, fb_tabs) = find_counted_club_tables(data, &records, rec_lay, fb);
            has_header = has_header || fb_hdr;
            tables = fb_tabs;
            tab_lay = fb;
        }
    }
    if !has_header && tables.is_empty() {
        if data.len() >= layouts.full_save_min_bytes {
            return None;
        }
        return Some(records);
    }
    if tables.len() != 1 {
        return None;
    }
    let rows = &tables[0];
    let mut bounded = Vec::with_capacity(rows.len());
    for (ordinal, row) in rows.iter().enumerate() {
        let extra = if data[row.body_start] == tab_lay.extended_variant {
            tab_lay.extended_prefix_bytes
        } else {
            0
        };
        let start_i = (row.body_start as isize) + (extra as isize) - rec_lay.zero_byte_offset;
        if ordinal > 0 && extra > 0 {
            continue;
        }
        if ordinal > 0 {
            let a_off = start_i + rec_lay.anchor_offset;
            if a_off < 0
                || (a_off as usize) + rec_lay.anchor.len() > data.len()
                || &data[a_off as usize..(a_off as usize) + rec_lay.anchor.len()] != rec_lay.anchor.as_slice()
            {
                continue;
            }
        }
        let uid = if ordinal == 0 {
            0u32
        } else {
            rows[ordinal - 1].unique_id.wrapping_add(1)
        };
        let mut rec_opt = accepted_club_record(
            data,
            start_i,
            rec_lay,
            row.footer_start,
            Some((ordinal as u32, uid)),
            ordinal != 0,
        );
        if let Some(ref rec) = rec_opt {
            if rec.nation_id.is_none() || rec.fa_nation_missing || rec.add_nation_missing {
                let tl = read_team_list(
                    data,
                    start_i.max(0) as usize,
                    row.footer_start,
                    &layouts.team_lists,
                    Some(row.team_counts_start),
                );
                if (rec.nation_id.is_none() && tl.team_ids.is_empty()) || !tl.present {
                    rec_opt = None;
                }
            }
        }
        let Some(mut rec) = rec_opt else {
            if ordinal == 0 {
                return None;
            }
            continue;
        };
        rec.record_start = if ordinal == 0 {
            row.body_start
        } else {
            start_i.max(0) as usize
        };
        rec.closing_header_at = Some(row.footer_start);
        rec.team_counts_start = Some(row.team_counts_start);
        bounded.push(rec);
    }
    Some(bounded)
}

fn read_statuses(
    data: &[u8],
    records: &[RawClubRec],
    index_order: &[usize],
    layout: &ClubStatusLayoutSpec,
) -> Vec<Option<u16>> {
    let n = data.len();
    let window_span = layout.search_window_bytes + 8;
    let mut reps: Vec<Option<u16>> = Vec::with_capacity(index_order.len());
    let mut cursor = 0usize;
    let mut prev_ordinal: i64 = -1;
    let mut found_first = false;
    let mut leading_misses = 0usize;

    for &pos_idx in index_order {
        let rec = &records[pos_idx];
        if rec.club_index == 0 {
            reps.push(None);
            continue;
        }
        let stored_uid = rec.uid.wrapping_sub(1);
        let b = stored_uid.to_le_bytes();
        let needle = [b[0], b[1], b[2], b[3], b[0], b[1], b[2], b[3]];
        let search_end = if found_first {
            cursor.saturating_add(window_span).min(n)
        } else {
            n
        };
        let mut rep_val: Option<u16> = None;
        let mut accepted = false;
        let mut s_pos = cursor;
        while let Some(hit) = find_subslice(data, s_pos, search_end, &needle) {
            let ord_at = (hit as isize) + layout.ordinal_offset;
            let kind_at = (hit as isize) + layout.kind_offset;
            if ord_at >= 0
                && (ord_at as usize) + 4 <= n
                && kind_at >= 0
                && (kind_at as usize) < n
            {
                let ord = r_u32(data, ord_at as usize).unwrap_or(0);
                let kind = data[kind_at as usize];
                if (ord as i64) > prev_ordinal
                    && ord < layout.ordinal_limit
                    && (kind == layout.normal_kind || kind == layout.stub_kind)
                {
                    accepted = true;
                    prev_ordinal = ord as i64;
                    cursor = kind_at as usize;
                    if kind == layout.normal_kind {
                        let rep_at = (hit as isize) + layout.reputation_offset;
                        if rep_at >= 0 && (rep_at as usize) + 2 <= n {
                            let stored_rep = r_u16(data, rep_at as usize).unwrap_or(0);
                            if stored_rep >= layout.rep_lo && stored_rep <= layout.rep_hi {
                                rep_val = Some(stored_rep);
                            }
                        }
                    }
                    break;
                }
            }
            s_pos = hit + 1;
        }
        reps.push(rep_val);
        if accepted {
            found_first = true;
        } else if !found_first {
            leading_misses += 1;
            if leading_misses >= layout.max_leading_misses {
                break;
            }
        }
    }
    reps.resize(index_order.len(), None);
    reps
}

pub fn decode_clubs(game_db: &[u8], layouts: &ClubLayoutsSpec) -> Option<DecodedClubs> {
    let (scanned, scan_end) = scan_club_records(game_db, &layouts.records);
    let records = bind_club_table(game_db, scanned, layouts)?;
    if records.is_empty() {
        return None;
    }

    // Reject duplicate club uid / club_index
    let mut seen_uids = HashSet::with_capacity(records.len());
    let mut seen_idxs = HashSet::with_capacity(records.len());
    for r in &records {
        if !seen_uids.insert(r.uid) || !seen_idxs.insert(r.club_index) {
            return None;
        }
    }

    let mut record_ends = Vec::with_capacity(records.len());
    for i in 0..records.len() {
        let next_s = if i + 1 < records.len() {
            records[i + 1].record_start
        } else {
            scan_end
        };
        record_ends.push(records[i].closing_header_at.unwrap_or(next_s));
    }

    // Parallel team-list decoding across all clubs
    let team_lists: Vec<RawTeamList> = with_worker_pool(|| {
        records
            .par_iter()
            .zip(record_ends.par_iter())
            .map(|(rec, &end)| {
                read_team_list(game_db, rec.record_start, end, &layouts.team_lists, rec.team_counts_start)
            })
            .collect()
    });

    // Map own teams to (club_uid, slot)
    let mut team_to_club: HashMap<u32, (u32, u32)> = HashMap::with_capacity(records.len() * 2);
    for (rec, tl) in records.iter().zip(team_lists.iter()) {
        for (slot, &tid) in tl.team_ids.iter().enumerate() {
            if team_to_club.insert(tid, (rec.uid, slot as u32)).is_some() {
                return None;
            }
        }
    }

    // Link affiliate teams (exact fmsave semantics)
    let mut affiliate_team_to_club: HashMap<u32, (u32, u32)> = HashMap::new();
    for (rec, tl) in records.iter().zip(team_lists.iter()) {
        let mut added = 0u32;
        let own_len = tl.team_ids.len() as u32;
        let mut local_seen = Vec::new();
        for &tid in &tl.affiliate_team_ids {
            let Some(&(storing_uid, _)) = team_to_club.get(&tid) else {
                continue;
            };
            if storing_uid == rec.uid
                || affiliate_team_to_club.contains_key(&tid)
                || local_seen.contains(&tid)
            {
                continue;
            }
            local_seen.push(tid);
            affiliate_team_to_club.insert(tid, (rec.uid, own_len + added));
            added += 1;
        }
    }

    // Read club reputations in club_index order
    let mut index_order: Vec<usize> = (0..records.len()).collect();
    index_order.sort_unstable_by_key(|&i| records[i].club_index);
    let reps = read_statuses(game_db, &records, &index_order, &layouts.statuses);

    let mut clubs_by_uid = HashMap::with_capacity(records.len());
    let mut uid_by_unique_id = HashMap::with_capacity(records.len());
    let mut uid_by_club_index = Vec::with_capacity(records.len());
    let rec_lay = &layouts.records;
    let n = game_db.len();
    for (&pos_idx, &rep) in index_order.iter().zip(reps.iter()) {
        let rec = &records[pos_idx];
        uid_by_club_index.push((rec.club_index, rec.uid));
        let tl = &team_lists[pos_idx];
        let gender: i8 = match tl.gender {
            Some(0) => 0,
            Some(1) => 1,
            _ => -1,
        };
        let unique_id = rec.closing_header_at.and_then(|ca| {
            let idx_at = (ca as isize) + rec_lay.club_index_offset;
            let uid_at = (ca as isize) + rec_lay.uid_offset;
            if idx_at >= 0
                && uid_at >= 0
                && (idx_at as usize) + 4 <= n
                && (uid_at as usize) + 4 <= n
                && r_u32(game_db, idx_at as usize) == Some(rec.club_index)
            {
                r_u32(game_db, uid_at as usize)
            } else {
                None
            }
        });
        if let Some(db_id) = unique_id {
            uid_by_unique_id.insert(db_id, rec.uid);
        }
        let name_l = rec.name.to_lowercase();
        clubs_by_uid.insert(
            rec.uid,
            ClubEntry {
                name: rec.name.clone(),
                name_l,
                nation_id: rec.nation_id,
                reputation: rep,
                gender,
            },
        );
    }

    Some(DecodedClubs {
        clubs_by_uid,
        uid_by_unique_id,
        uid_by_club_index,
        team_to_club,
        affiliate_team_to_club,
    })
}
