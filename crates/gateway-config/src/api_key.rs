//! Checks of `api_key` policies and `credential_sets` that need the whole
//! document: the key header, the key set a policy names, and the
//! request-header filters that would touch a bound key header.

use std::collections::{HashMap, HashSet};

use crate::error::{Problem, codes};
use crate::model::*;
use crate::protected::is_protected_request_header;
use crate::structure::header_name_ok;

/// A header an `api_key` policy may read: a lower-case HTTP token without
/// `_` (an upstream that folds `_` to `-` would read two names as one), and
/// not one the gateway owns (`authorization`, the reserved `x-zaaf-auth`
/// prefix in every spelling, framing and forwarding headers).
pub fn key_header_problem(name: &str) -> Option<&'static str> {
    if !header_name_ok(name) {
        Some("must be a lowercase HTTP header name")
    } else if name.contains('_') {
        Some("must not contain `_`: upstreams that fold `_` to `-` would read two names as one")
    } else if is_protected_request_header(name) {
        Some("is managed by the gateway and cannot carry a key")
    } else {
        None
    }
}

/// The normalised form compared against client-sent names: ASCII lower case
/// with `_` read as `-`.
pub fn normalised(name: &str) -> String {
    name.to_ascii_lowercase().replace('_', "-")
}

pub(crate) fn check_policies(spec: &Spec, problems: &mut Vec<Problem>) {
    let mut seen = HashSet::new();
    for (i, set) in spec.credential_sets.iter().enumerate() {
        if !seen.insert(set.id.as_str()) {
            problems.push(Problem::new(
                codes::DUPLICATE_ID,
                format!("/spec/credential_sets/{i}/id"),
                "id is already used by another credential set",
            ));
        }
    }
    let sets: HashMap<&str, &CredentialSetDecl> = spec
        .credential_sets
        .iter()
        .map(|s| (s.id.as_str(), s))
        .collect();
    for (i, policy) in spec.policies.iter().enumerate() {
        let (set, kind) = match policy {
            Policy::ApiKey(key) => {
                if let Some(header) = &key.header
                    && let Some(why) = key_header_problem(header)
                {
                    problems.push(Problem::new(
                        codes::INVALID_VALUE,
                        format!("/spec/policies/{i}/header"),
                        why,
                    ));
                }
                (key.credential_set.as_str(), CredentialSetKind::ApiKey)
            }
            Policy::ClientCert(cert) => match &cert.credential_set {
                Some(set) => (set.as_str(), CredentialSetKind::ClientCert),
                None => continue,
            },
            _ => continue,
        };
        match sets.get(set) {
            None => problems.push(Problem::new(
                codes::UNKNOWN_REFERENCE,
                format!("/spec/policies/{i}/credential_set"),
                "refers to a credential set that spec.credential_sets does not declare",
            )),
            Some(declared) if declared.kind != kind => problems.push(Problem::new(
                codes::UNKNOWN_REFERENCE,
                format!("/spec/policies/{i}/credential_set"),
                match kind {
                    CredentialSetKind::ApiKey => {
                        "refers to a credential set whose kind is not api_key"
                    }
                    CredentialSetKind::ClientCert => {
                        "refers to a credential set whose kind is not client_cert"
                    }
                },
            )),
            Some(_) => {}
        }
    }
}

/// A `request_header_modifier` may not name a header a bound `api_key` policy
/// reads: the gateway owns it on that route. A Python plugin bound to the
/// route may not list it in `input_headers` either, so the key never leaves
/// the gateway through a plugin call.
pub(crate) fn check_route_filters(
    spec: &Spec,
    known: &HashMap<&str, usize>,
    problems: &mut Vec<Problem>,
) {
    for (i, route) in spec.routes.iter().enumerate() {
        let bound: HashSet<String> = route
            .policy_ids
            .iter()
            .filter_map(|id| match &spec.policies[*known.get(id.as_str())?] {
                Policy::ApiKey(key) => Some(normalised(key.header_name())),
                _ => None,
            })
            .collect();
        if bound.is_empty() {
            continue;
        }
        for plugin_id in &route.plugin_ids {
            let Some((at, Plugin::Python(plugin))) = spec
                .plugins
                .iter()
                .enumerate()
                .find(|(_, p)| plugin_name(p) == plugin_id)
            else {
                continue;
            };
            for (j, name) in plugin.input_headers.iter().enumerate() {
                if bound.contains(&normalised(name)) {
                    problems.push(Problem::new(
                        codes::INVALID_VALUE,
                        format!("/spec/plugins/{at}/input_headers/{j}"),
                        "is managed by the gateway and cannot be sent to a plugin",
                    ));
                }
            }
        }
        for (k, filter) in route.filters.iter().enumerate() {
            let RouteFilter::RequestHeaderModifier(m) = filter else {
                continue;
            };
            let named = m
                .set
                .iter()
                .enumerate()
                .map(|(j, e)| (format!("set/{j}/name"), e.name.as_str()))
                .chain(
                    m.add
                        .iter()
                        .enumerate()
                        .map(|(j, e)| (format!("add/{j}/name"), e.name.as_str())),
                )
                .chain(
                    m.remove
                        .iter()
                        .enumerate()
                        .map(|(j, n)| (format!("remove/{j}"), n.as_str())),
                );
            for (at, name) in named {
                if bound.contains(&normalised(name)) {
                    problems.push(Problem::new(
                        codes::INVALID_VALUE,
                        format!("/spec/routes/{i}/filters/{k}/{at}"),
                        "is managed by the gateway and cannot be modified",
                    ));
                }
            }
        }
    }
}

fn plugin_name(plugin: &Plugin) -> &str {
    match plugin {
        Plugin::Lua(p) => &p.id,
        Plugin::Python(p) => &p.id,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn key_headers() {
        assert_eq!(key_header_problem("x-api-key"), None);
        assert_eq!(key_header_problem("x-partner-key"), None);
        assert!(key_header_problem("X-Api-Key").is_some(), "lower case only");
        assert!(key_header_problem("x_api_key").is_some(), "underscore");
        assert!(key_header_problem("authorization").is_some());
        assert!(key_header_problem("cookie").is_some());
        assert!(key_header_problem("x-zaaf-auth-consumer").is_some());
        assert!(key_header_problem("x-forwarded-for").is_some());
        assert!(key_header_problem("").is_some());
    }

    #[test]
    fn names_compare_after_normalisation() {
        assert_eq!(normalised("X_Api_Key"), "x-api-key");
    }
}
