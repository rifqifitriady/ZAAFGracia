//! Request headers that configuration-driven changes may never touch:
//! framing, routing, identity, credentials and gateway-owned headers. Lua
//! plugins (V5) refuse them today through `gateway_lua::is_protected`, a
//! re-export of `is_protected_request_header`; E1b route filters use the
//! same list, so the two can never disagree.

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
/// Case-insensitive.
pub fn is_protected_request_header(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    PROTECTED_REQUEST_HEADERS.contains(&name.as_str()) || name.starts_with("x-forwarded-")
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
        assert!(!is_protected_request_header("x-forwarded"));
        assert!(!is_protected_request_header("x-api-version"));
    }
}
