//! The `(id, version)` pairs this process has applied, with the digest of
//! their value (spec 9.3 `SECRET_REUSED`: an id and version are never reused
//! for other content). Values are not kept; only digests.

use std::collections::{HashMap, VecDeque};

use gateway_config::{SECRET_REUSED, SecretBundle};
use gateway_distribution::ApplyFailure;

const CAP: usize = 1024;

#[derive(Default)]
pub(crate) struct HeldPins {
    digests: HashMap<(String, String), [u8; 32]>,
    order: VecDeque<(String, String)>,
}

impl HeldPins {
    /// The first entry of `bundle` whose id and version this process already
    /// applied with another digest.
    pub(crate) fn check(&self, bundle: &SecretBundle) -> Option<ApplyFailure> {
        bundle.iter().find_map(|entry| {
            let held = self
                .digests
                .get(&(entry.id.clone(), entry.version.clone()))?;
            (held != &entry.sha256).then(|| {
                ApplyFailure::new(
                    SECRET_REUSED,
                    format!("/secrets/{}", entry.id),
                    "this secret id and version were applied before with other content",
                )
            })
        })
    }

    /// Remembers the pins of an applied bundle; the oldest are forgotten
    /// beyond the cap (a forgotten pair can be reused only after 1024 others).
    pub(crate) fn record(&mut self, bundle: &SecretBundle) {
        for entry in bundle.iter() {
            let key = (entry.id.clone(), entry.version.clone());
            if self.digests.insert(key.clone(), entry.sha256).is_none() {
                self.order.push_back(key);
            }
        }
        while self.order.len() > CAP {
            if let Some(old) = self.order.pop_front() {
                self.digests.remove(&old);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{Secret, SecretEntry};

    fn bundle(id: &str, version: &str, digest: u8) -> SecretBundle {
        SecretBundle::from_entries(vec![SecretEntry {
            id: id.into(),
            version: version.into(),
            media_type: "application/x-pem-file".into(),
            sha256: [digest; 32],
            value: Secret::new(b"fake".to_vec()),
        }])
        .unwrap()
    }

    #[test]
    fn the_same_content_again_is_fine_other_content_is_reuse() {
        let mut pins = HeldPins::default();
        assert!(pins.check(&bundle("edge-cert", "1", 1)).is_none());
        pins.record(&bundle("edge-cert", "1", 1));
        assert!(pins.check(&bundle("edge-cert", "1", 1)).is_none());
        assert!(
            pins.check(&bundle("edge-cert", "2", 9)).is_none(),
            "a new version is not reuse"
        );
        let failure = pins.check(&bundle("edge-cert", "1", 2)).unwrap();
        assert_eq!(
            (failure.code.as_str(), failure.pointer.as_str()),
            ("SECRET_REUSED", "/secrets/edge-cert")
        );
    }

    #[test]
    fn the_oldest_pins_are_forgotten_beyond_the_cap() {
        let mut pins = HeldPins::default();
        for i in 0..(CAP + 5) {
            pins.record(&bundle("edge-cert", &i.to_string(), 1));
        }
        assert_eq!(pins.digests.len(), CAP);
        assert!(
            pins.check(&bundle("edge-cert", "0", 2)).is_none(),
            "forgotten"
        );
        assert!(
            pins.check(&bundle("edge-cert", &(CAP + 4).to_string(), 2))
                .is_some()
        );
    }

    #[test]
    fn a_second_record_of_the_same_pair_does_not_grow_the_order() {
        let mut pins = HeldPins::default();
        pins.record(&bundle("edge-cert", "1", 1));
        pins.record(&bundle("edge-cert", "1", 1));
        assert_eq!(pins.order.len(), 1);
    }
}
