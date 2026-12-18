//! The lower-bound graph of the tiled search (`BoundsGraph`): per tile, groups of incoming ghost slots and
//! the cheapest crossing from each group into the groups of the neighbouring tiles, settled backwards from the
//! target by the query (`transit.rs`). Optional per-group landmark distances (ALT) make that settle
//! goal-directed, and optional traffic deltas tighten the bound for the query's departure time (see
//! `BoundsGraph::traffic`).

use crate::transit::{status, INVALID};
use std::collections::BinaryHeap;
use std::slice;

/// Arc weights of the bound graph: the lower bounds as stored (`F64`), or each rounded down to the next `f32`
/// (`F32`, a weaker but still valid lower bound; see `BoundsGraph::compact`).
pub(crate) enum BoundWeights {
    F64(Vec<f64>),
    F32(Vec<f32>),
}

impl BoundWeights {
    fn bytes(&self) -> usize {
        match self {
            BoundWeights::F64(v) => v.capacity() * 8,
            BoundWeights::F32(v) => v.capacity() * 4,
        }
    }
}

/// The largest `f32` that is not above `w` (`w` finite, >= 0).
#[inline]
pub(crate) fn f32_floor(w: f64) -> f32 {
    let f = w as f32; // round to nearest
    if (f as f64) > w {
        // f > w >= 0, so f > 0 and the next f32 down is one ulp below (bit pattern minus one)
        f32::from_bits(f.to_bits() - 1)
    } else {
        f
    }
}

pub struct BoundsGraph {
    pub(crate) n_groups: usize,
    pub(crate) sizes: Vec<[u32; 2]>,
    pub(crate) ghost_base: Vec<usize>,
    pub(crate) lookup: Vec<i32>,
    pub(crate) indptr: Vec<i32>,
    pub(crate) indices: Vec<i32>,
    pub(crate) data: BoundWeights,
    /// Optional landmark (ALT) table: per group `2 * lm_count` values in units of `1 / LM_SCALE` seconds,
    /// `[d(L_0 -> g) .. d(L_k -> g), d(g -> L_0) .. d(g -> L_k)]` on the *forward* bound graph (crossing
    /// direction), computed on weights rounded down to that grid and capped at `u32::MAX`. See `landmarks`.
    pub(crate) lm_count: usize,
    pub(crate) lm: Vec<u32>,
    /// Optional traffic deltas (see `TrafficDeltas`): with them a query at a traffic minute uses tighter arc
    /// weights `data + l1 * d1 + l2 * d2` (never below `data`, so the landmark table stays consistent).
    pub(crate) traffic: Option<TrafficDeltas>,
}

/// Traffic deltas of a bound graph (WP-B). A traffic point is `p = (alpha, beta)` (`alpha = am + pm`,
/// `beta = am - pm`, as `peak_scalars`); every traffic weight of the search is a function `w(p)`.
///
/// Why they are lower bounds. For an arc `u <- v` crossing tile `T`, `data` holds `F(0)`, where `F(p)` is the
/// cheapest in-tile path at `p` from a ghost of group `v` to an exit into group `u` (rounded down). Tiles with
/// deltas have an exact affine transit core: over the convex hull `H` of every traffic point each core arc is
/// `c0 + alpha * ca + beta * cb`, so `F`, a minimum of sums of affine functions, is *concave* on `H`. The prepare
/// step stored `dk = F(Vk) - F(0)` (rounded down, >= 0) for two traffic points `V1`, `V2` (the weekday AM and PM
/// peaks; `0`, the free-flow point, is the third). For `p = l1 * V1 + l2 * V2` with `l1, l2 >= 0` and
/// `l1 + l2 <= 1` (inside the triangle `0, V1, V2`, which lies in `H`), concavity gives
/// `F(p) >= (1 - l1 - l2) F(0) + l1 F(V1) + l2 F(V2) = F(0) + l1 d1 + l2 d2`.
///
/// Deltas are kept only for cores whose arcs are all monotone along the cone `C = {(da, db): da >= dw |db|}`
/// (`|cb| <= dw * ca` per arc, `dw` = `dir_weight`): there `F(p) >= F(q)` whenever `p - q` is in `C`. Every
/// traffic point is in `C` (`am, pm >= 0`), so a point `p` outside the triangle is bounded through a point
/// `q = l1 V1 + l2 V2` inside it with `p - q` in `C` (see `lambda`), and `l = 0` (the free-flow weights, a bound at
/// every minute) is always valid. Arcs without deltas keep their stored bound at every minute.
pub(crate) struct TrafficDeltas {
    /// `(alpha, beta)` of `V1` and `V2`.
    v: [[f64; 2]; 2],
    dir_weight: f64,
    /// Per group: 1 when the crossings out of it (reverse arcs `u <- v` with this `v`) carry deltas.
    source: Vec<u8>,
    /// Per reverse row `u` (`n_groups + 1` values): index into `d` of the row's first delta.
    row_off: Vec<u32>,
    /// `(d1, d2)` of every arc whose source group is flagged, in reverse-CSR order.
    d: Vec<[f32; 2]>,
}

impl TrafficDeltas {
    fn bytes(&self) -> usize {
        self.source.capacity() + self.row_off.capacity() * 4 + self.d.capacity() * 8
    }

    /// `(l1, l2)` for the traffic point `(alpha, beta)`: `l1, l2 >= 0`, `l1 + l2 <= 1` and
    /// `(alpha, beta) - l1 V1 - l2 V2` in the cone `C`, so `data + l1 d1 + l2 d2` bounds every arc at that
    /// point. `(0, 0)` when no such pair is found (always valid). Deterministic: a function of its inputs.
    pub(crate) fn lambda(&self, alpha: f64, beta: f64) -> (f64, f64) {
        let dw = self.dir_weight;
        let in_cone = |a: f64, b: f64| a.is_finite() && b.is_finite() && a - dw * b.abs() >= 0.0;
        if !in_cone(alpha, beta) || (alpha == 0.0 && beta == 0.0) {
            return (0.0, 0.0);
        }
        // a margin so that rounding in the check below cannot admit a point just outside the cone
        const SHRINK: f64 = 1.0 - 1e-9;
        let [[a1, b1], [a2, b2]] = self.v;
        let ok = |l1: f64, l2: f64| {
            l1 >= 0.0 && l2 >= 0.0 && l1 + l2 <= 1.0 && in_cone(alpha - l1 * a1 - l2 * a2, beta - l1 * b1 - l2 * b2)
        };
        // 1. barycentric coordinates of the point (scaled down onto the triangle when beyond its far edge)
        let det = a1 * b2 - b1 * a2;
        if det != 0.0 && det.is_finite() {
            let l1 = (alpha * b2 - beta * a2) / det;
            let l2 = (a1 * beta - b1 * alpha) / det;
            if l1 >= 0.0 && l2 >= 0.0 {
                let scale = SHRINK / (l1 + l2).max(1.0);
                let (l1, l2) = (l1 * scale, l2 * scale);
                if ok(l1, l2) {
                    return (l1, l2);
                }
            }
        }
        // 2. the point is outside the cone spanned by V1 and V2: the largest multiple of one vertex below it
        let along = |a: f64, b: f64| -> f64 {
            // largest t in [0, 1] with (alpha - t a) >= dw |beta - t b| (both sides linear in t)
            let mut t = 1.0f64;
            for (g0, slope) in [(alpha - dw * beta, a - dw * b), (alpha + dw * beta, a + dw * b)] {
                if slope > 0.0 {
                    t = t.min(g0 / slope);
                } else if g0 < 0.0 {
                    return 0.0;
                }
            }
            (t * SHRINK).max(0.0)
        };
        let (t1, t2) = (along(a1, b1), along(a2, b2));
        let (l1, l2) = if t1 >= t2 { (t1, 0.0) } else { (0.0, t2) };
        if l1 + l2 > 0.0 && ok(l1, l2) {
            (l1, l2)
        } else {
            (0.0, 0.0)
        }
    }

    /// The deltas of reverse row `u`: `(first delta index)`; advance it once per arc whose source is flagged.
    #[inline]
    pub(crate) fn row(&self, u: usize) -> usize {
        self.row_off[u] as usize
    }

    #[inline]
    pub(crate) fn flagged(&self, v: usize) -> bool {
        self.source[v] != 0
    }

    #[inline]
    pub(crate) fn delta(&self, j: usize, l1: f64, l2: f64) -> f64 {
        let [d1, d2] = self.d[j];
        l1 * d1 as f64 + l2 * d2 as f64
    }
}

impl BoundsGraph {
    pub(crate) fn from_slices(
        n_groups: usize,
        sizes: &[[u32; 2]],
        lookup: &[i32],
        indptr: &[i32],
        indices: &[i32],
        data: &[f64],
    ) -> Result<Self, i32> {
        if indptr.len() != n_groups + 1 || indices.len() != data.len() {
            return Err(INVALID);
        }
        let mut ghost_base = Vec::with_capacity(sizes.len());
        let mut total = 0usize;
        for &[_, g] in sizes {
            ghost_base.push(total);
            total += g as usize;
        }
        if total != lookup.len() {
            return Err(INVALID);
        }
        for &grp in lookup {
            if grp < 0 || grp as usize >= n_groups {
                return Err(INVALID);
            }
        }
        for &idx in indices {
            if idx < 0 || idx as usize >= n_groups {
                return Err(INVALID);
            }
        }
        if data.iter().any(|w| !(*w >= 0.0) || !w.is_finite()) {
            return Err(INVALID); // the lazy settle relies on non-negative finite weights
        }
        Ok(Self {
            n_groups,
            sizes: sizes.to_vec(),
            ghost_base,
            lookup: lookup.to_vec(),
            indptr: indptr.to_vec(),
            indices: indices.to_vec(),
            data: BoundWeights::F64(data.to_vec()),
            lm_count: 0,
            lm: Vec::new(),
            traffic: None,
        })
    }

    /// Attach traffic deltas (see `TrafficDeltas`): `source` flags the groups whose crossings carry deltas,
    /// and `d1`, `d2` hold one value per arc with a flagged source, in reverse-CSR order (finite, >= 0).
    /// `v` are the two traffic vertices `(alpha, beta)` they were computed at, `dir_weight` the cone of
    /// monotone directions. Call before any query uses the graph.
    pub(crate) fn set_traffic(
        &mut self,
        v: [[f64; 2]; 2],
        dir_weight: f64,
        source: &[u8],
        d1: &[f64],
        d2: &[f64],
    ) -> Result<(), i32> {
        let n = self.n_groups;
        if source.len() != n || d1.len() != d2.len() || !(0.0..=1.0).contains(&dir_weight) {
            return Err(INVALID);
        }
        for [a, b] in v {
            if !(a.is_finite() && b.is_finite() && a - dir_weight * b.abs() >= 0.0) {
                return Err(INVALID); // a vertex outside the cone of traffic points
            }
        }
        let mut row_off = Vec::with_capacity(n + 1);
        let mut count = 0usize;
        for u in 0..n {
            row_off.push(u32::try_from(count).map_err(|_| INVALID)?);
            let (lo, hi) = (self.indptr[u] as usize, self.indptr[u + 1] as usize);
            count += self.indices[lo..hi].iter().filter(|&&g| source[g as usize] != 0).count();
        }
        row_off.push(u32::try_from(count).map_err(|_| INVALID)?);
        if count != d1.len() {
            return Err(INVALID);
        }
        let mut d = Vec::with_capacity(count);
        for (&x, &y) in d1.iter().zip(d2) {
            if !(x >= 0.0 && y >= 0.0 && x.is_finite() && y.is_finite()) {
                return Err(INVALID);
            }
            d.push([f32_floor(x), f32_floor(y)]);
        }
        self.traffic = Some(TrafficDeltas {
            v,
            dir_weight,
            source: source.to_vec(),
            row_off,
            d,
        });
        Ok(())
    }

    /// Store the arc weights as `f32`, each rounded *down* (`f32_floor`): every weight stays a lower bound of
    /// the one stored, so every settled distance stays a valid lower bound and the search stays exact. Half the
    /// bytes of the weights. Kept as `f64` (returns false) if some weight's floor would fall below the landmark
    /// grid's floor of it (`floor(w * LM_SCALE) / LM_SCALE`, which the landmark table was built on): the landmark
    /// potential stays consistent only for weights at least that. That cannot happen below 2^20 s.
    pub(crate) fn compact(&mut self) -> bool {
        let BoundWeights::F64(data) = &self.data else {
            return true;
        };
        let mut out = Vec::with_capacity(data.len());
        for &w in data {
            let f = f32_floor(w);
            if (f as f64) < (w * LM_SCALE).floor() / LM_SCALE {
                return false;
            }
            out.push(f);
        }
        self.data = BoundWeights::F32(out);
        true
    }

    /// Heap bytes held by this graph (its arrays and the landmark table).
    fn bytes(&self) -> usize {
        self.sizes.capacity() * 8
            + self.ghost_base.capacity() * std::mem::size_of::<usize>()
            + self.lookup.capacity() * 4
            + self.indptr.capacity() * 4
            + self.indices.capacity() * 4
            + self.data.bytes()
            + self.lm.capacity() * 4
            + self.traffic.as_ref().map_or(0, |t| t.bytes())
    }

    #[inline]
    pub(crate) fn group_of(&self, tile: usize, ghost: usize) -> Option<usize> {
        let base = *self.ghost_base.get(tile)?;
        if ghost >= self.sizes[tile][1] as usize {
            return None;
        }
        Some(self.lookup[base + ghost] as usize)
    }
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_graph_new_v1(
    n_groups: usize,
    sizes: *const [u32; 2],
    n_tiles: usize,
    lookup: *const i32,
    n_ghosts: usize,
    indptr: *const i32,
    indices: *const i32,
    data: *const f64,
    nnz: usize,
    out_handle: *mut *mut BoundsGraph,
) -> i32 {
    status(|| {
        let sizes_s = if n_tiles == 0 { &[] } else { slice::from_raw_parts(sizes, n_tiles) };
        let lookup_s = if n_ghosts == 0 { &[] } else { slice::from_raw_parts(lookup, n_ghosts) };
        let indptr_s = slice::from_raw_parts(indptr, n_groups + 1);
        let indices_s = if nnz == 0 { &[] } else { slice::from_raw_parts(indices, nnz) };
        let data_s = if nnz == 0 { &[] } else { slice::from_raw_parts(data, nnz) };
        let bg = BoundsGraph::from_slices(n_groups, sizes_s, lookup_s, indptr_s, indices_s, data_s)?;
        *out_handle = Box::into_raw(Box::new(bg));
        Ok(())
    })
}

/// As `opennav_tiles_bounds_graph_new_v1`; `flags` bit 0 stores the weights as rounded-down `f32`
/// (`BoundsGraph::compact`; queries only, never a landmark build). `*out_compact` says whether it did.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_graph_new_v2(
    n_groups: usize,
    sizes: *const [u32; 2],
    n_tiles: usize,
    lookup: *const i32,
    n_ghosts: usize,
    indptr: *const i32,
    indices: *const i32,
    data: *const f64,
    nnz: usize,
    flags: u32,
    out_compact: *mut u32,
    out_handle: *mut *mut BoundsGraph,
) -> i32 {
    status(|| {
        let sizes_s = if n_tiles == 0 { &[] } else { slice::from_raw_parts(sizes, n_tiles) };
        let lookup_s = if n_ghosts == 0 { &[] } else { slice::from_raw_parts(lookup, n_ghosts) };
        let indptr_s = slice::from_raw_parts(indptr, n_groups + 1);
        let indices_s = if nnz == 0 { &[] } else { slice::from_raw_parts(indices, nnz) };
        let data_s = if nnz == 0 { &[] } else { slice::from_raw_parts(data, nnz) };
        let mut bg = BoundsGraph::from_slices(n_groups, sizes_s, lookup_s, indptr_s, indices_s, data_s)?;
        let compact = flags & 1 != 0 && bg.compact();
        if !out_compact.is_null() {
            *out_compact = compact as u32;
        }
        *out_handle = Box::into_raw(Box::new(bg));
        Ok(())
    })
}

/// Attach traffic deltas to a bound graph (`BoundsGraph::set_traffic`): `n_groups` flags, `n` deltas per
/// column. Call before any query uses the graph.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_graph_set_traffic_v1(
    handle: *mut BoundsGraph,
    v1_alpha: f64,
    v1_beta: f64,
    v2_alpha: f64,
    v2_beta: f64,
    dir_weight: f64,
    source: *const u8,
    n_groups: usize,
    d1: *const f64,
    d2: *const f64,
    n: usize,
) -> i32 {
    status(|| {
        let bg = handle.as_mut().ok_or(INVALID)?;
        if n_groups != bg.n_groups {
            return Err(INVALID);
        }
        let source_s = if n_groups == 0 { &[] } else { slice::from_raw_parts(source, n_groups) };
        let d1_s = if n == 0 { &[] } else { slice::from_raw_parts(d1, n) };
        let d2_s = if n == 0 { &[] } else { slice::from_raw_parts(d2, n) };
        bg.set_traffic([[v1_alpha, v1_beta], [v2_alpha, v2_beta]], dir_weight, source_s, d1_s, d2_s)
    })
}

/// `(l1, l2)` of a traffic point for a bound graph with traffic deltas (`TrafficDeltas::lambda`); `(0, 0)`
/// without. For tests and diagnostics.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_graph_lambda_v1(
    handle: *const BoundsGraph,
    alpha: f64,
    beta: f64,
    out: *mut f64,
) -> i32 {
    status(|| {
        let bg = handle.as_ref().ok_or(INVALID)?;
        let (l1, l2) = bg.traffic.as_ref().map_or((0.0, 0.0), |t| t.lambda(alpha, beta));
        let out = slice::from_raw_parts_mut(out, 2);
        out[0] = l1;
        out[1] = l2;
        Ok(())
    })
}

/// Heap bytes held by a bound graph (arrays, landmark table); 0 for a null handle.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_graph_bytes_v1(handle: *const BoundsGraph) -> u64 {
    handle.as_ref().map_or(0, |bg| bg.bytes() as u64)
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_graph_free_v1(handle: *mut BoundsGraph) {
    if !handle.is_null() {
        drop(Box::from_raw(handle));
    }
}

// ---------------------------------------------------------------------------------------------------------
// Landmarks (ALT) for a goal-directed, still exact, bound solve.
//
// The query settles the reverse bound graph from the target. With a potential `pi(g)` that lower-bounds the
// forward bound distance from the trip's origin groups to `g`, it can settle groups in A* order
// (`dist + pi`) instead of Dijkstra order. Settled distances stay exact as long as `pi` is *consistent*
// (`pi(u) <= w + pi(v)` for every reverse arc `u -> v` of weight `w`). The landmark potential
// `max_l max(d(L_l, g) - max_o d(L_l, o), min_o d(o, L_l) - d(g, L_l))` is consistent by the triangle
// inequality of the distances it is built from. To keep that exact in floating point, the distances are
// computed in integers on weights rounded *down* to 1/LM_SCALE s (a lower-weight graph, so its triangle
// inequality implies consistency for the real weights) and capped at u32::MAX (capping keeps it too).
// ---------------------------------------------------------------------------------------------------------

/// Landmark distances are integers in units of 1/LM_SCALE seconds (a power of two: exact in f64).
const LM_SCALE: f64 = 16.0;
const LM_CAP: u64 = u32::MAX as u64;

/// Dijkstra in integers on a CSR graph; `dist` gets `u64::MAX` where unreachable.
fn int_dijkstra(indptr: &[usize], indices: &[u32], weights: &[u64], source: usize, dist: &mut Vec<u64>) {
    use std::cmp::Reverse;
    let n = indptr.len() - 1;
    dist.clear();
    dist.resize(n, u64::MAX);
    let mut heap = BinaryHeap::new();
    dist[source] = 0;
    heap.push(Reverse((0u64, source as u32)));
    while let Some(Reverse((d, u))) = heap.pop() {
        let u = u as usize;
        if d > dist[u] {
            continue;
        }
        for a in indptr[u]..indptr[u + 1] {
            let v = indices[a] as usize;
            let nd = d.saturating_add(weights[a]);
            if nd < dist[v] {
                dist[v] = nd;
                heap.push(Reverse((nd, v as u32)));
            }
        }
    }
}

impl BoundsGraph {
    /// Choose up to `count` landmarks (farthest-first, deterministic) and return `(ids, table)` with the table
    /// laid out as in `lm` (stride `2 * ids.len()`).
    pub(crate) fn build_landmarks(&self, count: usize) -> (Vec<u32>, Vec<u32>) {
        let n = self.n_groups;
        if n == 0 || count == 0 {
            return (Vec::new(), Vec::new());
        }
        // The stored CSR is the reverse graph: an arc u -> v of weight w is a crossing from v into u.
        let rev_ptr: Vec<usize> = self.indptr.iter().map(|&x| x as usize).collect();
        let rev_idx: Vec<u32> = self.indices.iter().map(|&x| x as u32).collect();
        let BoundWeights::F64(data) = &self.data else {
            return (Vec::new(), Vec::new()); // landmarks are built on the stored weights only (never compact)
        };
        let rev_w: Vec<u64> = data.iter().map(|&w| (w * LM_SCALE).floor() as u64).collect();
        let mut fwd_ptr = vec![0usize; n + 1];
        for &v in &rev_idx {
            fwd_ptr[v as usize + 1] += 1;
        }
        for i in 0..n {
            fwd_ptr[i + 1] += fwd_ptr[i];
        }
        let mut fill = fwd_ptr.clone();
        let mut fwd_idx = vec![0u32; rev_idx.len()];
        let mut fwd_w = vec![0u64; rev_idx.len()];
        for u in 0..n {
            for a in rev_ptr[u]..rev_ptr[u + 1] {
                let v = rev_idx[a] as usize;
                fwd_idx[fill[v]] = u as u32;
                fwd_w[fill[v]] = rev_w[a];
                fill[v] += 1;
            }
        }
        let (mut from, mut to) = (Vec::new(), Vec::new());
        // d(L -> g): forward graph from L; d(g -> L): reverse graph from L.
        let solve = |l: usize, from: &mut Vec<u64>, to: &mut Vec<u64>| {
            int_dijkstra(&fwd_ptr, &fwd_idx, &fwd_w, l, from);
            int_dijkstra(&rev_ptr, &rev_idx, &rev_w, l, to);
        };
        // First landmark: the group farthest (there and back) from group 0 among those it connects to both ways.
        solve(0, &mut from, &mut to);
        let mut first = 0usize;
        let mut far = 0u64;
        for g in 0..n {
            if from[g] != u64::MAX && to[g] != u64::MAX && from[g] + to[g] > far {
                far = from[g] + to[g];
                first = g;
            }
        }
        let mut ids: Vec<u32> = Vec::new();
        let mut cols: Vec<(Vec<u64>, Vec<u64>)> = Vec::new();
        // Candidates: groups strongly connected with the first landmark; `mind` is the smallest round trip to a
        // chosen landmark, and the next landmark maximises it (ties: smallest id).
        let mut mind = vec![u64::MAX; n];
        let mut connected = vec![false; n];
        let mut next = Some(first);
        while let Some(l) = next {
            solve(l, &mut from, &mut to);
            if ids.is_empty() {
                for g in 0..n {
                    connected[g] = from[g] != u64::MAX && to[g] != u64::MAX;
                }
            }
            for g in 0..n {
                if connected[g] {
                    mind[g] = mind[g].min(from[g] + to[g]);
                }
            }
            ids.push(l as u32);
            cols.push((from.clone(), to.clone()));
            next = None;
            if ids.len() < count {
                let mut best = 0u64;
                for g in 0..n {
                    if connected[g] && mind[g] > best {
                        best = mind[g];
                        next = Some(g);
                    }
                }
            }
        }
        let k = ids.len();
        let mut table = vec![0u32; n * 2 * k];
        for (i, (from, to)) in cols.iter().enumerate() {
            for g in 0..n {
                table[g * 2 * k + i] = from[g].min(LM_CAP) as u32;
                table[g * 2 * k + k + i] = to[g].min(LM_CAP) as u32;
            }
        }
        (ids, table)
    }
}

/// Build up to `count` landmarks of a bound graph. `out_ids` holds `count` values and `out_table`
/// `n_groups * 2 * count`; the first `*out_count` ids and `n_groups * 2 * *out_count` table values are written.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_landmarks_build_v1(
    handle: *const BoundsGraph,
    count: usize,
    out_ids: *mut u32,
    out_table: *mut u32,
    out_count: *mut usize,
) -> i32 {
    status(|| {
        let bg = handle.as_ref().ok_or(INVALID)?;
        let (ids, table) = bg.build_landmarks(count);
        if ids.len() > count {
            return Err(INVALID);
        }
        if !ids.is_empty() {
            slice::from_raw_parts_mut(out_ids, ids.len()).copy_from_slice(&ids);
            slice::from_raw_parts_mut(out_table, table.len()).copy_from_slice(&table);
        }
        *out_count = ids.len();
        Ok(())
    })
}

/// Attach a landmark table (`n_groups * 2 * count` values, as built above) to a bound graph. Call before any
/// query uses the graph.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_graph_set_landmarks_v1(
    handle: *mut BoundsGraph,
    count: usize,
    table: *const u32,
    len: usize,
) -> i32 {
    status(|| {
        let bg = handle.as_mut().ok_or(INVALID)?;
        if len != bg.n_groups * 2 * count || (len > 0 && table.is_null()) {
            return Err(INVALID);
        }
        bg.lm = if len == 0 { Vec::new() } else { slice::from_raw_parts(table, len).to_vec() };
        bg.lm_count = if len == 0 { 0 } else { count };
        Ok(())
    })
}

/// `a - b`, rounded down far enough that it never exceeds the exact difference of the real numbers that `a` and
/// `b` (each a rounded sum such as `dist + pot`) approximate. Exact when `b == 0`.
#[inline]
pub(crate) fn sub_down(a: f64, b: f64) -> f64 {
    if b == 0.0 {
        a
    } else {
        (a - b) - 4.0 * f64::EPSILON * (a.abs() + b.abs())
    }
}

/// Landmark potential of group `g`, cached in `pot` (NaN = not computed yet). `a[l]` is the largest
/// `d(L_l -> o)` and `b[l]` the smallest `d(o -> L_l)` over the origin groups `o`.
#[inline]
pub(crate) fn landmark_potential(
    pot: &mut [f64],
    touched: &mut Vec<u32>,
    lm: &[u32],
    k: usize,
    a: &[i64],
    b: &[i64],
    g: usize,
) -> f64 {
    let p = pot[g];
    if !p.is_nan() {
        return p;
    }
    touched.push(g as u32);
    let row = &lm[g * 2 * k..(g + 1) * 2 * k];
    let mut best = 0i64;
    for l in 0..k {
        best = best.max(row[l] as i64 - a[l]).max(b[l] - row[k + l] as i64);
    }
    let p = best as f64 / LM_SCALE;
    pot[g] = p;
    p
}


#[cfg(test)]
mod tests {
    use super::*;

    /// Two groups in one tile, two arcs (`0 <- 1`, `1 <- 0`).
    fn graph() -> BoundsGraph {
        BoundsGraph::from_slices(2, &[[0, 2]], &[0, 1], &[0, 1, 2], &[1, 0], &[10.0, 20.0]).unwrap()
    }

    const V: [[f64; 2]; 2] = [[1.05, 1.05], [1.25, -0.95]];
    const DW: f64 = 0.72;

    #[test]
    fn set_traffic_checks_its_inputs() {
        let mut bg = graph();
        // group 1 flagged: one arc (row 0) has a delta
        assert_eq!(bg.set_traffic(V, DW, &[0, 1], &[1.0, 2.0], &[0.0, 0.0]), Err(INVALID));
        assert_eq!(bg.set_traffic(V, DW, &[0, 1], &[-1.0], &[0.0]), Err(INVALID));
        assert_eq!(bg.set_traffic(V, DW, &[0, 1, 0], &[1.0], &[0.0]), Err(INVALID));
        assert_eq!(bg.set_traffic([[0.1, 1.0], V[1]], DW, &[0, 1], &[1.0], &[0.0]), Err(INVALID)); // outside the cone
        assert_eq!(bg.set_traffic(V, 1.5, &[0, 1], &[1.0], &[0.0]), Err(INVALID));
        let before = bg.bytes();
        bg.set_traffic(V, DW, &[0, 1], &[1.0], &[3.0]).unwrap();
        assert!(bg.bytes() > before);
        let tr = bg.traffic.as_ref().unwrap();
        assert_eq!((tr.row(0), tr.row(1), tr.row(2)), (0, 1, 1));
        assert!(tr.flagged(1) && !tr.flagged(0));
        assert_eq!(tr.delta(0, 0.5, 0.25), 0.5 + 0.75);
    }

    #[test]
    fn lambda_is_a_valid_convex_weight() {
        let mut bg = graph();
        bg.set_traffic(V, DW, &[0, 1], &[1.0], &[3.0]).unwrap();
        let tr = bg.traffic.as_ref().unwrap();
        let in_cone = |a: f64, b: f64| a - DW * b.abs() >= 0.0;
        // the vertices themselves (just inside, by the rounding margin) and a midpoint
        let (l1, l2) = tr.lambda(V[1][0], V[1][1]);
        assert!(l1.abs() < 1e-12 && l2 > 1.0 - 1e-8 && l2 <= 1.0);
        let (l1, l2) = tr.lambda(0.5 * V[0][0], 0.5 * V[0][1]);
        assert!((l1 - 0.5).abs() < 1e-8 && l2.abs() < 1e-12);
        // beyond the far edge: scaled back onto the triangle
        let (l1, l2) = tr.lambda(1.5 * V[0][0], 1.5 * V[0][1]);
        assert!(l1 > 1.0 - 1e-8 && l1 <= 1.0 && l2.abs() < 1e-12);
        // outside the traffic cone, or traffic off: nothing
        assert_eq!(tr.lambda(0.1, 1.0), (0.0, 0.0));
        assert_eq!(tr.lambda(0.0, 0.0), (0.0, 0.0));
        assert_eq!(tr.lambda(f64::NAN, 0.0), (0.0, 0.0));
        // every point of a grid over the cone: l >= 0, l1 + l2 <= 1 and p - l V in the cone
        let mut used = 0;
        for i in 0..=60 {
            for j in -60..=60 {
                let (a, b) = (i as f64 * 0.05, j as f64 * 0.05);
                let (l1, l2) = tr.lambda(a, b);
                assert!(l1 >= 0.0 && l2 >= 0.0 && l1 + l2 <= 1.0);
                if l1 + l2 > 0.0 {
                    used += 1;
                    assert!(in_cone(a, b) && in_cone(a - l1 * V[0][0] - l2 * V[1][0], b - l1 * V[0][1] - l2 * V[1][1]));
                }
            }
        }
        assert!(used > 1000);
        // a hair outside the cone spanned by V1 and V2 (as the model's night point, where the PM level is 1e-30
        // and V1's is 1e-10): bounded along V1 alone
        let (l1, l2) = tr.lambda(0.15, 0.15 + 2e-11);
        assert!(l1 > 0.13 && l2 == 0.0);
    }
}
