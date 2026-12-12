//! The standalone binary (#74): JSON on stdout for results and errors, documented exit codes.

mod support;

use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use support::Value;

fn fx(name: &str) -> String {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("fixtures")
        .join(format!("{name}.txt"))
        .to_string_lossy()
        .into_owned()
}

/// Runs the binary; returns (exit code, every stdout line parsed as JSON). Stderr must be empty.
fn run(args: &[&str], stdin: Option<&str>) -> (i32, Vec<Value>) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_opennav-shortcuts"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    {
        let mut si = child.stdin.take().unwrap();
        if let Some(s) = stdin {
            si.write_all(s.as_bytes()).unwrap();
        }
    }
    let out = child.wait_with_output().unwrap();
    let stderr = String::from_utf8(out.stderr).unwrap();
    assert!(stderr.is_empty(), "stderr: {stderr}");
    let stdout = String::from_utf8(out.stdout).unwrap();
    let docs = stdout
        .lines()
        .map(|l| support::parse(l).unwrap_or_else(|e| panic!("invalid JSON ({e}): {l}")))
        .collect();
    (out.status.code().unwrap(), docs)
}

fn one(args: &[&str]) -> (i32, Value) {
    let (code, mut docs) = run(args, None);
    assert_eq!(docs.len(), 1, "expected exactly one JSON document");
    (code, docs.remove(0))
}

fn err_code(v: &Value) -> &str {
    assert!(!v.get("ok").bool());
    assert_eq!(v.get("api_version").num(), 1.0);
    v.get("error").get("code").str()
}

#[test]
fn version_and_info() {
    let (c, v) = one(&["version"]);
    assert_eq!(c, 0);
    assert!(v.get("ok").bool());
    assert_eq!(v.get("crate").str(), "opennav-shortcuts");
    assert_eq!(v.get("network_format").num(), 1.0);

    let g = fx("grid8x6");
    let (c, v) = one(&["info", "--network", &g]);
    assert_eq!(c, 0);
    assert_eq!(v.get("name").str(), "grid8x6");
    let names: Vec<&str> = v.get("scenarios").arr().iter().map(|s| s.get("name").str()).collect();
    assert_eq!(names, ["am", "sun", "pm", "free", "am-slow"]);
}

#[test]
fn route_matches_the_oracle_answer_with_and_without_shortcuts() {
    // grid3x2 `tests-od`, scenario am: oracle cost 680.1586242610558, path 1,8,4,6.
    let g = fx("grid3x2");
    for sh in ["none", "grid:2x1", "grid:3x2"] {
        let (c, v) = one(&[
            "route",
            "--network",
            &g,
            "--from",
            "0:0.1,1:0.9",
            "--to",
            "6:0.8999999999999998,7:0.10000000000000026",
            "--shortcuts",
            sh,
        ]);
        assert_eq!(c, 0, "{sh}");
        let r = v.get("route");
        assert_eq!(r.get("edges").nums(), [1.0, 8.0, 4.0, 6.0]);
        assert!((r.get("cost").num() - 680.1586242610558).abs() < 1e-9);
        assert!((r.get("distance_m").num() - 3335.8524053123892).abs() < 1e-6);
        assert_eq!(v.get("shortcuts").str(), sh);
        assert_eq!(
            r.get("method").str(),
            if sh == "none" { "exact" } else { "hierarchical" }
        );
    }
}

#[test]
fn route_from_coordinates() {
    let (c, v) = one(&[
        "route",
        "--network",
        &fx("grid3x2"),
        "--from",
        "pt:0.0001,0.0025",
        "--to",
        "pt:0.0099,0.0175",
    ]);
    assert_eq!(c, 0);
    let o = v.get("origin").arr();
    assert_eq!(o[0].get("edge").num(), 4.0);
    assert!(v.get("route").get("duration_s").num() > 0.0);
}

#[test]
fn errors_are_json_with_documented_exit_codes() {
    let g = fx("grid3x2");
    let cases: Vec<(Vec<&str>, i32, &str)> = vec![
        (vec![], 2, "usage"),
        (vec!["frobnicate"], 2, "usage"),
        (vec!["route", "--network", &g], 2, "usage"),
        (
            vec!["route", "--network", &g, "--from", "0:0", "--to", "1:0", "--bogus", "x"],
            2,
            "usage",
        ),
        (
            vec!["route", "--network", "no/such/file.txt", "--from", "0:0", "--to", "1:0"],
            3,
            "io",
        ),
        (
            vec!["info", "--network", concat!(env!("CARGO_MANIFEST_DIR"), "/Cargo.toml")],
            3,
            "parse",
        ),
        (
            vec!["route", "--network", &g, "--from", "99:0", "--to", "1:0"],
            4,
            "invalid_input",
        ),
        (
            vec!["route", "--network", &g, "--from", "0:2", "--to", "1:0"],
            4,
            "invalid_input",
        ),
        (
            vec!["route", "--network", &g, "--from", "pt:1,2,3", "--to", "1:0"],
            4,
            "invalid_input",
        ),
        (
            vec![
                "route",
                "--network",
                &g,
                "--from",
                "0:0",
                "--to",
                "1:0",
                "--shortcuts",
                "grid:0x1",
            ],
            4,
            "invalid_input",
        ),
        (
            vec![
                "route",
                "--network",
                &g,
                "--from",
                "0:0",
                "--to",
                "1:0",
                "--scenario",
                "rush",
            ],
            4,
            "unknown_scenario",
        ),
    ];
    for (args, want_exit, want_code) in cases {
        let (c, v) = one(&args);
        assert_eq!((c, err_code(&v)), (want_exit, want_code), "{args:?}");
        assert!(!v.get("error").get("message").str().is_empty());
    }
}

#[test]
fn no_route_is_exit_5() {
    // oneway: the fixture records `err no_route` pairs; find one and replay it.
    let path = fx("oneway");
    let text = std::fs::read_to_string(&path).unwrap();
    let q = text
        .lines()
        .find(|l| l.starts_with("query") && l.ends_with("err no_route"))
        .expect("oneway has a no-route query");
    let t: Vec<&str> = q.split_whitespace().collect();
    let (c, v) = one(&["route", "--network", &path, "--from", t[3], "--to", t[5]]);
    assert_eq!((c, err_code(&v)), (5, "no_route"));
}

#[test]
fn batch_streams_one_json_line_per_query() {
    let input =
        "# comment\nfirst 0:0.1,1:0.9 6:0.9,7:0.1\n\n4:0.5,5:0.5 4:0.9,5:0.1\nbad 99:0 0:0\ntoo many fields here\n";
    let (c, docs) = run(
        &[
            "batch",
            "--network",
            &fx("grid3x2"),
            "--queries",
            "-",
            "--shortcuts",
            "grid:2x2",
        ],
        Some(input),
    );
    assert_eq!(c, 5, "some queries failed");
    let ids: Vec<&str> = docs.iter().map(|d| d.get("id").str()).collect();
    assert_eq!(ids, ["first", "4", "bad", "6"]);
    assert!(docs[0].get("ok").bool() && docs[1].get("ok").bool());
    assert_eq!(docs[0].get("route").get("edges").nums(), [1.0, 8.0, 4.0, 6.0]);
    assert_eq!(docs[2].get("error").get("code").str(), "invalid_input");
    assert_eq!(docs[3].get("error").get("code").str(), "invalid_input");

    let (c, docs) = run(
        &["batch", "--network", &fx("grid3x2"), "--queries", "-"],
        Some("0:0.1 0:0.9\n"),
    );
    assert_eq!((c, docs.len()), (0, 1));
}

#[test]
fn bench_reports_timings_for_stored_queries() {
    let (c, v) = one(&[
        "bench",
        "--network",
        &fx("grid8x6"),
        "--shortcuts",
        "grid:4x3",
        "--repeat",
        "2",
    ]);
    assert_eq!(c, 0);
    assert!(v.get("queries").num() > 0.0);
    assert_eq!(v.get("routed").num() + v.get("no_route").num(), v.get("queries").num());
    assert!(v.get("query_us_p50").num() >= 0.0 && v.get("shortcut_entries").num() > 0.0);
}

#[test]
fn check_keeps_its_text_report() {
    let out = Command::new(env!("CARGO_BIN_EXE_opennav-shortcuts"))
        .args(["check", &fx("chain")])
        .output()
        .unwrap();
    assert!(out.status.success());
    assert!(String::from_utf8_lossy(&out.stdout).contains("all fixtures pass"));
}
