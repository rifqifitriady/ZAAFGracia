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
/// identity was taken from the token, on the finished upstream request (see
/// `finish_upstream_request`). Other credential headers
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

/// The last step on the upstream request, after the route's filters and the
/// plugins' header changes (`shape`) were applied: strip the reserved family
/// again so nothing they added survives, remove the caller's credential when
/// the policy says so, then set the identity headers from the validated
/// identity. `remove_authorization` is the verdict of the policy step: a
/// verified JWT policy says `forward_credential: false`, whichever identity
/// the request ended up with (`Evaluation::drop_authorization`). Returns how
/// many identity header values were dropped for size.
pub(crate) fn finish_upstream_request(
    request: &mut RequestHeader,
    identity: Option<&Identity>,
    remove_authorization: bool,
    shape: impl FnOnce(&mut RequestHeader) -> Result<()>,
) -> Result<u8> {
    shape(request)?;
    strip_reserved(request);
    if remove_authorization || identity.is_some_and(|identity| !identity.forward_credential) {
        remove_credential(request);
    }
    match identity.filter(|identity| identity.forward) {
        Some(identity) => set_identity_headers(request, identity),
        None => Ok(0),
    }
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

    /// `count` distinct values of visible ASCII whose space-joined length is exactly `total`.
    fn values_joined_to(total: usize, count: usize) -> Vec<String> {
        let chars = total - (count - 1);
        let base = chars / count;
        let extra = chars % count;
        (0..count)
            .map(|n| {
                let width = base + usize::from(n < extra);
                format!("{n:x>width$}")
            })
            .collect()
    }

    #[test]
    fn the_value_at_the_limit_is_kept_and_one_byte_more_is_dropped() {
        let scopes = values_joined_to(MAX_SCOPES_BYTES, 32);
        assert_eq!(scopes.join(" ").len(), MAX_SCOPES_BYTES);
        let id = identity(json!({"scope": scopes.join(" ")}), "alice");
        // The identity sorts its values; the joined length does not change.
        assert_eq!(id.scopes.join(" ").len(), MAX_SCOPES_BYTES);
        let mut r = request(&[]);
        assert_eq!(set_identity_headers(&mut r, &id).unwrap(), 0);
        assert!(r.headers.get("x-zaaf-auth-scopes").is_some());

        let over = values_joined_to(MAX_SCOPES_BYTES + 1, 32);
        let id = identity(json!({"scope": over.join(" ")}), "alice");
        let mut r = request(&[]);
        assert_eq!(set_identity_headers(&mut r, &id).unwrap(), 1);
        assert!(r.headers.get("x-zaaf-auth-scopes").is_none());
    }

    #[test]
    fn an_oversize_role_list_is_dropped_whole_and_the_other_headers_stay() {
        let at_limit = values_joined_to(MAX_ROLES_BYTES, 8);
        assert_eq!(at_limit.join(" ").len(), MAX_ROLES_BYTES);
        let id = identity(json!({"scope": "a", "roles": at_limit}), "alice");
        let mut r = request(&[]);
        assert_eq!(set_identity_headers(&mut r, &id).unwrap(), 0);
        assert!(r.headers.get("x-zaaf-auth-roles").is_some());

        let over = values_joined_to(MAX_ROLES_BYTES + 1, 8);
        let id = identity(json!({"scope": "a", "roles": over}), "alice");
        let mut r = request(&[]);
        assert_eq!(set_identity_headers(&mut r, &id).unwrap(), 1);
        assert!(r.headers.get("x-zaaf-auth-roles").is_none());
        assert_eq!(
            r.headers
                .get("x-zaaf-auth-scopes")
                .unwrap()
                .to_str()
                .unwrap(),
            "a"
        );
    }

    #[test]
    fn nothing_the_shaping_adds_survives_and_the_identity_headers_come_last() {
        let id = identity(
            json!({"scope": "a", "roles": ["ops"], "tid": "acme"}),
            "alice",
        );
        let mut r = request(&[
            ("host", "a"),
            ("authorization", "Bearer placeholder"),
            ("x_zaaf_auth_consumer", "jwt:client-sent"),
        ]);
        let dropped = finish_upstream_request(&mut r, Some(&id), false, |request| {
            // What a filter or a plugin could have added, in spellings a client could use.
            request.append_header("X_ZAAF_AUTH_ROLES", "admin")?;
            request.append_header("x-zaaf-auth-tenant", "other")?;
            request.append_header("X-Zaaf_Auth", "1")?;
            request.append_header("x-request-id", "r-1")?;
            Ok(())
        })
        .unwrap();
        assert_eq!(dropped, 0);
        let get = |n: &str| r.headers.get(n).map(|v| v.to_str().unwrap().to_string());
        assert_eq!(get("x-zaaf-auth-roles").as_deref(), Some("ops"));
        assert_eq!(get("x-zaaf-auth-tenant").as_deref(), Some("acme"));
        assert_eq!(get("x-zaaf-auth-consumer").as_deref(), Some("jwt:alice"));
        assert_eq!(
            names(&r),
            [
                "authorization",
                "host",
                "x-request-id",
                "x-zaaf-auth-consumer",
                "x-zaaf-auth-method",
                "x-zaaf-auth-roles",
                "x-zaaf-auth-scopes",
                "x-zaaf-auth-tenant",
            ]
        );
    }

    #[test]
    fn without_forwarding_the_family_is_still_stripped_after_the_shaping() {
        let mut id = identity(json!({}), "alice");
        id.forward = false;
        let mut r = request(&[("host", "a")]);
        finish_upstream_request(&mut r, Some(&id), false, |request| {
            request
                .append_header("x_zaaf_auth_consumer", "jwt:root")
                .map(|_| ())
        })
        .unwrap();
        assert_eq!(names(&r), ["host"]);
        // No identity at all (a route without a JWT policy): same.
        let mut r = request(&[("host", "a")]);
        finish_upstream_request(&mut r, None, false, |request| {
            request
                .append_header("X-Zaaf-Auth-Method", "jwt")
                .map(|_| ())
        })
        .unwrap();
        assert_eq!(names(&r), ["host"]);
    }

    #[test]
    fn the_credential_is_removed_after_the_shaping_when_the_policy_says_so() {
        let mut id = identity(json!({}), "alice");
        id.forward = false;
        id.forward_credential = false;
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        finish_upstream_request(&mut r, Some(&id), false, |request| {
            request
                .append_header("Authorization", "Bearer added")
                .map(|_| ())
        })
        .unwrap();
        assert_eq!(names(&r), ["host"]);
        // The default keeps it.
        id.forward_credential = true;
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        finish_upstream_request(&mut r, Some(&id), false, |_| Ok(())).unwrap();
        assert_eq!(names(&r), ["authorization", "host"]);
    }

    #[test]
    fn a_verified_token_policy_that_does_not_forward_removes_the_credential_of_any_identity() {
        // The identity is a certificate's (forwarding its credential), the
        // policy step saw a verified token whose policy does not forward.
        let mut id = identity(json!({}), "alice");
        id.forward = false;
        id.forward_credential = true;
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        finish_upstream_request(&mut r, Some(&id), true, |_| Ok(())).unwrap();
        assert_eq!(names(&r), ["host"]);
    }
}
