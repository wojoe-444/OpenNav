//! The binding's `core::Engine` against the Python oracle answers in `native/fixtures/`, without
//! Python: exact and overlay engines, single and batch calls. Python-side parity, through the real
//! extension module, is in `test_bindings.py`.

use opennav_native::core::{Answer, Engine, Error};
use opennav_shortcuts::fixture::{self, Expect};
use opennav_shortcuts::search::path_cost;
use std::path::PathBuf;
use std::sync::Arc;

fn close(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-9 * a.abs().max(b.abs()).max(1.0)
}

fn check(name: &str) -> (usize, usize) {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../native/fixtures")
        .join(format!("{name}.txt"));
    let fx = fixture::load(&path).unwrap();
    let topo = Arc::new(fx.topo);
    let n = topo.n_edges();
    let tilings: [Option<Vec<u32>>; 3] = [None, Some((0..n as u32).collect()), Some(topo.tail.clone())];
    let (mut identical, mut ties) = (0, 0);
    for tiles in tilings {
        for sc in &fx.scenarios {
            let w = &sc.weights;
            let e = Engine::new(
                topo.clone(),
                w.key.clone(),
                w.edge_time.clone(),
                w.arc_cost.clone(),
                w.arc_real.clone(),
                tiles.clone(),
            )
            .unwrap();
            let pairs: Vec<_> = sc.cases.iter().map(|c| (c.src.clone(), c.dst.clone())).collect();
            let batch = e.route_many(&pairs);
            for (case, got) in sc.cases.iter().zip(&batch) {
                assert_eq!(
                    &e.route(&case.src, &case.dst),
                    got,
                    "{name}/{}: batch != single",
                    case.label
                );
                match (&case.expect, got) {
                    (Expect::NoRoute, Err(Error::NoRoute)) => {}
                    (
                        Expect::Ok {
                            cost,
                            distance_m,
                            duration_s,
                            edges,
                        },
                        Ok(a),
                    ) => {
                        let Answer { cost: c, .. } = a;
                        assert!(close(*cost, *c), "{name}/{}: cost {c} != {cost}", case.label);
                        if &a.edges == edges {
                            assert!(close(*distance_m, a.distance_m) && close(*duration_s, a.duration_s));
                            identical += 1;
                        } else {
                            let theirs = path_cost(&topo, w, &case.src, &case.dst, edges).unwrap();
                            assert!(close(theirs, *c), "{name}/{}: not a tie", case.label);
                            ties += 1;
                        }
                        assert_eq!(a.method, if tiles.is_some() { "hierarchical" } else { "exact" });
                    }
                    (exp, got) => panic!("{name}/{}: oracle {exp:?}, got {got:?}", case.label),
                }
            }
        }
    }
    (identical, ties)
}

#[test]
fn every_fixture_matches_the_oracle_through_the_binding_core() {
    for name in ["chain", "grid3x2", "grid8x6", "loop", "oneway"] {
        let (identical, ties) = check(name);
        println!("{name}: {identical} identical, {ties} ties");
        assert!(identical > 0);
    }
}
