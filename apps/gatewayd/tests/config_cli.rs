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
    // The socket path in the example does not exist; a static check must not care.
    assert!(!Path::new("/run/gateway-plugin/enrich.sock").exists());
    let out = gatewayd(&["check", "--config", &example("gateway-python.json")]);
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
