use std::sync::atomic::{AtomicU64, Ordering};

/// Lock-free weighted round-robin over a fixed list of weights.
///
/// Request `n` goes to the item whose cumulative weight range contains
/// `n mod total`, so over any window of `total` requests each item is chosen
/// exactly `weight` times.
#[derive(Debug)]
pub struct WeightedCursor {
    cumulative: Vec<u64>,
    next: AtomicU64,
}

impl WeightedCursor {
    /// `weights` must be non-empty and every weight at least 1; compiled
    /// configurations guarantee both.
    pub fn new(weights: impl IntoIterator<Item = u64>) -> Self {
        let mut total = 0;
        let cumulative = weights
            .into_iter()
            .map(|w| {
                total += w.max(1);
                total
            })
            .collect::<Vec<_>>();
        assert!(
            !cumulative.is_empty(),
            "weighted cursor needs at least one item"
        );
        Self {
            cumulative,
            next: AtomicU64::new(0),
        }
    }

    pub fn next_index(&self) -> usize {
        let total = *self.cumulative.last().expect("non-empty");
        let n = self.next.fetch_add(1, Ordering::Relaxed) % total;
        self.cumulative.partition_point(|&c| c <= n)
    }
}

#[cfg(test)]
mod tests {
    use super::WeightedCursor;

    fn take(cursor: &WeightedCursor, n: usize) -> Vec<usize> {
        (0..n).map(|_| cursor.next_index()).collect()
    }

    #[test]
    fn equal_weights_alternate() {
        assert_eq!(take(&WeightedCursor::new([1, 1]), 4), [0, 1, 0, 1]);
    }

    #[test]
    fn weights_set_the_share() {
        assert_eq!(
            take(&WeightedCursor::new([3, 1]), 8),
            [0, 0, 0, 1, 0, 0, 0, 1]
        );
    }

    #[test]
    fn single_item_always_wins() {
        assert_eq!(take(&WeightedCursor::new([5]), 3), [0, 0, 0]);
    }
}
