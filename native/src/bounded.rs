//! Exact forward A* on the engine's CSR. The bridge supplies conservative ALT potentials
//! or null for bounded Dijkstra. Keep forward addition order; defer optimal ties to SciPy.

use crate::graph::clamp_arc;
use crate::heap::Item;
use std::collections::BinaryHeap;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice;

type Potential = [u16; 16];
const TIED: u32 = 1 << 31;
const FALLBACK: i32 = -1;

#[derive(Clone, Copy, Default)]
struct Label {
    cost: f64,
    parent: u32,
    stamp: u32,
}

#[derive(Default)]
struct Scratch {
    labels: Vec<Label>,
    generation: u32,
    queue: BinaryHeap<Item>,
}

#[repr(C)]
struct Endpoint {
    edge: u32,
    cost: f64,
    fraction: f64,
}

struct Graph<'a> {
    offsets: &'a [u32],
    targets: &'a [u32],
    weights: &'a [f64],
    potentials: Option<&'a [Potential]>,
    traffic: Option<(&'a Traffic, &'a [[f64; 4]])>,
}

#[repr(C)]
struct Traffic {
    features: *const [f64; 4],
    am: f64,
    pm: f64,
    direction: f64,
}

impl Graph<'_> {
    fn weight(&self, arc: usize, target: u32) -> f64 {
        let mut cost = self.weights[arc];
        if let Some((peak, features)) = self.traffic {
            let [free, density, inbound, falloff] = features[target as usize];
            let radial = peak.am * inbound - peak.pm * inbound;
            let factor = 1.0 + density * (peak.am + peak.pm + peak.direction * radial * falloff);
            cost += free * factor.clamp(0.8, 4.0);
        }
        clamp_arc(cost)
    }
}

#[repr(C)]
#[derive(Default)]
struct Answer {
    cost: f64,
    expansions: u64,
}

fn bound(potentials: Option<&[Potential]>, node: u32, goals: &[Endpoint]) -> f64 {
    let Some(table) = potentials else { return 0.0 };
    let here = &table[node as usize];
    let mut best = f64::INFINITY;
    for goal in goals {
        let there = &table[goal.edge as usize];
        let mut gap = 0;
        for index in 0..here.len() {
            gap = gap.max(there[index].saturating_sub(here[index]));
        }
        best = best.min((gap as f64 * 0.125 + goal.cost - 0.25).max(0.0));
    }
    best
}

impl Scratch {
    fn search(
        &mut self,
        graph: Graph<'_>,
        starts: &[Endpoint],
        goals: &[Endpoint],
        path: &mut [u32],
        answer: &mut Answer,
    ) -> i32 {
        let count = self.labels.len() as u32;
        self.generation += 1;
        if self.generation == TIED {
            self.labels.fill(Label::default());
            self.generation = 1;
        }
        let generation = self.generation;
        self.queue.clear();
        for (index, start) in starts.iter().enumerate() {
            self.queue.push(Item {
                node: count + index as u32,
                cost: start.cost,
            });
        }
        let mut end = None;
        let mut tied = false;
        answer.cost = f64::INFINITY;
        answer.expansions = 0;
        while let Some(item) = self.queue.pop() {
            if item.cost > answer.cost {
                break;
            }
            if item.cost > 10_000_000.0 {
                return FALLBACK;
            }
            let (edge, cost, fraction) = if item.node >= count {
                let start = &starts[(item.node - count) as usize];
                (start.edge, start.cost, start.fraction)
            } else {
                let cost = self.labels[item.node as usize].cost;
                if item.cost > cost + bound(graph.potentials, item.node, goals) {
                    continue;
                }
                (item.node, cost, 0.0)
            };
            answer.expansions += 1;
            for goal in goals {
                if edge == goal.edge && fraction <= goal.fraction {
                    let total = cost + goal.cost;
                    if total < answer.cost {
                        answer.cost = total;
                        end = Some(item.node);
                        tied = false;
                    } else if total == answer.cost && end != Some(item.node) {
                        tied = true;
                    }
                }
            }
            for arc in graph.offsets[edge as usize]..graph.offsets[edge as usize + 1] {
                let target = graph.targets[arc as usize];
                let next = cost + graph.weight(arc as usize, target);
                if !next.is_finite() || next > answer.cost {
                    continue;
                }
                let label = &mut self.labels[target as usize];
                if label.stamp & !TIED == generation && next >= label.cost {
                    if next == label.cost && label.parent != item.node {
                        label.stamp |= TIED;
                    }
                    continue;
                }
                let priority = next + bound(graph.potentials, target, goals);
                if priority <= answer.cost {
                    *label = Label {
                        cost: next,
                        parent: item.node,
                        stamp: generation,
                    };
                    self.queue.push(Item {
                        node: target,
                        cost: priority,
                    });
                }
            }
        }
        let Some(mut node) = end else { return 0 };
        if tied || answer.cost > 10_000_000.0 {
            return FALLBACK;
        }
        for index in 0..path.len() {
            if node >= count {
                path[index] = starts[(node - count) as usize].edge;
                path[..=index].reverse();
                return (index + 1) as i32;
            }
            let label = self.labels[node as usize];
            if label.stamp != generation {
                return FALLBACK;
            }
            path[index] = node;
            node = label.parent;
        }
        FALLBACK
    }
}

#[no_mangle]
extern "C" fn opennav_scratch_v1(count: u32) -> *mut Scratch {
    if count == 0 || count > 10_000_000 {
        return std::ptr::null_mut();
    }
    Box::into_raw(Box::new(Scratch {
        labels: vec![Label::default(); count as usize],
        ..Scratch::default()
    }))
}

/// Safety: release the unique handle returned by opennav_scratch_v1 exactly once.
#[no_mangle]
unsafe extern "C" fn opennav_free_v1(scratch: *mut Scratch) {
    drop(Box::from_raw(scratch));
}

/// Safety: caller holds exclusive scratch/output, plus contiguous, aligned immutable CSR,
/// optional count x 16 potentials, and endpoint slices of the declared sizes for this call.
/// Returns path length, zero for unreachable, negative for the Python exact fallback.
#[no_mangle]
unsafe extern "C" fn opennav_search_v2(
    scratch: *mut Scratch,
    offsets: *const u32,
    targets: *const u32,
    weights: *const f64,
    arcs: usize,
    potentials: *const Potential,
    traffic: *const Traffic,
    starts: *const Endpoint,
    start_count: usize,
    goals: *const Endpoint,
    goal_count: usize,
    path: *mut u32,
    capacity: usize,
    answer: *mut Answer,
) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let scratch = &mut *scratch;
        let count = scratch.labels.len();
        let graph = Graph {
            offsets: slice::from_raw_parts(offsets, count + 1),
            targets: slice::from_raw_parts(targets, arcs),
            weights: slice::from_raw_parts(weights, arcs),
            potentials: (!potentials.is_null()).then(|| slice::from_raw_parts(potentials, count)),
            traffic: traffic
                .as_ref()
                .map(|peak| (peak, slice::from_raw_parts(peak.features, count))),
        };
        scratch.search(
            graph,
            slice::from_raw_parts(starts, start_count),
            slice::from_raw_parts(goals, goal_count),
            slice::from_raw_parts_mut(path, capacity),
            &mut *answer,
        )
    }))
    .unwrap_or(FALLBACK)
}
