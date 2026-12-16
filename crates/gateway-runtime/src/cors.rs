//! CORS response headers (E1 spec §3.4): the preflight answer, the headers
//! of actual responses (upstream and gateway-generated) and `Vary` merging.

use std::sync::Arc;

use gateway_config::CompiledCors;
use pingora::Result;
use pingora::http::ResponseHeader;

/// `Vary` of every preflight answer, allowed or refused.
pub(crate) const PREFLIGHT_VARY: &str =
    "Origin, Access-Control-Request-Method, Access-Control-Request-Headers";

/// The CORS state of a request whose route binds a `cors` policy.
#[derive(Debug, Clone)]
pub(crate) enum CorsState {
    /// An actual request. `allow_origin` is the `Access-Control-Allow-Origin`
    /// value when the request's origin is allowed.
    Actual {
        cors: Arc<CompiledCors>,
        allow_origin: Option<String>,
    },
    /// A preflight: any answer other than the allowed 204 carries no
    /// `Access-Control-*` header, only `PREFLIGHT_VARY`.
    Preflight,
}

impl CorsState {
    /// Applies the CORS headers to a final response (status ≥ 200) that the
    /// gateway sends for this request; interim responses are left alone.
    pub(crate) fn apply(&self, response: &mut ResponseHeader) -> Result<()> {
        if response.status.as_u16() < 200 {
            return Ok(());
        }
        match self {
            CorsState::Actual { cors, allow_origin } => {
                apply_actual(response, cors, allow_origin.as_deref())
            }
            CorsState::Preflight => merge_vary(response, PREFLIGHT_VARY),
        }
    }
}

/// Removes every `access-control-*` header, sets the allowed-origin headers
/// when `allow_origin` is set, and merges `Origin` into `Vary`.
pub(crate) fn apply_actual(
    response: &mut ResponseHeader,
    cors: &CompiledCors,
    allow_origin: Option<&str>,
) -> Result<()> {
    strip_access_control(response);
    if let Some(origin) = allow_origin {
        response.insert_header("access-control-allow-origin", origin)?;
        if cors.credentials {
            response.insert_header("access-control-allow-credentials", "true")?;
        }
        if let Some(expose) = &cors.expose_headers_value {
            response.insert_header("access-control-expose-headers", expose.as_str())?;
        }
    }
    merge_vary(response, "Origin")
}

/// The headers of an allowed preflight's 204. The configured lists are
/// sent, never the requested ones reflected.
pub(crate) fn preflight_headers(
    response: &mut ResponseHeader,
    cors: &CompiledCors,
    allow_origin: &str,
) -> Result<()> {
    response.insert_header("access-control-allow-origin", allow_origin)?;
    response.insert_header("access-control-allow-methods", cors.allow_methods.as_str())?;
    if let Some(headers) = &cors.allow_headers_value {
        response.insert_header("access-control-allow-headers", headers.as_str())?;
    }
    if cors.credentials {
        response.insert_header("access-control-allow-credentials", "true")?;
    }
    if let Some(max_age) = cors.max_age {
        response.insert_header("access-control-max-age", max_age.to_string())?;
    }
    response.insert_header("vary", PREFLIGHT_VARY)
}

fn strip_access_control(response: &mut ResponseHeader) {
    let names: Vec<String> = response
        .headers
        .keys()
        .map(|n| n.as_str())
        .filter(|n| n.starts_with("access-control-"))
        .map(str::to_string)
        .collect();
    for name in names {
        response.remove_header(&name);
    }
}

/// Merges the comma-separated `names` into `Vary`: each one missing
/// (compared case-insensitively) is appended to the existing value, which
/// is never replaced; `Vary: *` is left alone. A `Vary` line the gateway
/// cannot read (bytes outside visible ASCII) is kept as the upstream sent
/// it, and the missing names go in a line of their own.
pub(crate) fn merge_vary(response: &mut ResponseHeader, names: &str) -> Result<()> {
    let unreadable = response
        .headers
        .get_all("vary")
        .iter()
        .any(|v| v.to_str().is_err());
    let existing: Vec<String> = response
        .headers
        .get_all("vary")
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .map(|item| item.trim().to_string())
        .filter(|item| !item.is_empty())
        .collect();
    if existing.iter().any(|item| item == "*") {
        return Ok(());
    }
    let missing: Vec<&str> = names
        .split(',')
        .map(str::trim)
        .filter(|name| !existing.iter().any(|e| e.eq_ignore_ascii_case(name)))
        .collect();
    if missing.is_empty() {
        return Ok(());
    }
    if unreadable {
        return response
            .append_header("vary", missing.join(", "))
            .map(|_| ());
    }
    let merged = existing
        .iter()
        .map(String::as_str)
        .chain(missing)
        .collect::<Vec<_>>()
        .join(", ");
    response.insert_header("vary", merged)
}

#[cfg(test)]
mod tests {
    use super::{CorsState, PREFLIGHT_VARY, apply_actual, merge_vary, preflight_headers};
    use gateway_config::{AllowedOrigins, CompiledCors, Method};
    use pingora::http::ResponseHeader;
    use std::sync::Arc;

    fn cors(credentials: bool, expose: &[&str]) -> Arc<CompiledCors> {
        let expose: Vec<String> = expose.iter().map(|s| s.to_string()).collect();
        Arc::new(CompiledCors {
            policy_id: "c".into(),
            origins: AllowedOrigins::List(["https://app.example.com".to_string()].into()),
            methods: vec![Method::GET, Method::POST],
            allow_methods: "GET, POST".into(),
            allow_headers: vec!["authorization".into(), "content-type".into()],
            allow_headers_value: Some("authorization, content-type".into()),
            expose_headers_value: (!expose.is_empty()).then(|| expose.join(", ")),
            credentials,
            max_age: Some(600),
        })
    }

    fn response(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
        let mut r = ResponseHeader::build(status, None).unwrap();
        for (name, value) in headers {
            r.append_header(name.to_string(), *value).unwrap();
        }
        r
    }

    fn get<'a>(r: &'a ResponseHeader, name: &str) -> Vec<&'a str> {
        r.headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap())
            .collect()
    }

    #[test]
    fn vary_is_merged_never_replaced() {
        for (existing, expected) in [
            (vec![], "Origin"),
            (vec!["Accept-Encoding"], "Accept-Encoding, Origin"),
            (vec!["accept-encoding", "origin"], "accept-encoding, origin"),
            (vec!["Accept, ORIGIN"], "Accept, ORIGIN"),
            (vec!["*"], "*"),
        ] {
            let headers: Vec<(&str, &str)> = existing.iter().map(|v| ("vary", *v)).collect();
            let mut r = response(200, &headers);
            merge_vary(&mut r, "Origin").unwrap();
            assert_eq!(get(&r, "vary").join(", "), expected, "{existing:?}");
        }
        let mut r = response(403, &[("vary", "Origin")]);
        merge_vary(&mut r, PREFLIGHT_VARY).unwrap();
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
    }

    #[test]
    fn an_unreadable_vary_line_is_kept_and_ours_is_added_beside_it() {
        let mut r = response(200, &[("vary", "accept")]);
        r.append_header("vary", &b"x-\xffbad"[..]).unwrap();
        merge_vary(&mut r, "Origin").unwrap();
        let lines: Vec<Vec<u8>> = r
            .headers
            .get_all("vary")
            .iter()
            .map(|v| v.as_bytes().to_vec())
            .collect();
        assert_eq!(
            lines,
            [
                b"accept".to_vec(),
                b"x-\xffbad".to_vec(),
                b"Origin".to_vec()
            ]
        );
        // Already named on a readable line: nothing is added.
        let mut r = response(200, &[("vary", "origin")]);
        r.append_header("vary", &b"\xff"[..]).unwrap();
        merge_vary(&mut r, "Origin").unwrap();
        assert_eq!(r.headers.get_all("vary").iter().count(), 2);
    }

    #[test]
    fn an_unreadable_vary_line_beside_a_star_or_a_name_list() {
        let lines = |r: &ResponseHeader| -> Vec<Vec<u8>> {
            r.headers
                .get_all("vary")
                .iter()
                .map(|v| v.as_bytes().to_vec())
                .collect()
        };
        // A readable `*` leaves everything alone, the unreadable line too.
        let mut r = response(200, &[("vary", "*")]);
        r.append_header("vary", &b"\xff"[..]).unwrap();
        merge_vary(&mut r, "Origin").unwrap();
        assert_eq!(lines(&r), [b"*".to_vec(), b"\xff".to_vec()]);
        // A multi-name list: only the missing names, in one line of their own.
        let mut r = response(200, &[("vary", "origin, Access-Control-Request-Method")]);
        r.append_header("vary", &b"x-\xfe"[..]).unwrap();
        merge_vary(&mut r, PREFLIGHT_VARY).unwrap();
        assert_eq!(
            lines(&r),
            [
                b"origin, Access-Control-Request-Method".to_vec(),
                b"x-\xfe".to_vec(),
                b"Access-Control-Request-Headers".to_vec()
            ]
        );
        // Nothing readable at all: every name goes in one new line.
        let mut r = response(200, &[]);
        r.append_header("vary", &b"\xff"[..]).unwrap();
        merge_vary(&mut r, PREFLIGHT_VARY).unwrap();
        assert_eq!(
            lines(&r),
            [b"\xff".to_vec(), PREFLIGHT_VARY.as_bytes().to_vec()]
        );
    }

    #[test]
    fn actual_responses_lose_upstream_cors_headers() {
        let policy = cors(true, &["x-request-id"]);
        let mut r = response(
            200,
            &[
                ("access-control-allow-origin", "*"),
                ("access-control-allow-headers", "x-evil"),
                ("content-type", "text/plain"),
            ],
        );
        apply_actual(&mut r, &policy, Some("https://app.example.com")).unwrap();
        assert_eq!(
            get(&r, "access-control-allow-origin"),
            ["https://app.example.com"]
        );
        assert_eq!(get(&r, "access-control-allow-credentials"), ["true"]);
        assert_eq!(get(&r, "access-control-expose-headers"), ["x-request-id"]);
        assert!(get(&r, "access-control-allow-headers").is_empty());
        assert_eq!(get(&r, "vary"), ["Origin"]);
        assert_eq!(get(&r, "content-type"), ["text/plain"]);

        // A disallowed or absent origin: stripped, no CORS header, Vary kept.
        let mut r = response(200, &[("access-control-allow-origin", "*")]);
        apply_actual(&mut r, &cors(false, &[]), None).unwrap();
        assert!(get(&r, "access-control-allow-origin").is_empty());
        assert_eq!(get(&r, "vary"), ["Origin"]);
    }

    #[test]
    fn interim_responses_are_left_alone() {
        let state = CorsState::Actual {
            cors: cors(false, &[]),
            allow_origin: Some("https://app.example.com".into()),
        };
        let mut r = response(101, &[]);
        state.apply(&mut r).unwrap();
        assert!(r.headers.is_empty());
        let mut r = response(403, &[]);
        CorsState::Preflight.apply(&mut r).unwrap();
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
        assert!(get(&r, "access-control-allow-origin").is_empty());
    }

    #[test]
    fn preflight_headers_send_the_configured_lists() {
        let mut r = response(204, &[]);
        preflight_headers(&mut r, &cors(true, &[]), "https://app.example.com").unwrap();
        assert_eq!(
            get(&r, "access-control-allow-origin"),
            ["https://app.example.com"]
        );
        assert_eq!(get(&r, "access-control-allow-methods"), ["GET, POST"]);
        assert_eq!(
            get(&r, "access-control-allow-headers"),
            ["authorization, content-type"]
        );
        assert_eq!(get(&r, "access-control-allow-credentials"), ["true"]);
        assert_eq!(get(&r, "access-control-max-age"), ["600"]);
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
        assert!(get(&r, "content-length").is_empty());
    }
}
