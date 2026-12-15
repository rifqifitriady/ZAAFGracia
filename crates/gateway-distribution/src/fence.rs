//! Fencing (spec §6): what a node does with a verified snapshot given its
//! active revision. The active revision lives in memory only (C3 persists it).

use crate::envelope::RevisionKey;

pub const SOURCE_CHANGED: &str = "SOURCE_CHANGED";
pub const EPOCH_STALE: &str = "EPOCH_STALE";
pub const GENERATION_STALE: &str = "GENERATION_STALE";
pub const GENERATION_CONFLICT: &str = "GENERATION_CONFLICT";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fence {
    /// Go on to the capability check and the pipeline.
    Accept,
    /// Same revision as the active one: ACK it without re-applying.
    Duplicate,
    /// NACK with this code; the active revision stays.
    Reject(&'static str),
}

/// The §6 table, row by row.
pub fn decide(active: Option<&RevisionKey>, incoming: &RevisionKey) -> Fence {
    let Some(active) = active else {
        return Fence::Accept; // 1
    };
    if incoming.source_id != active.source_id {
        return Fence::Reject(SOURCE_CHANGED); // 2
    }
    if incoming.epoch < active.epoch {
        return Fence::Reject(EPOCH_STALE); // 3
    }
    if incoming.epoch > active.epoch {
        return Fence::Accept; // 4
    }
    match incoming.generation.cmp(&active.generation) {
        std::cmp::Ordering::Less => Fence::Reject(GENERATION_STALE), // 5
        std::cmp::Ordering::Equal if incoming.payload_sha256 == active.payload_sha256 => {
            Fence::Duplicate // 6
        }
        std::cmp::Ordering::Equal => Fence::Reject(GENERATION_CONFLICT), // 7
        std::cmp::Ordering::Greater => Fence::Accept,                    // 8
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key(source: &str, epoch: u64, generation: u64, sha: u8) -> RevisionKey {
        RevisionKey {
            source_id: source.into(),
            epoch,
            generation,
            snapshot_id: format!("s/{epoch}/{generation}"),
            payload_sha256: [sha; 32],
        }
    }

    #[test]
    fn every_row_of_the_fencing_table() {
        let a = key("control-plane:a", 2, 10, 1);
        let rows = [
            (None, key("control-plane:a", 1, 1, 9), Fence::Accept),
            (
                Some(&a),
                key("control-plane:b", 2, 11, 1),
                Fence::Reject(SOURCE_CHANGED),
            ),
            (
                Some(&a),
                key("control-plane:a", 1, 99, 1),
                Fence::Reject(EPOCH_STALE),
            ),
            (Some(&a), key("control-plane:a", 3, 1, 5), Fence::Accept),
            (
                Some(&a),
                key("control-plane:a", 2, 9, 1),
                Fence::Reject(GENERATION_STALE),
            ),
            (Some(&a), key("control-plane:a", 2, 10, 1), Fence::Duplicate),
            (
                Some(&a),
                key("control-plane:a", 2, 10, 2),
                Fence::Reject(GENERATION_CONFLICT),
            ),
            (Some(&a), key("control-plane:a", 2, 11, 3), Fence::Accept),
        ];
        for (i, (active, incoming, expected)) in rows.into_iter().enumerate() {
            assert_eq!(decide(active, &incoming), expected, "row {}", i + 1);
        }
    }
}
