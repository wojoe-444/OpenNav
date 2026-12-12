//! Parity harness: hierarchical and exact answers against the Python oracle's fixtures.
//!
//! For every fixture, partition, scenario and query it checks
//!
//! 1. the exact search reproduces the oracle (cost, edge path, distance, ETA),
//! 2. the hierarchical search reproduces the oracle and really used the overlay,
//!
//! and then the negative / invalidation checks:
//!
//! 3. an overlay built for scenario A, asked to serve scenario B (other profile, time key or
//!    params), is rejected (`Overlay::check` fails closed) and the router falls back to exact
//!    search that matches B's oracle answers,
//! 4. a key that matches while one tile's data silently changed marks only that tile stale; the
//!    answer still equals the exact search on the changed data,
//! 5. blocked arcs (a profile that forbids turns): no route ever uses one, and hierarchical =
//!    exact.
//!
//! Equal costs make shortest paths non-unique, and the Python engine breaks ties by scipy's heap
//! order. A path that differs from the oracle's is accepted only as a counted **tie**: both paths
//! must be legal and cost the same under the fixture's weights. Ties are reported, never hidden.

use crate::fixture::{Case, Expect, Fixture, Scenario};
use crate::graph::{Topology, Weights};
use crate::overlay::Overlay;
use crate::partition::standard_partitions;
use crate::router::{Fallback, Method, Router};
use crate::search::{path_cost, QueryError, Route, Snap};
use std::collections::BTreeMap;

#[derive(Default, Debug)]
pub struct Report {
    pub fixture: String,
    pub partitions: usize,
    /// Answers compared with the Python oracle (exact, hierarchical and fallback answers).
    pub oracle_checks: usize,
    /// Answers compared with the exact search on modified data (tampered tiles, blocked turns).
    pub pair_checks: usize,
    /// Of both kinds: identical edge path (and so identical distance and ETA within 1e-9).
    pub identical: usize,
    /// Different path, same optimal cost under the fixture weights (counted, accepted).
    pub ties: usize,
    /// "No route" answers that agreed.
    pub no_route: usize,
    pub hierarchical: usize,
    pub shortcuts_unpacked: usize,
    pub defensive_expansions: usize,
    /// Rejections by reason, for the invalidation checks.
    pub fallbacks: BTreeMap<String, usize>,
    pub negative_checks: usize,
    pub failures: Vec<String>,
}

impl Report {
    pub fn ok(&self) -> bool {
        self.failures.is_empty()
    }
    fn fail(&mut self, msg: String) {
        if self.failures.len() < 50 {
            self.failures.push(msg);
        }
    }
}

fn close(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-9 * a.abs().max(b.abs()).max(1.0)
}

enum Verdict {
    Identical,
    Tie,
    NoRoute,
    Mismatch(String),
}

fn judge_oracle(topo: &Topology, w: &Weights, case: &Case, got: &Result<Route, QueryError>) -> Verdict {
    match (&case.expect, got) {
        (Expect::NoRoute, Err(QueryError::NoRoute)) => Verdict::NoRoute,
        (Expect::NoRoute, other) => Verdict::Mismatch(format!("oracle: no route, got {}", describe(other))),
        (Expect::Ok { .. }, Err(e)) => Verdict::Mismatch(format!("oracle found a route, got error: {e}")),
        (
            Expect::Ok {
                cost,
                distance_m,
                duration_s,
                edges,
            },
            Ok(r),
        ) => {
            if !close(*cost, r.cost) {
                return Verdict::Mismatch(format!("cost {} != oracle {}", r.cost, cost));
            }
            if &r.edges == edges {
                if close(*distance_m, r.distance_m) && close(*duration_s, r.duration_s) {
                    Verdict::Identical
                } else {
                    Verdict::Mismatch(format!(
                        "same path, distance/ETA ({}, {}) != oracle ({distance_m}, {duration_s})",
                        r.distance_m, r.duration_s
                    ))
                }
            } else {
                tie_or_mismatch(topo, w, &case.src, &case.dst, edges, r)
            }
        }
    }
}

fn describe(r: &Result<Route, QueryError>) -> String {
    match r {
        Ok(r) => format!("route cost {}", r.cost),
        Err(e) => format!("error {e}"),
    }
}

/// Both paths must be legal and cost the optimum; then the difference is a tie, not a bug.
fn tie_or_mismatch(topo: &Topology, w: &Weights, src: &Snap, dst: &Snap, other: &[u32], got: &Route) -> Verdict {
    let mine = path_cost(topo, w, src, dst, &got.edges);
    let theirs = path_cost(topo, w, src, dst, other);
    match (mine, theirs) {
        (Some(a), Some(b)) if close(a, got.cost) && close(b, got.cost) => Verdict::Tie,
        _ => Verdict::Mismatch(format!(
            "different path {:?} vs {:?}; recost mine {:?} theirs {:?} vs cost {}",
            got.edges, other, mine, theirs, got.cost
        )),
    }
}

fn judge_pair(
    topo: &Topology,
    w: &Weights,
    src: &Snap,
    dst: &Snap,
    a: &Result<Route, QueryError>,
    b: &Result<Route, QueryError>,
) -> Verdict {
    match (a, b) {
        (Err(QueryError::NoRoute), Err(QueryError::NoRoute)) => Verdict::NoRoute,
        (Ok(x), Ok(y)) => {
            if !close(x.cost, y.cost) {
                Verdict::Mismatch(format!("cost {} vs {}", x.cost, y.cost))
            } else if x.edges == y.edges {
                if close(x.distance_m, y.distance_m) && close(x.duration_s, y.duration_s) {
                    Verdict::Identical
                } else {
                    Verdict::Mismatch("same path, different distance/ETA".into())
                }
            } else {
                tie_or_mismatch(topo, w, src, dst, &y.edges, x)
            }
        }
        _ => Verdict::Mismatch(format!("{} vs {}", describe(a), describe(b))),
    }
}

fn record(rep: &mut Report, ctx: &str, v: Verdict) {
    match v {
        Verdict::Identical => rep.identical += 1,
        Verdict::Tie => rep.ties += 1,
        Verdict::NoRoute => rep.no_route += 1,
        Verdict::Mismatch(m) => rep.fail(format!("{ctx}: {m}")),
    }
}

pub fn run_fixture(fx: &Fixture) -> Report {
    let mut rep = Report {
        fixture: fx.name.clone(),
        ..Default::default()
    };
    let topo = &fx.topo;
    for part in standard_partitions(topo) {
        rep.partitions += 1;
        let overlays: Vec<Overlay> = fx
            .scenarios
            .iter()
            .map(|s| Overlay::build(topo, &s.weights, &part))
            .collect();
        for (si, s) in fx.scenarios.iter().enumerate() {
            positive(&mut rep, topo, s, &overlays[si], &part.label);
        }
        for (a, sa) in fx.scenarios.iter().enumerate() {
            for (b, sb) in fx.scenarios.iter().enumerate() {
                if a != b {
                    cross_scenario(&mut rep, topo, sa, sb, &overlays[a], &part.label);
                }
            }
        }
        key_only_mismatch(&mut rep, topo, &fx.scenarios[0], &overlays[0], &part.label);
        tampered_tiles(&mut rep, topo, &fx.scenarios[0], &overlays[0], &part.label);
        blocked_arcs(&mut rep, topo, &fx.scenarios[0], &part);
    }
    rep
}

fn positive(rep: &mut Report, topo: &Topology, s: &Scenario, ov: &Overlay, part: &str) {
    if let Err(m) = ov.check(topo, &s.weights) {
        rep.fail(format!("[{part}/{}] fresh overlay rejected: {m}", s.name));
    }
    let stale = ov.stale_tiles(topo, &s.weights);
    if !stale.is_empty() {
        rep.fail(format!("[{part}/{}] fresh overlay has stale tiles {stale:?}", s.name));
    }
    let router = Router::new(topo, &s.weights, Some(ov));
    for case in &s.cases {
        let ctx = format!("[{part}/{}/{}]", s.name, case.label);
        let exact = router.exact(&case.src, &case.dst);
        rep.oracle_checks += 1;
        record(
            rep,
            &format!("{ctx} exact"),
            judge_oracle(topo, &s.weights, case, &exact),
        );
        let ans = router.route(&case.src, &case.dst);
        rep.oracle_checks += 1;
        let route = ans.as_ref().map(|a| a.route.clone()).map_err(|e| e.clone());
        record(
            rep,
            &format!("{ctx} hierarchical"),
            judge_oracle(topo, &s.weights, case, &route),
        );
        if let Ok(a) = &ans {
            match a.method {
                Method::Hierarchical { shortcuts_used, .. } => {
                    rep.hierarchical += 1;
                    rep.shortcuts_unpacked += shortcuts_used;
                }
                Method::Exact(f) => rep.fail(format!("{ctx}: fresh overlay fell back ({})", f.label())),
            }
            rep.defensive_expansions += a.stats.defensive;
        }
    }
}

/// Overlay of scenario `a` used for scenario `b`: must be rejected and the fallback must match b's oracle.
fn cross_scenario(rep: &mut Report, topo: &Topology, a: &Scenario, b: &Scenario, ov: &Overlay, part: &str) {
    let want = a.weights.key.first_difference(&b.weights.key);
    let got = ov.check(topo, &b.weights);
    rep.negative_checks += 1;
    match (want, got) {
        (Some(w), Err(g)) if w == g => {}
        (None, Ok(())) => {} // identical key: sharing is legitimate (cannot happen for distinct scenarios here)
        (w, g) => rep.fail(format!(
            "[{part}] overlay({}) vs weights({}): expected {w:?}, check gave {g:?}",
            a.name, b.name
        )),
    }
    let router = Router::new(topo, &b.weights, Some(ov));
    for case in &b.cases {
        let ctx = format!("[{part}] overlay({}) serving {}/{}", a.name, b.name, case.label);
        match router.route(&case.src, &case.dst) {
            Ok(ans) => {
                *rep.fallbacks.entry(fallback_name(&ans.method)).or_default() += 1;
                if want.is_some() && ans.method != Method::Exact(Fallback::Invalid(want.unwrap())) {
                    rep.fail(format!("{ctx}: used {:?} despite stale key", ans.method));
                }
                rep.oracle_checks += 1;
                record(rep, &ctx, judge_oracle(topo, &b.weights, case, &Ok(ans.route)));
            }
            Err(e) => {
                rep.oracle_checks += 1;
                record(rep, &ctx, judge_oracle(topo, &b.weights, case, &Err(e)));
            }
        }
    }
}

fn fallback_name(m: &Method) -> String {
    match m {
        Method::Exact(f) => f.label(),
        Method::Hierarchical { .. } => "hierarchical".into(),
    }
}

/// Same profile and time key, different params key: still rejected (and nothing else differs).
fn key_only_mismatch(rep: &mut Report, topo: &Topology, s: &Scenario, ov: &Overlay, part: &str) {
    for (field, mutate) in [
        (
            "params",
            (|k: &mut crate::graph::WeightsKey| k.params_key.push('x')) as fn(&mut crate::graph::WeightsKey),
        ),
        ("time", |k| k.time_key.push('x')),
        ("profile-hash", |k| k.profile_hash.push('x')),
        ("profile", |k| k.profile.push('x')),
    ] {
        let mut w = s.weights.clone();
        mutate(&mut w.key);
        rep.negative_checks += 1;
        let router = Router::new(topo, &w, Some(ov));
        if router.rejected().is_none() {
            rep.fail(format!("[{part}] changing only the {field} key was not rejected"));
            continue;
        }
        for case in &s.cases {
            match router.route(&case.src, &case.dst) {
                Ok(a) if matches!(a.method, Method::Exact(_)) => {
                    *rep.fallbacks.entry(fallback_name(&a.method)).or_default() += 1;
                    rep.oracle_checks += 1;
                    record(
                        rep,
                        &format!("[{part}] {field}-key fallback {}", case.label),
                        judge_oracle(topo, &w, case, &Ok(a.route)),
                    );
                }
                Ok(a) => rep.fail(format!("[{part}] {field}-key mismatch but {:?} was used", a.method)),
                Err(e) => {
                    rep.oracle_checks += 1;
                    record(
                        rep,
                        &format!("[{part}] {field}-key fallback {}", case.label),
                        judge_oracle(topo, &w, case, &Err(e)),
                    );
                }
            }
        }
    }
}

/// The key still matches but a tile's numbers changed (a data patch nobody re-keyed): the hash
/// catches it, only the affected tiles stop using shortcuts, and the answer equals exact search.
fn tampered_tiles(rep: &mut Report, topo: &Topology, s: &Scenario, ov: &Overlay, part: &str) {
    let ne = topo.n_edges();
    if ne == 0 {
        return;
    }
    for e in [ne / 4, ne / 2, (3 * ne) / 4]
        .iter()
        .copied()
        .collect::<std::collections::BTreeSet<_>>()
    {
        let mut w = s.weights.clone();
        let old = w.edge_time[e];
        w.edge_time[e] = old * 1.5 + 1.0;
        for a in 0..topo.n_arcs() {
            if topo.arc_out[a] as usize == e {
                w.arc_cost[a] += w.edge_time[e] - old;
            }
        }
        let router = Router::new(topo, &w, Some(ov));
        rep.negative_checks += 1;
        if router.rejected().is_some() || router.stale_tile_count() == 0 {
            rep.fail(format!("[{part}] tampering with edge {e} was not detected"));
            continue;
        }
        let tile = ov.tile_of(e as u32) as usize;
        if ov.stale_tiles(topo, &w).binary_search(&(tile as u32)).is_err() {
            rep.fail(format!("[{part}] tile {tile} of tampered edge {e} not marked stale"));
        }
        for case in &s.cases {
            let ctx = format!("[{part}] tampered edge {e} {}", case.label);
            let exact = router.exact(&case.src, &case.dst);
            match router.route(&case.src, &case.dst) {
                Ok(a) => {
                    rep.defensive_expansions += a.stats.defensive;
                    // Stale tiles must be searched locally up front. Falling back after an unpack
                    // mismatch would still be exact, but it means staleness went undetected.
                    match a.method {
                        Method::Hierarchical { stale_tiles, .. } if stale_tiles >= 1 => {}
                        ref m => rep.fail(format!("{ctx}: expected hierarchical with stale tiles, got {m:?}")),
                    }
                    rep.pair_checks += 1;
                    record(
                        rep,
                        &ctx,
                        judge_pair(topo, &w, &case.src, &case.dst, &Ok(a.route), &exact),
                    );
                }
                Err(err) => {
                    rep.pair_checks += 1;
                    record(rep, &ctx, judge_pair(topo, &w, &case.src, &case.dst, &Err(err), &exact));
                }
            }
        }
    }
}

/// A profile that forbids some turns: arcs with an infinite cost. Hierarchical must equal exact,
/// and no returned path may use a blocked turn.
fn blocked_arcs(rep: &mut Report, topo: &Topology, s: &Scenario, part: &crate::partition::Partition) {
    let mut w = s.weights.clone();
    w.key.profile = "car-blocked@1".into();
    w.key.profile_hash = "blocked".into();
    for a in (0..topo.n_arcs()).filter(|a| a % 5 == 2) {
        w.arc_cost[a] = f64::INFINITY;
    }
    let ov = Overlay::build(topo, &w, part);
    let router = Router::new(topo, &w, Some(&ov));
    for case in &s.cases {
        let ctx = format!("[{}] blocked {}", part.label, case.label);
        let exact = router.exact(&case.src, &case.dst);
        let got = router.route(&case.src, &case.dst);
        rep.negative_checks += 1;
        rep.pair_checks += 1;
        match got {
            Ok(a) => {
                if !matches!(a.method, Method::Hierarchical { .. }) {
                    rep.fail(format!("{ctx}: fresh blocked overlay fell back"));
                }
                if path_cost(topo, &w, &case.src, &case.dst, &a.route.edges).is_none() {
                    rep.fail(format!("{ctx}: path uses a blocked or missing turn"));
                }
                record(
                    rep,
                    &ctx,
                    judge_pair(topo, &w, &case.src, &case.dst, &Ok(a.route), &exact),
                );
            }
            Err(e) => record(rep, &ctx, judge_pair(topo, &w, &case.src, &case.dst, &Err(e), &exact)),
        }
    }
}

impl std::fmt::Display for Report {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        writeln!(
            f,
            "{:<9} partitions {}  vs oracle {}  vs exact-on-modified {}  (identical {}, ties {}, no-route {})  hierarchical {}  shortcuts unpacked {}  negative checks {}  defensive {}  {}",
            self.fixture,
            self.partitions,
            self.oracle_checks,
            self.pair_checks,
            self.identical,
            self.ties,
            self.no_route,
            self.hierarchical,
            self.shortcuts_unpacked,
            self.negative_checks,
            self.defensive_expansions,
            if self.ok() { "PASS" } else { "FAIL" }
        )?;
        for (k, v) in &self.fallbacks {
            writeln!(f, "            fallback {k}: {v} queries")?;
        }
        for m in &self.failures {
            writeln!(f, "            FAILURE {m}")?;
        }
        Ok(())
    }
}
