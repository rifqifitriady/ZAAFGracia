use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::{Value, json};

fn gatewayd(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args(args)
        .output()
        .unwrap()
}

fn example(name: &str) -> String {
    format!(
        "{}/../../examples/standalone/{name}",
        env!("CARGO_MANIFEST_DIR")
    )
}

fn stdout_json(out: &Output) -> Value {
    serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
        panic!(
            "stdout is not JSON ({e}): {}",
            String::from_utf8_lossy(&out.stdout)
        )
    })
}

/// Writes `contents` to a fresh file under Cargo's per-test temp directory.
fn temp_file(name: &str, contents: &[u8]) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("config_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    std::fs::write(&path, contents).unwrap();
    path
}

#[test]
fn check_accepts_example_as_json() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out),
        json!({
            "valid": true,
            "validation_scope": "static",
            "name": "standalone-demo",
            "counts": { "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 0 }
        })
    );
}

#[test]
fn check_text_output_summarises() {
    let out = gatewayd(&["check", "--config", &example("gateway-lua.json")]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert!(
        stdout.starts_with("configuration `standalone-lua-demo` is valid (static check)"),
        "{stdout}"
    );
}

#[test]
fn check_reports_pointer_and_exits_one() {
    let path = temp_file("unknown-field.json", br#"{"apiVersion":"gateway.example.org/v1alpha1","kind":"GatewayConfig","metadata":{"name":"x"},"extra":1}"#);
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout_json(&out),
        json!({ "valid": false, "errors": [
            { "code": "UNKNOWN_FIELD", "pointer": "/extra", "message": "unknown field `extra`" }
        ]})
    );
}

#[test]
fn check_text_errors_go_to_stderr() {
    let path = temp_file("bad-json.json", b"{");
    let out = gatewayd(&["check", "--config", path.to_str().unwrap()]);
    assert_eq!(out.status.code(), Some(1));
    let stderr = String::from_utf8(out.stderr).unwrap();
    assert!(
        stderr.starts_with("error[INVALID_JSON] (document): invalid JSON"),
        "{stderr}"
    );
}

#[test]
fn check_missing_file_exits_three() {
    let out = gatewayd(&[
        "check",
        "--config",
        "/definitely/not/here.json",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    assert_eq!(stdout_json(&out)["errors"][0]["code"], "IO_ERROR");
}

#[test]
fn check_rejects_oversized_file() {
    let path = temp_file("huge.json", &vec![b' '; 4 * 1024 * 1024 + 1]);
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(stdout_json(&out)["errors"][0]["code"], "CONFIG_TOO_LARGE");
}

#[test]
fn check_without_config_flag_exits_two() {
    assert_eq!(gatewayd(&["check"]).status.code(), Some(2));
}

#[test]
fn explain_selects_echo_route_for_api_orders() {
    let out = gatewayd(&[
        "explain",
        "--config",
        &example("gateway.json"),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out),
        json!({
            "matched": true,
            "evaluation_scope": "static-routing-only",
            "listener_id": "http",
            "route_id": "echo-route",
            "action": { "type": "forward", "backend_refs": [ { "backend_id": "echo", "weight": 1 } ] },
            "policy_ids": ["ip-limit"],
            "plugin_ids": []
        })
    );
}

#[test]
fn explain_reports_no_match_for_apix() {
    let out = gatewayd(&[
        "explain",
        "--config",
        &example("gateway.json"),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/apix",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out),
        json!({
            "matched": false,
            "evaluation_scope": "static-routing-only",
            "listener_id": null,
            "route_id": null,
            "action": null
        })
    );
}

#[test]
fn explain_text_states_scope() {
    let out = gatewayd(&[
        "explain",
        "--config",
        &example("gateway.json"),
        "--host",
        "api.localhost:8080",
        "--method",
        "POST",
        "--path",
        "/api",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        stdout,
        "route `echo-route` on listener `http` -> forward to echo (weight 1)\n\
         static routing only: policies and plugins were not evaluated\n"
    );
}

#[test]
fn check_accepts_the_edge_example() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-edge.json"),
        "--output",
        "json",
    ]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stdout)
    );
    assert_eq!(stdout_json(&out)["name"], "standalone-edge");
}

#[test]
fn check_accepts_the_versioning_example() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-versioning.json"),
        "--output",
        "json",
    ]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stdout)
    );
    assert_eq!(stdout_json(&out)["name"], "standalone-versioning");
}

fn explain_versioning(path: &str, headers: &[&str], output: &str) -> Output {
    let config = example("gateway-versioning.json");
    let mut args = vec![
        "explain",
        "--config",
        &config,
        "--host",
        "api.example.com",
        "--method",
        "GET",
        "--path",
        path,
        "--output",
        output,
    ];
    for header in headers {
        args.extend(["--header", header]);
    }
    gatewayd(&args)
}

#[test]
fn explain_shows_the_rewrite_of_a_route_with_filters() {
    let out = explain_versioning("/v1/orders/7?x=1", &[], "json");
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["route_id"], "orders-v1");
    assert_eq!(
        body["rewrite"],
        json!({
            "original_target": "/v1/orders/7?x=1",
            "effective_target": "/orders/7?x=1",
            "effective_host": null,
            "request_headers": null,
            "response_headers": null,
        })
    );

    // The header route rewrites no path but removes the selector.
    let out = explain_versioning("/orders/7", &["api-version: 2"], "json");
    let body = stdout_json(&out);
    assert_eq!(body["route_id"], "orders-v2-header");
    assert_eq!(body["rewrite"]["effective_target"], "/orders/7");
    assert_eq!(
        body["rewrite"]["request_headers"],
        json!({ "set": [], "add": [], "remove": ["api-version"] })
    );

    // A route without filters has no block, and neither has a missing route.
    let body = stdout_json(&explain_versioning("/orders/7", &[], "json"));
    assert_eq!(body["route_id"], "orders-default");
    assert!(body.get("rewrite").is_none());
    let body = stdout_json(&explain_versioning("/nowhere", &[], "json"));
    assert_eq!(body["matched"], false);
    assert!(body.get("rewrite").is_none());

    let out = explain_versioning("/v2/orders/7?x=1", &[], "text");
    let text = String::from_utf8_lossy(&out.stdout);
    assert!(
        text.contains("rewrite: /v2/orders/7?x=1 -> /orders/7?x=1"),
        "{text}"
    );
}

#[test]
fn explain_reports_host_query_and_response_header_changes() {
    let mut doc: Value =
        serde_json::from_str(&std::fs::read_to_string(example("gateway-versioning.json")).unwrap())
            .unwrap();
    doc["spec"]["routes"][3]["filters"] = json!([
        { "type": "url_rewrite", "hostname": "Orders.Internal" },
        { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] },
        { "type": "response_header_modifier", "add": [{ "name": "vary", "value": "accept" }], "remove": ["server"] },
    ]);
    let config = temp_file("explain-host.json", doc.to_string().as_bytes());
    let explain_text = gatewayd(&[
        "explain",
        "--config",
        config.to_str().unwrap(),
        "--host",
        "api.example.com",
        "--method",
        "GET",
        "--path",
        "/orders/7?debug=1&x=2",
    ]);
    let text = String::from_utf8_lossy(&explain_text.stdout);
    assert!(
        text.contains("rewrite: /orders/7?debug=1&x=2 -> /orders/7?x=2&format=json"),
        "{text}"
    );
    assert!(text.contains("rewrite host: orders.internal"), "{text}");
    let out = gatewayd(&[
        "explain",
        "--config",
        config.to_str().unwrap(),
        "--host",
        "api.example.com",
        "--method",
        "GET",
        "--path",
        "/orders/7?debug=1&x=2",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out)["rewrite"],
        json!({
            "original_target": "/orders/7?debug=1&x=2",
            "effective_target": "/orders/7?x=2&format=json",
            "effective_host": "orders.internal",
            "request_headers": null,
            "response_headers": {
                "set": [],
                "add": [{ "name": "vary", "value": "accept" }],
                "remove": ["server"]
            },
        })
    );
}

#[test]
fn explain_rewrites_with_the_match_that_selected_the_request() {
    let mut doc: Value =
        serde_json::from_str(&std::fs::read_to_string(example("gateway-versioning.json")).unwrap())
            .unwrap();
    // One route, two prefixes: the second one selects, so `rest` is cut at
    // /v1/orders, not at the first match's /old/orders.
    doc["spec"]["routes"][0]["matches"] = json!([
        { "path": { "type": "PathPrefix", "value": "/old/orders" }, "methods": ["GET"] },
        { "path": { "type": "PathPrefix", "value": "/v1/orders" }, "methods": ["GET"] },
    ]);
    doc["spec"]["routes"][0]["filters"] = json!([{ "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/o/" } }]);
    let config = temp_file("explain-two-matches.json", doc.to_string().as_bytes());
    let explain = |path: &str| {
        stdout_json(&gatewayd(&[
            "explain",
            "--config",
            config.to_str().unwrap(),
            "--host",
            "api.example.com",
            "--method",
            "GET",
            "--path",
            path,
            "--output",
            "json",
        ]))
    };
    let body = explain("/v1/orders/1");
    assert_eq!(body["route_id"], "orders-v1");
    assert_eq!(body["rewrite"]["effective_target"], "/o/1");
    let body = explain("/old/orders/1");
    assert_eq!(body["rewrite"]["effective_target"], "/o/1");
}

#[test]
fn explain_has_no_rewrite_for_a_path_the_proxy_would_refuse() {
    for path in [
        "/v1/orders/../7",
        "/v1/orders/%2e%2e/7",
        "/v1/orders/7#x",
        "/v1/orders/a b",
    ] {
        let out = explain_versioning(path, &[], "json");
        assert_eq!(out.status.code(), Some(0), "{path}");
        let body = stdout_json(&out);
        assert_eq!(body["route_id"], "orders-v1", "{path}");
        assert!(body.get("rewrite").is_none(), "{path}: {body}");
    }
}

#[test]
fn explain_a_preflight_has_no_rewrite() {
    let body = explain_edge(
        "OPTIONS",
        &[
            "Origin: https://app.example.com",
            "Access-Control-Request-Method: GET",
        ],
    );
    assert!(body.get("cors_preflight").is_some());
    assert!(body.get("rewrite").is_none());
}

fn explain_edge(method: &str, headers: &[&str]) -> Value {
    let config = example("gateway-edge.json");
    let mut args = vec![
        "explain",
        "--config",
        &config,
        "--host",
        "api.localhost",
        "--method",
        method,
        "--path",
        "/api/orders",
        "--output",
        "json",
    ];
    for header in headers {
        args.extend(["--header", header]);
    }
    let out = gatewayd(&args);
    assert_eq!(out.status.code(), Some(0));
    stdout_json(&out)
}

#[test]
fn explain_answers_a_cors_preflight_like_the_runtime() {
    let allowed = explain_edge(
        "OPTIONS",
        &[
            "Origin: https://app.example.com",
            "Access-Control-Request-Method: DELETE",
            "Access-Control-Request-Headers: Content-Type, Authorization",
        ],
    );
    assert_eq!(allowed["route_id"], "echo-route");
    assert_eq!(
        allowed["cors_preflight"],
        json!({ "policy_id": "web-app", "status": 204, "reason": null })
    );
    assert_eq!(allowed["evaluation_scope"], "static-routing-only");
    for (headers, reason) in [
        (
            [
                "Origin: https://evil.example",
                "Access-Control-Request-Method: GET",
            ],
            "origin_not_allowed",
        ),
        (
            [
                "Origin: https://app.example.com",
                "Access-Control-Request-Headers: x-other",
            ],
            "headers_not_allowed",
        ),
    ] {
        let mut all = headers.to_vec();
        if !all
            .iter()
            .any(|h| h.starts_with("Access-Control-Request-Method"))
        {
            all.push("Access-Control-Request-Method: POST");
        }
        let denied = explain_edge("OPTIONS", &all);
        assert_eq!(denied["cors_preflight"]["status"], 403, "{headers:?}");
        assert_eq!(denied["cors_preflight"]["reason"], reason, "{headers:?}");
    }
    // ACRM routes the preflight: PATCH matches no route, so the request is
    // an ordinary OPTIONS request, which matches none either.
    let unrouted = explain_edge(
        "OPTIONS",
        &[
            "Origin: https://app.example.com",
            "Access-Control-Request-Method: PATCH",
        ],
    );
    assert_eq!(unrouted["matched"], false);
    assert!(unrouted.get("cors_preflight").is_none());
    // Not a preflight: no key.
    assert!(explain_edge("GET", &[]).get("cors_preflight").is_none());
}

#[test]
fn explain_rejects_bad_request_description() {
    let config = example("gateway.json");
    for extra in [
        vec!["--method", "GET", "--path", "api"],
        vec!["--method", "GET", "--path", "/api", "--header", "no-colon"],
        vec!["--method", "GET", "--path", "/api", "--listener", "nope"],
    ] {
        let mut args = vec![
            "explain",
            "--config",
            &config,
            "--host",
            "api.localhost",
            "--output",
            "json",
        ];
        args.extend(extra);
        let out = gatewayd(&args);
        assert_eq!(out.status.code(), Some(2), "{args:?}");
    }
}

#[test]
fn explain_on_invalid_config_exits_one() {
    let path = temp_file("explain-bad.json", b"[]");
    let out = gatewayd(&[
        "explain",
        "--config",
        path.to_str().unwrap(),
        "--host",
        "h",
        "--method",
        "GET",
        "--path",
        "/",
    ]);
    assert_eq!(out.status.code(), Some(1));
}
