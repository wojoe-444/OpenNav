//! The shortcut overlay (design section 7.2 and 7.5).
//!
//! For a tile `T` (a set of line-graph states, i.e. directed edges):
//!   * an *entry portal* is an edge of `T` that some edge **outside** `T` turns onto,
//!   * an *exit portal* is an edge of `T` that turns onto an edge **outside** `T`,
//!   * a *shortcut* `W[p, q]` is the cheapest cost of a path `p ~> q` that stays inside `T`
//!     (cost = sum of the arc weights after `p`; `W[p, p] = 0`), stored together with the real
//!     seconds and the meters of that same path.
//!
//! A shortcut is valid only under its `ValidityKey` (profile, time key, params, data version,
//! schema) **and** the hash of the tile it spans (its edges, their out-arcs and the arcs that enter
//! it). Anything else is stale and must not be used. Unpacking re-runs the tile-local search and
//! checks the result against the stored numbers, so a corrupted table cannot silently produce a
//! route.

use crate::graph::{Mismatch, Topology, Weights, WeightsKey};
use crate::hash::Fnv;
use crate::heap::Item;
use crate::partition::Partition;
use std::collections::BinaryHeap;

pub const SCHEMA: u32 = 1;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ValidityKey {
    pub weights: WeightsKey,
    pub data_version: String,
    pub schema: u32,
}

#[derive(Clone, Debug)]
pub struct TileTable {
    /// Entry portals (rows), ascending edge id.
    pub entries: Vec<u32>,
    /// Exit portals (columns), ascending edge id.
    pub exits: Vec<u32>,
    /// `entries.len() x exits.len()`, row major. `INFINITY` = no in-tile path.
    pub cost: Vec<f64>,
    pub secs: Vec<f64>,
    pub meters: Vec<f64>,
    /// Hash of everything this table was computed from.
    pub hash: u64,
}

#[derive(Clone, Debug)]
pub struct Overlay {
    pub key: ValidityKey,
    pub partition: Partition,
    pub n_edges: usize,
    pub n_arcs: usize,
    pub tiles: Vec<TileTable>,
    members: Vec<Vec<u32>>,
    /// Row of the edge in its tile's table, or -1.
    entry_row: Vec<i32>,
    is_exit: Vec<bool>,
}

/// Scratch space for tile-local Dijkstra, reused between runs (reset by touched list).
pub struct Scratch {
    pub dist: Vec<f64>,
    pub secs: Vec<f64>,
    pub meters: Vec<f64>,
    pub pred: Vec<u32>,
    touched: Vec<u32>,
    heap: BinaryHeap<Item>,
}

pub const NONE: u32 = u32::MAX;

impl Scratch {
    pub fn new(n: usize) -> Scratch {
        Scratch {
            dist: vec![f64::INFINITY; n],
            secs: vec![0.0; n],
            meters: vec![0.0; n],
            pred: vec![NONE; n],
            touched: Vec::new(),
            heap: BinaryHeap::new(),
        }
    }

    fn reset(&mut self) {
        for &v in &self.touched {
            self.dist[v as usize] = f64::INFINITY;
            self.pred[v as usize] = NONE;
        }
        self.touched.clear();
        self.heap.clear();
    }

    /// Dijkstra from `p` over arcs whose both ends lie in `tile`; stops when `stop` is settled.
    /// The pop order is a total order, so a run that stops early settles `stop` with exactly the
    /// predecessor chain a full run would give it (this is what makes unpacking reproduce the
    /// stored shortcut).
    pub fn run(&mut self, topo: &Topology, w: &Weights, tile_of: &[u32], tile: u32, p: u32, stop: Option<u32>) {
        self.reset();
        self.dist[p as usize] = 0.0;
        self.secs[p as usize] = 0.0;
        self.meters[p as usize] = 0.0;
        self.touched.push(p);
        self.heap.push(Item { cost: 0.0, node: p });
        while let Some(Item { cost, node }) = self.heap.pop() {
            if cost > self.dist[node as usize] {
                continue;
            }
            if Some(node) == stop {
                break;
            }
            for a in topo.arcs_of(node) {
                let v = topo.arc_out[a];
                let c = w.arc_cost[a];
                if tile_of[v as usize] != tile || !c.is_finite() {
                    continue;
                }
                let nd = cost + c;
                if nd < self.dist[v as usize] {
                    if self.dist[v as usize] == f64::INFINITY {
                        self.touched.push(v);
                    }
                    self.dist[v as usize] = nd;
                    self.secs[v as usize] = self.secs[node as usize] + w.arc_real[a] + w.edge_time[v as usize];
                    self.meters[v as usize] = self.meters[node as usize] + topo.length_m[v as usize];
                    self.pred[v as usize] = node;
                    self.heap.push(Item { cost: nd, node: v });
                }
            }
        }
    }
}

/// One hash per tile over everything its table depends on: the tile's edges (length, time), every
/// out-arc of those edges (target, routing cost, real seconds) and every arc that enters the tile
/// from outside (id, cost). A change to any of those makes the tile's shortcuts stale.
fn tile_hashes(topo: &Topology, w: &Weights, part: &Partition, members: &[Vec<u32>]) -> Vec<u64> {
    let mut hs: Vec<Fnv> = (0..part.n_tiles)
        .map(|t| {
            let mut h = Fnv::new();
            h.u32(t as u32);
            h.u32(members[t].len() as u32);
            h
        })
        .collect();
    for (t, edges) in members.iter().enumerate() {
        for &e in edges {
            hs[t].u32(e);
            hs[t].f64(topo.length_m[e as usize]);
            hs[t].f64(w.edge_time[e as usize]);
            for a in topo.arcs_of(e) {
                hs[t].u32(topo.arc_out[a]);
                hs[t].f64(w.arc_cost[a]);
                hs[t].f64(w.arc_real[a]);
            }
        }
    }
    for a in 0..topo.n_arcs() {
        let (i, o) = (topo.arc_in[a] as usize, topo.arc_out[a] as usize);
        let (ti, to) = (part.tile_of_edge[i], part.tile_of_edge[o]);
        if ti != to {
            hs[to as usize].u32(a as u32);
            hs[to as usize].f64(w.arc_cost[a]);
        }
    }
    hs.iter().map(Fnv::finish).collect()
}

fn close(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-9 * a.abs().max(b.abs()).max(1.0)
}

impl Overlay {
    pub fn build(topo: &Topology, w: &Weights, partition: &Partition) -> Overlay {
        let ne = topo.n_edges();
        let tile_of = &partition.tile_of_edge;
        let members = partition.members();
        let mut is_entry = vec![false; ne];
        let mut is_exit = vec![false; ne];
        for a in 0..topo.n_arcs() {
            let (i, o) = (topo.arc_in[a] as usize, topo.arc_out[a] as usize);
            if tile_of[i] != tile_of[o] && w.arc_cost[a].is_finite() {
                is_exit[i] = true;
                is_entry[o] = true;
            }
        }
        let hashes = tile_hashes(topo, w, partition, &members);
        let mut entry_row = vec![-1i32; ne];
        let mut scratch = Scratch::new(ne);
        let mut tiles = Vec::with_capacity(partition.n_tiles);
        for (t, edges) in members.iter().enumerate() {
            let entries: Vec<u32> = edges.iter().copied().filter(|&e| is_entry[e as usize]).collect();
            let exits: Vec<u32> = edges.iter().copied().filter(|&e| is_exit[e as usize]).collect();
            let (nx, mut cost, mut secs, mut meters) = (exits.len(), Vec::new(), Vec::new(), Vec::new());
            cost.resize(entries.len() * nx, f64::INFINITY);
            secs.resize(entries.len() * nx, 0.0);
            meters.resize(entries.len() * nx, 0.0);
            for (r, &p) in entries.iter().enumerate() {
                entry_row[p as usize] = r as i32;
                scratch.run(topo, w, tile_of, t as u32, p, None);
                for (j, &q) in exits.iter().enumerate() {
                    if scratch.dist[q as usize].is_finite() {
                        cost[r * nx + j] = scratch.dist[q as usize];
                        secs[r * nx + j] = scratch.secs[q as usize];
                        meters[r * nx + j] = scratch.meters[q as usize];
                    }
                }
            }
            tiles.push(TileTable {
                entries,
                exits,
                cost,
                secs,
                meters,
                hash: hashes[t],
            });
        }
        Overlay {
            key: ValidityKey {
                weights: w.key.clone(),
                data_version: topo.data_version.clone(),
                schema: SCHEMA,
            },
            partition: partition.clone(),
            n_edges: ne,
            n_arcs: topo.n_arcs(),
            tiles,
            members,
            entry_row,
            is_exit,
        }
    }

    pub fn tile_of(&self, e: u32) -> u32 {
        self.partition.tile_of_edge[e as usize]
    }
    pub(crate) fn entry_row(&self, e: u32) -> Option<usize> {
        let r = self.entry_row[e as usize];
        (r >= 0).then_some(r as usize)
    }
    pub(crate) fn is_exit(&self, e: u32) -> bool {
        self.is_exit[e as usize]
    }

    /// Fail-closed global check: may this overlay be used at all with `w` over `topo`?
    /// (Per-tile staleness is `stale_tiles`.) Mismatches are reported in priority order.
    pub fn check(&self, topo: &Topology, w: &Weights) -> Result<(), Mismatch> {
        if self.key.schema != SCHEMA {
            return Err(Mismatch::Schema);
        }
        if self.key.data_version != topo.data_version {
            return Err(Mismatch::DataVersion);
        }
        if self.n_edges != topo.n_edges() || self.n_arcs != topo.n_arcs() {
            return Err(Mismatch::Topology);
        }
        match self.key.weights.first_difference(&w.key) {
            Some(m) => Err(m),
            None => Ok(()),
        }
    }

    /// Tiles whose inputs changed since the overlay was built. They stay correct as *local* tiles
    /// (searched with original arcs), so a partial change costs speed, never exactness.
    pub fn stale_tiles(&self, topo: &Topology, w: &Weights) -> Vec<u32> {
        let now = tile_hashes(topo, w, &self.partition, &self.members);
        (0..self.tiles.len())
            .filter(|&t| now[t] != self.tiles[t].hash)
            .map(|t| t as u32)
            .collect()
    }

    pub fn n_shortcuts(&self) -> usize {
        self.tiles
            .iter()
            .map(|t| t.cost.iter().filter(|c| c.is_finite()).count())
            .sum()
    }
    pub fn n_portals(&self) -> (usize, usize) {
        self.tiles
            .iter()
            .fold((0, 0), |(a, b), t| (a + t.entries.len(), b + t.exits.len()))
    }

    /// The in-tile edges strictly between entry portal `p` and exit portal `q` of one tile, in
    /// driving order, recomputed by a tile-local search and verified against the stored shortcut
    /// (cost, real seconds and meters). `Err` means the table does not describe this graph.
    pub fn unpack(
        &self,
        topo: &Topology,
        w: &Weights,
        scratch: &mut Scratch,
        p: u32,
        q: u32,
    ) -> Result<Vec<u32>, String> {
        let tile = self.tile_of(p);
        if self.tile_of(q) != tile {
            return Err(format!("shortcut {p}->{q} spans tiles"));
        }
        let table = &self.tiles[tile as usize];
        let row = self.entry_row(p).ok_or_else(|| format!("{p} is not an entry portal"))?;
        let col = table
            .exits
            .binary_search(&q)
            .map_err(|_| format!("{q} is not an exit portal"))?;
        let at = row * table.exits.len() + col;
        scratch.run(topo, w, &self.partition.tile_of_edge, tile, p, Some(q));
        let (d, s, m) = (
            scratch.dist[q as usize],
            scratch.secs[q as usize],
            scratch.meters[q as usize],
        );
        if !(close(d, table.cost[at]) && close(s, table.secs[at]) && close(m, table.meters[at])) {
            return Err(format!(
                "shortcut {p}->{q} stores ({}, {}, {}) but the tile gives ({d}, {s}, {m})",
                table.cost[at], table.secs[at], table.meters[at]
            ));
        }
        let mut mid = Vec::new();
        let mut v = scratch.pred[q as usize];
        while v != p {
            if v == NONE {
                return Err(format!("shortcut {p}->{q}: broken predecessor chain"));
            }
            mid.push(v);
            v = scratch.pred[v as usize];
        }
        mid.reverse();
        Ok(mid)
    }
}
