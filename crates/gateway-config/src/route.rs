use crate::compile::{CompiledConfig, CompiledMatch, CompiledRoute, PathRule};
use crate::request::RequestMeta;

/// Selects the route for a request. Pure: no I/O, no policy evaluation.
///
/// Candidates are tried in the precedence order computed by
/// `compile_config`; the first route whose listener, hostname and one match
/// rule all accept the request wins.
pub fn select_route<'a>(
    config: &'a CompiledConfig,
    request: &RequestMeta,
) -> Option<&'a CompiledRoute> {
    select_route_match(config, request).map(|(route, _)| route)
}

/// Like `select_route`, and also returns the index in `route.matches` of the
/// match that selected the request. Route filters need it: a prefix rewrite
/// replaces the prefix of that match.
pub fn select_route_match<'a>(
    config: &'a CompiledConfig,
    request: &RequestMeta,
) -> Option<(&'a CompiledRoute, usize)> {
    config.order.iter().find_map(|&(r, m)| {
        let route = &config.routes[r];
        let listener_ok = request
            .listener_id()
            .is_none_or(|id| id == route.listener_id);
        let host_ok = route.hostnames.iter().any(|h| h == request.host());
        (listener_ok && host_ok && matches(&route.matches[m], request)).then_some((route, m))
    })
}

fn matches(rule: &CompiledMatch, request: &RequestMeta) -> bool {
    path_matches(&rule.path, request.path())
        && rule.methods.iter().any(|m| m.as_str() == request.method())
        && rule.headers.iter().all(|(name, value)| {
            request
                .headers()
                .iter()
                .any(|(n, v)| n == name && v == value)
        })
        && rule.query.iter().all(|(name, value)| {
            request.query().is_some_and(|query| {
                query.split('&').any(|pair| {
                    let (n, v) = pair.split_once('=').unwrap_or((pair, ""));
                    n == name && v == value
                })
            })
        })
}

fn path_matches(rule: &PathRule, path: &str) -> bool {
    match rule {
        PathRule::Exact(exact) => path == exact,
        PathRule::Prefix(prefix) if prefix == "/" => true,
        PathRule::Prefix(prefix) => {
            path == prefix
                || (path.starts_with(prefix.as_str()) && path.as_bytes()[prefix.len()] == b'/')
        }
    }
}
