//! `kind: cors` (E1 spec §3): origin grammar and normalisation, the
//! compiled policy, the preflight decision and preflight route selection.
//! Pure: the runtime and `gatewayd explain` share it.

use std::collections::HashSet;
use std::net::{Ipv4Addr, Ipv6Addr};

use crate::compile::{CompiledConfig, CompiledRoute, normalise_route_hostname};
use crate::error::{Problem, codes};
use crate::model::{CorsPolicy, Method};
use crate::request::RequestMeta;
use crate::route::select_route;

/// The configured origins: `*`, or a set of normalised origins.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AllowedOrigins {
    Any,
    List(HashSet<String>),
}

/// A `cors` policy ready for requests: origins normalised, header values
/// preformatted.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledCors {
    pub policy_id: String,
    pub origins: AllowedOrigins,
    pub methods: Vec<Method>,
    /// `Access-Control-Allow-Methods`: `allow_methods` joined with `", "`.
    pub allow_methods: String,
    /// `allow_headers`, lowercase.
    pub allow_headers: Vec<String>,
    /// `Access-Control-Allow-Headers`; `None` when `allow_headers` is empty.
    pub allow_headers_value: Option<String>,
    /// `Access-Control-Expose-Headers`; `None` when `expose_headers` is empty.
    pub expose_headers_value: Option<String>,
    pub credentials: bool,
    /// `Access-Control-Max-Age`; `None` when `max_age_seconds` is absent.
    pub max_age: Option<u64>,
}

/// Why a preflight was refused (the `reason` of `gatewayd explain`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PreflightDenial {
    OriginNotAllowed,
    MethodNotAllowed,
    HeadersNotAllowed,
}

impl PreflightDenial {
    pub fn as_str(self) -> &'static str {
        match self {
            PreflightDenial::OriginNotAllowed => "origin_not_allowed",
            PreflightDenial::MethodNotAllowed => "method_not_allowed",
            PreflightDenial::HeadersNotAllowed => "headers_not_allowed",
        }
    }
}

/// The answer to a preflight.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PreflightDecision {
    /// 204; `allow_origin` is the `Access-Control-Allow-Origin` value.
    Allowed { allow_origin: String },
    /// 403 `cors_preflight_denied`.
    Denied(PreflightDenial),
}

/// A CORS preflight for a route that binds a `cors` policy.
#[derive(Debug, Clone)]
pub struct Preflight<'a> {
    /// The route selected with `Access-Control-Request-Method` as the method.
    pub route: &'a CompiledRoute,
    pub cors: &'a CompiledCors,
    pub decision: PreflightDecision,
}

pub const ORIGIN_MESSAGE: &str = "must be an origin such as https://app.example.com (scheme, host, optional port, no path), or *";

/// Compiles a `cors` policy at `/spec/policies/{index}`. Lengths, counts,
/// methods and header names were checked by `parse_config`.
pub(crate) fn compile_cors(
    policy: &CorsPolicy,
    pointer: &str,
    problems: &mut Vec<Problem>,
) -> CompiledCors {
    let any = policy.allow_origins.iter().any(|o| o == "*");
    let mut origins = HashSet::new();
    for (j, origin) in policy.allow_origins.iter().enumerate() {
        let at = format!("{pointer}/allow_origins/{j}");
        if origin == "*" {
            if policy.allow_origins.len() > 1 {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    at,
                    "* must be the only origin",
                ));
            }
            continue;
        }
        match normalise_origin(origin) {
            Some(origin) => {
                origins.insert(origin);
            }
            None => problems.push(Problem::new(codes::INVALID_VALUE, at, ORIGIN_MESSAGE)),
        }
    }
    if any && policy.allow_credentials {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{pointer}/allow_credentials"),
            "credentials cannot be allowed for the * origin; list the origins",
        ));
    }
    let join = |names: &[String]| (!names.is_empty()).then(|| names.join(", "));
    CompiledCors {
        policy_id: policy.id.clone(),
        origins: if any {
            AllowedOrigins::Any
        } else {
            AllowedOrigins::List(origins)
        },
        methods: policy.allow_methods.clone(),
        allow_methods: policy
            .allow_methods
            .iter()
            .map(|m| m.as_str())
            .collect::<Vec<_>>()
            .join(", "),
        allow_headers: policy.allow_headers.clone(),
        allow_headers_value: join(&policy.allow_headers),
        expose_headers_value: join(&policy.expose_headers),
        credentials: policy.allow_credentials,
        max_age: policy.max_age_seconds,
    }
}

impl CompiledCors {
    /// `Access-Control-Allow-Origin` for a request whose single `Origin`
    /// value is `origin`: the normalised configured origin, or `*`. `None`
    /// when the origin is absent, does not parse or is not allowed.
    pub fn allow_origin(&self, origin: Option<&str>) -> Option<String> {
        let origin = normalise_origin(origin?)?;
        match &self.origins {
            AllowedOrigins::Any => Some("*".to_string()),
            AllowedOrigins::List(list) => list.contains(&origin).then_some(origin),
        }
    }

    /// The preflight decision. `request_headers` are the names listed in
    /// `Access-Control-Request-Headers` (see `request_header_names`). The
    /// configured lists are answered, never the requested ones reflected.
    pub fn preflight(
        &self,
        origin: Option<&str>,
        method: Method,
        request_headers: &[String],
    ) -> PreflightDecision {
        let Some(allow_origin) = self.allow_origin(origin) else {
            return PreflightDecision::Denied(PreflightDenial::OriginNotAllowed);
        };
        if !self.methods.contains(&method) {
            return PreflightDecision::Denied(PreflightDenial::MethodNotAllowed);
        }
        if !request_headers
            .iter()
            .all(|name| self.allow_headers.contains(name))
        {
            return PreflightDecision::Denied(PreflightDenial::HeadersNotAllowed);
        }
        PreflightDecision::Allowed { allow_origin }
    }
}

/// The names of every `Access-Control-Request-Headers` value:
/// comma-separated, trimmed, lowercased, empty items ignored.
pub fn request_header_names<'a>(values: impl IntoIterator<Item = &'a str>) -> Vec<String> {
    values
        .into_iter()
        .flat_map(|v| v.split(','))
        .map(|name| name.trim_matches([' ', '\t']).to_ascii_lowercase())
        .filter(|name| !name.is_empty())
        .collect()
}

/// The request's `Origin` when it has exactly one value; `None` for none
/// or several (several match nothing).
pub fn single_origin<'a>(mut values: impl Iterator<Item = &'a str>) -> Option<&'a str> {
    let first = values.next()?;
    values.next().is_none().then_some(first)
}

/// Selects the route of a CORS preflight. `request` is a preflight when its
/// method is `OPTIONS`, it has an `Origin` header and exactly one
/// `Access-Control-Request-Method` naming one of the nine methods. The
/// route is selected as if the request used that method; `None` when the
/// request is not a preflight, no route matches, or the route binds no
/// `cors` policy: the request is then an ordinary `OPTIONS` request.
pub fn select_preflight<'a>(
    config: &'a CompiledConfig,
    request: &RequestMeta,
) -> Option<Preflight<'a>> {
    if request.method() != "OPTIONS" {
        return None;
    }
    let values = |name: &'static str| {
        request
            .headers()
            .iter()
            .filter(move |(n, _)| n == name)
            .map(|(_, v)| v.as_str())
    };
    values("origin").next()?;
    let method = Method::from_name(single_origin(values("access-control-request-method"))?)?;
    let route = select_route(config, &request.clone().with_method(method.as_str()))?;
    let cors = route.cors.as_deref()?;
    let headers = request_header_names(values("access-control-request-headers"));
    let decision = cors.preflight(single_origin(values("origin")), method, &headers);
    Some(Preflight {
        route,
        cors,
        decision,
    })
}

/// `scheme "://" host [":" port]`, normalised: scheme and host lowercased,
/// IPv6 literals in RFC 5952 form, the scheme's default port removed.
/// `None` for anything else, including `null`, a path (even `/`), a query,
/// a fragment, user info, a trailing dot and non-ASCII text.
pub fn normalise_origin(raw: &str) -> Option<String> {
    let (scheme, rest) = raw.split_once("://")?;
    let scheme = scheme.to_ascii_lowercase();
    let default_port = match scheme.as_str() {
        "http" => 80,
        "https" => 443,
        _ => return None,
    };
    if rest.is_empty()
        || !rest.bytes().all(|b| b.is_ascii_graphic())
        || rest.contains(['/', '?', '#', '@', '\\'])
    {
        return None;
    }
    let (host, port) = if let Some(after) = rest.strip_prefix('[') {
        let (inside, tail) = after.split_once(']')?;
        let ip: Ipv6Addr = inside.parse().ok()?;
        (format!("[{ip}]"), port_suffix(tail)?)
    } else {
        let (name, tail) = match rest.find(':') {
            Some(i) => rest.split_at(i),
            None => (rest, ""),
        };
        if name.ends_with('.') {
            return None;
        }
        let name = normalise_route_hostname(name).ok()?;
        // A numeric last label makes the host an IPv4 address (WHATWG URL):
        // only the dotted-quad form is accepted.
        let last = name.rsplit('.').next().unwrap_or_default();
        let decimal = last.bytes().all(|b| b.is_ascii_digit());
        let hex = last
            .strip_prefix("0x")
            .is_some_and(|digits| digits.bytes().all(|b| b.is_ascii_hexdigit()));
        if (decimal || hex) && name.parse::<Ipv4Addr>().is_err() {
            return None;
        }
        (name, port_suffix(tail)?)
    };
    Some(match port {
        Some(port) if port != default_port => format!("{scheme}://{host}:{port}"),
        _ => format!("{scheme}://{host}"),
    })
}

/// `""` is no port; `":1"` to `":65535"` a port; anything else `None`.
fn port_suffix(tail: &str) -> Option<Option<u16>> {
    if tail.is_empty() {
        return Some(None);
    }
    let digits = tail.strip_prefix(':')?;
    if digits.is_empty() || digits.len() > 5 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let port: u32 = digits.parse().ok()?;
    (1..=65_535).contains(&port).then_some(Some(port as u16))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn origins_are_normalised() {
        for (raw, normal) in [
            ("https://app.example.com", "https://app.example.com"),
            ("HTTPS://App.Example.COM", "https://app.example.com"),
            ("https://app.example.com:443", "https://app.example.com"),
            ("http://localhost:80", "http://localhost"),
            ("http://localhost:5173", "http://localhost:5173"),
            ("https://app.example.com:80", "https://app.example.com:80"),
            ("http://192.0.2.7:8080", "http://192.0.2.7:8080"),
            ("http://[2001:DB8:0:0::1]:8080", "http://[2001:db8::1]:8080"),
            (
                "https://xn--bcher-kva.example",
                "https://xn--bcher-kva.example",
            ),
        ] {
            assert_eq!(normalise_origin(raw).as_deref(), Some(normal), "{raw}");
        }
    }

    #[test]
    fn non_origins_are_refused() {
        for raw in [
            "null",
            "*",
            "",
            "app.example.com",
            "ftp://app.example.com",
            "https://",
            "https://app.example.com/",
            "https://app.example.com/x",
            "https://app.example.com?x",
            "https://app.example.com#x",
            "https://user@app.example.com",
            "https://app.example.com.",
            "https://*.example.com",
            "https://app.example.com:0",
            "https://app.example.com:65536",
            "https://app.example.com:",
            "https://app.example.com:8a",
            "https://bücher.example",
            "https://app example.com",
            "http://[::1",
            "http://[fe80::1%25eth0]",
            "http://999.1.1.1",
            "http://127.1",
            "http://0x7f.1",
            "https://-app.example.com",
            "https://app.example.com:443:1",
        ] {
            assert_eq!(normalise_origin(raw), None, "{raw}");
        }
    }

    fn cors(origins: &[&str], credentials: bool) -> (CompiledCors, Vec<Problem>) {
        let policy = CorsPolicy {
            id: "web".into(),
            allow_origins: origins.iter().map(|o| o.to_string()).collect(),
            allow_methods: vec![Method::GET, Method::POST],
            allow_headers: vec!["authorization".into(), "content-type".into()],
            expose_headers: vec!["x-request-id".into()],
            allow_credentials: credentials,
            max_age_seconds: Some(600),
        };
        let mut problems = Vec::new();
        let compiled = compile_cors(&policy, "/spec/policies/0", &mut problems);
        (compiled, problems)
    }

    #[test]
    fn header_values_are_preformatted() {
        let (c, problems) = cors(&["https://app.example.com"], true);
        assert!(problems.is_empty());
        assert_eq!(c.allow_methods, "GET, POST");
        assert_eq!(
            c.allow_headers_value.as_deref(),
            Some("authorization, content-type")
        );
        assert_eq!(c.expose_headers_value.as_deref(), Some("x-request-id"));
        assert_eq!(c.max_age, Some(600));
    }

    #[test]
    fn the_configured_origin_is_echoed_never_the_request_spelling() {
        let (c, _) = cors(&["https://APP.example.com:443"], true);
        assert_eq!(
            c.allow_origin(Some("https://app.EXAMPLE.com")).as_deref(),
            Some("https://app.example.com")
        );
        assert_eq!(c.allow_origin(Some("https://evil.example.com")), None);
        assert_eq!(c.allow_origin(Some("null")), None);
        assert_eq!(c.allow_origin(None), None);
        let (any, _) = cors(&["*"], false);
        assert_eq!(
            any.allow_origin(Some("https://x.example")).as_deref(),
            Some("*")
        );
        assert_eq!(any.allow_origin(Some("null")), None);
    }

    #[test]
    fn preflight_checks_origin_then_method_then_headers() {
        let (c, _) = cors(&["https://app.example.com"], false);
        let origin = Some("https://app.example.com");
        let names = |s: &[&str]| s.iter().map(|n| n.to_string()).collect::<Vec<_>>();
        assert_eq!(
            c.preflight(origin, Method::POST, &names(&["content-type"])),
            PreflightDecision::Allowed {
                allow_origin: "https://app.example.com".into()
            }
        );
        assert_eq!(
            c.preflight(Some("https://other.example"), Method::DELETE, &[]),
            PreflightDecision::Denied(PreflightDenial::OriginNotAllowed)
        );
        assert_eq!(
            c.preflight(origin, Method::DELETE, &[]),
            PreflightDecision::Denied(PreflightDenial::MethodNotAllowed)
        );
        assert_eq!(
            c.preflight(origin, Method::GET, &names(&["x-debug"])),
            PreflightDecision::Denied(PreflightDenial::HeadersNotAllowed)
        );
    }

    #[test]
    fn request_header_lists_are_split_trimmed_and_lowercased() {
        assert_eq!(
            request_header_names(["Content-Type , ,X-Api-Version", "\tauthorization"]),
            ["content-type", "x-api-version", "authorization"]
        );
        assert!(request_header_names([""]).is_empty());
    }

    #[test]
    fn origin_problems_point_at_the_entry_or_the_credentials_flag() {
        let (_, problems) = cors(&["https://a.example", "https://a.example/x", "*"], true);
        let got: Vec<_> = problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str(), p.message.as_str()))
            .collect();
        assert_eq!(
            got,
            [
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_origins/1",
                    ORIGIN_MESSAGE
                ),
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_origins/2",
                    "* must be the only origin"
                ),
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_credentials",
                    "credentials cannot be allowed for the * origin; list the origins"
                ),
            ]
        );
    }

    #[test]
    fn a_single_origin_is_required() {
        assert_eq!(single_origin(["a"].into_iter()), Some("a"));
        assert_eq!(single_origin(["a", "b"].into_iter()), None);
        assert_eq!(single_origin([].into_iter()), None);
    }
}
