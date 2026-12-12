//! One query kernel for both the exact fallback and the hierarchical search, so that partial
//! traversals, the start-copy trick and the target arcs are written once.
//!
//! The augmented graph is the one `Router.search` builds in Python:
//!   * `S` feeds one *start copy* per origin edge `e` with weight `(1 - frac_s) * time(e)`; a copy
//!     has `e`'s outgoing turns (so a trip that returns to `e` later is a different state),
//!   * a copy also gets a direct arc to `T` when the destination is on the same edge and not
//!     behind the origin (`frac_t >= frac_s`),
//!   * every destination edge reaches `T` with `offset - (1 - frac_t) * time(e)`, where
//!     `offset = max(time(dst edges)) + 1` keeps the weight positive,
//!   * every weight is clamped to `MIN_ARC_S`; the route cost is `dist[T] - offset`.
//!
//! Reported distance and ETA come from the **unpacked edge path** with the oracle's formulas
//! (`traversed_fractions`, `path_times`), never from stored shortcut sums.

use crate::graph::{clamp_arc, Topology, Weights};
use crate::heap::Item;
use crate::overlay::{Overlay, Scratch, NONE};
use std::collections::BinaryHeap;
use std::fmt;

/// Where a point snapped: the edges of the winning piece and the fraction along each.
#[derive(Clone, Debug, PartialEq)]
pub struct Snap {
    pub edges: Vec<(u32, f64)>,
}

impl Snap {
    pub fn frac(&self, e: u32) -> Option<f64> {
        self.edges.iter().find(|x| x.0 == e).map(|x| x.1)
    }
}

#[derive(Clone, Debug)]
pub struct Route {
    /// Routing cost (what Dijkstra minimised), `Path.cost` in Python.
    pub cost: f64,
    pub edges: Vec<u32>,
    pub start_frac: f64,
    pub end_frac: f64,
    pub distance_m: f64,
    pub duration_s: f64,
}

#[derive(Clone, Debug, PartialEq)]
pub enum QueryError {
    EmptySnap,
    BadInput(String),
    NoRoute,
    /// A shortcut table that does not describe the graph it is used with. Never returned by the
    /// exact search; `Router` turns it into a fallback.
    Unpack(String),
    Inconsistent(String),
}

impl fmt::Display for QueryError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            QueryError::EmptySnap => f.write_str("empty snap"),
            QueryError::BadInput(s) => write!(f, "bad input: {s}"),
            QueryError::NoRoute => f.write_str("no route found between origin and destination"),
            QueryError::Unpack(s) => write!(f, "shortcut unpack failed: {s}"),
            QueryError::Inconsistent(s) => write!(f, "internal inconsistency: {s}"),
        }
    }
}
impl std::error::Error for QueryError {}

#[derive(Clone, Debug, Default)]
pub struct Stats {
    pub settled: usize,
    /// Shortcuts that ended up on the final path (and were unpacked).
    pub shortcuts_used: usize,
    /// Tiles searched with original arcs (endpoint tiles plus stale tiles).
    pub local_tiles: usize,
    /// Of those, tiles that are local only because their shortcuts are stale.
    pub stale_tiles: usize,
    /// Expansions of a non-local state that had neither a table row nor an exit role. Must be 0.
    pub defensive: usize,
}

pub(crate) struct Hier<'a> {
    pub overlay: &'a Overlay,
    /// `usable[tile]` = the tile's shortcuts match the current weights.
    pub usable: &'a [bool],
}

/// Share of each path edge actually driven (`traversed_fractions` in `search.py`).
pub fn traversed_fractions(n_edges: usize, start_frac: f64, end_frac: f64) -> Vec<f64> {
    if n_edges == 1 {
        return vec![end_frac - start_frac];
    }
    let mut f = vec![1.0; n_edges];
    f[0] = 1.0 - start_frac;
    f[n_edges - 1] = end_frac;
    f
}

fn offset_of(w: &Weights, dst: &Snap) -> f64 {
    dst.edges
        .iter()
        .map(|&(e, _)| w.edge_time[e as usize])
        .fold(f64::NEG_INFINITY, f64::max)
        + 1.0
}

/// Routing cost of a given edge path under the augmented-graph definition above, or `None` when it
/// is not a legal path (wrong endpoints, a missing or blocked turn, target behind origin).
pub fn path_cost(topo: &Topology, w: &Weights, src: &Snap, dst: &Snap, edges: &[u32]) -> Option<f64> {
    let (&first, &last) = (edges.first()?, edges.last()?);
    let (fs, ft) = (src.frac(first)?, dst.frac(last)?);
    let offset = offset_of(w, dst);
    let mut c = clamp_arc((1.0 - fs) * w.edge_time[first as usize]);
    if edges.len() == 1 {
        if ft < fs {
            return None;
        }
    } else {
        for pair in edges.windows(2) {
            let a = topo.arc_between(pair[0], pair[1])?;
            if !w.arc_cost[a].is_finite() {
                return None;
            }
            c += w.arc_cost[a];
        }
    }
    c += clamp_arc(offset - (1.0 - ft) * w.edge_time[last as usize]);
    Some(c - offset)
}

/// Distance and ETA of a path, exactly as `route_summary` computes them.
pub fn metrics(
    topo: &Topology,
    w: &Weights,
    edges: &[u32],
    start_frac: f64,
    end_frac: f64,
) -> Result<(f64, f64), QueryError> {
    let frac = traversed_fractions(edges.len(), start_frac, end_frac);
    let mut dist = 0.0;
    let mut dur = 0.0;
    for (i, &e) in edges.iter().enumerate() {
        dist += topo.length_m[e as usize] * frac[i];
        dur += w.edge_time[e as usize] * frac[i];
        if i > 0 {
            let a = topo
                .arc_between(edges[i - 1], e)
                .ok_or_else(|| QueryError::Inconsistent(format!("no turn {} -> {e}", edges[i - 1])))?;
            dur += w.arc_real[a];
        }
    }
    Ok((dist, dur))
}

struct Labels {
    dist: Vec<f64>,
    pred: Vec<u32>,
    by_shortcut: Vec<bool>,
    heap: BinaryHeap<Item>,
}

impl Labels {
    fn relax(&mut self, u: u32, v: u32, w: f64, d: f64, shortcut: bool) {
        if !w.is_finite() {
            return;
        }
        let nd = d + w;
        if nd < self.dist[v as usize] {
            self.dist[v as usize] = nd;
            self.pred[v as usize] = u;
            self.by_shortcut[v as usize] = shortcut;
            self.heap.push(Item { cost: nd, node: v });
        }
    }
}

pub(crate) fn run(
    topo: &Topology,
    w: &Weights,
    src: &Snap,
    dst: &Snap,
    hier: Option<Hier<'_>>,
) -> Result<(Route, Stats), QueryError> {
    let n = topo.n_edges();
    if src.edges.is_empty() || dst.edges.is_empty() {
        return Err(QueryError::EmptySnap);
    }
    for &(e, f) in src.edges.iter().chain(dst.edges.iter()) {
        if e as usize >= n {
            return Err(QueryError::BadInput(format!("edge {e} out of range")));
        }
        if !f.is_finite() {
            return Err(QueryError::BadInput("non-finite fraction".into()));
        }
    }
    if let Some(h) = &hier {
        if h.overlay.n_edges != n || h.usable.len() != h.overlay.tiles.len() {
            return Err(QueryError::BadInput("overlay does not match graph".into()));
        }
    }
    let (s, t, c0) = (n, n + 1, n + 2);
    let total = n + 2 + src.edges.len();
    let et = &w.edge_time;
    let offset = offset_of(w, dst);
    let mut stats = Stats::default();

    // Tiles searched with original arcs: the endpoint tiles and every tile whose shortcuts are stale.
    let local: Vec<bool> = match &hier {
        None => Vec::new(),
        Some(h) => {
            let mut l: Vec<bool> = h.usable.iter().map(|u| !u).collect();
            stats.stale_tiles = l.iter().filter(|b| **b).count();
            for &(e, _) in src.edges.iter().chain(dst.edges.iter()) {
                l[h.overlay.tile_of(e) as usize] = true;
            }
            stats.local_tiles = l.iter().filter(|b| **b).count();
            l
        }
    };

    let mut lab = Labels {
        dist: vec![f64::INFINITY; total],
        pred: vec![NONE; total],
        by_shortcut: vec![false; total],
        heap: BinaryHeap::new(),
    };
    lab.dist[s] = 0.0;
    lab.heap.push(Item {
        cost: 0.0,
        node: s as u32,
    });

    while let Some(Item { cost: d, node: u }) = lab.heap.pop() {
        let ui = u as usize;
        if d > lab.dist[ui] {
            continue;
        }
        stats.settled += 1;
        if ui == t {
            break;
        }
        if ui == s {
            for (i, &(e, f)) in src.edges.iter().enumerate() {
                lab.relax(u, (c0 + i) as u32, clamp_arc((1.0 - f) * et[e as usize]), d, false);
            }
            continue;
        }
        if ui >= c0 {
            let (e, fs) = src.edges[ui - c0];
            for a in topo.arcs_of(e) {
                lab.relax(u, topo.arc_out[a], w.arc_cost[a], d, false);
            }
            if let Some(ft) = dst.frac(e) {
                if ft >= fs {
                    lab.relax(u, t as u32, clamp_arc(offset - (1.0 - ft) * et[e as usize]), d, false);
                }
            }
            continue;
        }
        // an ordinary edge state
        match &hier {
            Some(h) if !local[h.overlay.tile_of(u) as usize] => {
                let ov = h.overlay;
                let tile = ov.tile_of(u);
                let table = &ov.tiles[tile as usize];
                let row = ov.entry_row(u);
                if let Some(r) = row {
                    let nx = table.exits.len();
                    for (j, &q) in table.exits.iter().enumerate() {
                        let c = table.cost[r * nx + j];
                        if q != u && c.is_finite() {
                            lab.relax(u, q, c, d, true);
                        }
                    }
                }
                if ov.is_exit(u) {
                    for a in topo.arcs_of(u) {
                        if ov.tile_of(topo.arc_out[a]) != tile {
                            lab.relax(u, topo.arc_out[a], w.arc_cost[a], d, false);
                        }
                    }
                } else if row.is_none() {
                    // Not reachable in a consistent overlay; stay exact if it ever happens.
                    stats.defensive += 1;
                    for a in topo.arcs_of(u) {
                        lab.relax(u, topo.arc_out[a], w.arc_cost[a], d, false);
                    }
                }
            }
            _ => {
                for a in topo.arcs_of(u) {
                    lab.relax(u, topo.arc_out[a], w.arc_cost[a], d, false);
                }
                if let Some(ft) = dst.frac(u) {
                    lab.relax(u, t as u32, clamp_arc(offset - (1.0 - ft) * et[ui]), d, false);
                }
            }
        }
    }
    if !lab.dist[t].is_finite() {
        return Err(QueryError::NoRoute);
    }

    // Walk predecessors from T, expanding shortcuts back into their in-tile edges.
    let edge_of = |v: usize| -> u32 {
        if v >= c0 {
            src.edges[v - c0].0
        } else {
            v as u32
        }
    };
    let mut scratch = hier.as_ref().map(|_| Scratch::new(n));
    let mut rev: Vec<u32> = Vec::new();
    let mut v = t;
    while v != s {
        let u = lab.pred[v];
        if u == NONE {
            return Err(QueryError::Inconsistent("broken predecessor chain".into()));
        }
        if v != t {
            rev.push(edge_of(v));
        }
        if lab.by_shortcut[v] {
            let (h, sc) = (hier.as_ref().unwrap(), scratch.as_mut().unwrap());
            let mid = h
                .overlay
                .unpack(topo, w, sc, u, edge_of(v))
                .map_err(QueryError::Unpack)?;
            rev.extend(mid.into_iter().rev());
            stats.shortcuts_used += 1;
        }
        v = u as usize;
    }
    rev.reverse();
    let edges = rev;
    let (first, last) = (*edges.first().unwrap(), *edges.last().unwrap());
    let start_frac = src
        .frac(first)
        .ok_or_else(|| QueryError::Inconsistent("path starts off the origin snap".into()))?;
    let end_frac = dst
        .frac(last)
        .ok_or_else(|| QueryError::Inconsistent("path ends off the destination snap".into()))?;
    let (distance_m, duration_s) = metrics(topo, w, &edges, start_frac, end_frac)?;
    let route = Route {
        cost: lab.dist[t] - offset,
        edges,
        start_frac,
        end_frac,
        distance_m,
        duration_s,
    };
    Ok((route, stats))
}
