//! The Python face of `core`: `Graph`, `Router`, `Route`, `NoRouteError`.
//!
//! Every search runs with the GIL released (`Python::detach`), on data the binding owns, so other
//! Python threads keep running and may query the same `Router` concurrently. Errors map to
//! `ValueError` (bad input), `NoRouteError` (a `LookupError`) and `RuntimeError` (internal);
//! a Rust panic surfaces as `pyo3_runtime.PanicException` instead of aborting the interpreter.

use crate::core::{self, Answer, Engine, Error};
use opennav_shortcuts::{Snap, Topology, WeightsKey};
use pyo3::exceptions::{PyLookupError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use std::sync::Arc;

pyo3::create_exception!(
    opennav_native,
    NoRouteError,
    PyLookupError,
    "The destination cannot be reached from the origin under these weights."
);

pub(crate) fn to_py(e: Error) -> PyErr {
    match e {
        Error::Input(s) => PyValueError::new_err(s),
        Error::NoRoute => NoRouteError::new_err(Error::NoRoute.to_string()),
        Error::Internal(_) => PyRuntimeError::new_err(e.to_string()),
    }
}

fn snap(edges: Vec<(u32, f64)>) -> Snap {
    Snap { edges }
}

/// The line graph: nodes, directed edges and allowed turns, shared by any number of `Router`s.
///
/// Arcs must be sorted by `arc_in` and connect `head[arc_in] == tail[arc_out]`. Columns accept any
/// Python sequence of numbers, including NumPy arrays (converted element by element; pass
/// `.tolist()` for large graphs). The data is copied into Rust once.
#[pyclass(frozen, module = "opennav_native")]
pub struct Graph {
    pub(crate) topo: Arc<Topology>,
}

#[pymethods]
impl Graph {
    #[new]
    #[pyo3(signature = (node_lat, node_lon, tail, head, length_m, arc_in, arc_out, *, data_version = String::new()))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        node_lat: Vec<f64>,
        node_lon: Vec<f64>,
        tail: Vec<u32>,
        head: Vec<u32>,
        length_m: Vec<f64>,
        arc_in: Vec<u32>,
        arc_out: Vec<u32>,
        data_version: String,
    ) -> PyResult<Graph> {
        let topo =
            core::topology(data_version, node_lat, node_lon, tail, head, length_m, arc_in, arc_out).map_err(to_py)?;
        Ok(Graph { topo: Arc::new(topo) })
    }

    #[getter]
    fn n_nodes(&self) -> usize {
        self.topo.n_nodes()
    }
    #[getter]
    fn n_edges(&self) -> usize {
        self.topo.n_edges()
    }
    #[getter]
    fn n_arcs(&self) -> usize {
        self.topo.n_arcs()
    }
    #[getter]
    fn data_version(&self) -> String {
        self.topo.data_version.clone()
    }
    fn __repr__(&self) -> String {
        format!(
            "Graph(n_nodes={}, n_edges={}, n_arcs={}, data_version={:?})",
            self.topo.n_nodes(),
            self.topo.n_edges(),
            self.topo.n_arcs(),
            self.topo.data_version
        )
    }
}

/// One answer. `cost` is what the search minimised (`Path.cost` in Python); `distance_m` and
/// `duration_s` are computed from the edge path with `route_summary`'s formulas.
#[pyclass(frozen, get_all, module = "opennav_native")]
pub struct Route {
    cost: f64,
    edges: Vec<u32>,
    start_frac: f64,
    end_frac: f64,
    distance_m: f64,
    duration_s: f64,
    /// `"exact"` or `"hierarchical"`.
    method: String,
    /// Why shortcuts were not used (`"no-overlay"`, `"unpack-failed"`), `""` when they were.
    fallback: String,
    shortcuts_used: usize,
    settled: usize,
}

impl From<Answer> for Route {
    fn from(a: Answer) -> Route {
        Route {
            cost: a.cost,
            edges: a.edges,
            start_frac: a.start_frac,
            end_frac: a.end_frac,
            distance_m: a.distance_m,
            duration_s: a.duration_s,
            method: a.method.into(),
            fallback: a.fallback,
            shortcuts_used: a.shortcuts_used,
            settled: a.settled,
        }
    }
}

#[pymethods]
impl Route {
    fn __repr__(&self) -> String {
        format!(
            "Route(cost={}, distance_m={}, duration_s={}, edges={}, method={:?})",
            self.cost,
            self.distance_m,
            self.duration_s,
            self.edges.len(),
            self.method
        )
    }
}

/// Exact (and optionally shortcut-accelerated) routing over a `Graph` with one weight set.
///
/// `edge_time`: seconds per edge; `arc_cost`: routing cost per arc (turn cost + time of the edge
/// entered, as `Router.arc_w`; `inf` blocks the turn); `arc_real`: real turn seconds for the ETA.
/// `tiles`: optional tile id per edge; when given, a shortcut overlay is built and used, with an
/// automatic exact fallback. Results are identical either way. Immutable and thread safe.
#[pyclass(frozen, module = "opennav_native")]
pub struct Router {
    engine: Arc<Engine>,
}

type PySnap = Vec<(u32, f64)>;

#[pymethods]
impl Router {
    #[new]
    #[pyo3(signature = (graph, edge_time, arc_cost, arc_real, *, tiles = None, profile = String::new(), profile_hash = String::new(), time_key = String::new(), params_key = String::new()))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        graph: &Graph,
        edge_time: Vec<f64>,
        arc_cost: Vec<f64>,
        arc_real: Vec<f64>,
        tiles: Option<Vec<u32>>,
        profile: String,
        profile_hash: String,
        time_key: String,
        params_key: String,
    ) -> PyResult<Router> {
        let key = WeightsKey {
            profile,
            profile_hash,
            time_key,
            params_key,
        };
        let topo = graph.topo.clone();
        // Building an overlay runs a Dijkstra per portal: do it without the GIL.
        let engine = py
            .detach(|| Engine::new(topo, key, edge_time, arc_cost, arc_real, tiles))
            .map_err(to_py)?;
        Ok(Router {
            engine: Arc::new(engine),
        })
    }

    /// Route from `src` to `dst`, each a list of `(edge, fraction)` snaps (any edge may be used).
    /// Raises `NoRouteError` when unreachable and `ValueError` for malformed snaps.
    fn route(&self, py: Python<'_>, src: PySnap, dst: PySnap) -> PyResult<Route> {
        let engine = self.engine.clone();
        let (s, d) = (snap(src), snap(dst));
        py.detach(move || engine.route(&s, &d)).map(Route::from).map_err(to_py)
    }

    /// Route many `(src, dst)` pairs in one call. Returns a list in input order holding a `Route`
    /// per routed pair and `None` per unreachable pair. Any malformed pair raises `ValueError`
    /// naming its index before anything is returned.
    fn route_many(&self, py: Python<'_>, pairs: Vec<(PySnap, PySnap)>) -> PyResult<Vec<Option<Route>>> {
        let engine = self.engine.clone();
        let pairs: Vec<(Snap, Snap)> = pairs.into_iter().map(|(s, d)| (snap(s), snap(d))).collect();
        let results = py.detach(move || engine.route_many(&pairs));
        results
            .into_iter()
            .enumerate()
            .map(|(i, r)| match r {
                Ok(a) => Ok(Some(Route::from(a))),
                Err(Error::NoRoute) => Ok(None),
                Err(Error::Input(s)) => Err(PyValueError::new_err(format!("pair {i}: {s}"))),
                Err(e) => Err(to_py(e)),
            })
            .collect()
    }

    /// Routing cost of a given edge path between the snaps, `None` if the path is not legal.
    fn path_cost(&self, src: PySnap, dst: PySnap, edges: Vec<u32>) -> PyResult<Option<f64>> {
        self.engine.path_cost(&snap(src), &snap(dst), &edges).map_err(to_py)
    }

    #[getter]
    fn has_overlay(&self) -> bool {
        self.engine.has_overlay()
    }
    #[getter]
    fn n_shortcuts(&self) -> usize {
        self.engine.n_shortcuts()
    }
    fn __repr__(&self) -> String {
        format!(
            "Router(n_edges={}, overlay={}, n_shortcuts={})",
            self.engine.topology().n_edges(),
            self.engine.has_overlay(),
            self.engine.n_shortcuts()
        )
    }
}

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Graph>()?;
    m.add_class::<Router>()?;
    m.add_class::<Route>()?;
    crate::passenger_py::register(m)?;
    m.add("NoRouteError", m.py().get_type::<NoRouteError>())?;
    m.add("FRACTION_SLACK", core::FRACTION_SLACK)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
