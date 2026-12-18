//! Min-heap item with a total order `(cost, node)`, so Dijkstra is deterministic: the same inputs
//! pop in the same order on every run and every platform.

use std::cmp::Ordering;

#[derive(Clone, Copy, Debug)]
pub struct Item {
    pub cost: f64,
    pub node: u32,
}

impl PartialEq for Item {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}
impl Eq for Item {}
impl PartialOrd for Item {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}
impl Ord for Item {
    // Reversed, so `BinaryHeap` (a max-heap) pops the smallest cost, then the smallest node id.
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .cost
            .total_cmp(&self.cost)
            .then_with(|| other.node.cmp(&self.node))
    }
}

/// Indexed 4-ary min-heap over nodes `0..n` with decrease-key, ordered like `Item`: smallest cost, then
/// smallest node. It holds each node at most once, so Dijkstra pops no stale entries, and its pop order is
/// exactly that of a `BinaryHeap<Item>` with lazy deletion.
pub struct IndexedHeap {
    heap: Vec<(f64, u32)>,
    pos: Vec<u32>, // index in `heap`, or ABSENT
}

const ABSENT: u32 = u32::MAX;

#[inline]
fn before(a: (f64, u32), b: (f64, u32)) -> bool {
    match a.0.total_cmp(&b.0) {
        Ordering::Less => true,
        Ordering::Greater => false,
        Ordering::Equal => a.1 < b.1,
    }
}

impl IndexedHeap {
    pub fn new() -> Self {
        Self {
            heap: Vec::new(),
            pos: Vec::new(),
        }
    }

    /// Empty, for nodes `0..n`.
    pub fn reset(&mut self, n: usize) {
        self.heap.clear();
        self.pos.clear();
        self.pos.resize(n, ABSENT);
    }

    /// Empty, for nodes `0..n`, in O(queued) when it is already sized for `n` (a reused workspace): only the
    /// queued nodes' positions are cleared. Same state as `reset(n)`.
    pub fn clear(&mut self, n: usize) {
        if self.pos.len() != n {
            self.reset(n);
            return;
        }
        for &(_, node) in &self.heap {
            self.pos[node as usize] = ABSENT;
        }
        self.heap.clear();
    }

    /// Release the queue's storage beyond `keep` entries (it is empty or about to be cleared).
    pub fn shrink_queue(&mut self, keep: usize) {
        if self.heap.capacity() > keep {
            self.heap.shrink_to(keep);
        }
    }

    /// The queued nodes, in no particular order.
    pub fn nodes(&self) -> impl Iterator<Item = u32> + '_ {
        self.heap.iter().map(|&(_, node)| node)
    }

    #[inline]
    pub fn peek(&self) -> Option<(f64, u32)> {
        self.heap.first().copied()
    }

    /// Insert `node` with `cost`, or lower its cost if it is queued with a larger one.
    #[inline]
    pub fn push_or_decrease(&mut self, node: u32, cost: f64) {
        let at = self.pos[node as usize];
        let i = if at == ABSENT {
            self.heap.push((cost, node));
            self.heap.len() - 1
        } else {
            let i = at as usize;
            if !before((cost, node), self.heap[i]) {
                return;
            }
            self.heap[i] = (cost, node);
            i
        };
        self.sift_up(i);
    }

    #[inline]
    pub fn pop(&mut self) -> Option<(f64, u32)> {
        let top = *self.heap.first()?;
        self.pos[top.1 as usize] = ABSENT;
        let last = self.heap.pop().unwrap();
        if !self.heap.is_empty() {
            self.heap[0] = last;
            self.sift_down(0);
        }
        Some(top)
    }

    pub fn capacity_bytes(&self) -> usize {
        self.heap.capacity() * std::mem::size_of::<(f64, u32)>() + self.pos.capacity() * 4
    }

    #[inline]
    fn sift_up(&mut self, mut i: usize) {
        let item = self.heap[i];
        while i > 0 {
            let parent = (i - 1) / 4;
            let p = self.heap[parent];
            if !before(item, p) {
                break;
            }
            self.heap[i] = p;
            self.pos[p.1 as usize] = i as u32;
            i = parent;
        }
        self.heap[i] = item;
        self.pos[item.1 as usize] = i as u32;
    }

    #[inline]
    fn sift_down(&mut self, mut i: usize) {
        let item = self.heap[i];
        let n = self.heap.len();
        loop {
            let first = 4 * i + 1;
            if first >= n {
                break;
            }
            let mut best = first;
            let end = (first + 4).min(n);
            for c in first + 1..end {
                if before(self.heap[c], self.heap[best]) {
                    best = c;
                }
            }
            if !before(self.heap[best], item) {
                break;
            }
            self.heap[i] = self.heap[best];
            self.pos[self.heap[i].1 as usize] = i as u32;
            i = best;
        }
        self.heap[i] = item;
        self.pos[item.1 as usize] = i as u32;
    }
}

impl Default for IndexedHeap {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BinaryHeap;

    #[test]
    fn pops_cheapest_then_lowest_id() {
        let mut h = BinaryHeap::new();
        for (c, n) in [(2.0, 1), (1.0, 9), (1.0, 3), (3.0, 0)] {
            h.push(Item { cost: c, node: n });
        }
        let order: Vec<u32> = std::iter::from_fn(|| h.pop().map(|i| i.node)).collect();
        assert_eq!(order, vec![3, 9, 1, 0]);
    }

    /// Same pop sequence as a lazily deleted `BinaryHeap<Item>` under random pushes, decreases and pops.
    #[test]
    fn indexed_heap_matches_lazy_binary_heap() {
        let n = 200usize;
        let mut state = 12345u64;
        let mut rnd = || {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            state
        };
        let mut lazy = BinaryHeap::new();
        let mut dist = vec![f64::INFINITY; n];
        let mut done = vec![false; n];
        let mut ix = IndexedHeap::new();
        ix.reset(n);
        let mut a = Vec::new();
        let mut b = Vec::new();
        for _ in 0..5000 {
            if rnd() % 3 == 0 {
                let x = loop {
                    match lazy.pop() {
                        Some(Item { cost, node }) if !done[node as usize] && cost == dist[node as usize] => {
                            break Some((cost, node))
                        }
                        Some(_) => continue,
                        None => break None,
                    }
                };
                if let Some((_, node)) = x {
                    done[node as usize] = true;
                }
                a.push(x);
                b.push(ix.pop());
            } else {
                let node = (rnd() % n as u64) as u32;
                let cost = (rnd() % 50) as f64; // many ties
                if !done[node as usize] && cost < dist[node as usize] {
                    dist[node as usize] = cost;
                    lazy.push(Item { cost, node });
                    ix.push_or_decrease(node, cost);
                }
            }
        }
        assert_eq!(a, b);
    }
}
