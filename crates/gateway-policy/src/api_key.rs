//! The API key grammar and its verifier (credentials design §4.2).
//!
//! A key is `zgk1_` followed by a 16-character lookup id and a 52-character
//! secret, both upper-case base32 without padding: 73 characters. The
//! verifier is `HMAC-SHA-256(verifier_key, label 0x00 lookup_id secret)` over
//! the raw bytes (10 and 32). Nothing here compares anything: callers compare
//! with `openssl::memcmp::eq`.

use std::fmt;

use openssl::hash::MessageDigest;
use openssl::pkey::{PKey, Private};
use openssl::sign::Signer;
use zeroize::Zeroizing;

use crate::base32;

pub const PREFIX: &str = "zgk1_";
pub const LOOKUP_BYTES: usize = 10;
pub const SECRET_BYTES: usize = 32;
pub const MAC_BYTES: usize = 32;
pub const KEY_CHARS: usize =
    PREFIX.len() + base32::encoded_len(LOOKUP_BYTES) + base32::encoded_len(SECRET_BYTES);
/// The MAC domain label.
pub const LABEL: &[u8] = b"zaaf-api-key-v1";

pub type LookupId = [u8; LOOKUP_BYTES];

/// A key that passed the strict grammar. The secret is never printed, is
/// reached only by reference, and is cleared when the value is dropped. A
/// copy of it that a caller makes from the reference is the caller's to
/// clear. Clearing is best effort: the compiler may leave a copy on the stack
/// of `parse`, and OpenSSL keeps its own copy of a key it was given.
pub struct ParsedKey {
    pub lookup_id: LookupId,
    secret: Zeroizing<[u8; SECRET_BYTES]>,
}

impl ParsedKey {
    pub fn secret(&self) -> &[u8; SECRET_BYTES] {
        &self.secret
    }
}

impl fmt::Debug for ParsedKey {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ParsedKey")
            .field("lookup_id", &lookup_text(&self.lookup_id))
            .finish_non_exhaustive()
    }
}

/// The key text as the grammar defines it, or `None`. No lookup happens here.
pub fn parse(text: &str) -> Option<ParsedKey> {
    if text.len() != KEY_CHARS {
        return None;
    }
    let rest = text.strip_prefix(PREFIX)?;
    // `get`, not `split_at`: a multi-byte character across the boundary is a
    // refusal, never a panic.
    let split = base32::encoded_len(LOOKUP_BYTES);
    let (id_text, secret_text) = (rest.get(..split)?, rest.get(split..)?);
    let id = base32::decode(id_text, LOOKUP_BYTES)?;
    // The decode buffer holds the secret: it is cleared when it goes out of
    // scope, on every path.
    let decoded = Zeroizing::new(base32::decode(secret_text, SECRET_BYTES)?);
    if decoded.len() != SECRET_BYTES {
        return None;
    }
    let mut secret = Zeroizing::new([0u8; SECRET_BYTES]);
    secret.copy_from_slice(&decoded);
    Some(ParsedKey {
        lookup_id: id.try_into().ok()?,
        secret,
    })
}

/// The 16-character text of a lookup id: what consoles, logs and audit show.
pub fn lookup_text(id: &LookupId) -> String {
    base32::encode(id)
}

pub fn lookup_from_text(text: &str) -> Option<LookupId> {
    base32::decode(text, LOOKUP_BYTES)?.try_into().ok()
}

/// The key text of a lookup id and a secret (tests and the shared vector).
pub fn format_key(id: &LookupId, secret: &[u8; SECRET_BYTES]) -> String {
    format!("{PREFIX}{}{}", base32::encode(id), base32::encode(secret))
}

/// The HMAC key object of a verifier key: built once per key version, not per
/// request. `None` for an empty key, which OpenSSL does not accept.
pub fn hmac_key(verifier_key: &[u8]) -> Option<PKey<Private>> {
    PKey::hmac(verifier_key).ok()
}

/// The verifier of a credential under `verifier_key`, which is not empty.
pub fn mac(verifier_key: &[u8], id: &LookupId, secret: &[u8; SECRET_BYTES]) -> [u8; MAC_BYTES] {
    mac_with(
        &hmac_key(verifier_key).expect("a verifier key is not empty"),
        id,
        secret,
    )
}

/// The verifier of a credential under a prebuilt HMAC key.
pub fn mac_with(
    key: &PKey<Private>,
    id: &LookupId,
    secret: &[u8; SECRET_BYTES],
) -> [u8; MAC_BYTES] {
    let mut signer =
        Signer::new(MessageDigest::sha256(), key).expect("SHA-256 is always available");
    signer.update(LABEL).expect("HMAC update");
    signer.update(&[0]).expect("HMAC update");
    signer.update(id).expect("HMAC update");
    signer.update(secret).expect("HMAC update");
    let mut out = [0u8; MAC_BYTES];
    signer.sign(&mut out).expect("a SHA-256 HMAC is 32 bytes");
    out
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    const ID: LookupId = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10];

    fn secret() -> [u8; SECRET_BYTES] {
        let mut s = [0u8; SECRET_BYTES];
        for (i, b) in s.iter_mut().enumerate() {
            *b = (i * 7 + 3) as u8;
        }
        s
    }

    #[test]
    fn a_formatted_key_parses_back() {
        let text = format_key(&ID, &secret());
        assert_eq!(text.len(), 73);
        let parsed = parse(&text).unwrap();
        assert_eq!(parsed.lookup_id, ID);
        assert_eq!(parsed.secret(), &secret());
        assert_eq!(lookup_from_text(&lookup_text(&ID)).unwrap(), ID);
    }

    #[test]
    fn the_grammar_is_strict() {
        let good = format_key(&ID, &secret());
        assert!(parse(&good).is_some());
        assert!(parse(&good[..72]).is_none(), "short");
        assert!(parse(&format!("{good}A")).is_none(), "long");
        assert!(
            parse(&good.replacen("zgk1_", "zgk2_", 1)).is_none(),
            "prefix"
        );
        assert!(parse(&good.to_lowercase()).is_none(), "case");
        let mut spare = good.clone().into_bytes();
        *spare.last_mut().unwrap() = if spare[72] == b'B' { b'C' } else { b'B' };
        assert!(
            parse(std::str::from_utf8(&spare).unwrap()).is_none(),
            "spare bits"
        );
        assert!(parse(&good.replacen('_', ".", 1)).is_none());
        assert!(parse("").is_none());
    }

    #[test]
    fn text_with_a_multibyte_character_across_the_split_is_refused() {
        // 5 + 15 ASCII bytes, a two-byte character over byte 20 (the split of
        // the lookup id), then ASCII to a total of 73 bytes.
        let text = format!("{PREFIX}{}\u{e9}{}", "A".repeat(15), "A".repeat(51));
        assert_eq!(text.len(), KEY_CHARS);
        assert!(parse(&text).is_none());
    }

    pub(crate) fn unhex(text: &str) -> Vec<u8> {
        (0..text.len() / 2)
            .map(|i| u8::from_str_radix(&text[2 * i..2 * i + 2], 16).expect("hex"))
            .collect()
    }

    #[test]
    fn the_shared_vector_gives_the_same_keys_and_macs() {
        let text = include_str!("../../../contracts/config/test-vectors/api-key-v1.json");
        let vector: serde_json::Value = serde_json::from_str(text).unwrap();
        for case in vector["keys"].as_array().unwrap() {
            let id: LookupId = unhex(case["lookup_id_hex"].as_str().unwrap())
                .try_into()
                .unwrap();
            let secret: [u8; SECRET_BYTES] = unhex(case["secret_hex"].as_str().unwrap())
                .try_into()
                .unwrap();
            let key = unhex(case["verifier_key_hex"].as_str().unwrap());
            let name = case["name"].as_str().unwrap();
            assert_eq!(
                format_key(&id, &secret),
                case["key"].as_str().unwrap(),
                "{name}"
            );
            let parsed = parse(case["key"].as_str().unwrap()).expect(name);
            assert_eq!(parsed.lookup_id, id, "{name}");
            assert_eq!(parsed.secret(), &secret, "{name}");
            assert_eq!(
                mac(&key, &id, &secret).to_vec(),
                unhex(case["mac_hex"].as_str().unwrap()),
                "{name}"
            );
        }
        for case in vector["rejected_keys"].as_array().unwrap() {
            let name = case["name"].as_str().unwrap();
            assert!(parse(case["key"].as_str().unwrap()).is_none(), "{name}");
        }
    }

    #[test]
    fn debug_never_prints_the_secret() {
        let key = parse(&format_key(&ID, &secret())).unwrap();
        let shown = format!("{key:?}");
        assert!(shown.contains(&lookup_text(&ID)));
        assert!(!shown.contains(&base32::encode(&secret())));
    }

    #[test]
    fn a_prebuilt_key_gives_the_same_mac() {
        let key = hmac_key(b"example-verifier-key").unwrap();
        assert_eq!(
            mac_with(&key, &ID, &secret()),
            mac(b"example-verifier-key", &ID, &secret())
        );
        // Reused for many requests.
        assert_eq!(
            mac_with(&key, &ID, &secret()),
            mac_with(&key, &ID, &secret())
        );
    }

    #[test]
    fn the_secret_is_reached_by_reference() {
        let key = parse(&format_key(&ID, &secret())).unwrap();
        let by_reference: &[u8; SECRET_BYTES] = key.secret();
        assert_eq!(by_reference, &secret());
    }

    #[test]
    fn an_empty_verifier_key_has_no_hmac_key() {
        assert!(hmac_key(&[]).is_none());
        assert!(hmac_key(&[1]).is_some());
    }

    #[test]
    fn the_mac_depends_on_every_input() {
        let base = mac(b"example-verifier-key", &ID, &secret());
        assert_eq!(base, mac(b"example-verifier-key", &ID, &secret()));
        assert_ne!(base, mac(b"example-verifier-kez", &ID, &secret()));
        let mut other = ID;
        other[0] ^= 1;
        assert_ne!(base, mac(b"example-verifier-key", &other, &secret()));
        let mut s = secret();
        s[31] ^= 1;
        assert_ne!(base, mac(b"example-verifier-key", &ID, &s));
    }
}
