//! The supported consumer interface of this crate (#74), versioned by [`API_VERSION`].
//!
//! Everything else in the crate (`graph`, `overlay`, `search`, `router`, ...) is a prototype
//! surface that may change without notice; code outside this repository should use only this
//! module. Within one `API_VERSION` the names, signatures and documented behaviour below are kept;
//! new items may be added, and the `#[non_exhaustive]` enums may gain variants.
//!
//! The flow is: load a local [`Network`] file (no network access, no downloads), pick one of its
//! weight scenarios, build a [`LocalRouter`], and query it with [`Snap`]s (or with coordinates via
//! [`Network::snap_nearest`]). Answers are exact shortest routes on the engine's turn-aware line
//! graph; optional shortcuts change the work done, never the answer (see `native/README.md`).
//!
//! ```
//! use opennav_shortcuts::api::{Network, LocalRouter, RouterOptions, Shortcuts, parse_snap};
//!
//! let path = concat!(env!("CARGO_MANIFEST_DIR"), "/fixtures/grid3x2.txt");
//! let net = Network::load(path.as_ref())?;
//! let router = LocalRouter::new(&net, "am", RouterOptions::new(Shortcuts::Grid { cols: 2, rows: 1 }))?;
//! let src = parse_snap("0:0.1,1:0.9")?;
//! let dst = parse_snap("6:0.9,7:0.1")?;
//! let r = router.route(&src, &dst)?;
//! assert_eq!(r.edges, vec![1, 8, 4, 6]);
//! println!("{}", r.to_json());
//! # Ok::<(), opennav_shortcuts::api::Error>(())
//! ```

use crate::fixture;
use crate::graph::{Topology, Weights};
use crate::overlay::Overlay;
use crate::partition::Partition;
use crate::router::{Method, Router};
use crate::search::QueryError;
use std::fmt;
use std::path::Path;
use std::sync::Arc;

pub use crate::search::Snap;

/// Version of this module's contract and of the CLI's JSON output (`"api_version"` field).
pub const API_VERSION: u32 = 1;

/// The network file format version this build reads (first line `fixture 1`).
pub const NETWORK_FORMAT_VERSION: u32 = 1;

/// Snap fractions may round a few binary64 steps outside `[0, 1]`; anything further is rejected.
pub const FRACTION_SLACK: f64 = 8.0 * f64::EPSILON;

/// What went wrong, as a stable machine-readable class. See [`ErrorKind::code`].
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum ErrorKind {
    /// Bad command line (CLI only).
    Usage,
    /// The file could not be read.
    Io,
    /// The file was read but is not a valid network file.
    Parse,
    /// Well-formed request with invalid values (edge out of range, bad fraction, bad option).
    InvalidInput,
    /// The named scenario is not in the network.
    UnknownScenario,
    /// Valid inputs, but the destination cannot be reached.
    NoRoute,
    /// A broken invariant inside the search. Please report it.
    Internal,
}

impl ErrorKind {
    /// Stable snake_case identifier, used as `error.code` in JSON.
    pub fn code(self) -> &'static str {
        match self {
            ErrorKind::Usage => "usage",
            ErrorKind::Io => "io",
            ErrorKind::Parse => "parse",
            ErrorKind::InvalidInput => "invalid_input",
            ErrorKind::UnknownScenario => "unknown_scenario",
            ErrorKind::NoRoute => "no_route",
            ErrorKind::Internal => "internal",
        }
    }

    /// Process exit status the CLI uses for this class.
    pub fn exit_code(self) -> u8 {
        match self {
            ErrorKind::Usage => 2,
            ErrorKind::Io | ErrorKind::Parse => 3,
            ErrorKind::InvalidInput | ErrorKind::UnknownScenario => 4,
            ErrorKind::NoRoute => 5,
            ErrorKind::Internal => 70,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Error {
    kind: ErrorKind,
    message: String,
}

impl Error {
    pub fn new(kind: ErrorKind, message: impl Into<String>) -> Error {
        Error {
            kind,
            message: message.into(),
        }
    }
    pub fn kind(&self) -> ErrorKind {
        self.kind
    }
    pub fn message(&self) -> &str {
        &self.message
    }
    /// `{"code": ..., "message": ...}`
    pub fn to_json(&self) -> String {
        let mut o = json::Obj::new();
        o.str("code", self.kind.code());
        o.str("message", &self.message);
        o.finish()
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.kind.code(), self.message)
    }
}

impl std::error::Error for Error {}

impl From<QueryError> for Error {
    fn from(e: QueryError) -> Error {
        match e {
            QueryError::NoRoute => Error::new(ErrorKind::NoRoute, "no route found between origin and destination"),
            QueryError::EmptySnap => Error::new(ErrorKind::InvalidInput, "snap is empty"),
            QueryError::BadInput(s) => Error::new(ErrorKind::InvalidInput, s),
            QueryError::Unpack(s) | QueryError::Inconsistent(s) => Error::new(ErrorKind::Internal, s),
        }
    }
}

pub type Result<T> = std::result::Result<T, Error>;

/// A local road network: the turn-aware line graph plus one or more named weight scenarios
/// (profile x departure-time key x parameters), as written by `native/tools/export_network.py`
/// or `native/tools/export_fixtures.py`. Format: see `native/api.md`.
pub struct Network {
    name: String,
    topo: Arc<Topology>,
    scenarios: Vec<(String, Weights)>,
}

impl Network {
    /// Reads a network file. Never touches the network.
    pub fn load(path: &Path) -> Result<Network> {
        let text =
            std::fs::read_to_string(path).map_err(|e| Error::new(ErrorKind::Io, format!("{}: {e}", path.display())))?;
        Network::parse(&text).map_err(|e| Error::new(e.kind, format!("{}: {}", path.display(), e.message)))
    }

    /// Parses network text. Any `query` lines (regression expectations) are accepted and ignored.
    pub fn parse(text: &str) -> Result<Network> {
        let fx = fixture::parse(text).map_err(|e| Error::new(ErrorKind::Parse, e))?;
        if fx.topo.node_lat.iter().chain(&fx.topo.node_lon).any(|x| !x.is_finite()) {
            return Err(Error::new(ErrorKind::Parse, "node coordinates must be finite"));
        }
        let scenarios = fx.scenarios.into_iter().map(|s| (s.name, s.weights)).collect();
        Ok(Network {
            name: fx.name,
            topo: Arc::new(fx.topo),
            scenarios,
        })
    }

    pub fn name(&self) -> &str {
        &self.name
    }
    pub fn data_version(&self) -> &str {
        &self.topo.data_version
    }
    pub fn n_nodes(&self) -> usize {
        self.topo.n_nodes()
    }
    pub fn n_edges(&self) -> usize {
        self.topo.n_edges()
    }
    /// Allowed turns (line-graph arcs).
    pub fn n_turns(&self) -> usize {
        self.topo.n_arcs()
    }
    /// Scenario names in file order. The first is the default.
    pub fn scenarios(&self) -> Vec<&str> {
        self.scenarios.iter().map(|s| s.0.as_str()).collect()
    }
    /// The key a scenario's weights were computed for: `(profile, profile_hash, time_key, params_key)`.
    pub fn scenario_key(&self, name: &str) -> Option<[&str; 4]> {
        self.scenarios.iter().find(|s| s.0 == name).map(|(_, w)| {
            [
                w.key.profile.as_str(),
                w.key.profile_hash.as_str(),
                w.key.time_key.as_str(),
                w.key.params_key.as_str(),
            ]
        })
    }

    /// Checks that a snap names existing edges with fractions in `[0, 1]` (within
    /// [`FRACTION_SLACK`]). `what` labels the message (e.g. `"origin"`).
    pub fn check_snap(&self, what: &str, s: &Snap) -> Result<()> {
        check_snap(self.n_edges(), what, s)
    }

    /// Snaps a coordinate to the nearest edge, treating each edge as the straight line between
    /// its end nodes (network files carry no shape points), in a local equirectangular plane.
    /// The snap includes the opposite-direction twin of that edge when one exists, so the trip may
    /// leave in either direction. This is **not** the Python engine's snapper (which uses full
    /// geometry and road-class rules); pass explicit snaps for parity with it.
    pub fn snap_nearest(&self, lat: f64, lon: f64) -> Result<Snap> {
        if !(lat.is_finite() && lon.is_finite() && (-90.0..=90.0).contains(&lat) && (-180.0..=180.0).contains(&lon)) {
            return Err(Error::new(
                ErrorKind::InvalidInput,
                format!("bad coordinate {lat},{lon}"),
            ));
        }
        let t = &*self.topo;
        let kx = lat.to_radians().cos();
        let xy = |n: u32| ((t.node_lon[n as usize] - lon) * kx, t.node_lat[n as usize] - lat);
        let mut best: Option<(f64, u32, f64)> = None;
        for e in 0..t.n_edges() as u32 {
            let (a, b) = (xy(t.tail[e as usize]), xy(t.head[e as usize]));
            let (dx, dy) = (b.0 - a.0, b.1 - a.1);
            let l2 = dx * dx + dy * dy;
            let f = if l2 > 0.0 {
                (-(a.0 * dx + a.1 * dy) / l2).clamp(0.0, 1.0)
            } else {
                0.0
            };
            let (px, py) = (a.0 + f * dx, a.1 + f * dy);
            let d2 = px * px + py * py;
            // Strictly smaller wins: ties keep the lowest edge id, so results are deterministic.
            if best.is_none_or(|b| d2 < b.0) {
                best = Some((d2, e, f));
            }
        }
        let (_, e, f) = best.ok_or_else(|| Error::new(ErrorKind::InvalidInput, "network has no edges"))?;
        let mut edges = vec![(e, f)];
        let (u, v) = (t.tail[e as usize], t.head[e as usize]);
        if let Some(r) = (0..t.n_edges() as u32).find(|&r| {
            r != e
                && t.tail[r as usize] == v
                && t.head[r as usize] == u
                && (t.length_m[r as usize] - t.length_m[e as usize]).abs() <= 1e-6 * t.length_m[e as usize].max(1.0)
        }) {
            edges.push((r, 1.0 - f));
        }
        Ok(Snap { edges })
    }
}

/// Whether to precompute shortcuts. Any choice returns the same routes; it only changes the work.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
#[non_exhaustive]
pub enum Shortcuts {
    /// Exact Dijkstra on the whole line graph.
    #[default]
    None,
    /// Tiles from a `cols x rows` grid over the node bounding box.
    Grid { cols: usize, rows: usize },
}

impl Shortcuts {
    /// Parses `none` or `grid:CxR` (e.g. `grid:4x4`).
    pub fn parse(s: &str) -> Result<Shortcuts> {
        if s == "none" {
            return Ok(Shortcuts::None);
        }
        let bad = || {
            Error::new(
                ErrorKind::InvalidInput,
                format!("shortcuts must be `none` or `grid:CxR`, got `{s}`"),
            )
        };
        let (c, r) = s
            .strip_prefix("grid:")
            .and_then(|g| g.split_once('x'))
            .ok_or_else(bad)?;
        let (cols, rows) = (c.parse().map_err(|_| bad())?, r.parse().map_err(|_| bad())?);
        if cols == 0 || rows == 0 || cols > 4096 || rows > 4096 {
            return Err(bad());
        }
        Ok(Shortcuts::Grid { cols, rows })
    }
    pub fn label(&self) -> String {
        match self {
            Shortcuts::None => "none".into(),
            Shortcuts::Grid { cols, rows } => format!("grid:{cols}x{rows}"),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
#[non_exhaustive]
pub struct RouterOptions {
    pub shortcuts: Shortcuts,
}

impl RouterOptions {
    pub fn new(shortcuts: Shortcuts) -> RouterOptions {
        RouterOptions { shortcuts }
    }
}

/// One route. Distance and duration come from the unpacked edge path, never from shortcut sums.
#[derive(Clone, Debug, PartialEq)]
#[non_exhaustive]
pub struct RouteResult {
    /// What the search minimised (seconds, plus routing-only turn penalties).
    pub cost: f64,
    pub distance_m: f64,
    /// Real driving time in seconds, including real turn delays.
    pub duration_s: f64,
    /// Directed edge ids, origin edge first.
    pub edges: Vec<u32>,
    /// Fraction of the first edge where the trip starts, and of the last edge where it ends.
    pub start_frac: f64,
    pub end_frac: f64,
    /// `"exact"` or `"hierarchical"`.
    pub method: &'static str,
    /// Why shortcuts were not used (`no-overlay`, `mismatch:...`, `unpack-failed`); `None` when they were.
    pub fallback: Option<String>,
    pub shortcuts_used: usize,
    /// Search states settled (a work measure, not a stable number across versions).
    pub settled: usize,
}

impl RouteResult {
    /// One JSON object, keys in a fixed order. Numbers use Rust's shortest round-trip form.
    pub fn to_json(&self) -> String {
        let mut o = json::Obj::new();
        o.num("cost", self.cost);
        o.num("distance_m", self.distance_m);
        o.num("duration_s", self.duration_s);
        o.raw("edges", &json::u32s(&self.edges));
        o.num("start_frac", self.start_frac);
        o.num("end_frac", self.end_frac);
        o.str("method", self.method);
        match &self.fallback {
            Some(f) => o.str("fallback", f),
            None => o.raw("fallback", "null"),
        };
        o.int("shortcuts_used", self.shortcuts_used as u64);
        o.int("settled", self.settled as u64);
        o.finish()
    }
}

/// An owned, immutable router for one scenario of one network. `Send + Sync`: share it across
/// threads freely.
pub struct LocalRouter {
    topo: Arc<Topology>,
    weights: Weights,
    overlay: Option<Overlay>,
    scenario: String,
    shortcuts: Shortcuts,
}

impl LocalRouter {
    /// Builds the router; with shortcuts this precomputes every tile's table (and checks it).
    pub fn new(network: &Network, scenario: &str, options: RouterOptions) -> Result<LocalRouter> {
        let weights = network
            .scenarios
            .iter()
            .find(|s| s.0 == scenario)
            .map(|s| s.1.clone())
            .ok_or_else(|| {
                Error::new(
                    ErrorKind::UnknownScenario,
                    format!(
                        "no scenario `{scenario}`; available: {}",
                        network.scenarios().join(", ")
                    ),
                )
            })?;
        let topo = Arc::clone(&network.topo);
        let overlay = match options.shortcuts {
            Shortcuts::None => None,
            Shortcuts::Grid { cols, rows } => {
                let ov = Overlay::build(&topo, &weights, &Partition::grid(&topo, cols, rows));
                ov.check(&topo, &weights)
                    .map_err(|m| Error::new(ErrorKind::Internal, format!("fresh overlay rejected: {m}")))?;
                if !ov.stale_tiles(&topo, &weights).is_empty() {
                    return Err(Error::new(ErrorKind::Internal, "fresh overlay has stale tiles"));
                }
                Some(ov)
            }
        };
        Ok(LocalRouter {
            topo,
            weights,
            overlay,
            scenario: scenario.into(),
            shortcuts: options.shortcuts,
        })
    }

    pub fn scenario(&self) -> &str {
        &self.scenario
    }
    pub fn shortcuts(&self) -> Shortcuts {
        self.shortcuts
    }
    /// Precomputed shortcuts (0 without an overlay).
    pub fn n_shortcuts(&self) -> usize {
        self.overlay.as_ref().map_or(0, Overlay::n_shortcuts)
    }

    pub fn route(&self, src: &Snap, dst: &Snap) -> Result<RouteResult> {
        self.route_with(&self.router(), src, dst)
    }

    /// One result per pair, in order; a failed pair never aborts the others.
    pub fn route_many(&self, pairs: &[(Snap, Snap)]) -> Vec<Result<RouteResult>> {
        let r = self.router();
        pairs.iter().map(|(s, d)| self.route_with(&r, s, d)).collect()
    }

    fn router(&self) -> Router<'_> {
        // The overlay was built from these weights and checked in `new`; both are immutable.
        match &self.overlay {
            Some(ov) => Router::prevalidated(&self.topo, &self.weights, ov),
            None => Router::new(&self.topo, &self.weights, None),
        }
    }

    fn route_with(&self, router: &Router<'_>, src: &Snap, dst: &Snap) -> Result<RouteResult> {
        self.check("origin", src)?;
        self.check("destination", dst)?;
        let a = router.route(src, dst)?;
        let (method, fallback, shortcuts_used) = match a.method {
            Method::Hierarchical { shortcuts_used, .. } => ("hierarchical", None, shortcuts_used),
            Method::Exact(f) => ("exact", Some(f.label()), 0),
        };
        Ok(RouteResult {
            cost: a.route.cost,
            distance_m: a.route.distance_m,
            duration_s: a.route.duration_s,
            edges: a.route.edges,
            start_frac: a.route.start_frac,
            end_frac: a.route.end_frac,
            method,
            fallback,
            shortcuts_used,
            settled: a.stats.settled,
        })
    }

    fn check(&self, what: &str, s: &Snap) -> Result<()> {
        check_snap(self.topo.n_edges(), what, s)
    }
}

fn check_snap(n: usize, what: &str, s: &Snap) -> Result<()> {
    if s.edges.is_empty() {
        return Err(Error::new(ErrorKind::InvalidInput, format!("{what} snap is empty")));
    }
    for &(e, f) in &s.edges {
        if e as usize >= n {
            return Err(Error::new(
                ErrorKind::InvalidInput,
                format!("{what} edge {e} out of range (network has {n} edges)"),
            ));
        }
        if !(f.is_finite() && (-FRACTION_SLACK..=1.0 + FRACTION_SLACK).contains(&f)) {
            return Err(Error::new(
                ErrorKind::InvalidInput,
                format!("{what} fraction {f} on edge {e} is outside [0, 1]"),
            ));
        }
    }
    Ok(())
}

/// Parses `EDGE:FRACTION[,EDGE:FRACTION...]`, e.g. `4:0.5,5:0.5` (an edge and its reverse twin).
pub fn parse_snap(s: &str) -> Result<Snap> {
    let bad = |why: &str| Error::new(ErrorKind::InvalidInput, format!("bad snap `{s}`: {why}"));
    let mut edges = Vec::new();
    for part in s.split(',') {
        let (e, f) = part.split_once(':').ok_or_else(|| bad("expected EDGE:FRACTION"))?;
        let e: u32 = e
            .trim()
            .parse()
            .map_err(|_| bad("edge must be a non-negative integer"))?;
        let f: f64 = f.trim().parse().map_err(|_| bad("fraction must be a number"))?;
        edges.push((e, f));
    }
    Ok(Snap { edges })
}

/// Minimal, dependency-free JSON writing for the types above and the CLI.
pub mod json {
    use std::fmt::Write;

    /// A JSON string literal, with quotes.
    pub fn string(s: &str) -> String {
        let mut o = String::with_capacity(s.len() + 2);
        o.push('"');
        for c in s.chars() {
            match c {
                '"' => o.push_str("\\\""),
                '\\' => o.push_str("\\\\"),
                '\n' => o.push_str("\\n"),
                '\r' => o.push_str("\\r"),
                '\t' => o.push_str("\\t"),
                c if (c as u32) < 0x20 => {
                    let _ = write!(o, "\\u{:04x}", c as u32);
                }
                c => o.push(c),
            }
        }
        o.push('"');
        o
    }

    /// A finite number in shortest round-trip form; `null` otherwise (JSON has no inf/NaN).
    pub fn number(x: f64) -> String {
        if x.is_finite() {
            format!("{x:?}")
        } else {
            "null".into()
        }
    }

    pub fn u32s(v: &[u32]) -> String {
        let items: Vec<String> = v.iter().map(|x| x.to_string()).collect();
        format!("[{}]", items.join(","))
    }

    pub fn strings<S: AsRef<str>>(v: &[S]) -> String {
        let items: Vec<String> = v.iter().map(|x| string(x.as_ref())).collect();
        format!("[{}]", items.join(","))
    }

    /// Builds one object; keys keep insertion order.
    #[derive(Default)]
    pub struct Obj(String);

    impl Obj {
        pub fn new() -> Obj {
            Obj(String::from("{"))
        }
        pub fn raw(&mut self, k: &str, v: &str) -> &mut Obj {
            if self.0.len() > 1 {
                self.0.push(',');
            }
            self.0.push_str(&string(k));
            self.0.push(':');
            self.0.push_str(v);
            self
        }
        pub fn str(&mut self, k: &str, v: &str) -> &mut Obj {
            self.raw(k, &string(v))
        }
        pub fn num(&mut self, k: &str, v: f64) -> &mut Obj {
            self.raw(k, &number(v))
        }
        pub fn int(&mut self, k: &str, v: u64) -> &mut Obj {
            self.raw(k, &v.to_string())
        }
        pub fn bool(&mut self, k: &str, v: bool) -> &mut Obj {
            self.raw(k, if v { "true" } else { "false" })
        }
        pub fn finish(&mut self) -> String {
            let mut s = std::mem::take(&mut self.0);
            if s.is_empty() {
                s.push('{');
            }
            s.push('}');
            s
        }
    }
}
