//! `opennav-shortcuts check [FIXTURE.txt ...]`: run the parity matrix against the Python oracle's
//! fixtures (default: every `native/fixtures/*.txt`). Exits non-zero on any failure.

use opennav_shortcuts::{fixture, parity};
use std::path::PathBuf;
use std::process::ExitCode;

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

fn main() -> ExitCode {
    let mut args = std::env::args().skip(1);
    match args.next().as_deref() {
        Some("check") => {}
        _ => {
            eprintln!("usage: opennav-shortcuts check [FIXTURE.txt ...]");
            return ExitCode::from(2);
        }
    }
    let mut files: Vec<PathBuf> = args.map(PathBuf::from).collect();
    if files.is_empty() {
        files = default_fixtures();
    }
    if files.is_empty() {
        eprintln!("no fixtures found; run `python native/tools/export_fixtures.py` first");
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
