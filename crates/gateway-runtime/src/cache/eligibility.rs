//! Which requests may use the cache (design sections 6.1 and 7.1), as one
//! pure function of the request, the route's modifier and the policy. The
//! request path, `gatewayd explain` and the tests all call `decide`.

use std::fmt::Write;

use gateway_config::{CompiledCache, Operations};

use super::Bypass;
use super::key::accept_encoding_class;

/// Longest value of a keyed (`vary`) header, in bytes.
pub(crate) const MAX_VARY_VALUE_BYTES: usize = 256;

/// A header value as the text `decide` works on. A value that is valid UTF-8
/// is itself. Any other value keeps its lossy reading, so a directive such as
/// `no-store` is still found, followed by a NUL and the hex of its bytes: a
/// value read off the wire never holds a NUL, so two different byte values
/// never become the same text and never share a key.
pub(crate) fn header_text(bytes: &[u8]) -> String {
    match std::str::from_utf8(bytes) {
        Ok(text) => text.to_string(),
        Err(_) => {
            let mut out = String::from_utf8_lossy(bytes).into_owned();
            out.push('\0');
            for byte in bytes {
                let _ = write!(out, "{byte:02x}");
            }
            out
        }
    }
}

/// Headers forwarded and not keyed because no sensible upstream varies on
/// them (class B of the design), plus the two conditional headers the cache
/// answers itself. `sec-*` is matched by prefix.
const ALLOW_LIST: [&str; 20] = [
    "accept",
    "accept-charset",
    "accept-language",
    "user-agent",
    "cache-control",
    "pragma",
    "connection",
    "keep-alive",
    "te",
    "via",
    "referer",
    "dnt",
    "priority",
    "upgrade-insecure-requests",
    "traceparent",
    "tracestate",
    "baggage",
    "x-request-id",
    "if-none-match",
    "if-modified-since",
];

// Removed by `sanitize_forwarding_headers` before the upstream sees the
// request (class R), so they cannot make two callers differ. It is the very
// list that function removes, so the two cannot drift apart.
use crate::proxy::FORWARDING_HEADERS as REMOVED_BY_GATEWAY;

const METHOD_OVERRIDE: [&str; 3] = [
    "x-http-method-override",
    "x-http-method",
    "x-method-override",
];

/// Query parameters that carry a credential, matched case-insensitively on
/// the undecoded name.
const QUERY_CREDENTIALS: [&str; 5] = ["access_token", "api_key", "apikey", "token", "signature"];

/// The request as the cache sees it.
pub(crate) struct Request<'a> {
    pub method: &'a str,
    pub stream: bool,
    /// Header lines as the client sent them; names are lowercase.
    pub headers: &'a [(String, String)],
    /// The route's request header modifier, when it has one.
    pub modifier: Option<&'a Operations>,
    /// The `Host` the route's rewrite sends, when it has one.
    pub rewritten_host: Option<&'a str>,
    /// The authority of an absolute-form target or of an HTTP/2 request.
    pub authority: Option<&'a str>,
    /// The effective path and query, as the upstream is sent them.
    pub target: &'a str,
}

/// What a cache-eligible request is keyed on.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Keyed {
    pub host: String,
    pub target: String,
    pub accept_encoding: u32,
    pub vary: Vec<(String, Option<String>)>,
}

#[derive(Default)]
struct Scan {
    request_body: bool,
    range: bool,
    precondition: bool,
    no_store: bool,
    authorization: bool,
    cookie: bool,
    origin: bool,
    listed: bool,
    unknown: bool,
    method_override: bool,
    host: Option<String>,
    /// A second `Host` line: routing reads the first, a key would read the last.
    duplicate_host: bool,
    accept_encoding: Vec<String>,
}

pub(crate) fn decide(policy: &CompiledCache, request: &Request<'_>) -> Result<Keyed, Bypass> {
    if request.method != "GET" && request.method != "HEAD" {
        return Err(Bypass::Method);
    }
    if request.stream {
        return Err(Bypass::Stream);
    }
    let scan = scan(policy, request);
    if scan.request_body {
        return Err(Bypass::RequestBody);
    }
    if scan.range {
        return Err(Bypass::Range);
    }
    if scan.precondition {
        return Err(Bypass::Precondition);
    }
    if scan.no_store {
        return Err(Bypass::RequestNoStore);
    }
    if scan.authorization {
        return Err(Bypass::Authorization);
    }
    if scan.cookie {
        return Err(Bypass::Cookie);
    }
    if scan.origin {
        return Err(Bypass::Origin);
    }
    if scan.listed {
        return Err(Bypass::ListedHeader);
    }
    // The two specific reasons come before the catch-all, so the log names
    // the real cause of a bypass.
    if scan.method_override {
        return Err(Bypass::MethodOverride);
    }
    if query_has_credential(policy, request.target) {
        return Err(Bypass::QueryCredential);
    }
    if scan.unknown {
        return Err(Bypass::UnknownHeader);
    }
    // Routing and the upstream may read one `Host` line and a key another, so
    // a request with two is never keyed.
    if scan.duplicate_host {
        return Err(Bypass::HostMismatch);
    }
    let host = effective_host(request, scan.host.as_deref())?;
    let lines: Vec<&str> = scan.accept_encoding.iter().map(String::as_str).collect();
    let accept_encoding = accept_encoding_class(&lines).ok_or(Bypass::AcceptEncoding)?;
    let vary = keyed_values(policy, request)?;
    Ok(Keyed {
        host,
        target: request.target.to_string(),
        accept_encoding,
        vary,
    })
}

fn scan(policy: &CompiledCache, request: &Request<'_>) -> Scan {
    let mut scan = Scan::default();
    for (name, value) in request.headers {
        let name = name.as_str();
        // A credential is judged on what the client sent, before the modifier
        // is looked at: a route that strips `cookie2` or an `x-zaaf-auth-*`
        // header from the upstream request has still authenticated or
        // personalised this request, and its answer is not for everyone.
        match name {
            "authorization" | "proxy-authorization" => scan.authorization = true,
            "cookie" | "cookie2" => scan.cookie = true,
            _ if name.starts_with("x-zaaf-auth") => scan.authorization = true,
            _ if is_key_header(policy, name) => scan.authorization = true,
            _ => {}
        }
        // The operator's stop list comes before every `continue` below, the
        // modifier's included: a header the operator lists bypasses whatever
        // the modifier does to it, and so do the headers the cache handles
        // itself (`accept-encoding`, `host`, `content-length`, `origin` on a
        // `cors` route, the headers the gateway removes).
        if policy.bypass_request_headers.iter().any(|b| b == name) {
            scan.listed = true;
        }
        // A header the modifier removes or sets is not the client's:
        // the upstream gets nothing, or a value that is the same for everyone.
        if let Some(ops) = request.modifier
            && (ops.remove.iter().any(|r| r == name) || ops.set.iter().any(|(s, _)| s == name))
        {
            continue;
        }
        if REMOVED_BY_GATEWAY.contains(&name) {
            continue;
        }
        match name {
            "host" => {
                if scan.host.is_some() {
                    scan.duplicate_host = true;
                }
                scan.host = Some(value.clone());
                continue;
            }
            "accept-encoding" => {
                scan.accept_encoding.push(value.clone());
                continue;
            }
            "content-length" => {
                if value.trim().parse::<u64>().map_or(true, |n| n > 0) {
                    scan.request_body = true;
                }
                continue;
            }
            "transfer-encoding" => {
                scan.request_body = true;
                continue;
            }
            "range" | "if-range" => scan.range = true,
            "if-match" | "if-unmodified-since" => scan.precondition = true,
            "origin" => {
                if !policy.route_binds_cors {
                    scan.origin = true;
                }
                continue;
            }
            "cache-control" if has_directive(value, "no-store") => scan.no_store = true,
            _ => {}
        }
        if METHOD_OVERRIDE.contains(&name) {
            scan.method_override = true;
        }
        if name == "cache-control" || is_known(policy, name) {
            continue;
        }
        scan.unknown = true;
    }
    scan
}

/// True for a header that carries an API key on this route, in any case and
/// with `_` for `-`: the spellings the gateway removes before the upstream,
/// so a request that has one has a credential.
fn is_key_header(policy: &CompiledCache, name: &str) -> bool {
    !policy.credential_headers.is_empty()
        && policy
            .credential_headers
            .iter()
            .any(|header| header.eq_ignore_ascii_case(&name.replace('_', "-")))
}

/// True for a name that is allow-listed, keyed or declared irrelevant, and
/// for the headers already handled by a specific reason.
fn is_known(policy: &CompiledCache, name: &str) -> bool {
    ALLOW_LIST.contains(&name)
        || name.starts_with("sec-")
        || policy.vary.iter().any(|v| v == name)
        || policy.ignore_request_headers.iter().any(|v| v == name)
        // These set their own reason above; they must not also read as unknown.
        || matches!(
            name,
            "range" | "if-range" | "if-match" | "if-unmodified-since" | "authorization"
                | "proxy-authorization" | "cookie" | "cookie2"
        )
        || name.starts_with("x-zaaf-auth")
}

fn has_directive(value: &str, wanted: &str) -> bool {
    // `header_text` appends a NUL and the hex of a value that is not UTF-8;
    // the directives are the text before it, wherever the bad byte was.
    let value = value.split('\0').next().unwrap_or("");
    value.split(',').any(|directive| {
        let name = directive.split('=').next().unwrap_or("").trim();
        name.eq_ignore_ascii_case(wanted)
    })
}

fn query_has_credential(policy: &CompiledCache, target: &str) -> bool {
    let Some((_, query)) = target.split_once('?') else {
        return false;
    };
    query.split('&').any(|pair| {
        let name = pair.split('=').next().unwrap_or("");
        QUERY_CREDENTIALS
            .iter()
            .any(|c| c.eq_ignore_ascii_case(name))
            || policy
                .bypass_query_params
                .iter()
                .any(|c| c.eq_ignore_ascii_case(name))
    })
}

fn effective_host(request: &Request<'_>, header: Option<&str>) -> Result<String, Bypass> {
    if let (Some(host), Some(authority)) = (header, request.authority)
        && !host.eq_ignore_ascii_case(authority)
    {
        return Err(Bypass::HostMismatch);
    }
    let sent = request.rewritten_host.or(header).or(request.authority);
    // A route has hostnames, so a request with no host cannot have matched;
    // an empty host is never keyed.
    sent.map(str::to_string).ok_or(Bypass::HostMismatch)
}

/// The values of the `vary` headers as the upstream will receive them: every
/// line, in order, joined with `, `, after the route's modifier.
fn keyed_values(
    policy: &CompiledCache,
    request: &Request<'_>,
) -> Result<Vec<(String, Option<String>)>, Bypass> {
    if policy.vary.is_empty() {
        return Ok(Vec::new());
    }
    let mut effective: Vec<(String, String)> = request.headers.to_vec();
    if let Some(ops) = request.modifier {
        ops.apply_to_headers(&mut effective);
    }
    let mut out = Vec::with_capacity(policy.vary.len());
    for name in &policy.vary {
        let lines: Vec<&str> = effective
            .iter()
            .filter(|(n, _)| n == name)
            .map(|(_, v)| v.trim())
            .collect();
        if lines.is_empty() {
            out.push((name.clone(), None));
            continue;
        }
        let joined = lines.join(", ");
        if joined.len() > MAX_VARY_VALUE_BYTES {
            return Err(Bypass::VaryValueTooLong);
        }
        out.push((name.clone(), Some(joined)));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::CachePartition;

    fn policy() -> CompiledCache {
        CompiledCache {
            policy_id: "c".into(),
            default_ttl_seconds: Some(60),
            max_ttl_seconds: 300,
            negative_max_seconds: 0,
            max_body_bytes: 1_048_576,
            max_head_bytes: 16_384,
            max_bytes: None,
            vary: Vec::new(),
            ignore_request_headers: Vec::new(),
            bypass_request_headers: Vec::new(),
            bypass_query_params: Vec::new(),
            revision: 0,
            partition: CachePartition::None,
            route_binds_cors: false,
            credential_headers: Vec::new(),
        }
    }

    fn headers(list: &[(&str, &str)]) -> Vec<(String, String)> {
        list.iter()
            .map(|(n, v)| (n.to_string(), v.to_string()))
            .collect()
    }

    fn run(policy: &CompiledCache, list: &[(&str, &str)]) -> Result<Keyed, Bypass> {
        let list = headers(list);
        decide(
            policy,
            &Request {
                method: "GET",
                stream: false,
                headers: &list,
                modifier: None,
                rewritten_host: None,
                authority: None,
                target: "/a?x=1",
            },
        )
    }

    #[test]
    fn a_plain_request_is_keyed_on_host_target_and_encoding() {
        let keyed = run(
            &policy(),
            &[("host", "api.example"), ("accept-encoding", "gzip")],
        )
        .unwrap();
        assert_eq!(keyed.host, "api.example");
        assert_eq!(keyed.target, "/a?x=1");
        assert_ne!(keyed.accept_encoding, 0);
        assert!(keyed.vary.is_empty());
    }

    #[test]
    fn every_bypass_has_a_request_that_reaches_it() {
        let p = policy();
        let host = ("host", "h");
        #[allow(clippy::type_complexity)]
        let cases: Vec<(&str, Vec<(&str, &str)>, Bypass)> = vec![
            (
                "body",
                vec![host, ("content-length", "5")],
                Bypass::RequestBody,
            ),
            (
                "bad length",
                vec![host, ("content-length", "x")],
                Bypass::RequestBody,
            ),
            (
                "te",
                vec![host, ("transfer-encoding", "chunked")],
                Bypass::RequestBody,
            ),
            ("range", vec![host, ("range", "bytes=0-1")], Bypass::Range),
            ("if-range", vec![host, ("if-range", "x")], Bypass::Range),
            (
                "if-match",
                vec![host, ("if-match", "*")],
                Bypass::Precondition,
            ),
            (
                "ius",
                vec![host, ("if-unmodified-since", "x")],
                Bypass::Precondition,
            ),
            (
                "no-store",
                vec![host, ("cache-control", "max-age=0, No-Store")],
                Bypass::RequestNoStore,
            ),
            (
                "auth",
                vec![host, ("authorization", "x")],
                Bypass::Authorization,
            ),
            (
                "proxy auth",
                vec![host, ("proxy-authorization", "x")],
                Bypass::Authorization,
            ),
            ("cookie", vec![host, ("cookie", "a=b")], Bypass::Cookie),
            ("cookie2", vec![host, ("cookie2", "a=b")], Bypass::Cookie),
            (
                "origin",
                vec![host, ("origin", "https://a")],
                Bypass::Origin,
            ),
            (
                "override",
                vec![host, ("x-http-method-override", "DELETE")],
                Bypass::MethodOverride,
            ),
            (
                "override2",
                vec![host, ("x-method-override", "PUT")],
                Bypass::MethodOverride,
            ),
            (
                "override3",
                vec![host, ("x-http-method", "PUT")],
                Bypass::MethodOverride,
            ),
            (
                "gateway auth header",
                vec![host, ("x-zaaf-auth-user", "u")],
                Bypass::Authorization,
            ),
            (
                "unknown",
                vec![host, ("x-tenant-id", "7")],
                Bypass::UnknownHeader,
            ),
            (
                "api key header",
                vec![host, ("x-api-key", "k")],
                Bypass::UnknownHeader,
            ),
            (
                "expect",
                vec![host, ("expect", "100-continue")],
                Bypass::UnknownHeader,
            ),
            (
                "upgrade",
                vec![host, ("upgrade", "h2c")],
                Bypass::UnknownHeader,
            ),
            (
                "two host lines",
                vec![host, ("host", "other")],
                Bypass::HostMismatch,
            ),
        ];
        for (name, list, expected) in cases {
            assert_eq!(run(&p, &list).unwrap_err(), expected, "{name}");
        }
    }

    #[test]
    fn the_allow_list_and_the_gateways_own_removals_do_not_bypass() {
        let list = [
            ("host", "h"),
            ("accept", "*/*"),
            ("accept-language", "fr"),
            ("user-agent", "curl"),
            ("referer", "https://x"),
            ("sec-fetch-mode", "cors"),
            ("traceparent", "00-aa-bb-01"),
            ("x-request-id", "r1"),
            ("if-none-match", "\"a\""),
            ("if-modified-since", "x"),
            ("cache-control", "max-age=0"),
            ("pragma", "no-cache"),
            ("x-forwarded-for", "1.2.3.4"),
            ("x-real-ip", "1.2.3.4"),
            ("forwarded", "for=1.2.3.4"),
            ("content-length", "0"),
        ];
        assert!(run(&policy(), &list).is_ok());
    }

    #[test]
    fn the_operators_lists_decide_the_rest() {
        let mut p = policy();
        p.ignore_request_headers = vec!["x-trace-flags".into()];
        p.vary = vec!["x-tenant-id".into()];
        p.bypass_request_headers = vec!["user-agent".into()];
        let host = ("host", "h");
        assert!(run(&p, &[host, ("x-trace-flags", "1")]).is_ok());
        assert_eq!(
            run(&p, &[host, ("user-agent", "a")]).unwrap_err(),
            Bypass::ListedHeader
        );
        let a = run(&p, &[host, ("x-tenant-id", "a")]).unwrap();
        let b = run(&p, &[host, ("x-tenant-id", "b")]).unwrap();
        let none = run(&p, &[host]).unwrap();
        assert_ne!(a.vary, b.vary);
        assert_ne!(a.vary, none.vary);
        assert_eq!(none.vary, vec![("x-tenant-id".to_string(), None)]);
    }

    #[test]
    fn vary_lines_are_joined_trimmed_and_bounded() {
        let mut p = policy();
        p.vary = vec!["accept-language".into()];
        let host = ("host", "h");
        let keyed = run(
            &p,
            &[host, ("accept-language", " fr "), ("accept-language", "en")],
        )
        .unwrap();
        assert_eq!(keyed.vary[0].1.as_deref(), Some("fr, en"));
        let long = "x".repeat(257);
        assert_eq!(
            run(&p, &[host, ("accept-language", long.as_str())]).unwrap_err(),
            Bypass::VaryValueTooLong
        );
        let exact = "x".repeat(256);
        assert!(run(&p, &[host, ("accept-language", exact.as_str())]).is_ok());
    }

    #[test]
    fn the_modifier_decides_what_the_upstream_receives() {
        let mut p = policy();
        p.vary = vec!["x-region".into()];
        let ops = Operations {
            remove: vec!["x-tenant-id".into()],
            set: vec![("x-region".into(), "eu".into())],
            add: vec![],
        };
        let list = headers(&[("host", "h"), ("x-tenant-id", "7"), ("x-region", "us")]);
        let keyed = decide(
            &p,
            &Request {
                method: "GET",
                stream: false,
                headers: &list,
                modifier: Some(&ops),
                rewritten_host: None,
                authority: None,
                target: "/",
            },
        )
        .unwrap();
        // The removed header no longer bypasses, and the set header keys as the constant.
        assert_eq!(
            keyed.vary,
            vec![("x-region".to_string(), Some("eu".to_string()))]
        );
    }

    #[test]
    fn origin_is_removed_on_a_cors_route_and_bypasses_elsewhere() {
        let mut p = policy();
        let host = ("host", "h");
        assert_eq!(
            run(&p, &[host, ("origin", "https://a")]).unwrap_err(),
            Bypass::Origin
        );
        p.route_binds_cors = true;
        assert!(run(&p, &[host, ("origin", "https://a")]).is_ok());
    }

    #[test]
    fn a_credential_in_the_query_bypasses_by_name_in_any_case() {
        let mut p = policy();
        p.bypass_query_params = vec!["session".into()];
        for target in [
            "/a?token=1",
            "/a?x=1&API_KEY=2",
            "/a?access_token",
            "/a?Signature=3",
            "/a?session=9",
        ] {
            let list = headers(&[("host", "h")]);
            let result = decide(
                &p,
                &Request {
                    method: "GET",
                    stream: false,
                    headers: &list,
                    modifier: None,
                    rewritten_host: None,
                    authority: None,
                    target,
                },
            );
            assert_eq!(result.unwrap_err(), Bypass::QueryCredential, "{target}");
        }
        let list = headers(&[("host", "h")]);
        let fine = decide(
            &p,
            &Request {
                method: "GET",
                stream: false,
                headers: &list,
                modifier: None,
                rewritten_host: None,
                authority: None,
                target: "/a?tokens=1&x=token",
            },
        );
        assert!(fine.is_ok());
    }

    #[test]
    fn method_stream_and_host_rules() {
        let p = policy();
        let list = headers(&[("host", "h")]);
        let mut req = Request {
            method: "POST",
            stream: false,
            headers: &list,
            modifier: None,
            rewritten_host: None,
            authority: None,
            target: "/",
        };
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::Method);
        req.method = "HEAD";
        assert!(decide(&p, &req).is_ok());
        req.stream = true;
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::Stream);
        req.stream = false;
        req.authority = Some("other");
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::HostMismatch);
        req.authority = Some("H");
        assert!(decide(&p, &req).is_ok());
        req.rewritten_host = Some("backend.internal");
        assert_eq!(decide(&p, &req).unwrap().host, "backend.internal");
        let none = headers(&[]);
        req.headers = &none;
        req.rewritten_host = None;
        assert_eq!(decide(&p, &req).unwrap().host, "H");
        req.authority = None;
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::HostMismatch);
    }
    #[test]
    fn a_listed_header_bypasses_even_when_the_cache_handles_it_itself() {
        // Each of these is read by `scan` before any allow-list test, so only a
        // check at the top of the loop honours the operator's stop list.
        for (name, value, cors) in [
            ("accept-encoding", "gzip", false),
            ("origin", "https://a", true),
            ("host", "h", false),
            ("content-length", "0", false),
            ("x-forwarded-for", "1.2.3.4", false),
            ("accept", "*/*", false),
            ("user-agent", "curl", false),
        ] {
            let mut p = policy();
            p.route_binds_cors = cors;
            let list: Vec<(&str, &str)> = if name == "host" {
                vec![("host", "h")]
            } else {
                vec![("host", "h"), (name, value)]
            };
            assert!(run(&p, &list).is_ok(), "{name} is fine when not listed");
            p.bypass_request_headers = vec![name.to_string()];
            assert_eq!(
                run(&p, &list).unwrap_err(),
                Bypass::ListedHeader,
                "{name} is listed"
            );
        }
    }

    #[test]
    fn a_request_with_two_host_lines_is_never_keyed() {
        let p = policy();
        // Routing reads the first line; a key built from the last would store
        // the first host's answer under the second host.
        let two = [("host", "a.example"), ("host", "b.example")];
        assert_eq!(run(&p, &two).unwrap_err(), Bypass::HostMismatch);
        assert_eq!(
            run(&p, &[("host", "a.example"), ("host", "a.example")]).unwrap_err(),
            Bypass::HostMismatch,
            "even an identical repeat"
        );
        assert_eq!(run(&p, &[("host", "a.example")]).unwrap().host, "a.example");
    }

    #[test]
    fn different_byte_values_of_a_vary_header_do_not_share_a_key() {
        let mut p = policy();
        p.vary = vec!["x-v".into()];
        let host = ("host", "h");
        let (e9, e8) = (header_text(b"caf\xe9"), header_text(b"caf\xe8"));
        let a = run(&p, &[host, ("x-v", e9.as_str())]).unwrap();
        let b = run(&p, &[host, ("x-v", e8.as_str())]).unwrap();
        assert_ne!(a.vary, b.vary, "a lossy reading would make these equal");
        // A value that is valid UTF-8 is itself, and never equals an escaped one.
        assert_eq!(header_text("caf\u{e9}".as_bytes()), "caf\u{e9}");
        assert_ne!(header_text(b"\xe9"), header_text("\u{fffd}".as_bytes()));
        // A directive in a value that is not UTF-8 is still found.
        let cc = header_text(b"no-store, x=\xe9");
        assert_eq!(
            run(&policy(), &[host, ("cache-control", cc.as_str())]).unwrap_err(),
            Bypass::RequestNoStore
        );
    }

    fn run_with_modifier(
        policy: &CompiledCache,
        list: &[(&str, &str)],
        ops: &Operations,
    ) -> Result<Keyed, Bypass> {
        let list = headers(list);
        decide(
            policy,
            &Request {
                method: "GET",
                stream: false,
                headers: &list,
                modifier: Some(ops),
                rewritten_host: None,
                authority: None,
                target: "/a",
            },
        )
    }

    #[test]
    fn a_credential_the_modifier_removes_or_sets_still_bypasses() {
        let host = ("host", "h");
        for (name, expected) in [
            ("authorization", Bypass::Authorization),
            ("proxy-authorization", Bypass::Authorization),
            ("x-zaaf-auth-user", Bypass::Authorization),
            ("x-zaaf-auth", Bypass::Authorization),
            ("cookie", Bypass::Cookie),
            ("cookie2", Bypass::Cookie),
        ] {
            let removes = Operations {
                remove: vec![name.into()],
                set: vec![],
                add: vec![],
            };
            let sets = Operations {
                remove: vec![],
                set: vec![(name.into(), "fixed".into())],
                add: vec![],
            };
            for (what, ops) in [("removes", &removes), ("sets", &sets)] {
                assert_eq!(
                    run_with_modifier(&policy(), &[host, (name, "secret")], ops).unwrap_err(),
                    expected,
                    "the modifier {what} {name}"
                );
            }
        }
    }

    #[test]
    fn an_api_key_header_bypasses_whatever_the_modifier_or_the_operator_does_to_it() {
        let host = ("host", "h");
        let mut keyed = policy();
        keyed.credential_headers = vec!["x-api-key".into(), "x-partner-token".into()];
        for name in [
            "x-api-key",
            "x_api_key",
            "x-partner-token",
            "x_partner_token",
        ] {
            assert_eq!(
                run(&keyed, &[host, (name, "secret")]).unwrap_err(),
                Bypass::Authorization,
                "{name}"
            );
            let removes = Operations {
                remove: vec![name.into()],
                set: vec![],
                add: vec![],
            };
            assert_eq!(
                run_with_modifier(&keyed, &[host, (name, "secret")], &removes).unwrap_err(),
                Bypass::Authorization,
                "the modifier removes {name}"
            );
            let mut ignoring = keyed.clone();
            ignoring.ignore_request_headers = vec![name.replace('_', "-")];
            assert_eq!(
                run(&ignoring, &[host, (name, "secret")]).unwrap_err(),
                Bypass::Authorization,
                "the operator ignores {name}"
            );
        }
        // A route that binds no key policy has no key header: the same name
        // is an unknown header, as before.
        assert_eq!(
            run(&policy(), &[host, ("x-api-key", "secret")]).unwrap_err(),
            Bypass::UnknownHeader
        );
        // Without a key the request is still keyed.
        assert!(run(&keyed, &[host]).is_ok());
    }

    #[test]
    fn a_header_the_modifier_removes_that_is_not_a_credential_does_not_bypass() {
        let ops = Operations {
            remove: vec!["x-tenant-id".into(), "x-http-method-override".into()],
            set: vec![],
            add: vec![],
        };
        let list = [("host", "h"), ("x-tenant-id", "7")];
        assert!(run_with_modifier(&policy(), &list, &ops).is_ok());
        // Without the modifier the same request does bypass.
        assert_eq!(run(&policy(), &list).unwrap_err(), Bypass::UnknownHeader);
    }

    #[test]
    fn a_bad_byte_before_no_store_does_not_hide_it() {
        let host = ("host", "h");
        for raw in [
            &b"x=\xff, no-store"[..],
            b"\xff, no-store",
            b"no-store, x=\xff",
            b"x=\xff, no-store, y=\xfe",
            b"max-age=0, \xffno-cache\xff, NO-STORE",
        ] {
            let value = header_text(raw);
            assert_eq!(
                run(&policy(), &[host, ("cache-control", value.as_str())]).unwrap_err(),
                Bypass::RequestNoStore,
                "{raw:?}"
            );
        }
        let fine = header_text(b"x=\xff, max-age=0");
        assert!(run(&policy(), &[host, ("cache-control", fine.as_str())]).is_ok());
    }

    #[test]
    fn a_listed_header_bypasses_even_when_the_modifier_removes_or_sets_it() {
        let mut p = policy();
        p.bypass_request_headers = vec!["x-api-key".into()];
        let removes = Operations {
            remove: vec!["x-api-key".into()],
            set: vec![],
            add: vec![],
        };
        let sets = Operations {
            remove: vec![],
            set: vec![("x-api-key".into(), "fixed".into())],
            add: vec![],
        };
        let list = [("host", "h"), ("x-api-key", "k")];
        for (what, ops) in [("removes", &removes), ("sets", &sets)] {
            assert_eq!(
                run_with_modifier(&p, &list, ops).unwrap_err(),
                Bypass::ListedHeader,
                "the modifier {what} a listed header"
            );
        }
        // A header that is not listed still follows the modifier.
        assert!(run_with_modifier(&policy(), &list, &removes).is_ok());
    }
}
