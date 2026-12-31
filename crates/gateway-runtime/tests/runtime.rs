use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{
    ENDPOINT_UNRESOLVED, FlushOutcome, METRICS_EXPOSED, NOT_ENFORCED, PLUGIN_PAYLOAD_RISK,
    PLUGIN_SERVER_CAPACITY, Snapshot, SnapshotStore, StaleGeneration, admin_warnings, cache_status,
    explain_cache, flush_cache, register_cache_metrics, startup_warnings, telemetry_warnings,
    unavailable_capabilities,
};
use serde_json::{Value, json};

fn example(name: &str) -> Value {
    let path = format!(
        "{}/../../examples/standalone/{name}",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

fn pointers(problems: &[gateway_config::Problem]) -> Vec<&str> {
    problems.iter().map(|p| p.pointer.as_str()).collect()
}

#[test]
fn minimal_example_is_servable() {
    assert!(unavailable_capabilities(&compile(&example("gateway-minimal.json"))).is_empty());
}

#[test]
fn every_example_is_servable() {
    for name in [
        "gateway.json",
        "gateway-minimal.json",
        "gateway-jwt.json",
        "gateway-lua.json",
        "gateway-health.json",
        "gateway-edge.json",
        "gateway-versioning.json",
        "gateway-python.json",
        "gateway-cache.json",
    ] {
        let unavailable = unavailable_capabilities(&compile(&example(name)));
        assert!(
            unavailable.is_empty(),
            "{name}: {:?}",
            pointers(&unavailable)
        );
    }
}

#[test]
fn plugins_on_routes_are_servable_and_only_unbound_plugins_warn() {
    let mut doc = example("gateway-lua.json");
    let config = compile(&doc);
    assert!(unavailable_capabilities(&config).is_empty());
    assert!(!pointers(&startup_warnings(&config)).contains(&"/spec/plugins/0"));

    doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
    let unbound = startup_warnings(&compile(&doc));
    assert!(pointers(&unbound).contains(&"/spec/plugins/0"));
}

#[test]
fn bound_policies_are_prepared_and_unbound_ones_warned() {
    let mut doc = example("gateway-jwt.json");
    let mut spare = doc["spec"]["policies"][0].clone();
    spare["id"] = json!("spare-jwt");
    doc["spec"]["policies"].as_array_mut().unwrap().push(spare);
    let config = compile(&doc);
    let warnings = startup_warnings(&config);
    assert!(pointers(&warnings).contains(&"/spec/policies/2"));
    assert!(!pointers(&warnings).contains(&"/spec/policies/0"));
    let snapshot = Snapshot::prepare(config, 1).unwrap();
    let sources: Vec<String> = snapshot
        .policies()
        .jwks_sources()
        .into_iter()
        .map(|s| s.policy_id)
        .collect();
    assert_eq!(sources, ["jwt-orders"]);
    assert!(snapshot.policies().fingerprint("ip-limit").is_some());
    assert!(snapshot.policies().fingerprint("spare-jwt").is_none());
}

#[test]
fn https_listeners_and_upstream_tls_are_servable() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true, "server_name": "echo.internal" });
    assert!(unavailable_capabilities(&compile(&doc)).is_empty());
}

#[test]
fn tls_block_on_an_http_listener_is_reported_not_enforced() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    let warnings = startup_warnings(&compile(&doc));
    assert!(pointers(&warnings).contains(&"/spec/listeners/0/tls"));
}

#[test]
fn a_standalone_gateway_refuses_references_and_a_managed_one_accepts_them() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    let config = compile(&doc);
    let refused =
        gateway_runtime::unavailable_capabilities_in(&config, gateway_runtime::Mode::Standalone);
    assert_eq!(refused.len(), 1);
    assert_eq!(refused[0].code, gateway_runtime::CAPABILITY_UNAVAILABLE);
    assert_eq!(refused[0].pointer, "/spec/listeners/0/tls/certificate_ref");
    assert!(
        gateway_runtime::unavailable_capabilities_in(&config, gateway_runtime::Mode::Managed)
            .is_empty()
    );
    assert_eq!(gateway_runtime::unavailable_capabilities(&config).len(), 1);
}

#[test]
fn a_private_key_file_is_noted_for_a_managed_node_and_a_reference_is_not() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "/etc/gw/cert.pem", "private_key_file": "/etc/gw/key.pem" });
    let warnings = gateway_runtime::managed_warnings(&compile(&doc));
    assert_eq!(warnings.len(), 1);
    assert_eq!(
        warnings[0].code,
        gateway_runtime::TLS_KEY_FILE_IN_MANAGED_MODE
    );
    assert_eq!(
        warnings[0].pointer,
        "/spec/listeners/0/tls/private_key_file"
    );
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    assert!(gateway_runtime::managed_warnings(&compile(&doc)).is_empty());
}

#[test]
fn http2_backends_are_servable() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["backends"][0]["protocol"] = json!("HTTP2");
    assert!(unavailable_capabilities(&compile(&doc)).is_empty());
}

#[test]
fn warnings_name_every_unapplied_setting() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["timeouts"]["total_ms"] = json!(30000);
    doc["spec"]["routes"][0]["total_timeout_ms"] = json!(1000);
    doc["spec"]["policies"] = json!([{
        "id": "unused", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 1, "key": "client_ip"
    }]);
    let warnings = startup_warnings(&compile(&doc));
    assert!(warnings.iter().all(|w| w.code == NOT_ENFORCED));
    assert_eq!(pointers(&warnings), ["/spec/policies/0"]);
}

#[test]
fn warnings_are_split_by_owner() {
    let doc = example("gateway-minimal.json");
    let config = compile(&doc);
    assert!(admin_warnings(&config).is_empty());
    assert!(telemetry_warnings(&config).is_empty());
}

#[test]
fn a_metrics_endpoint_off_loopback_is_flagged() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["telemetry"]["metrics_address"] = json!("0.0.0.0:9090");
    let warnings = telemetry_warnings(&compile(&doc));
    assert_eq!(warnings.len(), 1);
    assert_eq!(warnings[0].code, METRICS_EXPOSED);
    assert_eq!(warnings[0].pointer, "/spec/telemetry/metrics_address");
}

#[test]
fn snapshot_picks_endpoints_round_robin_by_weight() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["backends"][0]["endpoints"] = json!([
        { "address": "127.0.0.1:9001", "weight": 1 },
        { "address": "127.0.0.1:9002", "weight": 1 }
    ]);
    let snapshot = Snapshot::prepare(compile(&doc), 1).unwrap();
    let route = &snapshot.config().routes[0];
    let ports: Vec<u16> = (0..4)
        .map(|_| snapshot.pick(route).unwrap().address.port())
        .collect();
    assert_eq!(ports, [9001, 9002, 9001, 9002]);
    assert_eq!(snapshot.pick(route).unwrap().backend.id, "echo");
}

#[test]
fn snapshot_splits_between_backends_by_route_weight() {
    let mut doc = example("gateway-minimal.json");
    let mut second = doc["spec"]["backends"][0].clone();
    second["id"] = json!("other");
    second["endpoints"][0]["address"] = json!("127.0.0.1:9100");
    doc["spec"]["backends"].as_array_mut().unwrap().push(second);
    doc["spec"]["routes"][0]["action"]["backend_refs"] = json!([
        { "backend_id": "echo", "weight": 3 },
        { "backend_id": "other", "weight": 1 }
    ]);
    let snapshot = Snapshot::prepare(compile(&doc), 1).unwrap();
    let route = &snapshot.config().routes[0];
    let ids: Vec<&str> = (0..4)
        .map(|_| snapshot.pick(route).unwrap().backend.id.as_str())
        .collect();
    assert_eq!(ids, ["echo", "echo", "echo", "other"]);
}

#[test]
fn unresolvable_endpoint_fails_prepare() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("does-not-exist.invalid:80");
    let problem = Snapshot::prepare(compile(&doc), 1).unwrap_err();
    assert_eq!(problem.code, ENDPOINT_UNRESOLVED);
    assert_eq!(problem.pointer, "/spec/backends/0/endpoints/0/address");
}

#[test]
fn store_only_moves_generations_forward() {
    let config = compile(&example("gateway-minimal.json"));
    let store = SnapshotStore::new(Snapshot::prepare(config.clone(), 1).unwrap());
    let pinned = store.load();
    store
        .publish(Snapshot::prepare(config.clone(), 2).unwrap())
        .unwrap();
    assert_eq!(store.load().generation(), 2);
    assert_eq!(pinned.generation(), 1, "a pinned snapshot is never mutated");
    assert_eq!(
        store
            .publish(Snapshot::prepare(config, 2).unwrap())
            .unwrap_err(),
        StaleGeneration {
            active: 2,
            offered: 2
        }
    );
}

// --- C4b: Python plugins are served, so nothing is refused for them -------

fn codes_and_pointers(problems: &[gateway_config::Problem]) -> Vec<(&str, &str)> {
    problems
        .iter()
        .map(|p| (p.code, p.pointer.as_str()))
        .collect()
}

#[test]
fn a_bound_python_plugin_is_not_a_capability_problem() {
    // The runtime calls plugin servers since C4b; a server that cannot be
    // reached is `PythonSet::prepare`'s problem, not a refusal of the document.
    let config = compile(&example("gateway-python.json"));
    assert!(unavailable_capabilities(&config).is_empty());
}

#[test]
fn an_unbound_python_entry_only_warns() {
    let mut doc = example("gateway-python.json");
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
    let config = compile(&doc);
    assert!(unavailable_capabilities(&config).is_empty());
    // The entry no route binds is not loaded, so it only warns.
    let warnings = startup_warnings(&config);
    assert_eq!(
        codes_and_pointers(&warnings)
            .into_iter()
            .filter(|(_, pointer)| *pointer == "/spec/plugins/0")
            .collect::<Vec<_>>(),
        [(NOT_ENFORCED, "/spec/plugins/0")]
    );

    doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
    let unbound = compile(&doc);
    assert!(unavailable_capabilities(&unbound).is_empty());
    let warned = startup_warnings(&unbound);
    assert!(pointers(&warned).contains(&"/spec/plugins/0"));
    assert!(pointers(&warned).contains(&"/spec/plugins/1"));
}

#[test]
fn a_lua_plugin_beside_python_ones_is_still_served() {
    let mut doc = example("gateway-python.json");
    let lua = example("gateway-lua.json");
    let mut lua_entry = lua["spec"]["plugins"][0].clone();
    lua_entry["id"] = json!("lua-header");
    // First, so that a Python entry's index in `spec.plugins` differs from its
    // index among the Python entries.
    doc["spec"]["plugins"]
        .as_array_mut()
        .unwrap()
        .insert(0, lua_entry);
    doc["spec"]["plugin_root"] = lua["spec"]["plugin_root"].clone();
    doc["spec"]["lua_executor"] = lua["spec"]["lua_executor"].clone();
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["lua-header", "tier-enrich"]);
    let config = compile(&doc);
    // Nothing is refused: the Lua entry (index 0) and the bound Python entry
    // (index 2) are both served; the unbound Python entry (index 1) only warns.
    assert!(unavailable_capabilities(&config).is_empty());
    let warnings = startup_warnings(&config);
    assert!(pointers(&warnings).contains(&"/spec/plugins/1"));
    assert!(!pointers(&warnings).contains(&"/spec/plugins/0"));

    // A Lua plugin alone is refused for nothing.
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["lua-header"]);
    assert!(unavailable_capabilities(&compile(&doc)).is_empty());
}

#[test]
fn a_lua_only_configuration_gets_no_python_warning_and_no_refusal() {
    for name in [
        "gateway-minimal.json",
        "gateway-lua.json",
        "gateway-edge.json",
        "gateway-jwt.json",
        "gateway-health.json",
        "gateway-dev.json",
        "gateway.json",
    ] {
        let config = compile(&example(name));
        assert!(unavailable_capabilities(&config).is_empty(), "{name}");
        for warning in startup_warnings(&config) {
            assert!(
                warning.code != PLUGIN_SERVER_CAPACITY
                    && warning.code != PLUGIN_PAYLOAD_RISK
                    && !warning.pointer.starts_with("/spec/plugin_servers"),
                "{name}: {} {}",
                warning.code,
                warning.pointer
            );
        }
    }
    // Pinned exactly for the example that binds a Lua plugin.
    assert!(startup_warnings(&compile(&example("gateway-lua.json"))).is_empty());
}

#[test]
fn a_plugin_server_no_entry_names_is_reported_not_enforced() {
    let mut doc = example("gateway-python.json");
    doc["spec"]["plugin_servers"]
        .as_array_mut()
        .unwrap()
        .push(json!({ "id": "spare", "socket_path": "/run/gateway-plugin/spare.sock" }));
    let warnings = startup_warnings(&compile(&doc));
    let spare: Vec<_> = warnings
        .iter()
        .filter(|w| w.pointer == "/spec/plugin_servers/1")
        .collect();
    assert_eq!(spare.len(), 1);
    assert_eq!(spare[0].code, NOT_ENFORCED);
    assert_eq!(spare[0].message, "plugin server is not used");
    assert!(!pointers(&warnings).contains(&"/spec/plugin_servers/0"));
}

#[test]
fn a_server_that_can_outgrow_the_global_in_flight_limit_is_warned() {
    let mut doc = example("gateway-python.json");
    // 64 + 128 = 192 fits under 1024; 192 over a limit of 191 does not.
    doc["spec"]["limits"]["max_in_flight"] = json!(191);
    let warnings = startup_warnings(&compile(&doc));
    let capacity: Vec<_> = warnings
        .iter()
        .filter(|w| w.code == PLUGIN_SERVER_CAPACITY)
        .collect();
    assert_eq!(capacity.len(), 1);
    assert_eq!(capacity[0].pointer, "/spec/plugin_servers/0/max_in_flight");
    doc["spec"]["limits"]["max_in_flight"] = json!(192);
    assert!(
        startup_warnings(&compile(&doc))
            .iter()
            .all(|w| w.code != PLUGIN_SERVER_CAPACITY)
    );
}

#[test]
fn a_server_too_small_for_the_binding_worst_case_is_warned() {
    let mut doc = example("gateway-python.json");
    // tier-enrich reads one header: 4096 + config + (12 + 4096) bytes at worst.
    doc["spec"]["plugin_servers"][0]["max_request_bytes"] = json!(8000);
    let warnings = startup_warnings(&compile(&doc));
    let risk: Vec<_> = warnings
        .iter()
        .filter(|w| w.code == PLUGIN_PAYLOAD_RISK)
        .collect();
    assert_eq!(pointers_of(&risk), ["/spec/plugins/1"]);
    doc["spec"]["plugin_servers"][0]["max_request_bytes"] = json!(8300);
    assert!(
        startup_warnings(&compile(&doc))
            .iter()
            .all(|w| w.code != PLUGIN_PAYLOAD_RISK)
    );
    // The boundary: the exact worst case fits, one byte less does not.
    let worst = compile(&doc)
        .python_plugin("tier-enrich")
        .unwrap()
        .worst_case_request_bytes();
    assert_eq!(worst, 4096 + 23 + (12 + 4096));
    doc["spec"]["plugin_servers"][0]["max_request_bytes"] = json!(worst);
    assert!(
        startup_warnings(&compile(&doc))
            .iter()
            .all(|w| w.code != PLUGIN_PAYLOAD_RISK)
    );
    doc["spec"]["plugin_servers"][0]["max_request_bytes"] = json!(worst - 1);
    assert_eq!(
        startup_warnings(&compile(&doc))
            .iter()
            .filter(|w| w.code == PLUGIN_PAYLOAD_RISK)
            .count(),
        1
    );
    // The risk is for a binding: an unbound entry is not loaded, so no risk.
    doc["spec"]["plugin_servers"][0]["max_request_bytes"] = json!(8000);
    doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
    assert!(
        startup_warnings(&compile(&doc))
            .iter()
            .all(|w| w.code != PLUGIN_PAYLOAD_RISK)
    );
}

fn pointers_of<'a>(problems: &[&'a gateway_config::Problem]) -> Vec<&'a str> {
    problems.iter().map(|p| p.pointer.as_str()).collect()
}

#[test]
fn a_jwt_route_without_authorization_warns_unless_it_says_it_is_intended() {
    use gateway_runtime::{AUTHORIZATION_NOT_BOUND, authorization_warnings};
    let mut doc = example("gateway-jwt.json");
    let config = compile(&doc);
    let warnings = authorization_warnings(&config);
    assert_eq!(
        codes_and_pointers(&warnings),
        [(AUTHORIZATION_NOT_BOUND, "/spec/routes/0/policy_ids")]
    );
    assert!(warnings[0].message.contains("jwt-orders"));
    // `serve` and a managed node print it with the other startup warnings.
    assert!(
        startup_warnings(&config)
            .iter()
            .any(|w| w.code == AUTHORIZATION_NOT_BOUND)
    );

    // Saying it is intended silences it.
    doc["spec"]["policies"][0]["allow_any_authenticated"] = json!(true);
    assert!(authorization_warnings(&compile(&doc)).is_empty());

    // So does an authorization policy on the route.
    let mut doc = example("gateway-jwt.json");
    doc["spec"]["policies"][0]["identity"] = json!({});
    doc["spec"]["policies"].as_array_mut().unwrap().push(json!({
        "id": "scopes", "kind": "authorization", "require": { "scopes_any": ["orders:read"] }
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["jwt-orders", "scopes", "ip-limit"]);
    assert!(authorization_warnings(&compile(&doc)).is_empty());

    // A policy that only denies is an authorization policy too: it silences the warning.
    let mut doc = example("gateway-jwt.json");
    doc["spec"]["policies"].as_array_mut().unwrap().push(json!({
        "id": "deny-mallory", "kind": "authorization", "deny": { "consumers_any": ["jwt:mallory"] }
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["jwt-orders", "deny-mallory", "ip-limit"]);
    assert!(authorization_warnings(&compile(&doc)).is_empty());

    // Saying it is not intended (the explicit default) still warns.
    let mut doc = example("gateway-jwt.json");
    doc["spec"]["policies"][0]["allow_any_authenticated"] = json!(false);
    assert_eq!(
        codes_and_pointers(&authorization_warnings(&compile(&doc))),
        [(AUTHORIZATION_NOT_BOUND, "/spec/routes/0/policy_ids")]
    );

    // Each route is judged on its own, and the pointer names the route.
    let mut doc = example("gateway-jwt.json");
    let mut second = doc["spec"]["routes"][0].clone();
    second["id"] = json!("second-route");
    second["matches"][0]["path"]["value"] = json!("/other");
    doc["spec"]["routes"].as_array_mut().unwrap().push(second);
    assert_eq!(
        codes_and_pointers(&authorization_warnings(&compile(&doc))),
        [
            (AUTHORIZATION_NOT_BOUND, "/spec/routes/0/policy_ids"),
            (AUTHORIZATION_NOT_BOUND, "/spec/routes/1/policy_ids"),
        ]
    );

    // A route without a JWT policy has nothing to authorize.
    assert!(authorization_warnings(&compile(&example("gateway.json"))).is_empty());
}

#[test]
fn the_response_cache_example_is_servable_and_warns_about_nothing() {
    let config = compile(&example("gateway-cache.json"));
    assert!(unavailable_capabilities(&config).is_empty());
    assert!(
        startup_warnings(&config)
            .iter()
            .all(|p| !p.pointer.contains("response_cache") && !p.pointer.contains("/partition")),
        "{:?}",
        startup_warnings(&config)
    );
}

#[test]
fn a_partition_is_refused_for_a_managed_node_and_for_a_standalone_one() {
    let mut doc = example("gateway-jwt.json");
    doc["spec"]["response_cache_store"] = json!({});
    doc["spec"]["policies"]
        .as_array_mut()
        .unwrap()
        .push(json!({"id": "cache", "kind": "response_cache", "partition": "tenant"}));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["jwt-orders", "ip-limit", "cache"]);
    let config = compile(&doc);
    for mode in [
        gateway_runtime::Mode::Standalone,
        gateway_runtime::Mode::Managed,
    ] {
        let refused = gateway_runtime::unavailable_capabilities_in(&config, mode);
        assert_eq!(
            refused
                .iter()
                .map(|p| (p.code, p.pointer.as_str()))
                .collect::<Vec<_>>(),
            [("CAPABILITY_UNAVAILABLE", "/spec/policies/2/partition")],
            "{mode:?}"
        );
    }

    // The same document with the partition none is accepted in both modes.
    doc["spec"]["policies"][2]["partition"] = json!("none");
    let config = compile(&doc);
    for mode in [
        gateway_runtime::Mode::Standalone,
        gateway_runtime::Mode::Managed,
    ] {
        assert!(gateway_runtime::unavailable_capabilities_in(&config, mode).is_empty());
    }
}

#[test]
fn a_partition_is_refused_and_unreachable_cache_settings_warn() {
    // Partitions by identity wait for E2.
    let mut doc = example("gateway-jwt.json");
    doc["spec"]["response_cache_store"] = json!({});
    doc["spec"]["policies"]
        .as_array_mut()
        .unwrap()
        .push(json!({"id": "cache", "kind": "response_cache", "partition": "tenant"}));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["jwt-orders", "ip-limit", "cache"]);
    let problems = unavailable_capabilities(&compile(&doc));
    assert_eq!(
        problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str()))
            .collect::<Vec<_>>(),
        [("CAPABILITY_UNAVAILABLE", "/spec/policies/2/partition")]
    );

    // Credentials make every request bypass the cache while the partition is none.
    doc["spec"]["policies"][2]["partition"] = json!("none");
    let warned = startup_warnings(&compile(&doc));
    assert!(pointers(&warned).contains(&"/spec/policies/2/partition"));

    // A store no route uses.
    let mut doc = example("gateway-cache.json");
    doc["spec"]["policies"] = json!([]);
    doc["spec"]["routes"][0]["policy_ids"] = json!([]);
    let warned = startup_warnings(&compile(&doc));
    assert!(pointers(&warned).contains(&"/spec/response_cache_store"));

    // A cached route that cannot match a read.
    let mut doc = example("gateway-cache.json");
    doc["spec"]["routes"][0]["matches"][0]["methods"] = json!(["POST"]);
    let warned = startup_warnings(&compile(&doc));
    assert!(pointers(&warned).contains(&"/spec/routes/0"));
}

/// `gateway-jwt.json` with its first policy replaced by an introspection policy
/// named `idp` (a route that binds it needs `allow_any_authenticated`).
fn introspection_document() -> Value {
    let mut doc = example("gateway-jwt.json");
    doc["spec"]["policies"][0] = json!({
        "id": "idp", "kind": "introspection", "endpoint": "https://idp.example.test/introspect",
        "issuer": "https://idp.example.test", "audience": "orders",
        "client_auth": {"type": "client_secret_basic", "client_id": "gateway",
                        "client_secret_ref": "idp-client-secret"},
        "allow_any_authenticated": true
    });
    doc["spec"]["routes"][0]["policy_ids"] = json!(["idp", "ip-limit"]);
    doc
}

#[test]
fn an_introspection_route_warns_that_credentials_bypass_its_cache_like_a_jwt_route() {
    let mut doc = introspection_document();
    doc["spec"]["response_cache_store"] = json!({});
    doc["spec"]["policies"]
        .as_array_mut()
        .unwrap()
        .push(json!({"id": "cache", "kind": "response_cache", "partition": "none"}));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["idp", "ip-limit", "cache"]);
    let warned = startup_warnings(&compile(&doc));
    assert!(pointers(&warned).contains(&"/spec/policies/2/partition"));
}

#[test]
fn a_standalone_gateway_refuses_an_introspection_policy_and_a_managed_one_serves_it() {
    let config = compile(&introspection_document());
    let refused = unavailable_capabilities(&config);
    assert_eq!(
        codes_and_pointers(&refused),
        [("CAPABILITY_UNAVAILABLE", "/spec/policies/0")]
    );
    assert!(
        gateway_runtime::unavailable_capabilities_in(&config, gateway_runtime::Mode::Managed)
            .is_empty()
    );
}

fn cached_snapshot() -> Snapshot {
    Snapshot::prepare(compile(&example("gateway-cache.json")), 1).unwrap()
}

#[test]
fn status_and_flush_follow_the_routes_of_the_snapshot() {
    let cached = cached_snapshot();
    let status = cache_status(&cached).expect("a route caches");
    assert_eq!(
        (status.routes.len(), status.entries, status.bytes),
        (1, 0, 0)
    );
    assert_eq!(status.routes[0].route_id, "echo-route");
    assert_eq!(status.routes[0].policy_id, "catalog-cache");
    let body = status.to_json();
    assert_eq!(
        body.as_object().unwrap().keys().collect::<Vec<_>>(),
        [
            "bytes",
            "entries",
            "fill_bytes",
            "fills_in_flight",
            "max_entries",
            "max_total_bytes",
            "routes"
        ]
    );
    assert_eq!(body["routes"][0]["route_id"], "echo-route");
    assert!(body["max_entries"].as_u64().unwrap() > 0);

    assert_eq!(
        flush_cache(&cached, Some("missing")),
        FlushOutcome::UnknownRoute
    );
    assert_eq!(
        flush_cache(&cached, Some("echo-route")),
        FlushOutcome::Flushed {
            entries: 0,
            bytes: 0
        }
    );
    assert_eq!(
        flush_cache(&cached, None),
        FlushOutcome::Flushed {
            entries: 0,
            bytes: 0
        }
    );

    // A generation in which nothing caches has nothing to report or flush,
    // whatever an earlier generation did.
    let plain = Snapshot::prepare(compile(&example("gateway-minimal.json")), 2).unwrap();
    assert!(cache_status(&plain).is_none());
    assert_eq!(flush_cache(&plain, None), FlushOutcome::NoCache);
    assert_eq!(
        flush_cache(&plain, Some("echo-route")),
        FlushOutcome::UnknownRoute
    );
}

#[test]
fn explain_gives_the_decision_of_the_request_path() {
    let config = compile(&example("gateway-cache.json"));
    let route = &config.routes[0];
    let header = |name: &str, value: &str| vec![(name.to_string(), value.to_string())];
    let host = header("Host", "api.localhost");

    let plain = explain_cache(route, "GET", &host, "/api/items", None).unwrap();
    assert_eq!(plain.bypass, None);
    // The request path needs a host to key on; a request without a `Host`
    // header (or an authority) bypasses the cache.
    assert_eq!(
        explain_cache(route, "GET", &[], "/api/items", None)
            .unwrap()
            .bypass,
        Some("host_mismatch")
    );
    assert_eq!(plain.policy_id, "catalog-cache");
    let json = plain.to_json();
    assert_eq!(json["lookup"], true);
    assert_eq!(json["bypass_reason"], Value::Null);
    assert_eq!(json["default_ttl_seconds"], 60);
    assert_eq!(json["max_ttl_seconds"], 300);
    assert_eq!(json["vary"], json!(["accept-language"]));

    // Header names are compared in lower case, like the request path does.
    let mut credentials = host.clone();
    credentials.push(("Authorization".to_string(), "Bearer x".to_string()));
    let with_credentials = explain_cache(route, "GET", &credentials, "/api/items", None).unwrap();
    assert_eq!(with_credentials.bypass, Some("authorization"));
    assert_eq!(with_credentials.to_json()["lookup"], false);
    assert_eq!(
        explain_cache(route, "POST", &host, "/api/items", None)
            .unwrap()
            .bypass,
        Some("method")
    );
    assert_eq!(
        explain_cache(route, "GET", &host, "/api/items?access_token=1", None)
            .unwrap()
            .bypass,
        Some("query_credential")
    );

    // A policy the request path never caches for is explained the same way.
    let mut doc = example("gateway-cache.json");
    doc["spec"]["policies"][0]["partition"] = json!("tenant");
    let partitioned = compile(&doc);
    assert_eq!(
        explain_cache(&partitioned.routes[0], "GET", &host, "/api/items", None)
            .unwrap()
            .bypass,
        Some("partition_unavailable")
    );

    // A route without a cache policy has nothing to explain.
    let plain_config = compile(&example("gateway-minimal.json"));
    assert!(explain_cache(&plain_config.routes[0], "GET", &[], "/", None).is_none());
}

#[test]
fn the_cache_metrics_are_registered_once_and_follow_the_active_snapshot() {
    let metrics = gateway_telemetry::Metrics::new("test");
    let store = std::sync::Arc::new(SnapshotStore::new(cached_snapshot()));
    register_cache_metrics(&metrics, &store);
    // A second registration is refused by name and adds no second series.
    register_cache_metrics(&metrics, &store);
    let text = metrics.render();
    for family in [
        "cache_entries",
        "cache_bytes",
        "cache_limit_bytes",
        "cache_limit_entries",
        "cache_fill_bytes",
        "cache_fills_in_flight",
        "cache_route_bytes",
        "cache_evictions_total",
        "cache_verifier_mismatch_total",
    ] {
        assert_eq!(
            text.matches(&format!("# TYPE gatewayd_{family} ")).count(),
            1,
            "{family}"
        );
    }
    assert!(text.contains("gatewayd_cache_route_bytes{route=\"echo-route\"} 0"));
    for reason in ["capacity", "route_share", "sweep"] {
        assert!(
            text.contains(&format!(
                "gatewayd_cache_evictions_total{{reason=\"{reason}\"}} 0"
            )),
            "{reason}"
        );
    }

    // A reload to a configuration without a cache stops the per-route series
    // without registering anything again.
    store
        .publish(Snapshot::prepare(compile(&example("gateway-minimal.json")), 2).unwrap())
        .unwrap();
    assert!(!metrics.render().contains("gatewayd_cache_route_bytes{"));
}
