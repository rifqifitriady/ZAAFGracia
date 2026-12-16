//! IPv4 and IPv6 address ranges for `client_ip.trusted_proxies` and the
//! `ip_access` lists (E1 spec §2.3). A list compiles to sorted, merged,
//! inclusive ranges per family, so a lookup is one binary search.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

/// Message for an entry that is not an address or range.
pub const NOT_A_RANGE: &str = "must be an IPv4 or IPv6 address or CIDR range";
/// Message for an entry with bits set beyond its prefix length.
pub const HOST_BITS: &str = "address bits beyond the prefix length must be zero";
/// Message for an IPv4-mapped IPv6 entry.
pub const MAPPED: &str = "write IPv4-mapped addresses as IPv4";

/// One parsed entry: an inclusive range of one family plus its prefix length.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Cidr {
    V4 { start: u32, end: u32, prefix: u8 },
    V6 { start: u128, end: u128, prefix: u8 },
}

impl Cidr {
    /// Parses `address` or `address/prefix`. A bare address is `/32` or
    /// `/128`. Refuses IPv4-mapped IPv6 entries and set host bits.
    pub fn parse(raw: &str) -> Result<Cidr, &'static str> {
        let (address, prefix) = match raw.split_once('/') {
            Some((address, prefix)) => (address, Some(prefix)),
            None => (raw, None),
        };
        let prefix = match prefix {
            None => None,
            Some(p) if !p.is_empty() && p.len() <= 3 && p.bytes().all(|b| b.is_ascii_digit()) => {
                Some(p.parse::<u8>().map_err(|_| NOT_A_RANGE)?)
            }
            Some(_) => return Err(NOT_A_RANGE),
        };
        if address.contains(':') {
            let ip: Ipv6Addr = address.parse().map_err(|_| NOT_A_RANGE)?;
            let prefix = prefix.unwrap_or(128);
            if prefix > 128 {
                return Err(NOT_A_RANGE);
            }
            if ip.to_ipv4_mapped().is_some() {
                return Err(MAPPED);
            }
            let bits = u128::from(ip);
            let host = if prefix == 128 {
                0
            } else {
                u128::MAX >> prefix
            };
            if bits & host != 0 {
                return Err(HOST_BITS);
            }
            Ok(Cidr::V6 {
                start: bits,
                end: bits | host,
                prefix,
            })
        } else {
            let ip: Ipv4Addr = address.parse().map_err(|_| NOT_A_RANGE)?;
            let prefix = prefix.unwrap_or(32);
            if prefix > 32 {
                return Err(NOT_A_RANGE);
            }
            let bits = u32::from(ip);
            let host = if prefix == 32 { 0 } else { u32::MAX >> prefix };
            if bits & host != 0 {
                return Err(HOST_BITS);
            }
            Ok(Cidr::V4 {
                start: bits,
                end: bits | host,
                prefix,
            })
        }
    }

    pub fn prefix(&self) -> u8 {
        match self {
            Cidr::V4 { prefix, .. } | Cidr::V6 { prefix, .. } => *prefix,
        }
    }
}

/// A compiled address list. `0.0.0.0/0` contains no IPv6 address and
/// `::/0` no IPv4 address.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CidrSet {
    v4: Vec<(u32, u32)>,
    v6: Vec<(u128, u128)>,
}

impl CidrSet {
    /// Compiles every entry. On failure, returns every bad entry's index
    /// and message, in list order.
    pub fn parse(entries: &[String]) -> Result<CidrSet, Vec<(usize, &'static str)>> {
        let mut v4 = Vec::new();
        let mut v6 = Vec::new();
        let mut errors = Vec::new();
        for (index, entry) in entries.iter().enumerate() {
            match Cidr::parse(entry) {
                Ok(Cidr::V4 { start, end, .. }) => v4.push((start, end)),
                Ok(Cidr::V6 { start, end, .. }) => v6.push((start, end)),
                Err(message) => errors.push((index, message)),
            }
        }
        if !errors.is_empty() {
            return Err(errors);
        }
        Ok(CidrSet {
            v4: merge(v4, |end, next| end == u32::MAX || next <= end + 1),
            v6: merge(v6, |end, next| end == u128::MAX || next <= end + 1),
        })
    }

    pub fn is_empty(&self) -> bool {
        self.v4.is_empty() && self.v6.is_empty()
    }

    /// Whether `ip` is in the set. An IPv4-mapped IPv6 address is looked up
    /// as IPv4 (`IpAddr::to_canonical`).
    pub fn contains(&self, ip: IpAddr) -> bool {
        match ip.to_canonical() {
            IpAddr::V4(ip) => find(&self.v4, u32::from(ip)),
            IpAddr::V6(ip) => find(&self.v6, u128::from(ip)),
        }
    }
}

/// Sorts and merges overlapping or adjacent inclusive ranges. `touches(end,
/// next)` says whether a range starting at `next` continues one ending at
/// `end`.
fn merge<T: Ord + Copy>(mut ranges: Vec<(T, T)>, touches: impl Fn(T, T) -> bool) -> Vec<(T, T)> {
    ranges.sort_unstable();
    let mut merged: Vec<(T, T)> = Vec::with_capacity(ranges.len());
    for (start, end) in ranges {
        match merged.last_mut() {
            Some(last) if touches(last.1, start) => last.1 = last.1.max(end),
            _ => merged.push((start, end)),
        }
    }
    merged
}

fn find<T: Ord + Copy>(ranges: &[(T, T)], x: T) -> bool {
    let after = ranges.partition_point(|(start, _)| *start <= x);
    after > 0 && x <= ranges[after - 1].1
}

#[cfg(test)]
mod tests {
    use super::*;

    fn set(entries: &[&str]) -> CidrSet {
        CidrSet::parse(&entries.iter().map(|s| s.to_string()).collect::<Vec<_>>()).unwrap()
    }

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    #[test]
    fn bare_addresses_and_prefixes_parse() {
        assert_eq!(
            Cidr::parse("10.0.0.1"),
            Ok(Cidr::V4 {
                start: 0x0a00_0001,
                end: 0x0a00_0001,
                prefix: 32
            })
        );
        assert_eq!(
            Cidr::parse("10.0.0.0/8"),
            Ok(Cidr::V4 {
                start: 0x0a00_0000,
                end: 0x0aff_ffff,
                prefix: 8
            })
        );
        assert_eq!(Cidr::parse("0.0.0.0/0").unwrap().prefix(), 0);
        assert_eq!(Cidr::parse("::/0").unwrap().prefix(), 0);
        assert_eq!(Cidr::parse("2001:db8::/32").unwrap().prefix(), 32);
        assert_eq!(Cidr::parse("2001:db8::1").unwrap().prefix(), 128);
    }

    #[test]
    fn bad_entries_have_their_message() {
        for raw in [
            "10.0.0.0/33",
            "::/129",
            "10.0.0/8",
            "010.0.0.1",
            "1.2.3.4/",
            "1.2.3.4/0x8",
            "1.2.3.4/0008",
            "fe80::1%1",
            "[::1]",
            "1.2.3.4:80",
            "",
            "::g",
        ] {
            assert_eq!(Cidr::parse(raw), Err(NOT_A_RANGE), "{raw}");
        }
        for raw in ["10.0.0.1/8", "2001:db8::1/32", "0.0.0.1/0"] {
            assert_eq!(Cidr::parse(raw), Err(HOST_BITS), "{raw}");
        }
        for raw in ["::ffff:10.0.0.1", "::ffff:10.0.0.0/104", "::ffff:0:0/96"] {
            assert_eq!(Cidr::parse(raw), Err(MAPPED), "{raw}");
        }
    }

    #[test]
    fn every_bad_entry_is_reported_in_order() {
        let entries: Vec<String> = ["10.0.0.0/8", "x", "10.0.0.1/8"].map(String::from).to_vec();
        assert_eq!(
            CidrSet::parse(&entries),
            Err(vec![(1, NOT_A_RANGE), (2, HOST_BITS)])
        );
    }

    #[test]
    fn contains_checks_the_boundaries() {
        let s = set(&["10.0.0.0/8", "192.168.1.7", "2001:db8::/32"]);
        for yes in [
            "10.0.0.0",
            "10.255.255.255",
            "192.168.1.7",
            "2001:db8::",
            "2001:db8:ffff:ffff:ffff:ffff:ffff:ffff",
        ] {
            assert!(s.contains(ip(yes)), "{yes}");
        }
        for no in [
            "9.255.255.255",
            "11.0.0.0",
            "192.168.1.6",
            "192.168.1.8",
            "2001:db7:ffff::",
            "2001:db9::",
        ] {
            assert!(!s.contains(ip(no)), "{no}");
        }
    }

    #[test]
    fn mapped_addresses_are_looked_up_as_ipv4() {
        let s = set(&["10.0.0.0/8"]);
        assert!(s.contains(ip("::ffff:10.1.2.3")));
        assert!(!s.contains(ip("::ffff:11.1.2.3")));
    }

    #[test]
    fn the_families_never_cover_each_other() {
        let any4 = set(&["0.0.0.0/0"]);
        assert!(any4.contains(ip("203.0.113.9")));
        assert!(!any4.contains(ip("2001:db8::1")));
        let any6 = set(&["::/0"]);
        assert!(any6.contains(ip("2001:db8::1")));
        assert!(!any6.contains(ip("203.0.113.9")));
        // A mapped address is IPv4, so `::/0` does not contain it either.
        assert!(!any6.contains(ip("::ffff:203.0.113.9")));
    }

    #[test]
    fn overlapping_adjacent_and_duplicate_entries_merge() {
        let s = set(&[
            "10.0.0.0/9",
            "10.128.0.0/9",
            "10.0.0.0/8",
            "10.1.0.0/16",
            "255.255.255.255",
        ]);
        assert_eq!(s.v4, vec![(0x0a00_0000, 0x0aff_ffff), (u32::MAX, u32::MAX)]);
        let s = set(&["::/1", "8000::/1"]);
        assert_eq!(s.v6, vec![(0, u128::MAX)]);
        assert!(set(&[]).is_empty());
    }
}
