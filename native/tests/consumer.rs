//! The stable interface (#74) as an outside crate sees it: only `opennav_shortcuts::api` is used
//! to route; the fixture reader supplies the Python oracle's expected answers.

mod support;

use opennav_shortcuts::api::{
    parse_snap, ErrorKind, LocalRouter, Network, RouterOptions, Shortcuts, Snap, API_VERSION,
};
use opennav_shortcuts::fixture::{self, Expect};
use std::path::{Path, PathBuf};

fn fixture_path(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("fixtures")
        .join(format!("{name}.txt"))
}

const ALL: [&str; 5] = ["chain", "grid3x2", "grid8x6", "loop", "oneway"];

fn close(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-9 * a.abs().max(b.abs()).max(1.0)
}

#[test]
fn api_version_is_one() {
    assert_eq!(API_VERSION, 1);
}

#[test]
fn routes_match_the_python_oracle_through_the_stable_api() {
    let options = [
        Shortcuts::None,
        Shortcuts::Grid { cols: 1, rows: 1 },
        Shortcuts::Grid { cols: 2, rows: 2 },
        Shortcuts::Grid { cols: 4, rows: 3 },
    ];
    let (mut checked, mut identical, mut ties, mut no_route, mut hier) = (0, 0, 0, 0, 0);
    for name in ALL {
        let path = fixture_path(name);
        let net = Network::load(&path).unwrap();
        let fx = fixture::load(&path).unwrap();
        assert_eq!(net.scenarios().len(), fx.scenarios.len());
        for sc in &fx.scenarios {
            for &sh in &options {
                let router = LocalRouter::new(&net, &sc.name, RouterOptions::new(sh)).unwrap();
                let pairs: Vec<(Snap, Snap)> = sc.cases.iter().map(|c| (c.src.clone(), c.dst.clone())).collect();
                let batch = router.route_many(&pairs);
                for (case, got) in sc.cases.iter().zip(batch) {
                    let single = router.route(&case.src, &case.dst);
                    assert_eq!(
                        single, got,
                        "{name}/{}/{}: batch and single differ",
                        sc.name, case.label
                    );
                    checked += 1;
                    match (&case.expect, got) {
                        (Expect::NoRoute, Err(e)) => {
                            assert_eq!(e.kind(), ErrorKind::NoRoute);
                            no_route += 1;
                        }
                        (
                            Expect::Ok {
                                cost,
                                distance_m,
                                duration_s,
                                edges,
                            },
                            Ok(r),
                        ) => {
                            let ctx = format!("{name}/{}/{}/{}", sc.name, case.label, sh.label());
                            assert!(close(r.cost, *cost), "{ctx}: cost {} vs {}", r.cost, cost);
                            if &r.edges == edges {
                                identical += 1;
                                assert!(close(r.distance_m, *distance_m), "{ctx}: distance");
                                assert!(close(r.duration_s, *duration_s), "{ctx}: duration");
                            } else {
                                ties += 1; // equal cost (asserted above), different legal path
                            }
                            if r.method == "hierarchical" {
                                hier += 1;
                                assert!(r.fallback.is_none());
                            } else {
                                assert_eq!(r.fallback.as_deref(), Some("no-overlay"));
                                assert_eq!(sh, Shortcuts::None);
                            }
                        }
                        (want, got) => panic!("{name}/{}/{}: want {want:?}, got {got:?}", sc.name, case.label),
                    }
                }
            }
        }
    }
    println!("checked {checked}: identical {identical}, ties {ties}, no-route {no_route}, hierarchical {hier}");
    assert!(checked > 1000 && hier > 0 && no_route > 0);
    assert!(ties * 20 < identical, "ties should be rare: {ties} of {checked}");
}

#[test]
fn router_is_send_and_sync_and_shareable_across_threads() {
    fn assert_send_sync<T: Send + Sync>() {}
    assert_send_sync::<LocalRouter>();
    assert_send_sync::<Network>();

    let net = Network::load(&fixture_path("grid8x6")).unwrap();
    let router = LocalRouter::new(&net, "am", RouterOptions::new(Shortcuts::Grid { cols: 3, rows: 2 })).unwrap();
    drop(net); // the router owns what it needs
    let src = parse_snap("75:0.2,76:0.8").unwrap();
    let dst = parse_snap("107:0.9,106:0.1").unwrap();
    let want = router.route(&src, &dst).unwrap();
    std::thread::scope(|s| {
        for _ in 0..4 {
            s.spawn(|| assert_eq!(router.route(&src, &dst).unwrap(), want));
        }
    });
}

#[test]
fn errors_are_classified() {
    let net = Network::load(&fixture_path("grid3x2")).unwrap();
    let r = LocalRouter::new(&net, "am", RouterOptions::default()).unwrap();
    let ok = parse_snap("0:0.5").unwrap();
    let kind = |s: &str| r.route(&parse_snap(s).unwrap(), &ok).unwrap_err().kind();
    assert_eq!(kind("99:0.5"), ErrorKind::InvalidInput);
    assert_eq!(kind("0:1.5"), ErrorKind::InvalidInput);
    assert_eq!(kind("0:-0.1"), ErrorKind::InvalidInput);
    assert_eq!(kind("0:NaN"), ErrorKind::InvalidInput);
    assert!(r.route(&Snap { edges: vec![] }, &ok).is_err());
    // A fraction a rounding step past 1 is accepted, not rejected.
    r.route(&parse_snap("0:1.0000000000000002").unwrap(), &ok).unwrap();

    assert_eq!(parse_snap("1-0.5").unwrap_err().kind(), ErrorKind::InvalidInput);
    assert_eq!(parse_snap("x:0.5").unwrap_err().kind(), ErrorKind::InvalidInput);
    assert_eq!(
        LocalRouter::new(&net, "nope", RouterOptions::default())
            .err()
            .unwrap()
            .kind(),
        ErrorKind::UnknownScenario
    );
    assert_eq!(
        Shortcuts::parse("grid:0x2").unwrap_err().kind(),
        ErrorKind::InvalidInput
    );
    assert_eq!(
        Shortcuts::parse("grid:2x3").unwrap(),
        Shortcuts::Grid { cols: 2, rows: 3 }
    );
    assert_eq!(
        Network::load(Path::new("definitely/missing.txt")).err().unwrap().kind(),
        ErrorKind::Io
    );
    assert_eq!(Network::parse("fixture 2\n").err().unwrap().kind(), ErrorKind::Parse);
    assert_eq!(Network::parse("").err().unwrap().kind(), ErrorKind::Parse);

    let codes: Vec<&str> = [
        ErrorKind::Usage,
        ErrorKind::Io,
        ErrorKind::Parse,
        ErrorKind::InvalidInput,
        ErrorKind::UnknownScenario,
        ErrorKind::NoRoute,
        ErrorKind::Internal,
    ]
    .iter()
    .map(|k| k.code())
    .collect();
    assert_eq!(
        codes,
        [
            "usage",
            "io",
            "parse",
            "invalid_input",
            "unknown_scenario",
            "no_route",
            "internal"
        ]
    );
}

#[test]
fn network_text_without_queries_is_a_valid_input() {
    // The smallest useful network: two nodes, one two-way street, one U-turn each way.
    let text = "fixture 1\nname tiny\ndata_version tiny-1\nnodes 2\nnode 0.0 0.0\nnode 0.0 0.001\n\
                edges 2\nedge 0 1 111.0\nedge 1 0 111.0\narcs 2\narc 0 1\narc 1 0\n\
                scenario free\nkey car@1 h free p\nedge_time 10.0 10.0\narc_cost 25.0 25.0\narc_real 15.0 15.0\nend\n";
    let net = Network::parse(text).unwrap();
    assert_eq!((net.n_nodes(), net.n_edges(), net.n_turns()), (2, 2, 2));
    assert_eq!(net.scenario_key("free"), Some(["car@1", "h", "free", "p"]));
    let r = LocalRouter::new(&net, "free", RouterOptions::default()).unwrap();
    let res = r
        .route(&parse_snap("0:0.25").unwrap(), &parse_snap("0:0.75").unwrap())
        .unwrap();
    assert_eq!(res.edges, vec![0]);
    assert!(close(res.duration_s, 5.0) && close(res.distance_m, 55.5));
    // Behind the origin on the same edge: drive on, U-turn, come back, U-turn again.
    let back = r
        .route(&parse_snap("0:0.75").unwrap(), &parse_snap("0:0.25").unwrap())
        .unwrap();
    assert_eq!(back.edges, vec![0, 1, 0]);
}

#[test]
fn snap_nearest_picks_the_closest_edge_and_its_twin() {
    let net = Network::load(&fixture_path("grid3x2")).unwrap();
    // grid3x2: edge 4 runs node 3 (0,0) -> node 4 (0,0.01); edge 5 is its twin.
    let s = net.snap_nearest(0.0001, 0.0025).unwrap();
    assert_eq!(s.edges.len(), 2);
    assert_eq!((s.edges[0].0, s.edges[1].0), (4, 5));
    assert!(close(s.edges[0].1, 0.25) && close(s.edges[1].1, 0.75), "{s:?}");
    assert_eq!(
        net.snap_nearest(f64::NAN, 0.0).unwrap_err().kind(),
        ErrorKind::InvalidInput
    );
    assert_eq!(net.snap_nearest(91.0, 0.0).unwrap_err().kind(), ErrorKind::InvalidInput);
}

#[test]
fn json_output_is_valid_and_stable() {
    let net = Network::load(&fixture_path("grid3x2")).unwrap();
    let r = LocalRouter::new(&net, "am", RouterOptions::default()).unwrap();
    let res = r
        .route(&parse_snap("0:0.1,1:0.9").unwrap(), &parse_snap("6:0.9,7:0.1").unwrap())
        .unwrap();
    let v = support::parse(&res.to_json()).unwrap();
    let keys: Vec<&str> = v.keys();
    assert_eq!(
        keys,
        [
            "cost",
            "distance_m",
            "duration_s",
            "edges",
            "start_frac",
            "end_frac",
            "method",
            "fallback",
            "shortcuts_used",
            "settled"
        ]
    );
    assert_eq!(v.get("cost").num(), res.cost); // shortest round-trip: bit-exact
    assert_eq!(v.get("edges").nums(), vec![1.0, 8.0, 4.0, 6.0]);
    assert_eq!(v.get("fallback").str(), "no-overlay");

    let e = r
        .route(&parse_snap("99:0").unwrap(), &parse_snap("0:0").unwrap())
        .unwrap_err();
    let ev = support::parse(&e.to_json()).unwrap();
    assert_eq!(ev.get("code").str(), "invalid_input");
    // Messages with quotes, backslashes and control characters still produce valid JSON.
    let odd = opennav_shortcuts::api::Error::new(ErrorKind::Io, "C:\\path \"x\"\n\t\u{1}");
    assert_eq!(
        support::parse(&odd.to_json()).unwrap().get("message").str(),
        "C:\\path \"x\"\n\t\u{1}"
    );
}

#[test]
fn fernbrook_town_matches_the_python_engine_offline() {
    // A real `build_graph` network (the generated Fernbrook demo town, 1,206 edges) exported with
    // `tools/export_network.py`; its 60 queries carry the Python engine's own answers.
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("fixtures/networks/fernbrook.txt");
    let net = Network::load(&path).unwrap();
    assert_eq!((net.n_nodes(), net.n_edges()), (330, 1206));
    let fx = fixture::load(&path).unwrap();
    let sc = &fx.scenarios[0];
    assert_eq!(sc.cases.len(), 60);
    for sh in [Shortcuts::None, Shortcuts::Grid { cols: 4, rows: 3 }] {
        let r = LocalRouter::new(&net, &sc.name, RouterOptions::new(sh)).unwrap();
        let mut used = 0;
        for c in &sc.cases {
            let Expect::Ok {
                cost,
                distance_m,
                duration_s,
                edges,
            } = &c.expect
            else {
                panic!("{}: fernbrook is connected", c.label)
            };
            let got = r.route(&c.src, &c.dst).unwrap();
            assert!(close(got.cost, *cost), "{}: {} vs {cost}", c.label, got.cost);
            assert_eq!(&got.edges, edges, "{}", c.label);
            assert!(
                close(got.distance_m, *distance_m) && close(got.duration_s, *duration_s),
                "{}",
                c.label
            );
            used += got.shortcuts_used;
        }
        assert_eq!(used > 0, sh != Shortcuts::None, "shortcuts exercised only when enabled");
    }
}
