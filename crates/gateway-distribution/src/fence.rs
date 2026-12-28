//! Fencing (C2 spec §6, C3 spec §10.3): what a node does with a verified
//! snapshot given its floor F (the active revision, or after a restart the
//! intact cache's revision) and whether a revision of this process serves.

use crate::envelope::RevisionKey;

pub const SOURCE_CHANGED: &str = "SOURCE_CHANGED";
pub const EPOCH_STALE: &str = "EPOCH_STALE";
pub const GENERATION_STALE: &str = "GENERATION_STALE";
pub const GENERATION_CONFLICT: &str = "GENERATION_CONFLICT";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fence {
    /// Go on to the capability check and the pipeline.
    Accept,
    /// Row 2a: accept a snapshot from another source while nothing serves
    /// (a moved node); log `source_changed`, the cache can no longer serve.
    Moved,
    /// Same revision as the serving one: ACK it without re-applying.
    Duplicate,
    /// NACK with this code; the floor stays.
    Reject(&'static str),
}

/// The §10.3 table, row by row.
pub fn decide(floor: Option<&RevisionKey>, serving: bool, incoming: &RevisionKey) -> Fence {
    let Some(floor) = floor else {
        return Fence::Accept; // 1
    };
    if incoming.source_id != floor.source_id {
        return if serving {
            Fence::Reject(SOURCE_CHANGED) // 2b
        } else {
            Fence::Moved // 2a
        };
    }
    if incoming.epoch < floor.epoch {
        return Fence::Reject(EPOCH_STALE); // 3
    }
    if incoming.epoch > floor.epoch {
        return Fence::Accept; // 4
    }
    match incoming.generation.cmp(&floor.generation) {
        std::cmp::Ordering::Less => Fence::Reject(GENERATION_STALE), // 5
        std::cmp::Ordering::Equal if incoming.payload_sha256 == floor.payload_sha256 => {
            if serving {
                // The bundle is part of the revision: same bytes with another
                // bundle is a conflict, not a duplicate.
                if incoming.secrets_sha256 == floor.secrets_sha256 {
                    Fence::Duplicate // 6a
                } else {
                    Fence::Reject(GENERATION_CONFLICT) // 6a, other bundle
                }
            } else {
                Fence::Accept // 6b
            }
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
            secrets_sha256: None,
        }
    }

    #[test]
    fn every_row_of_the_fencing_table() {
        let a = key("control-plane:a", 2, 10, 1);
        let rows = [
            (
                "1",
                None,
                true,
                key("control-plane:a", 1, 1, 9),
                Fence::Accept,
            ),
            (
                "2a",
                Some(&a),
                false,
                key("control-plane:b", 1, 1, 1),
                Fence::Moved,
            ),
            (
                "2b",
                Some(&a),
                true,
                key("control-plane:b", 2, 11, 1),
                Fence::Reject(SOURCE_CHANGED),
            ),
            (
                "3",
                Some(&a),
                false,
                key("control-plane:a", 1, 99, 1),
                Fence::Reject(EPOCH_STALE),
            ),
            (
                "4",
                Some(&a),
                true,
                key("control-plane:a", 3, 1, 5),
                Fence::Accept,
            ),
            (
                "5",
                Some(&a),
                false,
                key("control-plane:a", 2, 9, 1),
                Fence::Reject(GENERATION_STALE),
            ),
            (
                "6a",
                Some(&a),
                true,
                key("control-plane:a", 2, 10, 1),
                Fence::Duplicate,
            ),
            (
                "6b",
                Some(&a),
                false,
                key("control-plane:a", 2, 10, 1),
                Fence::Accept,
            ),
            (
                "7",
                Some(&a),
                false,
                key("control-plane:a", 2, 10, 2),
                Fence::Reject(GENERATION_CONFLICT),
            ),
            (
                "8",
                Some(&a),
                true,
                key("control-plane:a", 2, 11, 3),
                Fence::Accept,
            ),
        ];
        for (row, floor, serving, incoming, expected) in rows {
            assert_eq!(decide(floor, serving, &incoming), expected, "row {row}");
        }
    }

    /// Review A23: when several rows could apply, the first in table order
    /// decides.
    #[test]
    fn the_first_matching_row_wins_when_several_faults_combine() {
        let a = key("control-plane:a", 2, 10, 1);
        let cases = [
            // Other source and a lower epoch: the source row decides.
            (
                true,
                key("control-plane:b", 1, 1, 9),
                Fence::Reject(SOURCE_CHANGED),
            ),
            (false, key("control-plane:b", 1, 1, 9), Fence::Moved),
            // Lower epoch with a higher generation: the epoch decides.
            (
                true,
                key("control-plane:a", 1, 99, 9),
                Fence::Reject(EPOCH_STALE),
            ),
            // Higher epoch with a lower generation and another sha: accepted.
            (true, key("control-plane:a", 3, 1, 9), Fence::Accept),
            // Same generation, other sha, not serving: still a conflict.
            (
                false,
                key("control-plane:a", 2, 10, 9),
                Fence::Reject(GENERATION_CONFLICT),
            ),
        ];
        for (i, (serving, incoming, expected)) in cases.into_iter().enumerate() {
            assert_eq!(decide(Some(&a), serving, &incoming), expected, "case {i}");
        }
    }

    #[test]
    fn a_serving_duplicate_needs_the_same_bundle() {
        let floor = RevisionKey {
            secrets_sha256: Some([1; 32]),
            ..key("control-plane:a", 2, 10, 1)
        };
        let same = floor.clone();
        let other = RevisionKey {
            secrets_sha256: Some([2; 32]),
            ..floor.clone()
        };
        let none = RevisionKey {
            secrets_sha256: None,
            ..floor.clone()
        };
        assert_eq!(decide(Some(&floor), true, &same), Fence::Duplicate);
        assert_eq!(
            decide(Some(&floor), true, &other),
            Fence::Reject(GENERATION_CONFLICT)
        );
        assert_eq!(
            decide(Some(&floor), true, &none),
            Fence::Reject(GENERATION_CONFLICT)
        );
        // Not serving (a restart on the cache, which holds no bundle): accepted, the bundle is applied.
        assert_eq!(decide(Some(&none), false, &other), Fence::Accept);
    }
}
