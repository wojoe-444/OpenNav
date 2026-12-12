//! Opt-in passenger routing on a real `RoadGraph` (#81): snapping, the exact turn-aware best path,
//! via-node alternatives and per-traversal times, written to match `opennav.engine.search.Router`.
//!
//! Python-free like `core`, so `cargo test` covers it. What stays in Python, and why:
//! * traffic and turn **weights** come from `opennav.engine.profile.CostModel` and are handed in
//!   as arrays (one `PassengerRouter` per departure-time key, as `Router._weights` caches them);
//! * **guidance** (steps, summary, warnings, congestion, geometry slicing) runs the unchanged
//!   `opennav.engine.guidance` code on the paths returned here (see `opennav_native.passenger`).
//!
//! Mirrors of the Python oracle, function by function:
//! * `SnapIndex::snap` = `Router.snap` (k-nearest densified vertices, then exact projection);
//! * `PassengerRouter::search` = `Router.search` (start copies, offset target arcs, forward and
//!   backward full Dijkstra, stretch / share / local-optimality filters);
//! * `Found::times`/`turns` = `Router.path_times`.
//!
//! The best path with `alternatives == 0` goes through `core::Engine` (the #58/#64 search, with
//! the optional shortcut overlay); with alternatives it is the root of a full forward search whose
//! labels relax in the same order, so both give the same best path.

use crate::core::{Answer, Engine, Error};
use opennav_shortcuts::graph::clamp_arc;
use opennav_shortcuts::heap::Item;
use opennav_shortcuts::search::traversed_fractions;
use opennav_shortcuts::{Snap, Topology, Weights};
use std::collections::{BinaryHeap, HashSet};
use std::sync::Arc;

const NONE: u32 = u32::MAX;

/// numpy's pairwise summation (`np.add.reduce` on a contiguous float64 array), so sums of lengths
/// round exactly like the Python oracle's.
pub fn np_sum(a: &[f64]) -> f64 {
    const BLOCK: usize = 128;
    let n = a.len();
    if n < 8 {
        let mut r = 0.0;
        for &x in a {
            r += x;
        }
        r
    } else if n <= BLOCK {
        let mut r = [0.0f64; 8];
        r.copy_from_slice(&a[..8]);
        let mut i = 8;
        while i + 8 <= n {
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
        np_sum(&a[..n2]) + np_sum(&a[n2..])
    }
}

/// `np.interp(x, xp, fp)` for increasing `xp` (repeated values allowed).
fn np_interp(x: f64, xp: &[f64], fp: &[f64]) -> f64 {
    let n = xp.len();
    if n == 1 || x <= xp[0] {
        return fp[0];
    }
    if x >= xp[n - 1] {
        return fp[n - 1];
    }
    // largest j with xp[j] <= x
    let mut lo = 0usize;
    let mut hi = n - 1;
    while hi - lo > 1 {
        let mid = (lo + hi) / 2;
        if xp[mid] <= x {
            lo = mid;
        } else {
            hi = mid;
        }
    }
    let j = lo;
    let slope = (fp[j + 1] - fp[j]) / (xp[j + 1] - xp[j]);
    let mut r = slope * (x - xp[j]) + fp[j];
    if r.is_nan() {
        r = slope * (x - xp[j + 1]) + fp[j + 1];
        if r.is_nan() && fp[j] == fp[j + 1] {
            r = fp[j];
        }
    }
    r
}

/// A snapped point: the projection, its distance, and `(edge, fraction)` for every edge of the
/// winning road piece (`opennav.engine.search.Snap`).
#[derive(Clone, Debug, PartialEq)]
pub struct Snapped {
    pub lat: f64,
    pub lon: f64,
    pub dist_m: f64,
    pub edges: Vec<(u32, f64)>,
}

/// Edge geometry plus a uniform-grid nearest-vertex index (stands in for the oracle's `cKDTree`).
pub struct SnapIndex {
    k: (f64, f64),
    geom_off: Vec<u32>,
    geom_lat: Vec<f64>,
    geom_lon: Vec<f64>,
    /// `cls <= TRUNK or F_LINK`: skipped unless `allow_highway`.
    highway: Vec<bool>,
    seg: Vec<u32>,
    piece: Vec<u32>,
    pts: Vec<(f64, f64)>,
    owner: Vec<u32>,
    cell: f64,
    x0: f64,
    y0: f64,
    nx: i64,
    ny: i64,
    cell_start: Vec<u32>,
    cell_items: Vec<u32>,
}

impl SnapIndex {
    /// `k` = the oracle's local metric scale `(110540, 111320 cos(median lat))`.
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        topo: &Topology,
        geom_off: Vec<u32>,
        geom_lat: Vec<f64>,
        geom_lon: Vec<f64>,
        highway: Vec<bool>,
        seg: Vec<u32>,
        piece: Vec<u32>,
        k: (f64, f64),
    ) -> Result<SnapIndex, Error> {
        let ne = topo.n_edges();
        let bad = |m: &str| Err(Error::Input(m.to_string()));
        if geom_off.len() != ne + 1 || highway.len() != ne || seg.len() != ne || piece.len() != ne {
            return bad("geometry columns must have one entry per edge (geom_off: one more)");
        }
        if geom_lat.len() != geom_lon.len() || geom_off[ne] as usize != geom_lat.len() || geom_off[0] != 0 {
            return bad("geom_off must start at 0 and end at the number of geometry points");
        }
        for e in 0..ne {
            if geom_off[e + 1] < geom_off[e] + 2 {
                return bad(&format!("edge {e}: geometry needs at least 2 points"));
            }
        }
        if geom_lat.iter().chain(geom_lon.iter()).any(|x| !x.is_finite()) {
            return bad("geometry coordinates must be finite");
        }
        if !(k.0.is_finite() && k.1.is_finite() && k.0 > 0.0 && k.1 > 0.0) {
            return bad("metric scale must be finite and positive");
        }
        let mut idx = SnapIndex {
            k,
            geom_off,
            geom_lat,
            geom_lon,
            highway,
            seg,
            piece,
            pts: Vec::new(),
            owner: Vec::new(),
            cell: 1.0,
            x0: 0.0,
            y0: 0.0,
            nx: 1,
            ny: 1,
            cell_start: Vec::new(),
            cell_items: Vec::new(),
        };
        for (e, &len) in topo.length_m.iter().enumerate() {
            idx.densify(e, len);
        }

        idx.build_grid();
        Ok(idx)
    }

    fn geo(&self, e: usize) -> (&[f64], &[f64]) {
        let (a, b) = (self.geom_off[e] as usize, self.geom_off[e + 1] as usize);
        (&self.geom_lat[a..b], &self.geom_lon[a..b])
    }

    /// Edge vertices, re-sampled every ~25 m when they are sparse (`_build_snap_index`).
    fn densify(&mut self, e: usize, length_m: f64) {
        let (lat, lon) = self.geo(e);
        let m = lat.len();
        let mut out: Vec<(f64, f64)> = Vec::new();
        if length_m > 50.0 * (m - 1) as f64 {
            let n = (length_m / 25.0).floor() as usize + 2;
            let mut d = vec![0.0; m];
            for i in 1..m {
                d[i] = d[i - 1] + (lat[i] - lat[i - 1]).hypot(lon[i] - lon[i - 1]);
            }
            let tot = d[m - 1].max(1e-12);
            for x in d.iter_mut() {
                *x /= tot;
            }
            let step = 1.0 / (n - 1) as f64;
            for i in 0..n {
                let t = if i == n - 1 { 1.0 } else { i as f64 * step };
                out.push((np_interp(t, &d, lat), np_interp(t, &d, lon)));
            }
        } else {
            out.extend(lat.iter().copied().zip(lon.iter().copied()));
        }
        for (a, b) in out {
            self.pts.push((a * self.k.0, b * self.k.1));
            self.owner.push(e as u32);
        }
    }

    fn build_grid(&mut self) {
        let n = self.pts.len();
        if n == 0 {
            return;
        }
        let (mut x0, mut y0, mut x1, mut y1) = (f64::INFINITY, f64::INFINITY, f64::NEG_INFINITY, f64::NEG_INFINITY);
        for &(x, y) in &self.pts {
            x0 = x0.min(x);
            y0 = y0.min(y);
            x1 = x1.max(x);
            y1 = y1.max(y);
        }
        let area = ((x1 - x0).max(1.0)) * ((y1 - y0).max(1.0));
        // ~4 points per cell, never finer than 1 m, never more cells than points
        let cell = (area * 4.0 / n as f64).sqrt().max(1.0);
        let nx = (((x1 - x0) / cell).floor() as i64 + 1).max(1);
        let ny = (((y1 - y0) / cell).floor() as i64 + 1).max(1);
        let n_cells = (nx * ny) as usize;
        let cell_of = |&(x, y): &(f64, f64)| -> usize {
            let cx = (((x - x0) / cell).floor() as i64).clamp(0, nx - 1);
            let cy = (((y - y0) / cell).floor() as i64).clamp(0, ny - 1);
            (cy * nx + cx) as usize
        };
        let mut start = vec![0u32; n_cells + 1];
        for p in &self.pts {
            start[cell_of(p) + 1] += 1;
        }
        for c in 0..n_cells {
            start[c + 1] += start[c];
        }
        let mut fill = start.clone();
        let mut items = vec![0u32; n];
        for (i, p) in self.pts.iter().enumerate() {
            let c = cell_of(p);
            items[fill[c] as usize] = i as u32;
            fill[c] += 1;
        }
        self.cell = cell;
        self.x0 = x0;
        self.y0 = y0;
        self.nx = nx;
        self.ny = ny;
        self.cell_start = start;
        self.cell_items = items;
    }

    /// Indices of the `k` vertices nearest `q` (ties by index), like `cKDTree.query(q, k)`.
    fn nearest(&self, q: (f64, f64), k: usize) -> Vec<u32> {
        let n = self.pts.len();
        let k = k.min(n);
        if k == 0 {
            return Vec::new();
        }
        let qx = ((q.0 - self.x0) / self.cell).floor();
        let qy = ((q.1 - self.y0) / self.cell).floor();
        let (qx, qy) = (qx.clamp(-1e15, 1e15) as i64, qy.clamp(-1e15, 1e15) as i64);
        // rings closer than this hold no cell of the grid
        let dx = if qx < 0 {
            -qx
        } else if qx >= self.nx {
            qx - self.nx + 1
        } else {
            0
        };
        let dy = if qy < 0 {
            -qy
        } else if qy >= self.ny {
            qy - self.ny + 1
        } else {
            0
        };
        let r_min = dx.max(dy);
        let r_max = r_min
            .max((qx).abs().max((self.nx - 1 - qx).abs()))
            .max((qy).abs().max((self.ny - 1 - qy).abs()));
        let mut found: Vec<(f64, u32)> = Vec::new();
        let visit = |cx: i64, cy: i64, found: &mut Vec<(f64, u32)>| {
            if cx < 0 || cy < 0 || cx >= self.nx || cy >= self.ny {
                return;
            }
            let c = (cy * self.nx + cx) as usize;
            for &i in &self.cell_items[self.cell_start[c] as usize..self.cell_start[c + 1] as usize] {
                let (x, y) = self.pts[i as usize];
                found.push((((x - q.0) * (x - q.0) + (y - q.1) * (y - q.1)).sqrt(), i));
            }
        };
        let mut r = r_min;
        loop {
            if r == 0 {
                visit(qx, qy, &mut found);
            } else {
                for cx in (qx - r)..=(qx + r) {
                    visit(cx, qy - r, &mut found);
                    visit(cx, qy + r, &mut found);
                }
                for cy in (qy - r + 1)..=(qy + r - 1) {
                    visit(qx - r, cy, &mut found);
                    visit(qx + r, cy, &mut found);
                }
            }
            if found.len() >= k {
                found.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
                found.truncate(k);
                // anything in an unvisited ring is at least r * cell away
                if found[k - 1].0 <= r as f64 * self.cell {
                    break;
                }
            }
            if r >= r_max {
                break;
            }
            r += 1;
        }
        found.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
        found.truncate(k);
        found.into_iter().map(|x| x.1).collect()
    }

    /// Closest point of edge `e` to `q` (first segment on ties): (distance, projection).
    fn project(&self, e: usize, q: (f64, f64)) -> (f64, (f64, f64)) {
        let (lat, lon) = self.geo(e);
        let xy: Vec<(f64, f64)> = lat
            .iter()
            .zip(lon)
            .map(|(&a, &b)| (a * self.k.0, b * self.k.1))
            .collect();
        let mut best = (f64::INFINITY, (0.0, 0.0));
        for i in 0..xy.len() - 1 {
            let (a, b) = (xy[i], xy[i + 1]);
            let ab = (b.0 - a.0, b.1 - a.1);
            let l2 = (ab.0 * ab.0 + ab.1 * ab.1).max(1e-9);
            let t = (((q.0 - a.0) * ab.0 + (q.1 - a.1) * ab.1) / l2).clamp(0.0, 1.0);
            let p = (a.0 + ab.0 * t, a.1 + ab.1 * t);
            let d = ((p.0 - q.0) * (p.0 - q.0) + (p.1 - q.1) * (p.1 - q.1)).sqrt();
            if d < best.0 {
                best = (d, p);
            }
        }
        best
    }

    /// `Router.snap`: `None` when no allowed edge is among the candidates ("no drivable road").
    pub fn snap(&self, lat: f64, lon: f64, allow_highway: bool, k: usize) -> Option<Snapped> {
        let q = (lat * self.k.0, lon * self.k.1);
        let mut cands: Vec<u32> = self.nearest(q, k).into_iter().map(|i| self.owner[i as usize]).collect();
        cands.sort_unstable();
        cands.dedup();
        let mut best: Option<(f64, u32, u32, (f64, f64))> = None;
        for &e in &cands {
            let e = e as usize;
            if !allow_highway && self.highway[e] {
                continue;
            }
            let (d, p) = self.project(e, q);
            if best.is_none_or(|b| d < b.0 - 0.05) {
                best = Some((d, self.seg[e], self.piece[e], p));
            }
        }
        let (dist, seg, piece, p) = best?;
        let mut edges = Vec::new();
        for &e in &cands {
            let eu = e as usize;
            if self.seg[eu] != seg || self.piece[eu] != piece {
                continue;
            }
            // the fraction of the winning point along each edge of the piece (segment lengths
            // here are not floored at 1e-9, as in the oracle's second pass)
            let (lat_, lon_) = self.geo(eu);
            let xy: Vec<(f64, f64)> = lat_
                .iter()
                .zip(lon_)
                .map(|(&a, &b)| (a * self.k.0, b * self.k.1))
                .collect();
            let m = xy.len() - 1;
            let mut seglens = Vec::with_capacity(m);
            let (mut bd, mut bi, mut bt) = (f64::INFINITY, 0usize, 0.0);
            for i in 0..m {
                let ab = (xy[i + 1].0 - xy[i].0, xy[i + 1].1 - xy[i].1);
                seglens.push((ab.0 * ab.0 + ab.1 * ab.1).sqrt());
                let l2 = (ab.0 * ab.0 + ab.1 * ab.1).max(1e-9);
                let t = (((p.0 - xy[i].0) * ab.0 + (p.1 - xy[i].1) * ab.1) / l2).clamp(0.0, 1.0);
                let c = (xy[i].0 + ab.0 * t - p.0, xy[i].1 + ab.1 * t - p.1);
                let d = (c.0 * c.0 + c.1 * c.1).sqrt();
                if d < bd {
                    (bd, bi, bt) = (d, i, t);
                }
            }
            let frac = (np_sum(&seglens[..bi]) + bt * seglens[bi]) / np_sum(&seglens).max(1e-9);
            edges.push((e, frac));
        }
        Some(Snapped {
            lat: p.0 / self.k.0,
            lon: p.1 / self.k.1,
            dist_m: dist,
            edges,
        })
    }
}

/// Static structure shared by every weight set: topology, incoming-arc index, snap index.
pub struct PassengerGraph {
    pub topo: Arc<Topology>,
    pub snaps: SnapIndex,
    /// Arc ids grouped by `arc_out` (CSR), for the backward search.
    rev_start: Vec<u32>,
    rev_arc: Vec<u32>,
}

impl PassengerGraph {
    pub fn new(topo: Arc<Topology>, snaps: SnapIndex) -> PassengerGraph {
        let ne = topo.n_edges();
        let mut start = vec![0u32; ne + 1];
        for &o in &topo.arc_out {
            start[o as usize + 1] += 1;
        }
        for e in 0..ne {
            start[e + 1] += start[e];
        }
        let mut fill = start.clone();
        let mut rev = vec![0u32; topo.n_arcs()];
        for (a, &o) in topo.arc_out.iter().enumerate() {
            rev[fill[o as usize] as usize] = a as u32;
            fill[o as usize] += 1;
        }
        PassengerGraph {
            topo,
            snaps,
            rev_start: start,
            rev_arc: rev,
        }
    }
}

/// One path of a search result, with what `Router.path_times` reports for it.
#[derive(Clone, Debug, PartialEq)]
pub struct Found {
    pub edges: Vec<u32>,
    pub cost: f64,
    pub start_frac: f64,
    pub end_frac: f64,
    /// Seconds driven on each traversal (`edge_time * traversed fraction`).
    pub times: Vec<f64>,
    /// Real turn seconds spent entering each traversal (0 for the first).
    pub turns: Vec<f64>,
    pub distance_m: f64,
    pub duration_s: f64,
    /// `"exact"`, `"hierarchical"` (best path via the overlay) or `"via"` (an alternative).
    pub method: &'static str,
}

/// Search options, defaults as in `Router.search`.
#[derive(Clone, Copy, Debug)]
pub struct Options {
    pub alternatives: usize,
    pub max_stretch: f64,
    pub max_share: f64,
}

impl Default for Options {
    fn default() -> Options {
        Options {
            alternatives: 2,
            max_stretch: 0.3,
            max_share: 0.7,
        }
    }
}

/// A `PassengerGraph` under one weight set (`core::Engine`, optionally with an overlay).
pub struct PassengerRouter {
    pub graph: Arc<PassengerGraph>,
    pub engine: Engine,
}

struct Tree {
    dist: Vec<f64>,
    pred: Vec<u32>,
}

impl PassengerRouter {
    pub fn new(graph: Arc<PassengerGraph>, engine: Engine) -> Result<PassengerRouter, Error> {
        if !std::ptr::eq(engine.topology(), &*graph.topo) {
            return Err(Error::Input("router weights belong to a different graph".into()));
        }
        Ok(PassengerRouter { graph, engine })
    }

    fn w(&self) -> &Weights {
        self.engine.weights()
    }

    fn found(&self, edges: Vec<u32>, cost: f64, fs: f64, ft: f64, method: &'static str) -> Result<Found, Error> {
        let topo = &self.graph.topo;
        let w = self.w();
        let frac = traversed_fractions(edges.len(), fs, ft);
        let mut times = Vec::with_capacity(edges.len());
        let mut turns = Vec::with_capacity(edges.len());
        let mut lens = Vec::with_capacity(edges.len());
        for (i, &e) in edges.iter().enumerate() {
            times.push(w.edge_time[e as usize] * frac[i]);
            lens.push(topo.length_m[e as usize] * frac[i]);
            turns.push(if i == 0 {
                0.0
            } else {
                let a = topo
                    .arc_between(edges[i - 1], e)
                    .ok_or_else(|| Error::Internal(format!("no turn {} -> {e} on a found path", edges[i - 1])))?;
                w.arc_real[a]
            });
        }
        let tt: Vec<f64> = times.iter().zip(&turns).map(|(a, b)| a + b).collect();
        Ok(Found {
            distance_m: np_sum(&lens),
            duration_s: np_sum(&tt),
            edges,
            cost,
            start_frac: fs,
            end_frac: ft,
            times,
            turns,
            method,
        })
    }

    fn found_from(&self, a: Answer) -> Result<Found, Error> {
        self.found(a.edges, a.cost, a.start_frac, a.end_frac, a.method)
    }

    /// `Router.search`: the best path first, then up to `alternatives` via-node alternatives.
    pub fn search(&self, src: &Snap, dst: &Snap, opt: Options) -> Result<Vec<Found>, Error> {
        if !(opt.max_stretch.is_finite() && opt.max_stretch >= 0.0 && opt.max_share.is_finite()) {
            return Err(Error::Input(
                "max_stretch and max_share must be finite, max_stretch >= 0".into(),
            ));
        }
        if opt.alternatives == 0 {
            let a = self.engine.route(src, dst)?;
            return Ok(vec![self.found_from(a)?]);
        }
        // validates the snaps exactly as the single-path call does
        self.engine.path_cost(src, dst, &[])?;
        self.alternatives(src, dst, opt)
    }

    fn offset(&self, dst: &Snap) -> f64 {
        let et = &self.w().edge_time;
        dst.edges
            .iter()
            .map(|&(e, _)| et[e as usize])
            .fold(f64::NEG_INFINITY, f64::max)
            + 1.0
    }

    /// Full Dijkstra from `S` over the augmented graph (same relax order as `native::search::run`).
    fn forward(&self, src: &Snap, dst: &Snap, offset: f64) -> Tree {
        let topo = &self.graph.topo;
        let w = self.w();
        let n = topo.n_edges();
        let (s, t, c0) = (n, n + 1, n + 2);
        let total = c0 + src.edges.len();
        let mut tr = Tree {
            dist: vec![f64::INFINITY; total],
            pred: vec![NONE; total],
        };
        let mut heap = BinaryHeap::new();
        tr.dist[s] = 0.0;
        heap.push(Item {
            cost: 0.0,
            node: s as u32,
        });
        let relax = |tr: &mut Tree, heap: &mut BinaryHeap<Item>, u: u32, v: usize, wt: f64, d: f64| {
            if !wt.is_finite() {
                return;
            }
            let nd = d + wt;
            if nd < tr.dist[v] {
                tr.dist[v] = nd;
                tr.pred[v] = u;
                heap.push(Item {
                    cost: nd,
                    node: v as u32,
                });
            }
        };
        while let Some(Item { cost: d, node: u }) = heap.pop() {
            let ui = u as usize;
            if d > tr.dist[ui] || ui == t {
                continue;
            }
            if ui == s {
                for (i, &(e, f)) in src.edges.iter().enumerate() {
                    relax(
                        &mut tr,
                        &mut heap,
                        u,
                        c0 + i,
                        clamp_arc((1.0 - f) * w.edge_time[e as usize]),
                        d,
                    );
                }
                continue;
            }
            let (e, start) = if ui >= c0 {
                (src.edges[ui - c0].0, Some(src.edges[ui - c0].1))
            } else {
                (u, None)
            };
            for a in topo.arcs_of(e) {
                relax(&mut tr, &mut heap, u, topo.arc_out[a] as usize, w.arc_cost[a], d);
            }
            if let Some(ft) = dst.frac(e) {
                if start.is_none_or(|fs| ft >= fs) {
                    relax(
                        &mut tr,
                        &mut heap,
                        u,
                        t,
                        clamp_arc(offset - (1.0 - ft) * w.edge_time[e as usize]),
                        d,
                    );
                }
            }
        }
        tr
    }

    /// Full Dijkstra from `T` on the transposed augmented graph.
    fn backward(&self, src: &Snap, dst: &Snap, offset: f64) -> Tree {
        let g = &self.graph;
        let topo = &g.topo;
        let w = self.w();
        let n = topo.n_edges();
        let (s, t, c0) = (n, n + 1, n + 2);
        let total = c0 + src.edges.len();
        let mut tr = Tree {
            dist: vec![f64::INFINITY; total],
            pred: vec![NONE; total],
        };
        let mut heap = BinaryHeap::new();
        tr.dist[t] = 0.0;
        heap.push(Item {
            cost: 0.0,
            node: t as u32,
        });
        let relax = |tr: &mut Tree, heap: &mut BinaryHeap<Item>, u: u32, v: usize, wt: f64, d: f64| {
            if !wt.is_finite() {
                return;
            }
            let nd = d + wt;
            if nd < tr.dist[v] {
                tr.dist[v] = nd;
                tr.pred[v] = u;
                heap.push(Item {
                    cost: nd,
                    node: v as u32,
                });
            }
        };
        while let Some(Item { cost: d, node: u }) = heap.pop() {
            let ui = u as usize;
            if d > tr.dist[ui] || ui == s {
                continue;
            }
            if ui == t {
                for &(e, ft) in &dst.edges {
                    relax(
                        &mut tr,
                        &mut heap,
                        u,
                        e as usize,
                        clamp_arc(offset - (1.0 - ft) * w.edge_time[e as usize]),
                        d,
                    );
                }
                for (i, &(e, fs)) in src.edges.iter().enumerate() {
                    if let Some(ft) = dst.frac(e) {
                        if ft >= fs {
                            relax(
                                &mut tr,
                                &mut heap,
                                u,
                                c0 + i,
                                clamp_arc(offset - (1.0 - ft) * w.edge_time[e as usize]),
                                d,
                            );
                        }
                    }
                }
                continue;
            }
            if ui >= c0 {
                let (e, f) = src.edges[ui - c0];
                relax(
                    &mut tr,
                    &mut heap,
                    u,
                    s,
                    clamp_arc((1.0 - f) * w.edge_time[e as usize]),
                    d,
                );
                continue;
            }
            for &a in &g.rev_arc[g.rev_start[ui] as usize..g.rev_start[ui + 1] as usize] {
                let a = a as usize;
                let e_in = topo.arc_in[a];
                relax(&mut tr, &mut heap, u, e_in as usize, w.arc_cost[a], d);
                for (i, &(e, _)) in src.edges.iter().enumerate() {
                    if e == e_in {
                        relax(&mut tr, &mut heap, u, c0 + i, w.arc_cost[a], d);
                    }
                }
            }
        }
        tr
    }

    /// `Router._trace`: edges on the predecessor chain from `s` to `v`, start copies mapped back.
    fn trace(pred: &[u32], s: usize, v: usize, n: usize, src: &Snap) -> Vec<u32> {
        let mut out = Vec::new();
        let mut v = v;
        while v != s && v != NONE as usize {
            if v >= n + 2 {
                out.push(src.edges[v - n - 2].0);
            } else if v < n {
                out.push(v as u32);
            }
            v = pred[v] as usize;
        }
        out.reverse();
        out
    }

    fn sum_len(&self, edges: impl IntoIterator<Item = u32>) -> f64 {
        let l: Vec<f64> = edges
            .into_iter()
            .map(|e| self.graph.topo.length_m[e as usize])
            .collect();
        np_sum(&l)
    }

    fn alternatives(&self, src: &Snap, dst: &Snap, opt: Options) -> Result<Vec<Found>, Error> {
        let n = self.graph.topo.n_edges();
        let (s, t, c0) = (n, n + 1, n + 2);
        let offset = self.offset(dst);
        let fwd = self.forward(src, dst, offset);
        if !fwd.dist[t].is_finite() {
            return Err(Error::NoRoute);
        }
        let best_cost = fwd.dist[t] - offset;
        let best = Self::trace(&fwd.pred, s, t, n, src);
        let frac_s = |e: u32| src.frac(e);
        let frac_t = |e: u32| dst.frac(e);
        let (bs, bt) = match (
            best.first().and_then(|&e| frac_s(e)),
            best.last().and_then(|&e| frac_t(e)),
        ) {
            (Some(a), Some(b)) => (a, b),
            _ => return Err(Error::Internal("best path does not join the snaps".into())),
        };
        let mut out = vec![self.found(best.clone(), best_cost, bs, bt, "exact")?];
        let bwd = self.backward(src, dst, offset);
        let limit = best_cost * (1.0 + opt.max_stretch);
        let total: Vec<f64> = (0..fwd.dist.len())
            .map(|v| {
                if v == s || v == t {
                    f64::INFINITY
                } else {
                    fwd.dist[v] + bwd.dist[v] - offset
                }
            })
            .collect();
        let mut cand: Vec<usize> = (0..total.len())
            .filter(|&v| total[v].is_finite() && total[v] <= limit)
            .collect();
        cand.sort_by(|&a, &b| total[a].total_cmp(&total[b]).then(a.cmp(&b)));

        let mut covered = vec![false; n];
        for &e in &best {
            covered[e as usize] = true;
        }
        let best_len = self.sum_len(best.iter().copied());
        let best_set: HashSet<u32> = best.iter().copied().collect();
        let mut chosen: Vec<HashSet<u32>> = Vec::new();
        let first_copy = |e: u32| src.edges.iter().position(|x| x.0 == e).map(|i| c0 + i);
        for v in cand {
            let ev = if v >= c0 { src.edges[v - c0].0 } else { v as u32 };
            if covered[ev as usize] {
                continue;
            }
            let head = Self::trace(&fwd.pred, s, v, n, src);
            let mut tail = Self::trace(&bwd.pred, t, v, n, src);
            tail.reverse();
            let mut p = head;
            p.extend(tail.into_iter().skip(1));
            for &e in &p {
                covered[e as usize] = true;
            }
            let (Some(&p0), Some(&pl_)) = (p.first(), p.last()) else {
                continue;
            };
            let (Some(fs), Some(ft)) = (frac_s(p0), frac_t(pl_)) else {
                continue;
            };
            let set: HashSet<u32> = p.iter().copied().collect();
            if set.len() != p.len() {
                continue;
            }
            let pl = self.sum_len(p.iter().copied());
            let mut inter: Vec<u32> = set.intersection(&best_set).copied().collect();
            inter.sort_unstable();
            if self.sum_len(inter) / pl.min(best_len) > opt.max_share {
                continue;
            }
            let too_close = chosen.iter().any(|c| {
                let mut i: Vec<u32> = set.intersection(c).copied().collect();
                i.sort_unstable();
                self.sum_len(i) / pl > 0.9
            });
            if too_close {
                continue;
            }
            let mut nodes = vec![first_copy(p0).expect("p0 is an origin edge")];
            nodes.extend(p[1..].iter().map(|&e| e as usize));
            let dfp: Vec<f64> = nodes.iter().map(|&x| fwd.dist[x]).collect();
            if !self.locally_optimal(&p, &dfp, best_cost) {
                continue;
            }
            out.push(self.found(p, total[v], fs, ft, "via")?);
            chosen.push(set);
            if out.len() > opt.alternatives {
                break;
            }
        }
        Ok(out)
    }

    /// `Router._locally_optimal` (T-test with frac = 0.25).
    fn locally_optimal(&self, p: &[u32], dfp: &[f64], best_cost: f64) -> bool {
        if dfp.iter().any(|x| !x.is_finite()) {
            return false;
        }
        let topo = &self.graph.topo;
        let w = self.w();
        let mut acc = Vec::with_capacity(p.len());
        acc.push(dfp[0]);
        let mut cum = 0.0;
        for pair in p.windows(2) {
            let step = match topo.arc_between(pair[0], pair[1]) {
                Some(a) => w.arc_cost[a],
                None => return false,
            };
            cum += step;
            acc.push(dfp[0] + cum);
        }
        let excess: Vec<f64> = acc.iter().zip(dfp).map(|(a, d)| a - d).collect();
        let window = 0.25 * best_cost;
        let last = *acc.last().unwrap();
        let mid = acc.iter().position(|&a| a >= last / 2.0).unwrap_or(0);
        let x = acc[mid] - window;
        let lo = acc.partition_point(|&a| a < x);
        excess[mid] - excess[lo] <= 0.02 * window + 1.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use opennav_shortcuts::WeightsKey;

    #[test]
    fn np_sum_matches_numpy_blocking() {
        let a: Vec<f64> = (0..300).map(|i| 0.1 * i as f64 + 1e-3).collect();
        let naive: f64 = a.iter().sum();
        assert!((np_sum(&a) - naive).abs() < 1e-9);
        assert_eq!(np_sum(&[]), 0.0);
        assert_eq!(np_sum(&[1.5, 2.5]), 4.0);
    }

    #[test]
    fn interp_like_numpy() {
        let xp = [0.0, 0.5, 0.5, 1.0];
        let fp = [0.0, 1.0, 3.0, 4.0];
        assert_eq!(np_interp(0.25, &xp, &fp), 0.5);
        assert_eq!(np_interp(0.5, &xp, &fp), 3.0);
        assert_eq!(np_interp(1.0, &xp, &fp), 4.0);
        assert_eq!(np_interp(-1.0, &xp, &fp), 0.0);
    }

    /// A square: two ways from node 0 to node 2 (via 1 or via 3), both directions on each side.
    ///   nodes 0 (0,0) 1 (0,1) 2 (1,1) 3 (1,0) in (lat, lon) * 0.001
    fn square() -> (Arc<PassengerGraph>, Engine) {
        let lat = vec![0.0, 0.0, 0.001, 0.001];
        let lon = vec![0.0, 0.001, 0.001, 0.0];
        // edges: 0:0->1 1:1->0 2:1->2 3:2->1 4:2->3 5:3->2 6:3->0 7:0->3
        let tail = vec![0, 1, 1, 2, 2, 3, 3, 0];
        let head = vec![1, 0, 2, 1, 3, 2, 0, 3];
        let len = vec![111.0; 8];
        let mut arcs: Vec<(u32, u32)> = Vec::new();
        for i in 0..8u32 {
            for o in 0..8u32 {
                let same_piece = i / 2 == o / 2;
                if head[i as usize] == tail[o as usize] && !same_piece {
                    arcs.push((i, o));
                }
            }
        }
        let (ai, ao): (Vec<u32>, Vec<u32>) = arcs.iter().copied().unzip();
        let topo = Arc::new(
            crate::core::topology(
                "sq".into(),
                lat.clone(),
                lon.clone(),
                tail.clone(),
                head.clone(),
                len,
                ai,
                ao.clone(),
            )
            .unwrap(),
        );
        let mut off = vec![0u32];
        let (mut gl, mut go) = (vec![], vec![]);
        for e in 0..8 {
            gl.extend([lat[tail[e] as usize], lat[head[e] as usize]]);
            go.extend([lon[tail[e] as usize], lon[head[e] as usize]]);
            off.push(off.last().unwrap() + 2);
        }
        let seg: Vec<u32> = (0..8).map(|e| e / 2).collect();
        let snaps = SnapIndex::new(
            &topo,
            off,
            gl,
            go,
            vec![false; 8],
            seg,
            vec![0; 8],
            (110540.0, 111320.0),
        )
        .unwrap();
        let g = Arc::new(PassengerGraph::new(topo.clone(), snaps));
        let et = vec![10.0, 10.0, 10.0, 10.0, 12.0, 12.0, 12.0, 12.0];
        let cost: Vec<f64> = ao.iter().map(|&o| 1.0 + et[o as usize]).collect();
        let real = vec![1.0; ao.len()];
        let key = WeightsKey {
            profile: "p".into(),
            profile_hash: "h".into(),
            time_key: "t".into(),
            params_key: "k".into(),
        };
        let eng = Engine::new(topo, key, et, cost, real, None).unwrap();
        (g, eng)
    }

    #[test]
    fn snap_picks_the_nearest_piece_with_both_directions() {
        let (g, _) = square();
        let s = g.snaps.snap(0.00001, 0.0005, false, 64).unwrap();
        let es: Vec<u32> = s.edges.iter().map(|x| x.0).collect();
        assert_eq!(es, vec![0, 1]);
        assert!((s.edges[0].1 - 0.5).abs() < 1e-9 && (s.edges[1].1 - 0.5).abs() < 1e-9);
        assert!((s.dist_m - 1.1054).abs() < 1e-6, "{}", s.dist_m);
        assert!(s.lat.abs() < 1e-12);
        // every edge banned as highway: nothing to snap to
        let (g2, _) = square();
        let mut h = SnapIndex::new(
            &g2.topo,
            (0..=8).map(|i| i * 2).collect(),
            vec![0.0; 16],
            (0..16).map(|i| i as f64 * 1e-4).collect(),
            vec![true; 8],
            vec![0; 8],
            vec![0; 8],
            (1.0, 1.0),
        )
        .unwrap();
        assert!(h.snap(0.0, 0.0, false, 64).is_none());
        assert!(h.snap(0.0, 0.0, true, 64).is_some());
        h.highway = vec![false; 8];
        assert!(h.snap(5.0, 5.0, false, 3).is_some());
    }

    #[test]
    fn best_and_one_alternative_around_the_square() {
        let (g, eng) = square();
        let r = PassengerRouter::new(g, eng).unwrap();
        let src = Snap {
            edges: vec![(0, 0.0), (7, 0.0)],
        }; // leaving node 0
        let dst = Snap {
            edges: vec![(2, 1.0), (5, 1.0)],
        }; // arriving at node 2
        let paths = r.search(&src, &dst, Options::default()).unwrap();
        assert_eq!(paths[0].edges, vec![0, 2]);
        assert_eq!(paths[0].method, "exact");
        assert!(paths.len() == 2, "{paths:?}");
        assert_eq!(paths[1].edges, vec![7, 5]);
        assert_eq!(paths[1].method, "via");
        assert!((paths[1].duration_s - 25.0).abs() < 1e-9);
        let only = r
            .search(
                &src,
                &dst,
                Options {
                    alternatives: 0,
                    ..Options::default()
                },
            )
            .unwrap();
        assert_eq!(only.len(), 1);
        assert_eq!(only[0].edges, paths[0].edges);
        assert!((only[0].cost - paths[0].cost).abs() < 1e-12);
        // a tight stretch drops the alternative
        let tight = r
            .search(
                &src,
                &dst,
                Options {
                    max_stretch: 0.01,
                    ..Options::default()
                },
            )
            .unwrap();
        assert_eq!(tight.len(), 1);
    }

    #[test]
    fn errors() {
        let (g, eng) = square();
        let r = PassengerRouter::new(g, eng).unwrap();
        let bad = Snap { edges: vec![(99, 0.0)] };
        let ok = Snap { edges: vec![(0, 0.0)] };
        assert!(matches!(r.search(&bad, &ok, Options::default()), Err(Error::Input(_))));
        assert!(matches!(
            r.search(
                &ok,
                &ok,
                Options {
                    max_stretch: f64::NAN,
                    ..Options::default()
                }
            ),
            Err(Error::Input(_))
        ));
    }
}
