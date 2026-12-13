use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{
    ENDPOINT_UNRESOLVED, METRICS_EXPOSED, NOT_ENFORCED, Snapshot, SnapshotStore, StaleGeneration,
    admin_warnings, startup_warnings, telemetry_warnings, unavailable_capabilities,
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
    assert_eq!(
        pointers(&warnings),
        [
            "/spec/admin/socket_path",
            "/spec/timeouts/total_ms",
            "/spec/routes/0/total_timeout_ms",
            "/spec/policies/0",
        ]
    );
}

#[test]
fn warnings_are_split_by_owner() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["timeouts"]["total_ms"] = json!(30000);
    let config = compile(&doc);
    assert_eq!(
        pointers(&admin_warnings(&config)),
        ["/spec/admin/socket_path"]
    );
    assert_eq!(
        pointers(&telemetry_warnings(&config)),
        ["/spec/timeouts/total_ms"]
    );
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
        .map(|_| snapshot.pick(route).address.port())
        .collect();
    assert_eq!(ports, [9001, 9002, 9001, 9002]);
    assert_eq!(snapshot.pick(route).backend.id, "echo");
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
        .map(|_| snapshot.pick(route).backend.id.as_str())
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
