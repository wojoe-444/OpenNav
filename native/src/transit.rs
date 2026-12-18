//! Exact traffic-invariant affine transit cores, native reweighting, Rust bounds solver,
//! and v2 endpoint+transit-core tiled search kernel (#58).
//!
//! Preserves exact arbitrary mixed-minute traffic (and traffic=False), turn restrictions,
//! partial-edge endpoints, same-edge return loops, and bounded disk-backed operation.

use crate::heap::{IndexedHeap, Item};
use std::collections::{BinaryHeap, VecDeque};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;

const NONE: u32 = u32::MAX;
const INVALID: i32 = -1;
const LIMIT: i32 = -2;
const UNREACHABLE: i32 = -3;
const BOUND_ROUNDING_SLACK: f64 = 1e-5;

/// Profile counters of a query: groups settled, bound arcs scanned, sweeps (core), sweeps (full), exit
/// scans, tile-key resolutions, labels, expansions, ghost arrivals that replaced a dearer one in place.
const STATS: usize = 9;

const STEP_FULL: u32 = 0;
const STEP_CORE: u32 = 1;

#[repr(C)]
#[derive(Clone, Copy, PartialEq, Eq)]
struct Edge {
    tile: u32,
    local: u32,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Endpoint {
    edge: Edge,
    head: u32,
    slot: u32,
    fraction: f64,
    seconds: f64,
}

#[repr(C)]
struct FullPage {
    tile: u32,
    edges: u32,
    slots: u32,
    arcs: u32,
    offsets: *const i64,
    outgoing: *const u32,
    weights: *const f64,
    heads: *const u32,
    slots_at_head: *const u32,
}

#[repr(C)]
struct CorePage {
    tile: u32,
    orig_edges: u32,
    core_edges: u32,
    ghosts: u32,
    core_arcs: u32,
    offsets: *const i64,
    outgoing: *const u32,
    c0: *const f64,
    ca: *const f64,
    cb: *const f64,
    heads: *const u32,
    slots_at_head: *const u32,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct StepV2 {
    tile: u32,
    local: u32,
    slot: u32,
    kind: u32,
}

#[repr(C)]
struct ReportV2 {
    next: u32,
    states: u32,
    expansions: u64,
    cost: f64,
    path: *const StepV2,
    length: usize,
}

fn status(call: impl FnOnce() -> Result<(), i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(call))
        .unwrap_or(Err(INVALID))
        .err()
        .unwrap_or(0)
}

// ============================================================================
// 1. Fast native tile reweighting
// ============================================================================

#[no_mangle]
unsafe extern "C" fn opennav_tiles_reweight_v1(
    edges: usize,
    arcs: usize,
    free: *const f64,
    cls: *const i8,
    urban: *const f64,
    inbound: *const f64,
    dist_core_km: *const f64,
    class_weight: *const f64,
    n_classes: usize,
    am: f64,
    pm: f64,
    dir_weight: f64,
    core_falloff_km: f64,
    has_traffic: i32,
    route_table: *const f64,
    route_table_len: usize,
    route_id: *const u8,
    route_id_width: u32,
    arc_out: *const u32,
    out_times: *mut f64,
    out_weights: *mut f64,
) -> i32 {
    status(|| {
        let free = if edges == 0 { &[] } else { slice::from_raw_parts(free, edges) };
        let cls = if edges == 0 { &[] } else { slice::from_raw_parts(cls, edges) };
        let urban = if edges == 0 { &[] } else { slice::from_raw_parts(urban, edges) };
        let inbound = if edges == 0 { &[] } else { slice::from_raw_parts(inbound, edges) };
        let dist_core_km = if edges == 0 { &[] } else { slice::from_raw_parts(dist_core_km, edges) };
        let class_weight = slice::from_raw_parts(class_weight, n_classes);
        let out_times = if edges == 0 { &mut [] } else { slice::from_raw_parts_mut(out_times, edges) };

        if has_traffic != 0 {
            let level = am + pm;
            let inv_falloff = -1.0 / core_falloff_km;
            for e in 0..edges {
                let c = cls[e];
                if c < 0 || (c as usize) >= n_classes {
                    return Err(INVALID);
                }
                let cw = class_weight[c as usize];
                let falloff = (dist_core_km[e] * inv_falloff).exp();
                let radial = am * inbound[e] - pm * inbound[e];
                let f = (1.0 + cw * urban[e] * (level + dir_weight * radial * falloff)).clamp(0.8, 4.0);
                out_times[e] = free[e] * f;
            }
        } else {
            out_times.copy_from_slice(free);
        }

        if arcs == 0 {
            return Ok(());
        }
        let route_table = slice::from_raw_parts(route_table, route_table_len);
        let arc_out = slice::from_raw_parts(arc_out, arcs);
        let out_weights = slice::from_raw_parts_mut(out_weights, arcs);

        match route_id_width {
            1 => {
                let rids = slice::from_raw_parts(route_id, arcs);
                for a in 0..arcs {
                    let rid = rids[a] as usize;
                    let tgt = arc_out[a] as usize;
                    if rid >= route_table_len || tgt >= edges {
                        return Err(INVALID);
                    }
                    let w = (route_table[rid] + out_times[tgt]).max(1e-6);
                    if !w.is_finite() || w <= 0.0 {
                        return Err(INVALID);
                    }
                    out_weights[a] = w;
                }
            }
            2 => {
                let rids = slice::from_raw_parts(route_id as *const u16, arcs);
                for a in 0..arcs {
                    let rid = rids[a] as usize;
                    let tgt = arc_out[a] as usize;
                    if rid >= route_table_len || tgt >= edges {
                        return Err(INVALID);
                    }
                    let w = (route_table[rid] + out_times[tgt]).max(1e-6);
                    if !w.is_finite() || w <= 0.0 {
                        return Err(INVALID);
                    }
                    out_weights[a] = w;
                }
            }
            4 => {
                let rids = slice::from_raw_parts(route_id as *const u32, arcs);
                for a in 0..arcs {
                    let rid = rids[a] as usize;
                    let tgt = arc_out[a] as usize;
                    if rid >= route_table_len || tgt >= edges {
                        return Err(INVALID);
                    }
                    let w = (route_table[rid] + out_times[tgt]).max(1e-6);
                    if !w.is_finite() || w <= 0.0 {
                        return Err(INVALID);
                    }
                    out_weights[a] = w;
                }
            }
            _ => return Err(INVALID),
        }
        Ok(())
    })
}

// ============================================================================
// 2. Persistent Rust BoundsGraph
// ============================================================================

/// Arc weights of the bound graph: the lower bounds as stored (`F64`), or each rounded down to the next `f32`
/// (`F32`, a weaker but still valid lower bound; see `BoundsGraph::compact`).
enum BoundWeights {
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
fn f32_floor(w: f64) -> f32 {
    let f = w as f32; // round to nearest
    if (f as f64) > w {
        // f > w >= 0, so f > 0 and the next f32 down is one ulp below (bit pattern minus one)
        f32::from_bits(f.to_bits() - 1)
    } else {
        f
    }
}

pub struct BoundsGraph {
    n_groups: usize,
    sizes: Vec<[u32; 2]>,
    ghost_base: Vec<usize>,
    lookup: Vec<i32>,
    indptr: Vec<i32>,
    indices: Vec<i32>,
    data: BoundWeights,
    /// Optional landmark (ALT) table: per group `2 * lm_count` values in units of `1 / LM_SCALE` seconds,
    /// `[d(L_0 -> g) .. d(L_k -> g), d(g -> L_0) .. d(g -> L_k)]` on the *forward* bound graph (crossing
    /// direction), computed on weights rounded down to that grid and capped at `u32::MAX`. See `landmarks`.
    lm_count: usize,
    lm: Vec<u32>,
}

impl BoundsGraph {
    fn from_slices(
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
        })
    }

    /// Store the arc weights as `f32`, each rounded *down* (`f32_floor`): every weight stays a lower bound of
    /// the one stored, so every settled distance stays a valid lower bound and the search stays exact. Half the
    /// bytes of the weights. Kept as `f64` (returns false) if some weight's floor would fall below the landmark
    /// grid's floor of it (`floor(w * LM_SCALE) / LM_SCALE`, which the landmark table was built on): the landmark
    /// potential stays consistent only for weights at least that. That cannot happen below 2^20 s.
    fn compact(&mut self) -> bool {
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
    }

    #[inline]
    fn group_of(&self, tile: usize, ghost: usize) -> Option<usize> {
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
    fn build_landmarks(&self, count: usize) -> (Vec<u32>, Vec<u32>) {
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
fn sub_down(a: f64, b: f64) -> f64 {
    if b == 0.0 {
        a
    } else {
        (a - b) - 4.0 * f64::EPSILON * (a.abs() + b.abs())
    }
}

/// Landmark potential of group `g`, cached in `pot` (NaN = not computed yet). `a[l]` is the largest
/// `d(L_l -> o)` and `b[l]` the smallest `d(o -> L_l)` over the origin groups `o`.
#[inline]
fn landmark_potential(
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

// ============================================================================
// 3. Exact traffic-invariant affine transit-core builder
// ============================================================================

#[derive(Clone, Copy)]
struct AffineArc {
    c0: f64,
    ca: f64,
    cb: f64,
    wmin: f64,
    wmax: f64,
    tree_id: u32,
}

#[derive(Clone, Copy)]
struct TreeNode {
    left: u32,  // NONE for leaf
    right: u32, // leaf index for leaf, else right tree_id
}

pub struct TransitBuildResult {
    ok: i32, // 1 = built transit core, 0 = not affine (use full page)
    core_edges: u32,
    ghosts: u32,
    // Chunk A (search-only)
    arc_off: Vec<i64>,
    arc_out: Vec<u32>,
    c0: Vec<f64>,
    ca: Vec<f64>,
    cb: Vec<f64>,
    dst_tile: Vec<u32>,
    dst_slot: Vec<u32>,
    orig_local: Vec<u32>,
    // Chunk B (unpack-only)
    root_tree: Vec<u32>,
    tree_left: Vec<u32>,
    tree_right: Vec<u32>,
    leaf_edge: Vec<u32>,
    leaf_eta_id: Vec<u16>,
    t_local: Vec<u32>,
}

#[repr(C)]
struct TransitBuildView {
    ok: i32,
    core_edges: u32,
    ghosts: u32,
    core_arcs: usize,
    n_tree: usize,
    n_leaf: usize,
    n_tedges: usize,
    arc_off: *const i64,
    arc_out: *const u32,
    c0: *const f64,
    ca: *const f64,
    cb: *const f64,
    dst_tile: *const u32,
    dst_slot: *const u32,
    orig_local: *const u32,
    root_tree: *const u32,
    tree_left: *const u32,
    tree_right: *const u32,
    leaf_edge: *const u32,
    leaf_eta_id: *const u16,
    t_local: *const u32,
}

/// `dijkstra_targets` from `source`, then on to the limit `L` that `max_from_g` takes from its exit distances
/// (the largest `d * (1 + 1e-9) + 1e-9` over the exits, 0 when none is reached), as `dijkstra_single` with that
/// limit would. On return `dist[v]` is exact for every node settled at or below `L` (the exits among them), and
/// any other node has `dist[v] > L` or infinity; returns `L`.
fn dijkstra_targets_then_limit(
    off: &[i64],
    out: &[u32],
    weights: &[f64],
    source: usize,
    is_target: &[bool],
    mut remaining_targets: usize,
    exits: &[usize],
    dist: &mut [f64],
    heap: &mut BinaryHeap<Item>,
) -> f64 {
    let limit_of = |dist: &[f64]| {
        let mut mx = 0.0f64;
        for &x in exits {
            let d = dist[x];
            if d.is_finite() {
                let d_slack = d * (1.0 + 1e-9) + 1e-9;
                if d_slack > mx {
                    mx = d_slack;
                }
            }
        }
        mx
    };
    dist.fill(f64::INFINITY);
    heap.clear();
    dist[source] = 0.0;
    heap.push(Item {
        cost: 0.0,
        node: source as u32,
    });
    let mut limit = f64::INFINITY; // until every reachable target is settled
    while let Some(Item { cost, node }) = heap.pop() {
        let u = node as usize;
        if cost > dist[u] {
            continue;
        }
        if cost > limit {
            break;
        }
        if limit == f64::INFINITY && is_target[u] {
            remaining_targets -= 1;
            if remaining_targets == 0 {
                limit = limit_of(dist);
                if cost > limit {
                    break;
                }
            }
        }
        let s = off[u] as usize;
        let e = off[u + 1] as usize;
        for a in s..e {
            let v = out[a] as usize;
            let nd = cost + weights[a];
            if nd < dist[v] {
                dist[v] = nd;
                heap.push(Item {
                    cost: nd,
                    node: v as u32,
                });
            }
        }
    }
    if limit == f64::INFINITY {
        limit = limit_of(dist); // the heap ran out first: every reachable node is settled
    }
    limit
}

fn dijkstra_single(
    _n: usize,
    off: &[i64],
    out: &[u32],
    weights: &[f64],
    source: usize,
    limit: f64,
    dist: &mut [f64],
    heap: &mut BinaryHeap<Item>,
) {
    dist.fill(f64::INFINITY);
    heap.clear();
    dist[source] = 0.0;
    heap.push(Item {
        cost: 0.0,
        node: source as u32,
    });
    while let Some(Item { cost, node }) = heap.pop() {
        let u = node as usize;
        if cost > dist[u] {
            continue;
        }
        if cost > limit {
            break;
        }
        let s = off[u] as usize;
        let e = off[u + 1] as usize;
        for a in s..e {
            let v = out[a] as usize;
            let nd = cost + weights[a];
            if nd < dist[v] && nd <= limit {
                dist[v] = nd;
                heap.push(Item {
                    cost: nd,
                    node: v as u32,
                });
            }
        }
    }
}

fn dijkstra_targets(
    n: usize,
    off: &[i64],
    out: &[u32],
    weights: &[f64],
    source: usize,
    is_target: &[bool],
    mut remaining_targets: usize,
    dist: &mut [f64],
    heap: &mut BinaryHeap<Item>,
) {
    dist.fill(f64::INFINITY);
    heap.clear();
    dist[source] = 0.0;
    heap.push(Item {
        cost: 0.0,
        node: source as u32,
    });
    while let Some(Item { cost, node }) = heap.pop() {
        let u = node as usize;
        if cost > dist[u] {
            continue;
        }
        if is_target[u] {
            remaining_targets -= 1;
            if remaining_targets == 0 {
                break;
            }
        }
        let s = off[u] as usize;
        let e = off[u + 1] as usize;
        for a in s..e {
            let v = out[a] as usize;
            let nd = cost + weights[a];
            if nd < dist[v] {
                dist[v] = nd;
                heap.push(Item {
                    cost: nd,
                    node: v as u32,
                });
            }
        }
    }
    let _ = n;
}

fn build_transit_core_inner(
    tile_id: u32,
    edges: usize,
    ghosts: usize,
    arc_off: &[i64],
    arc_out: &[u32],
    dst_tile: &[u32],
    dst_slot: &[u32],
    free: &[f64],
    u_coeff: &[f64],
    k_rad: &[f64],
    route_turn: &[f64],
    eta_id: &[u16],
    hull: &[[f64; 2]],
) -> Result<TransitBuildResult, i32> {
    let n = edges + ghosts;
    let arcs = arc_out.len();
    if arc_off.len() != n + 1 || hull.is_empty() {
        return Err(INVALID);
    }

    // 1. Exact per-edge min/max traffic factor and unclipped check
    let mut unclipped = vec![false; edges];
    let mut t_min = vec![0.0f64; edges];
    let mut t_max = vec![0.0f64; edges];
    for e in 0..edges {
        let u = u_coeff[e];
        let kr = k_rad[e];
        let mut lo = f64::INFINITY;
        let mut hi = f64::NEG_INFINITY;
        for &[alpha, beta] in hull {
            let val = 1.0 + u * (alpha + kr * beta);
            if val < lo {
                lo = val;
            }
            if val > hi {
                hi = val;
            }
        }
        unclipped[e] = lo >= 0.8 + 1e-12 && hi <= 4.0 - 1e-12;
        let f_min = lo.clamp(0.8, 4.0);
        let f_max = hi.clamp(0.8, 4.0);
        let a = free[e] * f_min;
        let b = free[e] * f_max;
        t_min[e] = a.min(b);
        t_max[e] = a.max(b);
    }

    let mut unclamped = vec![false; arcs];
    let mut w_min = vec![0.0f64; arcs];
    let mut w_max = vec![0.0f64; arcs];
    for a in 0..arcs {
        let v = arc_out[a] as usize;
        if v >= edges {
            return Err(INVALID);
        }
        let raw_min = route_turn[a] + t_min[v];
        unclamped[a] = raw_min >= 1e-6 + 1e-12;
        w_min[a] = raw_min.max(1e-6);
        w_max[a] = (route_turn[a] + t_max[v]).max(1e-6);
    }

    // Identify exits
    let mut exits = Vec::new();
    let mut is_exit = vec![false; n];
    for e in 0..edges {
        if dst_tile[e] != tile_id && dst_slot[e] != NONE {
            exits.push(e);
            is_exit[e] = true;
        }
    }

    // Trivial empty transit core if no ghosts or no exits
    if ghosts == 0 || exits.is_empty() {
        return Ok(TransitBuildResult {
            ok: 1,
            core_edges: 0,
            ghosts: ghosts as u32,
            arc_off: vec![0; ghosts + 1],
            arc_out: Vec::new(),
            c0: Vec::new(),
            ca: Vec::new(),
            cb: Vec::new(),
            dst_tile: Vec::new(),
            dst_slot: Vec::new(),
            orig_local: Vec::new(),
            root_tree: Vec::new(),
            tree_left: Vec::new(),
            tree_right: Vec::new(),
            leaf_edge: Vec::new(),
            leaf_eta_id: Vec::new(),
            t_local: Vec::new(),
        });
    }

    // Build reverse CSR for w_min
    let mut rev_deg = vec![0i64; n + 1];
    for &v in arc_out {
        rev_deg[v as usize + 1] += 1;
    }
    for i in 0..n {
        rev_deg[i + 1] += rev_deg[i];
    }
    let mut rev_pos = rev_deg.clone();
    let mut rev_out = vec![0u32; arcs];
    let mut rev_wmin = vec![0.0f64; arcs];
    for u in 0..n {
        let s = arc_off[u] as usize;
        let e = arc_off[u + 1] as usize;
        for a in s..e {
            let v = arc_out[a] as usize;
            let p = rev_pos[v] as usize;
            rev_pos[v] += 1;
            rev_out[p] = u as u32;
            rev_wmin[p] = w_min[a];
        }
    }

    // Quick multi-source reachability from entries and reverse from exits
    let mut reach_in = vec![false; n];
    let mut q = VecDeque::new();
    for g in 0..ghosts {
        reach_in[edges + g] = true;
        q.push_back(edges + g);
    }
    while let Some(u) = q.pop_front() {
        for a in arc_off[u] as usize..arc_off[u + 1] as usize {
            let v = arc_out[a] as usize;
            if !reach_in[v] {
                reach_in[v] = true;
                q.push_back(v);
            }
        }
    }
    let mut reach_out = vec![false; n];
    for &x in &exits {
        reach_out[x] = true;
        q.push_back(x);
    }
    while let Some(u) = q.pop_front() {
        for a in rev_deg[u] as usize..rev_deg[u + 1] as usize {
            let v = rev_out[a] as usize;
            if !reach_out[v] {
                reach_out[v] = true;
                q.push_back(v);
            }
        }
    }

    let n_exits = exits.len();
    let mut active_exits_flag = vec![false; n];
    let mut active_exit_count = 0usize;
    for &x in &exits {
        if reach_in[x] {
            active_exits_flag[x] = true;
            active_exit_count += 1;
        }
    }

    // 2. Exact portal-to-portal transit pruning
    // Compute d_gx_max[g * n_exits + xi]
    let mut d_gx_max = vec![f64::INFINITY; ghosts * n_exits];
    let mut max_from_g = vec![0.0f64; ghosts];
    let mut max_to_x = vec![0.0f64; n_exits];
    let mut dist = vec![f64::INFINITY; n];
    let mut heap = BinaryHeap::with_capacity(4096);

    // Candidate edges
    let mut cand = Vec::new();
    let mut cand_pos = vec![NONE; n];
    for e in 0..edges {
        if reach_in[e] && reach_out[e] {
            cand_pos[e] = cand.len() as u32;
            cand.push(e);
        }
    }
    let n_cand = cand.len();
    let mut d_ge_min = vec![f64::INFINITY; ghosts * n_cand];
    let mut min_in = vec![f64::INFINITY; n_cand];
    // A static tile (no traffic: `w_min == w_max` arc for arc) needs one search per ghost, not two: the
    // `d_ge_min` search below runs on the same weights, from the same source, and keeps exactly the settled
    // distances up to `max_from_g[g]`. `dijkstra_targets_then_limit` continues the `d_gx_max` search to that
    // limit instead of starting again. Settled Dijkstra distances do not depend on where a search stops, so
    // both tables, and the core, are bit for bit the same (WP4.1).
    let merged = w_min == w_max;

    for g in 0..ghosts {
        if !reach_out[edges + g] || active_exit_count == 0 {
            continue;
        }
        if merged {
            let row = g * n_exits;
            let mx = dijkstra_targets_then_limit(
                arc_off,
                arc_out,
                &w_max,
                edges + g,
                &active_exits_flag,
                active_exit_count,
                &exits,
                &mut dist,
                &mut heap,
            );
            for (xi, &x) in exits.iter().enumerate() {
                let d = dist[x];
                if d.is_finite() {
                    let d_slack = d * (1.0 + 1e-9) + 1e-9;
                    d_gx_max[row + xi] = d_slack;
                    if d_slack > max_to_x[xi] {
                        max_to_x[xi] = d_slack;
                    }
                }
            }
            max_from_g[g] = mx;
            if mx > 0.0 {
                let crow = g * n_cand;
                for (ci, &e) in cand.iter().enumerate() {
                    let d = dist[e];
                    let d = if d <= mx { d } else { f64::INFINITY };
                    d_ge_min[crow + ci] = d;
                    if d < min_in[ci] {
                        min_in[ci] = d;
                    }
                }
            }
            continue;
        }
        dijkstra_targets(
            n,
            arc_off,
            arc_out,
            &w_max,
            edges + g,
            &active_exits_flag,
            active_exit_count,
            &mut dist,
            &mut heap,
        );
        let row = g * n_exits;
        let mut mx = 0.0f64;
        for (xi, &x) in exits.iter().enumerate() {
            let d = dist[x];
            if d.is_finite() {
                let d_slack = d * (1.0 + 1e-9) + 1e-9;
                d_gx_max[row + xi] = d_slack;
                if d_slack > mx {
                    mx = d_slack;
                }
                if d_slack > max_to_x[xi] {
                    max_to_x[xi] = d_slack;
                }
            }
        }
        max_from_g[g] = mx;
    }

    // d_ge_min[g * n_cand + c] (min weights, up to max_from_g[g]) and min_in[c]; already done when merged
    for g in 0..ghosts {
        if merged || max_from_g[g] <= 0.0 {
            continue;
        }
        dijkstra_single(n, arc_off, arc_out, &w_min, edges + g, max_from_g[g], &mut dist, &mut heap);
        let row = g * n_cand;
        for (ci, &e) in cand.iter().enumerate() {
            let d = dist[e];
            d_ge_min[row + ci] = d;
            if d < min_in[ci] {
                min_in[ci] = d;
            }
        }
    }

    // Compute d_ex_min[xi][c] and check usefulness on the fly!
    // For each xi, we also save d_ex_min for useful arc pruning afterwards.
    let mut useful = vec![false; n];
    for &x in &exits {
        useful[x] = true;
    }
    for g in 0..ghosts {
        useful[edges + g] = true;
    }

    let mut d_ex_min = vec![f64::INFINITY; n_exits * n_cand];
    let mut active_g = Vec::with_capacity(ghosts);
    for (xi, &x) in exits.iter().enumerate() {
        if max_to_x[xi] <= 0.0 {
            continue;
        }
        dijkstra_single(n, &rev_deg, &rev_out, &rev_wmin, x, max_to_x[xi], &mut dist, &mut heap);
        let xrow = xi * n_cand;
        for (ci, &e) in cand.iter().enumerate() {
            d_ex_min[xrow + ci] = dist[e];
        }
        active_g.clear();
        for g in 0..ghosts {
            let lim = d_gx_max[g * n_exits + xi];
            if lim.is_finite() {
                active_g.push((g, lim));
            }
        }
        if active_g.is_empty() {
            continue;
        }
        let max_lim = max_to_x[xi];
        for ci in 0..n_cand {
            let e = cand[ci];
            if useful[e] {
                continue;
            }
            let dex = d_ex_min[xrow + ci];
            if !dex.is_finite() || min_in[ci] + dex > max_lim {
                continue;
            }
            for &(g, lim) in &active_g {
                if d_ge_min[g * n_cand + ci] + dex <= lim {
                    useful[e] = true;
                    break;
                }
            }
        }
    }

    // 3. Filter useful arcs and verify 100% unclipped / unclamped affine safety
    let mut useful_nodes = Vec::new();
    for u in 0..n {
        if useful[u] {
            if u < edges && !unclipped[u] {
                return Ok(TransitBuildResult {
                    ok: 0,
                    core_edges: 0,
                    ghosts: ghosts as u32,
                    arc_off: Vec::new(),
                    arc_out: Vec::new(),
                    c0: Vec::new(),
                    ca: Vec::new(),
                    cb: Vec::new(),
                    dst_tile: Vec::new(),
                    dst_slot: Vec::new(),
                    orig_local: Vec::new(),
                    root_tree: Vec::new(),
                    tree_left: Vec::new(),
                    tree_right: Vec::new(),
                    leaf_edge: Vec::new(),
                    leaf_eta_id: Vec::new(),
                    t_local: Vec::new(),
                });
            }
            useful_nodes.push(u);
        }
    }

    // Map useful nodes to compact indices 0..nu
    let nu = useful_nodes.len();
    let mut u_to_idx = vec![NONE; n];
    for (idx, &u) in useful_nodes.iter().enumerate() {
        u_to_idx[u] = idx as u32;
    }

    // Build adjacency on compact useful graph, pruning arcs not on any portal-to-portal path
    let mut out_adj: Vec<Vec<(u32, Vec<AffineArc>)>> = vec![Vec::new(); nu];
    let mut in_adj: Vec<Vec<u32>> = vec![Vec::new(); nu];
    let mut tree_nodes: Vec<TreeNode> = Vec::new();
    let mut leaf_orig_edge: Vec<u32> = Vec::new();
    let mut leaf_eta: Vec<u16> = Vec::new();

    // Helper: exact arc usefulness check
    // For u >= edges (ghost g), d_min(g, u) = 0; for u < edges, d_min(g, u) = d_ge_min[g, cand_pos[u]]
    // For v < edges, d_min(v, x) = d_ex_min[xi, cand_pos[v]]
    for &u in &useful_nodes {
        let ui = u_to_idx[u] as usize;
        let u_is_ghost = u >= edges;
        let u_ghost = if u_is_ghost { u - edges } else { 0 };
        let u_ci = if u_is_ghost { 0 } else { cand_pos[u] as usize };
        for a in arc_off[u] as usize..arc_off[u + 1] as usize {
            let v = arc_out[a] as usize;
            if !useful[v] || u == v {
                continue;
            }
            let v_ci = cand_pos[v];
            if v_ci == NONE {
                continue;
            }
            let v_ci = v_ci as usize;
            let wma = w_min[a];
            let mut arc_ok = false;
            if u_is_ghost {
                let row = u_ghost * n_exits;
                for xi in 0..n_exits {
                    let lim = d_gx_max[row + xi];
                    if lim.is_finite() && wma + d_ex_min[xi * n_cand + v_ci] <= lim {
                        arc_ok = true;
                        break;
                    }
                }
            } else if cand_pos[u] != NONE {
                let min_u = min_in[u_ci];
                'outer: for xi in 0..n_exits {
                    let dex = d_ex_min[xi * n_cand + v_ci];
                    if !dex.is_finite() || min_u + wma + dex > max_to_x[xi] {
                        continue;
                    }
                    let need = wma + dex;
                    for g in 0..ghosts {
                        let lim = d_gx_max[g * n_exits + xi];
                        if lim.is_finite() && d_ge_min[g * n_cand + u_ci] + need <= lim {
                            arc_ok = true;
                            break 'outer;
                        }
                    }
                }
            }
            if !arc_ok {
                continue;
            }
            if !unclamped[a] {
                return Ok(TransitBuildResult {
                    ok: 0,
                    core_edges: 0,
                    ghosts: ghosts as u32,
                    arc_off: Vec::new(),
                    arc_out: Vec::new(),
                    c0: Vec::new(),
                    ca: Vec::new(),
                    cb: Vec::new(),
                    dst_tile: Vec::new(),
                    dst_slot: Vec::new(),
                    orig_local: Vec::new(),
                    root_tree: Vec::new(),
                    tree_left: Vec::new(),
                    tree_right: Vec::new(),
                    leaf_edge: Vec::new(),
                    leaf_eta_id: Vec::new(),
                    t_local: Vec::new(),
                });
            }
            let vi = u_to_idx[v];
            let leaf_id = leaf_orig_edge.len() as u32;
            leaf_orig_edge.push(v as u32);
            leaf_eta.push(eta_id[a]);
            let tid = tree_nodes.len() as u32;
            tree_nodes.push(TreeNode {
                left: NONE,
                right: leaf_id,
            });
            let c0 = route_turn[a] + free[v];
            let ca = free[v] * u_coeff[v];
            let cb = ca * k_rad[v];
            let arc = AffineArc {
                c0,
                ca,
                cb,
                wmin: w_min[a],
                wmax: w_max[a],
                tree_id: tid,
            };
            out_adj[ui].push((vi, vec![arc]));
            in_adj[vi as usize].push(ui as u32);
        }
    }

    // Free large distance matrices before contraction
    drop(d_ge_min);
    drop(d_ex_min);
    drop(d_gx_max);

    // 4. Exact affine contraction on compact useful graph
    let mut alive = vec![true; nu];
    let mut protected = vec![false; nu];
    for (idx, &u) in useful_nodes.iter().enumerate() {
        if u >= edges || is_exit[u] {
            protected[idx] = true;
        }
    }

    let strictly_dominated = |cand_a: &AffineArc, existing: &[AffineArc]| -> bool {
        for oc in existing {
            if oc.wmax < cand_a.wmin - 1e-11 * (1.0 + oc.wmax.abs()) {
                return true;
            }
            if oc.wmin <= cand_a.wmax {
                let mut all_better = true;
                for &[alpha, beta] in hull {
                    let v_old = oc.c0 + oc.ca * alpha + oc.cb * beta;
                    let v_new = cand_a.c0 + cand_a.ca * alpha + cand_a.cb * beta;
                    if v_old >= v_new - 1e-11 * (1.0 + v_old.abs()) {
                        all_better = false;
                        break;
                    }
                }
                if all_better {
                    return true;
                }
            }
        }
        false
    };

    let combine = |a: &AffineArc, b: &AffineArc, tid: u32| -> AffineArc {
        let c0 = a.c0 + b.c0;
        let ca = a.ca + b.ca;
        let cb = a.cb + b.cb;
        let mut wmin = f64::INFINITY;
        let mut wmax = f64::NEG_INFINITY;
        for &[alpha, beta] in hull {
            let v = c0 + ca * alpha + cb * beta;
            if v < wmin {
                wmin = v;
            }
            if v > wmax {
                wmax = v;
            }
        }
        AffineArc {
            c0,
            ca,
            cb,
            wmin,
            wmax,
            tree_id: tid,
        }
    };

    let mut queue = VecDeque::with_capacity(nu);
    let mut in_q = vec![false; nu];

    for &lim in &[1usize, 2, 4, 8, 12] {
        queue.clear();
        in_q.fill(false);
        for u in 0..nu {
            if alive[u] && !protected[u] {
                queue.push_back(u);
                in_q[u] = true;
            }
        }
        while let Some(u) = queue.pop_front() {
            in_q[u] = false;
            if !alive[u] || protected[u] {
                continue;
            }
            // Clean dead entries in in_adj[u] and out_adj[u]
            in_adj[u].retain(|&p| alive[p as usize]);
            in_adj[u].sort_unstable();
            in_adj[u].dedup();
            out_adj[u].retain(|(w, _)| alive[*w as usize]);

            if in_adj[u].is_empty() || out_adj[u].is_empty() {
                alive[u] = false;
                let ins = std::mem::take(&mut in_adj[u]);
                let outs = std::mem::take(&mut out_adj[u]);
                for p in ins {
                    let pu = p as usize;
                    out_adj[pu].retain(|(t, _)| *t != u as u32);
                    if !protected[pu] && !in_q[pu] {
                        queue.push_back(pu);
                        in_q[pu] = true;
                    }
                }
                for (w, _) in outs {
                    let wu = w as usize;
                    in_adj[wu].retain(|&p| p != u as u32);
                    if !protected[wu] && !in_q[wu] {
                        queue.push_back(wu);
                        in_q[wu] = true;
                    }
                }
                continue;
            }

            let mut n_in_arcs = 0usize;
            for &p in &in_adj[u] {
                if let Some((_, lst)) = out_adj[p as usize].iter().find(|(t, _)| *t == u as u32) {
                    n_in_arcs += lst.len();
                }
            }
            let n_out_arcs: usize = out_adj[u].iter().map(|(_, lst)| lst.len()).sum();
            if n_in_arcs * n_out_arcs > lim {
                continue;
            }

            // Collect incoming arc lists
            let ins = std::mem::take(&mut in_adj[u]);
            let outs = std::mem::take(&mut out_adj[u]);
            let mut in_lists: Vec<(u32, Vec<AffineArc>)> = Vec::with_capacity(ins.len());
            for &p in &ins {
                let pu = p as usize;
                if let Some(pos) = out_adj[pu].iter().position(|(t, _)| *t == u as u32) {
                    let (_, lst) = out_adj[pu].swap_remove(pos);
                    in_lists.push((p, lst));
                }
            }
            // Check multi-arc cap (avoid any pair exceeding 4 parallel nondominated arcs)
            let mut too_many = false;
            for &(p, ref plst) in &in_lists {
                for &(w, ref wlst) in &outs {
                    if p == w {
                        continue;
                    }
                    let cur = out_adj[p as usize]
                        .iter()
                        .find(|(t, _)| *t == w)
                        .map_or(0, |(_, l)| l.len());
                    if cur + plst.len() * wlst.len() > 8 {
                        too_many = true;
                        break;
                    }
                }
                if too_many {
                    break;
                }
            }
            if too_many {
                // Restore
                for (p, lst) in in_lists {
                    out_adj[p as usize].push((u as u32, lst));
                }
                in_adj[u] = ins;
                out_adj[u] = outs;
                continue;
            }

            alive[u] = false;
            for &(w, _) in &outs {
                in_adj[w as usize].retain(|&p| p != u as u32);
            }

            for &(p, ref plst) in &in_lists {
                let pu = p as usize;
                for &(w, ref wlst) in &outs {
                    if p == w {
                        continue;
                    }
                    for ca in plst {
                        for cb in wlst {
                            let new_tid = tree_nodes.len() as u32;
                            let nc = combine(ca, cb, new_tid);
                            if let Some((_, existing)) = out_adj[pu].iter_mut().find(|(t, _)| *t == w) {
                                if strictly_dominated(&nc, existing) {
                                    continue;
                                }
                                tree_nodes.push(TreeNode {
                                    left: ca.tree_id,
                                    right: cb.tree_id,
                                });
                                existing.retain(|oc| !strictly_dominated(oc, &[nc]));
                                existing.push(nc);
                            } else {
                                tree_nodes.push(TreeNode {
                                    left: ca.tree_id,
                                    right: cb.tree_id,
                                });
                                out_adj[pu].push((w, vec![nc]));
                                in_adj[w as usize].push(p);
                            }
                        }
                    }
                }
                if !protected[pu] && !in_q[pu] {
                    queue.push_back(pu);
                    in_q[pu] = true;
                }
            }
            for &(w, _) in &outs {
                let wu = w as usize;
                if !protected[wu] && !in_q[wu] {
                    queue.push_back(wu);
                    in_q[wu] = true;
                }
            }
        }
    }

    // 5. Compact surviving core nodes:
    //    0..core_edges: surviving edges (orig < edges)
    //    core_edges..core_edges + ghosts: ALL original ghosts in order 0..ghosts-1
    let mut core_orig_local = Vec::new();
    let mut core_dst_tile = Vec::new();
    let mut core_dst_slot = Vec::new();
    let mut u_to_core = vec![NONE; nu];

    for idx in 0..nu {
        let orig = useful_nodes[idx];
        if orig < edges && alive[idx] {
            u_to_core[idx] = core_orig_local.len() as u32;
            core_orig_local.push(orig as u32);
            core_dst_tile.push(dst_tile[orig]);
            core_dst_slot.push(dst_slot[orig]);
        }
    }
    let core_edges = core_orig_local.len();
    for g in 0..ghosts {
        let idx = u_to_idx[edges + g];
        if idx != NONE {
            u_to_core[idx as usize] = (core_edges + g) as u32;
        }
    }

    let total_core_slots = core_edges + ghosts;
    let mut core_to_u = vec![NONE; total_core_slots];
    for idx in 0..nu {
        let c = u_to_core[idx];
        if c != NONE {
            core_to_u[c as usize] = idx as u32;
        }
    }

    let mut out_arc_off = Vec::with_capacity(total_core_slots + 1);
    let mut out_arc_out = Vec::new();
    let mut out_c0 = Vec::new();
    let mut out_ca = Vec::new();
    let mut out_cb = Vec::new();
    let mut out_raw_root_tree = Vec::new();

    out_arc_off.push(0i64);
    for cs in 0..total_core_slots {
        let uidx = core_to_u[cs];
        if uidx != NONE {
            let mut entries: Vec<(u32, AffineArc)> = Vec::new();
            for &(w, ref lst) in &out_adj[uidx as usize] {
                if !alive[w as usize] {
                    continue;
                }
                let tgt = u_to_core[w as usize];
                if tgt == NONE || (tgt as usize) >= core_edges {
                    continue;
                }
                for arc in lst {
                    entries.push((tgt, *arc));
                }
            }
            entries.sort_by_key(|(tgt, _)| *tgt);
            for (tgt, arc) in entries {
                out_arc_out.push(tgt);
                out_c0.push(arc.c0);
                out_ca.push(arc.ca);
                out_cb.push(arc.cb);
                out_raw_root_tree.push(arc.tree_id);
            }
        }
        out_arc_off.push(out_arc_out.len() as i64);
    }

    // 6. Garbage-collect contraction tree and transit edges to only those reachable from surviving core arcs
    let mut tree_remap = vec![NONE; tree_nodes.len()];
    let mut stack: Vec<u32> = out_raw_root_tree.clone();
    while let Some(tid) = stack.pop() {
        let t = tid as usize;
        if tree_remap[t] != NONE {
            continue;
        }
        tree_remap[t] = 1; // mark visited
        let node = tree_nodes[t];
        if node.left != NONE {
            stack.push(node.left);
            stack.push(node.right);
        }
    }

    let mut new_tree_left = Vec::new();
    let mut new_tree_right = Vec::new();
    let mut leaf_remap = vec![NONE; leaf_orig_edge.len()];
    let mut new_leaf_edge = Vec::new();
    let mut new_leaf_eta_id = Vec::new();
    let mut orig_to_tedge = vec![NONE; edges];
    let mut t_local = Vec::new();

    for t in 0..tree_nodes.len() {
        if tree_remap[t] == NONE {
            continue;
        }
        tree_remap[t] = new_tree_left.len() as u32;
        new_tree_left.push(0);
        new_tree_right.push(0);
    }
    for t in 0..tree_nodes.len() {
        let nt = tree_remap[t];
        if nt == NONE {
            continue;
        }
        let node = tree_nodes[t];
        if node.left == NONE {
            let old_leaf = node.right as usize;
            let new_leaf = if leaf_remap[old_leaf] != NONE {
                leaf_remap[old_leaf]
            } else {
                let oe = leaf_orig_edge[old_leaf] as usize;
                let te = if orig_to_tedge[oe] != NONE {
                    orig_to_tedge[oe]
                } else {
                    let id = t_local.len() as u32;
                    orig_to_tedge[oe] = id;
                    t_local.push(oe as u32);
                    id
                };
                let nl = new_leaf_edge.len() as u32;
                leaf_remap[old_leaf] = nl;
                new_leaf_edge.push(te);
                new_leaf_eta_id.push(leaf_eta[old_leaf]);
                nl
            };
            new_tree_left[nt as usize] = NONE;
            new_tree_right[nt as usize] = new_leaf;
        } else {
            new_tree_left[nt as usize] = tree_remap[node.left as usize];
            new_tree_right[nt as usize] = tree_remap[node.right as usize];
        }
    }
    let root_tree: Vec<u32> = out_raw_root_tree
        .iter()
        .map(|&t| tree_remap[t as usize])
        .collect();

    Ok(TransitBuildResult {
        ok: 1,
        core_edges: core_edges as u32,
        ghosts: ghosts as u32,
        arc_off: out_arc_off,
        arc_out: out_arc_out,
        c0: out_c0,
        ca: out_ca,
        cb: out_cb,
        dst_tile: core_dst_tile,
        dst_slot: core_dst_slot,
        orig_local: core_orig_local,
        root_tree,
        tree_left: new_tree_left,
        tree_right: new_tree_right,
        leaf_edge: new_leaf_edge,
        leaf_eta_id: new_leaf_eta_id,
        t_local,
    })
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_build_transit_v1(
    tile_id: u32,
    edges: usize,
    ghosts: usize,
    arcs: usize,
    arc_off: *const i64,
    arc_out: *const u32,
    dst_tile: *const u32,
    dst_slot: *const u32,
    free: *const f64,
    u_coeff: *const f64,
    k_rad: *const f64,
    route_turn: *const f64,
    eta_id: *const u16,
    hull: *const [f64; 2],
    n_hull: usize,
    out_handle: *mut *mut TransitBuildResult,
    out_view: *mut TransitBuildView,
) -> i32 {
    status(|| {
        let n = edges + ghosts;
        let res = build_transit_core_inner(
            tile_id,
            edges,
            ghosts,
            slice::from_raw_parts(arc_off, n + 1),
            if arcs == 0 { &[] } else { slice::from_raw_parts(arc_out, arcs) },
            if edges == 0 { &[] } else { slice::from_raw_parts(dst_tile, edges) },
            if edges == 0 { &[] } else { slice::from_raw_parts(dst_slot, edges) },
            if edges == 0 { &[] } else { slice::from_raw_parts(free, edges) },
            if edges == 0 { &[] } else { slice::from_raw_parts(u_coeff, edges) },
            if edges == 0 { &[] } else { slice::from_raw_parts(k_rad, edges) },
            if arcs == 0 { &[] } else { slice::from_raw_parts(route_turn, arcs) },
            if arcs == 0 { &[] } else { slice::from_raw_parts(eta_id, arcs) },
            slice::from_raw_parts(hull, n_hull),
        )?;
        let boxed = Box::new(res);
        *out_view = TransitBuildView {
            ok: boxed.ok,
            core_edges: boxed.core_edges,
            ghosts: boxed.ghosts,
            core_arcs: boxed.arc_out.len(),
            n_tree: boxed.tree_left.len(),
            n_leaf: boxed.leaf_edge.len(),
            n_tedges: boxed.t_local.len(),
            arc_off: boxed.arc_off.as_ptr(),
            arc_out: boxed.arc_out.as_ptr(),
            c0: boxed.c0.as_ptr(),
            ca: boxed.ca.as_ptr(),
            cb: boxed.cb.as_ptr(),
            dst_tile: boxed.dst_tile.as_ptr(),
            dst_slot: boxed.dst_slot.as_ptr(),
            orig_local: boxed.orig_local.as_ptr(),
            root_tree: boxed.root_tree.as_ptr(),
            tree_left: boxed.tree_left.as_ptr(),
            tree_right: boxed.tree_right.as_ptr(),
            leaf_edge: boxed.leaf_edge.as_ptr(),
            leaf_eta_id: boxed.leaf_eta_id.as_ptr(),
            t_local: boxed.t_local.as_ptr(),
        };
        *out_handle = Box::into_raw(boxed);
        Ok(())
    })
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_transit_result_free_v1(handle: *mut TransitBuildResult) {
    if !handle.is_null() {
        drop(Box::from_raw(handle));
    }
}

// ============================================================================
// 4. V2 Exact Endpoint + Transit-Core Search Kernel
// ============================================================================

struct GoalTile {
    tile: u32,
    edges: usize,
    ghost_dist: Vec<f64>, // len = ghosts (includes target_offset_arc)
    local_dist: Vec<f64>, // len = edges (includes target_offset_arc)
    next_edge: Vec<u32>,  // len = edges + ghosts (NONE at target edge)
    slots: Vec<u32>,      // dst_slot for edges (len = edges)
}

struct StartTile {
    tile: u32,
    pred_edge: Vec<u32>,  // prev edge in S, or NONE if direct from start_idx
    pred_start: Vec<u32>, // start endpoint index if pred_edge == NONE
    slots: Vec<u32>,      // dst_slot for edges in S
}

#[derive(Clone, Copy)]
enum LabelParent {
    Label(u32),
    StartDirect(u32),
    StartExit { start_tile_idx: u32, exit_edge: u32 },
}

const PARENT_LABEL: u8 = 0;
const PARENT_START_DIRECT: u8 = 1;
const PARENT_START_EXIT: u8 = 2;
const PARENT_MASK: u8 = 3;
const LABEL_GHOST: u8 = 4;

/// A search label in 32 bytes (48 before): the parent's kind and the ghost flag share one byte; a `StartExit`
/// parent (two values) is an index into `QueryV2::start_exits`; the step's kind is `STEP_CORE` exactly when the
/// label has a core node. Lossless: `parent()` and `step()` give back what was stored.
#[derive(Clone, Copy)]
struct LabelV2 {
    cost: f64,
    parent: u32,
    tile: u32,
    local: u32,
    slot: u32,
    core_node: u32, // for core internal node, else NONE
    flags: u8,
}

impl LabelV2 {
    #[inline]
    fn is_ghost(&self) -> bool {
        self.flags & LABEL_GHOST != 0
    }

    #[inline]
    fn step(&self) -> StepV2 {
        StepV2 {
            tile: self.tile,
            local: self.local,
            slot: self.slot,
            kind: if self.core_node != NONE { STEP_CORE } else { STEP_FULL },
        }
    }

    #[inline]
    fn parent(&self, exits: &[(u32, u32)]) -> LabelParent {
        match self.flags & PARENT_MASK {
            PARENT_LABEL => LabelParent::Label(self.parent),
            PARENT_START_DIRECT => LabelParent::StartDirect(self.parent),
            _ => {
                let (start_tile_idx, exit_edge) = exits[self.parent as usize];
                LabelParent::StartExit { start_tile_idx, exit_edge }
            }
        }
    }

    /// A label from a sweep: parent label `parent`, step `step`.
    #[inline]
    fn swept(cost: f64, parent: u32, step: StepV2, core_node: u32) -> Self {
        debug_assert_eq!(step.kind == STEP_CORE, core_node != NONE);
        Self {
            cost,
            parent,
            tile: step.tile,
            local: step.local,
            slot: step.slot,
            core_node,
            flags: PARENT_LABEL,
        }
    }
}

/// Labels in fixed slabs of `LABEL_SLAB` (512 KiB each). Growth adds one slab and never moves the others, so a
/// query holds its labels plus less than one slab: no power-of-two over-allocation and no reallocation that
/// briefly holds the old and the new copy together (a `Vec` crossing 2^22 labels held 134 + 268 MB at once).
/// `truncate_to` frees every slab beyond the kept ones. A small query costs one slab, not a full 2 MiB.
struct Labels {
    slabs: Vec<Vec<LabelV2>>,
    len: usize,
}

const LABEL_SLAB_SHIFT: u32 = 14;
const LABEL_SLAB: usize = 1 << LABEL_SLAB_SHIFT;
const LABEL_SLAB_MASK: usize = LABEL_SLAB - 1;

impl Labels {
    fn new() -> Self {
        Self { slabs: Vec::new(), len: 0 }
    }

    #[inline]
    fn len(&self) -> usize {
        self.len
    }

    #[inline]
    fn push(&mut self, label: LabelV2) {
        let s = self.len >> LABEL_SLAB_SHIFT;
        if s == self.slabs.len() {
            self.slabs.push(Vec::with_capacity(LABEL_SLAB));
        }
        self.slabs[s].push(label);
        self.len += 1;
    }

    /// Empty; keeps the first `keep` labels' slabs (allocated) and frees the rest.
    fn truncate_to(&mut self, keep: usize) {
        let keep_slabs = keep.div_ceil(LABEL_SLAB);
        self.slabs.truncate(keep_slabs);
        for s in &mut self.slabs {
            s.clear();
        }
        if self.slabs.capacity() > keep_slabs.max(64) {
            self.slabs.shrink_to(keep_slabs.max(64));
        }
        self.len = 0;
    }

    /// Heap bytes held: every slab's capacity and the slab table.
    fn capacity_bytes(&self) -> usize {
        self.slabs.capacity() * std::mem::size_of::<Vec<LabelV2>>()
            + self.slabs.iter().map(vec_bytes).sum::<usize>()
    }
}

impl std::ops::Index<usize> for Labels {
    type Output = LabelV2;
    #[inline]
    fn index(&self, i: usize) -> &LabelV2 {
        debug_assert!(i < self.len);
        &self.slabs[i >> LABEL_SLAB_SHIFT][i & LABEL_SLAB_MASK]
    }
}

impl std::ops::IndexMut<usize> for Labels {
    #[inline]
    fn index_mut(&mut self, i: usize) -> &mut LabelV2 {
        debug_assert!(i < self.len);
        &mut self.slabs[i >> LABEL_SLAB_SHIFT][i & LABEL_SLAB_MASK]
    }
}

/// A tile queue entry: label `node` at `cost`, ordered by `(cost, seq)`. `seq` is the label's creation number
/// counting every ghost improvement as a new label (as the kernel did before ghost labels were updated in
/// place), so the pop order, and with it every tie between equal costs, is exactly the order before that change.
#[derive(Clone, Copy)]
struct QItem {
    cost: f64,
    node: u32,
    seq: u32,
}

impl PartialEq for QItem {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == std::cmp::Ordering::Equal
    }
}
impl Eq for QItem {}
impl PartialOrd for QItem {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for QItem {
    // Reversed, so `BinaryHeap` (a max-heap) pops the smallest cost, then the smallest sequence number.
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        other.cost.total_cmp(&self.cost).then_with(|| other.seq.cmp(&self.seq))
    }
}

struct WorkV2 {
    queue: BinaryHeap<QItem>,
    ids: Vec<u32>,
    /// Per ghost slot (index `slot - orig_edges`): the label of the best arrival so far, or NONE. A cheaper
    /// arrival overwrites that label in place (as a sweep does for a core node), so a ghost holds one label.
    ghost_ids: Vec<u32>,
    /// The tile's key in `tile_heap`: the smallest bounded priority of its queued arrivals. While
    /// `key_exact` is false it is only a lower bound (some arrival's bound group is not settled yet), and
    /// `next` settles enough of the bound graph to make it exact before the tile can be chosen.
    minimum: Option<f64>,
    key_exact: bool,
    /// Smallest exact priority among arrivals whose bound is known.
    exact_min: f64,
    /// Arrivals whose bound group was not settled when they arrived: (cost, bound group).
    pending: Vec<(f64, u32)>,
    /// Listed in `QueryV2::touched_tiles` (reset with the entry).
    touched: bool,
}

impl Default for WorkV2 {
    fn default() -> Self {
        Self {
            queue: BinaryHeap::new(),
            ids: Vec::new(),
            ghost_ids: Vec::new(),
            minimum: None,
            key_exact: true,
            exact_min: f64::INFINITY,
            pending: Vec::new(),
            touched: false,
        }
    }
}

impl WorkV2 {
    /// After a sweep drains the queue nothing is pending.
    fn reset_key(&mut self) {
        self.minimum = None;
        self.key_exact = true;
        self.exact_min = f64::INFINITY;
        self.pending.clear();
    }
}

/// The bounded priority of an arrival with cost `cost` and remaining lower bound `rem`.
#[inline]
fn bounded(cost: f64, rem: f64) -> f64 {
    cost.max((cost + rem) * (1.0 - BOUND_ROUNDING_SLACK))
}

#[derive(Clone, Copy)]
enum BestCompletion {
    None,
    SameEdge(u32),
    SameTile { start_tile_idx: u32, goal_tile_idx: u32, edge: u32 },
    GoalGhost { parent: LabelParent, goal_tile_idx: u32, ghost_slot: u32 },
}

/// Search state of one query, and a reusable workspace: `begin` starts the next query on it and undoes only
/// what the last one touched (tiles, bound groups, potentials), so a query costs O(work done), not
/// O(tiles + groups) of allocation and zeroing. One workspace per thread; the bound graph is shared read-only.
pub struct QueryV2 {
    work: Vec<WorkV2>,
    /// Tiles whose `work` entry this query changed (each listed once, see `touch`).
    touched_tiles: Vec<u32>,
    labels: Labels,
    /// `labels.len()` at each in-place ghost improvement (non-decreasing): label `i` was the
    /// `i + (events at or below i)`-th label created, counting improvements as creations (see `QItem`).
    ghost_reuses: Vec<u32>,
    /// `(start_tile_idx, exit_edge)` of labels whose parent is a start-tile exit.
    start_exits: Vec<(u32, u32)>,
    starts: Vec<Endpoint>,
    targets: Vec<Endpoint>,
    goal_tiles: Vec<GoalTile>,
    goal_index: Vec<u32>, // per tile: index in goal_tiles or NONE
    start_tiles: Vec<StartTile>,
    // Lazy reverse Dijkstra over the bound graph (seeded by `solve_bounds`, advanced on demand): a group is
    // settled only when a decision needs its exact distance. Before any route is known an arrival takes the
    // heap minimum as a provisional bound, and its tile's key is made exact only when that tile could be
    // chosen next (`next`), so the work is a disk around the target whose radius is about the route cost.
    group_dist: Vec<f64>,
    group_done: Vec<bool>,
    /// Groups whose distance this query made finite (every group with `group_done` is among them).
    group_touched: Vec<u32>,
    /// True once `solve_bounds` ran for this query (the dedup of arrivals then knows each tile's edge count).
    bounds_solved: bool,
    group_heap: IndexedHeap,
    local_heap: IndexedHeap, // scratch for the endpoint tiles' local Dijkstras
    group_mark: Vec<u32>, // per group: epoch of the current exit scan / tile resolution
    mark_epoch: u32,
    /// Scratch of `resolve_tile`, kept to avoid an allocation per resolution.
    open_scratch: Vec<(u32, f64)>,
    order_scratch: Vec<(f64, u32)>,
    // Goal direction (A*) of the bound solve with landmark potentials, when the bound graph has landmarks:
    // the heap is keyed by `dist + pot`, so its minimum `F` bounds every unsettled group `g` by
    // `F - pot(g)` instead of by `F`. Off (`pot` == 0, plain Dijkstra order) until `init_origin`.
    lm_on: bool,
    origin_done: bool,
    pot: Vec<f64>,
    /// Groups whose potential this query computed.
    pot_touched: Vec<u32>,
    lm_a: Vec<i64>,
    lm_b: Vec<i64>,
    /// Profile counters, see `opennav_tiles_v2_stats_v1`.
    stats: [u64; STATS],
    tile_heap: BinaryHeap<Item>, // (tile minimum, tile), lazily deleted
    bounds: Option<*const BoundsGraph>,
    offset: f64,
    limit: u32,
    states: u32,
    expansions: u64,
    best: f64,
    completion: BestCompletion,
    path: Vec<StepV2>,
}

/// Storage a reused workspace keeps between queries (entries); beyond it, it is released when the next query
/// begins, so one huge query does not pin its peak scratch for the rest of the run.
const KEEP_LABELS: usize = 1 << 17; // 4 MB of labels
const KEEP_ENTRIES: usize = 1 << 16;

fn shrink<T>(v: &mut Vec<T>, keep: usize) {
    if v.capacity() > keep {
        v.shrink_to(keep);
    }
}

impl QueryV2 {
    fn create(
        tiles: u32,
        limit: u32,
        starts: &[Endpoint],
        targets: &[Endpoint],
        bounds: Option<*const BoundsGraph>,
    ) -> Result<Self, i32> {
        let mut q = Self {
            work: Vec::new(),
            touched_tiles: Vec::new(),
            labels: Labels::new(),
            ghost_reuses: Vec::new(),
            start_exits: Vec::new(),
            starts: Vec::new(),
            targets: Vec::new(),
            goal_tiles: Vec::new(),
            goal_index: Vec::new(),
            start_tiles: Vec::new(),
            group_dist: Vec::new(),
            group_done: Vec::new(),
            group_touched: Vec::new(),
            bounds_solved: false,
            group_heap: IndexedHeap::new(),
            local_heap: IndexedHeap::new(),
            group_mark: Vec::new(),
            mark_epoch: 0,
            open_scratch: Vec::new(),
            order_scratch: Vec::new(),
            lm_on: false,
            origin_done: false,
            pot: Vec::new(),
            pot_touched: Vec::new(),
            lm_a: Vec::new(),
            lm_b: Vec::new(),
            stats: [0; STATS],
            tile_heap: BinaryHeap::new(),
            bounds,
            offset: 0.0,
            limit,
            states: 0,
            expansions: 0,
            best: f64::INFINITY,
            completion: BestCompletion::None,
            path: Vec::new(),
        };
        q.begin(tiles, limit, starts, targets, bounds)?;
        Ok(q)
    }

    /// Start a new query on this workspace: the same state as a freshly created one, at O(what the previous
    /// query touched) cost. Valid after any previous query that returned (including LIMIT and UNREACHABLE).
    fn begin(
        &mut self,
        tiles: u32,
        limit: u32,
        starts: &[Endpoint],
        targets: &[Endpoint],
        bounds: Option<*const BoundsGraph>,
    ) -> Result<(), i32> {
        if starts.is_empty() || targets.is_empty() {
            return Err(INVALID);
        }
        self.clear_query();
        let n_tiles = tiles as usize;
        if self.work.len() != n_tiles {
            self.work = (0..n_tiles).map(|_| WorkV2::default()).collect();
            self.goal_index = vec![NONE; n_tiles];
        }
        self.starts.clear();
        self.starts.extend_from_slice(starts);
        self.targets.clear();
        self.targets.extend_from_slice(targets);
        self.bounds = bounds;
        self.bounds_solved = false;
        self.lm_on = false;
        self.origin_done = false;
        self.lm_a.clear();
        self.lm_b.clear();
        self.stats = [0; STATS];
        self.offset = targets.iter().map(|e| e.seconds).fold(0.0, f64::max) + 1.0;
        self.limit = limit;
        self.states = starts.len() as u32;
        self.expansions = 0;
        self.best = f64::INFINITY;
        self.completion = BestCompletion::None;
        Ok(())
    }

    /// Undo the last query's changes (only what it touched) and trim storage beyond the keep limits.
    fn clear_query(&mut self) {
        for &t in &self.touched_tiles {
            self.work[t as usize] = WorkV2::default(); // releases the tile's queue, ids and arrivals
        }
        self.touched_tiles.clear();
        shrink(&mut self.touched_tiles, KEEP_ENTRIES);
        for gt in &self.goal_tiles {
            if let Some(slot) = self.goal_index.get_mut(gt.tile as usize) {
                *slot = NONE;
            }
        }
        self.goal_tiles.clear();
        self.start_tiles.clear();
        self.labels.truncate_to(KEEP_LABELS);
        self.ghost_reuses.clear();
        shrink(&mut self.ghost_reuses, KEEP_ENTRIES);
        self.start_exits.clear();
        shrink(&mut self.start_exits, KEEP_ENTRIES);
        self.tile_heap.clear();
        if self.tile_heap.capacity() > KEEP_ENTRIES {
            self.tile_heap.shrink_to(KEEP_ENTRIES);
        }
        self.path.clear();
        shrink(&mut self.path, KEEP_ENTRIES);
        for &g in &self.group_touched {
            self.group_dist[g as usize] = f64::INFINITY;
            self.group_done[g as usize] = false;
        }
        self.group_touched.clear();
        shrink(&mut self.group_touched, KEEP_ENTRIES);
        for &g in &self.pot_touched {
            self.pot[g as usize] = f64::NAN;
        }
        self.pot_touched.clear();
        shrink(&mut self.pot_touched, KEEP_ENTRIES);
        let n = self.group_dist.len();
        self.group_heap.clear(n);
        self.group_heap.shrink_queue(KEEP_ENTRIES);
    }

    /// Record that this query changes `work[t]` (call before changing it).
    #[inline]
    fn touch(&mut self, t: usize) {
        let w = &mut self.work[t];
        if !w.touched {
            w.touched = true;
            self.touched_tiles.push(t as u32);
        }
    }

    /// The creation number of the next label or ghost improvement (see `QItem`).
    #[inline]
    fn next_seq(&self) -> Result<u32, i32> {
        u32::try_from(self.labels.len() + self.ghost_reuses.len()).map_err(|_| LIMIT)
    }

    /// The creation number of label `id`: its index plus the ghost improvements made before it was created.
    #[inline]
    fn seq_of(&self, id: u32) -> u32 {
        id + self.ghost_reuses.partition_point(|&p| p <= id) as u32
    }

    /// The edge count of tile `t` for the dedup of arrivals: from the bound graph once `solve_bounds` ran,
    /// else 0 (no dedup), as before.
    #[inline]
    unsafe fn orig_edges(&self, t: usize) -> usize {
        match (self.bounds_solved, self.bounds) {
            (true, Some(bg)) => (&*bg).sizes[t][0] as usize,
            _ => 0,
        }
    }

    #[inline]
    fn target_offset_arc(&self, end: &Endpoint) -> f64 {
        (self.offset - (1.0 - end.fraction) * end.seconds).max(1e-6)
    }

    unsafe fn add_goal_tile(&mut self, page: &FullPage) -> Result<(), i32> {
        let tile = page.tile as usize;
        if tile >= self.work.len() || self.goal_index[tile] != NONE {
            return Err(INVALID);
        }
        let edges = page.edges as usize;
        let slots = page.slots as usize;
        let _ghosts = slots.checked_sub(edges).ok_or(INVALID)?;
        let arcs = page.arcs as usize;
        let offsets = slice::from_raw_parts(page.offsets, slots + 1);
        let outgoing = if arcs == 0 { &[] } else { slice::from_raw_parts(page.outgoing, arcs) };
        let weights = if arcs == 0 { &[] } else { slice::from_raw_parts(page.weights, arcs) };
        let dst_slots = if edges == 0 { &[] } else { slice::from_raw_parts(page.slots_at_head, edges) };

        // Build reverse CSR for this single tile
        let mut rev_off = vec![0u32; edges + 1];
        for &v in outgoing {
            let vi = v as usize;
            if vi >= edges {
                return Err(INVALID);
            }
            rev_off[vi + 1] += 1;
        }
        for i in 0..edges {
            rev_off[i + 1] += rev_off[i];
        }
        let mut rev_pos = rev_off.clone();
        let mut rev_in = vec![0u32; arcs];
        let mut rev_w = vec![0.0f64; arcs];
        for u in 0..slots {
            let s = offsets[u] as usize;
            let e = offsets[u + 1] as usize;
            for a in s..e {
                let v = outgoing[a] as usize;
                let p = rev_pos[v] as usize;
                rev_pos[v] += 1;
                rev_in[p] = u as u32;
                rev_w[p] = weights[a];
            }
        }

        let mut dist = vec![f64::INFINITY; slots];
        let mut next_edge = vec![NONE; slots];
        // Indexed heap: the same pop order as a lazily deleted `BinaryHeap<Item>`, without stale entries.
        let mut heap = std::mem::take(&mut self.local_heap);
        heap.reset(slots);
        for end in &self.targets {
            if end.edge.tile == page.tile {
                let e = end.edge.local as usize;
                if e >= edges {
                    return Err(INVALID);
                }
                let d0 = self.target_offset_arc(end);
                if d0 < dist[e] {
                    dist[e] = d0;
                    next_edge[e] = NONE;
                    heap.push_or_decrease(e as u32, d0);
                }
            }
        }

        while let Some((cost, node)) = heap.pop() {
            let v = node as usize;
            self.expansions += 1;
            if v < edges {
                let s = rev_off[v] as usize;
                let e = rev_off[v + 1] as usize;
                for a in s..e {
                    let u = rev_in[a] as usize;
                    let nd = cost + rev_w[a];
                    if nd < dist[u] {
                        dist[u] = nd;
                        next_edge[u] = v as u32;
                        heap.push_or_decrease(u as u32, nd);
                    }
                }
            }
        }
        self.local_heap = heap;

        let ghost_dist = dist[edges..slots].to_vec();
        let local_dist = dist[..edges].to_vec();
        let gidx = self.goal_tiles.len() as u32;
        self.goal_tiles.push(GoalTile {
            tile: page.tile,
            edges,
            ghost_dist,
            local_dist,
            next_edge,
            slots: dst_slots.to_vec(),
        });
        self.goal_index[tile] = gidx;
        Ok(())
    }

    unsafe fn solve_bounds(&mut self) -> Result<(), i32> {
        let Some(bg_ptr) = self.bounds else {
            return Ok(());
        };
        let bg = &*bg_ptr;
        if bg.sizes.len() != self.work.len() {
            return Err(INVALID);
        }
        let mut seeds = Vec::new();
        for gt in &self.goal_tiles {
            let t = gt.tile as usize;
            if gt.edges != bg.sizes[t][0] as usize || gt.ghost_dist.len() != bg.sizes[t][1] as usize {
                return Err(INVALID);
            }
            for (g, &d) in gt.ghost_dist.iter().enumerate() {
                if d.is_finite() {
                    if let Some(grp) = bg.group_of(t, g) {
                        seeds.push((grp, d));
                    }
                }
            }
        }
        // Per-group arrays are sized once per bound graph and kept clean between queries (`clear_query`).
        let n = bg.n_groups;
        if self.group_dist.len() != n {
            self.group_dist = vec![f64::INFINITY; n];
            self.group_done = vec![false; n];
            self.group_mark = vec![0; n];
            self.mark_epoch = 0;
            self.pot = Vec::new();
            self.group_touched.clear();
            self.pot_touched.clear();
        }
        self.group_heap.clear(n);
        for (grp, d) in seeds {
            if d < self.group_dist[grp] {
                if self.group_dist[grp] == f64::INFINITY {
                    self.group_touched.push(grp as u32);
                }
                self.group_dist[grp] = d;
                self.group_heap.push_or_decrease(grp as u32, d);
            }
        }
        self.bounds_solved = true;
        Ok(())
    }

    /// The bound group of an incoming ghost slot of `tile`.
    #[inline]
    unsafe fn group_of_slot(&self, tile: usize, ghost_slot: u32) -> Result<usize, i32> {
        let bg = &*self.bounds.ok_or(INVALID)?;
        let orig_edges = bg.sizes[tile][0] as usize;
        let ghost = (ghost_slot as usize).checked_sub(orig_edges).ok_or(INVALID)?;
        bg.group_of(tile, ghost).ok_or(INVALID)
    }

    /// The smallest key of the bound heap (`dist + pot`; with landmarks off just `dist`). Every unsettled group
    /// `g` has a distance of at least `floor - pot(g)`. `None` once every reachable group is settled.
    #[inline]
    fn bound_floor(&mut self) -> Option<f64> {
        self.group_heap.peek().map(|(cost, _)| cost)
    }

    /// The landmark potential of group `g` (0 when goal direction is off).
    #[inline]
    unsafe fn pot(&mut self, g: usize) -> f64 {
        if !self.lm_on {
            return 0.0;
        }
        let bg = &*self.bounds.unwrap_unchecked();
        landmark_potential(&mut self.pot, &mut self.pot_touched, &bg.lm, bg.lm_count, &self.lm_a, &self.lm_b, g)
    }

    /// Lower bound on the distance of unsettled group `g` given the heap minimum `floor`.
    #[inline]
    unsafe fn lower_of(&mut self, g: usize, floor: f64) -> f64 {
        sub_down(floor, self.pot(g)).max(0.0)
    }

    /// Turn on goal direction for this query: `origin` are the bound groups the search can first arrive at
    /// (the start tile's exits). Only before any group is settled, and only if the graph has landmarks; the
    /// seeds already queued are re-keyed. Settled distances stay exact (consistent potential, see
    /// `landmark_potential`); only the order in which groups settle changes.
    unsafe fn init_origin(&mut self, origin: &[usize]) {
        self.origin_done = true;
        let Some(bg_ptr) = self.bounds else {
            return;
        };
        let bg = &*bg_ptr;
        let k = bg.lm_count;
        if k == 0 || origin.is_empty() || self.stats[0] > 0 || self.group_dist.len() != bg.n_groups {
            return;
        }
        let mut a = vec![i64::MIN; k];
        let mut b = vec![i64::MAX; k];
        for &o in origin {
            let row = &bg.lm[o * 2 * k..(o + 1) * 2 * k];
            for l in 0..k {
                a[l] = a[l].max(row[l] as i64);
                b[l] = b[l].min(row[k + l] as i64);
            }
        }
        self.lm_a = a;
        self.lm_b = b;
        if self.pot.len() != bg.n_groups {
            self.pot = vec![f64::NAN; bg.n_groups]; // else clean: `clear_query` reset what was computed
            self.pot_touched.clear();
        }
        self.lm_on = true;
        let queued: Vec<u32> = self.group_heap.nodes().collect();
        self.group_heap.clear(bg.n_groups);
        for g in queued {
            let key = self.group_dist[g as usize] + self.pot(g as usize);
            self.group_heap.push_or_decrease(g, key);
        }
    }

    /// Settle the next group of the reverse bound search; `None` when exhausted.
    #[inline]
    unsafe fn settle_next(&mut self) -> Option<(usize, f64)> {
        let bg = &*self.bounds?;
        let (_, u) = self.group_heap.pop()?;
        let u = u as usize;
        let cost = self.group_dist[u];
        self.group_done[u] = true;
        self.stats[0] += 1;
        let (lo, hi) = (bg.indptr[u] as usize, bg.indptr[u + 1] as usize);
        self.stats[1] += (hi - lo) as u64;
        // Arc weights are >= 0 (checked when the graph is built) and the potential is consistent, so a settled
        // `v` is never improved: no `done` test is needed here.
        let indices = &bg.indices[lo..hi];
        match &bg.data {
            BoundWeights::F64(data) => self.relax(bg, cost, indices, &data[lo..hi]),
            BoundWeights::F32(data) => self.relax(bg, cost, indices, &data[lo..hi]),
        }
        Some((u, cost))
    }

    /// Relax the reverse arcs of a settled group at distance `cost` (one loop per weight type).
    #[inline(always)]
    unsafe fn relax<W: Copy + Into<f64>>(&mut self, bg: &BoundsGraph, cost: f64, indices: &[i32], data: &[W]) {
        if self.lm_on {
            let (k, lm) = (bg.lm_count, &bg.lm[..]);
            for (&v, &w) in indices.iter().zip(data) {
                let v = v as usize;
                let nd = cost + w.into();
                let slot = self.group_dist.get_unchecked_mut(v);
                if nd < *slot {
                    if *slot == f64::INFINITY {
                        self.group_touched.push(v as u32);
                    }
                    *slot = nd;
                    let p = landmark_potential(&mut self.pot, &mut self.pot_touched, lm, k, &self.lm_a, &self.lm_b, v);
                    self.group_heap.push_or_decrease(v as u32, nd + p);
                }
            }
        } else {
            for (&v, &w) in indices.iter().zip(data) {
                let v = v as usize;
                let nd = cost + w.into();
                // SAFETY: every index was checked against n_groups (= group_dist.len()) in `from_slices`
                let slot = self.group_dist.get_unchecked_mut(v);
                if nd < *slot {
                    if *slot == f64::INFINITY {
                        self.group_touched.push(v as u32);
                    }
                    *slot = nd;
                    self.group_heap.push_or_decrease(v as u32, nd);
                }
            }
        }
    }

    /// Bounded priority of an arrival with `cost` at group `grp`: `(priority, exact)`. With a finite `limit`
    /// it is exact or provably at least `limit`, settling groups only while the comparison is open. With
    /// an infinite `limit` (no route known yet) it settles nothing and may return the provisional floor.
    unsafe fn bound_at_least(&mut self, grp: usize, cost: f64, limit: f64) -> (f64, bool) {
        loop {
            if self.group_done[grp] {
                return (bounded(cost, self.group_dist[grp]), true);
            }
            let Some(floor) = self.bound_floor() else {
                return (f64::INFINITY, true); // unreachable in the bound graph: no route continues from here
            };
            let lower = bounded(cost, self.lower_of(grp, floor));
            if lower >= limit || limit == f64::INFINITY {
                // decided, or no route yet: the floor is a valid provisional bound (see `resolve_tile`)
                return (lower, false);
            }
            self.settle_next();
        }
    }

    /// Smallest lower bound over the exits of a tile (`exits` yields (head tile, head slot)), as the eager
    /// scan computed it: the exact minimum when it is below `best`, otherwise some value >= `best`. 0.0 when
    /// no exit has a finite bound (no pruning).
    ///
    /// With goal direction (landmarks) it settles nothing: the result is the smallest settled exit or
    /// `floor - max pot` over the open ones, whichever is smaller. That is still a valid lower bound, and it only
    /// prunes labels whose completion would exceed `best`, so routes and ties are unchanged. Settling on would be
    /// expensive here: an open exit is only bounded by `floor - pot`, so deciding it took the bound search well
    /// past `best` (about 24k extra groups per long multi-state trip, more than the whole goal-directed search).
    unsafe fn exit_bound(&mut self, exits: &mut dyn Iterator<Item = (u32, u32)>) -> f64 {
        self.stats[4] += 1;
        let epoch = self.next_epoch();
        let mut best_exit = f64::INFINITY;
        let mut open = 0usize;
        // Every open exit group `g` has distance >= floor - pot(g) >= floor - max_pot.
        let mut max_pot = 0.0f64;
        for (head, slot) in exits {
            let Ok(grp) = self.group_of_slot(head as usize, slot) else {
                continue;
            };
            if self.group_done[grp] {
                best_exit = best_exit.min(self.group_dist[grp]);
            } else if self.group_mark[grp] != epoch {
                self.group_mark[grp] = epoch;
                open += 1;
                max_pot = max_pot.max(self.pot(grp));
            }
        }
        while open > 0 {
            let Some(floor) = self.bound_floor() else {
                break; // the open exits are unreachable: infinite
            };
            let lower = sub_down(floor, max_pot).max(0.0);
            if lower >= best_exit.min(self.best) || self.lm_on {
                best_exit = best_exit.min(lower);
                break;
            }
            if let Some((u, d)) = self.settle_next() {
                if self.group_mark[u] == epoch {
                    open -= 1;
                    best_exit = best_exit.min(d);
                }
            }
        }
        if best_exit.is_finite() {
            best_exit
        } else {
            0.0
        }
    }

    /// Make tile `t`'s key exact (or provably >= `best`), settling bound groups only as far as needed.
    unsafe fn resolve_tile(&mut self, t: usize) {
        self.stats[5] += 1;
        let mut pending = std::mem::take(&mut self.work[t].pending);
        let mut exact = self.work[t].exact_min;
        // Arrivals whose group is settled are exact now. For the rest only the cheapest arrival per group
        // matters (`bounded` grows with the cost), so keep that, cheapest first. `open` is (group, cheapest
        // cost) sorted by group; its groups carry this resolution's epoch in `group_mark` (no hash map).
        let mut open = std::mem::take(&mut self.open_scratch);
        open.clear();
        for &(c, g) in &pending {
            if self.group_done[g as usize] {
                exact = exact.min(bounded(c, self.group_dist[g as usize]));
            } else {
                open.push((g, c));
            }
        }
        pending.clear();
        open.sort_unstable_by(|a, b| a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)));
        open.dedup_by_key(|x| x.0); // keeps the cheapest arrival of each group
        let epoch = self.next_epoch();
        for &(g, _) in &open {
            self.group_mark[g as usize] = epoch;
        }
        let mut order = std::mem::take(&mut self.order_scratch);
        order.clear();
        order.extend(open.iter().map(|&(g, c)| (c, g)));
        order.sort_unstable_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
        // With goal direction an open arrival (c, g) is bounded by `bounded(c, floor - pot(g))`. The smallest of
        // those is at least `max(min c, (min (c - pot) + floor) * (1 - slack))`, so the arrivals are also kept in
        // `(c - pot)` order. Without landmarks pot == 0 and both orders agree (the bound is `bounded(min c, floor)`).
        let mut by_reduced: Vec<(f64, u32)> = Vec::new();
        if self.lm_on {
            by_reduced = order.iter().map(|&(c, g)| (sub_down(c, self.pot(g as usize)), g)).collect();
            by_reduced.sort_unstable_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
        }
        let mut first = 0usize;
        let mut first_reduced = 0usize;
        let mut reachable = true;
        loop {
            while first < order.len() && self.group_done[order[first].1 as usize] {
                first += 1;
            }
            if first == order.len() {
                break;
            }
            let Some(floor) = self.bound_floor() else {
                reachable = false; // every reachable group is settled: the open arrivals cannot reach the target
                break;
            };
            let lower = if self.lm_on {
                while self.group_done[by_reduced[first_reduced].1 as usize] {
                    first_reduced += 1; // terminates: some arrival is still open (`first` above)
                }
                let reduced = by_reduced[first_reduced].0;
                order[first].0.max(sub_down(floor, -reduced) * (1.0 - BOUND_ROUNDING_SLACK))
            } else {
                bounded(order[first].0, floor)
            };
            if lower >= exact.min(self.best) {
                break; // every open arrival is at least the key (or at least `best`)
            }
            match self.settle_next() {
                Some((u, d)) => {
                    if self.group_mark[u] == epoch {
                        if let Ok(i) = open.binary_search_by(|x| x.0.cmp(&(u as u32))) {
                            exact = exact.min(bounded(open[i].1, d));
                        }
                    }
                }
                None => {
                    reachable = false;
                    break;
                }
            }
        }
        let mut key = exact;
        if reachable {
            for &(c, g) in &order[first..] {
                if !self.group_done[g as usize] {
                    pending.push((c, g));
                }
            }
            if let (Some(&(c, _)), Some(floor)) = (pending.first(), self.bound_floor()) {
                if self.lm_on {
                    let reduced = by_reduced[first_reduced..]
                        .iter()
                        .filter(|(_, g)| !self.group_done[*g as usize])
                        .map(|&(r, _)| r)
                        .next()
                        .unwrap_or(f64::INFINITY);
                    key = key.min(c.max(sub_down(floor, -reduced) * (1.0 - BOUND_ROUNDING_SLACK)));
                } else {
                    key = key.min(bounded(c, floor));
                }
            }
        }
        self.open_scratch = open;
        self.order_scratch = order;
        let w = &mut self.work[t];
        w.exact_min = exact;
        w.pending = pending;
        w.minimum = Some(key);
        w.key_exact = true;
    }

    /// A fresh epoch for `group_mark` (marks of earlier scans never equal it).
    #[inline]
    fn next_epoch(&mut self) -> u32 {
        self.mark_epoch = self.mark_epoch.wrapping_add(1);
        if self.mark_epoch == 0 {
            self.group_mark.iter_mut().for_each(|m| *m = 0);
            self.mark_epoch = 1;
        }
        self.mark_epoch
    }

    unsafe fn arrive_at_ghost(
        &mut self,
        target_tile: u32,
        ghost_slot: u32,
        cost: f64,
        parent: LabelParent,
    ) -> Result<(), i32> {
        let tt = target_tile as usize;
        if tt >= self.work.len() {
            return Err(INVALID);
        }
        // 1. Direct completion if target_tile is a goal tile
        let gidx = self.goal_index[tt];
        if gidx != NONE {
            let gt = &self.goal_tiles[gidx as usize];
            let gi = (ghost_slot as usize).checked_sub(gt.edges).ok_or(INVALID)?;
            let gd = *gt.ghost_dist.get(gi).ok_or(INVALID)?;
            if gd.is_finite() {
                let total = cost + gd;
                if total < self.best {
                    self.best = total;
                    self.completion = BestCompletion::GoalGhost {
                        parent,
                        goal_tile_idx: gidx,
                        ghost_slot,
                    };
                }
            }
        }

        // 2. Check lower bound before enqueuing for transit through target_tile. With a known route the
        //    bound is settled until it decides `bound >= best`; before that it may stay provisional.
        let (bound, exact, grp) = if self.bounds.is_some() {
            let grp = self.group_of_slot(tt, ghost_slot)?;
            let (b, e) = self.bound_at_least(grp, cost, self.best);
            (b, e, grp as u32)
        } else {
            (cost, true, NONE)
        };
        if bound >= self.best {
            return Ok(());
        }

        // Deduplicate dominated arrivals at the exact same ghost slot; a cheaper one replaces the slot's label.
        let orig_edges = self.orig_edges(tt);
        self.touch(tt);
        let mut reuse = None;
        if orig_edges > 0 {
            if let Some(gi) = (ghost_slot as usize).checked_sub(orig_edges) {
                let work = &mut self.work[tt];
                if work.ghost_ids.len() <= gi {
                    work.ghost_ids.resize(gi + 1, NONE);
                }
                let id = work.ghost_ids[gi];
                if id != NONE {
                    if cost >= self.labels[id as usize].cost {
                        return Ok(());
                    }
                    reuse = Some(id);
                } else {
                    reuse = Some(NONE);
                }
            }
        }

        // `seq`: this arrival's creation number as if every arrival made a new label (see `QItem`)
        let seq = self.next_seq()?;
        let node = match reuse {
            Some(id) if id != NONE => id,
            _ => {
                if self.states >= self.limit {
                    return Err(LIMIT);
                }
                self.states += 1;
                self.labels.len() as u32
            }
        };
        let (kind, index) = match parent {
            LabelParent::Label(p) => (PARENT_LABEL, p),
            LabelParent::StartDirect(si) => (PARENT_START_DIRECT, si),
            LabelParent::StartExit { start_tile_idx, exit_edge } => {
                self.start_exits.push((start_tile_idx, exit_edge));
                (PARENT_START_EXIT, (self.start_exits.len() - 1) as u32)
            }
        };
        let label = LabelV2 {
            cost,
            parent: index,
            tile: target_tile,
            local: NONE,
            slot: ghost_slot,
            core_node: NONE,
            flags: kind | LABEL_GHOST,
        };
        match reuse {
            Some(id) if id != NONE => {
                // the old arrival's queue entry (if any) no longer matches the label's cost and is skipped
                self.labels[id as usize] = label;
                self.ghost_reuses.push(self.labels.len() as u32);
                self.stats[8] += 1;
            }
            Some(_) => {
                self.labels.push(label);
                let gi = ghost_slot as usize - orig_edges;
                self.work[tt].ghost_ids[gi] = node;
            }
            None => self.labels.push(label),
        }
        let work = &mut self.work[tt];
        let old = work.minimum.unwrap_or(f64::INFINITY);
        let minimum = old.min(bound);
        let changed = work.minimum != Some(minimum);
        if exact {
            work.exact_min = work.exact_min.min(bound);
            if bound < old {
                work.key_exact = true; // the new exact bound is below every other arrival's (lower) key
            }
        } else {
            work.pending.push((cost, grp));
            if bound < old {
                work.key_exact = false;
            }
        }
        work.minimum = Some(minimum);
        work.queue.push(QItem { cost, node, seq });
        if changed {
            self.tile_heap.push(Item { cost: minimum, node: target_tile });
        }
        Ok(())
    }

    unsafe fn add_start_tile(&mut self, page: &FullPage) -> Result<(), i32> {
        let tile = page.tile as usize;
        if tile >= self.work.len() {
            return Err(INVALID);
        }
        let edges = page.edges as usize;
        let slots = page.slots as usize;
        let arcs = page.arcs as usize;
        let offsets = slice::from_raw_parts(page.offsets, slots + 1);
        let outgoing = if arcs == 0 { &[] } else { slice::from_raw_parts(page.outgoing, arcs) };
        let weights = if arcs == 0 { &[] } else { slice::from_raw_parts(page.weights, arcs) };
        let heads = if edges == 0 { &[] } else { slice::from_raw_parts(page.heads, edges) };
        let dst_slots = if edges == 0 { &[] } else { slice::from_raw_parts(page.slots_at_head, edges) };

        if !self.origin_done && self.bounds.is_some() {
            // Goal direction for the bound solve: every route first arrives at a ghost that an exit of a start
            // tile (or a start edge itself) leads to. The first start tile is enough (others only lose some
            // pruning, never exactness).
            let mut origin = Vec::new();
            for e in 0..edges {
                if heads[e] != page.tile && dst_slots[e] != NONE {
                    if let Ok(g) = self.group_of_slot(heads[e] as usize, dst_slots[e]) {
                        origin.push(g);
                    }
                }
            }
            for s in &self.starts {
                if s.slot != NONE && s.head != s.edge.tile {
                    if let Ok(g) = self.group_of_slot(s.head as usize, s.slot) {
                        origin.push(g);
                    }
                }
            }
            self.init_origin(&origin);
        }

        let mut dist = vec![f64::INFINITY; edges];
        let mut pred_edge = vec![NONE; edges];
        let mut pred_start = vec![NONE; edges];
        let mut heap = std::mem::take(&mut self.local_heap);
        heap.reset(edges);

        let st_idx = self.start_tiles.len() as u32;
        let gidx = self.goal_index[tile];

        // Collect direct exits first to avoid borrow conflicts
        let mut direct_exits: Vec<(u32, u32, f64, u32)> = Vec::new();
        for (si, start) in self.starts.iter().enumerate() {
            if start.edge.tile != page.tile {
                continue;
            }
            let cost0 = ((1.0 - start.fraction) * start.seconds).max(1e-6);
            // Same-edge completion check
            for end in &self.targets {
                if start.edge == end.edge && end.fraction >= start.fraction {
                    let total = cost0 + self.target_offset_arc(end);
                    if total < self.best {
                        self.best = total;
                        self.completion = BestCompletion::SameEdge(si as u32);
                    }
                }
            }
            if start.slot == NONE {
                continue;
            }
            if start.head != page.tile {
                direct_exits.push((start.head, start.slot, cost0, si as u32));
            } else {
                // Start-copy trick: relax outgoing turns of start.slot first!
                let sl = start.slot as usize;
                let s = offsets[sl] as usize;
                let e = offsets[sl + 1] as usize;
                for a in s..e {
                    let v = outgoing[a] as usize;
                    let nd = cost0 + weights[a];
                    if nd < self.best && nd < dist[v] {
                        if dist[v] == f64::INFINITY {
                            if self.states >= self.limit {
                                return Err(LIMIT);
                            }
                            self.states += 1;
                        }
                        dist[v] = nd;
                        pred_edge[v] = NONE;
                        pred_start[v] = si as u32;
                        heap.push_or_decrease(v as u32, nd);
                    }
                }
            }
        }

        for (head, slot, cost0, si) in direct_exits {
            self.arrive_at_ghost(head, slot, cost0, LabelParent::StartDirect(si))?;
        }

        // Compute minimum remaining lower bound across all exits of S (valid when S is not a goal tile)
        // Without a known route the exit bound cannot prune this loop (no completion can be found in it,
        // since this is not a goal tile), so it is computed only when `best` is already finite.
        let mut min_rem = 0.0f64;
        if gidx == NONE && self.bounds.is_some() && self.best.is_finite() {
            let tile_id = page.tile;
            let mut exits = (0..edges)
                .filter(|&e| heads[e] != tile_id && dst_slots[e] != NONE)
                .map(|e| (heads[e], dst_slots[e]));
            min_rem = self.exit_bound(&mut exits);
        }

        let mut exit_arrivals: Vec<(u32, u32, f64, u32)> = Vec::new();
        while let Some((cost, node)) = heap.pop() {
            let u = node as usize;
            if cost >= self.best {
                break;
            }
            if min_rem > 0.0 && (cost + min_rem) * (1.0 - BOUND_ROUNDING_SLACK) >= self.best {
                break;
            }
            self.expansions += 1;

            // Check same-tile completion via goal reverse Dijkstra
            if gidx != NONE {
                let gd = self.goal_tiles[gidx as usize].local_dist[u];
                if gd.is_finite() {
                    let total = cost + gd;
                    if total < self.best {
                        self.best = total;
                        self.completion = BestCompletion::SameTile {
                            start_tile_idx: st_idx,
                            goal_tile_idx: gidx,
                            edge: u as u32,
                        };
                    }
                }
            }

            let sl = dst_slots[u];
            if sl == NONE {
                continue;
            }
            if heads[u] != page.tile {
                exit_arrivals.push((heads[u], sl, cost, u as u32));
                continue;
            }
            let s = offsets[sl as usize] as usize;
            let e = offsets[sl as usize + 1] as usize;
            for a in s..e {
                let v = outgoing[a] as usize;
                let nd = cost + weights[a];
                if nd < self.best && nd < dist[v] {
                    if dist[v] == f64::INFINITY {
                        if self.states >= self.limit {
                            return Err(LIMIT);
                        }
                        self.states += 1;
                    }
                    dist[v] = nd;
                    pred_edge[v] = u as u32;
                    pred_start[v] = NONE;
                    heap.push_or_decrease(v as u32, nd);
                }
            }
        }
        self.local_heap = heap;

        self.start_tiles.push(StartTile {
            tile: page.tile,
            pred_edge,
            pred_start,
            slots: dst_slots.to_vec(),
        });

        for (head, slot, cost, exit_edge) in exit_arrivals {
            self.arrive_at_ghost(
                head,
                slot,
                cost,
                LabelParent::StartExit {
                    start_tile_idx: st_idx,
                    exit_edge,
                },
            )?;
        }
        Ok(())
    }

    /// The tile with the smallest queued minimum (ties: smallest tile id), if below the best route.
    /// A heap with lazy deletion: an entry is current only while it equals its tile's `minimum`, so this
    /// does not scan every tile per sweep (that was O(tiles) per sweep: ~20 M steps per long trip nationally).
    /// A provisional key (lower than exact) is made exact first and re-queued, so tiles are chosen in the
    /// same order as with eagerly computed bounds.
    fn next(&mut self) -> Option<u32> {
        while let Some(&Item { cost, node }) = self.tile_heap.peek() {
            let w = &self.work[node as usize];
            let current = w.minimum.is_some_and(|m| m.to_bits() == cost.to_bits());
            if !current {
                self.tile_heap.pop();
                continue;
            }
            if cost >= self.best {
                return None;
            }
            if !w.key_exact {
                self.tile_heap.pop();
                unsafe { self.resolve_tile(node as usize) };
                if let Some(key) = self.work[node as usize].minimum {
                    self.tile_heap.push(Item { cost: key, node });
                }
                continue;
            }
            return Some(node);
        }
        None
    }

    unsafe fn sweep_core(&mut self, page: &CorePage, alpha: f64, beta: f64) -> Result<(), i32> {
        self.stats[2] += 1;
        let tile = page.tile as usize;
        let orig_edges = page.orig_edges as usize;
        let core_edges = page.core_edges as usize;
        let ghosts = page.ghosts as usize;
        let total_slots = core_edges + ghosts;
        let arcs = page.core_arcs as usize;

        let work = self.work.get_mut(tile).ok_or(INVALID)?;
        let mut ids = std::mem::take(&mut work.ids);
        if ids.is_empty() {
            ids.resize(core_edges, NONE);
        } else if ids.len() != core_edges {
            return Err(INVALID);
        }

        let offsets = slice::from_raw_parts(page.offsets, total_slots + 1);
        let outgoing = if arcs == 0 { &[] } else { slice::from_raw_parts(page.outgoing, arcs) };
        let c0 = if arcs == 0 { &[] } else { slice::from_raw_parts(page.c0, arcs) };
        // A core without affine columns (a tile without traffic) has ca == cb == 0, so its weight is c0 itself:
        // `c0 + alpha * 0 + beta * 0` is exactly `c0` (adding a signed zero to a positive value).
        let affine = arcs > 0 && !page.ca.is_null() && !page.cb.is_null();
        let ca = if affine { slice::from_raw_parts(page.ca, arcs) } else { &[] };
        let cb = if affine { slice::from_raw_parts(page.cb, arcs) } else { &[] };
        let heads = if core_edges == 0 { &[] } else { slice::from_raw_parts(page.heads, core_edges) };
        let slots = if core_edges == 0 { &[] } else { slice::from_raw_parts(page.slots_at_head, core_edges) };

        // Minimum remaining lower bound across the exits of this core page. It prunes only once a route is
        // known, so it is computed at that point (the first time `best` is finite during this sweep).
        let mut min_rem = 0.0f64;
        let mut have_min_rem = self.bounds.is_none();
        let tile_id = page.tile;
        let exit_bound = |q: &mut Self| -> f64 {
            let mut exits = (0..core_edges)
                .filter(|&c| heads[c] != tile_id && slots[c] != NONE)
                .map(|c| (heads[c], slots[c]));
            q.exit_bound(&mut exits)
        };

        while let Some(item) = self.work[tile].queue.pop() {
            if item.cost >= self.best {
                self.work[tile].queue.clear();
                break;
            }
            if !have_min_rem && self.best.is_finite() {
                min_rem = exit_bound(self);
                have_min_rem = true;
            }
            if min_rem > 0.0 && (item.cost + min_rem) * (1.0 - BOUND_ROUNDING_SLACK) >= self.best {
                self.work[tile].queue.clear();
                break;
            }
            let current = self.labels[item.node as usize];
            if item.cost != current.cost {
                continue;
            }
            self.expansions += 1;
            let core_slot = if current.is_ghost() {
                let gi = (current.slot as usize).checked_sub(orig_edges).ok_or(INVALID)?;
                core_edges + gi
            } else {
                current.core_node as usize
            };
            if core_slot >= total_slots {
                return Err(INVALID);
            }
            let s = offsets[core_slot] as usize;
            let e = offsets[core_slot + 1] as usize;
            for a in s..e {
                let v = outgoing[a] as usize;
                let w = if affine { c0[a] + alpha * ca[a] + beta * cb[a] } else { c0[a] };
                let ncost = item.cost + w;
                let id = ids[v];
                if ncost >= self.best || (id != NONE && ncost >= self.labels[id as usize].cost) {
                    continue;
                }
                let head = heads[v];
                let head_slot = slots[v];
                let step = StepV2 {
                    tile: page.tile,
                    local: a as u32,
                    slot: if head != page.tile { head_slot } else { NONE },
                    kind: STEP_CORE,
                };
                let label = LabelV2::swept(ncost, item.node, step, v as u32);
                let (new_node, seq) = if id == NONE {
                    if self.states >= self.limit {
                        return Err(LIMIT);
                    }
                    self.states += 1;
                    let seq = self.next_seq()?;
                    let idx = self.labels.len() as u32;
                    self.labels.push(label);
                    ids[v] = idx;
                    (idx, seq)
                } else {
                    self.labels[id as usize] = label;
                    (id, self.seq_of(id))
                };
                if head != page.tile {
                    if head_slot != NONE {
                        self.arrive_at_ghost(head, head_slot, ncost, LabelParent::Label(new_node))?;
                    }
                } else {
                    if !have_min_rem && self.best.is_finite() {
                        min_rem = exit_bound(self);
                        have_min_rem = true;
                    }
                    if min_rem == 0.0 || (ncost + min_rem) * (1.0 - BOUND_ROUNDING_SLACK) < self.best {
                        self.work[tile].queue.push(QItem {
                            cost: ncost,
                            node: new_node,
                            seq,
                        });
                    }
                }
            }
        }

        self.work[tile].ids = ids;
        self.work[tile].reset_key();
        Ok(())
    }

    unsafe fn sweep_full(&mut self, page: &FullPage) -> Result<(), i32> {
        self.stats[3] += 1;
        let tile = page.tile as usize;
        let edges = page.edges as usize;
        let slots_cnt = page.slots as usize;
        let arcs = page.arcs as usize;

        let work = self.work.get_mut(tile).ok_or(INVALID)?;
        let mut ids = std::mem::take(&mut work.ids);
        if ids.is_empty() {
            ids.resize(edges, NONE);
        } else if ids.len() != edges {
            return Err(INVALID);
        }

        let offsets = slice::from_raw_parts(page.offsets, slots_cnt + 1);
        let outgoing = if arcs == 0 { &[] } else { slice::from_raw_parts(page.outgoing, arcs) };
        let weights = if arcs == 0 { &[] } else { slice::from_raw_parts(page.weights, arcs) };
        let heads = if edges == 0 { &[] } else { slice::from_raw_parts(page.heads, edges) };
        let dst_slots = if edges == 0 { &[] } else { slice::from_raw_parts(page.slots_at_head, edges) };

        while let Some(item) = self.work[tile].queue.pop() {
            if item.cost >= self.best {
                self.work[tile].queue.clear();
                break;
            }
            let current = self.labels[item.node as usize];
            if item.cost != current.cost {
                continue;
            }
            self.expansions += 1;
            let slot = current.slot as usize;
            if slot >= slots_cnt {
                return Err(INVALID);
            }
            let s = offsets[slot] as usize;
            let e = offsets[slot + 1] as usize;
            for a in s..e {
                let v = outgoing[a] as usize;
                let ncost = item.cost + weights[a];
                let id = ids[v];
                if ncost >= self.best || (id != NONE && ncost >= self.labels[id as usize].cost) {
                    continue;
                }
                let head = heads[v];
                let head_slot = dst_slots[v];
                let step = StepV2 {
                    tile: page.tile,
                    local: v as u32,
                    slot: head_slot,
                    kind: STEP_FULL,
                };
                let label = LabelV2::swept(ncost, item.node, step, NONE);
                let (new_node, seq) = if id == NONE {
                    if self.states >= self.limit {
                        return Err(LIMIT);
                    }
                    self.states += 1;
                    let seq = self.next_seq()?;
                    let idx = self.labels.len() as u32;
                    self.labels.push(label);
                    ids[v] = idx;
                    (idx, seq)
                } else {
                    self.labels[id as usize] = label;
                    (id, self.seq_of(id))
                };
                if head != page.tile {
                    if head_slot != NONE {
                        self.arrive_at_ghost(head, head_slot, ncost, LabelParent::Label(new_node))?;
                    }
                } else if head_slot != NONE {
                    self.work[tile].queue.push(QItem {
                        cost: ncost,
                        node: new_node,
                        seq,
                    });
                }
            }
        }

        self.work[tile].ids = ids;
        self.work[tile].reset_key();
        Ok(())
    }

    fn append_start_prefix(&self, st_idx: u32, exit_edge: u32, out: &mut Vec<StepV2>) {
        let st = &self.start_tiles[st_idx as usize];
        let mut rev = Vec::new();
        let mut cur = exit_edge;
        loop {
            rev.push(StepV2 {
                tile: st.tile,
                local: cur,
                slot: st.slots[cur as usize],
                kind: STEP_FULL,
            });
            let p = st.pred_edge[cur as usize];
            if p == NONE {
                let si = st.pred_start[cur as usize] as usize;
                let s = self.starts[si];
                rev.push(StepV2 {
                    tile: s.edge.tile,
                    local: s.edge.local,
                    slot: s.slot,
                    kind: STEP_FULL,
                });
                break;
            }
            cur = p;
        }
        rev.reverse();
        out.extend(rev);
    }

    fn append_goal_suffix(&self, gidx: u32, start_slot: u32, out: &mut Vec<StepV2>) {
        let gt = &self.goal_tiles[gidx as usize];
        let mut cur = gt.next_edge[start_slot as usize];
        while cur != NONE {
            out.push(StepV2 {
                tile: gt.tile,
                local: cur,
                slot: gt.slots[cur as usize],
                kind: STEP_FULL,
            });
            cur = gt.next_edge[cur as usize];
        }
    }

    fn report(&mut self, report: &mut ReportV2) -> Result<(), i32> {
        report.states = self.states;
        report.expansions = self.expansions;
        if let Some(tile) = self.next() {
            report.next = tile;
            return Ok(());
        }
        if !self.best.is_finite() {
            return Err(UNREACHABLE);
        }
        self.path.clear();
        let mut built = Vec::new();
        match self.completion {
            BestCompletion::None => return Err(UNREACHABLE),
            BestCompletion::SameEdge(si) => {
                let s = self.starts[si as usize];
                built.push(StepV2 {
                    tile: s.edge.tile,
                    local: s.edge.local,
                    slot: s.slot,
                    kind: STEP_FULL,
                });
            }
            BestCompletion::SameTile {
                start_tile_idx,
                goal_tile_idx,
                edge,
            } => {
                self.append_start_prefix(start_tile_idx, edge, &mut built);
                self.append_goal_suffix(goal_tile_idx, edge, &mut built);
            }
            BestCompletion::GoalGhost {
                mut parent,
                goal_tile_idx,
                ghost_slot,
            } => {
                let mut mid = Vec::new();
                let origin = loop {
                    match parent {
                        LabelParent::Label(nid) => {
                            let lbl = self.labels[nid as usize];
                            if !lbl.is_ghost() {
                                mid.push(lbl.step());
                            }
                            parent = lbl.parent(&self.start_exits);
                        }
                        other => break other,
                    }
                };
                match origin {
                    LabelParent::StartDirect(si) => {
                        let s = self.starts[si as usize];
                        built.push(StepV2 {
                            tile: s.edge.tile,
                            local: s.edge.local,
                            slot: s.slot,
                            kind: STEP_FULL,
                        });
                    }
                    LabelParent::StartExit {
                        start_tile_idx,
                        exit_edge,
                    } => {
                        self.append_start_prefix(start_tile_idx, exit_edge, &mut built);
                    }
                    LabelParent::Label(_) => unreachable!(),
                }
                mid.reverse();
                built.extend(mid);
                self.append_goal_suffix(goal_tile_idx, ghost_slot, &mut built);
            }
        }
        self.path = built;
        report.next = NONE;
        report.cost = self.best - self.offset;
        report.path = self.path.as_ptr();
        report.length = self.path.len();
        Ok(())
    }
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_begin_v1(
    tiles: u32,
    limit: u32,
    starts: *const Endpoint,
    n_starts: usize,
    targets: *const Endpoint,
    n_targets: usize,
    bounds: *const BoundsGraph,
    out_handle: *mut *mut QueryV2,
) -> i32 {
    status(|| {
        let query = QueryV2::create(
            tiles,
            limit,
            slice::from_raw_parts(starts, n_starts),
            slice::from_raw_parts(targets, n_targets),
            (!bounds.is_null()).then_some(bounds),
        )?;
        *out_handle = Box::into_raw(Box::new(query));
        Ok(())
    })
}

/// Start a new query on an existing handle (a workspace from `opennav_tiles_v2_begin_v1`): the same as freeing it
/// and beginning again, but it reuses the allocations and undoes only what the last query touched (#56 WP1.3).
/// Valid after a query that returned 0, LIMIT (-2) or UNREACHABLE (-3); after any other error free the handle.
/// A handle is single-threaded: use one per thread. `bounds` may be shared by any number of handles.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_reset_v1(
    handle: *mut QueryV2,
    tiles: u32,
    limit: u32,
    starts: *const Endpoint,
    n_starts: usize,
    targets: *const Endpoint,
    n_targets: usize,
    bounds: *const BoundsGraph,
) -> i32 {
    status(|| {
        let q = handle.as_mut().ok_or(INVALID)?;
        q.begin(
            tiles,
            limit,
            slice::from_raw_parts(starts, n_starts),
            slice::from_raw_parts(targets, n_targets),
            (!bounds.is_null()).then_some(bounds),
        )
    })
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_add_goal_v1(handle: *mut QueryV2, page: *const FullPage) -> i32 {
    status(|| (&mut *handle).add_goal_tile(&*page))
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_solve_bounds_v1(handle: *mut QueryV2) -> i32 {
    status(|| (&mut *handle).solve_bounds())
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_add_start_v1(handle: *mut QueryV2, page: *const FullPage) -> i32 {
    status(|| (&mut *handle).add_start_tile(&*page))
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_report_v1(handle: *mut QueryV2, report: *mut ReportV2) -> i32 {
    status(|| (&mut *handle).report(&mut *report))
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_step_core_v1(
    handle: *mut QueryV2,
    page: *const CorePage,
    alpha: f64,
    beta: f64,
    report: *mut ReportV2,
) -> i32 {
    status(|| {
        let q = &mut *handle;
        q.sweep_core(&*page, alpha, beta)?;
        q.report(&mut *report)
    })
}

/// Sweep tiles for as long as the next tile has a resident search core in `cores` (one pointer per tile,
/// null when not resident), without returning to the caller between sweeps. Starts from `report.next` (the
/// last report), appends each swept tile to `swept` (at most `cap`) and writes the count to `n_swept`. It
/// stops when the search ends, when the next tile has no resident core, or when `swept` is full; `report`
/// then describes the state exactly as after the last single step.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_run_cores_v1(
    handle: *mut QueryV2,
    cores: *const *const CorePage,
    n_tiles: usize,
    alpha: f64,
    beta: f64,
    swept: *mut u32,
    cap: usize,
    n_swept: *mut usize,
    report: *mut ReportV2,
) -> i32 {
    status(|| {
        let q = &mut *handle;
        *n_swept = 0;
        if n_tiles != q.work.len() || cores.is_null() || (cap > 0 && swept.is_null()) {
            return Err(INVALID);
        }
        let table = slice::from_raw_parts(cores, n_tiles);
        let out = if cap == 0 { &mut [][..] } else { slice::from_raw_parts_mut(swept, cap) };
        let mut n = 0usize;
        let mut next = (*report).next;
        while next != NONE && n < cap {
            let page = *table.get(next as usize).ok_or(INVALID)?;
            if page.is_null() {
                break;
            }
            if (*page).tile != next {
                return Err(INVALID);
            }
            q.sweep_core(&*page, alpha, beta)?;
            q.report(&mut *report)?;
            out[n] = next;
            n += 1;
            *n_swept = n;
            next = (*report).next;
        }
        Ok(())
    })
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_step_full_v1(
    handle: *mut QueryV2,
    page: *const FullPage,
    report: *mut ReportV2,
) -> i32 {
    status(|| {
        let q = &mut *handle;
        q.sweep_full(&*page)?;
        q.report(&mut *report)
    })
}

/// Profile counters of a query (see `STATS`); copies up to `n` values, returns how many exist.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_stats_v1(handle: *const QueryV2, out: *mut u64, n: usize) -> usize {
    if handle.is_null() {
        return 0;
    }
    let q = &*handle;
    let mut values = q.stats;
    values[6] = q.labels.len() as u64;
    values[7] = q.expansions;
    let k = n.min(STATS);
    if k > 0 && !out.is_null() {
        slice::from_raw_parts_mut(out, k).copy_from_slice(&values[..k]);
    }
    STATS
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_free_v1(handle: *mut QueryV2) {
    if !handle.is_null() {
        drop(Box::from_raw(handle));
    }
}

fn vec_bytes<T>(v: &Vec<T>) -> usize {
    v.capacity() * std::mem::size_of::<T>()
}

impl QueryV2 {
    /// Heap bytes this search state holds now (capacities, not lengths): labels, per-tile heaps and id maps,
    /// goal/start tile tables, the bounds vector and the path. Temporaries inside one call are not included.
    fn scratch_bytes(&self) -> usize {
        let mut total = std::mem::size_of::<Self>()
            + vec_bytes(&self.work)
            + vec_bytes(&self.touched_tiles)
            + self.labels.capacity_bytes()
            + vec_bytes(&self.ghost_reuses)
            + vec_bytes(&self.start_exits)
            + vec_bytes(&self.group_touched)
            + vec_bytes(&self.pot_touched)
            + vec_bytes(&self.open_scratch)
            + vec_bytes(&self.order_scratch)
            + vec_bytes(&self.starts)
            + vec_bytes(&self.targets)
            + vec_bytes(&self.goal_tiles)
            + vec_bytes(&self.goal_index)
            + vec_bytes(&self.start_tiles)
            + vec_bytes(&self.group_dist)
            + vec_bytes(&self.group_done)
            + vec_bytes(&self.group_mark)
            + vec_bytes(&self.pot)
            + vec_bytes(&self.lm_a)
            + vec_bytes(&self.lm_b)
            + self.group_heap.capacity_bytes()
            + self.local_heap.capacity_bytes()
            + self.tile_heap.capacity() * std::mem::size_of::<Item>()
            + vec_bytes(&self.path);
        for w in &self.work {
            total += w.queue.capacity() * std::mem::size_of::<QItem>()
                + vec_bytes(&w.ids)
                + vec_bytes(&w.ghost_ids)
                + vec_bytes(&w.pending);
        }
        for g in &self.goal_tiles {
            total += vec_bytes(&g.ghost_dist) + vec_bytes(&g.local_dist) + vec_bytes(&g.next_edge) + vec_bytes(&g.slots);
        }
        for s in &self.start_tiles {
            total += vec_bytes(&s.pred_edge) + vec_bytes(&s.pred_start) + vec_bytes(&s.slots);
        }
        total
    }
}

/// Search-state bytes of a live query (for the memory ledger's `scratch` line); 0 for a null handle.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_v2_scratch_bytes_v1(handle: *const QueryV2) -> u64 {
    if handle.is_null() {
        0
    } else {
        (&*handle).scratch_bytes() as u64
    }
}

/// Column pointers of one decoded unpack chunk (see `opennav.tiles.native_pages`). `width` is the byte width
/// of `root_tree`, `tree_left`, `tree_right` and `leaf_edge` (2 or 4; a u16 left child of `u16::MAX` marks a
/// leaf, as `u32::MAX` does at width 4).
#[repr(C)]
struct UnpackChunk {
    width: u32,
    n_roots: u32,
    n_tree: u32,
    n_leaf: u32,
    n_tedges: u32,
    n_eta: u32,
    root_tree: *const u8,
    tree_left: *const u8,
    tree_right: *const u8,
    leaf_edge: *const u8,
    leaf_eta_id: *const u16,
    eta: *const f64,
    t_local: *const u32,
    t_key: *const u64,
    t_length: *const f64,
    t_free: *const f64,
    t_u: *const f64,
    t_krad: *const f64,
}

#[inline]
unsafe fn read_width(p: *const u8, width: u32, i: usize) -> u32 {
    if width == 2 {
        *(p as *const u16).add(i) as u32
    } else {
        *(p as *const u32).add(i)
    }
}

/// Expand a run of core steps of one tile (`locs`: core arc ids in path order) into its transit edges, in
/// path order: local edge id, edge key, length, time at the query minute and the real (ETA) turn cost into
/// the edge. Times use the same element-wise arithmetic as the Python reference
/// (`free * clip(1 + u * (alpha + krad * beta), 0.8, 4.0)`, or `free` without traffic), so sums over them
/// are bit-identical. Writes at most `capacity` edges; returns the edge count, -4 if `capacity` is too
/// small (nothing is valid then), -1 on invalid data.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_unpack_run_v1(
    chunk: *const UnpackChunk,
    locs: *const u32,
    n_locs: usize,
    alpha: f64,
    beta: f64,
    has_traffic: i32,
    out_local: *mut u32,
    out_key: *mut u64,
    out_length: *mut f64,
    out_time: *mut f64,
    out_turn: *mut f64,
    capacity: usize,
) -> i64 {
    let call = || -> Result<i64, i32> {
        let c = &*chunk;
        if c.width != 2 && c.width != 4 {
            return Err(INVALID);
        }
        let sentinel = if c.width == 2 { u16::MAX as u32 } else { NONE };
        let (n_roots, n_tree, n_leaf) = (c.n_roots as usize, c.n_tree as usize, c.n_leaf as usize);
        let (n_tedges, n_eta) = (c.n_tedges as usize, c.n_eta as usize);
        let locs = if n_locs == 0 { &[][..] } else { slice::from_raw_parts(locs, n_locs) };
        let mut stack: Vec<u32> = Vec::with_capacity(64);
        let mut count = 0usize;
        for &loc in locs {
            let loc = loc as usize;
            if loc >= n_roots {
                return Err(INVALID);
            }
            stack.clear();
            stack.push(read_width(c.root_tree, c.width, loc));
            while let Some(tid) = stack.pop() {
                let t = tid as usize;
                if t >= n_tree {
                    return Err(INVALID);
                }
                let l = read_width(c.tree_left, c.width, t);
                let r = read_width(c.tree_right, c.width, t);
                if l != sentinel {
                    stack.push(r);
                    stack.push(l);
                    continue;
                }
                let leaf = r as usize;
                if leaf >= n_leaf {
                    return Err(INVALID);
                }
                if count >= capacity {
                    return Err(-4);
                }
                let te = read_width(c.leaf_edge, c.width, leaf) as usize;
                let eta_id = *c.leaf_eta_id.add(leaf) as usize;
                if te >= n_tedges || eta_id >= n_eta {
                    return Err(INVALID);
                }
                let free = *c.t_free.add(te);
                let time = if has_traffic != 0 {
                    let f = 1.0 + *c.t_u.add(te) * (alpha + *c.t_krad.add(te) * beta);
                    // np.clip(f, 0.8, 4.0) for non-NaN f
                    free * f.max(0.8).min(4.0)
                } else {
                    free
                };
                *out_local.add(count) = *c.t_local.add(te);
                *out_key.add(count) = *c.t_key.add(te);
                *out_length.add(count) = *c.t_length.add(te);
                *out_time.add(count) = time;
                *out_turn.add(count) = *c.eta.add(eta_id);
                count += 1;
            }
        }
        Ok(count as i64)
    };
    match catch_unwind(AssertUnwindSafe(call)) {
        Ok(Ok(n)) => n,
        Ok(Err(code)) => code as i64,
        Err(_) => INVALID as i64,
    }
}

// ---------------------------------------------------------------------------------------------------------
// Unpack blocks (compact sidecar): a tile's contraction trees, flattened per root (core arc) into its transit
// edges in path order, cut into blocks of consecutive roots. Each block is self-contained (its own transit-edge
// and ETA-turn tables) and checked by its own SHA-256, so a path reads only the blocks of the roots it uses.
//
// Layout (little-endian; every array starts at a multiple of 8 bytes; the length must match exactly):
//   0  magic b"ONUB", 4 version u16 (1), 6 flags u16 (bit 0: t_u/t_krad present, bit 1: t_local is u32),
//   8  n_roots u32, 12 n_leaves u32, 16 n_te u32, 20 n_eta u32, 24 first_root u32, 28 tile u32,
//   32 t_key u64[n_te], t_length f64[n_te], t_free f64[n_te], [t_u f64[n_te], t_krad f64[n_te]],
//      eta f64[n_eta], root_off u32[n_roots + 1], t_local (u16|u32)[n_te], leaf_te u16[n_leaves],
//      leaf_eta u16[n_leaves]
// ---------------------------------------------------------------------------------------------------------

const UNPACK_BLOCK_MAGIC: &[u8; 4] = b"ONUB";

struct UnpackBlock<'a> {
    n_roots: usize,
    first_root: u32,
    traffic: bool,
    t_key: &'a [u64],
    t_length: &'a [f64],
    t_free: &'a [f64],
    t_u: &'a [f64],
    t_krad: &'a [f64],
    eta: &'a [f64],
    root_off: &'a [u32],
    t_local16: &'a [u16],
    t_local32: &'a [u32],
    leaf_te: &'a [u16],
    leaf_eta: &'a [u16],
}

#[inline]
fn align8(x: usize) -> usize {
    (x + 7) & !7
}

/// Parse and check a block (header, sizes, alignment and every index), or INVALID.
unsafe fn parse_unpack_block<'a>(ptr: *const u8, len: usize, tile: u32) -> Result<UnpackBlock<'a>, i32> {
    if ptr.is_null() || len < 32 || (ptr as usize) % 8 != 0 {
        return Err(INVALID);
    }
    let head = slice::from_raw_parts(ptr, 32);
    let u16_at = |o: usize| u16::from_le_bytes([head[o], head[o + 1]]);
    let u32_at = |o: usize| u32::from_le_bytes([head[o], head[o + 1], head[o + 2], head[o + 3]]);
    if &head[0..4] != UNPACK_BLOCK_MAGIC || u16_at(4) != 1 || u16_at(6) & !3 != 0 || u32_at(28) != tile {
        return Err(INVALID);
    }
    let flags = u16_at(6);
    let traffic = flags & 1 != 0;
    let wide = flags & 2 != 0;
    let (n_roots, n_leaves, n_te, n_eta) = (u32_at(8) as usize, u32_at(12) as usize, u32_at(16) as usize, u32_at(20) as usize);
    let mut off = 32usize;
    let mut take = |bytes: usize| -> Result<usize, i32> {
        let at = align8(off);
        let end = at.checked_add(bytes).ok_or(INVALID)?;
        if end > len {
            return Err(INVALID);
        }
        off = end;
        Ok(at)
    };
    let f64s = n_te.checked_mul(8).ok_or(INVALID)?;
    let o_key = take(f64s)?;
    let o_len = take(f64s)?;
    let o_free = take(f64s)?;
    let (o_u, o_krad) = if traffic { (take(f64s)?, take(f64s)?) } else { (0, 0) };
    let o_eta = take(n_eta.checked_mul(8).ok_or(INVALID)?)?;
    let o_root = take((n_roots + 1).checked_mul(4).ok_or(INVALID)?)?;
    let o_local = take(n_te.checked_mul(if wide { 4 } else { 2 }).ok_or(INVALID)?)?;
    let o_lte = take(n_leaves.checked_mul(2).ok_or(INVALID)?)?;
    let o_leta = take(n_leaves.checked_mul(2).ok_or(INVALID)?)?;
    if off != len {
        return Err(INVALID);
    }
    let at = |o: usize| ptr.add(o);
    let b = UnpackBlock {
        n_roots,
        first_root: u32_at(24),
        traffic,
        t_key: slice::from_raw_parts(at(o_key) as *const u64, n_te),
        t_length: slice::from_raw_parts(at(o_len) as *const f64, n_te),
        t_free: slice::from_raw_parts(at(o_free) as *const f64, n_te),
        t_u: if traffic { slice::from_raw_parts(at(o_u) as *const f64, n_te) } else { &[] },
        t_krad: if traffic { slice::from_raw_parts(at(o_krad) as *const f64, n_te) } else { &[] },
        eta: slice::from_raw_parts(at(o_eta) as *const f64, n_eta),
        root_off: slice::from_raw_parts(at(o_root) as *const u32, n_roots + 1),
        t_local16: if wide { &[] } else { slice::from_raw_parts(at(o_local) as *const u16, n_te) },
        t_local32: if wide { slice::from_raw_parts(at(o_local) as *const u32, n_te) } else { &[] },
        leaf_te: slice::from_raw_parts(at(o_lte) as *const u16, n_leaves),
        leaf_eta: slice::from_raw_parts(at(o_leta) as *const u16, n_leaves),
    };
    if b.root_off[0] != 0 || b.root_off[n_roots] as usize != n_leaves || b.root_off.windows(2).any(|w| w[0] > w[1])
        || b.leaf_te.iter().any(|&x| x as usize >= n_te)
        || b.leaf_eta.iter().any(|&x| x as usize >= n_eta)
    {
        return Err(INVALID);
    }
    Ok(b)
}

/// Expand core arcs `roots` (tile-level ids, in path order) from checked unpack blocks, exactly like
/// `opennav_tiles_unpack_run_v1`: local edge id, key, length, time at the query minute
/// (`free * clip(1 + u * (alpha + krad * beta), 0.8, 4.0)`; `free` for a block without traffic columns, where
/// `u == 0` and the factor is exactly 1) and the real (ETA) turn cost into the edge. `blocks`/`lens` are the
/// blocks the roots use, `block_tile[j]` the tile block `j` must belong to, and `which[i]` the index (into
/// `blocks`) of the block holding `roots[i]`; the roots of a whole path (several tiles) go in one call.
/// `out_end[i]` (if not null) receives the output count after root `i`. Each block is parsed and checked once
/// per call. Returns the count, -4 if `capacity` is too small (nothing is valid then), -1 on invalid data.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_unpack_blocks_v1(
    blocks: *const *const u8,
    lens: *const usize,
    block_tile: *const u32,
    n_blocks: usize,
    roots: *const u32,
    which: *const u32,
    n_roots: usize,
    alpha: f64,
    beta: f64,
    has_traffic: i32,
    out_local: *mut u32,
    out_key: *mut u64,
    out_length: *mut f64,
    out_time: *mut f64,
    out_turn: *mut f64,
    out_end: *mut u32,
    capacity: usize,
) -> i64 {
    let call = || -> Result<i64, i32> {
        if n_blocks == 0 && n_roots > 0 {
            return Err(INVALID);
        }
        let ptrs = if n_blocks == 0 { &[][..] } else { slice::from_raw_parts(blocks, n_blocks) };
        let sizes = if n_blocks == 0 { &[][..] } else { slice::from_raw_parts(lens, n_blocks) };
        let tiles = if n_blocks == 0 { &[][..] } else { slice::from_raw_parts(block_tile, n_blocks) };
        let mut parsed: Vec<Option<UnpackBlock>> = (0..n_blocks).map(|_| None).collect();
        let roots = if n_roots == 0 { &[][..] } else { slice::from_raw_parts(roots, n_roots) };
        let which = if n_roots == 0 { &[][..] } else { slice::from_raw_parts(which, n_roots) };
        let mut count = 0usize;
        for (i, (&root, &w)) in roots.iter().zip(which).enumerate() {
            let w = w as usize;
            if w >= n_blocks {
                return Err(INVALID);
            }
            if parsed[w].is_none() {
                parsed[w] = Some(parse_unpack_block(ptrs[w], sizes[w], tiles[w])?);
            }
            let b = parsed[w].as_ref().unwrap_unchecked();
            let r = root.checked_sub(b.first_root).ok_or(INVALID)? as usize;
            if r >= b.n_roots {
                return Err(INVALID);
            }
            let (lo, hi) = (b.root_off[r] as usize, b.root_off[r + 1] as usize);
            if count + (hi - lo) > capacity {
                return Err(-4);
            }
            for leaf in lo..hi {
                let te = b.leaf_te[leaf] as usize;
                let free = b.t_free[te];
                let time = if has_traffic != 0 && b.traffic {
                    let f = 1.0 + b.t_u[te] * (alpha + b.t_krad[te] * beta);
                    free * f.max(0.8).min(4.0)
                } else {
                    free
                };
                *out_local.add(count) = if b.t_local32.is_empty() { b.t_local16[te] as u32 } else { b.t_local32[te] };
                *out_key.add(count) = b.t_key[te];
                *out_length.add(count) = b.t_length[te];
                *out_time.add(count) = time;
                *out_turn.add(count) = b.eta[b.leaf_eta[leaf] as usize];
                count += 1;
            }
            if !out_end.is_null() {
                *out_end.add(i) = u32::try_from(count).map_err(|_| INVALID)?;
            }
        }
        Ok(count as i64)
    };
    match catch_unwind(AssertUnwindSafe(call)) {
        Ok(Ok(n)) => n,
        Ok(Err(code)) => code as i64,
        Err(_) => INVALID as i64,
    }
}

/// Expand one contracted transit-core arc into its ordered sequence of leaf indices.
/// Supports compact u16 trees (`tree_width == 2`, leaf sentinel `u16::MAX`) or u32 trees
/// (`tree_width == 4`, leaf sentinel `u32::MAX`). Returns the leaf count written, or negative
/// error (-4 if `out_leaves` capacity is exceeded, -1 on invalid data).
#[no_mangle]
unsafe extern "C" fn opennav_tiles_unpack_core_v1(
    root: u32,
    tree_left: *const u8,
    tree_right: *const u8,
    n_tree: usize,
    tree_width: u32,
    n_leaf: usize,
    out_leaves: *mut u32,
    capacity: usize,
) -> i32 {
    let call = || -> Result<i32, i32> {
        let out = if capacity == 0 {
            &mut []
        } else {
            slice::from_raw_parts_mut(out_leaves, capacity)
        };
        let mut stack = Vec::with_capacity(64);
        stack.push(root);
        let mut count = 0usize;
        match tree_width {
            2 => {
                let left = slice::from_raw_parts(tree_left as *const u16, n_tree);
                let right = slice::from_raw_parts(tree_right as *const u16, n_tree);
                while let Some(tid) = stack.pop() {
                    let t = tid as usize;
                    if t >= n_tree {
                        return Err(INVALID);
                    }
                    let l = left[t];
                    let r = right[t];
                    if l == u16::MAX {
                        if (r as usize) >= n_leaf {
                            return Err(INVALID);
                        }
                        if count >= out.len() {
                            return Err(-4);
                        }
                        out[count] = r as u32;
                        count += 1;
                    } else {
                        stack.push(r as u32);
                        stack.push(l as u32);
                    }
                }
            }
            4 => {
                let left = slice::from_raw_parts(tree_left as *const u32, n_tree);
                let right = slice::from_raw_parts(tree_right as *const u32, n_tree);
                while let Some(tid) = stack.pop() {
                    let t = tid as usize;
                    if t >= n_tree {
                        return Err(INVALID);
                    }
                    let l = left[t];
                    let r = right[t];
                    if l == NONE {
                        if (r as usize) >= n_leaf {
                            return Err(INVALID);
                        }
                        if count >= out.len() {
                            return Err(-4);
                        }
                        out[count] = r;
                        count += 1;
                    } else {
                        stack.push(r);
                        stack.push(l);
                    }
                }
            }
            _ => return Err(INVALID),
        }
        Ok(count as i32)
    };
    catch_unwind(AssertUnwindSafe(call))
        .unwrap_or(Err(INVALID))
        .unwrap_or_else(|e| e)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn transit_core_contracts_chain_and_prunes_dead_end() {
        // Tile 0: ghost 4 -> edge 0 -> edge 1 -> edge 2 (exit to tile 1, slot 0)
        // plus dead-end branch edge 0 -> edge 3 (no exit)
        let arc_off = [0i64, 2, 3, 3, 3, 4];
        let arc_out = [1u32, 3, 2, 0];
        let dst_tile = [0u32, 0, 1, 0];
        let dst_slot = [0u32, 1, 0, 3];
        let free = [10.0, 20.0, 30.0, 5.0];
        let u_coeff = [0.2, 0.3, 0.1, 0.05];
        let k_rad = [0.5, -0.2, 0.1, 0.0];
        let route_turn = [1.0, 2.0, 3.0, 4.0];
        let eta_id = [0u16, 1, 2, 3];
        let hull = [[0.0, 0.0], [1.25, 1.0], [1.25, -1.0]];

        let res = build_transit_core_inner(
            0,
            4,
            1,
            &arc_off,
            &arc_out,
            &dst_tile,
            &dst_slot,
            &free,
            &u_coeff,
            &k_rad,
            &route_turn,
            &eta_id,
            &hull,
        )
        .unwrap();

        assert_eq!(res.ok, 1);
        // Only exit edge 2 survives in core_edges; edges 0 and 1 contracted, edge 3 pruned!
        assert_eq!(res.core_edges, 1);
        assert_eq!(res.orig_local, vec![2]);
        assert_eq!(res.arc_out, vec![0]); // ghost 0 -> core node 0 (exit edge 2)
        // Check exact affine sum at arbitrary (alpha=0.8, beta=-0.3)
        let alpha = 0.8;
        let beta = -0.3;
        let expected = (4.0 + 10.0 * (1.0 + 0.2 * (alpha + 0.5 * beta)))
            + (1.0 + 20.0 * (1.0 + 0.3 * (alpha - 0.2 * beta)))
            + (3.0 + 30.0 * (1.0 + 0.1 * (alpha + 0.1 * beta)));
        let actual = res.c0[0] + alpha * res.ca[0] + beta * res.cb[0];
        assert!((actual - expected).abs() < 1e-12);
        // Unpack tree via FFI helper should yield 3 leaves: orig edges 0, 1, 2
        let mut out_leaves = [0u32; 8];
        let n = unsafe {
            opennav_tiles_unpack_core_v1(
                res.root_tree[0],
                res.tree_left.as_ptr() as *const u8,
                res.tree_right.as_ptr() as *const u8,
                res.tree_left.len(),
                4,
                res.leaf_edge.len(),
                out_leaves.as_mut_ptr(),
                out_leaves.len(),
            )
        };
        assert_eq!(n, 3);
        let edges_out: Vec<u32> = out_leaves[..n as usize]
            .iter()
            .map(|&l| res.t_local[res.leaf_edge[l as usize] as usize])
            .collect();
        assert_eq!(edges_out, vec![0, 1, 2]);
    }

    /// Random bound graph: A* with landmark potentials settles every group with exactly the Dijkstra distance,
    /// and `floor - pot(g)` never exceeds the distance of an unsettled group.
    #[test]
    fn merged_static_search_matches_the_two_searches_bit_for_bit() {
        // Random sparse graphs, with ties (weights on a coarse grid) and unreachable parts: the merged search
        // gives the exit distances of `dijkstra_targets` and, up to the limit, the distances of
        // `dijkstra_single`, exactly; nodes beyond the limit read as above it.
        let mut seed = 0x9e3779b97f4a7c15u64;
        let mut rnd = |m: u64| {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed % m
        };
        for case in 0..300 {
            let n = 2 + rnd(60) as usize;
            let mut adj = vec![Vec::new(); n];
            for u in 0..n {
                for _ in 0..rnd(4) {
                    let w = if case % 2 == 0 { (1 + rnd(5)) as f64 * 0.25 } else { 1e-6 + rnd(1000) as f64 * 0.137 };
                    adj[u].push((rnd(n as u64) as u32, w));
                }
            }
            let mut off = vec![0i64];
            let (mut out, mut w) = (Vec::new(), Vec::new());
            for list in &adj {
                for &(v, x) in list {
                    out.push(v);
                    w.push(x);
                }
                off.push(out.len() as i64);
            }
            let source = rnd(n as u64) as usize;
            let mut exits: Vec<usize> = (0..n).filter(|&v| v != source && rnd(4) == 0).collect();
            exits.dedup();
            let mut flag = vec![false; n];
            let mut d1 = vec![0.0; n];
            let mut heap = BinaryHeap::new();
            // active targets, as `reach_in` makes them: every exit the source reaches, plus (at random) exits it
            // does not reach (reached from another ghost); an inactive exit is never reached
            let mut full = vec![0.0; n];
            dijkstra_single(n, &off, &out, &w, source, f64::INFINITY, &mut full, &mut heap);
            for &x in &exits {
                flag[x] = full[x].is_finite() || rnd(3) != 0;
            }
            let active = flag.iter().filter(|&&f| f).count();
            if active == 0 {
                continue;
            }
            dijkstra_targets(n, &off, &out, &w, source, &flag, active, &mut d1, &mut heap);
            let mut mx = 0.0f64;
            for &x in &exits {
                if d1[x].is_finite() {
                    mx = mx.max(d1[x] * (1.0 + 1e-9) + 1e-9);
                }
            }
            let mut d3 = vec![0.0; n];
            let lim = dijkstra_targets_then_limit(&off, &out, &w, source, &flag, active, &exits, &mut d3, &mut heap);
            assert_eq!(lim.to_bits(), mx.to_bits(), "case {case}");
            for &x in &exits {
                assert_eq!(d1[x].to_bits(), d3[x].to_bits(), "case {case} exit {x}");
            }
            if mx > 0.0 {
                let mut d2 = vec![0.0; n];
                dijkstra_single(n, &off, &out, &w, source, mx, &mut d2, &mut heap);
                for v in 0..n {
                    let merged = if d3[v] <= mx { d3[v] } else { f64::INFINITY };
                    assert_eq!(d2[v].to_bits(), merged.to_bits(), "case {case} node {v}");
                }
            }
        }
    }

    #[test]
    fn compact_bound_weights_round_down_and_keep_landmarks_consistent() {
        // f32_floor is the largest f32 not above w
        let mut seed = 0x9E3779B97F4A7C15u64;
        for _ in 0..20000 {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            let w = (seed % 1_000_000_007) as f64 / ((seed >> 40) % 977 + 1) as f64;
            let f = f32_floor(w);
            assert!((f as f64) <= w, "{w}");
            let up = f32::from_bits(f.to_bits() + 1);
            assert!((up as f64) > w, "{w}");
        }
        assert_eq!(f32_floor(0.0), 0.0);
        let lookup = [0i32, 1];
        let mut bg = BoundsGraph::from_slices(2, &[[0, 2]], &lookup, &[0, 1, 2], &[1, 0], &[0.1, 3.7]).unwrap();
        assert!(bg.compact());
        let BoundWeights::F32(w) = &bg.data else { panic!() };
        assert!(w[0] as f64 <= 0.1 && w[1] as f64 <= 3.7);
        // above 2^20 s an f32 floor can fall below the 1/16 s landmark grid: the weights then stay f64
        let mut big = BoundsGraph::from_slices(2, &[[0, 2]], &lookup, &[0, 1, 2], &[1, 0], &[16777217.0, 1.0]).unwrap();
        assert!(!big.compact());
        assert!(matches!(big.data, BoundWeights::F64(_)));
        assert_eq!(std::mem::size_of::<LabelV2>(), 32);
    }

    fn label(cost: f64) -> LabelV2 {
        LabelV2 { cost, parent: 0, tile: 0, local: 0, slot: 0, core_node: NONE, flags: 0 }
    }

    #[test]
    fn labels_grow_by_slab_and_trim_to_the_kept_slabs() {
        let mut labels = Labels::new();
        let n = KEEP_LABELS + 3 * LABEL_SLAB + 5;
        for i in 0..n {
            labels.push(label(i as f64));
        }
        let slabs = KEEP_LABELS / LABEL_SLAB + 4;
        assert_eq!(labels.len(), n);
        assert_eq!(labels.slabs.len(), slabs);
        assert!(labels.slabs.iter().all(|s| s.capacity() == LABEL_SLAB)); // never reallocated
        for i in [0, LABEL_SLAB - 1, LABEL_SLAB, 2 * LABEL_SLAB + 7, n - 1] {
            assert_eq!(labels[i].cost, i as f64);
        }
        labels[LABEL_SLAB + 3] = label(-1.0);
        assert_eq!(labels[LABEL_SLAB + 3].cost, -1.0);
        let slab_table = labels.slabs.capacity() * std::mem::size_of::<Vec<LabelV2>>();
        assert_eq!(labels.capacity_bytes(), slab_table + slabs * LABEL_SLAB * 32);
        labels.truncate_to(KEEP_LABELS);
        assert_eq!(labels.len(), 0);
        assert_eq!(labels.slabs.len(), KEEP_LABELS / LABEL_SLAB);
        let slab_table = labels.slabs.capacity() * std::mem::size_of::<Vec<LabelV2>>();
        assert_eq!(labels.capacity_bytes(), slab_table + KEEP_LABELS * 32);
        labels.push(label(7.0));
        assert_eq!((labels.len(), labels[0].cost), (1, 7.0));
    }

    #[test]
    fn queue_order_is_cost_then_creation_number() {
        let mut heap = BinaryHeap::new();
        // node ids differ from creation numbers once ghost labels are reused; ties follow `seq`
        heap.push(QItem { cost: 2.0, node: 1, seq: 9 });
        heap.push(QItem { cost: 1.0, node: 5, seq: 4 });
        heap.push(QItem { cost: 1.0, node: 2, seq: 6 });
        heap.push(QItem { cost: 1.0, node: 9, seq: 3 });
        let order: Vec<u32> = std::iter::from_fn(|| heap.pop().map(|i| i.node)).collect();
        assert_eq!(order, vec![9, 5, 2, 1]);
    }

    #[test]
    fn landmark_astar_settles_exact_distances() {
        let n = 600usize;
        let mut seed = 0x2545F4914F6CDD1Du64;
        let mut rnd = || {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed
        };
        // reverse CSR: arcs u -> v (crossing from v into u); a ring keeps most groups connected
        let mut adj: Vec<Vec<(i32, f64)>> = vec![Vec::new(); n];
        for u in 0..n {
            adj[u].push((((u + 1) % n) as i32, 1.0 + (rnd() % 1000) as f64 / 7.0));
            for _ in 0..(rnd() % 5) {
                let v = (rnd() % n as u64) as i32;
                let w = match rnd() % 4 {
                    0 => (rnd() % 100) as f64 / 3000.0, // below the 1/16 s landmark grid
                    _ => (rnd() % 100_000) as f64 / 97.0,
                };
                adj[u].push((v, w));
            }
        }
        // a few groups with no arcs at all (unreachable both ways)
        for u in (n - 5)..n {
            adj[u].clear();
        }
        let mut indptr = vec![0i32];
        let (mut indices, mut data) = (Vec::new(), Vec::new());
        for row in &adj {
            for &(v, w) in row {
                if v as usize >= n - 5 {
                    continue;
                }
                indices.push(v);
                data.push(w);
            }
            indptr.push(indices.len() as i32);
        }
        let lookup: Vec<i32> = (0..n as i32).collect();
        let mut bg = BoundsGraph::from_slices(n, &[[0, n as u32]], &lookup, &indptr, &indices, &data).unwrap();
        let (ids, table) = bg.build_landmarks(6);
        assert!(!ids.is_empty() && table.len() == n * 2 * ids.len());
        bg.lm = table;
        bg.lm_count = ids.len();

        // reference distances (plain Dijkstra on the reverse CSR from the seeds)
        let seeds = [(7usize, 3.5f64), (300, 0.0), (451, 12.25)];
        let mut reference = vec![f64::INFINITY; n];
        let mut heap = BinaryHeap::new();
        for &(g, d) in &seeds {
            reference[g] = d;
            heap.push(Item { cost: d, node: g as u32 });
        }
        while let Some(Item { cost, node }) = heap.pop() {
            let u = node as usize;
            if cost > reference[u] {
                continue;
            }
            for a in indptr[u] as usize..indptr[u + 1] as usize {
                let v = indices[a] as usize;
                if cost + data[a] < reference[v] {
                    reference[v] = cost + data[a];
                    heap.push(Item { cost: cost + data[a], node: v as u32 });
                }
            }
        }

        for (landmarks, origin) in [(false, vec![]), (true, vec![42usize, 77, 512]), (true, vec![n - 1])] {
            let endpoint = Endpoint { edge: Edge { tile: 0, local: 0 }, head: 0, slot: NONE, fraction: 0.0, seconds: 1.0 };
            let mut q = QueryV2::create(1, 1000, &[endpoint], &[endpoint], Some(&bg as *const BoundsGraph)).unwrap();
            q.group_dist = vec![f64::INFINITY; n];
            q.group_done = vec![false; n];
            q.group_mark = vec![0; n];
            q.group_heap.reset(n);
            for &(g, d) in &seeds {
                q.group_dist[g] = d;
                q.group_heap.push_or_decrease(g as u32, d);
            }
            if landmarks {
                unsafe { q.init_origin(&origin) };
                assert!(q.lm_on);
            }
            let mut settled = 0;
            loop {
                if let Some(floor) = q.bound_floor() {
                    for g in (0..n).step_by(17) {
                        if !q.group_done[g] {
                            let lower = unsafe { q.lower_of(g, floor) };
                            assert!(lower <= reference[g], "group {g}: lower {lower} > {}", reference[g]);
                        }
                    }
                }
                let Some((u, d)) = (unsafe { q.settle_next() }) else { break };
                assert_eq!(d.to_bits(), reference[u].to_bits(), "group {u}");
                settled += 1;
            }
            assert_eq!(settled, reference.iter().filter(|d| d.is_finite()).count());
        }
    }

    #[test]
    fn query_v2_reentry_and_transit_core_exact() {
        // 3-tile path: tile 0 (start edge 0 -> exit to tile 1 ghost 4)
        // -> tile 1 (transit core: ghost 4 -> edge 0 -> edge 1 -> exit to tile 2 ghost 1)
        // -> tile 2 (ghost 1 -> target edge 0)
        let t1_off = [0i64, 1, 1, 1, 1, 2];
        let t1_out = [1u32, 0];
        let t1_dst_tile = [1u32, 2, 1, 1];
        let t1_dst_slot = [0u32, 1, 2, 3];
        let t1_free = [5.0, 7.0, 100.0, 100.0];
        let t1_u = [0.2, 0.1, 0.0, 0.0];
        let t1_krad = [0.5, -0.5, 0.0, 0.0];
        let t1_route = [2.0, 1.0];
        let t1_eta = [0u16, 0];
        let hull = [[0.0, 0.0], [1.0, 0.5], [1.0, -0.5]];
        let core = build_transit_core_inner(
            1, 4, 1, &t1_off, &t1_out, &t1_dst_tile, &t1_dst_slot,
            &t1_free, &t1_u, &t1_krad, &t1_route, &t1_eta, &hull,
        ).unwrap();
        assert_eq!(core.ok, 1);
        assert_eq!(core.core_edges, 1);

        let start = Endpoint {
            edge: Edge { tile: 0, local: 0 },
            head: 1,
            slot: 4,
            fraction: 0.25,
            seconds: 4.0,
        };
        let target = Endpoint {
            edge: Edge { tile: 2, local: 0 },
            head: 2,
            slot: NONE,
            fraction: 0.5,
            seconds: 6.0,
        };
        let mut q = QueryV2::create(3, 1000, &[start], &[target], None).unwrap();
        // Goal tile 2: 1 edge, 1 ghost (slot 1 -> edge 0, weight 8.0)
        let g_off = [0i64, 0, 1];
        let g_out = [0u32];
        let g_w = [8.0];
        let g_h = [2u32];
        let g_s = [NONE];
        let g_page = FullPage {
            tile: 2, edges: 1, slots: 2, arcs: 1,
            offsets: g_off.as_ptr(), outgoing: g_out.as_ptr(), weights: g_w.as_ptr(),
            heads: g_h.as_ptr(), slots_at_head: g_s.as_ptr(),
        };
        unsafe { q.add_goal_tile(&g_page).unwrap() };
        // Start tile 0: 1 edge, 0 ghosts (direct exit to tile 1 ghost 4)
        let s_off = [0i64, 0];
        let s_h = [1u32];
        let s_s = [4u32];
        let s_page = FullPage {
            tile: 0, edges: 1, slots: 1, arcs: 0,
            offsets: s_off.as_ptr(), outgoing: std::ptr::null(), weights: std::ptr::null(),
            heads: s_h.as_ptr(), slots_at_head: s_s.as_ptr(),
        };
        unsafe { q.add_start_tile(&s_page).unwrap() };
        assert_eq!(q.next(), Some(1));

        let c_page = CorePage {
            tile: 1, orig_edges: 4, core_edges: core.core_edges, ghosts: core.ghosts,
            core_arcs: core.arc_out.len() as u32,
            offsets: core.arc_off.as_ptr(), outgoing: core.arc_out.as_ptr(),
            c0: core.c0.as_ptr(), ca: core.ca.as_ptr(), cb: core.cb.as_ptr(),
            heads: core.dst_tile.as_ptr(), slots_at_head: core.dst_slot.as_ptr(),
        };
        let (alpha, beta) = (0.6, 0.2);
        unsafe { q.sweep_core(&c_page, alpha, beta).unwrap() };
        // Without bounds, tile 2 is still queued for potential exit-and-reentry; sweeping it drains it.
        assert_eq!(q.next(), Some(2));
        unsafe { q.sweep_full(&g_page).unwrap() };
        let mut rep = ReportV2 { next: NONE, states: 0, expansions: 0, cost: 0.0, path: std::ptr::null(), length: 0 };
        q.report(&mut rep).unwrap();
        assert_eq!(rep.next, NONE);
        let expected_cost = 0.75 * 4.0
            + (1.0 + 5.0 * (1.0 + 0.2 * (alpha + 0.5 * beta)))
            + (2.0 + 7.0 * (1.0 + 0.1 * (alpha - 0.5 * beta)))
            + 8.0
            - 0.5 * 6.0;
        assert!((rep.cost - expected_cost).abs() < 1e-12);
        assert_eq!(rep.length, 3);
        assert_eq!(q.path[0], StepV2 { tile: 0, local: 0, slot: 4, kind: STEP_FULL });
        assert_eq!(q.path[1], StepV2 { tile: 1, local: 0, slot: 1, kind: STEP_CORE });
        assert_eq!(q.path[2], StepV2 { tile: 2, local: 0, slot: NONE, kind: STEP_FULL });
    }
}
