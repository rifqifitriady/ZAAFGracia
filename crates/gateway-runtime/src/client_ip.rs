//! Client IP resolution (E1 spec §2.5): the TCP peer, or the client a
//! trusted proxy reported in `X-Forwarded-For` or `Forwarded`. Pure: no
//! socket, unit-tested from header maps.

use std::collections::VecDeque;
use std::net::{IpAddr, Ipv6Addr};

use gateway_config::{CompiledClientIp, ForwardedHeader};
use pingora::http::HMap;

/// Why the forwarded chain was not used; the client is then the peer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Fallback {
    /// An examined entry did not parse.
    Malformed,
    /// `max_hops` entries were examined, all trusted, and more remain.
    TooManyHops,
}

impl Fallback {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Fallback::Malformed => "malformed",
            Fallback::TooManyHops => "too_many_hops",
        }
    }
}

/// The resolved client of one request. Every address is canonical
/// (`IpAddr::to_canonical`: IPv4-mapped IPv6 written as IPv4).
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Resolved {
    /// The client; `None` only for non-IP sockets.
    pub client: Option<IpAddr>,
    /// The client and the trusted proxies to its right, left to right, as
    /// read from the header; empty when the client is the peer.
    pub chain: Vec<IpAddr>,
    pub fallback: Option<Fallback>,
    /// The TCP peer.
    pub peer: Option<IpAddr>,
}

impl Resolved {
    fn peer_only(peer: Option<IpAddr>, fallback: Option<Fallback>) -> Self {
        Resolved {
            client: peer,
            chain: Vec::new(),
            fallback,
            peer,
        }
    }

    /// The `x-forwarded-for` value sent upstream: `client, chain…, peer`
    /// when a chain was resolved, else the peer; `None` without a peer IP.
    pub(crate) fn forwarded_for(&self) -> Option<String> {
        let peer = self.peer?;
        let mut out = String::new();
        for ip in self.chain.iter().chain(std::iter::once(&peer)) {
            if !out.is_empty() {
                out.push_str(", ");
            }
            out.push_str(&ip.to_string());
        }
        Some(out)
    }
}

/// Resolves the client of a request from `peer` and, when the listener
/// configures `client_ip` and the peer is trusted, the configured header.
pub(crate) fn resolve(
    peer: Option<IpAddr>,
    config: Option<&CompiledClientIp>,
    headers: &HMap,
) -> Resolved {
    let peer = peer.map(|ip| ip.to_canonical());
    let (Some(peer_ip), Some(config)) = (peer, config) else {
        return Resolved::peer_only(peer, None);
    };
    if !config.trusted.contains(peer_ip) {
        return Resolved::peer_only(peer, None);
    }
    let walked = match config.header {
        ForwardedHeader::XForwardedFor => walk(
            headers,
            "x-forwarded-for",
            |line| Some(line.rsplit(|b| *b == b',')),
            parse_xff_entry,
            config,
        ),
        ForwardedHeader::Forwarded => {
            let keep = usize::from(config.max_hops) + 1;
            walk(
                headers,
                "forwarded",
                |line| forwarded_line(line, keep).map(|e| e.into_iter().rev()),
                parse_forwarded_element,
                config,
            )
        }
    };
    match walked {
        // No header, or only empty values: the peer is the client.
        Ok(chain) if chain.is_empty() => Resolved::peer_only(peer, None),
        Ok(chain) => Resolved {
            client: chain.first().copied(),
            chain,
            fallback: None,
            peer,
        },
        Err(fallback) => Resolved::peer_only(peer, Some(fallback)),
    }
}

/// Walks the lines of header `name` right to left, and each line's entries
/// right to left (spec §2.5 steps 3 to 6), examining at most `max_hops`
/// entries. `entries` splits one line, right to left, or returns `None`
/// when the line cannot be split (an unterminated `Forwarded`
/// quoted-string). A line left of the stopping point is never split, and
/// an entry left of it is never parsed, so the walk is O(`max_hops`) lines
/// and entries.
///
/// Returns the chain left to right (the client first), or an empty chain
/// when the header is absent or holds only empty values.
fn walk<'h, E>(
    headers: &'h HMap,
    name: &str,
    entries: impl Fn(&'h [u8]) -> Option<E>,
    parse: fn(&[u8]) -> Option<IpAddr>,
    config: &CompiledClientIp,
) -> Result<Vec<IpAddr>, Fallback>
where
    E: Iterator<Item = &'h [u8]>,
{
    let max_hops = usize::from(config.max_hops);
    let values = headers.get_all(name);
    // Every examined entry is pushed or ends the walk, so `chain.len()` is
    // the number of entries examined.
    let mut chain = Vec::new();
    for line in values.iter().rev() {
        if chain.len() == max_hops {
            return Err(Fallback::TooManyHops);
        }
        let Some(line_entries) = entries(line.as_bytes()) else {
            return Err(Fallback::Malformed);
        };
        for entry in line_entries {
            if chain.len() == max_hops {
                return Err(Fallback::TooManyHops);
            }
            let Some(ip) = parse(entry) else {
                // The first examined entry is empty: the header is "no
                // header" when every value holds only empty entries.
                let only_empty = chain.is_empty()
                    && trim_ows(entry).is_empty()
                    && values
                        .iter()
                        .all(|v| v.as_bytes().iter().all(|b| is_ows(*b) || *b == b','));
                return if only_empty {
                    Ok(Vec::new())
                } else {
                    Err(Fallback::Malformed)
                };
            };
            let ip = ip.to_canonical();
            chain.push(ip);
            if !config.trusted.contains(ip) {
                chain.reverse();
                return Ok(chain);
            }
        }
    }
    // Every entry was trusted: the leftmost one is the client.
    chain.reverse();
    Ok(chain)
}

fn is_ows(b: u8) -> bool {
    b == b' ' || b == b'\t'
}

fn trim_ows(mut s: &[u8]) -> &[u8] {
    while let [first, rest @ ..] = s
        && is_ows(*first)
    {
        s = rest;
    }
    while let [rest @ .., last] = s
        && is_ows(*last)
    {
        s = rest;
    }
    s
}

/// An `X-Forwarded-For` entry: an IPv4 or IPv6 literal, `[IPv6]`,
/// `IPv4:port` or `[IPv6]:port`, with optional whitespace around it.
fn parse_xff_entry(entry: &[u8]) -> Option<IpAddr> {
    parse_node(std::str::from_utf8(trim_ows(entry)).ok()?, true)
}

/// A node: `IPv4`, `IPv4:port`, `[IPv6]` or `[IPv6]:port`; with
/// `bare_v6`, an unbracketed IPv6 literal too. The port is dropped.
fn parse_node(node: &str, bare_v6: bool) -> Option<IpAddr> {
    if let Some(rest) = node.strip_prefix('[') {
        let (v6, after) = rest.split_once(']')?;
        if !(after.is_empty() || after.strip_prefix(':').is_some_and(port_ok)) {
            return None;
        }
        return v6.parse::<Ipv6Addr>().ok().map(IpAddr::V6);
    }
    if let Ok(ip) = node.parse::<IpAddr>() {
        return (bare_v6 || ip.is_ipv4()).then_some(ip);
    }
    let (v4, port) = node.split_once(':')?;
    port_ok(port).then_some(())?;
    v4.parse::<std::net::Ipv4Addr>().ok().map(IpAddr::V4)
}

fn port_ok(port: &str) -> bool {
    (1..=5).contains(&port.len())
        && port.bytes().all(|b| b.is_ascii_digit())
        && port.parse::<u16>().is_ok()
}

/// One `Forwarded` line's rightmost `keep` elements, left to right. The
/// whole line is tokenised to find the element boundaries (a `,` inside a
/// quoted-string is not one); `None` when a quoted-string is unterminated.
/// Lines are tokenised one at a time, so a broken line sent by the client
/// does not affect a line a proxy appended to its right.
fn forwarded_line(line: &[u8], keep: usize) -> Option<VecDeque<&[u8]>> {
    let mut elements = VecDeque::with_capacity(keep);
    let mut push = |element| {
        if elements.len() == keep {
            elements.pop_front();
        }
        elements.push_back(element);
    };
    let mut start = 0;
    let mut quoted = false;
    let mut escaped = false;
    for (i, b) in line.iter().enumerate() {
        if quoted {
            if escaped {
                escaped = false;
            } else if *b == b'\\' {
                escaped = true;
            } else if *b == b'"' {
                quoted = false;
            }
        } else if *b == b'"' {
            quoted = true;
        } else if *b == b',' {
            push(&line[start..i]);
            start = i + 1;
        }
    }
    if quoted {
        return None;
    }
    push(&line[start..]);
    Some(elements)
}

/// The node of a `Forwarded` element's single `for` parameter (name
/// case-insensitive, value a token or a quoted-string): an IPv4 literal or
/// `[IPv6]`, with an optional port. `unknown`, obfuscated identifiers, a
/// missing or repeated `for` and anything else are `None`.
fn parse_forwarded_element(element: &[u8]) -> Option<IpAddr> {
    let element = std::str::from_utf8(element).ok()?;
    let mut node = None;
    for pair in split_pairs(element)? {
        let pair = pair.trim_matches([' ', '\t']);
        if pair.is_empty() {
            continue;
        }
        let (name, value) = pair.split_once('=')?;
        if !name.eq_ignore_ascii_case("for") {
            continue;
        }
        if node.is_some() {
            return None;
        }
        node = Some(unquote(value)?);
    }
    parse_node(&node?, false)
}

/// Splits an element at `;` outside quoted-strings.
fn split_pairs(element: &str) -> Option<Vec<&str>> {
    let mut pairs = Vec::new();
    let mut start = 0;
    let mut quoted = false;
    let mut escaped = false;
    for (i, c) in element.char_indices() {
        if quoted {
            if escaped {
                escaped = false;
            } else if c == '\\' {
                escaped = true;
            } else if c == '"' {
                quoted = false;
            }
        } else if c == '"' {
            quoted = true;
        } else if c == ';' {
            pairs.push(&element[start..i]);
            start = i + 1;
        }
    }
    pairs.push(&element[start..]);
    Some(pairs)
}

/// A token (visible ASCII, no quote) or a quoted-string, unescaped.
fn unquote(value: &str) -> Option<String> {
    let Some(inner) = value.strip_prefix('"') else {
        let token_ok = !value.is_empty()
            && value
                .bytes()
                .all(|b| b.is_ascii_graphic() && !b"\"(),/:;<=>?@[\\]{}".contains(&b));
        return token_ok.then(|| value.to_string());
    };
    let inner = inner.strip_suffix('"')?;
    let mut out = String::with_capacity(inner.len());
    let mut chars = inner.chars();
    while let Some(c) = chars.next() {
        let c = if c == '\\' { chars.next()? } else { c };
        if !(c == '\t' || c == ' ' || c.is_ascii_graphic()) {
            return None;
        }
        out.push(c);
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::{Fallback, Resolved, resolve};
    use gateway_config::{CidrSet, CompiledClientIp, ForwardedHeader};
    use pingora::http::RequestHeader;
    use std::net::IpAddr;

    fn config(header: ForwardedHeader, max_hops: u8) -> CompiledClientIp {
        CompiledClientIp {
            trusted: CidrSet::parse(&["10.0.0.0/8".to_string()]).unwrap(),
            header,
            max_hops,
        }
    }

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    fn run(peer: &str, name: &str, lines: &[&str], max_hops: u8) -> Resolved {
        let header = if name == "forwarded" {
            ForwardedHeader::Forwarded
        } else {
            ForwardedHeader::XForwardedFor
        };
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        for line in lines {
            request.append_header(name.to_string(), *line).unwrap();
        }
        resolve(
            Some(ip(peer)),
            Some(&config(header, max_hops)),
            &request.headers,
        )
    }

    fn xff(peer: &str, value: Option<&str>) -> Resolved {
        run(peer, "x-forwarded-for", value.as_slice(), 2)
    }

    /// Peer, incoming header, client, upstream `x-forwarded-for`, fallback.
    type Row = (
        &'static str,
        Option<&'static str>,
        &'static str,
        &'static str,
        Option<Fallback>,
    );

    /// Every row of the spec §2.5 table.
    #[test]
    fn spec_table() {
        let rows: [Row; 8] = [
            (
                "198.51.100.9",
                Some("1.2.3.4"),
                "198.51.100.9",
                "198.51.100.9",
                None,
            ),
            ("10.0.0.5", None, "10.0.0.5", "10.0.0.5", None),
            (
                "10.0.0.5",
                Some("6.6.6.6, 203.0.113.7"),
                "203.0.113.7",
                "203.0.113.7, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("garbage, 203.0.113.7, 10.0.0.9"),
                "203.0.113.7",
                "203.0.113.7, 10.0.0.9, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("10.1.1.1"),
                "10.1.1.1",
                "10.1.1.1, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("203.0.113.7, 10.0.0.8, 10.0.0.9"),
                "10.0.0.5",
                "10.0.0.5",
                Some(Fallback::TooManyHops),
            ),
            (
                "10.0.0.5",
                Some("203.0.113.7, unknown"),
                "10.0.0.5",
                "10.0.0.5",
                Some(Fallback::Malformed),
            ),
            (
                "::ffff:10.0.0.5",
                Some("[2001:db8::7]:4711"),
                "2001:db8::7",
                "2001:db8::7, 10.0.0.5",
                None,
            ),
        ];
        for (peer, header, client, upstream, fallback) in rows {
            let r = xff(peer, header);
            assert_eq!(r.client, Some(ip(client)), "{peer} {header:?}");
            assert_eq!(
                r.forwarded_for().as_deref(),
                Some(upstream),
                "{peer} {header:?}"
            );
            assert_eq!(r.fallback, fallback, "{peer} {header:?}");
        }
    }

    #[test]
    fn without_client_ip_the_canonical_peer_is_the_client() {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request.append_header("x-forwarded-for", "1.2.3.4").unwrap();
        let r = resolve(Some(ip("::ffff:192.0.2.1")), None, &request.headers);
        assert_eq!(r.client, Some(ip("192.0.2.1")));
        assert_eq!(r.peer, Some(ip("192.0.2.1")));
        assert_eq!(r.forwarded_for().as_deref(), Some("192.0.2.1"));
        let none = resolve(None, None, &request.headers);
        assert_eq!((none.client, none.forwarded_for()), (None, None));
    }

    #[test]
    fn xff_entry_forms() {
        for (value, client) in [
            ("  203.0.113.7  ", "203.0.113.7"),
            ("203.0.113.7:8080", "203.0.113.7"),
            ("2001:db8::7", "2001:db8::7"),
            ("[2001:db8::7]", "2001:db8::7"),
            ("::ffff:203.0.113.7", "203.0.113.7"),
        ] {
            assert_eq!(
                xff("10.0.0.5", Some(value)).client,
                Some(ip(client)),
                "{value}"
            );
        }
        for value in [
            "203.0.113.7,",
            "203.0.113.7:0x50",
            "203.0.113.7:99999",
            "[2001:db8::7",
            "2001:db8::7%eth0",
            "_hidden",
            "203.0.113.7 extra",
        ] {
            assert_eq!(
                xff("10.0.0.5", Some(value)).fallback,
                Some(Fallback::Malformed),
                "{value}"
            );
        }
    }

    #[test]
    fn several_lines_are_one_list_and_empty_values_are_no_header() {
        let r = run(
            "10.0.0.5",
            "x-forwarded-for",
            &["6.6.6.6", "203.0.113.7, 10.0.0.9"],
            2,
        );
        assert_eq!(r.client, Some(ip("203.0.113.7")));
        assert_eq!(r.chain, [ip("203.0.113.7"), ip("10.0.0.9")]);
        let empty = run("10.0.0.5", "x-forwarded-for", &["", " "], 2);
        assert_eq!((empty.client, empty.fallback), (Some(ip("10.0.0.5")), None));
    }

    #[test]
    fn ten_hops_resolve_and_a_huge_garbage_prefix_is_never_parsed() {
        let hops: Vec<String> = (1..=9).map(|i| format!("10.0.0.{i}")).collect();
        let value = format!("203.0.113.7, {}", hops.join(", "));
        let r = run("10.0.0.100", "x-forwarded-for", &[&value], 10);
        assert_eq!(r.client, Some(ip("203.0.113.7")));
        assert_eq!(r.chain.len(), 10);
        let garbage = format!("{}, 203.0.113.7", "x".repeat(60_000));
        let r = run("10.0.0.5", "x-forwarded-for", &[&garbage], 1);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
    }

    /// A prefix of about 1 MiB of empty entries (the HTTP/1 header cap)
    /// left of the client is never parsed, in both modes; a value of only
    /// commas is no header.
    #[test]
    fn a_prefix_of_empty_entries_that_fills_the_header_cap_is_never_parsed() {
        let commas = ", ".repeat(520_000);
        let value = format!("{commas}203.0.113.7");
        let r = run("10.0.0.5", "x-forwarded-for", &[&value], 10);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
        let value = format!("{commas}for=203.0.113.7");
        let r = run("10.0.0.5", "forwarded", &[&value], 10);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
        for name in ["x-forwarded-for", "forwarded"] {
            let r = run("10.0.0.5", name, &[&commas], 10);
            assert_eq!(
                (r.client, r.fallback),
                (Some(ip("10.0.0.5")), None),
                "{name}"
            );
        }
    }

    /// `", ,"` holds only empty values, so it is no header; an empty entry
    /// beside an address is `malformed` once examined.
    #[test]
    fn only_empty_entries_are_no_header_but_an_examined_empty_entry_is_malformed() {
        for value in [", ,", " , ", ","] {
            let r = xff("10.0.0.5", Some(value));
            assert_eq!(
                (r.client, r.fallback),
                (Some(ip("10.0.0.5")), None),
                "{value}"
            );
            assert_eq!(r.forwarded_for().as_deref(), Some("10.0.0.5"), "{value}");
        }
        for value in [
            "203.0.113.7, , 10.0.0.9",
            "203.0.113.7, ",
            ", , 203.0.113.7, ",
        ] {
            assert_eq!(
                xff("10.0.0.5", Some(value)).fallback,
                Some(Fallback::Malformed),
                "{value}"
            );
        }
        // Empty entries left of the client are never examined.
        let r = xff("10.0.0.5", Some(", , 203.0.113.7"));
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
    }

    /// Owner decision B: each `Forwarded` line is tokenised on its own,
    /// right to left, and a line left of the stopping point never is.
    #[test]
    fn forwarded_lines_are_tokenised_separately_from_the_right() {
        let fwd = |lines: &[&str], max_hops| run("10.0.0.5", "forwarded", lines, max_hops);
        // A client's broken line, then the proxy's own line: the real client.
        let r = fwd(&["for=\"x", "for=198.51.100.9"], 2);
        assert_eq!((r.client, r.fallback), (Some(ip("198.51.100.9")), None));
        assert_eq!(r.forwarded_for().as_deref(), Some("198.51.100.9, 10.0.0.5"));
        let r = fwd(&["for=\"x", "for=198.51.100.9, for=10.0.0.9"], 2);
        assert_eq!(r.chain, [ip("198.51.100.9"), ip("10.0.0.9")]);
        // The proxy appends on the same line: that line cannot be tokenised.
        for lines in [
            &["for=\"x, for=198.51.100.9"][..],
            &["for=203.0.113.1", "for=\"x, for=198.51.100.9"][..],
            &["for=198.51.100.9", "for=10.0.0.9, for=\"x"][..],
        ] {
            let r = fwd(lines, 2);
            assert_eq!(
                (r.client, r.fallback),
                (Some(ip("10.0.0.5")), Some(Fallback::Malformed)),
                "{lines:?}"
            );
        }
        // Broken and unparsable lines left of an untrusted hop are never read.
        let r = fwd(
            &[
                "for=\"x",
                "for=unknown;;",
                "for=6.6.6.6, for=203.0.113.7;proto=https",
            ],
            2,
        );
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
        // max_hops across lines: every examined hop trusted and more remain.
        let r = fwd(&["for=203.0.113.7", "for=10.0.0.8", "for=10.0.0.9"], 2);
        assert_eq!(
            (r.client, r.fallback),
            (Some(ip("10.0.0.5")), Some(Fallback::TooManyHops))
        );
        let r = fwd(&["for=\"x", "for=10.0.0.8", "for=10.0.0.9"], 2);
        assert_eq!(
            r.fallback,
            Some(Fallback::TooManyHops),
            "a broken line left of max_hops is never read"
        );
        let r = fwd(
            &[
                "for=203.0.113.7, for=10.0.0.7",
                "for=10.0.0.8, for=10.0.0.9",
            ],
            3,
        );
        assert_eq!(r.fallback, Some(Fallback::TooManyHops));
        // Exactly max_hops trusted hops across lines: the leftmost is the client.
        let r = fwd(&["for=10.0.0.8", "for=10.0.0.9"], 2);
        assert_eq!((r.client, r.fallback), (Some(ip("10.0.0.8")), None));
        // Existing rules hold per line: case-insensitive `for`, quoted
        // strings, a mapped address canonicalised, repeated `for` malformed.
        let r = fwd(&["FOR=\"[::ffff:10.0.0.8]\"", "For=\"10.0.0.9:80\""], 2);
        assert_eq!(r.chain, [ip("10.0.0.8"), ip("10.0.0.9")]);
        for bad in ["for=_obf", "for=unknown", "for=10.0.0.8;for=10.0.0.9"] {
            assert_eq!(
                fwd(&["for=203.0.113.7", bad], 2).fallback,
                Some(Fallback::Malformed),
                "{bad}"
            );
        }
    }

    #[test]
    fn forwarded_mode() {
        let fwd = |lines: &[&str]| run("10.0.0.5", "forwarded", lines, 2);
        let r = fwd(&["for=6.6.6.6, For=\"[2001:db8::7]:4711\";proto=https"]);
        assert_eq!(r.client, Some(ip("2001:db8::7")));
        let r = fwd(&["for=203.0.113.7;by=10.0.0.5", "for=\"10.0.0.9:80\""]);
        assert_eq!(r.chain, [ip("203.0.113.7"), ip("10.0.0.9")]);
        // A comma inside a quoted-string is not an element boundary.
        let r = fwd(&["for=203.0.113.7;host=\"a,b\""]);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
        for value in [
            "for=unknown",
            "for=_hidden",
            "by=10.0.0.1",
            "for=203.0.113.7;for=203.0.113.8",
            "for=2001:db8::7",
            "for=\"203.0.113.7",
            "for=1.2.3.4, for=\"unterminated",
        ] {
            assert_eq!(fwd(&[value]).fallback, Some(Fallback::Malformed), "{value}");
        }
        // X-Forwarded-For is ignored in Forwarded mode.
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request
            .append_header("x-forwarded-for", "203.0.113.7")
            .unwrap();
        let r = resolve(
            Some(ip("10.0.0.5")),
            Some(&config(ForwardedHeader::Forwarded, 2)),
            &request.headers,
        );
        assert_eq!(r.client, Some(ip("10.0.0.5")));
    }
}
