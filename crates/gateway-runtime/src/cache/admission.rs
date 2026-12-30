//! Which responses may be stored and for how long (design sections 7.2 and
//! 7.3), as pure functions of the response head, so the rules are tested
//! without a proxy.

use std::time::{Duration, SystemTime};

use gateway_config::CompiledCache;
use pingora::http::ResponseHeader;

use super::NotStored;
use super::key::{
    BR, DEFLATE, GZIP, NO_IDENTITY, NOT_BR, NOT_DEFLATE, NOT_GZIP, NOT_ZSTD, STAR, ZSTD,
};

/// Most header lines a stored head may have (Pingora's serialiser stops at 256).
const MAX_HEAD_HEADERS: usize = 128;

/// The verdict for a storable response.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Admitted {
    /// How much longer the entry is fresh.
    pub fresh_for: Duration,
    /// The age the response already had when it arrived; the entry's
    /// reference epoch is `now - initial_age`.
    pub initial_age: Duration,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Seconds {
    Valid(u64),
    Invalid,
}

#[derive(Default)]
struct Directives {
    /// A `Cache-Control` line that is not text, or a quote that never closes:
    /// what the directives say cannot be known, so nothing is stored.
    unreadable: bool,
    no_store: bool,
    private: bool,
    no_cache: bool,
    max_age: Option<Seconds>,
    s_maxage: Option<Seconds>,
}

/// The header lines that are text. A line that is not is left out here, so a
/// caller that cares what it says must ask `has_non_text` and fail closed.
fn lines<'a>(head: &'a ResponseHeader, name: &str) -> Vec<&'a str> {
    head.headers
        .get_all(name)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .collect()
}

/// True when some line of the header holds a byte that is not visible ASCII.
fn has_non_text(head: &ResponseHeader, name: &str) -> bool {
    head.headers
        .get_all(name)
        .iter()
        .any(|v| v.to_str().is_err())
}

/// A plain run of ASCII digits: no sign, no spaces, no empty value.
fn digits(text: &str) -> Option<u64> {
    if text.is_empty() || !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    text.parse().ok()
}

/// One `Cache-Control` directive. `spaced` is set when it has whitespace next
/// to the `=`, which is not a valid delta-seconds form.
struct Directive {
    name: String,
    value: Option<String>,
    spaced: bool,
}

/// Splits a `Cache-Control` value at commas outside quotes. The flag is false
/// when a quote is never closed.
fn directives_of(value: &str) -> (Vec<Directive>, bool) {
    let mut out = Vec::new();
    let mut current = String::new();
    let mut quoted = false;
    let mut escaped = false;
    let mut push = |current: &mut String| {
        let text = current.trim();
        if !text.is_empty() {
            match text.split_once('=') {
                Some((name, value)) => out.push(Directive {
                    name: name.trim().to_ascii_lowercase(),
                    value: Some(value.trim().to_string()),
                    spaced: name.ends_with(char::is_whitespace)
                        || value.starts_with(char::is_whitespace),
                }),
                None => out.push(Directive {
                    name: text.to_ascii_lowercase(),
                    value: None,
                    spaced: false,
                }),
            }
        }
        current.clear();
    };
    for c in value.chars() {
        if escaped {
            escaped = false;
            current.push(c);
        } else if quoted && c == '\\' {
            escaped = true;
            current.push(c);
        } else if c == '"' {
            quoted = !quoted;
            current.push(c);
        } else if c == ',' && !quoted {
            push(&mut current);
        } else {
            current.push(c);
        }
    }
    push(&mut current);
    (out, !quoted)
}

fn delta_seconds(value: Option<&str>) -> Seconds {
    match value {
        Some(v) if !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()) => {
            Seconds::Valid(v.parse::<u64>().unwrap_or(u64::MAX))
        }
        _ => Seconds::Invalid,
    }
}

fn merge(slot: &mut Option<Seconds>, next: Seconds) {
    *slot = Some(match (*slot, next) {
        (None, n) => n,
        (Some(Seconds::Valid(a)), Seconds::Valid(b)) if a == b => Seconds::Valid(a),
        _ => Seconds::Invalid,
    });
}

fn parse_cache_control(head: &ResponseHeader) -> Directives {
    let mut out = Directives {
        unreadable: has_non_text(head, "cache-control"),
        ..Directives::default()
    };
    for line in lines(head, "cache-control") {
        let (directives, closed) = directives_of(line);
        out.unreadable |= !closed;
        for Directive {
            name,
            value,
            spaced,
        } in directives
        {
            // `max-age = 30` is not a delta-seconds value, so it reads as invalid.
            let seconds = |value: Option<String>| {
                if spaced {
                    Seconds::Invalid
                } else {
                    delta_seconds(value.as_deref())
                }
            };
            match name.as_str() {
                "no-store" => out.no_store = true,
                // `private="field"` counts as private: the field-qualified
                // form is rare and a public copy of the rest is not worth the risk.
                "private" => out.private = true,
                "no-cache" => out.no_cache = true,
                "max-age" => merge(&mut out.max_age, seconds(value)),
                "s-maxage" => merge(&mut out.s_maxage, seconds(value)),
                _ => {}
            }
        }
    }
    out
}

fn single_date(head: &ResponseHeader, name: &str) -> Result<Option<SystemTime>, ()> {
    if has_non_text(head, name) {
        return Err(());
    }
    let values = lines(head, name);
    match values.as_slice() {
        [] => Ok(None),
        [one] => httpdate::parse_http_date(one.trim())
            .map(Some)
            .map_err(|_| ()),
        _ => Err(()),
    }
}

fn status_allowed(policy: &CompiledCache, status: u16) -> bool {
    matches!(status, 200 | 204 | 301 | 308)
        || (policy.negative_max_seconds > 0 && matches!(status, 404 | 410))
}

fn is_negative(status: u16) -> bool {
    matches!(status, 404 | 410)
}

/// The lifetime the response asks for, before the clamp and before its age.
fn lifetime(
    policy: &CompiledCache,
    head: &ResponseHeader,
    cc: &Directives,
    date: Option<SystemTime>,
) -> Result<u64, NotStored> {
    if cc.no_cache {
        return Err(NotStored::ZeroTtl);
    }
    // Any directive that is not a plain number of seconds, or that is repeated
    // with another value, means stale (RFC 9111 section 4.2.1), even when the
    // other one would have won.
    if cc.s_maxage == Some(Seconds::Invalid) || cc.max_age == Some(Seconds::Invalid) {
        return Err(NotStored::ZeroTtl);
    }
    let explicit = match (cc.s_maxage, cc.max_age) {
        (Some(Seconds::Valid(s)), _) => Some(s),
        (_, Some(Seconds::Valid(m))) => Some(m),
        _ => None,
    };
    let seconds = match explicit {
        Some(seconds) => Some(seconds),
        None => match single_date(head, "expires") {
            Err(()) => return Err(NotStored::ZeroTtl),
            Ok(None) => None,
            // A missing or unusable Date makes Expires unusable.
            Ok(Some(expires)) => date.map(|date| {
                expires
                    .duration_since(date)
                    .map(|d| d.as_secs())
                    .unwrap_or(0)
            }),
        },
    };
    let seconds = match seconds.or(policy.default_ttl_seconds) {
        Some(seconds) => seconds,
        None => return Err(NotStored::NoTtl),
    };
    if seconds == 0 {
        return Err(NotStored::ZeroTtl);
    }
    Ok(seconds)
}

fn vary_allowed(policy: &CompiledCache, head: &ResponseHeader) -> Result<(), NotStored> {
    if has_non_text(head, "vary") {
        return Err(NotStored::VaryUnsupported);
    }
    for line in lines(head, "vary") {
        for name in line.split(',') {
            let name = name.trim().to_ascii_lowercase();
            if name == "*" {
                return Err(NotStored::VaryStar);
            }
            if name.is_empty() {
                continue;
            }
            let keyed = name == "accept-encoding"
                || policy.vary.contains(&name)
                || (name == "origin" && policy.route_binds_cors);
            if !keyed {
                return Err(NotStored::VaryUnsupported);
            }
        }
    }
    Ok(())
}

fn cors_reflected(policy: &CompiledCache, head: &ResponseHeader) -> bool {
    if policy.route_binds_cors {
        return false;
    }
    if head
        .headers
        .contains_key("access-control-allow-credentials")
    {
        return true;
    }
    has_non_text(head, "access-control-allow-origin")
        || lines(head, "access-control-allow-origin")
            .iter()
            .any(|v| v.trim() != "*")
}

fn is_chunked(head: &ResponseHeader) -> bool {
    lines(head, "transfer-encoding").iter().any(|line| {
        line.split(',')
            .next_back()
            .is_some_and(|c| c.trim().eq_ignore_ascii_case("chunked"))
    })
}

/// `Ok(None)` when there is no `Content-Length`. Admission and the fill
/// account read the length with this one parser.
pub(crate) fn content_length(head: &ResponseHeader) -> Result<Option<u64>, NotStored> {
    let mut found: Option<u64> = None;
    if has_non_text(head, "content-length") {
        return Err(NotStored::AmbiguousFraming);
    }
    for line in lines(head, "content-length") {
        for part in line.split(',') {
            let n = digits(part.trim()).ok_or(NotStored::AmbiguousFraming)?;
            if found.is_some_and(|f| f != n) {
                return Err(NotStored::AmbiguousFraming);
            }
            found = Some(n);
        }
    }
    Ok(found)
}

fn upstream_age(head: &ResponseHeader) -> Result<Duration, NotStored> {
    let mut age: Option<u64> = None;
    for line in lines(head, "age") {
        let n = digits(line.trim()).ok_or(NotStored::UpstreamAge)?;
        if age.is_some_and(|a| a != n) {
            return Err(NotStored::UpstreamAge);
        }
        age = Some(n);
    }
    if has_non_text(head, "age") {
        return Err(NotStored::UpstreamAge);
    }
    Ok(Duration::from_secs(age.unwrap_or(0)))
}

/// The size of the head as the HTTP/1 text Pingora serialises: status line,
/// header lines and the blank line.
pub(crate) fn head_wire_len(head: &ResponseHeader) -> usize {
    let status = head.status.as_str().len() + head.status.canonical_reason().map_or(0, str::len);
    let mut total = "HTTP/1.1 ".len() + status + 1 + 2;
    for (name, value) in head.headers.iter() {
        total += name.as_str().len() + 2 + value.as_bytes().len() + 2;
    }
    total + 2
}

/// The head that is stored: no hop-by-hop (including the headers the
/// response's `Connection` names) or per-request header, no `Age`
/// (the entry's reference epoch carries it) and, on a route that binds
/// `cors`, no `access-control-*` (the gateway adds them to every answer).
pub(crate) fn stored_head(head: &ResponseHeader, route_binds_cors: bool) -> ResponseHeader {
    let mut copy = head.clone();
    // Whatever the response's own `Connection` names is hop-by-hop too. A line
    // that is not text is read as bytes: a token is a name and never UTF-8 noise.
    let named: Vec<String> = head
        .headers
        .get_all("connection")
        .iter()
        .flat_map(|v| {
            String::from_utf8_lossy(v.as_bytes())
                .split(',')
                .map(|t| t.trim().to_ascii_lowercase())
                .collect::<Vec<_>>()
        })
        .filter(|t| !t.is_empty())
        .collect();
    for name in &named {
        copy.remove_header(name.as_str());
    }
    for name in [
        "x-request-id",
        "proxy-authenticate",
        "connection",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "age",
    ] {
        copy.remove_header(name);
    }
    if route_binds_cors {
        let doomed: Vec<String> = copy
            .headers
            .keys()
            .filter(|n| n.as_str().starts_with("access-control-"))
            .map(|n| n.as_str().to_string())
            .collect();
        for name in doomed {
            copy.remove_header(name.as_str());
        }
    }
    copy
}

/// True when a 304 must not refresh the entry it validates (design section
/// 7.4): it sets a cookie, forbids sharing or storing, asks for revalidation
/// or zero freshness, or names another `Vary` than the stored head.
pub(crate) fn refuses_refresh(raw: &ResponseHeader, stored: &ResponseHeader) -> bool {
    if raw.headers.contains_key("set-cookie") {
        return true;
    }
    let cc = parse_cache_control(raw);
    if cc.unreadable
        || has_non_text(raw, "vary")
        || cc.no_store
        || cc.private
        || cc.no_cache
        || cc.max_age == Some(Seconds::Valid(0))
        || cc.s_maxage == Some(Seconds::Valid(0))
    {
        return true;
    }
    let names = |head: &ResponseHeader| {
        let mut names: Vec<String> = lines(head, "vary")
            .iter()
            .flat_map(|line| line.split(','))
            .map(|name| name.trim().to_ascii_lowercase())
            .filter(|name| !name.is_empty())
            .collect();
        names.sort();
        names
    };
    raw.headers.contains_key("vary") && names(raw) != names(stored)
}

/// What an upstream 304 does to the entry it validated: `Some` with the new
/// lifetime when the entry is refreshed, `None` when it must be dropped.
/// `stored` is the stored head with the few headers Pingora merges from the
/// 304; `raw_304` is the 304 as the upstream sent it. Freshness comes from
/// the 304's own `Date`, `Age`, `Cache-Control` and `Expires` when it has
/// them, else from the stored `Cache-Control` with the clock set to `now`, so
/// the stored `Date` never shortens or extends it.
pub(crate) fn refresh(
    policy: &CompiledCache,
    stored: &ResponseHeader,
    raw_304: &ResponseHeader,
    now: SystemTime,
) -> Option<Admitted> {
    if refuses_refresh(raw_304, stored) {
        return None;
    }
    let mut judged = stored.clone();
    judged.remove_header("age");
    judged.remove_header("date");
    let date = raw_304
        .headers
        .get("date")
        .and_then(|v| v.to_str().ok())
        .map_or_else(|| httpdate::fmt_http_date(now), str::to_string);
    judged.insert_header("date", date).ok()?;
    if let Some(age) = raw_304.headers.get("age").cloned() {
        let _ = judged.insert_header("age", age);
    }
    admit_with(policy, &judged, now, Mode::Revalidation).ok()
}

/// Applies the rules of section 7.2 in their listed order to the head the
/// upstream sent, after the route's response header modifier.
pub(crate) fn admit(
    policy: &CompiledCache,
    head: &ResponseHeader,
    now: SystemTime,
) -> Result<Admitted, NotStored> {
    admit_with(policy, head, now, Mode::Fresh)
}

/// Whether the request that is being answered accepts the coding of the
/// response, given the class of its `Accept-Encoding` (`key::accept_encoding_class`).
/// The key holds only the class, so an entry is reached by every request of
/// the same class; a response a class cannot decode must not be stored under
/// it. This is a separate step from `admit` and runs on the response head
/// before the entry is written, on a miss and on a refresh.
///
/// No `Content-Encoding`, or `identity`, is accepted unless the class forbids
/// identity. One of `br`, `deflate`, `gzip` or `zstd` is accepted when the
/// class has its bit or `*`. Anything else is refused: an unknown coding (the
/// class ignores unknown request tokens, so a class-0 request would otherwise
/// share its entry with requests that cannot decode it), several codings, an
/// empty or unreadable value.
pub(crate) fn encoding_accepted(
    accept_encoding_class: u32,
    head: &ResponseHeader,
) -> Result<(), NotStored> {
    let refused = Err(NotStored::EncodingNotAccepted);
    let mut tokens: Vec<String> = Vec::new();
    for value in head.headers.get_all("content-encoding") {
        let Ok(value) = value.to_str() else {
            return refused;
        };
        tokens.extend(value.split(',').map(|t| t.trim().to_ascii_lowercase()));
    }
    let identity_allowed = accept_encoding_class & NO_IDENTITY == 0;
    let star = accept_encoding_class & STAR != 0;
    // `*` covers a coding the client did not name; one it refused by name is
    // not covered.
    let accepts = |bit: u32, not: u32| {
        accept_encoding_class & bit != 0 || (star && accept_encoding_class & not == 0)
    };
    let accepted = match tokens.as_slice() {
        [] => identity_allowed,
        [token] => match token.as_str() {
            "identity" => identity_allowed,
            "br" => accepts(BR, NOT_BR),
            "deflate" => accepts(DEFLATE, NOT_DEFLATE),
            "gzip" => accepts(GZIP, NOT_GZIP),
            "zstd" => accepts(ZSTD, NOT_ZSTD),
            _ => false,
        },
        _ => false,
    };
    if accepted { Ok(()) } else { refused }
}

/// Which rules apply: a stored response was checked for framing, size and
/// head size when it was stored, and a stored head has lost the headers those
/// rules read, so a revalidation checks only freshness and sharing.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Mode {
    Fresh,
    Revalidation,
}

pub(crate) fn admit_with(
    policy: &CompiledCache,
    head: &ResponseHeader,
    now: SystemTime,
    mode: Mode,
) -> Result<Admitted, NotStored> {
    let status = head.status.as_u16();
    if !status_allowed(policy, status) {
        return Err(NotStored::Status);
    }
    if head.headers.contains_key("set-cookie") {
        return Err(NotStored::SetCookie);
    }
    let cc = parse_cache_control(head);
    if cc.no_store {
        return Err(NotStored::NoStore);
    }
    if cc.private {
        return Err(NotStored::Private);
    }
    if cc.unreadable {
        return Err(NotStored::ZeroTtl);
    }
    let date = single_date(head, "date").ok().flatten();
    let mut lifetime = lifetime(policy, head, &cc, date)?;
    lifetime = lifetime.min(policy.max_ttl_seconds);
    if is_negative(status) {
        lifetime = lifetime.min(policy.negative_max_seconds);
    }
    if lifetime == 0 {
        return Err(NotStored::ZeroTtl);
    }
    vary_allowed(policy, head)?;
    if cors_reflected(policy, head) {
        return Err(NotStored::CorsReflected);
    }
    if has_non_text(head, "content-type") {
        return Err(NotStored::StreamingResponse);
    }
    let content_type = lines(head, "content-type")
        .first()
        .map(|v| v.trim().to_ascii_lowercase())
        .unwrap_or_default();
    if status == 101
        || content_type.starts_with("text/event-stream")
        || content_type.starts_with("application/grpc")
        || head.headers.contains_key("trailer")
    {
        return Err(NotStored::StreamingResponse);
    }
    if head.headers.contains_key("content-range") {
        return Err(NotStored::ContentRange);
    }
    let age = if mode == Mode::Fresh {
        if has_non_text(head, "content-length") || has_non_text(head, "transfer-encoding") {
            return Err(NotStored::AmbiguousFraming);
        }
        let http1 = head.version <= pingora::http::Version::HTTP_11;
        let has_length = head.headers.contains_key("content-length");
        if http1 && status != 204 && !has_length && !is_chunked(head) {
            return Err(NotStored::Unframed);
        }
        if has_length && head.headers.contains_key("transfer-encoding") {
            return Err(NotStored::AmbiguousFraming);
        }
        let length = content_length(head)?;
        let age = upstream_age(head)?;
        let kept = stored_head(head, policy.route_binds_cors);
        if kept.headers.len() > MAX_HEAD_HEADERS
            || head_wire_len(&kept) as u64 > policy.max_head_bytes
        {
            return Err(NotStored::HeadTooLarge);
        }
        if length.is_some_and(|n| n > policy.max_body_bytes) {
            return Err(NotStored::TooLarge);
        }
        age
    } else {
        upstream_age(head)?
    };
    let apparent = date
        .and_then(|d| now.duration_since(d).ok())
        .unwrap_or(Duration::ZERO);
    let initial_age = apparent.max(age);
    let fresh_for = Duration::from_secs(lifetime).saturating_sub(initial_age);
    if fresh_for.is_zero() {
        return Err(NotStored::ZeroTtl);
    }
    Ok(Admitted {
        fresh_for: Duration::from_secs(fresh_for.as_secs().max(1)),
        initial_age,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::CachePartition;

    fn policy() -> CompiledCache {
        CompiledCache {
            policy_id: "c".into(),
            default_ttl_seconds: None,
            max_ttl_seconds: 300,
            negative_max_seconds: 0,
            max_body_bytes: 1_000,
            max_head_bytes: 1_024,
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

    fn head(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
        let mut head = ResponseHeader::build(status, None).unwrap();
        for (name, value) in headers {
            head.append_header(name.to_string(), *value).unwrap();
        }
        head
    }

    fn ok(policy: &CompiledCache, headers: &[(&str, &str)]) -> Result<Admitted, NotStored> {
        let mut all = vec![("content-length", "10")];
        all.extend_from_slice(headers);
        admit(
            policy,
            &head(200, &all),
            SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000),
        )
    }

    #[test]
    fn explicit_freshness_is_taken_in_the_order_s_maxage_max_age_expires_default() {
        let p = policy();
        let fresh = |h: &[(&str, &str)]| ok(&p, h).map(|a| a.fresh_for.as_secs());
        assert_eq!(fresh(&[("cache-control", "max-age=60")]), Ok(60));
        assert_eq!(
            fresh(&[("cache-control", "max-age=60, s-maxage=30")]),
            Ok(30)
        );
        assert_eq!(fresh(&[("cache-control", "public,max-age=600")]), Ok(300)); // clamped
        assert_eq!(fresh(&[]), Err(NotStored::NoTtl));
        let mut with_default = policy();
        with_default.default_ttl_seconds = Some(45);
        assert_eq!(
            ok(&with_default, &[]).map(|a| a.fresh_for.as_secs()),
            Ok(45)
        );
        assert_eq!(
            ok(&with_default, &[("cache-control", "max-age=10")]).map(|a| a.fresh_for.as_secs()),
            Ok(10)
        );
    }

    #[test]
    fn expires_counts_from_the_responses_own_date() {
        let p = policy();
        let date = httpdate::fmt_http_date(SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000));
        let expires =
            httpdate::fmt_http_date(SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_090));
        let h = [("date", date.as_str()), ("expires", expires.as_str())];
        assert_eq!(ok(&p, &h).map(|a| a.fresh_for.as_secs()), Ok(90));
        // No Date: Expires is unusable, and there is no default.
        assert_eq!(
            ok(&p, &[("expires", expires.as_str())]),
            Err(NotStored::NoTtl)
        );
        // An Expires that does not parse, or is repeated, means stale.
        assert_eq!(
            ok(&p, &[("date", date.as_str()), ("expires", "0")]),
            Err(NotStored::ZeroTtl)
        );
        assert_eq!(
            ok(
                &p,
                &[("expires", expires.as_str()), ("expires", expires.as_str())]
            ),
            Err(NotStored::ZeroTtl)
        );
    }

    #[test]
    fn invalid_or_zero_lifetimes_are_not_stored() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        for value in [
            "max-age=0",
            "s-maxage=0, max-age=60",
            "no-cache",
            "max-age=-1",
            "max-age=\"60\"",
            "max-age=",
            "max-age=1.5",
            "max-age=60, max-age=61",
            "s-maxage=x",
            "max-age=abc, s-maxage=30",
        ] {
            assert_eq!(
                ok(&p, &[("cache-control", value)]),
                Err(NotStored::ZeroTtl),
                "{value}"
            );
        }
        assert_eq!(
            ok(&p, &[("cache-control", "max-age=60, max-age=60")]).map(|a| a.fresh_for.as_secs()),
            Ok(60)
        );
        // A response Pragma is ignored.
        assert_eq!(
            ok(&p, &[("pragma", "no-cache")]).map(|a| a.fresh_for.as_secs()),
            Ok(60)
        );
    }

    #[test]
    fn directives_that_forbid_sharing_win_over_any_ttl() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        assert_eq!(
            ok(&p, &[("cache-control", "no-store, max-age=60")]),
            Err(NotStored::NoStore)
        );
        assert_eq!(
            ok(&p, &[("cache-control", "private, max-age=60")]),
            Err(NotStored::Private)
        );
        assert_eq!(
            ok(&p, &[("cache-control", "PRIVATE=\"a, b\", max-age=60")]),
            Err(NotStored::Private)
        );
        assert_eq!(
            ok(
                &p,
                &[("set-cookie", "a=b"), ("cache-control", "max-age=60")]
            ),
            Err(NotStored::SetCookie)
        );
        // A quoted comma does not split a directive.
        assert_eq!(
            ok(
                &p,
                &[("cache-control", "x-ext=\"a, no-store\", max-age=20")]
            )
            .map(|a| a.fresh_for.as_secs()),
            Ok(20)
        );
    }

    #[test]
    fn status_rules_and_the_negative_cap() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let at = |status: u16, p: &CompiledCache| {
            admit(
                p,
                &head(status, &[("content-length", "0")]),
                SystemTime::UNIX_EPOCH,
            )
        };
        for status in [200, 204, 301, 308] {
            assert!(at(status, &p).is_ok(), "{status}");
        }
        for status in [201, 206, 302, 304, 400, 404, 410, 500, 503] {
            assert_eq!(at(status, &p), Err(NotStored::Status), "{status}");
        }
        p.negative_max_seconds = 20;
        assert_eq!(at(404, &p).map(|a| a.fresh_for.as_secs()), Ok(20));
        assert_eq!(at(410, &p).map(|a| a.fresh_for.as_secs()), Ok(20));
        assert_eq!(at(500, &p), Err(NotStored::Status));
        let mut no_ttl = policy();
        no_ttl.negative_max_seconds = 20;
        assert_eq!(at(404, &no_ttl), Err(NotStored::NoTtl));
    }

    #[test]
    fn vary_is_stored_only_when_the_key_covers_it() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        p.vary = vec!["accept-language".into()];
        assert!(ok(&p, &[("vary", "Accept-Encoding")]).is_ok());
        assert!(ok(&p, &[("vary", "accept-encoding, Accept-Language")]).is_ok());
        assert_eq!(ok(&p, &[("vary", "*")]), Err(NotStored::VaryStar));
        assert_eq!(
            ok(&p, &[("vary", "cookie")]),
            Err(NotStored::VaryUnsupported)
        );
        assert_eq!(
            ok(&p, &[("vary", "authorization")]),
            Err(NotStored::VaryUnsupported)
        );
        assert_eq!(
            ok(&p, &[("vary", "user-agent")]),
            Err(NotStored::VaryUnsupported)
        );
        assert_eq!(
            ok(&p, &[("vary", "origin")]),
            Err(NotStored::VaryUnsupported)
        );
        p.route_binds_cors = true;
        assert!(ok(&p, &[("vary", "origin")]).is_ok());
    }

    #[test]
    fn a_reflected_origin_is_never_stored_on_a_route_without_cors() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        assert!(ok(&p, &[("access-control-allow-origin", "*")]).is_ok());
        assert_eq!(
            ok(&p, &[("access-control-allow-origin", "https://a.example")]),
            Err(NotStored::CorsReflected)
        );
        assert_eq!(
            ok(&p, &[("access-control-allow-credentials", "true")]),
            Err(NotStored::CorsReflected)
        );
        p.route_binds_cors = true;
        assert!(ok(&p, &[("access-control-allow-origin", "https://a.example")]).is_ok());
    }

    #[test]
    fn streaming_framing_and_size_rules() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let run = |h: &ResponseHeader| admit(&p, h, SystemTime::UNIX_EPOCH);
        assert_eq!(
            run(&head(
                200,
                &[
                    ("content-type", "text/event-stream"),
                    ("content-length", "1")
                ]
            )),
            Err(NotStored::StreamingResponse)
        );
        assert_eq!(
            run(&head(
                200,
                &[
                    ("content-type", "application/grpc+proto"),
                    ("content-length", "1")
                ]
            )),
            Err(NotStored::StreamingResponse)
        );
        assert_eq!(
            run(&head(200, &[("trailer", "x"), ("content-length", "1")])),
            Err(NotStored::StreamingResponse)
        );
        assert_eq!(
            run(&head(
                200,
                &[("content-range", "bytes 0-1/2"), ("content-length", "1")]
            )),
            Err(NotStored::ContentRange)
        );
        assert_eq!(run(&head(200, &[])), Err(NotStored::Unframed));
        assert!(run(&head(200, &[("transfer-encoding", "chunked")])).is_ok());
        assert!(run(&head(204, &[])).is_ok());
        assert_eq!(
            run(&head(
                200,
                &[("content-length", "1"), ("transfer-encoding", "chunked")]
            )),
            Err(NotStored::AmbiguousFraming)
        );
        assert_eq!(
            run(&head(
                200,
                &[("content-length", "1"), ("content-length", "2")]
            )),
            Err(NotStored::AmbiguousFraming)
        );
        assert_eq!(
            run(&head(200, &[("content-length", "1, 2")])),
            Err(NotStored::AmbiguousFraming)
        );
        assert_eq!(
            run(&head(200, &[("content-length", "x")])),
            Err(NotStored::AmbiguousFraming)
        );
        assert!(
            run(&head(
                200,
                &[("content-length", "1"), ("content-length", "1")]
            ))
            .is_ok()
        );
        assert_eq!(
            run(&head(200, &[("content-length", "1001")])),
            Err(NotStored::TooLarge)
        );
        assert!(run(&head(200, &[("content-length", "1000")])).is_ok());
        let mut h2 = head(200, &[]);
        h2.set_version(pingora::http::Version::HTTP_2);
        assert!(run(&h2).is_ok(), "an HTTP/2 upstream body needs no length");
    }

    #[test]
    fn the_head_is_measured_after_the_hop_headers_are_dropped() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let big = "x".repeat(2000);
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("x-big", big.as_str())]),
                SystemTime::UNIX_EPOCH
            ),
            Err(NotStored::HeadTooLarge)
        );
        // An unstored header does not count.
        assert!(
            admit(
                &p,
                &head(
                    200,
                    &[("content-length", "1"), ("connection", big.as_str())]
                ),
                SystemTime::UNIX_EPOCH
            )
            .is_ok()
        );
        let many: Vec<(String, &str)> = (0..130).map(|i| (format!("x-h{i}"), "1")).collect();
        let mut refs: Vec<(&str, &str)> = many.iter().map(|(n, v)| (n.as_str(), *v)).collect();
        refs.push(("content-length", "1"));
        p.max_head_bytes = 65_536;
        assert_eq!(
            admit(&p, &head(200, &refs), SystemTime::UNIX_EPOCH),
            Err(NotStored::HeadTooLarge)
        );
    }

    #[test]
    fn the_age_the_response_already_has_is_taken_from_date_or_age() {
        let mut p = policy();
        p.default_ttl_seconds = Some(100);
        let now = SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000);
        let date = httpdate::fmt_http_date(now - Duration::from_secs(30));
        let a = admit(
            &p,
            &head(200, &[("content-length", "1"), ("date", date.as_str())]),
            now,
        )
        .unwrap();
        assert_eq!((a.fresh_for.as_secs(), a.initial_age.as_secs()), (70, 30));
        let b = admit(
            &p,
            &head(
                200,
                &[
                    ("content-length", "1"),
                    ("age", "50"),
                    ("date", date.as_str()),
                ],
            ),
            now,
        )
        .unwrap();
        assert_eq!((b.fresh_for.as_secs(), b.initial_age.as_secs()), (50, 50));
        // A Date in the future adds nothing; an Age that does not parse refuses.
        let future = httpdate::fmt_http_date(now + Duration::from_secs(500));
        let c = admit(
            &p,
            &head(200, &[("content-length", "1"), ("date", future.as_str())]),
            now,
        )
        .unwrap();
        assert_eq!(c.initial_age, Duration::ZERO);
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("age", "x")]),
                now
            ),
            Err(NotStored::UpstreamAge)
        );
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("age", "1"), ("age", "2")]),
                now
            ),
            Err(NotStored::UpstreamAge)
        );
        // Older than its lifetime when it arrives: not stored.
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("age", "100")]),
                now
            ),
            Err(NotStored::ZeroTtl)
        );
    }

    #[test]
    fn the_stored_head_keeps_the_representation_and_drops_the_rest() {
        let h = head(
            200,
            &[
                ("content-type", "text/plain"),
                ("etag", "\"a\""),
                ("age", "9"),
                ("connection", "close"),
                ("keep-alive", "timeout=5"),
                ("x-request-id", "r"),
                ("transfer-encoding", "chunked"),
                ("access-control-allow-origin", "https://a"),
                ("set-cookie-not", "kept"),
            ],
        );
        let plain = stored_head(&h, false);
        for gone in [
            "age",
            "connection",
            "keep-alive",
            "x-request-id",
            "transfer-encoding",
        ] {
            assert!(!plain.headers.contains_key(gone), "{gone}");
        }
        for kept in [
            "content-type",
            "etag",
            "access-control-allow-origin",
            "set-cookie-not",
        ] {
            assert!(plain.headers.contains_key(kept), "{kept}");
        }
        assert!(
            !stored_head(&h, true)
                .headers
                .contains_key("access-control-allow-origin")
        );
    }

    fn at(seconds: u64) -> SystemTime {
        SystemTime::UNIX_EPOCH + Duration::from_secs(seconds)
    }

    /// The stored head of an entry, as Pingora hands it to the revalidation.
    fn stored(headers: &[(&str, &str)]) -> ResponseHeader {
        let mut all = vec![("content-type", "text/plain"), ("etag", "\"v1\"")];
        all.extend_from_slice(headers);
        head(200, &all)
    }

    #[test]
    fn a_304_that_sets_a_cookie_or_forbids_sharing_does_not_refresh() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let now = at(1_000_000);
        let entry = stored(&[("cache-control", "max-age=60")]);
        // A plain 304 refreshes.
        assert!(refresh(&p, &entry, &head(304, &[("etag", "\"v1\"")]), now).is_some());
        for (name, value) in [
            ("set-cookie", "sid=canary-not-a-secret"),
            ("cache-control", "private"),
            ("cache-control", "no-store"),
            ("cache-control", "no-cache"),
            ("cache-control", "max-age=0"),
            ("cache-control", "s-maxage=0"),
            ("cache-control", "public, no-store"),
        ] {
            let raw = head(304, &[(name, value)]);
            assert!(refuses_refresh(&raw, &entry), "{name}: {value}");
            assert!(refresh(&p, &entry, &raw, now).is_none(), "{name}: {value}");
        }
    }

    #[test]
    fn a_304_that_names_another_vary_does_not_refresh() {
        let mut p = policy();
        p.vary = vec!["accept-language".into()];
        let now = at(1_000_000);
        let entry = stored(&[("cache-control", "max-age=60"), ("vary", "Accept-Language")]);
        // The same set of names in another spelling or order still matches.
        for same in ["accept-language", "Accept-Language"] {
            let raw = head(304, &[("vary", same)]);
            assert!(refresh(&p, &entry, &raw, now).is_some(), "{same}");
        }
        // A 304 that says nothing about Vary leaves it as stored.
        assert!(refresh(&p, &entry, &head(304, &[]), now).is_some());
        for other in ["Accept-Language, Cookie", "Accept-Encoding", "*"] {
            let raw = head(304, &[("vary", other)]);
            assert!(refresh(&p, &entry, &raw, now).is_none(), "{other}");
        }
    }

    #[test]
    fn a_304s_own_date_and_expires_decide_the_new_lifetime_not_the_stored_date() {
        let p = policy();
        let now = at(1_000_000);
        // The entry was stored 500 s ago; Pingora merged the 304's Expires
        // (now + 100 s) into it. Read against the stored Date the entry would
        // look 500 s old, and be dropped.
        let old = httpdate::fmt_http_date(now - Duration::from_secs(500));
        let expires = httpdate::fmt_http_date(now + Duration::from_secs(100));
        let entry = stored(&[("date", old.as_str()), ("expires", expires.as_str())]);
        let fresh = httpdate::fmt_http_date(now);
        let raw = head(
            304,
            &[("date", fresh.as_str()), ("expires", expires.as_str())],
        );
        let admitted = refresh(&p, &entry, &raw, now).expect("refreshed");
        assert_eq!(admitted.fresh_for.as_secs(), 100);
        assert_eq!(admitted.initial_age, Duration::ZERO);
        // A 304 with no Date is dated now; the stored Date is still ignored.
        let raw = head(304, &[("expires", expires.as_str())]);
        assert_eq!(
            refresh(&p, &entry, &raw, now).unwrap().fresh_for.as_secs(),
            100
        );
        // The 304's Age counts against the lifetime.
        let raw = head(304, &[("date", fresh.as_str()), ("age", "30")]);
        let aged = refresh(&p, &entry, &raw, now).unwrap();
        assert_eq!(aged.initial_age.as_secs(), 30);
        assert_eq!(aged.fresh_for.as_secs(), 70);
        // The stored lifetime is capped like any other.
        let long = httpdate::fmt_http_date(now + Duration::from_secs(5_000));
        let entry = stored(&[("expires", long.as_str())]);
        let raw = head(304, &[("date", fresh.as_str())]);
        assert_eq!(
            refresh(&p, &entry, &raw, now).unwrap().fresh_for.as_secs(),
            300
        );
    }

    #[test]
    fn a_304_that_leaves_nothing_fresh_drops_the_entry() {
        let p = policy();
        let now = at(1_000_000);
        // No freshness information at all and no default: nothing to keep.
        assert!(refresh(&p, &stored(&[]), &head(304, &[]), now).is_none());
        // Already older than its lifetime when the 304 arrives.
        let entry = stored(&[("cache-control", "max-age=60")]);
        let raw = head(304, &[("age", "100")]);
        assert!(refresh(&p, &entry, &raw, now).is_none());
    }

    #[test]
    fn a_revalidation_skips_the_framing_rules_a_stored_head_cannot_meet() {
        let p = policy();
        let now = at(1_000_000);
        // A stored head has lost `content-length`; a fresh response without
        // one is refused as unframed, a revalidation is not.
        let h = head(200, &[("cache-control", "max-age=60")]);
        assert_eq!(admit(&p, &h, now), Err(NotStored::Unframed));
        assert!(admit_with(&p, &h, now, Mode::Revalidation).is_ok());
        // The sharing and freshness rules still apply in both modes.
        for (name, value, reason) in [
            ("set-cookie", "a=b", NotStored::SetCookie),
            ("cache-control", "private, max-age=60", NotStored::Private),
            ("cache-control", "no-store", NotStored::NoStore),
        ] {
            let h = head(200, &[("cache-control", "max-age=60"), (name, value)]);
            assert_eq!(
                admit_with(&p, &h, now, Mode::Revalidation),
                Err(reason),
                "{name}"
            );
        }
    }

    #[test]
    fn a_response_is_stored_only_in_an_encoding_the_request_accepts() {
        use crate::cache::key::{
            BR, DEFLATE, GZIP, NO_IDENTITY, NOT_BR, NOT_GZIP, STAR, ZSTD, accept_encoding_class,
        };
        let class = |line: &str| accept_encoding_class(&[line]).unwrap();
        let encoded = |value: &str| head(200, &[("content-encoding", value)]);
        let plain = head(200, &[]);
        let ok = Ok(());
        let refused = Err(NotStored::EncodingNotAccepted);
        // (what the request sent as its class, the response's content-encoding, verdict)
        let cases: Vec<(u32, Option<&str>, Result<(), NotStored>)> = vec![
            // No encoding, or identity, is stored unless identity is forbidden.
            (0, None, ok),
            (GZIP, None, ok),
            (STAR, None, ok),
            (0, Some("identity"), ok),
            (0, Some("Identity"), ok),
            (NO_IDENTITY, None, refused),
            (NO_IDENTITY, Some("identity"), refused),
            (GZIP | NO_IDENTITY, None, refused),
            (STAR | NO_IDENTITY, Some("identity"), refused),
            // One known coding needs its own bit, or `*`.
            (GZIP, Some("gzip"), ok),
            (GZIP, Some("GZIP"), ok),
            (GZIP, Some(" gzip "), ok),
            (BR, Some("br"), ok),
            (DEFLATE, Some("deflate"), ok),
            (ZSTD, Some("zstd"), ok),
            (GZIP | BR, Some("br"), ok),
            (BR, Some("gzip"), refused),
            (ZSTD, Some("br"), refused),
            (0, Some("gzip"), refused),
            (0, Some("br"), refused),
            (GZIP | NO_IDENTITY, Some("gzip"), ok),
            (STAR, Some("gzip"), ok),
            (STAR, Some("zstd"), ok),
            (STAR | NO_IDENTITY, Some("br"), ok),
            // A coding refused by name is not covered by `*`.
            (STAR | NOT_GZIP, Some("gzip"), refused),
            (STAR | NOT_GZIP, Some("br"), ok),
            (STAR | NOT_BR | NOT_GZIP, Some("zstd"), ok),
            (STAR | NOT_BR | NOT_GZIP, Some("br"), refused),
            (STAR | NOT_GZIP, None, ok),
            // Anything else is refused, whatever the request accepted.
            (STAR, Some("x-gzip"), refused),
            (GZIP | STAR, Some("compress"), refused),
            (GZIP, Some("gzip2"), refused),
            (GZIP, Some("dcb"), refused),
            (GZIP, Some("gzip, br"), refused),
            (GZIP | BR, Some("gzip, br"), refused),
            (GZIP, Some("gzip, gzip"), refused),
            (GZIP, Some("gzip,"), refused),
            (GZIP, Some(",gzip"), refused),
            (GZIP, Some(""), refused),
            (GZIP, Some(" "), refused),
            (GZIP, Some("gzip;q=1"), refused),
            (0, Some("identity, gzip"), refused),
        ];
        for (class, value, expected) in cases {
            let verdict = match value {
                Some(value) => encoding_accepted(class, &encoded(value)),
                None => encoding_accepted(class, &plain),
            };
            assert_eq!(
                verdict, expected,
                "class {class:#b}, content-encoding {value:?}"
            );
        }
        // The class comes from the request's own Accept-Encoding text.
        assert_eq!(
            encoding_accepted(class("x-gzip"), &encoded("gzip")),
            refused,
            "an unknown name in the request is class 0"
        );
        assert_eq!(encoding_accepted(class("x-gzip"), &plain), ok);
        assert_eq!(
            encoding_accepted(class("gzip, x-gzip"), &encoded("gzip")),
            ok
        );
        assert_eq!(
            encoding_accepted(class("gzip;q=0"), &encoded("gzip")),
            refused
        );
        // The client that refused gzip while accepting the rest never gets a
        // gzip entry, and a client that sent only `*` still does.
        assert_eq!(
            encoding_accepted(class("gzip;q=0, *"), &encoded("gzip")),
            refused
        );
        assert_eq!(encoding_accepted(class("gzip;q=0, *"), &encoded("br")), ok);
        assert_eq!(encoding_accepted(class("*"), &encoded("gzip")), ok);
        assert_eq!(encoding_accepted(class("identity;q=0"), &plain), refused);
        assert_eq!(encoding_accepted(class("*;q=0"), &plain), refused);
        assert_eq!(encoding_accepted(class("*;q=0, identity"), &plain), ok);
    }

    #[test]
    fn several_content_encoding_lines_and_unreadable_values_are_refused() {
        use crate::cache::key::GZIP;
        let mut two = head(200, &[("content-encoding", "gzip")]);
        two.append_header("content-encoding", "gzip").unwrap();
        assert_eq!(
            encoding_accepted(GZIP, &two),
            Err(NotStored::EncodingNotAccepted)
        );
        let mut raw = head(200, &[]);
        raw.append_header("content-encoding", &b"gz\xffip"[..])
            .unwrap();
        assert_eq!(
            encoding_accepted(GZIP, &raw),
            Err(NotStored::EncodingNotAccepted)
        );
        let mut bad_then_good = head(200, &[]);
        bad_then_good
            .append_header("content-encoding", &b"\xff"[..])
            .unwrap();
        bad_then_good
            .append_header("content-encoding", "gzip")
            .unwrap();
        assert_eq!(
            encoding_accepted(GZIP, &bad_then_good),
            Err(NotStored::EncodingNotAccepted)
        );
    }

    #[test]
    fn the_encoding_rule_does_not_change_what_admit_decides() {
        // `admit` keeps its signature and verdicts; the encoding check is its own step.
        let p = policy();
        let encoded = ok(
            &p,
            &[
                ("cache-control", "max-age=60"),
                ("content-encoding", "gzip"),
            ],
        );
        assert!(encoded.is_ok());
    }

    /// A head whose header values are raw bytes, with no header added for you.
    fn raw_head(headers: &[(&str, &[u8])]) -> ResponseHeader {
        let mut head = ResponseHeader::build(200, None).unwrap();
        for (name, value) in headers {
            head.append_header(name.to_string(), *value).unwrap();
        }
        head
    }

    fn admit_at_epoch(
        policy: &CompiledCache,
        head: &ResponseHeader,
    ) -> Result<Admitted, NotStored> {
        admit(
            policy,
            head,
            SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000),
        )
    }

    #[test]
    fn a_header_line_that_is_not_text_fails_closed() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let with_length = |name: &'static str, value: &'static [u8]| {
            raw_head(&[("content-length", b"10"), (name, value)])
        };
        // The same value as plain text is fine where it is not a refusal by itself.
        assert!(admit_at_epoch(&p, &with_length("cache-control", b"max-age=60, x=e")).is_ok());
        let cases: Vec<(&str, ResponseHeader, NotStored)> = vec![
            (
                "cache-control with private",
                with_length("cache-control", b"private, community=\"\xc3\x9cn\""),
                NotStored::ZeroTtl,
            ),
            (
                "cache-control with no-store",
                with_length("cache-control", b"no-store, ext=\xe9"),
                NotStored::ZeroTtl,
            ),
            (
                "cache-control with a max-age",
                with_length("cache-control", b"max-age=60, \xe9"),
                NotStored::ZeroTtl,
            ),
            (
                "vary",
                with_length("vary", b"cookie, x-t\xe9nant"),
                NotStored::VaryUnsupported,
            ),
            (
                "access-control-allow-origin",
                with_length("access-control-allow-origin", b"https://\xe9.example"),
                NotStored::CorsReflected,
            ),
            (
                "content-length",
                raw_head(&[("content-length", b"5\xa0")]),
                NotStored::AmbiguousFraming,
            ),
            (
                "transfer-encoding",
                raw_head(&[("transfer-encoding", b"chunked\xff")]),
                NotStored::AmbiguousFraming,
            ),
            (
                "content-type",
                with_length("content-type", b"text/event-stream; x=\xe9"),
                NotStored::StreamingResponse,
            ),
        ];
        for (name, head, expected) in cases {
            assert_eq!(admit_at_epoch(&p, &head), Err(expected), "{name}");
        }
        // A second line that is not text is as bad as the first.
        let mut second = raw_head(&[("content-length", b"10"), ("cache-control", b"max-age=60")]);
        second
            .append_header("cache-control", &b"private, x=\xe9"[..])
            .unwrap();
        assert_eq!(admit_at_epoch(&p, &second), Err(NotStored::ZeroTtl));
        // An Expires that cannot be read is not a missing Expires.
        let mut none = policy();
        none.default_ttl_seconds = Some(60);
        let expires = raw_head(&[("content-length", b"10"), ("expires", b"\xe9")]);
        assert_eq!(admit_at_epoch(&none, &expires), Err(NotStored::ZeroTtl));
    }

    #[test]
    fn a_304_with_a_header_line_that_is_not_text_does_not_refresh() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let stored = head(
            200,
            &[("cache-control", "max-age=60"), ("vary", "accept-encoding")],
        );
        let now = SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000);
        assert!(refresh(&p, &stored, &raw_head(&[]), now).is_some());
        for (name, value) in [
            ("cache-control", &b"no-store, x=\xe9"[..]),
            ("cache-control", b"private, x=\xe9"),
            ("vary", b"accept-encoding, x-t\xe9nant"),
        ] {
            let raw = raw_head(&[(name, value)]);
            assert!(refuses_refresh(&raw, &stored), "{name}");
            assert!(refresh(&p, &stored, &raw, now).is_none(), "{name}");
        }
    }

    #[test]
    fn an_unterminated_quote_does_not_hide_a_later_directive() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        for value in [
            "max-age=60, x=\"abc, private",
            "max-age=60, x=\"abc, no-store",
            "max-age=60, x=\"abc",
            "x=\"abc\\\" private, max-age=60",
        ] {
            let h = head(200, &[("content-length", "10"), ("cache-control", value)]);
            assert_eq!(admit_at_epoch(&p, &h), Err(NotStored::ZeroTtl), "{value}");
            let raw = head(304, &[("cache-control", value)]);
            let stored = head(200, &[("cache-control", "max-age=60")]);
            assert!(refuses_refresh(&raw, &stored), "{value}");
        }
        // A quote that closes, with an escaped quote and a comma inside, is fine.
        let fine = head(
            200,
            &[
                ("content-length", "10"),
                ("cache-control", "max-age=60, x=\"a\\\"b, c\""),
            ],
        );
        assert!(admit_at_epoch(&p, &fine).is_ok());
    }

    #[test]
    fn delta_seconds_are_digits_with_nothing_beside_the_equals_sign() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        for value in [
            "max-age = 30",
            "max-age= 30",
            "max-age =30",
            "s-maxage = 30",
            "s-maxage= 30",
            "max-age=+30",
            "max-age=30s",
        ] {
            assert_eq!(
                ok(&p, &[("cache-control", value)]),
                Err(NotStored::ZeroTtl),
                "{value}"
            );
        }
        // Spaces around the directive, not around the `=`, are list whitespace.
        for value in ["max-age=30 ", " max-age=30", "public , max-age=30 , x"] {
            assert_eq!(
                ok(&p, &[("cache-control", value)]).map(|a| a.fresh_for.as_secs()),
                Ok(30),
                "{value}"
            );
        }
        // `Age` and `Content-Length` take digits only, not a sign.
        assert_eq!(
            ok(&p, &[("cache-control", "max-age=60"), ("age", "+5")]),
            Err(NotStored::UpstreamAge)
        );
        assert_eq!(
            ok(&p, &[("cache-control", "max-age=60"), ("age", "-0")]),
            Err(NotStored::UpstreamAge)
        );
        assert_eq!(
            ok(&p, &[("cache-control", "max-age=60"), ("age", "5")]).map(|a| a.initial_age),
            Ok(Duration::from_secs(5))
        );
        let signed = head(
            200,
            &[("content-length", "+5"), ("cache-control", "max-age=60")],
        );
        assert_eq!(
            admit_at_epoch(&p, &signed),
            Err(NotStored::AmbiguousFraming)
        );
    }

    #[test]
    fn the_stored_head_drops_every_hop_by_hop_header() {
        let h = head(
            200,
            &[
                ("content-type", "text/plain"),
                ("te", "trailers"),
                ("upgrade", "h2c"),
                ("proxy-connection", "keep-alive"),
                ("trailer", "x-t"),
                ("proxy-authenticate", "Basic realm=\"x\""),
                ("connection", "x-per-hop, Keep-Alive"),
                ("connection", "x-other"),
                ("x-per-hop", "1"),
                ("x-other", "2"),
                ("x-end-to-end", "3"),
            ],
        );
        let kept = stored_head(&h, false);
        for gone in [
            "te",
            "upgrade",
            "proxy-connection",
            "trailer",
            "proxy-authenticate",
            "connection",
            "x-per-hop",
            "x-other",
        ] {
            assert!(!kept.headers.contains_key(gone), "{gone}");
        }
        for stays in ["content-type", "x-end-to-end"] {
            assert!(kept.headers.contains_key(stays), "{stays}");
        }
        // A Connection value that is not text still drops what it names.
        let mut raw = head(200, &[("x-per-hop", "1")]);
        raw.append_header("connection", &b"x-per-hop, \xe9"[..])
            .unwrap();
        assert!(!stored_head(&raw, false).headers.contains_key("x-per-hop"));
    }

    #[test]
    fn a_cors_route_drops_every_access_control_header_from_the_stored_head() {
        let h = head(
            200,
            &[
                ("access-control-allow-origin", "*"),
                ("access-control-allow-credentials", "true"),
                ("access-control-expose-headers", "x-a"),
                ("access-control-max-age", "5"),
                ("x-access-control-note", "kept"),
            ],
        );
        let kept = stored_head(&h, true);
        for gone in [
            "access-control-allow-origin",
            "access-control-allow-credentials",
            "access-control-expose-headers",
            "access-control-max-age",
        ] {
            assert!(!kept.headers.contains_key(gone), "{gone}");
        }
        assert!(kept.headers.contains_key("x-access-control-note"));
        assert!(
            stored_head(&h, false)
                .headers
                .contains_key("access-control-expose-headers")
        );
    }

    #[test]
    fn chunked_counts_only_as_the_last_transfer_coding() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let run = |value: &str| admit_at_epoch(&p, &head(200, &[("transfer-encoding", value)]));
        assert!(run("chunked").is_ok());
        assert!(run("gzip, chunked").is_ok());
        assert!(run("gzip,Chunked").is_ok());
        assert_eq!(run("chunked, gzip"), Err(NotStored::Unframed));
        assert_eq!(run("gzip"), Err(NotStored::Unframed));
    }

    #[test]
    fn a_max_age_wins_over_an_expires_that_is_present() {
        let p = policy();
        let date = httpdate::fmt_http_date(SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000));
        let expires =
            httpdate::fmt_http_date(SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_090));
        let fresh = |cc: &str| {
            ok(
                &p,
                &[
                    ("date", date.as_str()),
                    ("expires", expires.as_str()),
                    ("cache-control", cc),
                ],
            )
            .map(|a| a.fresh_for.as_secs())
        };
        assert_eq!(fresh("max-age=30"), Ok(30));
        assert_eq!(fresh("max-age=200"), Ok(200));
        assert_eq!(fresh("s-maxage=20, max-age=30"), Ok(20));
        assert_eq!(fresh("public"), Ok(90), "Expires counts without a max-age");
    }
}
