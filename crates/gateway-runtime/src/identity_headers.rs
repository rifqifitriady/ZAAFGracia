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

/// What the upstream request must lose or get back besides the identity
/// headers. The credential of each method is its own business: a verified
/// JWT policy with `forward_credential: false` removes `Authorization`, an
/// API key policy owns its key header, and neither touches the other's.
#[derive(Default, Clone, Copy)]
pub(crate) struct CredentialPlan<'a> {
    /// A verified JWT policy says `forward_credential: false`
    /// (`Evaluation::drop_authorization`). An API key identity never sets it.
    pub remove_authorization: bool,
    /// The key headers the route's `api_key` policies read, lower case. Every
    /// spelling of them is removed from the shaped request, whoever added it.
    pub key_names: &'a [String],
    /// The key headers the policy forwards (`forward_credential: true`): the
    /// exact name and the values the client sent, put back last.
    pub forwarded_keys: &'a [(String, Vec<Vec<u8>>)],
}

/// The forwarded values are live credentials: the printed form carries the
/// header names and counts, never a value.
impl std::fmt::Debug for CredentialPlan<'_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("CredentialPlan")
            .field("remove_authorization", &self.remove_authorization)
            .field("key_names", &self.key_names)
            .field(
                "forwarded_keys",
                &self
                    .forwarded_keys
                    .iter()
                    .map(|(n, v)| (n, v.len()))
                    .collect::<Vec<_>>(),
            )
            .finish()
    }
}

/// Takes the API key header `name` (lower case) out of the request: every
/// spelling of it (case, and `_` read as `-`) is removed, so no variant
/// reaches a plugin or an upstream. Returns the values of the exact name, in
/// order, for a policy that forwards the credential.
pub(crate) fn take_key_header(request: &mut RequestHeader, name: &str) -> Vec<Vec<u8>> {
    let wanted = gateway_config::normalised_header(name);
    let matching: Vec<_> = request
        .headers
        .keys()
        .filter(|n| gateway_config::normalised_header(n.as_str()) == wanted)
        .cloned()
        .collect();
    let mut values = Vec::new();
    for header in &matching {
        if header.as_str() == name {
            values.extend(
                request
                    .headers
                    .get_all(header)
                    .iter()
                    .map(|v| v.as_bytes().to_vec()),
            );
        }
        request.remove_header(header);
    }
    values
}

/// Removes the key headers in `names` in every spelling.
fn remove_key_headers(request: &mut RequestHeader, names: &[String]) {
    for name in names {
        let wanted = gateway_config::normalised_header(name);
        let matching: Vec<_> = request
            .headers
            .keys()
            .filter(|n| gateway_config::normalised_header(n.as_str()) == wanted)
            .cloned()
            .collect();
        for header in &matching {
            request.remove_header(header);
        }
    }
}

/// The last step on the upstream request, after the route's filters and the
/// plugins' header changes (`shape`) were applied: strip the reserved family
/// again so nothing they added survives; remove every spelling of the bound
/// key headers and put the forwarded ones back; remove `Authorization` when
/// a verified JWT policy says so (`credentials`, which are the credentials'
/// own business and not the identity's: the identity may be an API key's);
/// then set the identity headers from the validated identity. Returns how
/// many identity header values were dropped for size.
pub(crate) fn finish_upstream_request(
    request: &mut RequestHeader,
    identity: Option<&Identity>,
    credentials: &CredentialPlan<'_>,
    shape: impl FnOnce(&mut RequestHeader) -> Result<()>,
) -> Result<u8> {
    shape(request)?;
    strip_reserved(request);
    remove_key_headers(request, credentials.key_names);
    for (name, values) in credentials.forwarded_keys {
        for value in values {
            request.append_header(name.clone(), value.as_slice())?;
        }
    }
    if credentials.remove_authorization {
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
        let dropped =
            finish_upstream_request(&mut r, Some(&id), &CredentialPlan::default(), |request| {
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
        finish_upstream_request(&mut r, Some(&id), &CredentialPlan::default(), |request| {
            request
                .append_header("x_zaaf_auth_consumer", "jwt:root")
                .map(|_| ())
        })
        .unwrap();
        assert_eq!(names(&r), ["host"]);
        // No identity at all (a route without a JWT policy): same.
        let mut r = request(&[("host", "a")]);
        finish_upstream_request(&mut r, None, &CredentialPlan::default(), |request| {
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
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        let drop = CredentialPlan {
            remove_authorization: true,
            ..CredentialPlan::default()
        };
        finish_upstream_request(&mut r, Some(&id), &drop, |request| {
            request
                .append_header("Authorization", "Bearer added")
                .map(|_| ())
        })
        .unwrap();
        assert_eq!(names(&r), ["host"]);
        // The default keeps it.
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        finish_upstream_request(&mut r, Some(&id), &CredentialPlan::default(), |_| Ok(())).unwrap();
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
        let drop = CredentialPlan {
            remove_authorization: true,
            ..CredentialPlan::default()
        };
        finish_upstream_request(&mut r, Some(&id), &drop, |_| Ok(())).unwrap();
        assert_eq!(names(&r), ["host"]);
    }
}

#[cfg(test)]
mod credential_tests {
    use super::*;
    use gateway_config::JwtIdentity;
    use gateway_policy::IdentityRules;
    use serde_json::{Map, json};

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

    fn values(request: &RequestHeader, name: &str) -> Vec<String> {
        request
            .headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap().to_string())
            .collect()
    }

    fn identity(method: &str, forward: bool) -> Identity {
        let rules: JwtIdentity = serde_json::from_value(json!({"forward": forward})).unwrap();
        let claims: Map<String, serde_json::Value> = Map::new();
        let mut identity = IdentityRules::from_config(&rules)
            .extract("policy", "alice".to_string(), &claims)
            .expect("identity");
        identity.method = match method {
            "api_key" => gateway_policy::AuthMethod::ApiKey,
            _ => gateway_policy::AuthMethod::Jwt,
        };
        identity
    }

    #[test]
    fn every_spelling_is_removed_and_the_exact_name_is_returned() {
        let mut r = request(&[
            ("x-api-key", "one"),
            ("X-API-Key", "two"),
            ("x_api_key", "underscore"),
            ("x-other", "kept"),
        ]);
        let values = take_key_header(&mut r, "x-api-key");
        assert_eq!(values, vec![b"one".to_vec(), b"two".to_vec()]);
        assert_eq!(names(&r), ["x-other"]);
    }

    #[test]
    fn a_plan_never_prints_a_key() {
        let forwarded = vec![("x-api-key".to_string(), vec![b"synthetic-secret".to_vec()])];
        let plan = CredentialPlan {
            forwarded_keys: &forwarded,
            ..CredentialPlan::default()
        };
        let printed = format!("{plan:?}");
        assert!(!printed.contains("synthetic-secret"), "{printed}");
        assert!(printed.contains("x-api-key"), "{printed}");
    }

    #[test]
    fn a_request_without_the_header_is_untouched() {
        let mut r = request(&[("accept", "*/*")]);
        assert!(take_key_header(&mut r, "x-api-key").is_empty());
        assert!(r.headers.contains_key("accept"));
    }

    #[test]
    fn a_forwarded_key_is_put_back_after_the_shaping_and_nothing_else_survives() {
        // The request as the upstream hop sees it: the key was taken out
        // before the plugins ran, so only the plugin or a filter can have
        // added a spelling of it.
        let mut r = request(&[("host", "a")]);
        let forwarded = vec![("x-api-key".to_string(), vec![b"the-key".to_vec()])];
        let names_bound = vec!["x-api-key".to_string()];
        let plan = CredentialPlan {
            remove_authorization: false,
            key_names: &names_bound,
            forwarded_keys: &forwarded,
        };
        finish_upstream_request(&mut r, None, &plan, |request| {
            request.append_header("X_API_KEY", "added-by-a-plugin")?;
            request.append_header("x-api-key", "also-added")?;
            Ok(())
        })
        .unwrap();
        assert_eq!(values(&r, "x-api-key"), ["the-key"]);
        assert_eq!(names(&r), ["host", "x-api-key"]);
    }

    #[test]
    fn a_second_pass_over_the_same_request_does_not_repeat_the_forwarded_key() {
        // A retry builds a fresh upstream request, but even if the same one
        // went through the step twice, the key would stay a single line.
        let mut r = request(&[("host", "a")]);
        let forwarded = vec![("x-api-key".to_string(), vec![b"the-key".to_vec()])];
        let names_bound = vec!["x-api-key".to_string()];
        let plan = CredentialPlan {
            remove_authorization: false,
            key_names: &names_bound,
            forwarded_keys: &forwarded,
        };
        for _ in 0..3 {
            finish_upstream_request(&mut r, None, &plan, |_| Ok(())).unwrap();
        }
        assert_eq!(values(&r, "x-api-key"), ["the-key"]);
    }

    #[test]
    fn an_unforwarded_key_is_gone_whatever_the_shaping_added() {
        let mut r = request(&[("host", "a")]);
        let names_bound = vec!["x-api-key".to_string()];
        let plan = CredentialPlan {
            key_names: &names_bound,
            ..CredentialPlan::default()
        };
        finish_upstream_request(&mut r, None, &plan, |request| {
            request.append_header("X_Api_Key", "added-by-a-plugin")?;
            Ok(())
        })
        .unwrap();
        assert_eq!(names(&r), ["host"]);
    }

    #[test]
    fn the_bearer_credential_follows_its_own_policy_and_a_key_never_removes_it() {
        // A JWT policy with `forward_credential: false` verified the token.
        let jwt = identity("jwt", false);
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        let plan = CredentialPlan {
            remove_authorization: true,
            ..CredentialPlan::default()
        };
        finish_upstream_request(&mut r, Some(&jwt), &plan, |request| {
            request
                .append_header("Authorization", "Bearer added")
                .map(|_| ())
        })
        .unwrap();
        assert_eq!(names(&r), ["host"]);

        // The identity is an API key's: Authorization is none of its business,
        // and the other credential headers stay as well.
        let key = identity("api_key", false);
        let mut r = request(&[
            ("host", "a"),
            ("authorization", "Basic placeholder"),
            ("cookie", "kept"),
        ]);
        finish_upstream_request(&mut r, Some(&key), &CredentialPlan::default(), |_| Ok(()))
            .unwrap();
        assert_eq!(names(&r), ["authorization", "cookie", "host"]);
    }

    #[test]
    fn a_route_with_both_methods_removes_the_token_and_never_forwards_the_key() {
        // Key first in the policy order, so the identity is the key's; the
        // token was verified too and its policy says to drop it.
        let key = identity("api_key", false);
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        let names_bound = vec!["x-api-key".to_string()];
        let plan = CredentialPlan {
            remove_authorization: true,
            key_names: &names_bound,
            forwarded_keys: &[],
        };
        finish_upstream_request(&mut r, Some(&key), &plan, |_| Ok(())).unwrap();
        assert_eq!(names(&r), ["host"]);

        // The token is forwarded and the key is too: both reach the upstream.
        let forwarded = vec![("x-api-key".to_string(), vec![b"the-key".to_vec()])];
        let mut r = request(&[("host", "a"), ("authorization", "Bearer placeholder")]);
        let plan = CredentialPlan {
            remove_authorization: false,
            key_names: &names_bound,
            forwarded_keys: &forwarded,
        };
        finish_upstream_request(&mut r, Some(&key), &plan, |_| Ok(())).unwrap();
        assert_eq!(names(&r), ["authorization", "host", "x-api-key"]);
    }
}
