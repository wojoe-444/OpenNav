//! Prototype for #58 (part of #52, design in `docs/national-tiles.md` sections 4 and 7):
//! turn-aware hierarchical shortcuts with an exact fallback.
//!
//! The state space is the **line graph** the Python engine searches: one state per directed edge,
//! one arc per allowed turn `(e_in -> e_out)`, arc weight `turn routing cost + time(e_out)`. On
//! top of a partition of the edges into tiles it builds a customizable overlay (CRP style):
//! per tile, the shortest in-tile cost from every *entry portal* to every *exit portal*. A query
//! then runs Dijkstra with original arcs in the tiles holding the trip's endpoints (and in any
//! tile whose shortcuts are not valid) and with shortcuts everywhere else, and unpacks the result
//! into real edges, from which distance and ETA are computed exactly like the Python oracle
//! (`opennav.engine.summary.route_summary`, #55).
//!
//! **External consumers: use [`api`]** (stable, versioned by `api::API_VERSION`; see
//! `native/api.md`). The other modules are prototype internals.
//!
//! Nothing here is wired into the production engine; see `native/README.md` for gates and status.
//! The separate opt-in `bounded` kernel accepts the live engine's line graph and reuses scratch.

pub mod api;
mod bounded;
mod bounds;
mod chunks;
pub mod fixture;
pub mod graph;
pub mod hash;
pub mod heap;
pub mod overlay;
pub mod parity;
pub mod partition;
pub mod router;
pub mod search;
pub mod snap;
mod tiled;
mod transit;

pub use graph::{Mismatch, Topology, Weights, WeightsKey};
pub use overlay::Overlay;
pub use partition::Partition;
pub use router::{Answer, Fallback, Method, Router};
pub use search::{QueryError, Route, Snap};
