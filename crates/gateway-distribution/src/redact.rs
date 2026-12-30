//! `Debug` for the generated `SecretMaterial` and `VerifierKey`. The generator
//! is told to skip the derived `Debug` (`tools/proto-gen`), because the
//! derived one prints the bytes. These print what an operator needs to find a
//! secret and never the bytes.

use std::fmt;

use crate::proto;

impl fmt::Debug for proto::SecretMaterial {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SecretMaterial")
            .field("secret_id", &self.secret_id)
            .field("version", &self.version)
            .field("media_type", &self.media_type)
            .field(
                "value",
                &format_args!("[redacted; {} bytes]", self.value.len()),
            )
            .field("sha256", &format_args!("[{} bytes]", self.sha256.len()))
            .finish()
    }
}

impl fmt::Debug for proto::VerifierKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("VerifierKey")
            .field("vk_version", &self.vk_version)
            .field("key", &format_args!("[redacted; {} bytes]", self.key.len()))
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use crate::proto;

    #[test]
    fn a_verifier_key_never_prints_its_bytes() {
        let message = proto::VerifierKey {
            vk_version: 2,
            key: b"canary-verifier-key-bytes".to_vec(),
        };
        let printed = format!("{message:?} {message:#?}");
        assert!(!printed.contains("canary"), "{printed}");
        assert!(!printed.contains("99, 97"), "{printed}");
        assert!(printed.contains("vk_version"), "{printed}");
    }

    const CANARY: &[u8] = b"canary-value-do-not-print";

    #[test]
    fn a_secret_material_never_prints_its_value() {
        let message = proto::SecretMaterial {
            secret_id: "listener-cert".into(),
            version: "3".into(),
            media_type: "application/x-pem-file".into(),
            value: CANARY.to_vec(),
            sha256: vec![7; 32],
        };
        let printed = format!("{message:?} {message:#?}");
        assert!(!printed.contains("canary"));
        assert!(!printed.contains(&format!("{:?}", CANARY)));
        assert!(printed.contains("listener-cert"));
        assert!(printed.contains("[redacted; 25 bytes]"));
    }

    #[test]
    fn a_snapshot_holding_a_secret_never_prints_it() {
        let snapshot = proto::Snapshot {
            secrets: vec![proto::SecretMaterial {
                secret_id: "k".into(),
                value: CANARY.to_vec(),
                ..Default::default()
            }],
            ..Default::default()
        };
        let printed = format!("{snapshot:?}");
        assert!(!printed.contains("canary"));
        assert!(
            !printed.contains("99, 97, 110"),
            "the byte list of the canary"
        );
    }

    #[test]
    fn the_pretty_form_of_a_snapshot_prints_no_byte_list() {
        let snapshot = proto::Snapshot {
            secrets: vec![proto::SecretMaterial {
                secret_id: "k".into(),
                value: CANARY.to_vec(),
                ..Default::default()
            }],
            ..Default::default()
        };
        let printed = format!("{snapshot:#?}");
        assert!(printed.contains("[redacted; 25 bytes]"));
        assert!(!printed.contains("canary"));
        assert!(
            !printed.contains("99,"),
            "a pretty-printed byte list of the canary"
        );
    }
}
