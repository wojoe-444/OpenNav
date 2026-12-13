//! `opennav-shortcuts`: a standalone, offline local router (#74) plus the parity check (#58).
//!
//! ```text
//! opennav-shortcuts version
//! opennav-shortcuts info  --network FILE
//! opennav-shortcuts route --network FILE --from ENDPOINT --to ENDPOINT [--scenario NAME] [--shortcuts none|grid:CxR]
//! opennav-shortcuts batch --network FILE --queries FILE|- [--scenario NAME] [--shortcuts ...]
//! opennav-shortcuts bench --network FILE [--scenario NAME] [--shortcuts ...] [--repeat N]
//! opennav-shortcuts check [FIXTURE.txt ...]
//! ```
//!
//! ENDPOINT is `EDGE:FRAC[,EDGE:FRAC...]` (an engine snap) or `pt:LAT,LON` (nearest edge).
//! Every command except `check` prints JSON on stdout, errors included
//! (`{"ok":false,"api_version":1,"error":{"code":..,"message":..}}`), and nothing on stderr.
//! Exit status: 0 ok, 2 usage, 3 io/parse, 4 invalid input or unknown scenario, 5 no route,
//! 70 internal. `check` keeps its original text report (exit 1 on any parity failure).
//! See `native/api.md`.

use opennav_shortcuts::api::{
    json, parse_snap, Error, ErrorKind, LocalRouter, Network, RouterOptions, Shortcuts, Snap, API_VERSION,
    NETWORK_FORMAT_VERSION,
};
use opennav_shortcuts::{fixture, parity};
use std::collections::BTreeMap;
use std::io::{BufRead, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Instant;

const USAGE: &str = "usage: opennav-shortcuts <version|info|route|batch|bench|check> [options]; see native/api.md";

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some("check") {
        return check(&args[1..]);
    }
    let out = match args.first().map(String::as_str) {
        Some("version") => version(&args[1..]),
        Some("info") => info(&args[1..]),
        Some("route") => route(&args[1..]),
        Some("batch") => return batch(&args[1..]),
        Some("bench") => bench(&args[1..]),
        Some("help" | "--help" | "-h") => Ok(help()),
        Some(other) => Err(usage(format!("unknown command `{other}`"))),
        None => Err(usage("no command given")),
    };
    match out {
        Ok(body) => {
            println!("{body}");
            ExitCode::SUCCESS
        }
        Err(e) => {
            println!("{}", error_doc(&e));
            ExitCode::from(e.kind().exit_code())
        }
    }
}

fn usage(msg: impl Into<String>) -> Error {
    Error::new(ErrorKind::Usage, format!("{}; {USAGE}", msg.into()))
}

fn error_doc(e: &Error) -> String {
    let mut o = json::Obj::new();
    o.bool("ok", false);
    o.int("api_version", API_VERSION as u64);
    o.raw("error", &e.to_json());
    o.finish()
}

fn ok_doc() -> json::Obj {
    let mut o = json::Obj::new();
    o.bool("ok", true);
    o.int("api_version", API_VERSION as u64);
    o
}

fn help() -> String {
    let mut o = ok_doc();
    o.str("usage", USAGE);
    o.raw(
        "commands",
        &json::strings(&["version", "info", "route", "batch", "bench", "check"]),
    );
    o.finish()
}

/// `--key value` options; every command declares which keys it accepts.
fn options(args: &[String], allowed: &[&str]) -> Result<BTreeMap<String, String>, Error> {
    let mut m = BTreeMap::new();
    let mut it = args.iter();
    while let Some(a) = it.next() {
        let key = a
            .strip_prefix("--")
            .ok_or_else(|| usage(format!("unexpected argument `{a}`")))?;
        if !allowed.contains(&key) {
            return Err(usage(format!("unknown option `--{key}`")));
        }
        let v = it.next().ok_or_else(|| usage(format!("`--{key}` needs a value")))?;
        if m.insert(key.to_string(), v.clone()).is_some() {
            return Err(usage(format!("`--{key}` given twice")));
        }
    }
    Ok(m)
}

fn required<'a>(o: &'a BTreeMap<String, String>, key: &str) -> Result<&'a str, Error> {
    o.get(key)
        .map(String::as_str)
        .ok_or_else(|| usage(format!("missing `--{key}`")))
}

fn load(o: &BTreeMap<String, String>) -> Result<Network, Error> {
    Network::load(Path::new(required(o, "network")?))
}

/// Router for `--scenario` (default: the network's first) and `--shortcuts` (default: none).
fn router(net: &Network, o: &BTreeMap<String, String>) -> Result<LocalRouter, Error> {
    let scenario = match o.get("scenario") {
        Some(s) => s.clone(),
        None => net.scenarios()[0].to_string(),
    };
    let shortcuts = Shortcuts::parse(o.get("shortcuts").map_or("none", String::as_str))?;
    LocalRouter::new(net, &scenario, RouterOptions::new(shortcuts))
}

fn endpoint(net: &Network, what: &str, s: &str) -> Result<Snap, Error> {
    let snap = match s.strip_prefix("pt:") {
        Some(p) => {
            let bad = || Error::new(ErrorKind::InvalidInput, format!("{what} `{s}`: expected pt:LAT,LON"));
            let (a, b) = p.split_once(',').ok_or_else(bad)?;
            let (lat, lon) = (
                a.trim().parse().map_err(|_| bad())?,
                b.trim().parse().map_err(|_| bad())?,
            );
            net.snap_nearest(lat, lon)?
        }
        None => parse_snap(s)?,
    };
    net.check_snap(what, &snap)?;
    Ok(snap)
}

fn snap_json(s: &Snap) -> String {
    let items: Vec<String> = s
        .edges
        .iter()
        .map(|(e, f)| {
            let mut o = json::Obj::new();
            o.int("edge", *e as u64);
            o.num("frac", *f);
            o.finish()
        })
        .collect();
    format!("[{}]", items.join(","))
}

fn version(args: &[String]) -> Result<String, Error> {
    options(args, &[])?;
    let mut o = ok_doc();
    o.str("crate", env!("CARGO_PKG_NAME"));
    o.str("crate_version", env!("CARGO_PKG_VERSION"));
    o.int("network_format", NETWORK_FORMAT_VERSION as u64);
    Ok(o.finish())
}

fn info(args: &[String]) -> Result<String, Error> {
    let o = options(args, &["network"])?;
    let net = load(&o)?;
    let scen: Vec<String> = net
        .scenarios()
        .iter()
        .map(|s| {
            let k = net.scenario_key(s).expect("listed scenario has a key");
            let mut so = json::Obj::new();
            so.str("name", s);
            so.str("profile", k[0]);
            so.str("profile_hash", k[1]);
            so.str("time_key", k[2]);
            so.str("params_key", k[3]);
            so.finish()
        })
        .collect();
    let mut d = ok_doc();
    d.str("name", net.name());
    d.str("data_version", net.data_version());
    d.int("nodes", net.n_nodes() as u64);
    d.int("edges", net.n_edges() as u64);
    d.int("turns", net.n_turns() as u64);
    d.raw("scenarios", &format!("[{}]", scen.join(",")));
    Ok(d.finish())
}

fn route(args: &[String]) -> Result<String, Error> {
    let o = options(args, &["network", "from", "to", "scenario", "shortcuts"])?;
    let (from, to) = (required(&o, "from")?, required(&o, "to")?);
    let net = load(&o)?;
    let r = router(&net, &o)?;
    let (src, dst) = (endpoint(&net, "origin", from)?, endpoint(&net, "destination", to)?);
    let res = r.route(&src, &dst)?;
    let mut d = ok_doc();
    d.str("network", net.name());
    d.str("scenario", r.scenario());
    d.str("shortcuts", &r.shortcuts().label());
    d.raw("origin", &snap_json(&src));
    d.raw("destination", &snap_json(&dst));
    d.raw("route", &res.to_json());
    Ok(d.finish())
}

/// JSON Lines: one object per query line, in order. A failing query yields an `ok:false` line and
/// the batch continues. Setup failures (file, scenario, options) print one error object instead.
/// Exit 0 when every query succeeded, 5 when some did not (setup failures use their own codes).
fn batch(args: &[String]) -> ExitCode {
    let setup = || -> Result<(Network, LocalRouter, Vec<String>), Error> {
        let o = options(args, &["network", "queries", "scenario", "shortcuts"])?;
        let q = required(&o, "queries")?;
        let net = load(&o)?;
        let r = router(&net, &o)?;
        let io = |e: std::io::Error| Error::new(ErrorKind::Io, format!("{q}: {e}"));
        let lines: Vec<String> = if q == "-" {
            std::io::stdin().lock().lines().collect::<Result<_, _>>().map_err(io)?
        } else {
            std::fs::read_to_string(q)
                .map_err(io)?
                .lines()
                .map(String::from)
                .collect()
        };
        Ok((net, r, lines))
    };
    let (net, r, lines) = match setup() {
        Ok(x) => x,
        Err(e) => {
            println!("{}", error_doc(&e));
            return ExitCode::from(e.kind().exit_code());
        }
    };
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    let mut failed = false;
    for (i, line) in lines.iter().enumerate() {
        let t: Vec<&str> = line.split_whitespace().collect();
        if t.is_empty() || t[0].starts_with('#') {
            continue;
        }
        let res = (|| {
            let (id, a, b) = match t.as_slice() {
                [a, b] => (format!("{}", i + 1), *a, *b),
                [id, a, b] => (id.to_string(), *a, *b),
                _ => {
                    return (
                        format!("{}", i + 1),
                        Err(Error::new(ErrorKind::InvalidInput, "expected `[ID] FROM TO`")),
                    )
                }
            };
            let r = endpoint(&net, "origin", a)
                .and_then(|s| endpoint(&net, "destination", b).map(|d| (s, d)))
                .and_then(|(s, d)| r.route(&s, &d));
            (id, r)
        })();
        let mut o = json::Obj::new();
        o.str("id", &res.0);
        o.int("line", i as u64 + 1);
        match res.1 {
            Ok(route) => {
                o.bool("ok", true);
                o.raw("route", &route.to_json());
            }
            Err(e) => {
                failed = true;
                o.bool("ok", false);
                o.raw("error", &e.to_json());
            }
        }
        let _ = writeln!(out, "{}", o.finish());
    }
    let _ = out.flush();
    if failed {
        ExitCode::from(ErrorKind::NoRoute.exit_code())
    } else {
        ExitCode::SUCCESS
    }
}

/// Times every regression query stored in the network file (all are routed `--repeat` times).
/// Wall-clock numbers from one machine: evidence, not a guarantee.
fn bench(args: &[String]) -> Result<String, Error> {
    let o = options(args, &["network", "scenario", "shortcuts", "repeat"])?;
    let repeat: usize = match o.get("repeat") {
        None => 20,
        Some(s) => s
            .parse()
            .ok()
            .filter(|n| (1..=100_000).contains(n))
            .ok_or_else(|| Error::new(ErrorKind::InvalidInput, "--repeat must be 1..=100000"))?,
    };
    let path = PathBuf::from(required(&o, "network")?);
    let net = Network::load(&path)?;
    let t0 = Instant::now();
    let r = router(&net, &o)?;
    let build_us = t0.elapsed().as_secs_f64() * 1e6;
    let fx = fixture::load(&path).map_err(|e| Error::new(ErrorKind::Parse, e))?;
    let sc = fx
        .scenarios
        .iter()
        .find(|s| s.name == r.scenario())
        .expect("router scenario exists in the file");
    let pairs: Vec<(Snap, Snap)> = sc.cases.iter().map(|c| (c.src.clone(), c.dst.clone())).collect();
    if pairs.is_empty() {
        return Err(Error::new(
            ErrorKind::InvalidInput,
            format!("scenario `{}` stores no queries to time", r.scenario()),
        ));
    }
    let mut per_query_us = Vec::with_capacity(pairs.len());
    let (mut routed, mut no_route, mut settled) = (0u64, 0u64, 0u64);
    for (s, d) in &pairs {
        let t = Instant::now();
        let mut last = None;
        for _ in 0..repeat {
            last = Some(r.route(s, d));
        }
        per_query_us.push(t.elapsed().as_secs_f64() * 1e6 / repeat as f64);
        match last.expect("repeat >= 1") {
            Ok(x) => {
                routed += 1;
                settled += x.settled as u64;
            }
            Err(e) if e.kind() == ErrorKind::NoRoute => no_route += 1,
            Err(e) => return Err(e),
        }
    }
    per_query_us.sort_by(f64::total_cmp);
    let pct = |p: f64| per_query_us[((per_query_us.len() - 1) as f64 * p).round() as usize];
    let mut d = ok_doc();
    d.str("network", net.name());
    d.str("scenario", r.scenario());
    d.str("shortcuts", &r.shortcuts().label());
    d.int("shortcut_entries", r.n_shortcuts() as u64);
    d.int("queries", pairs.len() as u64);
    d.int("repeat", repeat as u64);
    d.int("routed", routed);
    d.int("no_route", no_route);
    d.int("settled_total", settled);
    d.num("build_us", build_us.round());
    d.num("query_us_p50", (pct(0.5) * 10.0).round() / 10.0);
    d.num("query_us_p90", (pct(0.9) * 10.0).round() / 10.0);
    d.num("query_us_max", (pct(1.0) * 10.0).round() / 10.0);
    d.str(
        "build_profile",
        if cfg!(debug_assertions) { "debug" } else { "release" },
    );
    Ok(d.finish())
}

// ---- parity check (#58), unchanged behaviour

/// `check` with no files reads the crate's own fixtures, but only in debug builds
/// (`cargo run -- check`). `env!("CARGO_MANIFEST_DIR")` is an absolute build-machine path, and a
/// release binary must not carry it (it names the builder's home directory), so release builds
/// need explicit files.
#[cfg(not(debug_assertions))]
fn default_fixtures() -> Vec<PathBuf> {
    Vec::new()
}

#[cfg(debug_assertions)]
fn default_fixtures() -> Vec<PathBuf> {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("fixtures");
    let mut v: Vec<PathBuf> = std::fs::read_dir(&dir)
        .map(|rd| {
            rd.filter_map(|e| e.ok())
                .map(|e| e.path())
                .filter(|p| p.extension().is_some_and(|x| x == "txt"))
                .collect()
        })
        .unwrap_or_default();
    v.sort();
    v
}

fn check(args: &[String]) -> ExitCode {
    let mut files: Vec<PathBuf> = args.iter().map(PathBuf::from).collect();
    if files.is_empty() {
        files = default_fixtures();
    }
    if files.is_empty() {
        eprintln!("no fixtures given; pass fixture files (release builds have no default), or run `python native/tools/export_fixtures.py`");
        return ExitCode::from(2);
    }
    let mut failed = false;
    for f in &files {
        match fixture::load(f) {
            Ok(fx) => {
                let rep = parity::run_fixture(&fx);
                print!("{rep}");
                failed |= !rep.ok();
            }
            Err(e) => {
                eprintln!("{e}");
                failed = true;
            }
        }
    }
    println!("{}", if failed { "FAILED" } else { "all fixtures pass" });
    if failed {
        ExitCode::from(1)
    } else {
        ExitCode::SUCCESS
    }
}
