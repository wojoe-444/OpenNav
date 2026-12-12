//! Reader for the fixture text files written by `native/tools/export_fixtures.py`.
//!
//! One record per line, whitespace separated, no quoting. See that script's docstring for what the
//! numbers mean; this file only parses and validates.
//!
//! ```text
//! fixture 1 / name N / data_version V
//! nodes K        then K x "node <lat> <lon>"
//! edges E        then E x "edge <tail> <head> <length_m>"
//! arcs A         then A x "arc <in> <out>"
//! scenario NAME
//! key <profile> <profile_hash> <time_key> <params_key>
//! edge_time <E floats> / arc_cost <A floats> / arc_real <A floats>
//! query LABEL src e:f,e:f dst e:f ok <cost> <dist_m> <dur_s> <e,e,e>
//! query LABEL src e:f dst e:f err no_route
//! end
//! ```

use crate::graph::{Topology, Weights, WeightsKey};
use crate::search::Snap;
use std::path::Path;

#[derive(Clone, Debug)]
pub enum Expect {
    Ok {
        cost: f64,
        distance_m: f64,
        duration_s: f64,
        edges: Vec<u32>,
    },
    NoRoute,
}

#[derive(Clone, Debug)]
pub struct Case {
    pub label: String,
    pub src: Snap,
    pub dst: Snap,
    pub expect: Expect,
}

pub struct Scenario {
    pub name: String,
    pub weights: Weights,
    pub cases: Vec<Case>,
}

pub struct Fixture {
    pub name: String,
    pub topo: Topology,
    pub scenarios: Vec<Scenario>,
}

struct Lines<'a> {
    it: std::iter::Enumerate<std::str::Lines<'a>>,
    n: usize,
}

impl<'a> Lines<'a> {
    fn next_line(&mut self) -> Result<Vec<&'a str>, String> {
        match self.it.next() {
            Some((i, l)) => {
                self.n = i + 1;
                Ok(l.split_whitespace().collect())
            }
            None => Err("unexpected end of file".into()),
        }
    }
    fn expect(&mut self, kw: &str) -> Result<Vec<&'a str>, String> {
        let toks = self.next_line()?;
        if toks.first() != Some(&kw) {
            return Err(format!("line {}: expected `{kw}`, got `{}`", self.n, toks.join(" ")));
        }
        Ok(toks[1..].to_vec())
    }
    fn err(&self, msg: impl std::fmt::Display) -> String {
        format!("line {}: {msg}", self.n)
    }
}

fn num<T: std::str::FromStr>(l: &Lines, s: &str) -> Result<T, String> {
    s.parse().map_err(|_| l.err(format!("cannot parse `{s}`")))
}

fn floats(l: &Lines, toks: &[&str], want: usize) -> Result<Vec<f64>, String> {
    if toks.len() != want {
        return Err(l.err(format!("expected {want} numbers, got {}", toks.len())));
    }
    toks.iter().map(|t| num::<f64>(l, t)).collect()
}

fn snap(l: &Lines, s: &str) -> Result<Snap, String> {
    let mut edges = Vec::new();
    for part in s.split(',') {
        let (e, f) = part
            .split_once(':')
            .ok_or_else(|| l.err(format!("bad snap entry `{part}`")))?;
        edges.push((num::<u32>(l, e)?, num::<f64>(l, f)?));
    }
    Ok(Snap { edges })
}

pub fn load(path: &Path) -> Result<Fixture, String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("{}: {e}", path.display()))?;
    parse(&text).map_err(|e| format!("{}: {e}", path.display()))
}

pub fn parse(text: &str) -> Result<Fixture, String> {
    let mut l = Lines {
        it: text.lines().enumerate(),
        n: 0,
    };
    let v = l.expect("fixture")?;
    if v != ["1"] {
        return Err(l.err("unsupported fixture version"));
    }
    let name = l.expect("name")?.join(" ");
    let data_version = l.expect("data_version")?.join(" ");

    let t = l.expect("nodes")?;
    let nn: usize = num(&l, t.first().ok_or("missing count")?)?;
    let (mut lat, mut lon) = (Vec::with_capacity(nn), Vec::with_capacity(nn));
    for _ in 0..nn {
        let t = l.expect("node")?;
        let f = floats(&l, &t, 2)?;
        lat.push(f[0]);
        lon.push(f[1]);
    }
    let t = l.expect("edges")?;
    let ne: usize = num(&l, t.first().ok_or("missing count")?)?;
    let (mut tail, mut head, mut len) = (Vec::new(), Vec::new(), Vec::new());
    for _ in 0..ne {
        let t = l.expect("edge")?;
        if t.len() != 3 {
            return Err(l.err("edge needs tail head length"));
        }
        tail.push(num::<u32>(&l, t[0])?);
        head.push(num::<u32>(&l, t[1])?);
        len.push(num::<f64>(&l, t[2])?);
    }
    let t = l.expect("arcs")?;
    let na: usize = num(&l, t.first().ok_or("missing count")?)?;
    let (mut ain, mut aout) = (Vec::new(), Vec::new());
    for _ in 0..na {
        let t = l.expect("arc")?;
        if t.len() != 2 {
            return Err(l.err("arc needs in out"));
        }
        ain.push(num::<u32>(&l, t[0])?);
        aout.push(num::<u32>(&l, t[1])?);
    }
    let topo = Topology::new(data_version, lat, lon, tail, head, len, ain, aout).map_err(|e| l.err(e))?;

    let mut scenarios = Vec::new();
    loop {
        let save = l.it.clone();
        let toks = match l.next_line() {
            Ok(t) => t,
            Err(_) => break,
        };
        if toks.is_empty() {
            continue;
        }
        if toks[0] != "scenario" {
            l.it = save;
            return Err(l.err(format!("expected `scenario`, got `{}`", toks[0])));
        }
        let sname = toks[1..].join(" ");
        let k = l.expect("key")?;
        if k.len() != 4 {
            return Err(l.err("key needs profile profile_hash time_key params_key"));
        }
        let key = WeightsKey {
            profile: k[0].into(),
            profile_hash: k[1].into(),
            time_key: k[2].into(),
            params_key: k[3].into(),
        };
        let t = l.expect("edge_time")?;
        let edge_time = floats(&l, &t, topo.n_edges())?;
        let t = l.expect("arc_cost")?;
        let arc_cost = floats(&l, &t, topo.n_arcs())?;
        let t = l.expect("arc_real")?;
        let arc_real = floats(&l, &t, topo.n_arcs())?;
        let weights = Weights::new(&topo, key, edge_time, arc_cost, arc_real).map_err(|e| l.err(e))?;
        let mut cases = Vec::new();
        loop {
            let t = l.next_line()?;
            match t.first().copied() {
                Some("end") => break,
                Some("query") => {
                    if t.len() < 7 || t[2] != "src" || t[4] != "dst" {
                        return Err(l.err("malformed query"));
                    }
                    let (src, dst) = (snap(&l, t[3])?, snap(&l, t[5])?);
                    let expect = match t[6] {
                        "err" => {
                            if t.get(7) != Some(&"no_route") {
                                return Err(l.err("only `err no_route` is supported"));
                            }
                            Expect::NoRoute
                        }
                        "ok" => {
                            if t.len() != 11 {
                                return Err(l.err("ok needs cost dist dur path"));
                            }
                            let edges = t[10]
                                .split(',')
                                .map(|x| num::<u32>(&l, x))
                                .collect::<Result<Vec<_>, _>>()?;
                            Expect::Ok {
                                cost: num(&l, t[7])?,
                                distance_m: num(&l, t[8])?,
                                duration_s: num(&l, t[9])?,
                                edges,
                            }
                        }
                        other => return Err(l.err(format!("unknown result `{other}`"))),
                    };
                    cases.push(Case {
                        label: t[1].into(),
                        src,
                        dst,
                        expect,
                    });
                }
                _ => return Err(l.err("expected `query` or `end`")),
            }
        }
        scenarios.push(Scenario {
            name: sname,
            weights,
            cases,
        });
    }
    if scenarios.is_empty() {
        return Err("fixture has no scenarios".into());
    }
    Ok(Fixture { name, topo, scenarios })
}
