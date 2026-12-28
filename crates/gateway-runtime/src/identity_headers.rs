//! The reserved `x-zaaf-auth` request headers (E2b1): removed from every
//! request the client sends, and, when a JWT policy asks for it, set from
//! the validated identity only.
//!
//! The hyphen spelling is the only one the gateway ever sends. A client
//! header is matched after normalisation (ASCII lower-case, `_` read as `-`)
//! because CGI-style upstreams map both separators to one variable name: an
//! unstripped `x_zaaf_auth_consumer` would reach the application as the
//! trusted `x-zaaf-auth-consumer`.

use gateway_config::is_reserved_identity_header;
use gateway_policy::Identity;
use pingora::Result;
use pingora::http::RequestHeader;

/// Longest value of `x-zaaf-auth-scopes` and `x-zaaf-auth-roles`, in bytes.
/// A longer value is dropped with its header, never truncated: a truncated
/// list could drop the one scope or role the upstream decides on.
pub(crate) const MAX_SCOPES_BYTES: usize = 2048;
pub(crate) const MAX_ROLES_BYTES: usize = 1024;

/// Removes every header whose normalised name is `x-zaaf-auth` or starts
/// with `x-zaaf-auth-`, all occurrences. The common case, a request with no
/// such header, scans the names once and allocates nothing. Returns how many
/// distinct header names were removed.
pub(crate) fn strip_reserved(request: &mut RequestHeader) -> usize {
    if !request
        .headers
        .keys()
        .any(|name| is_reserved_identity_header(name.as_str()))
    {
        return 0;
    }
    let names: Vec<_> = request
        .headers
        .keys()
        .filter(|name| is_reserved_identity_header(name.as_str()))
        .cloned()
        .collect();
    for name in &names {
        request.remove_header(name);
    }
    names.len()
}

/// Removes the caller's own credential, the `Authorization` header, for a
/// policy that says `forward_credential: false`: every value, whatever the
/// case of the name (header names are one key after parsing). Runs after the
/// identity was taken from the token and before the route's filters and the
/// plugins' header changes are applied. Other credential headers
/// (`proxy-authorization`, `cookie`) are not this policy's business.
pub(crate) fn remove_credential(request: &mut RequestHeader) {
    request.remove_header("authorization");
}

/// Sets the identity headers of a request whose JWT policy has
/// `identity.forward`. Values come from the validated identity, which holds
/// visible ASCII only. A header with nothing to say (no consumer, no scopes,
/// no roles) is not sent. Returns how many headers were dropped for size.
pub(crate) fn set_identity_headers(request: &mut RequestHeader, identity: &Identity) -> Result<u8> {
    request.insert_header("x-zaaf-auth-method", identity.method.as_str())?;
    request.insert_header("x-zaaf-auth-tenant", identity.tenant.as_ref())?;
    if let Some(consumer) = &identity.consumer {
        request.insert_header("x-zaaf-auth-consumer", consumer.as_ref())?;
    }
    if let Some(credential) = &identity.credential_id {
        request.insert_header("x-zaaf-auth-credential", credential.as_ref())?;
    }
    let mut dropped = 0;
    for (name, values, max) in [
        ("x-zaaf-auth-scopes", &identity.scopes, MAX_SCOPES_BYTES),
        ("x-zaaf-auth-roles", &identity.roles, MAX_ROLES_BYTES),
    ] {
        if values.is_empty() {
            continue;
        }
        let joined = values.join(" ");
        if joined.len() > max {
            dropped += 1;
        } else {
            request.insert_header(name, joined)?;
        }
    }
    Ok(dropped)
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::JwtIdentity;
    use gateway_policy::IdentityRules;
    use serde_json::{Map, Value, json};

    fn request(headers: &[(&str, &str)]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        for (name, value) in headers {
            request
                .append_header(name.to_string(), value.to_string())
                .unwrap();
        }
        request
    }

    fn names(request: &RequestHeader) -> Vec<String> {
        let mut names: Vec<String> = request
            .headers
            .keys()
            .map(|n| n.as_str().to_string())
            .collect();
        names.sort();
        names
    }

    fn identity(claims: Value, sub: &str) -> Identity {
        let rules: JwtIdentity = serde_json::from_value(json!({
            "role_claim": ["roles"], "tenant_claim": "tid", "forward": true
        }))
        .unwrap();
        let claims: Map<String, Value> = claims.as_object().cloned().unwrap();
        IdentityRules::from_config(&rules)
            .extract("jwt", sub.to_string(), &claims)
            .expect("identity")
    }

    #[test]
    fn every_spelling_and_every_duplicate_of_the_prefix_is_removed() {
        let mut r = request(&[
            ("x-zaaf-auth-consumer", "jwt:root"),
            ("X-Zaaf-Auth-Consumer", "jwt:root-2"),
            ("x_zaaf_auth_consumer", "jwt:root-3"),
            ("X_ZAAF_AUTH_ROLES", "admin"),
            ("X_Zaaf-Auth_Tenant", "other"),
            ("x-zaaf-auth", "1"),
            ("x-zaaf-auth", "2"),
            ("x-zaaf-auth-", "3"),
            ("x-zaaf-authx", "kept"),
            ("x-request-header", "kept"),
            ("host", "api.example.test"),
        ]);
        let removed = strip_reserved(&mut r);
        assert_eq!(removed, 6);
        assert_eq!(names(&r), ["host", "x-request-header", "x-zaaf-authx"]);
    }

    #[test]
    fn a_request_without_a_reserved_header_is_left_alone() {
        let mut r = request(&[("host", "a"), ("x-api-version", "2")]);
        assert_eq!(strip_reserved(&mut r), 0);
        assert_eq!(names(&r), ["host", "x-api-version"]);
    }

    #[test]
    fn the_credential_is_removed_in_every_spelling_and_other_headers_stay() {
        let mut r = request(&[
            ("Authorization", "Bearer one"),
            ("authorization", "Bearer two"),
            ("AUTHORIZATION", "Bearer three"),
            ("proxy-authorization", "kept"),
            ("cookie", "kept"),
            ("x-api-version", "kept"),
        ]);
        remove_credential(&mut r);
        assert_eq!(
            names(&r),
            ["cookie", "proxy-authorization", "x-api-version"]
        );
        // Nothing to remove is not an error.
        remove_credential(&mut r);
        assert_eq!(names(&r).len(), 3);
    }

    #[test]
    fn the_identity_headers_come_from_the_identity_in_the_hyphen_spelling() {
        let id = identity(
            json!({"scope": "b a", "roles": ["ops"], "tid": "acme"}),
            "alice",
        );
        let mut r = request(&[("host", "a")]);
        assert_eq!(set_identity_headers(&mut r, &id).unwrap(), 0);
        let get = |n: &str| r.headers.get(n).map(|v| v.to_str().unwrap().to_string());
        assert_eq!(get("x-zaaf-auth-method").as_deref(), Some("jwt"));
        assert_eq!(get("x-zaaf-auth-consumer").as_deref(), Some("jwt:alice"));
        assert_eq!(get("x-zaaf-auth-tenant").as_deref(), Some("acme"));
        assert_eq!(get("x-zaaf-auth-scopes").as_deref(), Some("a b"));
        assert_eq!(get("x-zaaf-auth-roles").as_deref(), Some("ops"));
        assert_eq!(get("x-zaaf-auth-credential"), None);
        assert!(names(&r).iter().all(|n| !n.contains('_')));
    }

    #[test]
    fn empty_and_missing_facts_send_no_header() {
        let id = identity(json!({}), "Not A Slug");
        let mut r = request(&[]);
        set_identity_headers(&mut r, &id).unwrap();
        assert_eq!(
            names(&r),
            ["x-zaaf-auth-method", "x-zaaf-auth-tenant"],
            "no consumer, scopes or roles to send"
        );
    }

    #[test]
    fn an_oversize_list_is_dropped_whole_and_counted() {
        let scopes: Vec<String> = (0..60).map(|n| format!("scope-{n:0>30}")).collect();
        let roles: Vec<String> = (0..4).map(|n| format!("role-{n}")).collect();
        let id = identity(json!({"scope": scopes.join(" "), "roles": roles}), "alice");
        assert!(id.scopes.join(" ").len() > MAX_SCOPES_BYTES);
        let mut r = request(&[]);
        assert_eq!(set_identity_headers(&mut r, &id).unwrap(), 1);
        assert!(r.headers.get("x-zaaf-auth-scopes").is_none());
        assert_eq!(
            r.headers
                .get("x-zaaf-auth-roles")
                .unwrap()
                .to_str()
                .unwrap(),
            "role-0 role-1 role-2 role-3"
        );
    }

    #[test]
    fn the_value_at_the_limit_is_kept() {
        // 2048 bytes: 63 scopes of 31 bytes plus separators fit, one more does not.
        let scopes: Vec<String> = (0..2048 / 33).map(|n| format!("{n:0>31}")).collect();
        let id = identity(json!({"scope": scopes.join(" ")}), "alice");
        let joined = id.scopes.join(" ");
        assert!(joined.len() <= MAX_SCOPES_BYTES, "{}", joined.len());
        let mut r = request(&[]);
        assert_eq!(set_identity_headers(&mut r, &id).unwrap(), 0);
        assert!(r.headers.get("x-zaaf-auth-scopes").is_some());
    }
}
