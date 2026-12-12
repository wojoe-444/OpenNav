//! Assignments of edges to tiles.
//!
//! The overlay is exact for **any** assignment: correctness never relies on tiles being compact or
//! owned by tail node. Production tiles are Morton ranges of the tail node (design section 4.2);
//! the test partitions here deliberately include pathological ones (every edge its own tile, random
//! scatter) because those maximise portals and so stress the shortcut logic the hardest.

use crate::graph::Topology;

#[derive(Clone, Debug)]
pub struct Partition {
    pub label: String,
    pub tile_of_edge: Vec<u32>,
    pub n_tiles: usize,
}

fn splitmix(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9e37_79b9_7f4a_7c15);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    x ^ (x >> 31)
}

impl Partition {
    pub fn single(topo: &Topology) -> Partition {
        Partition {
            label: "single".into(),
            tile_of_edge: vec![0; topo.n_edges()],
            n_tiles: 1,
        }
    }

    /// `cols x rows` cells over the node bounding box; an edge belongs to the cell of its tail node.
    pub fn grid(topo: &Topology, cols: usize, rows: usize) -> Partition {
        let (lat0, lat1) = minmax(&topo.node_lat);
        let (lon0, lon1) = minmax(&topo.node_lon);
        let cell = |v: f64, lo: f64, hi: f64, n: usize| -> usize {
            if hi <= lo {
                0
            } else {
                (((v - lo) / (hi - lo) * n as f64) as usize).min(n - 1)
            }
        };
        let tile_of_edge = topo
            .tail
            .iter()
            .map(|&t| {
                let t = t as usize;
                (cell(topo.node_lat[t], lat0, lat1, rows) * cols + cell(topo.node_lon[t], lon0, lon1, cols)) as u32
            })
            .collect();
        Partition {
            label: format!("grid{cols}x{rows}"),
            tile_of_edge,
            n_tiles: cols * rows,
        }
    }

    pub fn per_edge(topo: &Topology) -> Partition {
        Partition {
            label: "per-edge".into(),
            tile_of_edge: (0..topo.n_edges() as u32).collect(),
            n_tiles: topo.n_edges().max(1),
        }
    }

    /// Edges scattered over `k` tiles by a seeded hash (no spatial coherence at all).
    pub fn scatter_edges(topo: &Topology, k: usize, seed: u64) -> Partition {
        let tile_of_edge = (0..topo.n_edges() as u64)
            .map(|e| (splitmix(seed ^ splitmix(e)) % k as u64) as u32)
            .collect();
        Partition {
            label: format!("scatter-edges{k}-s{seed}"),
            tile_of_edge,
            n_tiles: k,
        }
    }

    /// Nodes scattered over `k` tiles; an edge follows its tail node (the production ownership rule).
    pub fn scatter_nodes(topo: &Topology, k: usize, seed: u64) -> Partition {
        let tile_of_edge = topo
            .tail
            .iter()
            .map(|&t| (splitmix(seed ^ splitmix(t as u64)) % k as u64) as u32)
            .collect();
        Partition {
            label: format!("scatter-nodes{k}-s{seed}"),
            tile_of_edge,
            n_tiles: k,
        }
    }

    pub fn members(&self) -> Vec<Vec<u32>> {
        let mut m = vec![Vec::new(); self.n_tiles];
        for (e, &t) in self.tile_of_edge.iter().enumerate() {
            m[t as usize].push(e as u32);
        }
        m
    }
}

fn minmax(v: &[f64]) -> (f64, f64) {
    v.iter().fold((f64::INFINITY, f64::NEG_INFINITY), |(lo, hi), &x| {
        (lo.min(x), hi.max(x))
    })
}

/// The partitions every parity run covers.
pub fn standard_partitions(topo: &Topology) -> Vec<Partition> {
    vec![
        Partition::single(topo),
        Partition::grid(topo, 2, 1),
        Partition::grid(topo, 1, 2),
        Partition::grid(topo, 2, 2),
        Partition::grid(topo, 3, 2),
        Partition::scatter_nodes(topo, 4, 1),
        Partition::scatter_edges(topo, 5, 2),
        Partition::scatter_edges(topo, 11, 3),
        Partition::per_edge(topo),
    ]
}
