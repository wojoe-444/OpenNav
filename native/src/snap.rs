//! Native snapping (WP3, #52): an exact port of `opennav.tiles.snap.snap_oracle` over `snap.bin` v2.
//!
//! The oracle (`engine.search.Router.snap`) takes the owners of the 64 nearest *densified* vertices, walks
//! them in global edge order with a 0.05 m hysteresis and returns the winner's piece. This module does the
//! same over the prepared snap blocks of a tile package, with the same IEEE-754 operations in the same order
//! as the Python reference (`snap.densify`, `router._project`, `snap.box_distances`), so its answers are
//! bit-identical, ties and tie flags included:
//!
//! * no fused multiply-add anywhere (Rust never contracts `a * b + c`; `mul_add` is used only in the one
//!   place numpy itself may be compiled with contraction, `np.interp`, and only when the caller's
//!   self-check found that numpy does it: [`num::densify`] `fma`);
//! * numpy's reductions are reproduced exactly: `sum` = `0.0 + pairwise_sum` (numpy's 8-accumulator
//!   blocks of 128), `cumsum` is sequential, `np.interp` is upper-bound search + `slope * (x - xp[j]) + fp[j]`
//!   with numpy's NaN fallback, `np.linspace(0, 1, n)` is `i * (1 / (n - 1))` with the end set to 1;
//! * CPython's float floor division (`length_m // 25`) is reproduced, not `floor(a / b)`.
//!
//! Search pruning (tiles, blocks, pieces) is *conservative*: a container is skipped only when its box lower
//! bound exceeds the current 64th distance by more than a relative 1e-12 plus 1 micrometre, so no vertex
//! that can be among the 64 nearest is ever skipped, whatever the order of visits. The radius cap
//! (`r_max_m`, an edge whose bounding box is farther is excluded) is applied exactly as in Python.
//!
//! `snap.bin` v2 (written by `opennav/tiles/snap_pages.py`): per tile, binary blocks then a binary directory.
//! A block stores each piece's polyline once with the directed edges that use it (`reversed` = the edge's
//! polyline is the stored one backwards, checked bit for bit when the block is written). Nothing densified
//! is stored: vertices are rebuilt here. Every directory and block is SHA-256 checked on read (the directory
//! digests are in the sidecar's `index.json`, block digests in the directory).

use std::cmp::Ordering;
use std::collections::{BTreeMap, BinaryHeap, HashMap};
use std::fs::File;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;
use std::sync::{Arc, Mutex};

pub const K_NEAREST: usize = 64;
pub const HYSTERESIS_M: f64 = 0.05;
pub const BLOCK_MAGIC: &[u8; 8] = b"ONSNAPB2";
pub const DIR_MAGIC: &[u8; 8] = b"ONSNAPD2";
pub const BLOCK_HEADER: usize = 32;
pub const DIR_HEADER: usize = 24;
pub const DIR_ENTRY: usize = 80;

pub const OK: i32 = 0;
pub const NEED_RANKS: i32 = 1;
pub const NO_ROAD: i32 = -1;
pub const CHECKSUM: i32 = -2;
pub const FORMAT: i32 = -3;
pub const IO: i32 = -4;
pub const BUFFER: i32 = -5;
pub const INVALID: i32 = -6;

// ------------------------------------------------------------------------------------------------ SHA-256
/// FIPS 180-4 SHA-256 (std only, portable). Used to check every snap directory and block that is read.
pub mod sha256 {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98,
        0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
        0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8,
        0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
        0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819,
        0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
        0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    const H0: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];

    fn compress(h: &mut [u32; 8], block: &[u8]) {
        let mut w = [0u32; 64];
        for (i, word) in block.chunks_exact(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = *h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (x, y) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *x = x.wrapping_add(y);
        }
    }

    /// SHA-NI (x86-64 SHA extensions), after the RustCrypto `sha2` crate's x86 backend. Same results as
    /// `compress` (tested), several times faster; used when the CPU has it.
    #[cfg(target_arch = "x86_64")]
    #[target_feature(enable = "sha,sse2,ssse3,sse4.1")]
    unsafe fn compress_ni(state: &mut [u32; 8], blocks: &[u8]) {
        use std::arch::x86_64::*;

        unsafe fn schedule(v0: __m128i, v1: __m128i, v2: __m128i, v3: __m128i) -> __m128i {
            let t1 = _mm_sha256msg1_epu32(v0, v1);
            let t2 = _mm_alignr_epi8(v3, v2, 4);
            let t3 = _mm_add_epi32(t1, t2);
            _mm_sha256msg2_epu32(t3, v3)
        }
        macro_rules! rounds4 {
            ($abef:ident, $cdgh:ident, $rest:expr, $i:expr) => {{
                let kv = _mm_loadu_si128(K.as_ptr().add(4 * $i) as *const __m128i);
                let t1 = _mm_add_epi32($rest, kv);
                $cdgh = _mm_sha256rnds2_epu32($cdgh, $abef, t1);
                let t2 = _mm_shuffle_epi32(t1, 0x0E);
                $abef = _mm_sha256rnds2_epu32($abef, $cdgh, t2);
            }};
        }
        let mask = _mm_set_epi64x(0x0C0D_0E0F_0809_0A0Bu64 as i64, 0x0405_0607_0001_0203u64 as i64);
        let ptr = state.as_ptr() as *const __m128i;
        let dcba = _mm_loadu_si128(ptr);
        let efgh = _mm_loadu_si128(ptr.add(1));
        let cdab = _mm_shuffle_epi32(dcba, 0xB1);
        let efgh = _mm_shuffle_epi32(efgh, 0x1B);
        let mut abef = _mm_alignr_epi8(cdab, efgh, 8);
        let mut cdgh = _mm_blend_epi16(efgh, cdab, 0xF0);
        for block in blocks.chunks_exact(64) {
            let (abef_save, cdgh_save) = (abef, cdgh);
            let d = block.as_ptr() as *const __m128i;
            let mut w0 = _mm_shuffle_epi8(_mm_loadu_si128(d), mask);
            let mut w1 = _mm_shuffle_epi8(_mm_loadu_si128(d.add(1)), mask);
            let mut w2 = _mm_shuffle_epi8(_mm_loadu_si128(d.add(2)), mask);
            let mut w3 = _mm_shuffle_epi8(_mm_loadu_si128(d.add(3)), mask);
            let mut w4;
            rounds4!(abef, cdgh, w0, 0);
            rounds4!(abef, cdgh, w1, 1);
            rounds4!(abef, cdgh, w2, 2);
            rounds4!(abef, cdgh, w3, 3);
            w4 = schedule(w0, w1, w2, w3);
            rounds4!(abef, cdgh, w4, 4);
            w0 = schedule(w1, w2, w3, w4);
            rounds4!(abef, cdgh, w0, 5);
            w1 = schedule(w2, w3, w4, w0);
            rounds4!(abef, cdgh, w1, 6);
            w2 = schedule(w3, w4, w0, w1);
            rounds4!(abef, cdgh, w2, 7);
            w3 = schedule(w4, w0, w1, w2);
            rounds4!(abef, cdgh, w3, 8);
            w4 = schedule(w0, w1, w2, w3);
            rounds4!(abef, cdgh, w4, 9);
            w0 = schedule(w1, w2, w3, w4);
            rounds4!(abef, cdgh, w0, 10);
            w1 = schedule(w2, w3, w4, w0);
            rounds4!(abef, cdgh, w1, 11);
            w2 = schedule(w3, w4, w0, w1);
            rounds4!(abef, cdgh, w2, 12);
            w3 = schedule(w4, w0, w1, w2);
            rounds4!(abef, cdgh, w3, 13);
            w4 = schedule(w0, w1, w2, w3);
            rounds4!(abef, cdgh, w4, 14);
            w0 = schedule(w1, w2, w3, w4);
            rounds4!(abef, cdgh, w0, 15);
            abef = _mm_add_epi32(abef, abef_save);
            cdgh = _mm_add_epi32(cdgh, cdgh_save);
        }
        let feba = _mm_shuffle_epi32(abef, 0x1B);
        let dchg = _mm_shuffle_epi32(cdgh, 0xB1);
        let dcba = _mm_blend_epi16(feba, dchg, 0xF0);
        let hgef = _mm_alignr_epi8(dchg, feba, 8);
        let out = state.as_mut_ptr() as *mut __m128i;
        _mm_storeu_si128(out, dcba);
        _mm_storeu_si128(out.add(1), hgef);
    }

    fn compress_blocks(h: &mut [u32; 8], blocks: &[u8], accelerated: bool) {
        #[cfg(target_arch = "x86_64")]
        if accelerated {
            // SAFETY: `accelerated` is only true when the CPU reports these features
            unsafe { compress_ni(h, blocks) };
            return;
        }
        let _ = accelerated;
        for block in blocks.chunks_exact(64) {
            compress(h, block);
        }
    }

    /// True when the CPU has the SHA extensions (x86-64).
    pub fn accelerated() -> bool {
        #[cfg(target_arch = "x86_64")]
        {
            use std::sync::OnceLock;
            static HAVE: OnceLock<bool> = OnceLock::new();
            *HAVE.get_or_init(|| {
                std::is_x86_feature_detected!("sha")
                    && std::is_x86_feature_detected!("sse4.1")
                    && std::is_x86_feature_detected!("ssse3")
            })
        }
        #[cfg(not(target_arch = "x86_64"))]
        false
    }

    pub fn digest(data: &[u8]) -> [u8; 32] {
        digest_with(data, accelerated())
    }

    pub fn digest_with(data: &[u8], accelerated: bool) -> [u8; 32] {
        let mut h = H0;
        let full = data.len() - data.len() % 64;
        compress_blocks(&mut h, &data[..full], accelerated);
        let rest = &data[full..];
        let mut tail = [0u8; 128];
        tail[..rest.len()].copy_from_slice(rest);
        tail[rest.len()] = 0x80;
        let n = if rest.len() < 56 { 64 } else { 128 };
        tail[n - 8..n].copy_from_slice(&((data.len() as u64).wrapping_mul(8)).to_be_bytes());
        compress_blocks(&mut h, &tail[..n], accelerated);
        let mut out = [0u8; 32];
        for (i, v) in h.iter().enumerate() {
            out[4 * i..4 * i + 4].copy_from_slice(&v.to_be_bytes());
        }
        out
    }
}

// ------------------------------------------------------------------------------------------------ numerics
/// The Python reference's arithmetic, operation for operation.
pub mod num {
    /// CPython `float.__floordiv__` (`_float_div_mod`) for finite `a` and finite `b != 0`.
    pub fn py_floordiv(a: f64, b: f64) -> f64 {
        let mut m = a % b; // fmod: exact
        let mut div = (a - m) / b;
        if m != 0.0 {
            if (b < 0.0) != (m < 0.0) {
                m += b;
                div -= 1.0;
            }
        }
        let _ = m;
        if div != 0.0 {
            let mut f = div.floor();
            if div - f > 0.5 {
                f += 1.0;
            }
            f
        } else {
            0.0f64.copysign(a / b)
        }
    }

    /// numpy's `pairwise_sum` for float64 (blocks of 128, eight accumulators), as `np.add.reduce` calls it.
    fn pairwise(a: &[f64]) -> f64 {
        let n = a.len();
        if n < 8 {
            let mut res = 0.0;
            for &x in a {
                res += x;
            }
            res
        } else if n <= 128 {
            let mut r = [a[0], a[1], a[2], a[3], a[4], a[5], a[6], a[7]];
            let mut i = 8;
            while i < n - (n % 8) {
                for j in 0..8 {
                    r[j] += a[i + j];
                }
                i += 8;
            }
            let mut res = ((r[0] + r[1]) + (r[2] + r[3])) + ((r[4] + r[5]) + (r[6] + r[7]));
            while i < n {
                res += a[i];
                i += 1;
            }
            res
        } else {
            let mut n2 = n / 2;
            n2 -= n2 % 8;
            pairwise(&a[..n2]) + pairwise(&a[n2..])
        }
    }

    /// `ndarray.sum()` of a contiguous float64 vector (numpy >= 2: the identity 0.0 plus the pairwise sum).
    pub fn np_sum(a: &[f64]) -> f64 {
        0.0 + pairwise(a)
    }

    /// `np.maximum(a, b)` for non-NaN `b` (a NaN `a` propagates).
    #[inline]
    fn np_maximum(a: f64, b: f64) -> f64 {
        if a.is_nan() || a >= b {
            a
        } else {
            b
        }
    }

    /// `np.clip(x, 0.0, 1.0)`: keeps x (and -0.0, and NaN) unless it is outside [0, 1].
    #[inline]
    fn np_clip01(x: f64) -> f64 {
        if x < 0.0 {
            0.0
        } else if x > 1.0 {
            1.0
        } else {
            x
        }
    }

    /// `snap.box_distances` for one box (lat_min, lat_max, lon_min, lon_max): metres to q in the projection.
    #[inline]
    pub fn box_distance(b: &[f64; 4], q: [f64; 2], k: [f64; 2]) -> f64 {
        let g0 = np_maximum(np_maximum(b[0] * k[0] - q[0], q[0] - b[1] * k[0]), 0.0);
        let g1 = np_maximum(np_maximum(b[2] * k[1] - q[1], q[1] - b[3] * k[1]), 0.0);
        g0.hypot(g1)
    }

    #[inline]
    fn interp(x: f64, xp: &[f64], geo: &[[f64; 2]], axis: usize, fma: bool) -> f64 {
        let len = xp.len();
        if x.is_nan() {
            return x;
        }
        // numpy's binary_search_with_guess on a non-decreasing xp: the last j with xp[j] <= x
        if x > xp[len - 1] {
            return geo[len - 1][axis];
        }
        if x < xp[0] {
            return geo[0][axis];
        }
        let j = xp.partition_point(|&v| v <= x) - 1;
        if j == len - 1 || xp[j] == x {
            return geo[j][axis];
        }
        let (y0, y1) = (geo[j][axis], geo[j + 1][axis]);
        let slope = (y1 - y0) / (xp[j + 1] - xp[j]);
        let mut r = if fma { slope.mul_add(x - xp[j], y0) } else { slope * (x - xp[j]) + y0 };
        if r.is_nan() {
            r = if fma { slope.mul_add(x - xp[j + 1], y1) } else { slope * (x - xp[j + 1]) + y1 };
            if r.is_nan() && y0 == y1 {
                r = y0;
            }
        }
        r
    }

    /// `snap.densify(geo, length_m)`: the oracle's snap vertices of one directed edge, into `out`.
    /// `fma`: numpy's `interp` was compiled with contraction (found by the caller's self-check).
    pub fn densify(geo: &[[f64; 2]], length_m: f64, fma: bool, cum: &mut Vec<f64>, out: &mut Vec<[f64; 2]>) {
        out.clear();
        let m = geo.len();
        // `length_m > 50 * (len(geo) - 1)`: Python compares float and int exactly; 50 * (m - 1) is exact here
        if m < 2 || !(length_m > 50.0 * (m as f64 - 1.0)) {
            out.extend_from_slice(geo);
            return;
        }
        let n = py_floordiv(length_m, 25.0) as usize + 2;
        cum.clear();
        cum.push(0.0);
        let mut acc = 0.0f64;
        for i in 1..m {
            acc += (geo[i][0] - geo[i - 1][0]).hypot(geo[i][1] - geo[i - 1][1]);
            cum.push(acc);
        }
        let last = cum[m - 1];
        let den = if 1e-12 > last { 1e-12 } else { last }; // Python max(d[-1], 1e-12)
        for v in cum.iter_mut() {
            *v /= den;
        }
        let step = 1.0 / ((n - 1) as f64);
        out.reserve(n);
        for i in 0..n {
            let t = if i == n - 1 { 1.0 } else { (i as f64) * step + 0.0 };
            out.push([interp(t, cum, geo, 0, fma), interp(t, cum, geo, 1, fma)]);
        }
    }

    /// `router._project(geo, q, k, at)`: (distance, fraction, projected point), both of its code paths.
    pub fn project(geo: &[[f64; 2]], q: [f64; 2], k: [f64; 2], at: Option<[f64; 2]>, seg: &mut Vec<f64>) -> (f64, f64, [f64; 2]) {
        let pt = at.unwrap_or(q);
        if geo.len() == 2 {
            let (k0, k1) = (k[0], k[1]);
            let (ax, ay) = (geo[0][0] * k0, geo[0][1] * k1);
            let (bx, by) = (geo[1][0] * k0, geo[1][1] * k1);
            let (abx, aby) = (bx - ax, by - ay);
            let l2_raw = abx * abx + aby * aby;
            let l2 = if l2_raw >= 1e-9 { l2_raw } else { 1e-9 };
            let (px, py) = (pt[0], pt[1]);
            let mut t = ((px - ax) * abx + (py - ay) * aby) / l2;
            if t < 0.0 {
                t = 0.0;
            } else if t > 1.0 {
                t = 1.0;
            }
            let (prx, pry) = (ax + abx * t, ay + aby * t);
            let (dx, dy) = (prx - px, pry - py);
            let d = (dx * dx + dy * dy).sqrt();
            let seglen = if at.is_none() { l2.sqrt() } else { l2_raw.sqrt() };
            let frac = (t * seglen) / (if seglen >= 1e-9 { seglen } else { 1e-9 });
            return (d, frac, [prx, pry]);
        }
        // the numpy path: xy = geo * k; a, b = xy[:-1], xy[1:]; per-segment projection; argmin (first)
        seg.clear();
        let mut best = (0usize, f64::NAN, 0.0f64, [0.0f64; 2]);
        for s in 0..geo.len() - 1 {
            let (a0, a1) = (geo[s][0] * k[0], geo[s][1] * k[1]);
            let (b0, b1) = (geo[s + 1][0] * k[0], geo[s + 1][1] * k[1]);
            let (ab0, ab1) = (b0 - a0, b1 - a1);
            let raw = 0.0 + (ab0 * ab0 + ab1 * ab1);
            let l2 = np_maximum(raw, 1e-9);
            let t = np_clip01((0.0 + ((pt[0] - a0) * ab0 + (pt[1] - a1) * ab1)) / l2);
            let (p0, p1) = (a0 + ab0 * t, a1 + ab1 * t);
            let (f0, f1) = (p0 - pt[0], p1 - pt[1]);
            let d = (0.0 + (f0 * f0 + f1 * f1)).sqrt();
            // np.argmin: the first minimum, or the first NaN
            if s == 0 || (!best.1.is_nan() && (d.is_nan() || d < best.1)) {
                best = (s, d, t, [p0, p1]);
            }
            seg.push(if at.is_none() { l2.sqrt() } else { raw.sqrt() });
        }
        let (i, d, t, p) = best;
        let along = np_sum(&seg[..i]) + t * seg[i];
        let total = np_sum(seg);
        let frac = along / (if 1e-9 > total { 1e-9 } else { total });
        (d, frac, p)
    }
}

// ------------------------------------------------------------------------------------------------ format
fn u32_at(b: &[u8], o: usize) -> u32 {
    u32::from_le_bytes(b[o..o + 4].try_into().unwrap())
}

fn u64_at(b: &[u8], o: usize) -> u64 {
    u64::from_le_bytes(b[o..o + 8].try_into().unwrap())
}

fn f64_at(b: &[u8], o: usize) -> f64 {
    f64::from_le_bytes(b[o..o + 8].try_into().unwrap())
}

/// One tile's block directory.
pub struct Directory {
    pub bounds: Vec<[f64; 4]>,
    pub offsets: Vec<u64>,
    pub sizes: Vec<u64>,
    pub digests: Vec<[u8; 32]>,
}

impl Directory {
    pub fn parse(b: &[u8], tile: u32, limit: u64) -> Result<Directory, String> {
        if b.len() < DIR_HEADER || &b[..8] != DIR_MAGIC {
            return Err(format!("snap directory of tile {tile}: not a v2 snap directory"));
        }
        let (owner, n) = (u32_at(b, 8), u32_at(b, 12) as usize);
        if owner != tile || b.len() != DIR_HEADER + n * DIR_ENTRY {
            return Err(format!("snap directory of tile {tile}: incorrect owner or size"));
        }
        let mut d = Directory { bounds: Vec::with_capacity(n), offsets: vec![], sizes: vec![], digests: vec![] };
        for i in 0..n {
            let o = DIR_HEADER + i * DIR_ENTRY;
            d.bounds.push([f64_at(b, o), f64_at(b, o + 8), f64_at(b, o + 16), f64_at(b, o + 24)]);
            let (off, size) = (u64_at(b, o + 32), u64_at(b, o + 40));
            if size < BLOCK_HEADER as u64 || off.checked_add(size).map_or(true, |end| end > limit) {
                return Err(format!("snap directory of tile {tile}: block {i} outside the file"));
            }
            d.offsets.push(off);
            d.sizes.push(size);
            d.digests.push(b[o + 48..o + 80].try_into().unwrap());
        }
        Ok(d)
    }
}

/// One block: pieces (geometry groups) with their directed edges.
pub struct Block {
    pub points: Vec<[f64; 2]>,
    pub group_geom: Vec<u32>,
    pub group_edge: Vec<u32>,
    pub group_piece: Vec<u64>,
    pub group_length: Vec<f64>,
    pub group_box: Vec<[f64; 4]>,
    pub edge_key: Vec<u64>,
    pub edge_local: Vec<u32>,
    pub edge_flags: Vec<i32>,
    pub edge_cls: Vec<i8>,
    pub edge_rev: Vec<bool>,
}

impl Block {
    pub fn parse(b: &[u8], tile: u32) -> Result<Block, String> {
        let bad = |what: &str| Err(format!("snap block of tile {tile}: {what}"));
        if b.len() < BLOCK_HEADER || &b[..8] != BLOCK_MAGIC {
            return bad("not a v2 snap block");
        }
        let (owner, ng, ne, np) = (u32_at(b, 8), u32_at(b, 12) as usize, u32_at(b, 16) as usize, u32_at(b, 20) as usize);
        let size = BLOCK_HEADER + 16 * np + 16 * ng + 8 * ne + 8 * (ng + 1) + 8 * ne + 2 * ne;
        if owner != tile {
            return bad("incorrect owner");
        }
        if b.len() != size {
            return bad("incorrect size");
        }
        let mut o = BLOCK_HEADER;
        let points: Vec<[f64; 2]> = (0..np).map(|i| [f64_at(b, o + 16 * i), f64_at(b, o + 16 * i + 8)]).collect();
        o += 16 * np;
        let group_piece: Vec<u64> = (0..ng).map(|i| u64_at(b, o + 8 * i)).collect();
        o += 8 * ng;
        let group_length: Vec<f64> = (0..ng).map(|i| f64_at(b, o + 8 * i)).collect();
        o += 8 * ng;
        let edge_key: Vec<u64> = (0..ne).map(|i| u64_at(b, o + 8 * i)).collect();
        o += 8 * ne;
        let group_geom: Vec<u32> = (0..=ng).map(|i| u32_at(b, o + 4 * i)).collect();
        o += 4 * (ng + 1);
        let group_edge: Vec<u32> = (0..=ng).map(|i| u32_at(b, o + 4 * i)).collect();
        o += 4 * (ng + 1);
        let edge_local: Vec<u32> = (0..ne).map(|i| u32_at(b, o + 4 * i)).collect();
        o += 4 * ne;
        let edge_flags: Vec<i32> = (0..ne).map(|i| u32_at(b, o + 4 * i) as i32).collect();
        o += 4 * ne;
        let edge_cls: Vec<i8> = b[o..o + ne].iter().map(|&x| x as i8).collect();
        o += ne;
        if b[o..o + ne].iter().any(|&x| x > 1) {
            return bad("invalid direction flag");
        }
        let edge_rev: Vec<bool> = b[o..o + ne].iter().map(|&x| x == 1).collect();
        for (offsets, total, min) in [(&group_geom, np, 2u32), (&group_edge, ne, 1u32)] {
            if offsets[0] != 0 || offsets[ng] as usize != total || offsets.windows(2).any(|w| w[1] < w[0] + min) {
                return bad("invalid offsets");
            }
        }
        let group_box = (0..ng)
            .map(|g| {
                let pts = &points[group_geom[g] as usize..group_geom[g + 1] as usize];
                let mut bx = [pts[0][0], pts[0][0], pts[0][1], pts[0][1]];
                for p in &pts[1..] {
                    bx[0] = bx[0].min(p[0]);
                    bx[1] = bx[1].max(p[0]);
                    bx[2] = bx[2].min(p[1]);
                    bx[3] = bx[3].max(p[1]);
                }
                bx
            })
            .collect();
        Ok(Block {
            points,
            group_geom,
            group_edge,
            group_piece,
            group_length,
            group_box,
            edge_key,
            edge_local,
            edge_flags,
            edge_cls,
            edge_rev,
        })
    }

    fn geometry(&self, group: usize, rev: bool, out: &mut Vec<[f64; 2]>) {
        let pts = &self.points[self.group_geom[group] as usize..self.group_geom[group + 1] as usize];
        out.clear();
        if rev {
            out.extend(pts.iter().rev());
        } else {
            out.extend_from_slice(pts);
        }
    }
}

// ------------------------------------------------------------------------------------------------ cache
#[derive(Clone)]
enum Entry {
    Dir(Arc<Directory>),
    Block(Arc<Block>),
}

/// Byte-bounded LRU of checked, parsed directories and blocks, keyed by file offset, charged at file size.
/// Shared by the readers of one sidecar opened with `opennav_snap_v2_open_shared` (thread routers on one page
/// cache, review 2 WP-C): one budget and one copy of each block for all of them.
struct Lru {
    budget: u64,
    resident: u64,
    tick: u64,
    map: HashMap<u64, (Entry, u64, u64)>,
    order: BTreeMap<u64, u64>,
    evictions: u64,
}

impl Lru {
    fn get(&mut self, key: u64) -> Option<Entry> {
        let tick = self.tick + 1;
        let (entry, _, t) = self.map.get_mut(&key)?;
        self.order.remove(t);
        *t = tick;
        self.order.insert(tick, key);
        self.tick = tick;
        Some(entry.clone())
    }

    fn put(&mut self, key: u64, entry: Entry, size: u64) {
        if size > self.budget || self.map.contains_key(&key) {
            return;
        }
        while self.resident + size > self.budget {
            let Some((&t, &victim)) = self.order.iter().next() else { break };
            self.order.remove(&t);
            if let Some((_, s, _)) = self.map.remove(&victim) {
                self.resident -= s;
            }
            self.evictions += 1;
        }
        self.tick += 1;
        self.order.insert(self.tick, key);
        self.map.insert(key, (entry, size, self.tick));
        self.resident += size;
    }
}

/// `fileio.BoundedReader`'s page-cache policy on Linux: random access, and the clean pages of every read
/// dropped right after it (a cgroup charges them otherwise). A no-op elsewhere, as in Python.
#[cfg(all(target_os = "linux", target_pointer_width = "64"))]
pub(crate) mod fadvise {
    use std::os::unix::io::AsRawFd;

    extern "C" {
        fn posix_fadvise(fd: i32, offset: i64, len: i64, advice: i32) -> i32;
        fn sysconf(name: i32) -> i64;
    }

    pub fn random(f: &std::fs::File) {
        unsafe { posix_fadvise(f.as_raw_fd(), 0, 0, 1) };
    }

    pub fn drop(f: &std::fs::File, offset: u64, size: u64) -> bool {
        let page = match unsafe { sysconf(30) } {
            p if p > 0 => p as u64,
            _ => 4096,
        };
        let start = offset - offset % page;
        let mut end = offset + size;
        end += (page - end % page) % page;
        unsafe { posix_fadvise(f.as_raw_fd(), start as i64, (end - start) as i64, 4) == 0 }
    }
}

#[cfg(not(all(target_os = "linux", target_pointer_width = "64")))]
pub(crate) mod fadvise {
    pub fn random(_: &std::fs::File) {}

    pub fn drop(_: &std::fs::File, _: u64, _: u64) -> bool {
        false
    }
}

pub(crate) fn read_at(file: &File, offset: u64, buf: &mut [u8]) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::FileExt;
        file.read_exact_at(buf, offset)
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileExt;
        let mut done = 0;
        while done < buf.len() {
            let n = file.seek_read(&mut buf[done..], offset + done as u64)?;
            if n == 0 {
                return Err(std::io::ErrorKind::UnexpectedEof.into());
            }
            done += n;
        }
        Ok(())
    }
}

// ------------------------------------------------------------------------------------------------ query
#[repr(C)]
#[derive(Clone, Copy)]
pub struct DirRef {
    pub offset: u64,
    pub size: u64,
    pub digest: [u8; 32],
}

#[repr(C)]
#[derive(Clone, Copy)]
pub struct SnapQuery {
    pub lat: f64,
    pub lon: f64,
    pub k0: f64,
    pub k1: f64,
    pub r_max: f64,
    pub allow_highway: i32,
    pub ordered: i32,
    pub trunk: i32,
    pub link: i32,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct SnapAnswer {
    pub lat: f64,
    pub lon: f64,
    pub dist_m: f64,
    pub piece_key: u64,
    pub n_edges: u32,
    pub tie: u32,
    pub n_owners: u32,
    pub n_extra: u32,
}

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct SnapEdge {
    pub tile: u32,
    pub local: u32,
    pub key: u64,
    pub frac: f64,
}

#[derive(Clone, Copy, PartialEq)]
struct Dist(f64);

impl Eq for Dist {}

impl PartialOrd for Dist {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Dist {
    fn cmp(&self, other: &Self) -> Ordering {
        self.0.total_cmp(&other.0)
    }
}

/// A lower bound `lb` is "clearly above" `limit` (conservative pruning; see the module notes).
#[inline]
fn above(lb: f64, limit: f64) -> bool {
    lb > limit + limit * 1e-12 + 1e-6
}

#[derive(Clone)]
struct Detail {
    key: u64,
    cls: i8,
    flags: i32,
    piece: u64,
    block: Arc<Block>,
    group: u32,
    rev: bool,
}

struct Pending {
    query: SnapQuery,
    q: [f64; 2],
    k: [f64; 2],
    members: Vec<(u32, u32)>,
    n_owners: usize,
    details: HashMap<(u32, u32), Detail>,
}

#[derive(Clone)]
struct Cand {
    d: f64,
    order: u64,
    key: u64,
    piece: u64,
    member: usize,
    p: [f64; 2],
}

pub struct Snapper {
    file: Arc<File>,
    file_len: u64,
    dirs: Arc<Vec<DirRef>>,
    extents: Arc<Vec<[f64; 4]>>,
    fma: bool,
    drop_cache: bool,
    // this reader's counters (one thread's); the LRU's own (resident, evictions) are shared
    drops: u64,
    hits: u64,
    reads: u64,
    bytes_read: u64,
    lru: Arc<Mutex<Lru>>,
    pending: Option<Pending>,
    edges: Vec<SnapEdge>,
    error: String,
    // scratch
    geo: Vec<[f64; 2]>,
    verts: Vec<[f64; 2]>,
    cum: Vec<f64>,
    seg: Vec<f64>,
}

impl Snapper {
    pub fn open(
        path: &std::path::Path,
        dirs: Vec<DirRef>,
        extents: Vec<[f64; 4]>,
        budget: u64,
        fma: bool,
        drop_cache: bool,
    ) -> Result<Snapper, String> {
        let file = File::open(path).map_err(|e| format!("cannot open snap pages: {e}"))?;
        if drop_cache {
            fadvise::random(&file);
        }
        let file_len = file.metadata().map_err(|e| format!("cannot open snap pages: {e}"))?.len();
        if dirs.len() != extents.len() || dirs.iter().any(|d| d.offset.checked_add(d.size).map_or(true, |e| e > file_len)) {
            return Err("incorrect snap page count or size".into());
        }
        Ok(Snapper {
            file: Arc::new(file),
            file_len,
            dirs: Arc::new(dirs),
            extents: Arc::new(extents),
            fma,
            drop_cache,
            drops: 0,
            hits: 0,
            reads: 0,
            bytes_read: 0,
            lru: Arc::new(Mutex::new(Lru {
                budget,
                resident: 0,
                tick: 0,
                map: HashMap::new(),
                order: BTreeMap::new(),
                evictions: 0,
            })),
            pending: None,
            edges: vec![],
            error: String::new(),
            geo: vec![],
            verts: vec![],
            cum: vec![],
            seg: vec![],
        })
    }

    /// A reader of the same sidecar with this one's LRU (one budget, one copy of each block), file, directory
    /// refs and extents, and its own query state, scratch and counters: for another thread.
    pub fn share(&self) -> Snapper {
        Snapper {
            file: self.file.clone(),
            file_len: self.file_len,
            dirs: self.dirs.clone(),
            extents: self.extents.clone(),
            fma: self.fma,
            drop_cache: self.drop_cache,
            drops: 0,
            hits: 0,
            reads: 0,
            bytes_read: 0,
            lru: self.lru.clone(),
            pending: None,
            edges: vec![],
            error: String::new(),
            geo: vec![],
            verts: vec![],
            cum: vec![],
            seg: vec![],
        }
    }

    fn lru(&self) -> std::sync::MutexGuard<'_, Lru> {
        self.lru.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn fetch(&mut self, offset: u64, size: u64, digest: &[u8; 32], tile: u32, dir: bool) -> Result<Entry, (i32, String)> {
        let hit = self.lru().get(offset);
        if let Some(e) = hit {
            self.hits += 1;
            return Ok(e);
        }
        let mut buf = vec![0u8; size as usize];
        read_at(&self.file, offset, &mut buf).map_err(|e| (IO, format!("cannot read snap page for tile {tile}: {e}")))?;
        if self.drop_cache && fadvise::drop(&self.file, offset, size) {
            self.drops += 1;
        }
        if &sha256::digest(&buf) != digest {
            return Err((CHECKSUM, format!("snap page for tile {tile}: SHA-256 mismatch")));
        }
        self.reads += 1;
        self.bytes_read += size;
        let entry = if dir {
            Entry::Dir(Arc::new(Directory::parse(&buf, tile, self.file_len).map_err(|e| (FORMAT, e))?))
        } else {
            Entry::Block(Arc::new(Block::parse(&buf, tile).map_err(|e| (FORMAT, e))?))
        };
        let mut lru = self.lru();
        if let Some(e) = lru.get(offset) {
            return Ok(e); // another reader of this LRU cached it meanwhile: keep one copy
        }
        lru.put(offset, entry.clone(), size);
        Ok(entry)
    }

    /// Steps 1-2 of the oracle: the owners of the 64 nearest vertices (and of K-th distance ties left out).
    fn collect(&mut self, query: SnapQuery) -> Result<Pending, (i32, String)> {
        let k = [query.k0, query.k1];
        let q = [query.lat * k[0], query.lon * k[1]];
        let r_max = query.r_max;
        let mut tiles: Vec<(f64, u32)> = Vec::new();
        for (t, e) in self.extents.iter().enumerate() {
            if e.iter().all(|v| v.is_finite()) {
                let d = num::box_distance(e, q, k);
                if d.is_finite() && !above(d, r_max) {
                    tiles.push((d, t as u32));
                }
            }
        }
        tiles.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
        let mut heap: BinaryHeap<Dist> = BinaryHeap::with_capacity(K_NEAREST + 1);
        let mut points: Vec<(f64, u32, u32, u64)> = Vec::new(); // (d, tile, local, edge_key)
        let mut details: HashMap<(u32, u32), Detail> = HashMap::new();
        let kth = |heap: &BinaryHeap<Dist>| if heap.len() >= K_NEAREST { heap.peek().unwrap().0 } else { f64::INFINITY };
        let mut blocks: Vec<(f64, usize)> = Vec::new();
        for &(td, tile) in &tiles {
            if above(td, kth(&heap)) {
                break;
            }
            let dref = self.dirs[tile as usize];
            let Entry::Dir(dir) = self.fetch(dref.offset, dref.size, &dref.digest, tile, true)? else { unreachable!() };
            blocks.clear();
            for (i, b) in dir.bounds.iter().enumerate() {
                let d = num::box_distance(b, q, k);
                if !above(d, r_max) {
                    blocks.push((d, i));
                }
            }
            blocks.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
            for &(bd, i) in &blocks {
                if above(bd, r_max.min(kth(&heap))) {
                    break;
                }
                let Entry::Block(block) = self.fetch(dir.offsets[i], dir.sizes[i], &dir.digests[i], tile, false)? else {
                    unreachable!()
                };
                for g in 0..block.group_piece.len() {
                    let gd = num::box_distance(&block.group_box[g], q, k);
                    if !(gd <= r_max) || above(gd, kth(&heap)) {
                        continue; // the radius cap is exact (an edge box farther than r_max is excluded)
                    }
                    for e in block.group_edge[g] as usize..block.group_edge[g + 1] as usize {
                        block.geometry(g, block.edge_rev[e], &mut self.geo);
                        num::densify(&self.geo, block.group_length[g], self.fma, &mut self.cum, &mut self.verts);
                        let owner = (tile, block.edge_local[e]);
                        let mut kept = false;
                        for v in &self.verts {
                            let (dx, dy) = (v[0] * k[0] - q[0], v[1] * k[1] - q[1]);
                            let d = (dx * dx + dy * dy).sqrt();
                            if heap.len() < K_NEAREST {
                                heap.push(Dist(d));
                            } else if d < heap.peek().unwrap().0 {
                                heap.pop();
                                heap.push(Dist(d));
                            }
                            if d <= kth(&heap) {
                                points.push((d, owner.0, owner.1, block.edge_key[e]));
                                kept = true;
                            }
                        }
                        if kept && !details.contains_key(&owner) {
                            details.insert(
                                owner,
                                Detail {
                                    key: block.edge_key[e],
                                    cls: block.edge_cls[e],
                                    flags: block.edge_flags[e],
                                    piece: block.group_piece[g],
                                    block: block.clone(),
                                    group: g as u32,
                                    rev: block.edge_rev[e],
                                },
                            );
                        }
                    }
                }
            }
        }
        if points.is_empty() {
            return Err((NO_ROAD, String::new()));
        }
        // the K nearest, with an explicit rule for an exact tie at the K-th distance (snap.py, step 1)
        let cut = kth(&heap);
        points.retain(|p| p.0 <= cut);
        let mut extra: Vec<(u32, u32)> = Vec::new();
        let mut selected: Vec<(u32, u32)> = Vec::with_capacity(points.len());
        if points.len() > K_NEAREST {
            let mut at: Vec<usize> = Vec::new();
            for (i, p) in points.iter().enumerate() {
                if p.0 < cut {
                    selected.push((p.1, p.2));
                } else if p.0 == cut {
                    at.push(i);
                }
            }
            let need = K_NEAREST - selected.len();
            if at.len() > need {
                at.sort_by_key(|&i| points[i].3); // stable, by edge key
                for &i in &at[..need] {
                    selected.push((points[i].1, points[i].2));
                }
                let mut inside: Vec<(u32, u32)> = selected.clone();
                inside.sort_unstable();
                inside.dedup();
                for &i in &at[need..] {
                    let o = (points[i].1, points[i].2);
                    if inside.binary_search(&o).is_err() {
                        extra.push(o);
                    }
                }
                extra.sort_unstable();
                extra.dedup();
            } else {
                selected.extend(at.iter().map(|&i| (points[i].1, points[i].2)));
            }
        } else {
            selected.extend(points.iter().map(|p| (p.1, p.2)));
        }
        selected.sort_unstable();
        selected.dedup();
        details.retain(|o, _| selected.binary_search(o).is_ok() || extra.binary_search(o).is_ok());
        let n_owners = selected.len();
        selected.extend_from_slice(&extra);
        Ok(Pending { query, q, k, members: selected, n_owners, details })
    }

    /// Steps 2-4: admissible candidates in the oracle's order, hysteresis walk, tie flag, winner's edges.
    fn resolve(&mut self, pending: &Pending, ranks: Option<&[u32]>) -> Result<SnapAnswer, (i32, String)> {
        let query = pending.query;
        let (q, k) = (pending.q, pending.k);
        let mut cands: Vec<Option<Cand>> = Vec::with_capacity(pending.members.len());
        for (m, owner) in pending.members.iter().enumerate() {
            let det = &pending.details[owner];
            if query.allow_highway == 0 && !(i32::from(det.cls) > query.trunk && (det.flags & query.link) == 0) {
                cands.push(None);
                continue;
            }
            det.block.geometry(det.group as usize, det.rev, &mut self.geo);
            let (d, _frac, p) = num::project(&self.geo, q, k, None, &mut self.seg);
            if d > query.r_max {
                cands.push(None);
                continue;
            }
            let order = match ranks {
                Some(r) => u64::from(r[m]),
                None => det.key,
            };
            cands.push(Some(Cand { d, order, key: det.key, piece: det.piece, member: m, p }));
        }
        // resolve(members) -> (winner, same-piece candidates in order, all candidates in order)
        let resolve = |members: &[usize]| -> Option<(Cand, Vec<Cand>, Vec<Cand>)> {
            let mut cs: Vec<Cand> = members.iter().filter_map(|&m| cands[m].clone()).collect();
            if cs.is_empty() {
                return None;
            }
            cs.sort_by_key(|c| c.order);
            let mut win = cs[0].clone();
            for c in &cs[1..] {
                if c.d < win.d - HYSTERESIS_M {
                    win = c.clone();
                }
            }
            let same: Vec<Cand> = cs.iter().filter(|c| c.piece == win.piece).cloned().collect();
            Some((win, same, cs))
        };
        let owners: Vec<usize> = (0..pending.n_owners).collect();
        let extra: Vec<usize> = (pending.n_owners..pending.members.len()).collect();
        let Some((win, same, cs)) = resolve(&owners) else {
            return Err((NO_ROAD, String::new()));
        };
        let best = cs.iter().map(|c| c.d).fold(f64::INFINITY, |a, b| if b < a { b } else { a });
        let mut near: Vec<u64> = cs.iter().filter(|c| c.d <= best + HYSTERESIS_M).map(|c| c.piece).collect();
        near.sort_unstable();
        near.dedup();
        let mut tie = query.ordered == 0 && near.len() > 1;
        if !extra.is_empty() && !tie {
            let shape = |r: Option<(Cand, Vec<Cand>, Vec<Cand>)>| {
                r.map(|(w, s, _)| (w.piece, s.iter().map(|c| c.key).collect::<Vec<u64>>()))
            };
            let want = Some((win.piece, same.iter().map(|c| c.key).collect::<Vec<u64>>()));
            let mut variants: Vec<Vec<usize>> = extra.iter().map(|&x| [owners.as_slice(), &[x]].concat()).collect();
            if extra.len() > 1 {
                variants.push([owners.as_slice(), extra.as_slice()].concat());
            }
            tie = variants.iter().any(|v| shape(resolve(v)) != want);
        }
        self.edges.clear();
        for c in &same {
            let owner = pending.members[c.member];
            let det = &pending.details[&owner];
            det.block.geometry(det.group as usize, det.rev, &mut self.geo);
            let (_d, frac, _p) = num::project(&self.geo, q, k, Some(win.p), &mut self.seg);
            self.edges.push(SnapEdge { tile: owner.0, local: owner.1, key: c.key, frac });
        }
        Ok(SnapAnswer {
            lat: win.p[0] / k[0],
            lon: win.p[1] / k[1],
            dist_m: win.d,
            piece_key: win.piece,
            n_edges: self.edges.len() as u32,
            tie: u32::from(tie),
            n_owners: pending.n_owners as u32,
            n_extra: (pending.members.len() - pending.n_owners) as u32,
        })
    }

    pub fn query(&mut self, query: SnapQuery) -> Result<(i32, SnapAnswer), (i32, String)> {
        self.pending = None;
        let pending = self.collect(query)?;
        if query.ordered != 0 {
            let answer = SnapAnswer {
                n_owners: pending.n_owners as u32,
                n_extra: (pending.members.len() - pending.n_owners) as u32,
                ..SnapAnswer::default()
            };
            self.pending = Some(pending);
            return Ok((NEED_RANKS, answer));
        }
        Ok((OK, self.resolve(&pending, None)?))
    }

    pub fn resolve_ranked(&mut self, ranks: &[u32]) -> Result<SnapAnswer, (i32, String)> {
        let pending = self.pending.take().ok_or((INVALID, "no pending snap".to_string()))?;
        if ranks.len() != pending.members.len() {
            return Err((INVALID, "rank count does not match the snap candidates".into()));
        }
        self.resolve(&pending, Some(ranks))
    }
}

// ------------------------------------------------------------------------------------------------ C ABI
/// Thread-safe handle: every call locks it (calls are made with the GIL released).
pub struct Handle(Mutex<Snapper>);

fn guarded(call: impl FnOnce() -> i32) -> i32 {
    catch_unwind(AssertUnwindSafe(call)).unwrap_or(INVALID)
}

fn finish(s: &mut Snapper, r: Result<(i32, SnapAnswer), (i32, String)>, answer: *mut SnapAnswer, out: *mut SnapEdge, cap: usize) -> i32 {
    match r {
        Ok((status, a)) => {
            unsafe { *answer = a };
            if status == OK {
                if s.edges.len() > cap {
                    return BUFFER;
                }
                if !s.edges.is_empty() {
                    unsafe { slice::from_raw_parts_mut(out, s.edges.len()) }.copy_from_slice(&s.edges);
                }
            }
            status
        }
        Err((code, msg)) => {
            s.error = msg;
            code
        }
    }
}

/// # Safety
/// `path` holds `path_len` bytes (UTF-8 on Windows, raw bytes elsewhere); `dirs` and `extents` (4 per tile)
/// hold `tiles` entries. Writes a new handle only on success.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_open(
    path: *const u8,
    path_len: usize,
    tiles: usize,
    dirs: *const DirRef,
    extents: *const f64,
    budget: u64,
    fma: i32,
    drop_cache: i32,
    handle: *mut *mut Handle,
) -> i32 {
    guarded(|| {
        let raw = slice::from_raw_parts(path, path_len);
        #[cfg(unix)]
        let path = {
            use std::os::unix::ffi::OsStrExt;
            std::path::PathBuf::from(std::ffi::OsStr::from_bytes(raw))
        };
        #[cfg(not(unix))]
        let path = match std::str::from_utf8(raw) {
            Ok(s) => std::path::PathBuf::from(s),
            Err(_) => return INVALID,
        };
        let dirs = if tiles == 0 { vec![] } else { slice::from_raw_parts(dirs, tiles).to_vec() };
        let extents = if tiles == 0 {
            vec![]
        } else {
            slice::from_raw_parts(extents, 4 * tiles).chunks_exact(4).map(|c| [c[0], c[1], c[2], c[3]]).collect()
        };
        match Snapper::open(&path, dirs, extents, budget, fma != 0, drop_cache != 0) {
            Ok(s) => {
                *handle = Box::into_raw(Box::new(Handle(Mutex::new(s))));
                OK
            }
            Err(_) => IO,
        }
    })
}

/// A new handle on the sidecar of `other` that shares its block LRU (budget, entries) and file (`Snapper::share`);
/// both handles stay valid and are freed independently.
///
/// # Safety
/// `other` is a valid handle; writes a new handle only on success.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_open_shared(other: *mut Handle, handle: *mut *mut Handle) -> i32 {
    guarded(|| {
        if other.is_null() || handle.is_null() {
            return INVALID;
        }
        let s = match (*other).0.lock() {
            Ok(s) => s,
            Err(_) => return INVALID,
        };
        *handle = Box::into_raw(Box::new(Handle(Mutex::new(s.share()))));
        OK
    })
}

/// # Safety
/// `handle` came from `opennav_snap_v2_open` and is not used afterwards.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_free(handle: *mut Handle) {
    if !handle.is_null() {
        drop(Box::from_raw(handle));
    }
}

/// One snap. Returns OK (answer and `answer.n_edges` edges written), NEED_RANKS (call `owners`, then
/// `resolve` with the monolithic edge order of each), BUFFER (more than `cap` edges: call `edges`), or an
/// error (NO_ROAD, CHECKSUM, FORMAT, IO; `error` has the message).
///
/// # Safety
/// Valid handle, query and answer; `out` has room for `cap` edges.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_query(
    handle: *mut Handle,
    query: *const SnapQuery,
    answer: *mut SnapAnswer,
    out: *mut SnapEdge,
    cap: usize,
) -> i32 {
    guarded(|| {
        let mut s = match (*handle).0.lock() {
            Ok(s) => s,
            Err(_) => return INVALID,
        };
        let r = s.query(*query);
        finish(&mut s, r, answer, out, cap)
    })
}

/// The pending snap's members: its owners, then the owners of K-th distance ties left out (`n_extra`).
///
/// # Safety
/// Valid handle; `out` has room for `cap` pairs.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_owners(handle: *mut Handle, out: *mut [u32; 2], cap: usize) -> i32 {
    guarded(|| {
        let s = match (*handle).0.lock() {
            Ok(s) => s,
            Err(_) => return INVALID,
        };
        let Some(p) = &s.pending else { return INVALID };
        if p.members.len() > cap {
            return BUFFER;
        }
        for (i, &(t, l)) in p.members.iter().enumerate() {
            *out.add(i) = [t, l];
        }
        OK
    })
}

/// # Safety
/// Valid handle; `ranks` holds `n` values (one per member, in `owners` order); `out` has room for `cap` edges.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_resolve(
    handle: *mut Handle,
    ranks: *const u32,
    n: usize,
    answer: *mut SnapAnswer,
    out: *mut SnapEdge,
    cap: usize,
) -> i32 {
    guarded(|| {
        let mut s = match (*handle).0.lock() {
            Ok(s) => s,
            Err(_) => return INVALID,
        };
        let ranks = if n == 0 { &[][..] } else { slice::from_raw_parts(ranks, n) };
        let r = s.resolve_ranked(ranks).map(|a| (OK, a));
        finish(&mut s, r, answer, out, cap)
    })
}

/// The last answer's edges (after BUFFER).
///
/// # Safety
/// Valid handle; `out` has room for `cap` edges.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_edges(handle: *mut Handle, out: *mut SnapEdge, cap: usize) -> i32 {
    guarded(|| {
        let s = match (*handle).0.lock() {
            Ok(s) => s,
            Err(_) => return INVALID,
        };
        if s.edges.len() > cap {
            return BUFFER;
        }
        if !s.edges.is_empty() {
            slice::from_raw_parts_mut(out, s.edges.len()).copy_from_slice(&s.edges);
        }
        OK
    })
}

/// The last error message (UTF-8, truncated to `cap`); returns its full length.
///
/// # Safety
/// Valid handle; `out` has room for `cap` bytes.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_error(handle: *mut Handle, out: *mut u8, cap: usize) -> usize {
    match (*handle).0.lock() {
        Ok(s) => {
            let b = s.error.as_bytes();
            let n = b.len().min(cap);
            if n > 0 {
                slice::from_raw_parts_mut(out, n).copy_from_slice(&b[..n]);
            }
            b.len()
        }
        Err(_) => 0,
    }
}

/// Cache counters: resident bytes, hits, reads, bytes read, evictions, cached entries, budget, page drops.
///
/// # Safety
/// Valid handle; `out` has room for 8 values.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_stats(handle: *mut Handle, out: *mut u64) -> i32 {
    guarded(|| {
        let s = match (*handle).0.lock() {
            Ok(s) => s,
            Err(_) => return INVALID,
        };
        let l = s.lru();
        let v = [l.resident, s.hits, s.reads, s.bytes_read, l.evictions, l.map.len() as u64, l.budget, s.drops];
        slice::from_raw_parts_mut(out, 8).copy_from_slice(&v);
        OK
    })
}

/// `snap.densify` (for the self-check and tests). Writes `*n` points if they fit in `cap`, else BUFFER.
///
/// # Safety
/// `geo` holds `m` (lat, lon) pairs; `out` has room for `cap` pairs.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_densify(
    geo: *const [f64; 2],
    m: usize,
    length_m: f64,
    fma: i32,
    out: *mut [f64; 2],
    cap: usize,
    n: *mut usize,
) -> i32 {
    guarded(|| {
        let geo = if m == 0 { &[][..] } else { slice::from_raw_parts(geo, m) };
        if m < 2 {
            return INVALID;
        }
        let (mut cum, mut v) = (vec![], vec![]);
        num::densify(geo, length_m, fma != 0, &mut cum, &mut v);
        *n = v.len();
        if v.len() > cap {
            return BUFFER;
        }
        slice::from_raw_parts_mut(out, v.len()).copy_from_slice(&v);
        OK
    })
}

/// `router._project` (for the self-check and tests): writes (d, frac, p0, p1). `at` may be null.
///
/// # Safety
/// `geo` holds `m >= 2` pairs; `at` is null or 2 values; `out` has room for 4 values.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_project(
    geo: *const [f64; 2],
    m: usize,
    q0: f64,
    q1: f64,
    k0: f64,
    k1: f64,
    at: *const f64,
    out: *mut f64,
) -> i32 {
    guarded(|| {
        if m < 2 {
            return INVALID;
        }
        let geo = slice::from_raw_parts(geo, m);
        let at = if at.is_null() { None } else { Some([*at, *at.add(1)]) };
        let (d, frac, p) = num::project(geo, [q0, q1], [k0, k1], at, &mut vec![]);
        slice::from_raw_parts_mut(out, 4).copy_from_slice(&[d, frac, p[0], p[1]]);
        OK
    })
}

/// `snap.box_distances` of one box (for tests).
///
/// # Safety
/// `bbox` holds 4 values.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_box_distance(bbox: *const f64, q0: f64, q1: f64, k0: f64, k1: f64) -> f64 {
    let b = slice::from_raw_parts(bbox, 4);
    num::box_distance(&[b[0], b[1], b[2], b[3]], [q0, q1], [k0, k1])
}

/// SHA-256 (for tests).
///
/// # Safety
/// `data` holds `len` bytes; `out` has room for 32.
#[no_mangle]
pub unsafe extern "C" fn opennav_snap_v2_sha256(data: *const u8, len: usize, out: *mut u8) {
    let data = if len == 0 { &[][..] } else { slice::from_raw_parts(data, len) };
    slice::from_raw_parts_mut(out, 32).copy_from_slice(&sha256::digest(data));
}

#[cfg(test)]
mod tests {
    use super::*;

    fn hex(b: &[u8]) -> String {
        b.iter().map(|x| format!("{x:02x}")).collect()
    }

    #[test]
    fn sha256_known_vectors() {
        assert_eq!(hex(&sha256::digest(b"")), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
        assert_eq!(hex(&sha256::digest(b"abc")), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        let long = b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq";
        assert_eq!(hex(&sha256::digest(long)), "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1");
        let million = vec![b'a'; 1_000_000];
        assert_eq!(hex(&sha256::digest(&million)), "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0");
        // the accelerated path (when this CPU has it) equals the portable one at every length
        let data: Vec<u8> = (0..5000u32).map(|i| (i.wrapping_mul(2654435761) >> 13) as u8).collect();
        for n in 0..300 {
            assert_eq!(sha256::digest_with(&data[..n], false), sha256::digest(&data[..n]));
        }
        assert_eq!(sha256::digest_with(&data, false), sha256::digest(&data));
    }

    #[test]
    fn python_floor_division() {
        assert_eq!(num::py_floordiv(100.0, 25.0), 4.0);
        assert_eq!(num::py_floordiv(99.99, 25.0), 3.0);
        assert_eq!(num::py_floordiv(0.0, 25.0), 0.0);
        // just below a multiple (CPython: 49.99999999999999 // 25 == 1.0)
        let a = f64::from_bits(50.0f64.to_bits() - 1);
        assert_eq!(num::py_floordiv(a, 25.0), 1.0);
    }

    #[test]
    fn pairwise_sum_blocks() {
        let a: Vec<f64> = (0..300).map(|i| 1.0 / (i as f64 + 1.0)).collect();
        let s = num::np_sum(&a);
        let naive: f64 = a.iter().sum();
        assert!((s - naive).abs() < 1e-12);
        assert_eq!(num::np_sum(&[]), 0.0);
    }

    #[test]
    fn densify_keeps_dense_edges_and_ends() {
        let geo = [[33.0, -84.0], [33.001, -84.0]];
        let (mut c, mut v) = (vec![], vec![]);
        num::densify(&geo, 50.0, false, &mut c, &mut v);
        assert_eq!(v, geo);
        num::densify(&geo, 110.0, false, &mut c, &mut v);
        assert_eq!(v.len(), 6);
        assert_eq!(v[0], geo[0]);
        assert_eq!(v[5], geo[1]);
    }

    #[test]
    fn projection_on_a_segment() {
        let geo = [[0.0, 0.0], [0.0, 1.0], [0.0, 2.0]];
        let (d, frac, p) = num::project(&geo, [1.0, 0.5], [1.0, 1.0], None, &mut vec![]);
        assert_eq!(d, 1.0);
        assert_eq!(frac, 0.25);
        assert_eq!(p, [0.0, 0.5]);
    }
}
