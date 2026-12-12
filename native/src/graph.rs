//! The line graph and the weight sets that live on it.
//!
//! `Topology` is structure and is shared by every scenario: directed edges (with endpoints and
//! length) and the allowed turn arcs `(e_in -> e_out)`, sorted by `e_in` like the engine's `t_in`.
//! A `Weights` set is one (profile, time key, params) evaluation of that structure, exactly what
//! `Router._weights` produced in Python: `edge_time`, routing `arc_cost` and real turn seconds.
//! An arc whose cost is not finite is *blocked* for that profile (never traversed).

use std::fmt;
use std::ops::Range;

/// Smallest arc weight, as in `Router.search` (scipy treats 0 as "no arc").
pub const MIN_ARC_S: f64 = 1e-6;

pub fn clamp_arc(w: f64) -> f64 {
    if w.is_finite() {
        w.max(MIN_ARC_S)
    } else {
        w
    }
}

/// What a weight set was computed for. Shortcuts are valid only under exactly this key
/// (design section 7.5); the strings are opaque to the router and only compared.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WeightsKey {
    /// Profile id and version, e.g. `car@1`.
    pub profile: String,
    /// Content hash of the profile definition (rules, vehicle policy, turn model).
    pub profile_hash: String,
    /// What the traffic model read from the departure: `wd<weekday>-m<minute>` or `free`.
    pub time_key: String,
    /// Hash of the cost-model parameters (`Params`).
    pub params_key: String,
}

/// Why an overlay may not be used with a weight set. Ordered by how fundamental the difference is.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Mismatch {
    Schema,
    DataVersion,
    Topology,
    Profile,
    TimeKey,
    Params,
}

impl fmt::Display for Mismatch {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Mismatch::Schema => "overlay schema version",
            Mismatch::DataVersion => "data version",
            Mismatch::Topology => "graph topology",
            Mismatch::Profile => "profile",
            Mismatch::TimeKey => "time key",
            Mismatch::Params => "params key",
        })
    }
}

impl WeightsKey {
    /// The first field in priority order that differs, if any.
    pub fn first_difference(&self, other: &WeightsKey) -> Option<Mismatch> {
        if self.profile != other.profile || self.profile_hash != other.profile_hash {
            Some(Mismatch::Profile)
        } else if self.time_key != other.time_key {
            Some(Mismatch::TimeKey)
        } else if self.params_key != other.params_key {
            Some(Mismatch::Params)
        } else {
            None
        }
    }
}

pub struct Topology {
    pub data_version: String,
    pub node_lat: Vec<f64>,
    pub node_lon: Vec<f64>,
    pub tail: Vec<u32>,
    pub head: Vec<u32>,
    pub length_m: Vec<f64>,
    pub arc_in: Vec<u32>,
    pub arc_out: Vec<u32>,
    arc_start: Vec<usize>,
}

impl Topology {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        data_version: String,
        node_lat: Vec<f64>,
        node_lon: Vec<f64>,
        tail: Vec<u32>,
        head: Vec<u32>,
        length_m: Vec<f64>,
        arc_in: Vec<u32>,
        arc_out: Vec<u32>,
    ) -> Result<Topology, String> {
        let (nn, ne) = (node_lat.len(), tail.len());
        if node_lon.len() != nn || head.len() != ne || length_m.len() != ne || arc_in.len() != arc_out.len() {
            return Err("column lengths disagree".into());
        }
        if ne > u32::MAX as usize / 2 {
            return Err("too many edges for u32 ids".into());
        }
        for e in 0..ne {
            if tail[e] as usize >= nn || head[e] as usize >= nn {
                return Err(format!("edge {e}: endpoint out of range"));
            }
            if !(length_m[e].is_finite() && length_m[e] >= 0.0) {
                return Err(format!("edge {e}: bad length"));
            }
        }
        let mut arc_start = vec![0usize; ne + 1];
        let mut prev = 0u32;
        for a in 0..arc_in.len() {
            let (i, o) = (arc_in[a], arc_out[a]);
            if i as usize >= ne || o as usize >= ne {
                return Err(format!("arc {a}: edge out of range"));
            }
            if i < prev {
                return Err(format!("arc {a}: arcs must be sorted by incoming edge"));
            }
            prev = i;
            if head[i as usize] != tail[o as usize] {
                return Err(format!("arc {a}: edges {i} -> {o} do not meet at a node"));
            }
            arc_start[i as usize + 1] += 1;
        }
        for e in 0..ne {
            arc_start[e + 1] += arc_start[e];
        }
        Ok(Topology {
            data_version,
            node_lat,
            node_lon,
            tail,
            head,
            length_m,
            arc_in,
            arc_out,
            arc_start,
        })
    }

    pub fn n_edges(&self) -> usize {
        self.tail.len()
    }
    pub fn n_arcs(&self) -> usize {
        self.arc_in.len()
    }
    pub fn n_nodes(&self) -> usize {
        self.node_lat.len()
    }
    /// Indices of the arcs leaving state `e`.
    pub fn arcs_of(&self, e: u32) -> Range<usize> {
        self.arc_start[e as usize]..self.arc_start[e as usize + 1]
    }
    pub fn arc_between(&self, e_in: u32, e_out: u32) -> Option<usize> {
        self.arcs_of(e_in).find(|&a| self.arc_out[a] == e_out)
    }
}

#[derive(Clone, Debug)]
pub struct Weights {
    pub key: WeightsKey,
    /// Seconds to drive each edge end to end (`Router.edge_time`).
    pub edge_time: Vec<f64>,
    /// Routing cost of each arc: turn routing cost + `edge_time[e_out]`, clamped to `MIN_ARC_S`.
    /// Not finite = blocked.
    pub arc_cost: Vec<f64>,
    /// Real seconds spent at each turn (`turn_costs(routing=False)`), used for reported ETA only.
    pub arc_real: Vec<f64>,
}

impl Weights {
    pub fn new(
        topo: &Topology,
        key: WeightsKey,
        edge_time: Vec<f64>,
        arc_cost_raw: Vec<f64>,
        arc_real: Vec<f64>,
    ) -> Result<Weights, String> {
        if edge_time.len() != topo.n_edges() || arc_cost_raw.len() != topo.n_arcs() || arc_real.len() != topo.n_arcs() {
            return Err("weight vector length does not match topology".into());
        }
        if edge_time.iter().any(|x| !(x.is_finite() && *x >= 0.0)) {
            return Err("edge_time must be finite and non-negative".into());
        }
        if arc_cost_raw.iter().any(|x| x.is_nan() || *x == f64::NEG_INFINITY) {
            return Err("arc_cost must not be NaN or -inf".into());
        }
        if arc_real.iter().any(|x| !x.is_finite()) {
            return Err("arc_real must be finite".into());
        }
        let arc_cost = arc_cost_raw.into_iter().map(clamp_arc).collect();
        Ok(Weights {
            key,
            edge_time,
            arc_cost,
            arc_real,
        })
    }
}
