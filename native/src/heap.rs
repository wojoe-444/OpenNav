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
}
