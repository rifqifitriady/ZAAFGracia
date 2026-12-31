//! Cross-reference checks for `authorization` policies (E2b1): what a rule
//! may name, and what the route's authenticators must provide for the rule
//! to be able to match at all. A deny rule that can never match is a control that
//! does nothing, so it is refused at validation time, not discovered later.

use std::collections::{HashMap, HashSet};

use crate::client_auth::ClientCertPolicy;
use crate::error::{Problem, codes};
use crate::model::*;

/// The methods a consumer may be qualified by (`api_key`, `jwt`,
/// `introspection`, `client_cert`).
const CONSUMER_METHODS: [&str; 4] = ["api_key", "jwt", "introspection", "client_cert"];

/// `^[a-z][a-z0-9-]{0,62}$`
pub fn is_slug(value: &str) -> bool {
    let b = value.as_bytes();
    !b.is_empty()
        && b.len() <= 63
        && b[0].is_ascii_lowercase()
        && b[1..]
            .iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
}

/// `^[a-z0-9][a-z0-9-]{0,62}$`: the id inside a qualified consumer. The slug
/// grammar with one widening: the first character may be a digit, so that a
/// lower-case UUID subject has a consumer. Everything else is unchanged
/// (lower case, digits and `-`, at most 63 characters); tenants stay slugs.
pub fn is_consumer_id(value: &str) -> bool {
    let b = value.as_bytes();
    !b.is_empty()
        && b.len() <= 63
        && (b[0].is_ascii_lowercase() || b[0].is_ascii_digit())
        && b[1..]
            .iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
}

/// `<method>:<id>`, for example `jwt:alice` or `jwt:123e4567-e89b-12d3-a456-426614174000`.
pub fn consumer_ok(value: &str) -> bool {
    value
        .split_once(':')
        .is_some_and(|(method, id)| CONSUMER_METHODS.contains(&method) && is_consumer_id(id))
}

fn rules(policy: &AuthorizationPolicy) -> impl Iterator<Item = (&'static str, &AuthorizationRule)> {
    [("require", &policy.require), ("deny", &policy.deny)]
        .into_iter()
        .filter_map(|(side, rule)| rule.as_ref().map(|r| (side, r)))
}

/// Values the grammar of a rule cannot satisfy: a tenant that is not a slug
/// (the identity only ever holds slug tenants) and a consumer without a
/// known method prefix.
pub(crate) fn check_values(
    index: usize,
    policy: &AuthorizationPolicy,
    problems: &mut Vec<Problem>,
) {
    for (side, rule) in rules(policy) {
        let base = format!("/spec/policies/{index}/{side}");
        for (k, tenant) in rule.tenants_any.iter().flatten().enumerate() {
            if !is_slug(tenant) {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{base}/tenants_any/{k}"),
                    "a tenant is a lowercase slug (a-z, 0-9, `-`, at most 63 characters)",
                ));
            }
        }
        for (k, consumer) in rule.consumers_any.iter().flatten().enumerate() {
            if !consumer_ok(consumer) {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{base}/consumers_any/{k}"),
                    "a consumer is `<method>:<id>` (lower-case letters, digits and `-`, at most 63 characters), with method api_key, jwt, introspection or client_cert",
                ));
            }
        }
    }
}

/// What a rule reads from the identity.
#[derive(Default)]
struct Needs<'a> {
    scopes: bool,
    roles: bool,
    tenants: bool,
    claims: Vec<&'a str>,
    /// The methods named by `consumers_any` entries, once each, in order.
    consumer_methods: Vec<&'a str>,
}

fn needs(policy: &AuthorizationPolicy) -> Needs<'_> {
    let mut n = Needs::default();
    for (_, rule) in rules(policy) {
        n.scopes |= rule.scopes_all.is_some() || rule.scopes_any.is_some();
        n.roles |= rule.roles_any.is_some();
        n.tenants |= rule.tenants_any.is_some();
        for claim in rule.claims.iter().flatten() {
            n.claims.push(claim.name.as_str());
        }
        for consumer in rule.consumers_any.iter().flatten() {
            // An entry that is not `<method>:<id>` is `INVALID_VALUE`, reported elsewhere.
            if let Some((method, _)) = consumer.split_once(':')
                && CONSUMER_METHODS.contains(&method)
                && !n.consumer_methods.contains(&method)
            {
                n.consumer_methods.push(method);
            }
        }
    }
    n
}

/// The bearer-type policy of a route (`jwt` or `introspection`): what
/// authenticates a caller by its `Authorization: Bearer` token, and what its
/// identity block can feed a rule.
struct Bearer<'a> {
    id: &'a str,
    issuer: &'a str,
    /// The consumer method this policy produces.
    method: &'static str,
    /// How the policy is named in a message: the route's JWT policy `x`.
    label: &'static str,
    identity: Option<&'a JwtIdentity>,
}

fn bearer_of(policy: &Policy) -> Option<Bearer<'_>> {
    match policy {
        Policy::Jwt(jwt) => Some(Bearer {
            id: &jwt.id,
            issuer: &jwt.issuer,
            method: "jwt",
            label: "JWT",
            identity: jwt.identity.as_ref(),
        }),
        Policy::Introspection(introspection) => Some(Bearer {
            id: &introspection.id,
            issuer: &introspection.issuer,
            method: "introspection",
            label: "introspection",
            identity: introspection.identity.as_ref(),
        }),
        _ => None,
    }
}

/// The identity block of the route's bearer policy provides what a rule
/// reads. The returned strings are the reasons it does not.
fn missing(bearer: &Bearer<'_>, n: &Needs<'_>) -> Vec<String> {
    let mut out = Vec::new();
    let identity = bearer.identity;
    if n.scopes && identity.is_some_and(|i| i.scope_claims.as_ref().is_some_and(Vec::is_empty)) {
        out.push("scopes (its identity.scope_claims is empty)".to_string());
    }
    if n.scopes && identity.is_none() {
        out.push("scopes (it has no identity block)".to_string());
    }
    if n.roles && identity.is_none_or(|i| i.role_claim.is_none()) {
        out.push("roles (it has no identity.role_claim)".to_string());
    }
    if n.tenants && identity.is_none_or(|i| i.tenant_claim.is_none()) {
        out.push("a tenant (it has no identity.tenant_claim)".to_string());
    }
    for name in &n.claims {
        if !identity.is_some_and(|i| i.claims.iter().any(|c| c == name)) {
            out.push(format!("the claim `{name}` (not in identity.claims)"));
        }
    }
    out
}

/// What a `client_cert` policy provides: scopes, roles and a tenant from the
/// mapping rows, and no claims (a certificate retains none). A policy that
/// names a key set has no rows in the document: the consumers' scopes, roles
/// and tenant live in the control plane, so only claims are known to be
/// missing, as for an API key.
fn missing_for_cert(cert: &ClientCertPolicy, n: &Needs<'_>) -> Vec<String> {
    if cert.credential_set.is_some() {
        return if n.claims.is_empty() {
            Vec::new()
        } else {
            vec!["claims (a client certificate retains none)".to_string()]
        };
    }
    let mut out = Vec::new();
    if n.scopes && cert.mappings.iter().flatten().all(|m| m.scopes.is_empty()) {
        out.push("scopes (no mapping row has any)".to_string());
    }
    if n.roles && cert.mappings.iter().flatten().all(|m| m.roles.is_empty()) {
        out.push("roles (no mapping row has any)".to_string());
    }
    if n.tenants && cert.mappings.iter().flatten().all(|m| m.tenant.is_none()) {
        out.push("a tenant (no mapping row has one)".to_string());
    }
    for name in &n.claims {
        out.push(format!(
            "the claim `{name}` (a client certificate retains no claims)"
        ));
    }
    out
}

/// What an `api_key` policy provides: scopes, roles and a tenant come from
/// the consumer record of the key set, which the document does not hold, so
/// only claims are known to be missing (an API key identity carries none).
fn missing_for_key(n: &Needs<'_>) -> Vec<String> {
    if n.claims.is_empty() {
        Vec::new()
    } else {
        vec!["claims (an API key identity carries none)".to_string()]
    }
}

/// Per route: an `authorization` policy needs an authenticator on the route
/// (a JWT, introspection, api_key or client_cert policy) and one of them must
/// provide what the policy reads. The bearer policies (`jwt` or
/// `introspection`) of every route that binds one authorization policy share
/// one issuer, because a consumer (`jwt:<sub>`) and a tenant only mean
/// something within one issuer.
pub(crate) fn check_bindings(
    spec: &Spec,
    known: &HashMap<&str, usize>,
    problems: &mut Vec<Problem>,
) {
    // authorization policy index -> issuer of the first route that bound it.
    let mut issuer_of: HashMap<usize, &str> = HashMap::new();
    for (i, route) in spec.routes.iter().enumerate() {
        let mut seen = HashSet::new();
        let bound: Vec<(usize, &Policy)> = route
            .policy_ids
            .iter()
            .enumerate()
            .filter_map(|(j, id)| {
                let &p = known.get(id.as_str())?;
                seen.insert(p).then(|| (j, &spec.policies[p]))
            })
            .collect();
        let bearer = bound.iter().find_map(|(_, p)| bearer_of(p));
        let api_key = bound.iter().find_map(|(_, p)| match p {
            Policy::ApiKey(key) => Some(key),
            _ => None,
        });
        let cert = bound.iter().find_map(|(_, p)| match p {
            Policy::ClientCert(cert) => Some(cert),
            _ => None,
        });
        let has_authorization = bound
            .iter()
            .any(|(_, p)| matches!(p, Policy::Authorization(_)));
        // A new authenticator is never silently "any holder of a key": the
        // route binds an authorization policy, or the policy says so. (The
        // same rule for `client_cert` is checked with its other bindings.)
        if !has_authorization {
            for (_, policy) in &bound {
                if let Policy::ApiKey(key) = policy
                    && key.allow_any_authenticated != Some(true)
                {
                    problems.push(Problem::new(
                        codes::MISSING_DEPENDENCY,
                        format!("/spec/routes/{i}/policy_ids"),
                        format!(
                            "the api_key policy `{}` needs an authorization policy on the route, or allow_any_authenticated: true",
                            key.id
                        ),
                    ));
                }
            }
        }
        for (j, policy) in &bound {
            let Policy::Authorization(authorization) = policy else {
                continue;
            };
            let at = format!("/spec/routes/{i}/policy_ids/{j}");
            if bearer.is_none() && api_key.is_none() && cert.is_none() {
                problems.push(Problem::new(
                    codes::MISSING_DEPENDENCY,
                    at,
                    "an authorization policy needs a JWT, introspection, api_key or client_cert policy on the same route",
                ));
                continue;
            }
            let n = needs(authorization);
            // A rule can match when at least one authenticator of the route
            // provides what it reads; it can never match when none does.
            let mut per_authenticator = Vec::new();
            if let Some(bearer) = &bearer {
                per_authenticator.push((
                    format!("the route's {} policy `{}`", bearer.label, bearer.id),
                    missing(bearer, &n),
                ));
            }
            if let Some(key) = api_key {
                per_authenticator.push((
                    format!("the route's api_key policy `{}`", key.id),
                    missing_for_key(&n),
                ));
            }
            if let Some(cert) = cert {
                per_authenticator.push((
                    format!("the route's client_cert policy `{}`", cert.id),
                    missing_for_cert(cert, &n),
                ));
            }
            if per_authenticator
                .iter()
                .all(|(_, reasons)| !reasons.is_empty())
            {
                let detail: Vec<String> = per_authenticator
                    .iter()
                    .map(|(who, reasons)| {
                        format!("{}, which {who} does not provide", reasons.join(", "))
                    })
                    .collect();
                problems.push(Problem::new(
                    codes::MISSING_DEPENDENCY,
                    at.clone(),
                    format!("the rule can never match: it reads {}", detail.join("; ")),
                ));
            }
            // Each consumer method a rule names must be one the route
            // authenticates, so a rule written for one method cannot match
            // another.
            let verified: Vec<&str> = [
                bearer.as_ref().map(|b| b.method),
                api_key.map(|_| "api_key"),
                cert.map(|_| "client_cert"),
            ]
            .into_iter()
            .flatten()
            .collect();
            for method in &n.consumer_methods {
                if !verified.contains(method) {
                    problems.push(Problem::new(
                        codes::MISSING_DEPENDENCY,
                        at.clone(),
                        format!(
                            "the rule can never match: it reads consumers of method `{method}`, which the route does not authenticate (it authenticates {})",
                            verified.join(", ")
                        ),
                    ));
                }
            }
            let Some(bearer) = &bearer else { continue };
            let index = known[authorization.id.as_str()];
            match issuer_of.get(&index) {
                None => {
                    issuer_of.insert(index, bearer.issuer);
                }
                Some(first) if *first != bearer.issuer => problems.push(Problem::new(
                    codes::CONFLICTING_POLICIES,
                    at,
                    "an authorization policy is bound only on routes whose JWT and introspection policies share one issuer",
                )),
                Some(_) => {}
            }
        }
    }
}
