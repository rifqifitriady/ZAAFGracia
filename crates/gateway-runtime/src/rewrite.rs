//! Route filters (E1 spec §5.5 to §5.6 and §7). On the request path the
//! request as the upstream will see it is computed once, in
//! `request_filter`, from the original request, and applied in
//! `upstream_request_filter`; the downstream request is never changed, so
//! the access log, stream detection and the ADR-019 retry (which rebuilds
//! the upstream request per try) all see the original. On the response
//! path, `apply_response` runs in `upstream_response_filter` on the
//! upstream's final head only.

use gateway_config::{CompiledRoute, Effective, Operations};
use pingora::http::{RequestHeader, ResponseHeader};
use pingora::{Error, ErrorType, Result};

/// The path, query and host the upstream is sent. Only built for a route
/// whose filters can change the request.
#[derive(Debug, Clone)]
pub(crate) struct Rewrite {
    pub(crate) effective: Effective,
}

/// The effective request of `request` on `route`, which `match_index` of its
/// `matches` selected; `None` when the route's filters leave the request
/// alone (no `filters`, or response header changes only).
pub(crate) fn compute(
    route: &CompiledRoute,
    match_index: usize,
    request: &RequestHeader,
) -> Option<Rewrite> {
    let filters = route.filters.as_ref()?;
    if filters.rewrite.is_none() && filters.query.is_none() && filters.request_headers.is_none() {
        return None;
    }
    let effective = filters.effective(
        &route.matches[match_index].path,
        request.uri.path(),
        request.uri.query(),
    );
    Some(Rewrite { effective })
}

/// What a Lua plugin is shown: the effective path (without the query) and
/// the request headers after the request header modifier. Without a rewrite
/// this is the request exactly as received. Credential headers are removed
/// later, by `PluginInput`.
pub(crate) fn plugin_view(
    route: &CompiledRoute,
    rewrite: Option<&Rewrite>,
    request: &RequestHeader,
) -> (String, Vec<(String, String)>) {
    let mut headers: Vec<(String, String)> = request
        .headers
        .iter()
        .filter_map(|(name, value)| {
            Some((name.as_str().to_string(), value.to_str().ok()?.to_string()))
        })
        .collect();
    let Some(rewrite) = rewrite else {
        return (request.uri.path().to_string(), headers);
    };
    if let Some(operations) = request_header_operations(route) {
        operations.apply_to_headers(&mut headers);
    }
    (rewrite.effective.path.clone(), headers)
}

fn request_header_operations(route: &CompiledRoute) -> Option<&Operations> {
    route.filters.as_ref()?.request_headers.as_ref()
}

/// Applies the route's request header modifier, then the URL and host
/// rewrite, to the request sent upstream. A filter cannot fail at runtime:
/// every value was validated at check time, so an error here is a bug and
/// ends the request with a 500, never a request the upstream misreads.
pub(crate) fn apply(
    route: &CompiledRoute,
    rewrite: Option<&Rewrite>,
    upstream: &mut RequestHeader,
) -> Result<()> {
    let Some(rewrite) = rewrite else {
        return Ok(());
    };
    if let Some(operations) = request_header_operations(route) {
        for name in &operations.remove {
            upstream.remove_header(name.as_str());
        }
        for (name, value) in &operations.set {
            upstream.insert_header(name.clone(), value.as_str())?;
        }
        for (name, value) in &operations.add {
            upstream.append_header(name.clone(), value.as_str())?;
        }
    }
    let target = rewrite.effective.target();
    let unchanged = upstream
        .uri
        .path_and_query()
        .is_some_and(|current| current.as_str() == target);
    if !unchanged {
        let mut parts = upstream.uri.clone().into_parts();
        parts.path_and_query = Some(target.parse().map_err(|e| {
            Error::because(ErrorType::InternalError, "effective target is invalid", e)
        })?);
        let uri = TryFrom::try_from(parts).map_err(|e| {
            Error::because(ErrorType::InternalError, "effective target is invalid", e)
        })?;
        upstream.set_uri(uri);
    }
    if let Some(host) = &rewrite.effective.host {
        // Pingora builds the upstream URI authority (h1 and h2 alike) from
        // `Host` after this callback.
        upstream.insert_header("host", host.as_str())?;
    }
    Ok(())
}

/// Applies the route's response header modifier to the upstream's final
/// response head (status 101 or at least 200): `remove` and `set` delete
/// every line of the name, `set` then adds one and `add` appends one.
/// Interim 1xx heads are left alone, and so is everything the gateway
/// generates itself (this runs only on a head the upstream sent). The body
/// is never touched.
pub(crate) fn apply_response(route: &CompiledRoute, response: &mut ResponseHeader) -> Result<()> {
    let Some(operations) = route
        .filters
        .as_ref()
        .and_then(|filters| filters.response_headers.as_ref())
    else {
        return Ok(());
    };
    let status = response.status.as_u16();
    if status != 101 && status < 200 {
        return Ok(());
    }
    for name in &operations.remove {
        response.remove_header(name.as_str());
    }
    for (name, value) in &operations.set {
        response.insert_header(name.clone(), value.as_str())?;
    }
    for (name, value) in &operations.add {
        response.append_header(name.clone(), value.as_str())?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
    use serde_json::{Value, json};

    fn versioning() -> Value {
        serde_json::from_str(include_str!(
            "../../../examples/standalone/gateway-versioning.json"
        ))
        .unwrap()
    }

    fn compile(doc: &Value) -> CompiledConfig {
        compile_config(
            parse_config(doc.to_string().as_bytes()).unwrap(),
            &CompileContext::standalone(),
        )
        .unwrap()
    }

    fn route<'a>(config: &'a CompiledConfig, id: &str) -> (&'a CompiledRoute, usize) {
        let route = config.routes.iter().find(|r| r.id == id).unwrap();
        (route, 0)
    }

    fn request(target: &str, headers: &[(&str, &str)]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", target.as_bytes(), None).unwrap();
        for (name, value) in headers {
            request.append_header(name.to_string(), *value).unwrap();
        }
        request
    }

    fn values(request: &RequestHeader, name: &str) -> Vec<String> {
        request
            .headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap().to_string())
            .collect()
    }

    #[test]
    fn a_route_without_request_filters_has_no_rewrite() {
        let config = compile(&versioning());
        let (default, index) = route(&config, "orders-default");
        assert!(compute(default, index, &request("/orders/7", &[])).is_none());

        let mut doc = versioning();
        doc["spec"]["routes"][3]["filters"] = json!([
            { "type": "response_header_modifier", "set": [{ "name": "cache-control", "value": "private" }] }
        ]);
        let config = compile(&doc);
        let (default, index) = route(&config, "orders-default");
        assert!(compute(default, index, &request("/orders/7", &[])).is_none());
    }

    #[test]
    fn a_prefix_rewrite_replaces_the_target_and_keeps_the_query() {
        let config = compile(&versioning());
        let (v1, index) = route(&config, "orders-v1");
        let original = request("/v1/orders/7?x=1", &[("host", "api.example.com")]);
        let rewrite = compute(v1, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(v1, Some(&rewrite), &mut upstream).unwrap();
        assert_eq!(upstream.uri.to_string(), "/orders/7?x=1");
        assert_eq!(values(&upstream, "host"), ["api.example.com"]);
        // The downstream request is a separate value and stays as received.
        assert_eq!(original.uri.to_string(), "/v1/orders/7?x=1");
    }

    #[test]
    fn the_header_modifier_runs_and_the_path_is_left_alone() {
        let config = compile(&versioning());
        let (v2, index) = route(&config, "orders-v2-header");
        let original = request(
            "/orders/7",
            &[("api-version", "2"), ("api-version", "3"), ("x-keep", "1")],
        );
        let rewrite = compute(v2, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(v2, Some(&rewrite), &mut upstream).unwrap();
        assert!(values(&upstream, "api-version").is_empty());
        assert_eq!(values(&upstream, "x-keep"), ["1"]);
        assert_eq!(upstream.uri.to_string(), "/orders/7");
    }

    #[test]
    fn set_replaces_every_line_add_appends_and_the_host_is_rewritten() {
        let mut doc = versioning();
        doc["spec"]["routes"][3]["filters"] = json!([
            { "type": "url_rewrite", "hostname": "Orders.Internal" },
            { "type": "request_header_modifier",
              "set": [{ "name": "x-set", "value": "new" }],
              "add": [{ "name": "x-add", "value": "two" }],
              "remove": ["x-remove"] },
            { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] },
        ]);
        let config = compile(&doc);
        let (default, index) = route(&config, "orders-default");
        let original = request(
            "/orders/7?debug=1&q=2",
            &[
                ("host", "api.example.com"),
                ("x-set", "a"),
                ("x-set", "b"),
                ("x-add", "one"),
                ("x-remove", "r"),
            ],
        );
        let rewrite = compute(default, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(default, Some(&rewrite), &mut upstream).unwrap();
        assert_eq!(values(&upstream, "x-set"), ["new"]);
        assert_eq!(values(&upstream, "x-add"), ["one", "two"]);
        assert!(values(&upstream, "x-remove").is_empty());
        assert_eq!(values(&upstream, "host"), ["orders.internal"]);
        assert_eq!(upstream.uri.to_string(), "/orders/7?q=2&format=json");
        assert_eq!(rewrite.effective.host.as_deref(), Some("orders.internal"));
    }

    #[test]
    fn plugins_see_the_effective_path_and_the_modified_headers() {
        let config = compile(&versioning());
        let (v2, index) = route(&config, "orders-v2-header");
        let original = request("/orders/7?x=1", &[("api-version", "2"), ("x-keep", "1")]);
        let rewrite = compute(v2, index, &original).unwrap();
        let (path, headers) = plugin_view(v2, Some(&rewrite), &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("x-keep".to_string(), "1".to_string())]);

        let (v1, index) = route(&config, "orders-v1");
        let original = request("/v1/orders/7", &[("api-version", "2")]);
        let rewrite = compute(v1, index, &original).unwrap();
        let (path, headers) = plugin_view(v1, Some(&rewrite), &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("api-version".to_string(), "2".to_string())]);
    }

    #[test]
    fn without_filters_the_plugin_view_is_the_request_as_received() {
        let config = compile(&versioning());
        let (default, _) = route(&config, "orders-default");
        let original = request("/orders/7?x=1", &[("api-version", "9")]);
        let (path, headers) = plugin_view(default, None, &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("api-version".to_string(), "9".to_string())]);
    }

    #[test]
    fn an_effective_path_may_start_with_two_slashes() {
        // `/` replaces the matched prefix and the rest keeps its empty
        // segment: `//a`, `//` and `/a//b` are valid request targets, so a
        // filter still cannot fail at runtime (spec 5.6).
        let mut doc = versioning();
        doc["spec"]["routes"][0]["filters"] = json!([
            { "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/" } }
        ]);
        let config = compile(&doc);
        let (v1, index) = route(&config, "orders-v1");
        for (target, expected) in [
            ("/v1/orders//a", "//a"),
            ("/v1/orders//a?x=1", "//a?x=1"),
            ("/v1/orders//", "//"),
            ("/v1/orders/a//b", "/a//b"),
        ] {
            let original = request(target, &[("host", "api.example.com")]);
            let rewrite = compute(v1, index, &original).unwrap();
            let mut upstream = original.clone();
            apply(v1, Some(&rewrite), &mut upstream).unwrap();
            assert_eq!(upstream.uri.to_string(), expected, "{target}");
            assert_eq!(
                upstream.uri.path(),
                expected.split('?').next().unwrap(),
                "{target}"
            );
            assert_eq!(upstream.uri.query(), expected.split_once('?').map(|q| q.1));
            assert!(upstream.uri.authority().is_none() && upstream.uri.scheme().is_none());
        }
    }

    fn response(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
        let mut response = ResponseHeader::build(status, None).unwrap();
        for (name, value) in headers {
            response.append_header(name.to_string(), *value).unwrap();
        }
        response
    }

    fn response_values(response: &ResponseHeader, name: &str) -> Vec<String> {
        response
            .headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap().to_string())
            .collect()
    }

    fn with_response_filter() -> CompiledConfig {
        let mut doc = versioning();
        doc["spec"]["routes"][3]["filters"] = json!([
            { "type": "response_header_modifier",
              "set": [{ "name": "cache-control", "value": "private" }],
              "add": [{ "name": "vary", "value": "accept" }],
              "remove": ["server", "x-multi"] }
        ]);
        compile(&doc)
    }

    #[test]
    fn the_response_modifier_changes_final_heads_only() {
        let config = with_response_filter();
        let (default, _) = route(&config, "orders-default");
        let upstream = [
            ("cache-control", "no-cache"),
            ("cache-control", "max-age=1"),
            ("vary", "origin"),
            ("server", "py"),
            ("x-multi", "1"),
            ("x-multi", "2"),
            ("x-keep", "k"),
        ];
        for status in [200, 204, 404, 502, 101] {
            let mut head = response(status, &upstream);
            apply_response(default, &mut head).unwrap();
            assert_eq!(
                response_values(&head, "cache-control"),
                ["private"],
                "{status}"
            );
            assert_eq!(
                response_values(&head, "vary"),
                ["origin", "accept"],
                "{status}"
            );
            assert!(response_values(&head, "server").is_empty(), "{status}");
            assert!(response_values(&head, "x-multi").is_empty(), "{status}");
            assert_eq!(response_values(&head, "x-keep"), ["k"], "{status}");
        }
        for status in [100, 102, 103] {
            let mut head = response(status, &upstream);
            apply_response(default, &mut head).unwrap();
            assert_eq!(
                response_values(&head, "cache-control"),
                ["no-cache", "max-age=1"],
                "{status}"
            );
            assert_eq!(response_values(&head, "server"), ["py"], "{status}");
        }
    }

    #[test]
    fn upstream_header_names_in_any_case_are_matched() {
        let config = with_response_filter();
        let (default, _) = route(&config, "orders-default");
        let mut head = response(
            200,
            &[
                ("Cache-Control", "no-cache"),
                ("SERVER", "py"),
                ("X-Multi", "1"),
                ("Vary", "origin"),
                ("X-Keep", "k"),
            ],
        );
        apply_response(default, &mut head).unwrap();
        assert_eq!(response_values(&head, "cache-control"), ["private"]);
        assert!(response_values(&head, "server").is_empty());
        assert!(response_values(&head, "x-multi").is_empty());
        assert_eq!(response_values(&head, "vary"), ["origin", "accept"]);
        assert_eq!(response_values(&head, "x-keep"), ["k"]);
    }

    #[test]
    fn a_route_without_a_response_modifier_leaves_the_head_alone() {
        let config = compile(&versioning());
        let (default, _) = route(&config, "orders-default");
        let mut head = response(200, &[("server", "py")]);
        apply_response(default, &mut head).unwrap();
        assert_eq!(response_values(&head, "server"), ["py"]);
        // Only the response modifier counts: a request-side filter does nothing here.
        let (v2, _) = route(&config, "orders-v2-header");
        apply_response(v2, &mut head).unwrap();
        assert_eq!(response_values(&head, "server"), ["py"]);
    }
}
