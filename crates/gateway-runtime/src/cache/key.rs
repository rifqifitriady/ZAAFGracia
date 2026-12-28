//! The cache key (design section 6.2): length-prefixed fields, so no two
//! splits of the fields give the same bytes, and the `Accept-Encoding` class.

use pingora::cache::key::{HashBinary, hash_key};

/// Format tag, first field of every key. Changing the key layout means
/// changing this tag, which makes every older entry unreachable.
pub(crate) const FORMAT_TAG: &[u8] = b"zgc1";

/// Bits of an `Accept-Encoding` class.
pub(crate) const BR: u32 = 1;
pub(crate) const DEFLATE: u32 = 1 << 1;
pub(crate) const GZIP: u32 = 1 << 2;
pub(crate) const ZSTD: u32 = 1 << 3;
/// `*` with a non-zero weight.
pub(crate) const STAR: u32 = 1 << 4;
/// The client forbids the identity coding (`identity;q=0`, or `*;q=0` with no
/// explicit identity).
pub(crate) const NO_IDENTITY: u32 = 1 << 5;
/// A coding the client refused by name (`q=0`) while also sending `*`
/// with a non-zero weight: `gzip;q=0, *` accepts everything except gzip, so it
/// is not the class of `*` alone. Set only together with `STAR`; without `*`
/// a refused coding is the same as an unmentioned one.
pub(crate) const NOT_BR: u32 = 1 << 6;
pub(crate) const NOT_DEFLATE: u32 = 1 << 7;
pub(crate) const NOT_GZIP: u32 = 1 << 8;
pub(crate) const NOT_ZSTD: u32 = 1 << 9;

/// The most tokens one `Accept-Encoding` may carry before the request
/// bypasses.
const MAX_TOKENS: usize = 16;

/// Everything that makes two requests share an entry.
pub(crate) struct KeyParts<'a> {
    pub fingerprint: [u8; 16],
    pub route_epoch: u64,
    pub store_epoch: u64,
    pub host: &'a str,
    pub target: &'a str,
    pub accept_encoding: u32,
    /// `(name, value)` of each `vary` header; `None` when the request has none.
    pub vary: &'a [(String, Option<String>)],
    /// `0x00` for no partition (E4a).
    pub partition: &'a [u8],
}

/// The 4-byte big-endian length of a field, or `None` when the field is too
/// long for it: a truncated length would let two different fields frame alike.
fn length_prefix(len: usize) -> Option<[u8; 4]> {
    u32::try_from(len).ok().map(u32::to_be_bytes)
}

fn field(out: &mut Vec<u8>, bytes: &[u8]) -> Option<()> {
    out.extend_from_slice(&length_prefix(bytes.len())?);
    out.extend_from_slice(bytes);
    Some(())
}

/// The bytes Pingora hashes into the primary key. They are never stored,
/// logged or exposed. `None` when a field is longer than `u32::MAX` bytes:
/// such a request has no key, so it must bypass the cache.
pub(crate) fn frame(parts: &KeyParts<'_>) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(96 + parts.host.len() + parts.target.len());
    field(&mut out, FORMAT_TAG)?;
    field(&mut out, &parts.fingerprint)?;
    field(&mut out, &parts.route_epoch.to_be_bytes())?;
    field(&mut out, &parts.store_epoch.to_be_bytes())?;
    field(&mut out, parts.host.as_bytes())?;
    field(&mut out, parts.target.as_bytes())?;
    field(&mut out, &parts.accept_encoding.to_be_bytes())?;
    for (name, value) in parts.vary {
        // `name NUL 0x00` for an absent header, `name NUL 0x01 value` for a
        // present one, so an absent header and an empty value differ.
        let mut entry = Vec::with_capacity(name.len() + 2 + value.as_ref().map_or(0, String::len));
        entry.extend_from_slice(name.as_bytes());
        entry.push(0);
        match value {
            Some(value) => {
                entry.push(1);
                entry.extend_from_slice(value.as_bytes());
            }
            None => entry.push(0),
        }
        field(&mut out, &entry)?;
    }
    field(&mut out, parts.partition)?;
    Some(out)
}

/// A second 128-bit hash of the same bytes under another salt, stored with
/// the entry: a lookup whose verifier differs is a miss.
pub(crate) fn verifier(frame: &[u8]) -> HashBinary {
    let mut salted = Vec::with_capacity(frame.len() + 8);
    salted.extend_from_slice(b"verifier");
    salted.extend_from_slice(frame);
    hash_key(&salted)
}

/// The class of the request's `Accept-Encoding` lines, or `None` when it has
/// more than 16 tokens (the request bypasses). An absent header is class 0.
pub(crate) fn accept_encoding_class(lines: &[&str]) -> Option<u32> {
    let mut class = 0u32;
    let mut identity: Option<bool> = None; // Some(allowed)
    let mut star_forbidden = false;
    let mut refused = 0u32; // the known codings named with q=0
    let mut tokens = 0usize;
    for line in lines {
        for token in line.split(',') {
            let token = token.trim();
            if token.is_empty() {
                continue;
            }
            tokens += 1;
            if tokens > MAX_TOKENS {
                return None;
            }
            let (name, weight) = match token.split_once(';') {
                Some((name, params)) => (name.trim(), weight_is_zero(params)),
                None => (token, false),
            };
            let name = name.to_ascii_lowercase();
            let accepted = !weight;
            match name.as_str() {
                "br" if accepted => class |= BR,
                "br" => refused |= BR,
                "deflate" if accepted => class |= DEFLATE,
                "deflate" => refused |= DEFLATE,
                "gzip" if accepted => class |= GZIP,
                "gzip" => refused |= GZIP,
                "zstd" if accepted => class |= ZSTD,
                "zstd" => refused |= ZSTD,
                "*" if accepted => class |= STAR,
                "*" => star_forbidden = true,
                "identity" => identity = Some(accepted),
                _ => {}
            }
        }
    }
    if identity == Some(false) || (star_forbidden && identity.is_none()) {
        class |= NO_IDENTITY;
    }
    // A coding named both ways is refused. The refusal is kept in the class
    // only next to `*`, where it changes what the client accepts.
    class &= !refused;
    if class & STAR != 0 {
        class |= refused << 6;
    }
    Some(class)
}

/// True when the parameters give `q=0`, `q=0.0`, `q=0.00` or `q=0.000`.
fn weight_is_zero(params: &str) -> bool {
    params.split(';').any(|param| {
        let param = param.trim();
        let Some((name, value)) = param.split_once('=') else {
            return false;
        };
        if !name.trim().eq_ignore_ascii_case("q") {
            return false;
        }
        let value = value.trim();
        let digits = value.strip_prefix("0").unwrap_or("x");
        match digits.strip_prefix('.') {
            Some(fraction) => fraction.len() <= 3 && fraction.bytes().all(|b| b == b'0'),
            None => digits.is_empty(),
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parts<'a>(host: &'a str, target: &'a str) -> KeyParts<'a> {
        KeyParts {
            fingerprint: [7; 16],
            route_epoch: 1,
            store_epoch: 2,
            host,
            target,
            accept_encoding: 0,
            vary: &[],
            partition: &[0],
        }
    }

    fn framed(parts: &KeyParts<'_>) -> Vec<u8> {
        frame(parts).unwrap()
    }

    #[test]
    fn two_splits_of_the_same_bytes_are_two_keys() {
        assert_ne!(framed(&parts("ab", "c")), framed(&parts("a", "bc")));
        assert_ne!(framed(&parts("a", "")), framed(&parts("", "a")));
    }

    #[test]
    fn every_input_changes_the_key() {
        let base = framed(&parts("h", "/a"));
        let mut other = parts("h", "/a");
        other.fingerprint = [8; 16];
        assert_ne!(base, framed(&other));
        let mut other = parts("h", "/a");
        other.route_epoch = 9;
        assert_ne!(base, framed(&other));
        let mut other = parts("h", "/a");
        other.store_epoch = 9;
        assert_ne!(base, framed(&other));
        let mut other = parts("h", "/a");
        other.accept_encoding = GZIP;
        assert_ne!(base, framed(&other));
        let mut other = parts("h", "/a");
        other.partition = &[1];
        assert_ne!(base, framed(&other));
        assert_ne!(base, framed(&parts("h", "/a?")));
        assert_ne!(base, framed(&parts("h", "/A")));
        assert_ne!(framed(&parts("h", "/a%2f")), framed(&parts("h", "/a%2F")));
        assert_ne!(
            framed(&parts("h", "/a?x=1&y=2")),
            framed(&parts("h", "/a?y=2&x=1"))
        );
    }

    #[test]
    fn the_host_alone_changes_the_key() {
        // Everything else is equal, so only the host field can tell them apart.
        let base = framed(&parts("a.example", "/a"));
        assert_ne!(base, framed(&parts("b.example", "/a")));
        assert_ne!(base, framed(&parts("A.example", "/a")));
        assert_ne!(base, framed(&parts("a.example:8080", "/a")));
        assert_ne!(base, framed(&parts("", "/a")));
        assert_eq!(base, framed(&parts("a.example", "/a")));
    }

    #[test]
    fn host_and_target_cannot_trade_bytes() {
        // The same bytes, split at a different place between host and target.
        assert_ne!(
            framed(&parts("a.example/x", "/y")),
            framed(&parts("a.example", "/x/y"))
        );
        assert_ne!(framed(&parts("ab", "ab")), framed(&parts("abab", "")));
        assert_ne!(framed(&parts("ab", "ab")), framed(&parts("", "abab")));
    }

    #[test]
    fn the_vary_name_value_and_order_change_the_key() {
        let entry = |name: &str, value: Option<&str>| (name.to_string(), value.map(String::from));
        let key = |vary: &[(String, Option<String>)]| {
            let mut p = parts("h", "/");
            p.vary = vary;
            framed(&p)
        };
        let region_eu = [entry("x-region", Some("eu"))];
        let zone_eu = [entry("x-zone", Some("eu"))];
        let region_us = [entry("x-region", Some("us"))];
        assert_ne!(key(&region_eu), key(&zone_eu), "name");
        assert_ne!(key(&region_eu), key(&region_us), "value");
        assert_ne!(key(&[]), key(&region_eu), "an entry versus none");
        let ab = [entry("x-a", Some("1")), entry("x-b", Some("2"))];
        let ba = [entry("x-b", Some("2")), entry("x-a", Some("1"))];
        assert_ne!(key(&ab), key(&ba), "order");
        // Bytes moved from one entry to the next do not make the same key.
        let moved = [entry("x-a", Some("1x-b")), entry("", Some("2"))];
        assert_ne!(key(&ab), key(&moved));
        // The value of one entry cannot pass for the name of another.
        let one = [entry("x-a", Some("1"))];
        let two = [entry("x-a", None), entry("1", None)];
        assert_ne!(key(&one), key(&two));
    }

    #[test]
    fn a_field_the_length_prefix_cannot_hold_has_no_key() {
        assert_eq!(length_prefix(0), Some([0, 0, 0, 0]));
        assert_eq!(length_prefix(258), Some([0, 0, 1, 2]));
        assert_eq!(length_prefix(u32::MAX as usize), Some([255; 4]));
        #[cfg(target_pointer_width = "64")]
        {
            assert_eq!(length_prefix(u32::MAX as usize + 1), None);
            assert_eq!(length_prefix(usize::MAX), None);
        }
    }

    #[test]
    fn an_absent_vary_header_differs_from_an_empty_one_and_from_another_value() {
        let absent = [("accept-language".to_string(), None)];
        let empty = [("accept-language".to_string(), Some(String::new()))];
        let fr = [("accept-language".to_string(), Some("fr".to_string()))];
        let mut a = parts("h", "/");
        a.vary = &absent;
        let mut b = parts("h", "/");
        b.vary = &empty;
        let mut c = parts("h", "/");
        c.vary = &fr;
        let (a, b, c) = (framed(&a), framed(&b), framed(&c));
        assert_ne!(a, b);
        assert_ne!(b, c);
        assert_ne!(a, c);
    }

    #[test]
    fn the_verifier_is_not_the_hash_pingora_makes_of_the_frame() {
        let bytes = framed(&parts("h", "/a"));
        assert_ne!(verifier(&bytes), hash_key(&bytes));
        assert_eq!(verifier(&bytes), verifier(&bytes));
    }

    #[test]
    fn accept_encoding_is_a_class_not_the_text() {
        let class = |s: &str| accept_encoding_class(&[s]).unwrap();
        assert_eq!(class("gzip, br"), class("br,gzip"));
        assert_eq!(class("gzip;q=0.5, br"), class("br, gzip"));
        assert_eq!(class("GZIP"), GZIP);
        assert_eq!(class("gzip;q=0, br"), BR);
        assert_eq!(class("gzip;q=0.000"), 0);
        assert_eq!(class("gzip;q=0.001"), GZIP);
        assert_eq!(class("x-unknown, gzip"), GZIP);
        assert_eq!(class("*"), STAR);
        assert_eq!(class("identity;q=0"), NO_IDENTITY);
        assert_eq!(class("gzip, *;q=0"), GZIP | NO_IDENTITY);
        assert_eq!(class("gzip, identity, *;q=0"), GZIP);
        assert_eq!(accept_encoding_class(&[]), Some(0));
        assert_eq!(accept_encoding_class(&["gzip", "br"]), Some(GZIP | BR));
    }

    #[test]
    fn a_coding_refused_by_name_next_to_a_star_is_its_own_class() {
        let class = |s: &str| accept_encoding_class(&[s]).unwrap();
        assert_eq!(class("gzip;q=0, *"), STAR | NOT_GZIP);
        assert_eq!(class("*, gzip;q=0"), STAR | NOT_GZIP);
        assert_eq!(
            class("br;q=0, gzip;q=0.000, *;q=0.5"),
            STAR | NOT_BR | NOT_GZIP
        );
        assert_ne!(class("gzip;q=0, *"), class("*"));
        assert_ne!(class("gzip;q=0, *"), class("br;q=0, *"));
        // Refusal wins when a coding is named both ways, with or without `*`.
        assert_eq!(class("gzip, gzip;q=0"), 0);
        assert_eq!(class("gzip, gzip;q=0, *"), STAR | NOT_GZIP);
        // Without a star the refusal is the same as silence.
        assert_eq!(class("gzip;q=0"), 0);
        assert_eq!(class("gzip;q=0, br"), BR);
        // `*;q=0` is not a star.
        assert_eq!(class("gzip;q=0, *;q=0"), NO_IDENTITY);
    }

    #[test]
    fn more_than_sixteen_tokens_have_no_class() {
        let many = (0..17)
            .map(|i| format!("x{i}"))
            .collect::<Vec<_>>()
            .join(",");
        assert_eq!(accept_encoding_class(&[many.as_str()]), None);
        let sixteen = (0..16)
            .map(|i| format!("x{i}"))
            .collect::<Vec<_>>()
            .join(",");
        assert_eq!(accept_encoding_class(&[sixteen.as_str()]), Some(0));
    }
}
