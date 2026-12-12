//! Exact label-correcting search on borrowed #57 tile pages. Each queue belongs to
//! the tile that owns the *next turn*, not necessarily the current directed edge.
//! A sweep drains that queue with local Dijkstra. A cheaper arrival from another
//! tile reopens the state; only the global minimum can certify termination.

use crate::heap::Item;
use std::collections::BinaryHeap;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;

const NONE: u32 = u32::MAX;
const INVALID: i32 = -1;
const LIMIT: i32 = -2;
const UNREACHABLE: i32 = -3;
const BOUND_ROUNDING_SLACK: f64 = 1e-5;

#[repr(C)]
#[derive(Clone, Copy, PartialEq, Eq)]
struct Edge {
    tile: u32,
    local: u32,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Endpoint {
    edge: Edge,
    head: u32,
    slot: u32,
    fraction: f64,
    seconds: f64,
}

#[repr(C)]
struct Page {
    tile: u32,
    edges: u32,
    slots: u32,
    arcs: u32,
    offsets: *const i64,
    outgoing: *const u32,
    weights: *const f64,
    heads: *const u32,
    slots_at_head: *const u32,
}

#[repr(C)]
#[derive(Clone, Copy)]
struct Step {
    edge: Edge,
    slot: u32,
}

#[repr(C)]
struct Report {
    next: u32,
    states: u32,
    expansions: u64,
    cost: f64,
    path: *const Step,
    length: usize,
}

#[derive(Default)]
struct Work {
    queue: BinaryHeap<Item>,
    ids: Vec<u32>,
    edges: usize,
    remaining: Vec<f64>,
    minimum: Option<f64>,
}

struct Label {
    cost: f64,
    parent: u32,
    step: Step,
}

struct Query {
    work: Vec<Work>,
    labels: Vec<Label>,
    targets: Vec<Endpoint>,
    offset: f64,
    limit: u32,
    expansions: u64,
    best: f64,
    last: u32,
    path: Vec<Step>,
}

impl Query {
    fn create(tiles: u32, limit: u32, starts: &[Endpoint], targets: &[Endpoint]) -> Result<Self, i32> {
        if starts.is_empty() || targets.is_empty() {
            return Err(INVALID);
        }
        let mut query = Self {
            work: (0..tiles).map(|_| Work::default()).collect(),
            labels: Vec::new(),
            targets: targets.to_vec(),
            offset: targets.iter().map(|end| end.seconds).fold(0.0, f64::max) + 1.0,
            limit,
            expansions: 0,
            best: f64::INFINITY,
            last: NONE,
            path: Vec::new(),
        };
        for start in starts {
            let cost = ((1.0 - start.fraction) * start.seconds).max(1e-6);
            let step = Step {
                edge: start.edge,
                slot: start.slot,
            };
            query.push(
                NONE,
                Label {
                    cost,
                    parent: NONE,
                    step,
                },
                start.head,
                start.fraction,
            )?;
        }
        Ok(query)
    }

    fn push(&mut self, id: u32, label: Label, head: u32, start_fraction: f64) -> Result<u32, i32> {
        let Label { cost, step, .. } = label;
        let node = if id == NONE {
            if self.labels.len() >= self.limit as usize {
                return Err(LIMIT);
            }
            let index = self.labels.len() as u32;
            self.labels.push(label);
            index
        } else {
            self.labels[id as usize] = label;
            id
        };
        for end in &self.targets {
            if step.edge == end.edge && end.fraction >= start_fraction {
                let total = cost + (self.offset - (1.0 - end.fraction) * end.seconds).max(1e-6);
                if total < self.best {
                    self.best = total;
                    self.last = node;
                }
            }
        }
        if step.slot != NONE {
            let work = self.work.get_mut(head as usize).ok_or(INVALID)?;
            let bound = if head == step.edge.tile || work.remaining.is_empty() {
                cost
            } else {
                let ghost = (step.slot as usize).checked_sub(work.edges).ok_or(INVALID)?;
                let remaining = *work.remaining.get(ghost).ok_or(INVALID)?;
                cost.max((cost + remaining) * (1.0 - BOUND_ROUNDING_SLACK))
            };
            if bound < self.best {
                work.minimum = Some(work.minimum.unwrap_or(f64::INFINITY).min(bound));
                work.queue.push(Item { cost, node });
            }
        }
        Ok(node)
    }

    fn next(&self) -> Option<u32> {
        self.work
            .iter()
            .enumerate()
            .filter_map(|(tile, work)| {
                let cost = work.minimum?;
                (cost < self.best).then_some(Item {
                    cost,
                    node: tile as u32,
                })
            })
            .max()
            .map(|item| item.node)
    }

    unsafe fn sweep(&mut self, page: &Page) -> Result<(), i32> {
        let tile = page.tile as usize;
        let edges = page.edges as usize;
        let work = self.work.get_mut(tile).ok_or(INVALID)?;
        let mut ids = std::mem::take(&mut work.ids);
        if ids.is_empty() {
            ids.resize(edges, NONE);
        } else if ids.len() != edges {
            return Err(INVALID);
        }
        let offsets = slice::from_raw_parts(page.offsets, page.slots as usize + 1);
        let outgoing = slice::from_raw_parts(page.outgoing, page.arcs as usize);
        let weights = slice::from_raw_parts(page.weights, page.arcs as usize);
        let heads = slice::from_raw_parts(page.heads, edges);
        let slots = slice::from_raw_parts(page.slots_at_head, edges);
        while let Some(item) = self.work[tile].queue.pop() {
            if item.cost >= self.best {
                self.work[tile].queue.clear();
                break;
            }
            let current = &self.labels[item.node as usize];
            if item.cost != current.cost {
                continue;
            }
            self.expansions += 1;
            let slot = current.step.slot as usize;
            let bounds = offsets.get(slot..=slot + 1).ok_or(INVALID)?;
            let range = bounds[0] as usize..bounds[1] as usize;
            let outs = outgoing.get(range.clone()).ok_or(INVALID)?;
            for (&local, &weight) in outs.iter().zip(&weights[range]) {
                let index = local as usize;
                let id = *ids.get(index).ok_or(INVALID)?;
                let cost = item.cost + weight;
                if cost >= self.best || (id != NONE && cost >= self.labels[id as usize].cost) {
                    continue;
                }
                let step = Step {
                    edge: Edge { tile: page.tile, local },
                    slot: slots[index],
                };
                let label = Label {
                    cost,
                    parent: item.node,
                    step,
                };
                ids[index] = self.push(id, label, heads[index], 0.0)?;
            }
        }
        self.work[tile].ids = ids;
        self.work[tile].minimum = None;
        Ok(())
    }

    fn report(&mut self, report: &mut Report) -> Result<(), i32> {
        report.states = self.labels.len() as u32;
        report.expansions = self.expansions;
        if let Some(tile) = self.next() {
            report.next = tile;
            return Ok(());
        }
        if self.last == NONE {
            return Err(UNREACHABLE);
        }
        let mut node = self.last;
        while node != NONE {
            let label = &self.labels[node as usize];
            self.path.push(label.step);
            node = label.parent;
        }
        self.path.reverse();
        report.next = NONE;
        report.cost = self.best - self.offset;
        report.path = self.path.as_ptr();
        report.length = self.path.len();
        Ok(())
    }
}

fn status(call: impl FnOnce() -> Result<(), i32>) -> i32 {
    catch_unwind(AssertUnwindSafe(call))
        .unwrap_or(Err(INVALID))
        .err()
        .unwrap_or(0)
}

/// # Safety
/// Borrowed endpoint arrays must match their lengths. Write a new handle only on success.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_begin_v1(
    tiles: u32,
    limit: u32,
    starts: *const Endpoint,
    n_starts: usize,
    targets: *const Endpoint,
    n_targets: usize,
    handle: *mut *mut Query,
    report: *mut Report,
) -> i32 {
    status(|| {
        let mut query = Query::create(
            tiles,
            limit,
            slice::from_raw_parts(starts, n_starts),
            slice::from_raw_parts(targets, n_targets),
        )?;
        query.report(&mut *report)?;
        *handle = Box::into_raw(Box::new(query));
        Ok(())
    })
}

#[no_mangle]
unsafe extern "C" fn opennav_tiles_bounds_v1(
    handle: *mut Query,
    sizes: *const [u32; 2],
    tiles: usize,
    bounds: *const f64,
    ghosts: usize,
) -> i32 {
    status(|| {
        let query = &mut *handle;
        if tiles != query.work.len() {
            return Err(INVALID);
        }
        let mut remaining = slice::from_raw_parts(bounds, ghosts);
        for (work, &[edges, count]) in query.work.iter_mut().zip(slice::from_raw_parts(sizes, tiles)) {
            let count = count as usize;
            if count > remaining.len() {
                return Err(INVALID);
            }
            work.edges = edges as usize;
            work.remaining = remaining[..count].to_vec();
            remaining = &remaining[count..];
        }
        if !remaining.is_empty() {
            return Err(INVALID);
        }
        Ok(())
    })
}

/// # Safety
/// Exclusive live handle, writable report, aligned native arrays of the stated lengths
/// valid until return. On error discard the handle. Path is valid until free.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_step_v1(handle: *mut Query, page: *const Page, report: *mut Report) -> i32 {
    status(|| {
        let query = &mut *handle;
        query.sweep(&*page)?;
        query.report(&mut *report)
    })
}

/// # Safety
/// Release a successful begin handle exactly once.
#[no_mangle]
unsafe extern "C" fn opennav_tiles_free_v1(handle: *mut Query) {
    drop(Box::from_raw(handle));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn later_cross_tile_arrival_reopens_the_target() {
        let source = Endpoint {
            edge: Edge { tile: 0, local: 0 },
            head: 0,
            slot: 0,
            fraction: 0.0,
            seconds: 1.0,
        };
        let target = Endpoint {
            edge: Edge { tile: 0, local: 1 },
            slot: NONE,
            fraction: 1.0,
            ..source
        };
        let mut query = Query::create(2, 4, &[source], &[target]).unwrap();
        let visit = |query: &mut Query,
                     tile,
                     offsets: &[i64],
                     outgoing: &[u32],
                     weights: &[f64],
                     heads: &[u32],
                     slots: &[u32]| {
            assert_eq!(heads.len(), slots.len());
            assert_eq!(outgoing.len(), weights.len());
            let page = Page {
                tile,
                edges: heads.len() as u32,
                slots: offsets.len() as u32 - 1,
                arcs: outgoing.len() as u32,
                offsets: offsets.as_ptr(),
                outgoing: outgoing.as_ptr(),
                weights: weights.as_ptr(),
                heads: heads.as_ptr(),
                slots_at_head: slots.as_ptr(),
            };
            unsafe { query.sweep(&page).unwrap() };
        };
        let first = |query: &mut Query| {
            visit(
                query,
                0,
                &[0, 2, 2, 2, 3],
                &[1, 2, 1],
                &[10.0, 1.0, 1.0],
                &[0, 0, 1],
                &[0, NONE, 1],
            )
        };
        first(&mut query);
        assert_eq!(query.best - query.offset, 11.0);
        assert_eq!(query.next(), Some(1));
        visit(&mut query, 1, &[0, 0, 1], &[0], &[1.0], &[0], &[3]);
        assert_eq!(query.next(), Some(0));
        first(&mut query);
        assert_eq!(query.next(), None);
        assert_eq!(query.best - query.offset, 4.0);
    }
}
