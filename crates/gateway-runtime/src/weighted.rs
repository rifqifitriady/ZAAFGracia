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
    /// Counter of `next_index_among`, kept apart so fallback picks neither
    /// shift nor alias the main rotation.
    among: AtomicU64,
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
            among: AtomicU64::new(0),
        }
    }

    pub fn next_index(&self) -> usize {
        let total = *self.cumulative.last().expect("non-empty");
        let n = self.next.fetch_add(1, Ordering::Relaxed) % total;
        self.cumulative.partition_point(|&c| c <= n)
    }

    /// Like `next_index`, over only the items whose `allowed` flag is set
    /// (same length as the weights), with the weights renormalised over
    /// them; `None` when none is allowed. E3: a route skipping a backend
    /// that has no usable endpoint.
    pub fn next_index_among(&self, allowed: &[bool]) -> Option<usize> {
        // Allocates, but only on the fallback path (a backend was skipped).
        let weights: Vec<(usize, u64)> = self
            .cumulative
            .iter()
            .enumerate()
            .filter(|&(i, _)| allowed[i])
            .map(|(i, &c)| (i, c - if i == 0 { 0 } else { self.cumulative[i - 1] }))
            .collect();
        let total: u64 = weights.iter().map(|&(_, w)| w).sum();
        if total == 0 {
            return None;
        }
        let mut n = self.among.fetch_add(1, Ordering::Relaxed) % total;
        for (i, w) in weights {
            if n < w {
                return Some(i);
            }
            n -= w;
        }
        None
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

    #[test]
    fn among_skips_disallowed_items_and_renormalises_on_its_own_counter() {
        let cursor = WeightedCursor::new([1, 1, 2]);
        let picks: Vec<_> = (0..6)
            .map(|_| cursor.next_index_among(&[false, true, true]).unwrap())
            .collect();
        assert_eq!(picks, [1, 2, 2, 1, 2, 2]);
        assert_eq!(cursor.next_index_among(&[false, false, false]), None);
        // The main rotation did not move.
        assert_eq!(take(&cursor, 4), [0, 1, 2, 2]);
    }
}
