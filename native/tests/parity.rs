//! Cross-implementation parity: the Rust searches against the Python oracle (#55), through every
//! fixture in `native/fixtures/` (regenerate with `python native/tools/export_fixtures.py`).

use opennav_shortcuts::{fixture, parity};
use std::path::PathBuf;

fn fixtures() -> Vec<PathBuf> {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("fixtures");
    let mut v: Vec<PathBuf> = std::fs::read_dir(&dir)
        .unwrap_or_else(|e| panic!("{}: {e}", dir.display()))
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.extension().is_some_and(|x| x == "txt"))
        .collect();
    v.sort();
    assert!(
        !v.is_empty(),
        "no fixtures; run `python native/tools/export_fixtures.py`"
    );
    v
}

fn run(name: &str) -> parity::Report {
    let path = fixtures()
        .into_iter()
        .find(|p| p.file_stem().is_some_and(|s| s == name))
        .unwrap_or_else(|| panic!("missing fixture {name}"));
    let rep = parity::run_fixture(&fixture::load(&path).unwrap());
    print!("{rep}");
    assert!(rep.ok(), "parity failures in {name}");
    assert_eq!(
        rep.defensive_expansions, 0,
        "overlay left a portal without a role in {name}"
    );
    rep
}

#[test]
fn all_expected_fixtures_exist() {
    let names: Vec<String> = fixtures()
        .iter()
        .filter_map(|p| p.file_stem())
        .map(|s| s.to_string_lossy().into())
        .collect();
    for want in ["chain", "grid3x2", "grid8x6", "loop", "oneway"] {
        assert!(names.iter().any(|n| n == want), "fixture {want} missing");
    }
}

#[test]
fn grid3x2_matches_the_oracle() {
    let r = run("grid3x2");
    assert!(
        r.hierarchical > 0 && r.shortcuts_unpacked > 0,
        "shortcuts were never exercised"
    );
}

#[test]
fn grid8x6_matches_the_oracle_and_uses_shortcuts() {
    let r = run("grid8x6");
    assert!(
        r.shortcuts_unpacked > 100,
        "only {} shortcuts unpacked",
        r.shortcuts_unpacked
    );
}

#[test]
fn loop_matches_the_oracle_including_the_repeated_edge() {
    run("loop");
}

#[test]
fn chain_matches_the_oracle_on_partial_edges() {
    run("chain");
}

#[test]
fn oneway_matches_the_oracle_on_unreachable_pairs() {
    let r = run("oneway");
    assert!(r.no_route > 0);
}

#[test]
fn every_scenario_has_distinct_keys() {
    // The invalidation checks need profile, time and params to actually differ between scenarios.
    let fx = fixture::load(
        &fixtures()
            .into_iter()
            .find(|p| p.file_stem().is_some_and(|s| s == "grid3x2"))
            .unwrap(),
    )
    .unwrap();
    let keys: Vec<_> = fx.scenarios.iter().map(|s| s.weights.key.clone()).collect();
    for (i, a) in keys.iter().enumerate() {
        for b in &keys[i + 1..] {
            assert!(a.first_difference(b).is_some(), "{a:?} == {b:?}");
        }
    }
    assert!(keys.iter().any(|k| k.time_key == "free"));
    assert!(keys.iter().any(|k| k.profile == "car-slow@1"));
}
