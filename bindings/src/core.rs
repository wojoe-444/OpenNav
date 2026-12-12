//! The binding's engine, free of any Python type so `cargo test` covers it without an interpreter.
//!
//! It owns what `native::Router` only borrows (topology, one weight set, an optional overlay),
//! validates every input before the search sees it, and classifies failures so the Python layer
//! can map them to exceptions without parsing strings.

use opennav_shortcuts::{Method, Overlay, Partition, QueryError, Router, Snap, Topology, Weights, WeightsKey};
use std::fmt;
use std::sync::Arc;

/// Snap fractions may round a few binary64 steps above 1 at an edge's end. Same allowance as the
/// existing ctypes bridge (`native/metro.md`); anything further is rejected, never clamped.
pub const FRACTION_SLACK: f64 = 8.0 * f64::EPSILON;

/// Why a call failed, coarse enough to become one Python exception class each.
#[derive(Clone, Debug, PartialEq)]
pub enum Error {
    /// Malformed graph, weights, tiles or snaps (Python `ValueError`).
    Input(String),
    /// Valid inputs, but the destination is unreachable (Python `NoRouteError`, a `LookupError`).
    NoRoute,
    /// A bug or a broken invariant inside the search (Python `RuntimeError`).
    Internal(String),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Input(s) => f.write_str(s),
            Error::NoRoute => f.write_str("no route found between origin and destination"),
            Error::Internal(s) => write!(f, "internal error in native search: {s}"),
        }
    }
}

impl std::error::Error for Error {}

impl From<QueryError> for Error {
    fn from(e: QueryError) -> Error {
        match e {
            QueryError::NoRoute => Error::NoRoute,
            QueryError::EmptySnap => Error::Input("snap is empty: give at least one (edge, fraction)".into()),
            QueryError::BadInput(s) => Error::Input(s),
            // `Router::route` already turns Unpack into an exact re-run; seeing it here is a bug.
            QueryError::Unpack(s) | QueryError::Inconsistent(s) => Error::Internal(s),
        }
    }
}

/// Builds the shared line graph. Columns as in `native/src/graph.rs`.
#[allow(clippy::too_many_arguments)]
pub fn topology(
    data_version: String,
    node_lat: Vec<f64>,
    node_lon: Vec<f64>,
    tail: Vec<u32>,
    head: Vec<u32>,
    length_m: Vec<f64>,
    arc_in: Vec<u32>,
    arc_out: Vec<u32>,
) -> Result<Topology, Error> {
    if node_lat.iter().chain(node_lon.iter()).any(|x| !x.is_finite()) {
        return Err(Error::Input("node coordinates must be finite".into()));
    }
    Topology::new(data_version, node_lat, node_lon, tail, head, length_m, arc_in, arc_out).map_err(Error::Input)
}

/// One (graph, weight set, optional overlay). Immutable after construction, so it is `Send + Sync`
/// and many threads may query it at once.
pub struct Engine {
    topo: Arc<Topology>,
    weights: Weights,
    overlay: Option<Overlay>,
}

/// What a query returns. Distance and ETA come from the unpacked edge path (never shortcut sums).
#[derive(Clone, Debug, PartialEq)]
pub struct Answer {
    pub cost: f64,
    pub edges: Vec<u32>,
    pub start_frac: f64,
    pub end_frac: f64,
    pub distance_m: f64,
    pub duration_s: f64,
    /// `"exact"` or `"hierarchical"`.
    pub method: &'static str,
    /// Why shortcuts were not used (`no-overlay`, `unpack-failed`, ...), empty when they were.
    pub fallback: String,
    pub shortcuts_used: usize,
    pub settled: usize,
}

impl Engine {
    /// `tiles`: `None` for the exact search only, or one tile id per edge to build a shortcut
    /// overlay (any assignment is exact; see `native/README.md`).
    pub fn new(
        topo: Arc<Topology>,
        key: WeightsKey,
        edge_time: Vec<f64>,
        arc_cost: Vec<f64>,
        arc_real: Vec<f64>,
        tiles: Option<Vec<u32>>,
    ) -> Result<Engine, Error> {
        let weights = Weights::new(&topo, key, edge_time, arc_cost, arc_real).map_err(Error::Input)?;
        let overlay = match tiles {
            None => None,
            Some(t) => {
                let part = partition(&topo, t)?;
                let ov = Overlay::build(&topo, &weights, &part);
                // Built from these very weights, so it must validate; fail closed if not.
                ov.check(&topo, &weights)
                    .map_err(|m| Error::Internal(format!("fresh overlay rejected: {m}")))?;
                if !ov.stale_tiles(&topo, &weights).is_empty() {
                    return Err(Error::Internal("fresh overlay has stale tiles".into()));
                }
                Some(ov)
            }
        };
        Ok(Engine { topo, weights, overlay })
    }

    pub fn topology(&self) -> &Topology {
        &self.topo
    }

    /// The weight set this engine routes with (read by the #81 passenger search).
    pub fn weights(&self) -> &Weights {
        &self.weights
    }

    pub fn has_overlay(&self) -> bool {
        self.overlay.is_some()
    }

    pub fn n_shortcuts(&self) -> usize {
        self.overlay.as_ref().map_or(0, Overlay::n_shortcuts)
    }

    /// A `native::Router` for a run of queries. With an overlay this re-validates it (hashes every
    /// tile), so batch calls build one per batch, not per query.
    fn router(&self) -> Router<'_> {
        Router::new(&self.topo, &self.weights, self.overlay.as_ref())
    }

    pub fn route(&self, src: &Snap, dst: &Snap) -> Result<Answer, Error> {
        self.route_with(&self.router(), src, dst)
    }

    /// One result per pair, in order; a failed pair never aborts the others.
    pub fn route_many(&self, pairs: &[(Snap, Snap)]) -> Vec<Result<Answer, Error>> {
        let router = self.router();
        pairs.iter().map(|(s, d)| self.route_with(&router, s, d)).collect()
    }

    fn route_with(&self, router: &Router<'_>, src: &Snap, dst: &Snap) -> Result<Answer, Error> {
        self.check_snap("origin", src)?;
        self.check_snap("destination", dst)?;
        let a = router.route(src, dst)?;
        let (method, fallback, shortcuts_used) = match a.method {
            Method::Hierarchical { shortcuts_used, .. } => ("hierarchical", String::new(), shortcuts_used),
            Method::Exact(f) => ("exact", f.label(), 0),
        };
        Ok(Answer {
            cost: a.route.cost,
            edges: a.route.edges,
            start_frac: a.route.start_frac,
            end_frac: a.route.end_frac,
            distance_m: a.route.distance_m,
            duration_s: a.route.duration_s,
            method,
            fallback,
            shortcuts_used,
            settled: a.stats.settled,
        })
    }

    /// Routing cost of a given edge path, `None` if it is not a legal path between the snaps.
    /// For judging equal-cost ties against another implementation.
    pub fn path_cost(&self, src: &Snap, dst: &Snap, edges: &[u32]) -> Result<Option<f64>, Error> {
        self.check_snap("origin", src)?;
        self.check_snap("destination", dst)?;
        let n = self.topo.n_edges();
        if let Some(e) = edges.iter().find(|&&e| e as usize >= n) {
            return Err(Error::Input(format!(
                "path edge {e} out of range (graph has {n} edges)"
            )));
        }
        Ok(opennav_shortcuts::search::path_cost(
            &self.topo,
            &self.weights,
            src,
            dst,
            edges,
        ))
    }

    fn check_snap(&self, what: &str, s: &Snap) -> Result<(), Error> {
        if s.edges.is_empty() {
            return Err(Error::Input(format!(
                "{what} snap is empty: give at least one (edge, fraction)"
            )));
        }
        let n = self.topo.n_edges();
        for &(e, f) in &s.edges {
            if e as usize >= n {
                return Err(Error::Input(format!(
                    "{what} edge {e} out of range (graph has {n} edges)"
                )));
            }
            if !(f.is_finite() && (0.0..=1.0 + FRACTION_SLACK).contains(&f)) {
                return Err(Error::Input(format!(
                    "{what} fraction {f} on edge {e} is not within [0, 1]"
                )));
            }
        }
        Ok(())
    }
}

fn partition(topo: &Topology, tiles: Vec<u32>) -> Result<Partition, Error> {
    let ne = topo.n_edges();
    if tiles.len() != ne {
        return Err(Error::Input(format!(
            "tiles has {} entries for {ne} edges",
            tiles.len()
        )));
    }
    let n_tiles = tiles.iter().max().map_or(0, |&m| m as usize + 1);
    if n_tiles > ne.max(1) {
        return Err(Error::Input(format!(
            "tile id {} exceeds the edge count {ne}",
            n_tiles - 1
        )));
    }
    Ok(Partition {
        label: "caller".into(),
        tile_of_edge: tiles,
        n_tiles,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 0 -> 1 -> 2 in a line, plus 1 -> 3 as a detour that rejoins at 2 via edge 3.
    ///   edges: 0:(0,1) 1:(1,2) 2:(1,3) 3:(3,2)
    fn engine(tiles: Option<Vec<u32>>) -> Engine {
        let topo = topology(
            "t".into(),
            vec![0.0, 0.0, 0.0, 0.001],
            vec![0.0, 0.001, 0.002, 0.0015],
            vec![0, 1, 1, 3],
            vec![1, 2, 3, 2],
            vec![100.0, 100.0, 80.0, 80.0],
            vec![0, 0, 2],
            vec![1, 2, 3],
        )
        .unwrap();
        let key = WeightsKey {
            profile: "car@1".into(),
            profile_hash: "h".into(),
            time_key: "free".into(),
            params_key: "p".into(),
        };
        // arc cost = turn cost + time(out edge)
        Engine::new(
            Arc::new(topo),
            key,
            vec![10.0, 10.0, 4.0, 4.0],
            vec![10.0 + 1.0, 4.0 + 1.0, 4.0],
            vec![1.0, 1.0, 0.0],
            tiles,
        )
        .unwrap()
    }

    fn snap(e: u32, f: f64) -> Snap {
        Snap { edges: vec![(e, f)] }
    }

    #[test]
    fn exact_route_by_hand() {
        let a = engine(None).route(&snap(0, 0.5), &snap(1, 0.5)).unwrap();
        // via 1: 5 + 11 + (offset - 5) - offset = 11 ; via detour 2,3 ends on 3 which is not a dst edge.
        assert_eq!(a.edges, vec![0, 1]);
        assert!((a.cost - (5.0 + 11.0 - 5.0)).abs() < 1e-9, "{}", a.cost);
        assert!((a.distance_m - 100.0).abs() < 1e-9);
        assert!((a.duration_s - (5.0 + 5.0 + 1.0)).abs() < 1e-9);
        assert_eq!(a.method, "exact");
        assert_eq!(a.fallback, "no-overlay");
    }

    #[test]
    fn detour_and_overlay_agree_with_exact() {
        let exact = engine(None);
        let hier = engine(Some(vec![0, 1, 2, 3]));
        assert!(hier.has_overlay());
        let (s, d) = (
            snap(0, 0.0),
            Snap {
                edges: vec![(1, 1.0), (3, 1.0)],
            },
        );
        let a = exact.route(&s, &d).unwrap();
        let b = hier.route(&s, &d).unwrap();
        assert_eq!(a.edges, b.edges);
        assert!((a.cost - b.cost).abs() < 1e-9);
        assert!((a.duration_s - b.duration_s).abs() < 1e-9);
        assert_eq!(b.method, "hierarchical");
    }

    #[test]
    fn errors_are_classified() {
        let e = engine(None);
        assert!(matches!(e.route(&snap(1, 0.0), &snap(0, 0.5)), Err(Error::NoRoute)));
        assert!(matches!(
            e.route(&Snap { edges: vec![] }, &snap(0, 0.5)),
            Err(Error::Input(_))
        ));
        assert!(matches!(e.route(&snap(9, 0.0), &snap(0, 0.5)), Err(Error::Input(_))));
        for bad in [-0.1, 1.01, f64::NAN, f64::INFINITY] {
            assert!(
                matches!(e.route(&snap(0, bad), &snap(1, 0.5)), Err(Error::Input(_))),
                "{bad}"
            );
        }
        // A few ulps above 1 is accepted, as in the existing bridge.
        assert!(e.route(&snap(0, 0.0), &snap(1, 1.0 + 2.0 * f64::EPSILON)).is_ok());
    }

    #[test]
    fn batch_keeps_going_after_a_failure() {
        let e = engine(Some(vec![0, 0, 1, 1]));
        let pairs = vec![
            (snap(0, 0.0), snap(1, 1.0)),
            (snap(1, 0.0), snap(0, 0.5)),
            (snap(0, 2.0), snap(1, 1.0)),
            (snap(0, 0.2), snap(3, 0.5)),
        ];
        let r = e.route_many(&pairs);
        assert!(r[0].is_ok() && r[3].is_ok());
        assert_eq!(r[1], Err(Error::NoRoute));
        assert!(matches!(r[2], Err(Error::Input(_))));
    }

    #[test]
    fn bad_construction_is_an_input_error() {
        let ok = topology(
            "t".into(),
            vec![0.0; 2],
            vec![0.0; 2],
            vec![0],
            vec![1],
            vec![1.0],
            vec![],
            vec![],
        );
        assert!(ok.is_ok());
        let bad_node = topology(
            "t".into(),
            vec![0.0; 2],
            vec![0.0; 2],
            vec![0],
            vec![5],
            vec![1.0],
            vec![],
            vec![],
        );
        assert!(matches!(bad_node, Err(Error::Input(_))));
        let nan = topology(
            "t".into(),
            vec![f64::NAN, 0.0],
            vec![0.0; 2],
            vec![0],
            vec![1],
            vec![1.0],
            vec![],
            vec![],
        );
        assert!(matches!(nan, Err(Error::Input(_))));
        let topo = Arc::new(ok.unwrap());
        let key = WeightsKey {
            profile: String::new(),
            profile_hash: String::new(),
            time_key: String::new(),
            params_key: String::new(),
        };
        let short = Engine::new(topo.clone(), key.clone(), vec![], vec![], vec![], None);
        assert!(matches!(short, Err(Error::Input(_))));
        let neg = Engine::new(topo.clone(), key.clone(), vec![-1.0], vec![], vec![], None);
        assert!(matches!(neg, Err(Error::Input(_))));
        let tiles = Engine::new(topo, key, vec![1.0], vec![], vec![], Some(vec![0, 0]));
        assert!(matches!(tiles, Err(Error::Input(_))));
    }

    #[test]
    fn path_cost_matches_route_cost_and_rejects_illegal_paths() {
        let e = engine(None);
        let (s, d) = (snap(0, 0.5), snap(1, 0.5));
        let a = e.route(&s, &d).unwrap();
        let c = e.path_cost(&s, &d, &a.edges).unwrap().unwrap();
        assert!((c - a.cost).abs() < 1e-9);
        assert_eq!(e.path_cost(&s, &d, &[0, 2]).unwrap(), None);
        assert!(e.path_cost(&s, &d, &[0, 99]).is_err());
    }

    #[test]
    fn engine_is_send_and_sync() {
        fn assert_both<T: Send + Sync>() {}
        assert_both::<Engine>();
    }
}
