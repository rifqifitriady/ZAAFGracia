//! Headers that configuration-driven changes may never touch: framing,
//! routing, identity, credentials and gateway-owned headers. Lua plugins
//! (V5) refuse the request list through `gateway_lua::is_protected`, a
//! re-export of `is_protected_request_header`; E1b route filters use the
//! same request list, so the two can never disagree. The response list is
//! the filters' own (spec §5.4).

/// Every `x-forwarded-*` header is protected too (see
/// `is_protected_request_header`).
pub const PROTECTED_REQUEST_HEADERS: [&str; 16] = [
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
    "expect",
    "authorization",
    "proxy-authorization",
    "cookie",
    "forwarded",
    "x-real-ip",
    "x-request-id",
];

/// True for a request header no plugin or filter may set, add or remove.
/// Case-insensitive; every spelling of the reserved identity prefix is
/// protected (see `is_reserved_identity_header`).
pub fn is_protected_request_header(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    PROTECTED_REQUEST_HEADERS.contains(&lower.as_str())
        || lower.starts_with("x-forwarded-")
        || is_reserved_identity_header(name)
}

/// True when the name, after ASCII lower-casing and with every `_` read as
/// `-`, is `x-zaaf-auth` or starts with `x-zaaf-auth-`. CGI-style upstreams
/// map `_` and `-` to one variable name, so the underscore and mixed-case
/// spellings must go the same way as the hyphen spelling. `x-zaaf-authx` is
/// not in the prefix. Allocation-free: it runs once per request header.
pub fn is_reserved_identity_header(name: &str) -> bool {
    const PREFIX: &[u8] = b"x-zaaf-auth";
    let bytes = name.as_bytes();
    if bytes.len() < PREFIX.len() {
        return false;
    }
    let normalised = |b: u8| {
        if b == b'_' {
            b'-'
        } else {
            b.to_ascii_lowercase()
        }
    };
    bytes[..PREFIX.len()]
        .iter()
        .zip(PREFIX)
        .all(|(&b, &p)| normalised(b) == p)
        && bytes
            .get(PREFIX.len())
            .is_none_or(|&b| normalised(b) == b'-')
}

/// Response headers a `response_header_modifier` may not name: framing and
/// hop-by-hop headers, and the gateway's `x-request-id`. Every
/// `access-control-*` header is protected too (see
/// `is_protected_response_header`): the route's `cors` policy owns them.
pub const PROTECTED_RESPONSE_HEADERS: [&str; 9] = [
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
    "x-request-id",
];

/// True for a response header no filter may set, add or remove.
/// Case-insensitive.
pub fn is_protected_response_header(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    PROTECTED_RESPONSE_HEADERS.contains(&name.as_str()) || name.starts_with("access-control-")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_list_and_every_x_forwarded_header_are_protected_in_any_case() {
        for name in PROTECTED_REQUEST_HEADERS {
            assert!(is_protected_request_header(name), "{name}");
            assert!(
                is_protected_request_header(&name.to_ascii_uppercase()),
                "{name}"
            );
        }
        assert!(is_protected_request_header("X-Forwarded-Anything"));
        assert!(is_protected_request_header("x_zaaf_auth_consumer"));
        assert!(!is_protected_request_header("x-forwarded"));
        assert!(!is_protected_request_header("x-api-version"));
    }

    #[test]
    fn the_reserved_identity_prefix_is_matched_after_normalisation() {
        for name in [
            "x-zaaf-auth",
            "x-zaaf-auth-",
            "x-zaaf-auth-consumer",
            "X-Zaaf-Auth-Consumer",
            "x_zaaf_auth_consumer",
            "X_ZAAF_AUTH_CONSUMER",
            "X_Zaaf-Auth_Consumer",
            "x_zaaf_auth",
            "x-zaaf_auth-roles",
        ] {
            assert!(is_reserved_identity_header(name), "{name}");
            assert!(is_protected_request_header(name), "{name}");
        }
        for name in [
            "x-zaaf-authx",
            "x_zaaf_authx",
            "x-zaaf-aut",
            "x-zaaf",
            "x-zaaf-user",
            "xzaaf-auth",
            "y-zaaf-auth-consumer",
            "x.zaaf.auth.consumer",
            "",
        ] {
            assert!(!is_reserved_identity_header(name), "{name}");
        }
    }
}
