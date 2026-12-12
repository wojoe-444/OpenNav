//! Minimal consumer of the stable API (#74), compiled by `cargo test`:
//!
//! ```text
//! cargo run --offline --manifest-path native/Cargo.toml --example route -- native/fixtures/networks/fernbrook.txt 0.012,0.012 0.05,0.07
//! ```

use opennav_shortcuts::api::{Error, LocalRouter, Network, RouterOptions, Shortcuts};
use std::process::ExitCode;

fn point(s: &str) -> Option<(f64, f64)> {
    let (a, b) = s.split_once(',')?;
    Some((a.trim().parse().ok()?, b.trim().parse().ok()?))
}

fn run(args: &[String]) -> Result<(), Error> {
    let net = Network::load(args[0].as_ref())?;
    let scenario = net.scenarios()[0].to_string();
    let router = LocalRouter::new(
        &net,
        &scenario,
        RouterOptions::new(Shortcuts::Grid { cols: 4, rows: 4 }),
    )?;
    let (a, b) = (point(&args[1]).expect("LAT,LON"), point(&args[2]).expect("LAT,LON"));
    let r = router.route(&net.snap_nearest(a.0, a.1)?, &net.snap_nearest(b.0, b.1)?)?;
    println!(
        "{scenario}: {:.0} m in {:.0} s over {} edges ({})",
        r.distance_m,
        r.duration_s,
        r.edges.len(),
        r.method
    );
    Ok(())
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.len() != 3 {
        eprintln!("usage: route NETWORK.txt LAT,LON LAT,LON");
        return ExitCode::from(2);
    }
    match run(&args) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("{e}");
            ExitCode::from(e.kind().exit_code())
        }
    }
}
