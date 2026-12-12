//! Hand-computed cases on tiny graphs built in code (no fixtures): the arithmetic of partial
//! traversals, the weight clamp, blocked turns and the fail-closed key checks, each small enough
//! to verify by hand.

use opennav_shortcuts::graph::{Mismatch, MIN_ARC_S};
use opennav_shortcuts::partition::Partition;
use opennav_shortcuts::{Fallback, Method, Overlay, QueryError, Router, Snap, Topology, Weights, WeightsKey};

fn key(time: &str) -> WeightsKey {
    WeightsKey {
        profile: "car@1".into(),
        profile_hash: "p".into(),
        time_key: time.into(),
        params_key: "k".into(),
    }
}

/// A one-way road of `n` edges, e_i: node i -> node i+1, each 100 m, turn arcs e_i -> e_{i+1}.
fn chain(n: usize) -> Topology {
    let arcs_in: Vec<u32> = (0..n as u32 - 1).collect();
    let arcs_out: Vec<u32> = (1..n as u32).collect();
    Topology::new(
        "chain-s1".into(),
        vec![0.0; n + 1],
        (0..=n).map(|i| i as f64).collect(),
        (0..n as u32).collect(),
        (1..=n as u32).collect(),
        vec![100.0; n],
        arcs_in,
        arcs_out,
    )
    .unwrap()
}

fn weights(topo: &Topology, time: &str, edge_time: f64, turn: f64) -> Weights {
    let n = topo.n_edges();
    // routing cost of a turn = turn seconds + time of the edge entered
    let arc_cost = vec![turn + edge_time; topo.n_arcs()];
    Weights::new(topo, key(time), vec![edge_time; n], arc_cost, vec![turn; topo.n_arcs()]).unwrap()
}

fn snap(e: u32, f: f64) -> Snap {
    Snap { edges: vec![(e, f)] }
}

fn close(a: f64, b: f64) -> bool {
    (a - b).abs() < 1e-9
}

#[test]
fn partial_first_and_last_edges_by_hand() {
    // 5 edges x 100 m x 10 s, turn 2 s. Start 40 % into e0, end 25 % into e4.
    let topo = chain(5);
    let w = weights(&topo, "t", 10.0, 2.0);
    for part in [
        Partition::single(&topo),
        Partition::per_edge(&topo),
        Partition::grid(&topo, 3, 1),
    ] {
        let ov = Overlay::build(&topo, &w, &part);
        let r = Router::new(&topo, &w, Some(&ov));
        let a = r.route(&snap(0, 0.4), &snap(4, 0.25)).unwrap();
        assert_eq!(a.route.edges, vec![0, 1, 2, 3, 4], "{}", part.label);
        // distance: 0.6 of e0 + e1..e3 whole + 0.25 of e4
        assert!(close(a.route.distance_m, 60.0 + 300.0 + 25.0), "{}", part.label);
        // ETA: 0.6*10 + 3*10 + 0.25*10 + 4 turns x 2 s
        assert!(close(a.route.duration_s, 6.0 + 30.0 + 2.5 + 8.0), "{}", part.label);
        assert!(matches!(a.method, Method::Hierarchical { .. }));
    }
}

#[test]
fn single_edge_trip_uses_the_direct_arc_and_counts_only_the_driven_part() {
    let topo = chain(3);
    let w = weights(&topo, "t", 10.0, 2.0);
    let ov = Overlay::build(&topo, &w, &Partition::per_edge(&topo));
    let r = Router::new(&topo, &w, Some(&ov));
    let a = r.route(&snap(1, 0.2), &snap(1, 0.7)).unwrap();
    assert_eq!(a.route.edges, vec![1]);
    assert!(close(a.route.distance_m, 50.0) && close(a.route.duration_s, 5.0));
    // destination behind the origin on a one-way edge, and nothing loops back: no route
    assert_eq!(r.route(&snap(1, 0.7), &snap(1, 0.2)).unwrap_err(), QueryError::NoRoute);
}

#[test]
fn weights_are_clamped_like_the_oracle() {
    // Zero-second edges and zero-cost turns: scipy would see "no arc", the engine clamps to 1e-6
    // per arc (start copy, each turn, final hop is offset-sized and unaffected).
    let topo = chain(3);
    let w = Weights::new(&topo, key("t"), vec![0.0; 3], vec![0.0; 2], vec![0.0; 2]).unwrap();
    assert_eq!(w.arc_cost, vec![MIN_ARC_S; 2]);
    let ov = Overlay::build(&topo, &w, &Partition::per_edge(&topo));
    let a = Router::new(&topo, &w, Some(&ov))
        .route(&snap(0, 0.0), &snap(2, 1.0))
        .unwrap();
    assert!((a.route.cost - 3.0 * MIN_ARC_S).abs() < 1e-12, "cost {}", a.route.cost);
}

#[test]
fn blocked_turn_is_never_used_even_inside_a_shortcut() {
    // Diamond: e0 -> {e1, e2} -> e3. e1 is cheap but its exit turn (e1 -> e3) is blocked.
    let topo = Topology::new(
        "diamond-s1".into(),
        vec![0.0; 4],
        vec![0.0, 1.0, 2.0, 3.0],
        vec![0, 1, 1, 2],
        vec![1, 2, 2, 3],
        vec![100.0; 4],
        vec![0, 0, 1, 2],
        vec![1, 2, 3, 3],
    )
    .unwrap();
    // NB: e1 and e2 are parallel (both node 1 -> 2); e0 is node 0 -> 1; e3 is node 2 -> 3.
    let mut w = Weights::new(
        &topo,
        key("t"),
        vec![10.0, 10.0, 30.0, 10.0],
        vec![10.0, 30.0, 10.0, 10.0],
        vec![0.0; 4],
    )
    .unwrap();
    // arcs in order: (0,1) 10, (0,2) 30, (1,3) 10, (2,3) 10; block the cheap way out of e1
    w.arc_cost[2] = f64::INFINITY;
    for part in [
        Partition::single(&topo),
        Partition::per_edge(&topo),
        Partition::scatter_edges(&topo, 2, 1),
    ] {
        let ov = Overlay::build(&topo, &w, &part);
        let a = Router::new(&topo, &w, Some(&ov))
            .route(&snap(0, 0.0), &snap(3, 1.0))
            .unwrap();
        assert_eq!(a.route.edges, vec![0, 2, 3], "{}", part.label);
    }
}

#[test]
fn overlay_fails_closed_on_every_key_field() {
    let topo = chain(4);
    let w = weights(&topo, "wd2-m495", 10.0, 2.0);
    let ov = Overlay::build(&topo, &w, &Partition::grid(&topo, 2, 1));
    assert_eq!(ov.check(&topo, &w), Ok(()));
    type Edit = Box<dyn Fn(&mut WeightsKey)>;
    let cases: [(&str, Edit, Mismatch); 4] = [
        ("profile", Box::new(|k| k.profile = "hgv@1".into()), Mismatch::Profile),
        (
            "profile content",
            Box::new(|k| k.profile_hash = "q".into()),
            Mismatch::Profile,
        ),
        ("time", Box::new(|k| k.time_key = "wd6-m180".into()), Mismatch::TimeKey),
        ("params", Box::new(|k| k.params_key = "k2".into()), Mismatch::Params),
    ];
    for (what, mutate, want) in cases {
        let mut other = w.clone();
        mutate(&mut other.key);
        assert_eq!(ov.check(&topo, &other), Err(want), "{what}");
        let r = Router::new(&topo, &other, Some(&ov));
        let a = r.route(&snap(0, 0.5), &snap(3, 0.5)).unwrap();
        assert_eq!(a.method, Method::Exact(Fallback::Invalid(want)), "{what}");
    }
    // another data release / other topology
    let mut bigger = chain(5);
    let w5 = weights(&bigger, "wd2-m495", 10.0, 2.0);
    assert_eq!(ov.check(&bigger, &w5), Err(Mismatch::Topology));
    bigger.data_version = "chain-s2".into();
    assert_eq!(ov.check(&bigger, &w5), Err(Mismatch::DataVersion));
    // no overlay at all
    let a = Router::new(&topo, &w, None)
        .route(&snap(0, 0.5), &snap(3, 0.5))
        .unwrap();
    assert_eq!(a.method, Method::Exact(Fallback::NoOverlay));
}

#[test]
fn rebuilding_is_deterministic() {
    let topo = chain(6);
    let w = weights(&topo, "t", 10.0, 2.0);
    let part = Partition::scatter_edges(&topo, 3, 9);
    let (a, b) = (Overlay::build(&topo, &w, &part), Overlay::build(&topo, &w, &part));
    assert_eq!(a.tiles.len(), b.tiles.len());
    for (x, y) in a.tiles.iter().zip(&b.tiles) {
        assert_eq!((x.hash, &x.entries, &x.exits), (y.hash, &y.entries, &y.exits));
        assert_eq!(
            x.cost.iter().map(|c| c.to_bits()).collect::<Vec<_>>(),
            y.cost.iter().map(|c| c.to_bits()).collect::<Vec<_>>()
        );
    }
}

/// Three tiles of two edges along a chain: the middle tile has entry e2 and exit e3, so a trip
/// from e0 to e5 crosses it through exactly one shortcut.
fn three_tiles(topo: &Topology) -> Partition {
    let _ = topo;
    Partition {
        label: "thirds".into(),
        tile_of_edge: vec![0, 0, 1, 1, 2, 2],
        n_tiles: 3,
    }
}

#[test]
fn a_shortcut_is_really_used_and_unpacked() {
    let topo = chain(6);
    let w = weights(&topo, "t", 10.0, 2.0);
    let ov = Overlay::build(&topo, &w, &three_tiles(&topo));
    assert_eq!(ov.tiles[1].entries, vec![2]);
    assert_eq!(ov.tiles[1].exits, vec![3]);
    let a = Router::new(&topo, &w, Some(&ov))
        .route(&snap(0, 0.0), &snap(5, 1.0))
        .unwrap();
    assert_eq!(a.route.edges, vec![0, 1, 2, 3, 4, 5]);
    assert_eq!(
        a.method,
        Method::Hierarchical {
            local_tiles: 2,
            stale_tiles: 0,
            shortcuts_used: 1
        }
    );
}

#[test]
fn a_corrupted_table_is_caught_when_unpacked_and_the_answer_stays_exact() {
    // The hash still matches (the table, not the inputs, was damaged), so only the unpack check
    // stands between a bad number and a wrong route.
    let topo = chain(6);
    let w = weights(&topo, "t", 10.0, 2.0);
    let mut ov = Overlay::build(&topo, &w, &three_tiles(&topo));
    ov.tiles[1].cost[0] -= 5.0; // pretend the shortcut e2 ~> e3 is cheaper than it is
    let r = Router::new(&topo, &w, Some(&ov));
    assert!(
        r.rejected().is_none() && r.stale_tile_count() == 0,
        "the damage is invisible to the key and hashes"
    );
    let a = r.route(&snap(0, 0.0), &snap(5, 1.0)).unwrap();
    assert_eq!(a.method, Method::Exact(Fallback::Unpack));
    assert_eq!(a.route.edges, vec![0, 1, 2, 3, 4, 5]);
    let exact = r.exact(&snap(0, 0.0), &snap(5, 1.0)).unwrap();
    assert_eq!(a.route.cost.to_bits(), exact.cost.to_bits());
}

#[test]
fn changing_a_turn_into_a_tile_makes_that_tile_stale() {
    // Blocking e1 -> e2 changes which edges of tile 1 are entry portals, so tile 1's shortcuts no
    // longer describe the graph even though none of tile 1's own numbers moved.
    let topo = chain(6);
    let w = weights(&topo, "t", 10.0, 2.0);
    let ov = Overlay::build(&topo, &w, &three_tiles(&topo));
    assert!(ov.stale_tiles(&topo, &w).is_empty());
    let mut w2 = w.clone();
    let a = topo.arc_between(1, 2).unwrap();
    w2.arc_cost[a] = f64::INFINITY;
    let stale = ov.stale_tiles(&topo, &w2);
    assert!(stale.contains(&1), "tile 1 not stale: {stale:?}");
    assert!(
        stale.contains(&0),
        "tile 0 (owner of the changed turn) not stale: {stale:?}"
    );
    assert!(!stale.contains(&2), "tile 2 was not affected: {stale:?}");
    // and the router, told the key still matches, searches the stale tiles locally and says so
    let r = Router::new(&topo, &w2, Some(&ov));
    assert_eq!(r.stale_tile_count(), 2);
    assert_eq!(r.route(&snap(0, 0.0), &snap(5, 1.0)).unwrap_err(), QueryError::NoRoute);
}
