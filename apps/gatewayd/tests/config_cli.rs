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
            "counts": {
                "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 0,
                "plugin_servers": 0, "python_plugins": 0
            }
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

/// The Kubernetes controller's document for a Gateway without routes.
fn empty_table_document() -> Vec<u8> {
    let text = std::fs::read_to_string(example("gateway-minimal.json")).unwrap();
    let mut doc: Value = serde_json::from_str(&text).unwrap();
    doc["spec"]["backends"] = json!([]);
    doc["spec"]["routes"] = json!([]);
    serde_json::to_vec(&doc).unwrap()
}

#[test]
fn check_refuses_an_empty_table_unless_the_context_is_kubernetes() {
    let path = temp_file("empty-table.json", &empty_table_document());
    let path = path.to_str().unwrap();
    let plain = gatewayd(&["check", "--config", path, "--output", "json"]);
    assert_eq!(plain.status.code(), Some(1));
    let refused = String::from_utf8_lossy(&plain.stderr).to_string()
        + &String::from_utf8_lossy(&plain.stdout);
    assert!(refused.contains("/spec/routes"), "{refused}");

    let out = gatewayd(&[
        "check",
        "--config",
        path,
        "--context",
        "kubernetes",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], true);
    assert_eq!(body["context"], "kubernetes");
    assert_eq!(body["counts"]["routes"], 0);
    assert_eq!(body["warnings"][0]["code"], "NO_ROUTES");
    assert_eq!(body["warnings"][0]["pointer"], "/spec/routes");
}

#[test]
fn check_context_belongs_to_a_configuration_file() {
    let out = gatewayd(&[
        "check",
        "--managed",
        "/nonexistent/bootstrap.json",
        "--context",
        "kubernetes",
    ]);
    assert_eq!(out.status.code(), Some(2));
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
            "plugin_ids": [],
            "plugins": []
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

// --- C4a: Python plugins in check and explain -------------------------------

#[test]
fn check_counts_servers_and_python_plugins() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-python.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out),
        json!({
            "valid": true,
            "validation_scope": "static",
            "name": "standalone-python-plugins",
            "counts": {
                "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 2,
                "plugin_servers": 1, "python_plugins": 2
            }
        })
    );
}

#[test]
fn check_text_names_servers_and_python_plugins() {
    let out = gatewayd(&["check", "--config", &example("gateway-python.json")]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        stdout,
        "configuration `standalone-python-plugins` is valid (static check): 1 listener(s), 1 route(s), 1 backend(s), 1 policy(ies), 2 plugin(s) (2 Python), 1 plugin server(s)\n"
    );
}

#[test]
fn check_never_opens_the_plugin_socket() {
    // The socket path does not exist; a static check must not care.
    let socket = absent_socket();
    assert!(!socket.exists());
    let path = python_config("static-absent-socket.json", &python_doc(&socket));
    let out = gatewayd(&["check", "--config", path.to_str().unwrap()]);
    assert_eq!(out.status.code(), Some(0));
}

#[test]
fn check_reports_a_conflicting_owned_header_with_its_pointer() {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-python.json")).unwrap()).unwrap();
    doc["spec"]["plugins"][1]["owned_headers"] = json!(["x-gateway"]);
    let path = temp_file("conflicting-plugins.json", doc.to_string().as_bytes());
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let errors = &stdout_json(&out)["errors"];
    assert_eq!(errors[0]["code"], "CONFLICTING_PLUGINS");
    assert_eq!(errors[0]["pointer"], "/spec/plugins/1/owned_headers/0");
}

fn explain_python(extra: &[&str]) -> Output {
    let config = example("gateway-python.json");
    let mut args = vec![
        "explain",
        "--config",
        config.as_str(),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
    ];
    args.extend_from_slice(extra);
    gatewayd(&args)
}

#[test]
fn explain_lists_each_plugin_with_defaults_resolved() {
    let out = explain_python(&["--output", "json"]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(
        body["plugin_ids"],
        json!(["add-gateway-header", "tier-enrich"])
    );
    assert_eq!(
        body["plugins"],
        json!([
            {
                "id": "add-gateway-header", "kind": "python", "server": "enrich",
                "plugin": "add-header", "failure_mode": "closed", "deadline_ms": 20,
                "allow_reject": false
            },
            {
                "id": "tier-enrich", "kind": "python", "server": "enrich",
                "plugin": "tier", "failure_mode": "open", "deadline_ms": 20,
                "allow_reject": false
            }
        ])
    );
}

#[test]
fn explain_lists_a_lua_plugin_by_bundle() {
    let out = gatewayd(&[
        "explain",
        "--config",
        &example("gateway-lua.json"),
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
    let plugins = stdout_json(&out)["plugins"].clone();
    assert_eq!(plugins[0]["kind"], "lua");
    assert!(plugins[0]["bundle"].is_string(), "{plugins}");
    assert!(plugins[0].get("server").is_none());
}

#[test]
fn explain_text_adds_one_line_per_python_plugin() {
    let out = explain_python(&[]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        stdout,
        "route `echo-route` on listener `http` -> forward to echo (weight 1)\n\
         plugin `add-gateway-header`: Python `add-header` on server `enrich` (fail closed, deadline 20 ms)\n\
         plugin `tier-enrich`: Python `tier` on server `enrich` (fail open, deadline 20 ms)\n\
         static routing only: policies and plugins were not evaluated\n"
    );
}

fn python_example_doc() -> Value {
    serde_json::from_slice(&std::fs::read(example("gateway-python.json")).unwrap()).unwrap()
}

#[test]
fn explain_resolves_omitted_plugin_settings_and_keeps_explicit_ones() {
    let mut doc = python_example_doc();
    let first = doc["spec"]["plugins"][0].as_object_mut().unwrap();
    first.remove("deadline_ms");
    first.remove("failure_mode");
    first.remove("allow_reject");
    doc["spec"]["plugins"][1]["deadline_ms"] = json!(35);
    // A plugin that may reject cannot be fail-open, so a third one is explicitly closed and rejecting.
    let mut third = doc["spec"]["plugins"][0].clone();
    third["id"] = json!("gatekeeper");
    third["owned_headers"] = json!(["x-gate"]);
    third["deadline_ms"] = json!(50);
    third["failure_mode"] = json!("closed");
    third["allow_reject"] = json!(true);
    doc["spec"]["plugins"].as_array_mut().unwrap().push(third);
    doc["spec"]["routes"][0]["plugin_ids"] =
        json!(["add-gateway-header", "tier-enrich", "gatekeeper"]);
    let path = temp_file("python-defaults.json", doc.to_string().as_bytes());
    let out = gatewayd(&[
        "explain",
        "--config",
        path.to_str().unwrap(),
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
    let plugins = stdout_json(&out)["plugins"].clone();
    // Omitted: the defaults (fail closed, 20 ms, no reject) are resolved.
    assert_eq!(plugins[0]["failure_mode"], "closed");
    assert_eq!(plugins[0]["deadline_ms"], 20);
    assert_eq!(plugins[0]["allow_reject"], false);
    // Explicit: kept as written.
    assert_eq!(plugins[1]["deadline_ms"], 35);
    assert_eq!(plugins[1]["failure_mode"], "open");
    assert_eq!(plugins[2]["id"], "gatekeeper");
    assert_eq!(plugins[2]["deadline_ms"], 50);
    assert_eq!(plugins[2]["failure_mode"], "closed");
    assert_eq!(plugins[2]["allow_reject"], true);
}

#[test]
fn check_and_explain_handle_a_lua_and_python_mix() {
    let mut doc = python_example_doc();
    // A Lua plugin needs the Lua runtime settings; take them from the Lua example.
    let lua: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-lua.json")).unwrap()).unwrap();
    doc["spec"]["plugin_root"] = lua["spec"]["plugin_root"].clone();
    doc["spec"]["lua_executor"] = lua["spec"]["lua_executor"].clone();
    doc["spec"]["plugins"].as_array_mut().unwrap().insert(
        0,
        json!({ "id": "lua-first", "bundle": "add-header", "config": {} }),
    );
    doc["spec"]["routes"][0]["plugin_ids"] =
        json!(["lua-first", "add-gateway-header", "tier-enrich"]);
    let path = temp_file("python-lua-mix.json", doc.to_string().as_bytes());
    let config = path.to_str().unwrap();

    let out = gatewayd(&["check", "--config", config, "--output", "json"]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out)["counts"],
        json!({
            "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 3,
            "plugin_servers": 1, "python_plugins": 2
        })
    );

    let out = gatewayd(&["check", "--config", config]);
    assert!(
        String::from_utf8(out.stdout)
            .unwrap()
            .ends_with("3 plugin(s) (2 Python), 1 plugin server(s)\n")
    );

    let out = gatewayd(&[
        "explain",
        "--config",
        config,
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
        "--output",
        "json",
    ]);
    let body = stdout_json(&out);
    assert_eq!(
        body["plugin_ids"],
        json!(["lua-first", "add-gateway-header", "tier-enrich"])
    );
    let kinds: Vec<&str> = body["plugins"]
        .as_array()
        .unwrap()
        .iter()
        .map(|p| p["kind"].as_str().unwrap())
        .collect();
    assert_eq!(kinds, ["lua", "python", "python"]);
    assert_eq!(body["plugins"][0]["id"], "lua-first");
    assert_eq!(body["plugins"][0]["bundle"], "add-header");

    // Text: Lua entries add no line; only the two Python plugins do.
    let out = gatewayd(&[
        "explain",
        "--config",
        config,
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
    ]);
    let text = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        text.lines().filter(|l| l.starts_with("plugin `")).count(),
        2
    );
    assert!(!text.contains("lua-first"), "{text}");
}

// --- C4b: check --probe-plugins -------------------------------------------------

/// A plugin server socket that cannot exist: its directory is never created
/// and sits at the filesystem root, where no test or service makes one.
fn absent_socket() -> PathBuf {
    PathBuf::from("/nonexistent-zaaf-plugin-dir/enrich.sock")
}

/// A second socket that cannot exist, for a second server.
fn other_absent_socket() -> PathBuf {
    PathBuf::from("/nonexistent-zaaf-plugin-dir/other.sock")
}

/// `gateway-python.json` with the plugin server socket at `socket`.
fn python_doc(socket: &Path) -> Value {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-python.json")).unwrap()).unwrap();
    doc["spec"]["plugin_servers"][0]["socket_path"] = json!(socket.to_string_lossy());
    doc
}

fn python_config(name: &str, doc: &Value) -> PathBuf {
    temp_file(name, doc.to_string().as_bytes())
}

/// `check --probe-plugins --output json` on a document.
fn probe(name: &str, doc: &Value) -> Output {
    let path = python_config(name, doc);
    gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--probe-plugins",
        "--output",
        "json",
    ])
}

#[test]
fn check_probe_plugins_reports_an_unreachable_plugin_server() {
    let out = probe("probe-absent.json", &python_doc(&absent_socket()));
    assert_eq!(out.status.code(), Some(3));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], false);
    assert_eq!(body["errors"].as_array().unwrap().len(), 1, "{body}");
    assert_eq!(body["errors"][0]["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(
        body["errors"][0]["pointer"],
        "/spec/plugin_servers/0/socket_path"
    );
    // The socket path is configuration, never echoed.
    assert!(!body.to_string().contains("enrich.sock"), "{body}");
}

#[test]
fn check_probe_plugins_text_names_the_code_and_the_location_on_stderr() {
    let path = python_config("probe-absent-text.json", &python_doc(&absent_socket()));
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--probe-plugins",
    ]);
    assert_eq!(out.status.code(), Some(3));
    let stderr = String::from_utf8(out.stderr).unwrap();
    assert!(
        stderr.contains("error[PLUGIN_UNAVAILABLE] /spec/plugin_servers/0/socket_path:"),
        "{stderr}"
    );
    assert!(out.stdout.is_empty());
}

#[test]
fn check_probe_plugins_without_a_python_plugin_probes_nothing_and_passes() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-minimal.json"),
        "--probe-plugins",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["validation_scope"], "static+plugin_servers");
    assert_eq!(body["plugin_servers_probed"], 0);
}

#[test]
fn check_probe_plugins_text_says_how_many_servers_were_probed() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-minimal.json"),
        "--probe-plugins",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert!(
        stdout.contains("valid (static check, 0 plugin server(s) probed):"),
        "{stdout}"
    );
}

#[test]
fn check_without_probe_plugins_stays_static_and_opens_no_socket() {
    // The socket of the document does not exist, and the check still passes.
    let path = python_config("static-no-probe.json", &python_doc(&absent_socket()));
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["validation_scope"], "static");
    assert!(body.get("plugin_servers_probed").is_none(), "{body}");
}

#[test]
fn probe_plugins_needs_a_config_file() {
    let out = gatewayd(&[
        "check",
        "--managed",
        "/nonexistent/bootstrap.json",
        "--probe-plugins",
    ]);
    assert_eq!(out.status.code(), Some(2));
}

#[test]
fn a_server_no_route_binds_is_not_probed() {
    // Defined and unreachable, but no route binds a plugin that uses it.
    let mut doc = python_doc(&absent_socket());
    doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
    let out = probe("probe-unbound.json", &doc);
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    assert_eq!(stdout_json(&out)["plugin_servers_probed"], 0);
}

#[test]
fn a_server_with_only_fail_open_entries_warns_and_the_check_passes_as_the_start_does() {
    // Spec 9.6: such a server logs the problem as a warning and does not stop
    // the start, and the probe runs the same code, so it passes too. The
    // warning is the report: a closed code and the location, no socket path.
    let mut doc = python_doc(&absent_socket());
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
    let out = probe("probe-fail-open.json", &doc);
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    let body = stdout_json(&out);
    assert_eq!(body["plugin_servers_probed"], 1);
    // The report is on stdout too: a count and the id, never the socket path.
    assert_eq!(body["plugin_servers_unverified"], 1, "{body}");
    assert_eq!(body["plugin_servers_unverified_ids"], json!(["enrich"]));
    assert!(!body.to_string().contains("enrich.sock"), "{body}");
    let stderr = String::from_utf8(out.stderr).unwrap();
    let event: Value = stderr
        .lines()
        .filter_map(|line| serde_json::from_str::<Value>(line).ok())
        .find(|event| event["event"] == "plugin_server_unverified")
        .unwrap_or_else(|| panic!("no warning on stderr: {stderr}"));
    assert_eq!(event["level"], "warn");
    assert_eq!(event["server"], "enrich");
    assert_eq!(event["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(event["pointer"], "/spec/plugin_servers/0/socket_path");
    assert!(!stderr.contains("enrich.sock"), "{stderr}");
}

#[test]
fn a_fail_open_only_failure_is_named_in_the_text_line_and_the_exit_stays_0() {
    let mut doc = python_doc(&absent_socket());
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
    let path = python_config("probe-fail-open-text.json", &doc);
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--probe-plugins",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert!(
        stdout.contains(
            "valid (static check, 1 plugin server(s) probed, 1 unverified (enrich; see stderr)):"
        ),
        "{stdout}"
    );
    assert!(!stdout.contains("enrich.sock"), "{stdout}");
}

#[test]
fn unverified_servers_are_counted_and_listed_sorted_by_id() {
    // Two absent servers, both bound by fail-open entries only; the document
    // lists `zeta` first.
    let mut doc = two_servers(&absent_socket(), &other_absent_socket());
    doc["spec"]["plugin_servers"][0]["id"] = json!("zeta");
    doc["spec"]["plugin_servers"][1]["id"] = json!("alpha");
    doc["spec"]["plugins"][0]["server"] = json!("zeta");
    doc["spec"]["plugins"][1]["server"] = json!("alpha");
    doc["spec"]["plugins"][0]["failure_mode"] = json!("open");
    let out = probe("probe-two-unverified.json", &doc);
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    let body = stdout_json(&out);
    assert_eq!(body["plugin_servers_probed"], 2);
    assert_eq!(body["plugin_servers_unverified"], 2);
    assert_eq!(
        body["plugin_servers_unverified_ids"],
        json!(["alpha", "zeta"])
    );
}

#[test]
fn a_probe_with_nothing_unverified_says_zero_and_adds_no_text_clause() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-minimal.json"),
        "--probe-plugins",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["plugin_servers_unverified"], 0);
    assert!(
        body.get("plugin_servers_unverified_ids").is_none(),
        "{body}"
    );
    let text = gatewayd(&[
        "check",
        "--config",
        &example("gateway-minimal.json"),
        "--probe-plugins",
    ]);
    let stdout = String::from_utf8(text.stdout).unwrap();
    assert!(!stdout.contains("unverified"), "{stdout}");
}

#[test]
fn without_the_flag_the_json_has_no_probe_fields() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-minimal.json"),
        "--output",
        "json",
    ]);
    let body = stdout_json(&out);
    assert!(body.get("plugin_servers_unverified").is_none(), "{body}");
}

#[test]
fn a_fail_closed_failure_beside_an_unverified_fail_open_server_still_exits_3() {
    // `enrich` is bound by a fail-closed entry (absent: refused, exit 3), and
    // a second fail-open server is absent too.
    let doc = two_servers(&absent_socket(), &other_absent_socket());
    let out = probe("probe-closed-and-open.json", &doc);
    assert_eq!(out.status.code(), Some(3), "{}", stdout_json(&out));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], false);
    assert!(body.get("plugin_servers_unverified").is_none(), "{body}");
}

#[test]
fn the_probe_gives_up_on_an_unreachable_server_well_inside_its_budget() {
    let started = std::time::Instant::now();
    let out = probe("probe-fast.json", &python_doc(&absent_socket()));
    assert_eq!(out.status.code(), Some(3));
    assert!(started.elapsed() < std::time::Duration::from_secs(5));
}

// The live-server probes need the fake plugin server and `$ZAAF_INTEROP_PYTHON`
// (a Python with grpcio); run them with `--ignored`.

/// The fake plugin server (`tests/integration/plugin_servers.py`) as a child.
struct Fake {
    child: std::process::Child,
    dir: PathBuf,
    /// The event names the fake has printed, in order.
    events: std::sync::Arc<std::sync::Mutex<Vec<String>>>,
}

impl Fake {
    fn start(name: &str, plugins: &[&str]) -> Fake {
        use std::io::{BufRead, BufReader};
        use std::os::unix::fs::DirBuilderExt;
        // Short and private: a unix socket path is limited to 104 bytes.
        let dir = PathBuf::from(format!("/tmp/zaaf-probe-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::DirBuilder::new().mode(0o750).create(&dir).unwrap();
        let python = std::env::var("ZAAF_INTEROP_PYTHON")
            .expect("ZAAF_INTEROP_PYTHON points at a Python with grpcio");
        let mut command = Command::new(python);
        command
            .arg(format!(
                "{}/../../tests/integration/plugin_servers.py",
                env!("CARGO_MANIFEST_DIR")
            ))
            .arg("--socket")
            .arg(dir.join("enrich.sock"));
        for plugin in plugins {
            command.arg("--plugin").arg(plugin);
        }
        let mut child = command
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .spawn()
            .expect("the fake plugin server starts");
        let mut lines = BufReader::new(child.stdout.take().unwrap()).lines();
        let first = lines.next().expect("the fake speaks").unwrap();
        assert!(first.contains("listening"), "{first}");
        // Keep draining so the fake never blocks on a full pipe.
        let events = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
        let seen = std::sync::Arc::clone(&events);
        std::thread::spawn(move || {
            for line in lines.map_while(Result::ok) {
                if let Ok(event) = serde_json::from_str::<Value>(&line) {
                    seen.lock().unwrap().push(event["event"].to_string());
                }
            }
        });
        Fake { child, dir, events }
    }

    /// How many events of this kind the fake has printed so far.
    fn count(&self, kind: &str) -> usize {
        let wanted = json!(kind).to_string();
        self.events
            .lock()
            .unwrap()
            .iter()
            .filter(|e| **e == wanted)
            .count()
    }

    fn socket(&self) -> PathBuf {
        self.dir.join("enrich.sock")
    }
}

impl Drop for Fake {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn check_probe_plugins_passes_against_a_live_server_and_counts_it() {
    let fake = Fake::start("pass", &["add-header", "tier"]);
    let out = probe("probe-live.json", &python_doc(&fake.socket()));
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], true);
    assert_eq!(body["validation_scope"], "static+plugin_servers");
    assert_eq!(body["plugin_servers_probed"], 1);
    assert_eq!(body["plugin_servers_unverified"], 0);
    assert!(
        body.get("plugin_servers_unverified_ids").is_none(),
        "{body}"
    );
    // One `Describe`, and nothing else is called: no `Execute`.
    std::thread::sleep(std::time::Duration::from_millis(300));
    assert_eq!(fake.count("describe"), 1);
    assert_eq!(fake.count("execute"), 0);
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn check_probe_plugins_reports_a_missing_plugin_as_invalid_without_a_word_from_the_server() {
    // The server lists other plugins than the entries bind.
    let fake = Fake::start("missing", &["leak-canary-one", "leak-canary-two"]);
    let out = probe("probe-missing.json", &python_doc(&fake.socket()));
    assert_eq!(out.status.code(), Some(1), "{}", stdout_json(&out));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], false);
    assert_eq!(body["errors"][0]["code"], "PLUGIN_INVALID");
    assert_eq!(body["errors"][0]["pointer"], "/spec/plugins/0/plugin");
    assert!(!body.to_string().contains("leak-canary"), "{body}");
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn a_control_character_in_a_plugin_chosen_name_never_reaches_the_text_output() {
    // The plugin's schema requires a property whose name holds an escape
    // sequence and a newline; the config of `add-gateway-header` lacks it.
    let schema = r#"add-header={"type":"object","required":["\u001b[31mred\nline"]}"#;
    let fake = Fake::start("control", &[schema, "tier"]);
    let path = python_config("probe-control.json", &python_doc(&fake.socket()));
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--probe-plugins",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let stderr = String::from_utf8(out.stderr).unwrap();
    assert!(
        stderr.contains("error[PLUGIN_INVALID] /spec/plugins/0/config/\\u{1b}[31mred\\u{a}line"),
        "{stderr}"
    );
    assert!(
        !stderr.contains('\u{1b}'),
        "no escape character in the output: {stderr:?}"
    );
    let errors = stderr.lines().filter(|l| l.starts_with("error[")).count();
    assert_eq!(errors, 1, "{stderr:?}");
}

/// The example with a second server for `tier-enrich`; `first` serves
/// `add-gateway-header`, `second` serves `tier-enrich`.
fn two_servers(first: &Path, second: &Path) -> Value {
    let mut doc = python_doc(first);
    let mut other = doc["spec"]["plugin_servers"][0].clone();
    other["id"] = json!("second");
    other["socket_path"] = json!(second.to_string_lossy());
    doc["spec"]["plugin_servers"]
        .as_array_mut()
        .unwrap()
        .push(other);
    doc["spec"]["plugins"][1]["server"] = json!("second");
    doc
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn every_bound_server_is_probed_not_only_the_first() {
    let first = Fake::start("first", &["add-header"]);
    // The second server is bound by a fail-closed entry and absent.
    let mut doc = two_servers(&first.socket(), &absent_socket());
    doc["spec"]["plugins"][1]["failure_mode"] = json!("closed");
    let out = probe("probe-second-absent.json", &doc);
    assert_eq!(out.status.code(), Some(3), "{}", stdout_json(&out));
    assert_eq!(
        stdout_json(&out)["errors"][0]["pointer"],
        "/spec/plugin_servers/1/socket_path"
    );
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn two_live_servers_are_both_counted() {
    let first = Fake::start("count-a", &["add-header"]);
    let second = Fake::start("count-b", &["tier"]);
    let out = probe(
        "probe-two.json",
        &two_servers(&first.socket(), &second.socket()),
    );
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    assert_eq!(stdout_json(&out)["plugin_servers_probed"], 2);
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn an_unbound_absent_server_beside_a_live_bound_one_is_not_probed() {
    let live = Fake::start("bound", &["add-header", "tier"]);
    let mut doc = python_doc(&live.socket());
    let mut idle = doc["spec"]["plugin_servers"][0].clone();
    idle["id"] = json!("idle");
    idle["socket_path"] = json!(absent_socket().to_string_lossy());
    doc["spec"]["plugin_servers"]
        .as_array_mut()
        .unwrap()
        .push(idle);
    let out = probe("probe-idle.json", &doc);
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    assert_eq!(stdout_json(&out)["plugin_servers_probed"], 1);
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn only_the_server_that_failed_open_is_listed_as_unverified() {
    let live = Fake::start("mixed", &["add-header"]);
    // `second` serves the fail-open `tier-enrich` and is absent.
    let doc = two_servers(&live.socket(), &absent_socket());
    let out = probe("probe-mixed.json", &doc);
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    let body = stdout_json(&out);
    assert_eq!(body["plugin_servers_probed"], 2);
    assert_eq!(body["plugin_servers_unverified"], 1);
    assert_eq!(body["plugin_servers_unverified_ids"], json!(["second"]));
}

#[test]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
fn a_fail_open_entry_whose_plugin_the_server_lacks_is_unverified_not_refused() {
    let first = Fake::start("lacks-a", &["add-header"]);
    // `second` answers, but does not list the plugin `tier-enrich` binds.
    let second = Fake::start("lacks-b", &["something-else"]);
    let out = probe(
        "probe-lacks.json",
        &two_servers(&first.socket(), &second.socket()),
    );
    assert_eq!(out.status.code(), Some(0), "{}", stdout_json(&out));
    let body = stdout_json(&out);
    assert_eq!(body["plugin_servers_unverified_ids"], json!(["second"]));
    assert!(!body.to_string().contains("something-else"), "{body}");
}

fn explain_cache(headers: &[&str], path: &str, output: &str) -> Output {
    let config = example("gateway-cache.json");
    let mut args = vec![
        "explain",
        "--config",
        &config,
        "--host",
        "api.localhost",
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
fn explain_says_a_plain_request_would_be_looked_up_in_the_cache() {
    let out = explain_cache(&[], "/api/items", "text");
    assert_eq!(out.status.code(), Some(0));
    let text = String::from_utf8_lossy(&out.stdout);
    assert!(
        text.contains("cache: the request would be looked up (policy `catalog-cache`)"),
        "{text}"
    );

    let body = stdout_json(&explain_cache(&[], "/api/items", "json"));
    assert_eq!(body["cache"]["policy_id"], "catalog-cache");
    assert_eq!(body["cache"]["lookup"], true);
    assert_eq!(body["cache"]["bypass_reason"], Value::Null);
    assert_eq!(body["cache"]["default_ttl_seconds"], 60);
    assert_eq!(body["cache"]["max_ttl_seconds"], 300);
    assert_eq!(body["cache"]["vary"], json!(["accept-language"]));
}

#[test]
fn explain_names_the_reason_a_request_would_skip_the_cache() {
    let out = explain_cache(&["Authorization: x"], "/api/items", "text");
    let text = String::from_utf8_lossy(&out.stdout);
    assert!(
        text.contains("cache: the request would not use the cache, authorization"),
        "{text}"
    );

    let body = stdout_json(&explain_cache(&["Authorization: x"], "/api/items", "json"));
    assert_eq!(body["cache"]["lookup"], false);
    assert_eq!(body["cache"]["bypass_reason"], "authorization");

    let body = stdout_json(&explain_cache(&["Range: bytes=0-9"], "/api/items", "json"));
    assert_eq!(body["cache"]["lookup"], false);
    assert_eq!(body["cache"]["bypass_reason"], "range");
}

#[test]
fn explain_shows_no_cache_block_for_a_route_without_a_cache_policy() {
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
    ]);
    assert!(!String::from_utf8_lossy(&out.stdout).contains("cache:"));
}

#[test]
fn check_warns_that_references_cannot_be_resolved_offline() {
    let doc = json!({
        "apiVersion": "gateway.example.org/v1alpha1",
        "kind": "GatewayConfig",
        "metadata": { "name": "refs" },
        "spec": {
            "listeners": [{ "id": "https", "address": "127.0.0.1:8443", "protocol": "HTTPS", "http2": false,
                            "tls": { "certificate_ref": "edge-cert", "private_key_ref": "edge-key" },
                            "client_auth": { "ca_ref": "client-ca" } }],
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090", "log_level": "info" },
            "limits": { "max_in_flight": 1024, "max_header_bytes": 32768, "max_body_bytes": 16777216 },
            "timeouts": { "connect_ms": 1000, "upstream_header_ms": 5000, "idle_ms": 60000, "total_ms": 30000 },
            "backends": [{ "id": "echo", "protocol": "HTTP1", "load_balancing": "round_robin",
                           "endpoints": [{ "address": "127.0.0.1:9000", "weight": 1 }], "tls": { "enabled": false } }],
            "routes": [{ "id": "r", "listener_id": "https", "hostnames": ["api.localhost"],
                         "matches": [{ "path": { "type": "PathPrefix", "value": "/" }, "methods": ["GET"] }],
                         "action": { "type": "forward", "backend_refs": [{ "backend_id": "echo", "weight": 1 }] },
                         "policy_ids": [], "plugin_ids": [] }],
            "policies": [], "plugins": []
        }
    });
    let path = temp_file("refs.json", &serde_json::to_vec(&doc).unwrap());
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], json!(true));
    let warnings = body["warnings"].as_array().unwrap();
    let pointers: Vec<&str> = warnings
        .iter()
        .map(|w| w["pointer"].as_str().unwrap())
        .collect();
    assert_eq!(
        pointers,
        [
            "/spec/listeners/0/tls/certificate_ref",
            "/spec/listeners/0/tls/private_key_ref",
            "/spec/listeners/0/client_auth/ca_ref"
        ]
    );
    assert!(
        warnings
            .iter()
            .all(|w| w["code"] == "SECRET_REF_UNRESOLVED")
    );
}

#[test]
fn check_warns_about_a_jwt_route_without_authorization_and_still_exits_zero() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-jwt.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], true);
    let warnings = body["warnings"].as_array().unwrap();
    assert_eq!(warnings.len(), 1);
    assert_eq!(warnings[0]["code"], "AUTHORIZATION_NOT_BOUND");
    assert_eq!(warnings[0]["pointer"], "/spec/routes/0/policy_ids");

    let text = gatewayd(&["check", "--config", &example("gateway-jwt.json")]);
    assert_eq!(text.status.code(), Some(0));
    let stderr = String::from_utf8_lossy(&text.stderr);
    assert!(
        stderr.contains("warning: AUTHORIZATION_NOT_BOUND /spec/routes/0/policy_ids"),
        "{stderr}"
    );
    assert!(!String::from_utf8_lossy(&text.stdout).contains("AUTHORIZATION_NOT_BOUND"));
}

#[test]
fn check_accepts_a_key_document_and_warns_about_accept_last_known() {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    doc["spec"]["credential_sets"] = json!([
        {"id": "partners", "kind": "api_key", "when_stale": "accept_last_known"}
    ]);
    doc["spec"]["policies"] = json!([
        {"id": "key", "kind": "api_key", "credential_set": "partners", "allow_any_authenticated": true}
    ]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["key"]);
    let path = temp_file("check-keys.json", &serde_json::to_vec(&doc).unwrap());
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], true);
    let warnings = body["warnings"].as_array().unwrap();
    assert_eq!(warnings.len(), 1);
    assert_eq!(warnings[0]["code"], "CREDENTIAL_STALE_ACCEPT");
    assert_eq!(warnings[0]["pointer"], "/spec/credential_sets/0/when_stale");
}

#[test]
fn check_without_a_finding_prints_no_warnings_key() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway.json"),
        "--output",
        "json",
    ]);
    assert!(stdout_json(&out).get("warnings").is_none());
}

#[test]
fn check_refuses_an_authorization_rule_the_jwt_policy_cannot_feed() {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-jwt.json")).unwrap()).unwrap();
    doc["spec"]["policies"].as_array_mut().unwrap().push(json!({
        "id": "scopes", "kind": "authorization", "deny": { "scopes_any": ["blocked"] }
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["jwt-orders", "scopes"]);
    let path = temp_file("authorization-dead-rule.json", doc.to_string().as_bytes());
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let body = stdout_json(&out);
    assert_eq!(body["errors"][0]["code"], "MISSING_DEPENDENCY");
    assert_eq!(body["errors"][0]["pointer"], "/spec/routes/0/policy_ids/1");
}

/// `gateway.json` with an API key policy and an authorization policy on its
/// route.
fn key_document() -> PathBuf {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway.json")).unwrap()).unwrap();
    doc["spec"]["credential_sets"] = json!([{"id": "partners", "kind": "api_key"}]);
    let policies = doc["spec"]["policies"].as_array_mut().unwrap();
    policies.push(json!({
        "id": "partner-key", "kind": "api_key", "credential_set": "partners", "header": "x-partner-key"
    }));
    policies.push(json!({
        "id": "partner-authz", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["ip-limit", "partner-key", "partner-authz"]);
    temp_file("explain-key.json", &serde_json::to_vec(&doc).unwrap())
}

#[test]
fn explain_lists_a_client_certificate_policy_beside_an_api_key_policy() {
    let mut doc: Value = serde_json::from_slice(&std::fs::read(key_document()).unwrap()).unwrap();
    let listener = &mut doc["spec"]["listeners"][0];
    listener["protocol"] = json!("HTTPS");
    listener["tls"] = json!({
        "certificate_file": "/etc/gateway/tls/server.pem",
        "private_key_file": "/etc/gateway/tls/server.key"
    });
    listener["client_auth"] = json!({"ca_file": "/etc/gateway/tls/clients.pem"});
    doc["spec"]["policies"].as_array_mut().unwrap().push(json!({
        "id": "partner-mtls", "kind": "client_cert",
        "mappings": [{"san_uri": "spiffe://acme/orders", "consumer": "orders", "scopes": ["orders:read"]}]
    }));
    doc["spec"]["routes"][0]["policy_ids"] =
        json!(["ip-limit", "partner-key", "partner-mtls", "partner-authz"]);
    let path = temp_file("explain-key-cert.json", &serde_json::to_vec(&doc).unwrap());
    let args = [
        "explain",
        "--config",
        path.to_str().unwrap(),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
    ];
    let out = gatewayd(&[&args[..], &["--output", "json"]].concat());
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stdout)
    );
    assert_eq!(
        stdout_json(&out)["authentication"]["authenticators"],
        json!([
            {
                "policy_id": "partner-key", "method": "api_key", "header": "x-partner-key",
                "credential_set": "partners", "forward_credential": false
            },
            {"policy_id": "partner-mtls", "method": "client_cert"}
        ])
    );
    let text = String::from_utf8_lossy(&gatewayd(&args).stdout).to_string();
    assert!(
        text.contains("authentication: client certificate `partner-mtls`"),
        "{text}"
    );
}

/// `gateway.json` with an introspection policy (and an authorization policy)
/// on its route; `client_auth` is the policy's own block. Each test passes its own
/// file name, because tests run in parallel and share the temporary directory.
fn introspection_document(file_name: &str, client_auth: Value) -> PathBuf {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway.json")).unwrap()).unwrap();
    let policies = doc["spec"]["policies"].as_array_mut().unwrap();
    policies.push(json!({
        "id": "partner-idp", "kind": "introspection",
        "endpoint": "https://idp.example.test/introspect",
        "issuer": "https://idp.example.test", "audience": "orders",
        "client_auth": client_auth, "identity": {}
    }));
    policies.push(json!({
        "id": "partner-authz", "kind": "authorization", "require": {"scopes_any": ["orders:read"]}
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["ip-limit", "partner-idp", "partner-authz"]);
    temp_file(file_name, &serde_json::to_vec(&doc).unwrap())
}

#[test]
fn explain_names_an_introspection_policy_as_such_and_not_as_a_jwt_policy() {
    let path = introspection_document(
        "introspection-explain.json",
        json!({"type": "client_secret_basic", "client_id": "gateway",
               "client_secret_ref": "idp-client-secret"}),
    );
    let args = [
        "explain",
        "--config",
        path.to_str().unwrap(),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
    ];
    let out = gatewayd(&[&args[..], &["--output", "json"]].concat());
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stdout)
    );
    assert_eq!(
        stdout_json(&out)["authentication"],
        json!({
            "authenticators": [{"policy_id": "partner-idp", "method": "introspection"}],
            "authorization_policy_ids": ["partner-authz"]
        })
    );
    let text = String::from_utf8_lossy(&gatewayd(&args).stdout).to_string();
    assert!(
        text.contains("authentication: token introspection `partner-idp`"),
        "{text}"
    );
    assert!(!text.contains("JWT"), "{text}");
    // Never a secret reference, and never a value.
    assert!(!text.contains("idp-client-secret"), "{text}");
}

#[test]
fn check_reports_the_secret_references_of_an_introspection_policy_as_unresolved() {
    for (client_auth, pointer) in [
        (
            json!({"type": "client_secret_basic", "client_id": "gateway",
                   "client_secret_ref": "idp-client-secret"}),
            "/spec/policies/1/client_auth/client_secret_ref",
        ),
        (
            json!({"type": "bearer", "token_ref": "idp-token"}),
            "/spec/policies/1/client_auth/token_ref",
        ),
    ] {
        let path = introspection_document("introspection-check.json", client_auth);
        let out = gatewayd(&[
            "check",
            "--config",
            path.to_str().unwrap(),
            "--output",
            "json",
        ]);
        assert_eq!(out.status.code(), Some(0));
        let body = stdout_json(&out);
        let unresolved: Vec<&Value> = body["warnings"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|w| w["code"] == "SECRET_REF_UNRESOLVED")
            .collect();
        assert_eq!(unresolved.len(), 1, "{body}");
        assert_eq!(unresolved[0]["pointer"], pointer);
        assert!(
            unresolved[0]["message"]
                .as_str()
                .unwrap()
                .starts_with("the secret is resolved when the revision is published"),
        );
    }
}

#[test]
fn explain_names_the_key_set_of_a_client_certificate_policy_that_has_one() {
    let mut doc: Value = serde_json::from_slice(&std::fs::read(key_document()).unwrap()).unwrap();
    let listener = &mut doc["spec"]["listeners"][0];
    listener["protocol"] = json!("HTTPS");
    listener["tls"] = json!({
        "certificate_file": "/etc/gateway/tls/server.pem",
        "private_key_file": "/etc/gateway/tls/server.key"
    });
    listener["client_auth"] = json!({"ca_file": "/etc/gateway/tls/clients.pem"});
    doc["spec"]["credential_sets"]
        .as_array_mut()
        .unwrap()
        .push(json!({"id": "partner-certs", "kind": "client_cert"}));
    doc["spec"]["policies"].as_array_mut().unwrap().push(json!({
        "id": "partner-mtls", "kind": "client_cert", "credential_set": "partner-certs"
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["ip-limit", "partner-mtls", "partner-authz"]);
    let path = temp_file("explain-cert-set.json", &serde_json::to_vec(&doc).unwrap());
    let args = [
        "explain",
        "--config",
        path.to_str().unwrap(),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
    ];
    let out = gatewayd(&[&args[..], &["--output", "json"]].concat());
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stdout)
    );
    assert_eq!(
        stdout_json(&out)["authentication"]["authenticators"],
        json!([{
            "policy_id": "partner-mtls", "method": "client_cert",
            "credential_set": "partner-certs"
        }])
    );
    let text = String::from_utf8_lossy(&gatewayd(&args).stdout).to_string();
    assert!(
        text.contains(
            "authentication: client certificate `partner-mtls` (key set `partner-certs`)"
        ),
        "{text}"
    );
}

#[test]
fn explain_names_the_authenticators_and_the_key_set_but_no_value() {
    let path = key_document();
    let out = gatewayd(&[
        "explain",
        "--config",
        path.to_str().unwrap(),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
        "--output",
        "json",
    ]);
    assert_eq!(
        out.status.code(),
        Some(0),
        "{}",
        String::from_utf8_lossy(&out.stdout)
    );
    assert_eq!(
        stdout_json(&out)["authentication"],
        json!({
            "authenticators": [{
                "policy_id": "partner-key", "method": "api_key", "header": "x-partner-key",
                "credential_set": "partners", "forward_credential": false
            }],
            "authorization_policy_ids": ["partner-authz"]
        })
    );
    let text = gatewayd(&[
        "explain",
        "--config",
        path.to_str().unwrap(),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
    ]);
    let text = String::from_utf8_lossy(&text.stdout).to_string();
    assert!(
        text.contains(
            "authentication: API key `partner-key` in header `x-partner-key` (key set `partners`)"
        ),
        "{text}"
    );
    assert!(text.contains("authorization: partner-authz"), "{text}");
}
