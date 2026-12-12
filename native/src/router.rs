//! Chooses between shortcuts and the exact search, and says which it used.
//!
//! Policy (design 7.5, "fails closed"):
//!   * no overlay, or the overlay's key does not match the weights (profile, time key, params,
//!     data version, schema, topology): **no shortcut is touched**; the query runs the exact
//!     full-graph search and the answer is labelled `Method::Exact(reason)`;
//!   * some tiles changed since the build: those tiles are searched with original arcs, the rest
//!     keep their shortcuts (`stale_tiles` in the stats); the answer is still exact;
//!   * a shortcut that does not reproduce when unpacked: the whole query is re-run exactly and
//!     labelled `Exact(Fallback::Unpack)`.
//!
//! A query never returns a route computed from a stale shortcut.

use crate::graph::{Mismatch, Topology, Weights};
use crate::overlay::Overlay;
use crate::search::{run, Hier, QueryError, Route, Snap, Stats};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Fallback {
    NoOverlay,
    Invalid(Mismatch),
    Unpack,
}

impl Fallback {
    pub fn label(&self) -> String {
        match self {
            Fallback::NoOverlay => "no-overlay".into(),
            Fallback::Invalid(m) => format!("mismatch:{m}"),
            Fallback::Unpack => "unpack-failed".into(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Method {
    Hierarchical {
        local_tiles: usize,
        stale_tiles: usize,
        shortcuts_used: usize,
    },
    Exact(Fallback),
}

#[derive(Clone, Debug)]
pub struct Answer {
    pub route: Route,
    pub method: Method,
    pub stats: Stats,
}

enum State {
    Usable { usable: Vec<bool> },
    Rejected(Fallback),
}

pub struct Router<'a> {
    topo: &'a Topology,
    weights: &'a Weights,
    overlay: Option<&'a Overlay>,
    state: State,
}

impl<'a> Router<'a> {
    /// Validates the overlay against `weights` once; queries then reuse the result.
    pub fn new(topo: &'a Topology, weights: &'a Weights, overlay: Option<&'a Overlay>) -> Router<'a> {
        let state = match overlay {
            None => State::Rejected(Fallback::NoOverlay),
            Some(o) => match o.check(topo, weights) {
                Err(m) => State::Rejected(Fallback::Invalid(m)),
                Ok(()) => {
                    let mut usable = vec![true; o.tiles.len()];
                    for t in o.stale_tiles(topo, weights) {
                        usable[t as usize] = false;
                    }
                    State::Usable { usable }
                }
            },
        };
        Router {
            topo,
            weights,
            overlay,
            state,
        }
    }

    /// For an overlay the caller built from exactly these `weights` and already checked (no key
    /// mismatch, no stale tile): skips re-hashing every tile on each construction.
    pub(crate) fn prevalidated(topo: &'a Topology, weights: &'a Weights, overlay: &'a Overlay) -> Router<'a> {
        Router {
            topo,
            weights,
            overlay: Some(overlay),
            state: State::Usable {
                usable: vec![true; overlay.tiles.len()],
            },
        }
    }

    /// Why shortcuts are not used at all (`None` = usable, possibly with some stale tiles).
    pub fn rejected(&self) -> Option<Fallback> {
        match &self.state {
            State::Rejected(f) => Some(*f),
            State::Usable { .. } => None,
        }
    }

    pub fn stale_tile_count(&self) -> usize {
        match &self.state {
            State::Usable { usable } => usable.iter().filter(|u| !**u).count(),
            State::Rejected(_) => 0,
        }
    }

    /// Always the exact full-graph search, regardless of the overlay.
    pub fn exact(&self, src: &Snap, dst: &Snap) -> Result<Route, QueryError> {
        run(self.topo, self.weights, src, dst, None).map(|(r, _)| r)
    }

    pub fn route(&self, src: &Snap, dst: &Snap) -> Result<Answer, QueryError> {
        match (&self.state, self.overlay) {
            (State::Usable { usable }, Some(ov)) => {
                match run(self.topo, self.weights, src, dst, Some(Hier { overlay: ov, usable })) {
                    Ok((route, stats)) => Ok(Answer {
                        method: Method::Hierarchical {
                            local_tiles: stats.local_tiles,
                            stale_tiles: stats.stale_tiles,
                            shortcuts_used: stats.shortcuts_used,
                        },
                        route,
                        stats,
                    }),
                    Err(QueryError::Unpack(_)) => self.exact_answer(src, dst, Fallback::Unpack),
                    Err(e) => Err(e),
                }
            }
            (State::Rejected(why), _) => self.exact_answer(src, dst, *why),
            (State::Usable { .. }, None) => unreachable!("a usable state always has an overlay"),
        }
    }

    fn exact_answer(&self, src: &Snap, dst: &Snap, why: Fallback) -> Result<Answer, QueryError> {
        let (route, stats) = run(self.topo, self.weights, src, dst, None)?;
        Ok(Answer {
            route,
            method: Method::Exact(why),
            stats,
        })
    }
}
