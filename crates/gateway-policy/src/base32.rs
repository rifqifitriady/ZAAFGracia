//! RFC 4648 base32, upper case, no padding: the text form of API key ids and
//! secrets. Decoding is strict: only the alphabet, exactly the length the byte
//! count implies, and zero spare bits in the last character, so one byte
//! string has one spelling.

use zeroize::Zeroizing;

const ALPHABET: &[u8; 32] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";

/// Characters that encode `bytes` bytes.
pub const fn encoded_len(bytes: usize) -> usize {
    (bytes * 8).div_ceil(5)
}

pub fn encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(encoded_len(bytes.len()));
    let mut buffer: u32 = 0;
    let mut bits = 0u32;
    for &byte in bytes {
        buffer = (buffer << 8) | u32::from(byte);
        bits += 8;
        while bits >= 5 {
            bits -= 5;
            out.push(ALPHABET[((buffer >> bits) & 31) as usize] as char);
        }
        buffer &= (1 << bits) - 1;
    }
    if bits > 0 {
        out.push(ALPHABET[((buffer << (5 - bits)) & 31) as usize] as char);
    }
    out
}

/// The `len` bytes `text` spells, or `None` when `text` is not their one
/// canonical spelling.
pub fn decode(text: &str, len: usize) -> Option<Vec<u8>> {
    if text.len() != encoded_len(len) {
        return None;
    }
    // The decoded bytes can be a secret. They are cleared when this function
    // leaves by any path, so a refusal halfway through leaves no copy of a
    // near-miss key; on success they move out, and the caller owns them.
    let mut out = Zeroizing::new(Vec::with_capacity(len));
    let mut buffer: u32 = 0;
    let mut bits = 0u32;
    for &c in text.as_bytes() {
        let value = match c {
            b'A'..=b'Z' => c - b'A',
            b'2'..=b'7' => c - b'2' + 26,
            _ => return None,
        };
        buffer = (buffer << 5) | u32::from(value);
        bits += 5;
        if bits >= 8 {
            bits -= 8;
            out.push((buffer >> bits) as u8);
            buffer &= (1 << bits) - 1;
        }
    }
    // What is left are the spare bits of the last character.
    if buffer != 0 {
        return None;
    }
    debug_assert_eq!(out.len(), len);
    Some(std::mem::take(&mut *out))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rfc_4648_vectors() {
        for (plain, coded) in [
            ("f", "MY"),
            ("fo", "MZXQ"),
            ("foo", "MZXW6"),
            ("foob", "MZXW6YQ"),
            ("fooba", "MZXW6YTB"),
            ("foobar", "MZXW6YTBOI"),
        ] {
            assert_eq!(encode(plain.as_bytes()), coded);
            assert_eq!(decode(coded, plain.len()).unwrap(), plain.as_bytes());
        }
    }

    #[test]
    fn key_part_lengths() {
        assert_eq!(encoded_len(10), 16);
        assert_eq!(encoded_len(32), 52);
    }

    #[test]
    fn roundtrip_for_every_length_up_to_40() {
        for len in 0..=40usize {
            let bytes: Vec<u8> = (0..len).map(|i| (i * 37 + 11) as u8).collect();
            assert_eq!(decode(&encode(&bytes), len).unwrap(), bytes);
        }
    }

    #[test]
    fn nonzero_spare_bits_are_refused() {
        // "MY" is `f`; the last character carries 2 spare bits.
        assert!(decode("MY", 1).is_some());
        assert!(decode("MZ", 1).is_none());
        // 32 bytes end with a character that has 4 spare bits.
        let ok = encode(&[0u8; 32]);
        assert!(decode(&ok, 32).is_some());
        let mut bad = ok.into_bytes();
        *bad.last_mut().unwrap() = b'B';
        assert!(decode(std::str::from_utf8(&bad).unwrap(), 32).is_none());
    }

    #[test]
    fn alphabet_and_length_are_strict() {
        assert!(decode("mzxw6", 3).is_none(), "lower case");
        assert!(
            decode("MZXW1", 3).is_none(),
            "digit 1 is not in the alphabet"
        );
        assert!(decode("MZXW6=", 3).is_none(), "padding");
        assert!(decode("MZXW", 3).is_none(), "short");
        assert!(decode("MZXW6A", 3).is_none(), "long");
        assert!(decode("MZXW6\u{e9}", 3).is_none());
    }
}
