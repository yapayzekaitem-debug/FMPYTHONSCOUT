// Portable runtime-dispatched SIMD byte scanning primitives (AVX2 on x86_64, NEON on aarch64,
// safe baseline fallback everywhere else) + memchr::memmem substring search.

use memchr::memmem;

#[inline(always)]
pub fn find_subslice(buf: &[u8], start: usize, end: usize, needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || start >= end || end > buf.len() || needle.len() > end - start {
        return None;
    }
    memmem::find(&buf[start..end], needle).map(|rel| start + rel)
}

#[inline(always)]
pub fn build_finder<'a>(needle: &'a [u8]) -> memmem::Finder<'a> {
    memmem::Finder::new(needle)
}

/// Emit every maximal contiguous run `[run_start, run_end)` (in absolute buffer coordinates,
/// offset by `base_offset`) where every byte satisfies `hull_lo <= b <= hull_hi`.
///
/// Uses runtime-dispatched AVX2 (32 bytes/iter) on x86_64, NEON (16 bytes/iter) on aarch64,
/// and a safe fixed-chunk fallback otherwise. Output is bit-exact identical across all paths.
pub fn find_flagged_runs_simd(
    slice: &[u8],
    base_offset: usize,
    hull_lo: u8,
    hull_hi: u8,
) -> Vec<(usize, usize)> {
    if slice.is_empty() || hull_lo > hull_hi {
        return Vec::new();
    }
    #[cfg(target_arch = "x86_64")]
    {
        if std::arch::is_x86_feature_detected!("avx2") {
            // SAFETY: AVX2 support verified at runtime via is_x86_feature_detected!.
            return unsafe { find_flagged_runs_avx2(slice, base_offset, hull_lo, hull_hi) };
        }
    }
    #[cfg(target_arch = "aarch64")]
    {
        // SAFETY: NEON (asimd) is mandatory on all aarch64 targets (Apple Silicon / ARM64 Linux).
        return unsafe { find_flagged_runs_neon(slice, base_offset, hull_lo, hull_hi) };
    }
    #[allow(unreachable_code)]
    find_flagged_runs_fallback(slice, base_offset, hull_lo, hull_hi)
}

#[inline(always)]
fn consume_mask_bits(
    mut mask: u32,
    width: usize,
    chunk_base: usize,
    in_run: &mut bool,
    run_start: &mut usize,
    runs: &mut Vec<(usize, usize)>,
) {
    let mut bit = 0usize;
    while bit < width {
        if *in_run {
            let ones = (!mask).trailing_zeros() as usize;
            let take = ones.min(width - bit);
            bit += take;
            mask = if take >= 32 { 0 } else { mask >> take };
            if bit < width {
                runs.push((*run_start, chunk_base + bit));
                *in_run = false;
            }
        } else {
            let zeros = mask.trailing_zeros() as usize;
            let take = zeros.min(width - bit);
            bit += take;
            mask = if take >= 32 { 0 } else { mask >> take };
            if bit < width {
                *run_start = chunk_base + bit;
                *in_run = true;
            }
        }
    }
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn find_flagged_runs_avx2(
    slice: &[u8],
    base_offset: usize,
    hull_lo: u8,
    hull_hi: u8,
) -> Vec<(usize, usize)> {
    use std::arch::x86_64::*;

    let mut runs = Vec::new();
    let mut in_run = false;
    let mut rs = 0usize;

    let lo_vec = _mm256_set1_epi8(hull_lo as i8);
    let width_vec = _mm256_set1_epi8(hull_hi.wrapping_sub(hull_lo) as i8);

    let len = slice.len();
    let ptr = slice.as_ptr();
    let mut i = 0usize;
    while i + 32 <= len {
        // SAFETY: i + 32 <= len guarantees 32 readable bytes at ptr.add(i).
        let v = unsafe { _mm256_loadu_si256(ptr.add(i) as *const __m256i) };
        let diff = _mm256_sub_epi8(v, lo_vec);
        let clamped = _mm256_min_epu8(diff, width_vec);
        let cmp = _mm256_cmpeq_epi8(clamped, diff);
        let mask = _mm256_movemask_epi8(cmp) as u32;

        if mask == 0 {
            if in_run {
                runs.push((rs, base_offset + i));
                in_run = false;
            }
        } else if mask == 0xFFFF_FFFF {
            if !in_run {
                rs = base_offset + i;
                in_run = true;
            }
        } else {
            consume_mask_bits(mask, 32, base_offset + i, &mut in_run, &mut rs, &mut runs);
        }
        i += 32;
    }

    while i < len {
        let b = slice[i];
        if b >= hull_lo && b <= hull_hi {
            if !in_run {
                rs = base_offset + i;
                in_run = true;
            }
        } else if in_run {
            runs.push((rs, base_offset + i));
            in_run = false;
        }
        i += 1;
    }
    if in_run {
        runs.push((rs, base_offset + len));
    }
    runs
}

#[cfg(target_arch = "aarch64")]
#[target_feature(enable = "neon")]
unsafe fn find_flagged_runs_neon(
    slice: &[u8],
    base_offset: usize,
    hull_lo: u8,
    hull_hi: u8,
) -> Vec<(usize, usize)> {
    use std::arch::aarch64::*;

    let mut runs = Vec::new();
    let mut in_run = false;
    let mut rs = 0usize;

    let lo_vec = vdupq_n_u8(hull_lo);
    let width_vec = vdupq_n_u8(hull_hi.wrapping_sub(hull_lo));
    let bit_weights: [u8; 16] = [1, 2, 4, 8, 16, 32, 64, 128, 1, 2, 4, 8, 16, 32, 64, 128];
    let weights_vec = unsafe { vld1q_u8(bit_weights.as_ptr()) };

    let len = slice.len();
    let ptr = slice.as_ptr();
    let mut i = 0usize;
    while i + 16 <= len {
        // SAFETY: i + 16 <= len guarantees 16 readable bytes at ptr.add(i).
        let v = unsafe { vld1q_u8(ptr.add(i)) };
        let diff = vsubq_u8(v, lo_vec);
        let cmp = vcleq_u8(diff, width_vec);
        let masked = vandq_u8(cmp, weights_vec);
        let lo_byte = vaddv_u8(vget_low_u8(masked)) as u32;
        let hi_byte = vaddv_u8(vget_high_u8(masked)) as u32;
        let mask = lo_byte | (hi_byte << 8);

        if mask == 0 {
            if in_run {
                runs.push((rs, base_offset + i));
                in_run = false;
            }
        } else if mask == 0xFFFF {
            if !in_run {
                rs = base_offset + i;
                in_run = true;
            }
        } else {
            consume_mask_bits(mask, 16, base_offset + i, &mut in_run, &mut rs, &mut runs);
        }
        i += 16;
    }

    while i < len {
        let b = slice[i];
        if b >= hull_lo && b <= hull_hi {
            if !in_run {
                rs = base_offset + i;
                in_run = true;
            }
        } else if in_run {
            runs.push((rs, base_offset + i));
            in_run = false;
        }
        i += 1;
    }
    if in_run {
        runs.push((rs, base_offset + len));
    }
    runs
}

fn find_flagged_runs_fallback(
    slice: &[u8],
    base_offset: usize,
    hull_lo: u8,
    hull_hi: u8,
) -> Vec<(usize, usize)> {
    let mut runs = Vec::new();
    let mut in_run = false;
    let mut rs = 0usize;
    let width = hull_hi.wrapping_sub(hull_lo);

    let chunks = slice.chunks_exact(16);
    let rem_start = slice.len() - chunks.remainder().len();
    for (ci, chunk) in chunks.enumerate() {
        let mut mask = 0u32;
        for (k, &b) in chunk.iter().enumerate() {
            let ok = (b.wrapping_sub(hull_lo) <= width) as u32;
            mask |= ok << k;
        }
        let off = base_offset + ci * 16;
        if mask == 0 {
            if in_run {
                runs.push((rs, off));
                in_run = false;
            }
        } else if mask == 0xFFFF {
            if !in_run {
                rs = off;
                in_run = true;
            }
        } else {
            consume_mask_bits(mask, 16, off, &mut in_run, &mut rs, &mut runs);
        }
    }
    for (k, &b) in slice[rem_start..].iter().enumerate() {
        if b.wrapping_sub(hull_lo) <= width {
            if !in_run {
                rs = base_offset + rem_start + k;
                in_run = true;
            }
        } else if in_run {
            runs.push((rs, base_offset + rem_start + k));
            in_run = false;
        }
    }
    if in_run {
        runs.push((rs, base_offset + slice.len()));
    }
    runs
}

