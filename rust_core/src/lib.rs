// FMPYTHONSCOUT Native Compute Core (Rust 2021 Stable, C-ABI cdylib)
// Architecture: Flat SoA slices + L1 power-of-two masked LUTs + Rayon coarse-chunked disjoint writes
// + owner-bound AtomicU8 cancellation + disposable 256KB-stack worker pool (0 idle threads on release).

use rayon::prelude::*;
use rayon::{ThreadPool, ThreadPoolBuilder};
use std::sync::atomic::{AtomicU8, Ordering};
use std::sync::{Mutex, OnceLock};

mod club_decode;
mod save_decode;
mod simd_scan;
mod sqlite_writer;
pub use save_decode::{
    fm_decode_save_players, fm_decode_season_stats, fm_free_save_result, fm_import_save_to_sqlite,
    fm_save_result_buf,
};

const ATTR_STRIDE: usize = 54;
const POS_STRIDE: usize = 14;
const DEV_I16_STRIDE: usize = 14; // 28 bytes = 14 little-endian i16
const ROLE_NONE: u16 = 65535;
const CHUNK_PLAYERS: usize = 256; // 256 * 8B = 2048B = 32 x 64B cache lines (zero false sharing)
const INLINE_THRESHOLD: usize = 96; // sub-50us tiny slices run inline without thread-wake overhead

const INV_SQRT2: f64 = std::f64::consts::FRAC_1_SQRT_2;
const INV_SQRT2PI: f64 = 0.3989422804014327; // 1.0 / sqrt(2.0 * pi)

extern "C" {
    fn erf(x: f64) -> f64;
}

#[inline(always)]
fn c_erf(x: f64) -> f64 {
    // SAFETY: Pure scalar C99 math function with no pointer/aliasing preconditions.
    unsafe { erf(x) }
}

#[inline(always)]
fn py_round_1(x: f64) -> f64 {
    let p = x * 10.0;
    let mut y = p.round_ties_even();
    if (p - y).abs() == 0.5 {
        let diff = x.mul_add(10.0, -p);
        if diff < 0.0 {
            y = p - 0.5;
        } else if diff > 0.0 {
            y = p + 0.5;
        }
    }
    y / 10.0
}

#[inline(always)]
pub(crate) fn py_round_2(x: f64) -> f64 {
    let p = x * 100.0;
    let mut y = p.round_ties_even();
    if (p - y).abs() == 0.5 {
        let diff = x.mul_add(100.0, -p);
        if diff < 0.0 {
            y = p - 0.5;
        } else if diff > 0.0 {
            y = p + 0.5;
        }
    }
    y / 100.0
}

static POOL_SLOT: OnceLock<Mutex<Option<ThreadPool>>> = OnceLock::new();

pub(crate) fn with_worker_pool<R: Send>(f: impl FnOnce() -> R + Send) -> R {
    if rayon::current_thread_index().is_some() {
        return f();
    }
    let mtx = POOL_SLOT.get_or_init(|| Mutex::new(None));
    let mut guard = match mtx.lock() {
        Ok(g) => g,
        Err(poisoned) => poisoned.into_inner(),
    };
    if guard.is_none() {
        let threads = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or(4)
            .clamp(1, 64);
        if let Ok(tp) = ThreadPoolBuilder::new()
            .num_threads(threads)
            .stack_size(256 * 1024)
            .thread_name(|idx| format!("fm27-rs-{idx}"))
            .build()
        {
            *guard = Some(tp);
        }
    }
    match guard.as_ref() {
        Some(tp) => tp.install(f),
        None => f(),
    }
}

#[no_mangle]
pub extern "C" fn fm_core_version() -> u32 {
    104
}

#[no_mangle]
pub extern "C" fn fm_release_workers() -> i32 {
    if let Some(mtx) = POOL_SLOT.get() {
        if let Ok(mut guard) = mtx.lock() {
            let _ = guard.take(); // Drops Rayon ThreadPool cleanly -> joins & frees all OS threads
            return 1;
        }
    }
    0
}

// -----------------------------------------------------------------------------
// Binary Reader (bounds-checked once at cold parse boundary, zero hot-path cost)
// -----------------------------------------------------------------------------
struct BinCursor<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> BinCursor<'a> {
    #[inline]
    fn new(buf: &'a [u8]) -> Self {
        Self { buf, pos: 0 }
    }

    #[inline]
    fn read_u8(&mut self) -> Option<u8> {
        let v = *self.buf.get(self.pos)?;
        self.pos += 1;
        Some(v)
    }

    #[inline]
    fn read_u16(&mut self) -> Option<u16> {
        let s = self.buf.get(self.pos..self.pos + 2)?;
        self.pos += 2;
        Some(u16::from_le_bytes([s[0], s[1]]))
    }

    #[inline]
    fn read_f64(&mut self) -> Option<f64> {
        let s = self.buf.get(self.pos..self.pos + 8)?;
        self.pos += 8;
        Some(f64::from_le_bytes([
            s[0], s[1], s[2], s[3], s[4], s[5], s[6], s[7],
        ]))
    }

    #[inline]
    fn read_lut32(&mut self) -> Option<[f64; 32]> {
        // Wire format stores 21 f64s (indices 0..=20); slots 21..32 clamp to index 20
        // so `(val & 31) as usize` is 100% bounds-check-free in safe Rust.
        let mut lut = [0.0f64; 32];
        for slot in lut.iter_mut().take(21) {
            *slot = self.read_f64()?;
        }
        let hi = lut[20];
        for slot in lut.iter_mut().skip(21) {
            *slot = hi;
        }
        Some(lut)
    }
}

// -----------------------------------------------------------------------------
// Compiled RolePlan (L1-resident 32-entry power-of-two masked LUTs)
// -----------------------------------------------------------------------------
#[derive(Clone)]
struct AttrLut {
    idx: u8, // masked with & 63 against 64-byte stack buffer
    weight: f64,
    lut: [f64; 32],
}

#[inline(always)]
fn eval_curve_interp20(shape: &[f64; 20], p: f64) -> f64 {
    if p <= 0.0 {
        return shape[0];
    }
    if p >= 1.0 {
        return shape[19];
    }
    let t = p * 19.0;
    let lo = t as usize;
    if lo >= 19 {
        return shape[19];
    }
    let frac = t - (lo as f64);
    shape[lo] + (shape[lo + 1] - shape[lo]) * frac
}

#[inline(always)]
fn max_pos_for_mask(pos_row: Option<&[u8]>, pos_mask: u16) -> u8 {
    let Some(pr) = pos_row else {
        return 0;
    };
    if pos_mask == 0 || pr.len() < POS_STRIDE {
        return 0;
    }
    let mut best: u8 = 0;
    let mut m = pos_mask;
    while m != 0 {
        let bit = m.trailing_zeros() as usize;
        if bit < POS_STRIDE {
            let v = pr[bit];
            if v > best {
                best = v;
            }
        }
        m &= m - 1;
    }
    best.min(20)
}

#[derive(Clone)]
struct SingleOptLut {
    idx: u8,
    weight: f64,
    lut: [f64; 32],
}

#[derive(Clone)]
struct WeakFootLut {
    lf_idx: u8,
    rf_idx: u8,
    weight: f64,
    lut: [f64; 32],
}

#[derive(Clone)]
struct PosFamLut {
    pos_mask: u16,
    weight: f64,
    lut: [f64; 32],
}

#[derive(Clone)]
struct SynergyTerm {
    kind: u8, // 0 = attr_vec[idx], 1 = Weak Foot (min(52,53)), 2 = Pos Familiarity (pos_mask)
    idx: u8,
    pos_mask: u16,
    shape: [f64; 32],
}

#[derive(Clone)]
struct SynergyItem {
    w_syn: f64,
    out_curve: Option<[f64; 20]>,
    terms: Vec<SynergyTerm>,
}

#[derive(Clone)]
struct CompiledPlan {
    denom: f64,
    scale: f64,
    min_cov: f64,
    needs_pos: bool,
    items: Vec<AttrLut>,
    prof: Option<SingleOptLut>,
    sport: Option<SingleOptLut>,
    wf: Option<WeakFootLut>,
    pos_fam: Option<PosFamLut>,
    synergies: Vec<SynergyItem>,
}

impl CompiledPlan {
    fn parse(cur: &mut BinCursor<'_>) -> Option<Self> {
        let denom = cur.read_f64()?;
        let min_cov = cur.read_f64()?;
        let n_items = cur.read_u16()? as usize;
        let mut items = Vec::with_capacity(n_items);
        for _ in 0..n_items {
            let idx = cur.read_u8()?;
            if idx as usize >= ATTR_STRIDE {
                return None;
            }
            let weight = cur.read_f64()?;
            let lut = cur.read_lut32()?;
            items.push(AttrLut {
                idx,
                weight,
                lut,
            });
        }
        let has_prof = cur.read_u8()? != 0;
        let prof = if has_prof {
            let idx = cur.read_u8()?;
            if idx as usize >= ATTR_STRIDE {
                return None;
            }
            Some(SingleOptLut {
                idx,
                weight: cur.read_f64()?,
                lut: cur.read_lut32()?,
            })
        } else {
            None
        };
        let has_sport = cur.read_u8()? != 0;
        let sport = if has_sport {
            let idx = cur.read_u8()?;
            if idx as usize >= ATTR_STRIDE {
                return None;
            }
            Some(SingleOptLut {
                idx,
                weight: cur.read_f64()?,
                lut: cur.read_lut32()?,
            })
        } else {
            None
        };
        let has_wf = cur.read_u8()? != 0;
        let wf = if has_wf {
            let lf_idx = cur.read_u8()?;
            let rf_idx = cur.read_u8()?;
            if lf_idx as usize >= ATTR_STRIDE || rf_idx as usize >= ATTR_STRIDE {
                return None;
            }
            Some(WeakFootLut {
                lf_idx,
                rf_idx,
                weight: cur.read_f64()?,
                lut: cur.read_lut32()?,
            })
        } else {
            None
        };
        let has_pf = cur.read_u8()? != 0;
        let pos_fam = if has_pf {
            let pos_mask = cur.read_u16()?;
            let weight = cur.read_f64()?;
            let lut = cur.read_lut32()?;
            Some(PosFamLut {
                pos_mask,
                weight,
                lut,
            })
        } else {
            None
        };
        let n_syns = cur.read_u16()? as usize;
        let mut synergies = Vec::with_capacity(n_syns);
        let mut needs_pos = pos_fam.is_some();
        for _ in 0..n_syns {
            let w_syn = cur.read_f64()?;
            let has_oc = cur.read_u8()? != 0;
            let n_terms = cur.read_u8()? as usize;
            let out_curve = if has_oc {
                let mut arr = [0.0f64; 20];
                for slot in arr.iter_mut() {
                    *slot = cur.read_f64()?;
                }
                Some(arr)
            } else {
                None
            };
            let mut terms = Vec::with_capacity(n_terms);
            for _ in 0..n_terms {
                let kind = cur.read_u8()?;
                let idx = cur.read_u8()?;
                let pos_mask = cur.read_u16()?;
                if kind == 0 && (idx as usize >= ATTR_STRIDE) {
                    return None;
                }
                if kind == 2 {
                    needs_pos = true;
                }
                let shape = cur.read_lut32()?;
                terms.push(SynergyTerm {
                    kind,
                    idx,
                    pos_mask,
                    shape,
                });
            }
            synergies.push(SynergyItem {
                w_syn,
                out_curve,
                terms,
            });
        }
        let scale = if denom > 0.0 { 100.0 / denom } else { 0.0 };
        Some(Self {
            denom,
            scale,
            min_cov,
            needs_pos,
            items,
            prof,
            sport,
            wf,
            pos_fam,
            synergies,
        })
    }

    #[inline(always)]
    fn eval_dense_8(&self, a8: &[u8; 8 * ATTR_STRIDE], out8: &mut [f64; 8]) {
        if self.denom <= 0.0 {
            *out8 = [-1.0; 8];
            return;
        }
        let mut sums = [0.0f64; 8];
        for item in &self.items {
            let off = (item.idx as usize).min(ATTR_STRIDE - 1);
            let lut = &item.lut;
            for lane in 0..8 {
                let v = (a8[lane * ATTR_STRIDE + off] & 31) as usize;
                sums[lane] += lut[v];
            }
        }
        for syn in &self.synergies {
            for lane in 0..8 {
                let base = lane * ATTR_STRIDE;
                let mut prod = 1.0f64;
                for t in &syn.terms {
                    let v = if t.kind == 0 {
                        (a8[base + (t.idx as usize).min(ATTR_STRIDE - 1)] & 31) as usize
                    } else {
                        let lf = a8[base + 52];
                        let rf = a8[base + 53];
                        (lf.min(rf) & 31) as usize
                    };
                    prod *= t.shape[v];
                }
                if let Some(oc) = &syn.out_curve {
                    prod = eval_curve_interp20(oc, prod);
                }
                if syn.w_syn >= 0.0 {
                    sums[lane] += syn.w_syn * prod;
                } else {
                    sums[lane] += (-syn.w_syn) * (1.0 - prod);
                }
            }
        }
        if let Some(p) = &self.prof {
            let off = (p.idx as usize).min(ATTR_STRIDE - 1);
            for lane in 0..8 {
                let v = (a8[lane * ATTR_STRIDE + off] & 31) as usize;
                sums[lane] += p.lut[v];
            }
        }
        if let Some(s) = &self.sport {
            let off = (s.idx as usize).min(ATTR_STRIDE - 1);
            for lane in 0..8 {
                let v = (a8[lane * ATTR_STRIDE + off] & 31) as usize;
                sums[lane] += s.lut[v];
            }
        }
        if let Some(w) = &self.wf {
            let l_off = (w.lf_idx as usize).min(ATTR_STRIDE - 1);
            let r_off = (w.rf_idx as usize).min(ATTR_STRIDE - 1);
            for lane in 0..8 {
                let lf = a8[lane * ATTR_STRIDE + l_off];
                let rf = a8[lane * ATTR_STRIDE + r_off];
                let mn = (lf.min(rf) & 31) as usize;
                sums[lane] += w.lut[mn];
            }
        }
        let scale = self.scale;
        for lane in 0..8 {
            out8[lane] = (sums[lane] * scale).clamp(0.0, 100.0);
        }
    }

    #[inline(always)]
    fn eval_row64(&self, r64: &[u8; 64], pos_row: Option<&[u8]>, dense: bool) -> f64 {
        if self.denom <= 0.0 {
            return -1.0;
        }
        if dense && !self.needs_pos {
            let mut sum = 0.0f64;
            for item in &self.items {
                let v = (r64[(item.idx & 63) as usize] & 31) as usize;
                sum += item.lut[v];
            }
            for syn in &self.synergies {
                let mut prod = 1.0f64;
                for t in &syn.terms {
                    let v = if t.kind == 0 {
                        (r64[(t.idx & 63) as usize] & 31) as usize
                    } else {
                        let lf = r64[52];
                        let rf = r64[53];
                        (lf.min(rf) & 31) as usize
                    };
                    prod *= t.shape[v];
                }
                if let Some(oc) = &syn.out_curve {
                    prod = eval_curve_interp20(oc, prod);
                }
                if syn.w_syn >= 0.0 {
                    sum += syn.w_syn * prod;
                } else {
                    sum += (-syn.w_syn) * (1.0 - prod);
                }
            }
            if let Some(p) = &self.prof {
                let v = (r64[(p.idx & 63) as usize] & 31) as usize;
                sum += p.lut[v];
            }
            if let Some(s) = &self.sport {
                let v = (r64[(s.idx & 63) as usize] & 31) as usize;
                sum += s.lut[v];
            }
            if let Some(w) = &self.wf {
                let lf = r64[(w.lf_idx & 63) as usize];
                let rf = r64[(w.rf_idx & 63) as usize];
                let mn = (lf.min(rf) & 31) as usize;
                sum += w.lut[mn];
            }
            let val = sum * self.scale;
            return val.clamp(0.0, 100.0);
        }

        let mut absolute = 0.0f64;
        let mut known = 0.0f64;
        for item in &self.items {
            let raw = r64[(item.idx & 63) as usize];
            if raw != 0 {
                absolute += item.lut[(raw & 31) as usize];
                known += item.weight;
            }
        }
        if let Some(pf) = &self.pos_fam {
            let fam = max_pos_for_mask(pos_row, pf.pos_mask);
            if fam != 0 {
                absolute += pf.lut[(fam & 31) as usize];
                known += pf.weight;
            }
        }
        for syn in &self.synergies {
            let mut prod = 1.0f64;
            let mut ok = true;
            for t in &syn.terms {
                let raw = if t.kind == 0 {
                    r64[(t.idx & 63) as usize]
                } else if t.kind == 1 {
                    let lf = r64[52];
                    let rf = r64[53];
                    if lf != 0 && rf != 0 { lf.min(rf) } else { 0 }
                } else {
                    max_pos_for_mask(pos_row, t.pos_mask)
                };
                if raw == 0 {
                    ok = false;
                    break;
                }
                prod *= t.shape[(raw & 31) as usize];
            }
            if ok {
                if let Some(oc) = &syn.out_curve {
                    prod = eval_curve_interp20(oc, prod);
                }
                if syn.w_syn >= 0.0 {
                    absolute += syn.w_syn * prod;
                    known += syn.w_syn;
                } else {
                    let aw = -syn.w_syn;
                    absolute += aw * (1.0 - prod);
                    known += aw;
                }
            }
        }
        if let Some(p) = &self.prof {
            let vp = r64[(p.idx & 63) as usize];
            if vp != 0 {
                absolute += p.lut[(vp & 31) as usize];
                known += p.weight;
            }
        }
        if let Some(s) = &self.sport {
            let vs = r64[(s.idx & 63) as usize];
            if vs != 0 {
                absolute += s.lut[(vs & 31) as usize];
                known += s.weight;
            }
        }
        if let Some(w) = &self.wf {
            let lf = r64[(w.lf_idx & 63) as usize];
            let rf = r64[(w.rf_idx & 63) as usize];
            if lf != 0 && rf != 0 {
                let mn = (lf.min(rf) & 31) as usize;
                absolute += w.lut[mn];
                known += w.weight;
            }
        }
        if known <= 0.0 || known < self.min_cov {
            return -1.0;
        }
        ((absolute / known) * 100.0).clamp(0.0, 100.0)
    }
}

fn parse_plans_blob(blob: &[u8]) -> Option<Vec<CompiledPlan>> {
    let mut cur = BinCursor::new(blob);
    let n_plans = cur.read_u16()? as usize;
    let mut out = Vec::with_capacity(n_plans);
    for _ in 0..n_plans {
        out.push(CompiledPlan::parse(&mut cur)?);
    }
    Some(out)
}

// -----------------------------------------------------------------------------
// Compiled DevKernel (Empirical & Legacy exact parity)
// -----------------------------------------------------------------------------
#[derive(Clone, Copy)]
struct EmpAgeEntry {
    rem_years: f64,
    age_rate: f64,
    early_cap_gt15: f64,
}

struct DevKernel {
    is_emp: bool,
    gap_aware: bool,
    ca_scale: f64,
    prof_lut: [f64; 32],
    amb_lut: [f64; 32],
    det_lut: [f64; 32],
    wr_lut: [f64; 32],
    avail_lut: [f64; 32],
    nf_bonus: f64,
    inj_pen: f64,
    post_peak: f64,
    emp_age_out: [EmpAgeEntry; 65],
    emp_age_gk: [EmpAgeEntry; 65],
    leg_age: [f64; 65],
}

impl DevKernel {
    fn parse(blob: &[u8]) -> Option<Self> {
        let mut cur = BinCursor::new(blob);
        let is_emp = cur.read_u8()? != 0;
        let gap_aware = cur.read_u8()? != 0;
        let ca_scale = cur.read_f64()?;
        let prof_lut = cur.read_lut32()?;
        let amb_lut = cur.read_lut32()?;
        let det_lut = cur.read_lut32()?;
        let wr_lut = cur.read_lut32()?;
        let avail_lut = cur.read_lut32()?;
        let nf_bonus = cur.read_f64()?;
        let inj_pen = cur.read_f64()?;
        let post_peak = cur.read_f64()?;

        let mut emp_age_out = [EmpAgeEntry {
            rem_years: 0.0,
            age_rate: 0.0,
            early_cap_gt15: 1.0,
        }; 65];
        let mut emp_age_gk = [EmpAgeEntry {
            rem_years: 0.0,
            age_rate: 0.0,
            early_cap_gt15: 1.0,
        }; 65];
        let mut leg_age = [0.0f64; 65];

        if is_emp {
            for slot in emp_age_out.iter_mut() {
                slot.rem_years = cur.read_f64()?;
                slot.age_rate = cur.read_f64()?;
                slot.early_cap_gt15 = cur.read_f64()?;
            }
            for slot in emp_age_gk.iter_mut() {
                slot.rem_years = cur.read_f64()?;
                slot.age_rate = cur.read_f64()?;
                slot.early_cap_gt15 = cur.read_f64()?;
            }
        } else {
            for slot in leg_age.iter_mut() {
                *slot = cur.read_f64()?;
            }
        }

        Some(Self {
            is_emp,
            gap_aware,
            ca_scale,
            prof_lut,
            amb_lut,
            det_lut,
            wr_lut,
            avail_lut,
            nf_bonus,
            inj_pen,
            post_peak,
            emp_age_out,
            emp_age_gk,
            leg_age,
        })
    }

    #[inline(always)]
    fn eval(&self, d14: &[i16; 14], is_gk: bool) -> (f64, f64, f64) {
        let ca = d14[0] as i32;
        let pa_raw = d14[1] as i32;
        let age = d14[3] as i32;
        if age < 0 {
            return (-1.0, -1.0, -1.0);
        }
        let prof = d14[5] as i32;
        let amb = d14[6] as i32;
        let det = d14[8] as i32;
        let wr = d14[9] as i32;
        let nf = d14[10] as i32;
        let inj = d14[11] as i32;

        let headroom = if pa_raw >= 0 && pa_raw > ca {
            pa_raw - ca
        } else {
            0
        };
        let ca_f = ca as f64;

        if self.is_emp {
            if headroom <= 0 {
                let pa_f = (if pa_raw >= 0 { pa_raw } else { ca }) as f64;
                return (0.0, 0.0, pa_f);
            }
            let p_i = (prof.clamp(1, 20) as usize) & 31;
            let a_i = (amb.clamp(1, 20) as usize) & 31;
            let d_i = (det.clamp(1, 20) as usize) & 31;
            let nf_i = (nf.clamp(0, 20) as usize) & 31;

            let drive = (self.prof_lut[p_i] + self.amb_lut[a_i] + self.det_lut[d_i]).clamp(0.05, 1.0);
            let availability = self.avail_lut[nf_i];

            let age_idx = age.clamp(0, 64) as usize;
            let tbl = if is_gk {
                &self.emp_age_gk[age_idx]
            } else {
                &self.emp_age_out[age_idx]
            };

            let cap_exp = self.ca_scale * tbl.rem_years * drive * availability;
            let s_term = 0.28 * cap_exp;
            let sigma = (36.0 + s_term * s_term).sqrt();
            let early_cap = if headroom > 15 {
                tbl.early_cap_gt15
            } else {
                1.0
            };
            let z = (cap_exp - (headroom as f64 - 2.5)) / sigma;
            let ga_prob = (0.5 * (1.0 + c_erf(z * INV_SQRT2)) * early_cap * 100.0).clamp(0.0, 99.0);
            let ga_dev_pct = py_round_1(ga_prob);

            let pa_f = (if pa_raw >= 0 { pa_raw } else { ca }) as f64;
            if self.gap_aware {
                let dev_pct = ga_dev_pct;
                let gap_f = headroom as f64;
                let exp_gain = if sigma <= 1e-9 {
                    cap_exp.clamp(0.0, gap_f)
                } else {
                    let a = -cap_exp / sigma;
                    let b = (gap_f - cap_exp) / sigma;
                    let phi_a = (-0.5 * a * a).exp() * INV_SQRT2PI;
                    let phi_b = (-0.5 * b * b).exp() * INV_SQRT2PI;
                    let cdf_a = 0.5 * (1.0 + c_erf(a * INV_SQRT2));
                    let cdf_b = 0.5 * (1.0 + c_erf(b * INV_SQRT2));
                    let eg = cap_exp * (cdf_b - cdf_a) + sigma * (phi_a - phi_b) + gap_f * (1.0 - cdf_b);
                    eg.clamp(0.0, gap_f)
                };
                let proj_ca = py_round_1((ca_f + exp_gain).min(pa_f));
                return (dev_pct, ga_dev_pct, proj_ca);
            }

            let raw_ng = (drive * tbl.age_rate * availability * 100.0).clamp(0.0, 99.0);
            let dev_pct = py_round_1(raw_ng);
            let proj_val = ca_f + (headroom as f64) * (dev_pct * 0.01);
            let proj_ca = py_round_1(proj_val.min(pa_f));
            return (dev_pct, ga_dev_pct, proj_ca);
        }

        // Legacy mode exact parity
        let p_i = (prof.clamp(0, 20) as usize) & 31;
        let a_i = (amb.clamp(0, 20) as usize) & 31;
        let d_i = (det.clamp(0, 20) as usize) & 31;
        let w_i = (wr.clamp(0, 20) as usize) & 31;
        let att = (self.prof_lut[p_i] + self.amb_lut[a_i] + self.det_lut[d_i] + self.wr_lut[w_i])
            .clamp(0.05, 1.0);
        let age_fac = if age <= 64 {
            self.leg_age[age.max(0) as usize]
        } else {
            self.post_peak
        };
        let dur = (1.0 + self.nf_bonus * ((nf as f64 - 10.0) * 0.1)
            - self.inj_pen * ((inj as f64) * 0.05))
            .clamp(0.55, 1.10);

        let (dev_pct, ga_dev_pct) = if headroom <= 0 {
            (0.0, 0.0)
        } else {
            let base = att * dur;
            let ceil = if age_fac > 0.0 {
                (base * age_fac.powf(0.35)).min(1.0)
            } else {
                0.0
            };
            let cap = 90.0 * age_fac * base;
            let ga_raw = if cap > 0.0 {
                let ratio = (ceil * (headroom as f64)) / cap.max(1e-9);
                (ceil / (1.0 + ratio * ratio).sqrt() * 100.0).clamp(0.0, 99.0)
            } else {
                0.0
            };
            let gdp = py_round_1(ga_raw);
            let dp = if self.gap_aware {
                gdp
            } else {
                py_round_1((att * age_fac * dur * 100.0).clamp(0.0, 99.0))
            };
            (dp, gdp)
        };
        let proj_ca = if pa_raw >= 0 {
            let pa_f = pa_raw as f64;
            py_round_1((ca_f + (headroom as f64) * (dev_pct * 0.01)).min(pa_f))
        } else {
            ca_f
        };
        (dev_pct, ga_dev_pct, proj_ca)
    }
}

// -----------------------------------------------------------------------------
// Summary Dispatch Spec (79 roles <= u128 seen_mask, 14 positions)
// -----------------------------------------------------------------------------
struct SummaryDispatch {
    plans: Vec<CompiledPlan>,
    pos_nat_ip: [Vec<(u16, u16)>; 14],
    pos_nat_oop: [Vec<(u16, u16)>; 14],
    gk_pure_ip: Vec<(u16, u16)>,
    gk_pure_oop: Vec<(u16, u16)>,
    out_pure_ip: Vec<(u16, u16)>,
    out_pure_oop: Vec<(u16, u16)>,
}

impl SummaryDispatch {
    fn parse(blob: &[u8]) -> Option<Self> {
        let mut cur = BinCursor::new(blob);
        let n_plans = cur.read_u16()? as usize;
        let mut plans = Vec::with_capacity(n_plans);
        for _ in 0..n_plans {
            plans.push(CompiledPlan::parse(&mut cur)?);
        }
        let read_pairs = |c: &mut BinCursor<'_>| -> Option<Vec<(u16, u16)>> {
            let cnt = c.read_u16()? as usize;
            let mut v = Vec::with_capacity(cnt);
            for _ in 0..cnt {
                v.push((c.read_u16()?, c.read_u16()?));
            }
            Some(v)
        };
        let mut pos_nat_ip: [Vec<(u16, u16)>; 14] = Default::default();
        for slot in pos_nat_ip.iter_mut() {
            *slot = read_pairs(&mut cur)?;
        }
        let mut pos_nat_oop: [Vec<(u16, u16)>; 14] = Default::default();
        for slot in pos_nat_oop.iter_mut() {
            *slot = read_pairs(&mut cur)?;
        }
        let gk_pure_ip = read_pairs(&mut cur)?;
        let gk_pure_oop = read_pairs(&mut cur)?;
        let out_pure_ip = read_pairs(&mut cur)?;
        let out_pure_oop = read_pairs(&mut cur)?;
        Some(Self {
            plans,
            pos_nat_ip,
            pos_nat_oop,
            gk_pure_ip,
            gk_pure_oop,
            out_pure_ip,
            out_pure_oop,
        })
    }
}

// -----------------------------------------------------------------------------
// FFI Entrypoint 1: Batch Role Plan Evaluation across N players
// Return codes: 0 = OK, 1 = CANCELLED, -1 = INVALID_ARGS
// -----------------------------------------------------------------------------
#[inline(always)]
fn eval_plan_slice_scalar_or_auto(
    plan: &CompiledPlan,
    a_slice: &[u8],
    p_slice: Option<&[u8]>,
    d_slice: &[u8],
    out_chunk: &mut [f64],
) {
    let mut r64 = [0u8; 64];
    if !plan.needs_pos {
        let n8 = out_chunk.len() / 8;
        let rem_start = n8 * 8;

        let a_blocks = a_slice[..rem_start * ATTR_STRIDE].chunks_exact(8 * ATTR_STRIDE);
        let d_blocks = d_slice[..rem_start].chunks_exact(8);
        let o_blocks = out_chunk[..rem_start].chunks_exact_mut(8);

        for ((ab, db), ob) in a_blocks.zip(d_blocks).zip(o_blocks) {
            if db.iter().all(|&f| f != 0) {
                if let (Ok(a8), Ok(o8)) = (ab.try_into(), ob.try_into()) {
                    plan.eval_dense_8(a8, o8);
                    continue;
                }
            }
            for ((attr_row, &dflag), dst) in ab.chunks_exact(ATTR_STRIDE).zip(db.iter()).zip(ob.iter_mut()) {
                r64[..ATTR_STRIDE].copy_from_slice(attr_row);
                *dst = plan.eval_row64(&r64, None, dflag != 0);
            }
        }

        for ((attr_row, &dflag), dst) in a_slice[rem_start * ATTR_STRIDE..]
            .chunks_exact(ATTR_STRIDE)
            .zip(d_slice[rem_start..].iter())
            .zip(out_chunk[rem_start..].iter_mut())
        {
            r64[..ATTR_STRIDE].copy_from_slice(attr_row);
            *dst = plan.eval_row64(&r64, None, dflag != 0);
        }
        return;
    }

    for (i, ((attr_row, &dflag), dst)) in a_slice
        .chunks_exact(ATTR_STRIDE)
        .zip(d_slice.iter())
        .zip(out_chunk.iter_mut())
        .enumerate()
    {
        r64[..ATTR_STRIDE].copy_from_slice(attr_row);
        let prow = p_slice.map(|ps| &ps[i * POS_STRIDE..(i + 1) * POS_STRIDE]);
        *dst = plan.eval_row64(&r64, prow, dflag != 0);
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn eval_plan_slice_avx2(
    plan: &CompiledPlan,
    a_slice: &[u8],
    p_slice: Option<&[u8]>,
    d_slice: &[u8],
    out_chunk: &mut [f64],
) {
    eval_plan_slice_scalar_or_auto(plan, a_slice, p_slice, d_slice, out_chunk);
}

#[cfg(target_arch = "x86_64")]
#[inline(always)]
fn has_x86_avx2_fma() -> bool {
    std::arch::is_x86_feature_detected!("avx2") && std::arch::is_x86_feature_detected!("fma")
}

#[inline(always)]
fn eval_plan_slice(
    plan: &CompiledPlan,
    a_slice: &[u8],
    p_slice: Option<&[u8]>,
    d_slice: &[u8],
    out_chunk: &mut [f64],
) {
    #[cfg(target_arch = "x86_64")]
    {
        if has_x86_avx2_fma() {
            // SAFETY: Guarded by runtime CPUID check for both AVX2 and FMA support.
            unsafe { eval_plan_slice_avx2(plan, a_slice, p_slice, d_slice, out_chunk) };
            return;
        }
    }
    eval_plan_slice_scalar_or_auto(plan, a_slice, p_slice, d_slice, out_chunk);
}

fn eval_one_plan(
    plan: &CompiledPlan,
    attr_buf: &[u8],
    pos_buf: Option<&[u8]>,
    dense_buf: &[u8],
    out_scores: &mut [f64],
    cancel: Option<&AtomicU8>,
) -> bool {
    let n = out_scores.len();
    if n < INLINE_THRESHOLD {
        eval_plan_slice(plan, attr_buf, pos_buf, dense_buf, out_scores);
        return true;
    }

    let cancelled = AtomicU8::new(0);
    out_scores
        .par_chunks_mut(CHUNK_PLAYERS)
        .enumerate()
        .for_each(|(chunk_idx, out_chunk)| {
            if let Some(c) = cancel {
                if c.load(Ordering::Relaxed) != 0 {
                    cancelled.store(1, Ordering::Relaxed);
                    return;
                }
            }
            let start = chunk_idx * CHUNK_PLAYERS;
            let len = out_chunk.len();
            let a_slice = &attr_buf[start * ATTR_STRIDE..(start + len) * ATTR_STRIDE];
            let p_slice = pos_buf.map(|pb| &pb[start * POS_STRIDE..(start + len) * POS_STRIDE]);
            let d_slice = &dense_buf[start..start + len];
            eval_plan_slice(plan, a_slice, p_slice, d_slice, out_chunk);
        });

    cancelled.load(Ordering::Relaxed) == 0
}

#[no_mangle]
pub extern "C" fn fm_eval_role_plans(
    attr_ptr: *const u8,
    pos_ptr: *const u8,
    dense_ptr: *const u8,
    n_players: usize,
    plans_blob_ptr: *const u8,
    plans_blob_len: usize,
    out_ptrs: *const *mut f64,
    n_plans: usize,
    cancel_ptr: *const AtomicU8,
) -> i32 {
    if n_players == 0 || n_plans == 0 {
        return 0;
    }
    if attr_ptr.is_null()
        || dense_ptr.is_null()
        || plans_blob_ptr.is_null()
        || out_ptrs.is_null()
    {
        return -1;
    }

    // SAFETY: Validated non-null pointers and caller-guaranteed contiguous SoA lengths at FFI boundary.
    let (attr_buf, pos_buf, dense_buf, plans_blob, ptr_slice, cancel_ref) = unsafe {
        let ab = std::slice::from_raw_parts(attr_ptr, n_players * ATTR_STRIDE);
        let posb = if pos_ptr.is_null() {
            None
        } else {
            Some(std::slice::from_raw_parts(pos_ptr, n_players * POS_STRIDE))
        };
        let db = std::slice::from_raw_parts(dense_ptr, n_players);
        let pb = std::slice::from_raw_parts(plans_blob_ptr, plans_blob_len);
        let ps = std::slice::from_raw_parts(out_ptrs, n_plans);
        let cr = cancel_ptr.as_ref();
        (ab, posb, db, pb, ps, cr)
    };

    let plans = match parse_plans_blob(plans_blob) {
        Some(p) if p.len() == n_plans => p,
        _ => return -1,
    };

    let mut outputs: Vec<&mut [f64]> = Vec::with_capacity(n_plans);
    for &p in ptr_slice {
        if p.is_null() {
            return -1;
        }
        // SAFETY: Each output array('d') is a distinct pre-allocated buffer of length >= n_players.
        outputs.push(unsafe { std::slice::from_raw_parts_mut(p, n_players) });
    }

    if n_players * n_plans < INLINE_THRESHOLD {
        for (plan, out_slice) in plans.iter().zip(outputs.iter_mut()) {
            if !eval_one_plan(plan, attr_buf, pos_buf, dense_buf, out_slice, cancel_ref) {
                return 1;
            }
        }
        return 0;
    }

    with_worker_pool(|| {
        let aborted = AtomicU8::new(0);
        plans
            .par_iter()
            .zip(outputs.into_par_iter())
            .for_each(|(plan, out_slice)| {
                if aborted.load(Ordering::Relaxed) != 0 {
                    return;
                }
                if !eval_one_plan(plan, attr_buf, pos_buf, dense_buf, out_slice, cancel_ref) {
                    aborted.store(1, Ordering::Relaxed);
                }
            });
        if aborted.load(Ordering::Relaxed) != 0 {
            1
        } else {
            0
        }
    })
}

// -----------------------------------------------------------------------------
// FFI Entrypoint 2: Fused Multi-Group Derived Kernel (Dev + Pos + Best/Pure IP/OOP)
// flags bitmask: 1=dev, 2=pos, 4=best_ip, 8=best_oop, 16=pure_ip, 32=pure_oop
// -----------------------------------------------------------------------------
#[inline(always)]
fn eval_group_chunk_impl(
    chunk_start: usize,
    chunk_len: usize,
    n_players: usize,
    attr_buf: &[u8],
    pos_buf: &[u8],
    dev_buf: &[u8],
    age_buf: &[u8],
    dense_buf: &[u8],
    idx_slice: Option<&[u32]>,
    flags: u32,
    min_rating: u8,
    dev_kernel: Option<&DevKernel>,
    summary: Option<&SummaryDispatch>,
    mut out_dev_chunk: Option<&mut [f64]>,
    mut out_pos_chunk: Option<&mut [u16]>,
    mut out_sum_chunk: Option<&mut [u16]>,
) {
    let need_bip = (flags & 4) != 0;
    let need_boop = (flags & 8) != 0;
    let need_pip = (flags & 16) != 0;
    let need_poop = (flags & 32) != 0;

    let mut r64 = [0u8; 64];
    let mut d14 = [0i16; DEV_I16_STRIDE];
    let mut stack_cache = [-2.0f64; 128];

    for k in 0..chunk_len {
        let pi = match idx_slice {
            Some(ix) => ix[chunk_start + k] as usize,
            None => chunk_start + k,
        };
        if pi >= n_players {
            continue;
        }

        let pos_row = &pos_buf[pi * POS_STRIDE..(pi + 1) * POS_STRIDE];
        let mut pos_mask: u16 = 0;
        let gk_r = pos_row[0];
        let mut has_outfield = false;
        if gk_r >= min_rating {
            pos_mask = 1;
        }
        let mut out_max_15 = false;
        for (b_minus_1, &rv) in pos_row[1..POS_STRIDE].iter().enumerate() {
            let b = b_minus_1 + 1;
            if rv >= min_rating {
                pos_mask |= 1u16 << b;
                has_outfield = true;
            }
            if rv >= 15 {
                out_max_15 = true;
            }
        }
        let gk_pos = (pos_mask & 1) != 0 || (pos_mask == 0 && gk_r >= 15);
        let is_pure_gk = gk_pos && !has_outfield;
        let is_gk_dev = (gk_r >= 15) && !out_max_15;

        if let Some(pos_dst) = out_pos_chunk.as_deref_mut() {
            let j2 = k * 2;
            pos_dst[j2] = pos_mask;
            pos_dst[j2 + 1] = u16::from(is_pure_gk);
        }

        if let (Some(dk), Some(dev_dst)) = (dev_kernel, out_dev_chunk.as_deref_mut()) {
            let j3 = k * 3;
            if age_buf[pi] != 0 {
                let db = &dev_buf[pi * 28..(pi + 1) * 28];
                for (pair, slot) in db.chunks_exact(2).zip(d14.iter_mut()) {
                    *slot = i16::from_le_bytes([pair[0], pair[1]]);
                }
                let (dp, gdp, pca) = dk.eval(&d14, is_gk_dev);
                dev_dst[j3] = dp;
                dev_dst[j3 + 1] = gdp;
                dev_dst[j3 + 2] = pca;
            } else {
                dev_dst[j3] = -1.0;
                dev_dst[j3 + 1] = -1.0;
                dev_dst[j3 + 2] = -1.0;
            }
        }

        if let (Some(sum_spec), Some(sum_dst)) = (summary, out_sum_chunk.as_deref_mut()) {
            let a_row = &attr_buf[pi * ATTR_STRIDE..(pi + 1) * ATTR_STRIDE];
            r64[..ATTR_STRIDE].copy_from_slice(a_row);
            let dense = dense_buf[pi] != 0;
            let n_plans = sum_spec.plans.len();

            // Stack-allocated cache for <= 128 plans (79 max in FM27 -> zero heap allocations!)
            let mut heap_cache: Vec<f64>;
            let pcache: &mut [f64] = if n_plans <= 128 {
                let s = &mut stack_cache[..n_plans];
                s.fill(-2.0);
                s
            } else {
                heap_cache = vec![-2.0; n_plans];
                &mut heap_cache
            };

            let mut score_plan = |pidx: usize| -> f64 {
                let cur_v = pcache[pidx];
                if cur_v != -2.0 {
                    return cur_v;
                }
                let raw = sum_spec.plans[pidx].eval_row64(&r64, Some(pos_row), dense);
                let v = if raw >= 0.0 { py_round_2(raw) } else { -1.0 };
                pcache[pidx] = v;
                v
            };

            let j8 = k * 8;

            // 1. Natural Best IP
            if need_bip {
                let mut best_r = ROLE_NONE;
                let mut best_s = -1.0f64;
                if pos_mask != 0 {
                    let mut seen_mask: u128 = 0;
                    for b in 0..14usize {
                        if (pos_mask & (1u16 << b)) != 0 {
                            for &(ridx, pidx) in &sum_spec.pos_nat_ip[b] {
                                let bit = 1u128 << (ridx & 127);
                                if (seen_mask & bit) != 0 {
                                    continue;
                                }
                                seen_mask |= bit;
                                let sc = score_plan(pidx as usize);
                                if sc >= 0.0
                                    && (best_r == ROLE_NONE
                                        || sc > best_s
                                        || (sc == best_s && ridx < best_r))
                                {
                                    best_r = ridx;
                                    best_s = sc;
                                }
                            }
                        }
                    }
                }
                sum_dst[j8] = best_r;
                sum_dst[j8 + 1] = if best_r != ROLE_NONE {
                    (py_round_1(best_s) * 10.0).round_ties_even() as u16
                } else {
                    0
                };
            } else {
                sum_dst[j8] = ROLE_NONE;
                sum_dst[j8 + 1] = 0;
            }

            // 2. Natural Best OOP
            if need_boop {
                let mut best_r = ROLE_NONE;
                let mut best_s = -1.0f64;
                if pos_mask != 0 {
                    let mut seen_mask: u128 = 0;
                    for b in 0..14usize {
                        if (pos_mask & (1u16 << b)) != 0 {
                            for &(ridx, pidx) in &sum_spec.pos_nat_oop[b] {
                                let bit = 1u128 << (ridx & 127);
                                if (seen_mask & bit) != 0 {
                                    continue;
                                }
                                seen_mask |= bit;
                                let sc = score_plan(pidx as usize);
                                if sc >= 0.0
                                    && (best_r == ROLE_NONE
                                        || sc > best_s
                                        || (sc == best_s && ridx < best_r))
                                {
                                    best_r = ridx;
                                    best_s = sc;
                                }
                            }
                        }
                    }
                }
                sum_dst[j8 + 2] = best_r;
                sum_dst[j8 + 3] = if best_r != ROLE_NONE {
                    (py_round_1(best_s) * 10.0).round_ties_even() as u16
                } else {
                    0
                };
            } else {
                sum_dst[j8 + 2] = ROLE_NONE;
                sum_dst[j8 + 3] = 0;
            }

            // 3. Pure Best IP
            if need_pip {
                let mut best_r = ROLE_NONE;
                let mut best_s = -1.0f64;
                if gk_pos {
                    for &(ridx, pidx) in &sum_spec.gk_pure_ip {
                        let sc = score_plan(pidx as usize);
                        if sc >= 0.0
                            && (best_r == ROLE_NONE
                                || sc > best_s
                                || (sc == best_s && ridx < best_r))
                        {
                            best_r = ridx;
                            best_s = sc;
                        }
                    }
                }
                if has_outfield || !gk_pos {
                    for &(ridx, pidx) in &sum_spec.out_pure_ip {
                        let sc = score_plan(pidx as usize);
                        if sc >= 0.0
                            && (best_r == ROLE_NONE
                                || sc > best_s
                                || (sc == best_s && ridx < best_r))
                        {
                            best_r = ridx;
                            best_s = sc;
                        }
                    }
                }
                sum_dst[j8 + 4] = best_r;
                sum_dst[j8 + 5] = if best_r != ROLE_NONE {
                    (py_round_1(best_s) * 10.0).round_ties_even() as u16
                } else {
                    0
                };
            } else {
                sum_dst[j8 + 4] = ROLE_NONE;
                sum_dst[j8 + 5] = 0;
            }

            // 4. Pure Best OOP
            if need_poop {
                let mut best_r = ROLE_NONE;
                let mut best_s = -1.0f64;
                if gk_pos {
                    for &(ridx, pidx) in &sum_spec.gk_pure_oop {
                        let sc = score_plan(pidx as usize);
                        if sc >= 0.0
                            && (best_r == ROLE_NONE
                                || sc > best_s
                                || (sc == best_s && ridx < best_r))
                        {
                            best_r = ridx;
                            best_s = sc;
                        }
                    }
                }
                if has_outfield || !gk_pos {
                    for &(ridx, pidx) in &sum_spec.out_pure_oop {
                        let sc = score_plan(pidx as usize);
                        if sc >= 0.0
                            && (best_r == ROLE_NONE
                                || sc > best_s
                                || (sc == best_s && ridx < best_r))
                        {
                            best_r = ridx;
                            best_s = sc;
                        }
                    }
                }
                sum_dst[j8 + 6] = best_r;
                sum_dst[j8 + 7] = if best_r != ROLE_NONE {
                    (py_round_1(best_s) * 10.0).round_ties_even() as u16
                } else {
                    0
                };
            } else {
                sum_dst[j8 + 6] = ROLE_NONE;
                sum_dst[j8 + 7] = 0;
            }
        }
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn eval_group_chunk_avx2(
    chunk_start: usize,
    chunk_len: usize,
    n_players: usize,
    attr_buf: &[u8],
    pos_buf: &[u8],
    dev_buf: &[u8],
    age_buf: &[u8],
    dense_buf: &[u8],
    idx_slice: Option<&[u32]>,
    flags: u32,
    min_rating: u8,
    dev_kernel: Option<&DevKernel>,
    summary: Option<&SummaryDispatch>,
    out_dev_chunk: Option<&mut [f64]>,
    out_pos_chunk: Option<&mut [u16]>,
    out_sum_chunk: Option<&mut [u16]>,
) {
    eval_group_chunk_impl(
        chunk_start,
        chunk_len,
        n_players,
        attr_buf,
        pos_buf,
        dev_buf,
        age_buf,
        dense_buf,
        idx_slice,
        flags,
        min_rating,
        dev_kernel,
        summary,
        out_dev_chunk,
        out_pos_chunk,
        out_sum_chunk,
    );
}

#[inline(always)]
fn eval_group_chunk(
    chunk_start: usize,
    chunk_len: usize,
    n_players: usize,
    attr_buf: &[u8],
    pos_buf: &[u8],
    dev_buf: &[u8],
    age_buf: &[u8],
    dense_buf: &[u8],
    idx_slice: Option<&[u32]>,
    flags: u32,
    min_rating: u8,
    dev_kernel: Option<&DevKernel>,
    summary: Option<&SummaryDispatch>,
    out_dev_chunk: Option<&mut [f64]>,
    out_pos_chunk: Option<&mut [u16]>,
    out_sum_chunk: Option<&mut [u16]>,
) {
    #[cfg(target_arch = "x86_64")]
    {
        if has_x86_avx2_fma() {
            // SAFETY: Guarded by runtime CPUID check for both AVX2 and FMA support.
            unsafe {
                eval_group_chunk_avx2(
                    chunk_start,
                    chunk_len,
                    n_players,
                    attr_buf,
                    pos_buf,
                    dev_buf,
                    age_buf,
                    dense_buf,
                    idx_slice,
                    flags,
                    min_rating,
                    dev_kernel,
                    summary,
                    out_dev_chunk,
                    out_pos_chunk,
                    out_sum_chunk,
                );
            }
            return;
        }
    }
    eval_group_chunk_impl(
        chunk_start,
        chunk_len,
        n_players,
        attr_buf,
        pos_buf,
        dev_buf,
        age_buf,
        dense_buf,
        idx_slice,
        flags,
        min_rating,
        dev_kernel,
        summary,
        out_dev_chunk,
        out_pos_chunk,
        out_sum_chunk,
    );
}

#[no_mangle]
pub extern "C" fn fm_eval_groups(
    attr_ptr: *const u8,
    pos_ptr: *const u8,
    dev_ptr: *const u8,
    age_ptr: *const u8,
    dense_ptr: *const u8,
    n_players: usize,
    idx_ptr: *const u32,
    total_targets: usize,
    flags: u32,
    min_pos_rating: u8,
    dev_blob_ptr: *const u8,
    dev_blob_len: usize,
    sum_blob_ptr: *const u8,
    sum_blob_len: usize,
    out_dev_ptr: *mut f64,
    out_pos_ptr: *mut u16,
    out_sum_ptr: *mut u16,
    cancel_ptr: *const AtomicU8,
) -> i32 {
    if total_targets == 0 || n_players == 0 || flags == 0 {
        return 0;
    }
    if attr_ptr.is_null()
        || pos_ptr.is_null()
        || dev_ptr.is_null()
        || age_ptr.is_null()
        || dense_ptr.is_null()
    {
        return -1;
    }

    let need_dev = (flags & 1) != 0;
    let need_pos = (flags & 2) != 0;
    let need_sum = (flags & (4 | 8 | 16 | 32)) != 0;
    if (need_dev && (dev_blob_ptr.is_null() || out_dev_ptr.is_null()))
        || (need_pos && out_pos_ptr.is_null())
        || (need_sum && (sum_blob_ptr.is_null() || out_sum_ptr.is_null()))
    {
        return -1;
    }

    // SAFETY: Validated pointers and caller-allocated SoA slices at FFI boundary.
    let (attr_buf, pos_buf, dev_buf, age_buf, dense_buf, idx_slice, cancel_ref) = unsafe {
        let ab = std::slice::from_raw_parts(attr_ptr, n_players * ATTR_STRIDE);
        let pb = std::slice::from_raw_parts(pos_ptr, n_players * POS_STRIDE);
        let db = std::slice::from_raw_parts(dev_ptr, n_players * 28);
        let agb = std::slice::from_raw_parts(age_ptr, n_players);
        let dnb = std::slice::from_raw_parts(dense_ptr, n_players);
        let ixs = if idx_ptr.is_null() {
            None
        } else {
            Some(std::slice::from_raw_parts(idx_ptr, total_targets))
        };
        (ab, pb, db, agb, dnb, ixs, cancel_ptr.as_ref())
    };

    let dev_kernel = if need_dev {
        let dblob = unsafe { std::slice::from_raw_parts(dev_blob_ptr, dev_blob_len) };
        match DevKernel::parse(dblob) {
            Some(k) => Some(k),
            None => return -1,
        }
    } else {
        None
    };

    let summary = if need_sum {
        let sblob = unsafe { std::slice::from_raw_parts(sum_blob_ptr, sum_blob_len) };
        match SummaryDispatch::parse(sblob) {
            Some(s) => Some(s),
            None => return -1,
        }
    } else {
        None
    };

    let mut out_dev = if need_dev {
        Some(unsafe { std::slice::from_raw_parts_mut(out_dev_ptr, total_targets * 3) })
    } else {
        None
    };
    let mut out_pos = if need_pos {
        Some(unsafe { std::slice::from_raw_parts_mut(out_pos_ptr, total_targets * 2) })
    } else {
        None
    };
    let mut out_sum = if need_sum {
        Some(unsafe { std::slice::from_raw_parts_mut(out_sum_ptr, total_targets * 8) })
    } else {
        None
    };

    if total_targets < INLINE_THRESHOLD {
        eval_group_chunk(
            0,
            total_targets,
            n_players,
            attr_buf,
            pos_buf,
            dev_buf,
            age_buf,
            dense_buf,
            idx_slice,
            flags,
            min_pos_rating,
            dev_kernel.as_ref(),
            summary.as_ref(),
            out_dev.as_deref_mut(),
            out_pos.as_deref_mut(),
            out_sum.as_deref_mut(),
        );
        return 0;
    }

    // Partition optional mutable output buffers into lock-free disjoint chunks of CHUNK_PLAYERS
    let n_chunks = (total_targets + CHUNK_PLAYERS - 1) / CHUNK_PLAYERS;
    let mut dev_chunks: Vec<Option<&mut [f64]>> = match out_dev.as_deref_mut() {
        Some(s) => s.chunks_mut(CHUNK_PLAYERS * 3).map(Some).collect(),
        None => (0..n_chunks).map(|_| None).collect(),
    };
    let mut pos_chunks: Vec<Option<&mut [u16]>> = match out_pos.as_deref_mut() {
        Some(s) => s.chunks_mut(CHUNK_PLAYERS * 2).map(Some).collect(),
        None => (0..n_chunks).map(|_| None).collect(),
    };
    let mut sum_chunks: Vec<Option<&mut [u16]>> = match out_sum.as_deref_mut() {
        Some(s) => s.chunks_mut(CHUNK_PLAYERS * 8).map(Some).collect(),
        None => (0..n_chunks).map(|_| None).collect(),
    };

    let cancelled = AtomicU8::new(0);
    with_worker_pool(|| {
        dev_chunks
            .par_iter_mut()
            .zip(pos_chunks.par_iter_mut())
            .zip(sum_chunks.par_iter_mut())
            .enumerate()
            .for_each(|(cidx, ((dc, pc), sc))| {
                if let Some(c) = cancel_ref {
                    if c.load(Ordering::Relaxed) != 0 {
                        cancelled.store(1, Ordering::Relaxed);
                        return;
                    }
                }
                let start = cidx * CHUNK_PLAYERS;
                let len = (total_targets - start).min(CHUNK_PLAYERS);
                eval_group_chunk(
                    start,
                    len,
                    n_players,
                    attr_buf,
                    pos_buf,
                    dev_buf,
                    age_buf,
                    dense_buf,
                    idx_slice,
                    flags,
                    min_pos_rating,
                    dev_kernel.as_ref(),
                    summary.as_ref(),
                    dc.as_deref_mut(),
                    pc.as_deref_mut(),
                    sc.as_deref_mut(),
                );
            });
    });

    if cancelled.load(Ordering::Relaxed) != 0 {
        1
    } else {
        0
    }
}

/// Internal zero-FFI entry point used by fm_import_save_to_sqlite to compute Dev% + Positions +
/// Best/Pure IP/OOP summaries directly on Rust-owned SoA buffers across all cores.
pub(crate) fn eval_all_groups_rust(
    attr_buf: &[u8],
    pos_buf: &[u8],
    dev_buf: &[u8],
    age_buf: &[u8],
    dense_buf: &[u8],
    n_players: usize,
    min_pos_rating: u8,
    dev_blob: &[u8],
    sum_blob: &[u8],
) -> Option<(Vec<f64>, Vec<u16>, Vec<u16>)> {
    if n_players == 0 {
        return Some((Vec::new(), Vec::new(), Vec::new()));
    }
    let dev_kernel = DevKernel::parse(dev_blob)?;
    let summary = SummaryDispatch::parse(sum_blob)?;
    let flags: u32 = 1 | 2 | 4 | 8 | 16 | 32;
    let mut out_dev = vec![0.0f64; n_players * 3];
    let mut out_pos = vec![0u16; n_players * 2];
    let mut out_sum = vec![0u16; n_players * 8];

    if n_players < INLINE_THRESHOLD {
        eval_group_chunk(
            0,
            n_players,
            n_players,
            attr_buf,
            pos_buf,
            dev_buf,
            age_buf,
            dense_buf,
            None,
            flags,
            min_pos_rating,
            Some(&dev_kernel),
            Some(&summary),
            Some(&mut out_dev),
            Some(&mut out_pos),
            Some(&mut out_sum),
        );
        return Some((out_dev, out_pos, out_sum));
    }

    let mut dev_chunks: Vec<&mut [f64]> = out_dev.chunks_mut(CHUNK_PLAYERS * 3).collect();
    let mut pos_chunks: Vec<&mut [u16]> = out_pos.chunks_mut(CHUNK_PLAYERS * 2).collect();
    let mut sum_chunks: Vec<&mut [u16]> = out_sum.chunks_mut(CHUNK_PLAYERS * 8).collect();
    with_worker_pool(|| {
        dev_chunks
            .par_iter_mut()
            .zip(pos_chunks.par_iter_mut())
            .zip(sum_chunks.par_iter_mut())
            .enumerate()
            .for_each(|(cidx, ((dc, pc), sc))| {
                let start = cidx * CHUNK_PLAYERS;
                let len = (n_players - start).min(CHUNK_PLAYERS);
                eval_group_chunk(
                    start,
                    len,
                    n_players,
                    attr_buf,
                    pos_buf,
                    dev_buf,
                    age_buf,
                    dense_buf,
                    None,
                    flags,
                    min_pos_rating,
                    Some(&dev_kernel),
                    Some(&summary),
                    Some(*dc),
                    Some(*pc),
                    Some(*sc),
                );
            });
    });
    Some((out_dev, out_pos, out_sum))
}
