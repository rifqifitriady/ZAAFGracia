use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use arc_swap::ArcSwapOption;

/// Most allowed sets `next_index_among` keeps a rotation for; the oldest is
/// dropped beyond it.
const MAX_ROTATIONS: usize = 32;

/// Lock-free weighted round-robin over a fixed list of weights.
///
/// Request `n` goes to the item whose cumulative weight range contains
/// `n mod total`, so over any window of `total` requests each item is chosen
/// exactly `weight` times.
#[derive(Debug)]
pub struct WeightedCursor {
    cumulative: Vec<u64>,
    next: AtomicU64,
    /// One rotation per allowed set seen by `next_index_among`, newest
    /// last; `None` until the first such pick.
    rotations: ArcSwapOption<Vec<Arc<Rotation>>>,
    /// Serialises adding a rotation (rare: an allowed set seen first).
    adding: Mutex<()>,
}

/// The rotation of one allowed set: the same round-robin as the main one,
/// over the allowed items only, on its own counter.
#[derive(Debug)]
struct Rotation {
    allowed: Box<[bool]>,
    /// `(item index, cumulative weight)` over the allowed items; non-empty.
    cumulative: Box<[(usize, u64)]>,
    next: AtomicU64,
}

impl Rotation {
    fn new(cumulative: &[u64], allowed: &[bool]) -> Self {
        let mut total = 0;
        let items = cumulative
            .iter()
            .enumerate()
            .filter(|&(i, _)| allowed[i])
            .map(|(i, &c)| {
                total += c - if i == 0 { 0 } else { cumulative[i - 1] };
                (i, total)
            })
            .collect();
        Self {
            allowed: allowed.into(),
            cumulative: items,
            next: AtomicU64::new(0),
        }
    }

    fn next_index(&self) -> usize {
        let total = self.cumulative.last().expect("non-empty").1;
        let n = self.next.fetch_add(1, Ordering::Relaxed) % total;
        let k = self.cumulative.partition_point(|&(_, c)| c <= n);
        self.cumulative[k].0
    }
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
            rotations: ArcSwapOption::empty(),
            adding: Mutex::new(()),
        }
    }

    pub fn next_index(&self) -> usize {
        let total = *self.cumulative.last().expect("non-empty");
        let n = self.next.fetch_add(1, Ordering::Relaxed) % total;
        self.cumulative.partition_point(|&c| c <= n)
    }

    /// Like `next_index`, over only the items whose `allowed` flag is set
    /// (same length as the weights), with the weights renormalised over
    /// them; `None` when none is allowed. E3: a route skipping backends that
    /// have no usable endpoint.
    ///
    /// Each allowed set has its own rotation and counter, apart from the
    /// main one and from every other set's. So for every allowed set, any
    /// `total` consecutive picks made with that set choose each of its items
    /// exactly `weight` times, however picks with other sets interleave
    /// (a single shared counter makes interleaved sets alias: review I1).
    /// A set that comes back, say once a backend fails again, resumes its
    /// rotation where it stopped rather than restarting at its first item,
    /// so its long-run shares stay exact. The rotations live as long as the
    /// cursor (one generation); at most `MAX_ROTATIONS` sets are kept and
    /// the oldest is dropped beyond that, restarting that set if it returns.
    /// Steady state is lock-free: one atomic load and one counter increment.
    pub fn next_index_among(&self, allowed: &[bool]) -> Option<usize> {
        assert_eq!(allowed.len(), self.cumulative.len(), "one flag per item");
        if !allowed.contains(&true) {
            return None;
        }
        if let Some(index) = self.next_in(allowed) {
            return Some(index);
        }
        Some(self.add(allowed).next_index())
    }

    /// The next index of `allowed`'s rotation, if it has one. The view of
    /// the rotations is a guard: no reference count changes.
    fn next_in(&self, allowed: &[bool]) -> Option<usize> {
        let rotations = self.rotations.load();
        let rotation = rotations
            .as_ref()?
            .iter()
            .find(|r| *r.allowed == *allowed)?;
        Some(rotation.next_index())
    }

    fn add(&self, allowed: &[bool]) -> Arc<Rotation> {
        let _adding = self.adding.lock().unwrap_or_else(|e| e.into_inner());
        // Another thread may have added it while this one waited.
        if let Some(rotation) = self
            .rotations
            .load()
            .as_ref()
            .and_then(|r| r.iter().find(|r| *r.allowed == *allowed).cloned())
        {
            return rotation;
        }
        let mut rotations: Vec<Arc<Rotation>> = self
            .rotations
            .load()
            .as_deref()
            .cloned()
            .unwrap_or_default();
        if rotations.len() == MAX_ROTATIONS {
            rotations.remove(0);
        }
        let rotation = Arc::new(Rotation::new(&self.cumulative, allowed));
        rotations.push(Arc::clone(&rotation));
        self.rotations.store(Some(Arc::new(rotations)));
        rotation
    }

    #[cfg(test)]
    fn rotations(&self) -> usize {
        self.rotations.load().as_ref().map_or(0, |r| r.len())
    }
}

#[cfg(test)]
mod tests {
    use super::{MAX_ROTATIONS, WeightedCursor};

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

    #[test]
    fn each_allowed_set_keeps_its_own_rotation_when_sets_interleave() {
        // One shared counter would give `[false, false, true, true]` only
        // the even positions here, so always item 2 (review I1).
        let cursor = WeightedCursor::new([1, 1, 1, 1]);
        let narrow = [false, false, true, true];
        let wide = [true, false, true, true];
        let mut from_narrow = Vec::new();
        let mut from_wide = Vec::new();
        for _ in 0..6 {
            from_narrow.push(cursor.next_index_among(&narrow).unwrap());
            from_wide.push(cursor.next_index_among(&wide).unwrap());
        }
        assert_eq!(from_narrow, [2, 3, 2, 3, 2, 3]);
        assert_eq!(from_wide, [0, 2, 3, 0, 2, 3]);
    }

    #[test]
    fn a_set_that_comes_back_resumes_its_rotation() {
        let cursor = WeightedCursor::new([1, 2, 1]);
        let set = [true, true, false];
        let first: Vec<_> = (0..2)
            .map(|_| cursor.next_index_among(&set).unwrap())
            .collect();
        assert_eq!(first, [0, 1]);
        // Other sets in between do not move this one.
        for _ in 0..5 {
            cursor.next_index_among(&[false, true, true]).unwrap();
        }
        assert_eq!(cursor.next_index_among(&set), Some(1));
        assert_eq!(cursor.next_index_among(&set), Some(0));
    }

    #[test]
    fn the_number_of_kept_rotations_is_bounded() {
        let cursor = WeightedCursor::new([1; 8]);
        for mask in 1u32..256 {
            let allowed: Vec<bool> = (0..8).map(|i| mask & (1 << i) != 0).collect();
            let picked = cursor.next_index_among(&allowed).unwrap();
            assert!(allowed[picked]);
        }
        assert_eq!(cursor.rotations(), MAX_ROTATIONS);
    }
}
