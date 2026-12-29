//! Cross-reference checks for `authorization` policies (E2b1): what a rule
//! may name, and what the route's JWT policy must provide for the rule to be
//! able to match at all. A deny rule that can never match is a control that
//! does nothing, so it is refused at validation time, not discovered later.

use std::collections::{HashMap, HashSet};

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

/// The consumer methods a route can authenticate: `jwt` when the route binds a
/// JWT policy, `api_key` when it binds an api_key policy, so a consumer of any
/// other method is never the caller.
fn produced_methods(jwt: bool, api_key: bool) -> Vec<&'static str> {
    let mut methods = Vec::new();
    if jwt {
        methods.push("jwt");
    }
    if api_key {
        methods.push("api_key");
    }
    methods
}

/// The `consumers_any` methods of a rule that the route never produces.
fn dead_methods(n: &Needs<'_>, produced: &[&str]) -> Vec<String> {
    let allowed = produced
        .iter()
        .map(|m| format!("`{m}`"))
        .collect::<Vec<_>>()
        .join(" or ");
    n.consumer_methods
        .iter()
        .filter(|method| !produced.contains(method))
        .map(|method| {
            format!(
                "consumers of method `{method}` (the route authenticates only {allowed} consumers)"
            )
        })
        .collect()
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

/// The identity block of a JWT policy provides what a rule reads. The
/// returned strings are the reasons it does not.
fn missing(jwt: &JwtPolicy, n: &Needs<'_>) -> Vec<String> {
    let mut out = Vec::new();
    let identity = jwt.identity.as_ref();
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

/// Per route: an `authorization` policy needs the route's JWT policy to
/// authenticate the caller and to read what the policy names. The JWT
/// policies of every route that binds one authorization policy share one
/// issuer, because a consumer (`jwt:<sub>`) and a tenant only mean something
/// within one issuer.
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
        let jwt = bound.iter().find_map(|(_, p)| match p {
            Policy::Jwt(jwt) => Some(jwt),
            _ => None,
        });
        let api_key = bound.iter().any(|(_, p)| matches!(p, Policy::ApiKey(_)));
        let has_authorization = bound
            .iter()
            .any(|(_, p)| matches!(p, Policy::Authorization(_)));
        // A new authenticator is never silently "any holder of a key": the
        // route binds an authorization policy, or the policy says so.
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
            if jwt.is_none() && !api_key {
                problems.push(Problem::new(
                    codes::MISSING_DEPENDENCY,
                    at,
                    "an authorization policy needs a JWT or api_key policy on the same route",
                ));
                continue;
            }
            let wanted = needs(authorization);
            let mut reasons = match jwt {
                Some(jwt) if !api_key => missing(jwt, &wanted),
                // Scopes, roles and tenants come from the consumer of a key
                // as well, so only the claims still depend on the JWT policy.
                Some(jwt) => missing(
                    jwt,
                    &Needs {
                        claims: wanted.claims.clone(),
                        ..Needs::default()
                    },
                ),
                None if !wanted.claims.is_empty() => {
                    vec!["claims (an API key identity carries none)".to_string()]
                }
                None => Vec::new(),
            };
            reasons.extend(dead_methods(
                &wanted,
                &produced_methods(jwt.is_some(), api_key),
            ));
            if !reasons.is_empty() {
                let who = match jwt {
                    Some(jwt) if !api_key => format!("the route's JWT policy `{}`", jwt.id),
                    Some(jwt) => format!("the route's JWT policy `{}` and api_key policy", jwt.id),
                    None => "the route's api_key policy".to_string(),
                };
                problems.push(Problem::new(
                    codes::MISSING_DEPENDENCY,
                    at.clone(),
                    format!(
                        "the rule can never match: it reads {}, which {who} does not provide",
                        reasons.join(", "),
                    ),
                ));
            }
            let Some(jwt) = jwt else { continue };
            let index = known[authorization.id.as_str()];
            match issuer_of.get(&index) {
                None => {
                    issuer_of.insert(index, jwt.issuer.as_str());
                }
                Some(first) if *first != jwt.issuer => problems.push(Problem::new(
                    codes::CONFLICTING_POLICIES,
                    at,
                    "an authorization policy is bound only on routes whose JWT policies share one issuer",
                )),
                Some(_) => {}
            }
        }
    }
}
