//! The Python face of `passenger` (#81): `PassengerGraph`, `PassengerRouter`, `PassengerPath`.
//!
//! Same rules as `python.rs`: inputs are validated in Rust, searches release the GIL, errors map to
//! `ValueError` / `NoRouteError` / `RuntimeError`. The adapter that turns these into an
//! `opennav.engine`-compatible router lives in `python/opennav_native/passenger.py`.

use crate::core::{Engine, Error};
use crate::passenger::{self, Found, Options, PassengerGraph as PGraph, SnapIndex};
use crate::python::{to_py, Graph};
use opennav_shortcuts::{Snap, WeightsKey};
use pyo3::prelude::*;
use std::sync::Arc;

/// Static passenger structure over a `Graph`: edge geometry, snap index and incoming-arc index.
///
/// `geom_off` (n_edges + 1 offsets) indexes `geom_lat`/`geom_lon` (each edge's polyline in travel
/// direction, at least 2 points). `highway[e]` marks edges skipped by `snap` unless
/// `allow_highway` (`cls <= TRUNK or F_LINK` in the engine). `seg`/`piece` identify the road piece
/// an edge belongs to; both directions of a piece are returned by one snap. `k_lat`, `k_lon`:
/// metres per degree used by the engine's snap metric.
#[pyclass(frozen, module = "opennav_native")]
pub struct PassengerGraph {
    inner: Arc<PGraph>,
}

#[pymethods]
impl PassengerGraph {
    #[new]
    #[pyo3(signature = (graph, geom_off, geom_lat, geom_lon, highway, seg, piece, k_lat, k_lon))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        graph: &Graph,
        geom_off: Vec<u32>,
        geom_lat: Vec<f64>,
        geom_lon: Vec<f64>,
        highway: Vec<bool>,
        seg: Vec<u32>,
        piece: Vec<u32>,
        k_lat: f64,
        k_lon: f64,
    ) -> PyResult<PassengerGraph> {
        let topo = graph.topo.clone();
        let inner = py
            .detach(move || {
                let idx = SnapIndex::new(&topo, geom_off, geom_lat, geom_lon, highway, seg, piece, (k_lat, k_lon))?;
                Ok::<_, Error>(PGraph::new(topo, idx))
            })
            .map_err(to_py)?;
        Ok(PassengerGraph { inner: Arc::new(inner) })
    }

    /// `(lat, lon, dist_m, [(edge, fraction), ...])` of the nearest allowed road piece among the
    /// `k` nearest geometry vertices, or `None` if none is allowed.
    #[pyo3(signature = (lat, lon, allow_highway = false, k = 64))]
    #[allow(clippy::type_complexity)]
    fn snap(
        &self,
        py: Python<'_>,
        lat: f64,
        lon: f64,
        allow_highway: bool,
        k: usize,
    ) -> PyResult<Option<(f64, f64, f64, Vec<(u32, f64)>)>> {
        if !(lat.is_finite() && lon.is_finite()) {
            return Err(pyo3::exceptions::PyValueError::new_err("lat and lon must be finite"));
        }
        let g = self.inner.clone();
        Ok(py
            .detach(move || g.snaps.snap(lat, lon, allow_highway, k))
            .map(|s| (s.lat, s.lon, s.dist_m, s.edges)))
    }

    fn __repr__(&self) -> String {
        format!("PassengerGraph(n_edges={})", self.inner.topo.n_edges())
    }
}

/// One path: `edges`, `cost` (what the search minimised), `start_frac`/`end_frac`, per-traversal
/// `times` and `turns` (as `Router.path_times`), `distance_m`, `duration_s` and `method`
/// (`"exact"`, `"hierarchical"` or `"via"` for an alternative).
#[pyclass(frozen, get_all, module = "opennav_native")]
pub struct PassengerPath {
    edges: Vec<u32>,
    cost: f64,
    start_frac: f64,
    end_frac: f64,
    times: Vec<f64>,
    turns: Vec<f64>,
    distance_m: f64,
    duration_s: f64,
    method: String,
}

impl From<Found> for PassengerPath {
    fn from(f: Found) -> PassengerPath {
        PassengerPath {
            edges: f.edges,
            cost: f.cost,
            start_frac: f.start_frac,
            end_frac: f.end_frac,
            times: f.times,
            turns: f.turns,
            distance_m: f.distance_m,
            duration_s: f.duration_s,
            method: f.method.into(),
        }
    }
}

#[pymethods]
impl PassengerPath {
    fn __repr__(&self) -> String {
        format!(
            "PassengerPath(cost={}, distance_m={}, duration_s={}, edges={}, method={:?})",
            self.cost,
            self.distance_m,
            self.duration_s,
            self.edges.len(),
            self.method
        )
    }
}

/// A `PassengerGraph` under one weight set (same arrays and keyword arguments as `Router`).
#[pyclass(frozen, module = "opennav_native")]
pub struct PassengerRouter {
    inner: Arc<passenger::PassengerRouter>,
}

type PySnap = Vec<(u32, f64)>;

#[pymethods]
impl PassengerRouter {
    #[new]
    #[pyo3(signature = (graph, edge_time, arc_cost, arc_real, *, tiles = None, profile = String::new(), profile_hash = String::new(), time_key = String::new(), params_key = String::new()))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        graph: &PassengerGraph,
        edge_time: Vec<f64>,
        arc_cost: Vec<f64>,
        arc_real: Vec<f64>,
        tiles: Option<Vec<u32>>,
        profile: String,
        profile_hash: String,
        time_key: String,
        params_key: String,
    ) -> PyResult<PassengerRouter> {
        let key = WeightsKey {
            profile,
            profile_hash,
            time_key,
            params_key,
        };
        let g = graph.inner.clone();
        let inner = py
            .detach(move || {
                let eng = Engine::new(g.topo.clone(), key, edge_time, arc_cost, arc_real, tiles)?;
                passenger::PassengerRouter::new(g, eng)
            })
            .map_err(to_py)?;
        Ok(PassengerRouter { inner: Arc::new(inner) })
    }

    /// `Router.search`: best path first, then up to `alternatives` alternatives. Raises
    /// `NoRouteError` when unreachable and `ValueError` for malformed snaps or options.
    #[pyo3(signature = (src, dst, alternatives = 2, max_stretch = 0.3, max_share = 0.7))]
    fn search(
        &self,
        py: Python<'_>,
        src: PySnap,
        dst: PySnap,
        alternatives: usize,
        max_stretch: f64,
        max_share: f64,
    ) -> PyResult<Vec<PassengerPath>> {
        let r = self.inner.clone();
        let (s, d) = (Snap { edges: src }, Snap { edges: dst });
        let opt = Options {
            alternatives,
            max_stretch,
            max_share,
        };
        py.detach(move || r.search(&s, &d, opt))
            .map(|v| v.into_iter().map(PassengerPath::from).collect())
            .map_err(to_py)
    }

    #[getter]
    fn has_overlay(&self) -> bool {
        self.inner.engine.has_overlay()
    }

    fn __repr__(&self) -> String {
        format!(
            "PassengerRouter(n_edges={}, overlay={})",
            self.inner.graph.topo.n_edges(),
            self.inner.engine.has_overlay()
        )
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PassengerGraph>()?;
    m.add_class::<PassengerRouter>()?;
    m.add_class::<PassengerPath>()?;
    Ok(())
}
