//! Snapshot selection with upstream health (E3): failover across a route's
//! backends, renormalised weights, the 503 condition, and endpoint state
//! carried across reloads by key.

use std::sync::Arc;
use std::time::{Duration, Instant};

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{
    Cause, EndpointState, HealthReset, PassiveOutcome, Snapshot, UpstreamHealth,
};
use serde_json::{Value, json};

const FAIL: PassiveOutcome = PassiveOutcome::Failure(Cause::Connect);

fn minimal() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

/// Backend `id` over 127.0.0.1 `ports`, with `health` when given.
fn backend(id: &str, ports: &[u16], health: Option<Value>) -> Value {
    let endpoints: Vec<Value> = ports
        .iter()
        .map(|p| json!({ "address": format!("127.0.0.1:{p}"), "weight": 1 }))
        .collect();
    let mut b = json!({
        "id": id, "protocol": "HTTP1", "load_balancing": "round_robin",
        "endpoints": endpoints, "tls": { "enabled": false }
    });
    if let Some(health) = health {
        b["health"] = health;
    }
    b
}

/// Ejects at the first failure, for a minute.
fn passive() -> Value {
    json!({ "passive": { "consecutive_failures": 1, "ejection_ms": 60000 } })
}

/// The minimal example with `backends` and its route over `refs`.
fn doc(backends: Vec<Value>, refs: &[(&str, u64)]) -> Value {
    let mut doc = minimal();
    doc["spec"]["backends"] = json!(backends);
    let refs: Vec<Value> = refs
        .iter()
        .map(|(id, weight)| json!({ "backend_id": id, "weight": weight }))
        .collect();
    doc["spec"]["routes"][0]["action"]["backend_refs"] = json!(refs);
    doc
}

fn state(snapshot: &Snapshot, backend: usize, endpoint: usize) -> Arc<EndpointState> {
    Arc::clone(&snapshot.health().backend(backend).expect("health").states()[endpoint])
}

fn eject_all(snapshot: &Snapshot, backend: usize) {
    for s in snapshot.health().backend(backend).unwrap().states() {
        assert!(s.record_passive(FAIL, None, Instant::now()).is_some());
    }
}

fn picked(snapshot: &Snapshot, n: usize) -> Vec<String> {
    let route = &snapshot.config().routes[0];
    (0..n)
        .map(|_| {
            snapshot
                .pick(route)
                .expect("a usable upstream")
                .backend
                .id
                .clone()
        })
        .collect()
}

fn next(previous: &Snapshot, doc: &Value) -> (Snapshot, Vec<HealthReset>) {
    let (snapshot, _, resets) =
        Snapshot::prepare_after(compile(doc), previous.generation() + 1, previous).unwrap();
    (snapshot, resets)
}

fn reset(backend: &str, port: u16) -> HealthReset {
    HealthReset {
        backend: backend.into(),
        endpoint: format!("127.0.0.1:{port}"),
    }
}

#[test]
fn a_backend_without_health_has_no_selector_and_keeps_its_rotation() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![backend("plain", &[9000, 9001], None)],
            &[("plain", 1)],
        )),
        1,
    )
    .unwrap();
    assert!(s.health().backend(0).is_none());
    let route = &s.config().routes[0];
    let ports: Vec<u16> = (0..4)
        .map(|_| s.pick(route).unwrap().address.port())
        .collect();
    assert_eq!(ports, [9000, 9001, 9000, 9001]);
    assert!(s.pick(route).unwrap().ticket.is_none());
}

#[test]
fn a_backend_without_a_usable_endpoint_is_skipped_by_the_route() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("primary", &[9000, 9001], Some(passive())),
                backend("secondary", &[9002], None),
            ],
            &[("primary", 1), ("secondary", 1)],
        )),
        1,
    )
    .unwrap();
    assert!(picked(&s, 4).contains(&"primary".to_string()));
    eject_all(&s, 0);
    assert!(picked(&s, 20).iter().all(|b| b == "secondary"));
}

#[test]
fn weights_are_renormalised_over_backends_with_a_usable_endpoint() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("a", &[9000], Some(passive())),
                backend("b", &[9001], None),
                backend("c", &[9002], None),
            ],
            &[("a", 1), ("b", 1), ("c", 2)],
        )),
        1,
    )
    .unwrap();
    eject_all(&s, 0);
    let picks = picked(&s, 300);
    let count = |id: &str| picks.iter().filter(|b| *b == id).count();
    assert_eq!((count("a"), count("b"), count("c")), (0, 100, 200));
}

/// Picks per backend over `n` requests, every backend with passive health
/// and those in `down` ejected (review I1: two or more skipped).
fn shares(refs: &[(&str, u64)], down: &[&str], n: usize) -> Vec<usize> {
    let backends = refs
        .iter()
        .enumerate()
        .map(|(i, (id, _))| backend(id, &[9000 + i as u16], Some(passive())))
        .collect();
    let s = Snapshot::prepare(compile(&doc(backends, refs)), 1).unwrap();
    for (i, (id, _)) in refs.iter().enumerate() {
        if down.contains(id) {
            eject_all(&s, i);
        }
    }
    let picks = picked(&s, n);
    refs.iter()
        .map(|(id, _)| picks.iter().filter(|b| b == id).count())
        .collect()
}

#[test]
fn two_skipped_backends_of_equal_weight_leave_an_exact_split() {
    let refs = [("a", 1), ("b", 1), ("c", 1), ("d", 1)];
    assert_eq!(shares(&refs, &["a", "b"], 2400), [0, 0, 1200, 1200]);
    let refs = [("a", 1), ("b", 1), ("c", 1), ("d", 2)];
    assert_eq!(shares(&refs, &["a", "b"], 3000), [0, 0, 1000, 2000]);
}

#[test]
fn two_skipped_backends_of_unequal_weight_leave_the_renormalised_weights() {
    let refs = [("a", 4), ("b", 3), ("c", 4), ("d", 4), ("e", 1)];
    assert_eq!(shares(&refs, &["a", "c"], 9600), [0, 3600, 0, 4800, 1200]);
    // Exact over every whole rotation, not only in the long run.
    assert_eq!(shares(&refs, &["a", "c"], 16), [0, 6, 0, 8, 2]);
}

#[test]
fn one_skipped_backend_keeps_the_others_one_to_two() {
    assert_eq!(
        shares(&[("a", 1), ("b", 1), ("c", 2)], &["a"], 300),
        [0, 100, 200]
    );
}

#[test]
fn no_healthy_upstream_only_when_every_backend_of_the_route_is_down() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("primary", &[9000], Some(passive())),
                backend("secondary", &[9001], Some(passive())),
            ],
            &[("primary", 1), ("secondary", 1)],
        )),
        1,
    )
    .unwrap();
    let route = &s.config().routes[0];
    eject_all(&s, 0);
    assert_eq!(s.pick(route).unwrap().backend.id, "secondary");
    eject_all(&s, 1);
    let refused = s.pick(route).unwrap_err();
    assert!(["primary", "secondary"].contains(&refused.backend.id.as_str()));
}

#[test]
fn an_unchanged_key_carries_the_endpoint_state_across_a_reload() {
    let first_doc = doc(
        vec![backend("pool", &[9000, 9001], Some(passive()))],
        &[("pool", 1)],
    );
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    assert!(
        state(&first, 0, 0)
            .record_passive(FAIL, None, Instant::now())
            .is_some()
    );
    // An endpoint weight and a route path are not part of the key.
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["endpoints"][1]["weight"] = json!(5);
    changed["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
    let (second, resets) = next(&first, &changed);
    assert!(resets.is_empty());
    assert!(Arc::ptr_eq(&state(&first, 0, 0), &state(&second, 0, 0)));
    assert!(Arc::ptr_eq(&state(&first, 0, 1), &state(&second, 0, 1)));
    assert_eq!(
        second
            .health()
            .backend(0)
            .unwrap()
            .status(Instant::now())
            .ejected,
        1
    );
    assert!(picked(&second, 6).iter().all(|b| b == "pool"));
}

#[test]
fn a_changed_health_block_resets_every_endpoint_of_the_backend() {
    let first_doc = doc(
        vec![backend("pool", &[9000, 9001], Some(passive()))],
        &[("pool", 1)],
    );
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    assert!(
        state(&first, 0, 0)
            .record_passive(FAIL, None, Instant::now())
            .is_some()
    );
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["health"]["passive"]["ejection_ms"] = json!(59000);
    let (second, resets) = next(&first, &changed);
    assert_eq!(resets, [reset("pool", 9000), reset("pool", 9001)]);
    assert!(!Arc::ptr_eq(&state(&first, 0, 0), &state(&second, 0, 0)));
    assert_eq!(
        second
            .health()
            .backend(0)
            .unwrap()
            .status(Instant::now())
            .healthy,
        2
    );
}

#[test]
fn a_changed_address_is_a_new_endpoint_and_a_reset() {
    let first_doc = doc(
        vec![backend("pool", &[9000, 9001], Some(passive()))],
        &[("pool", 1)],
    );
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["endpoints"][1]["address"] = json!("127.0.0.1:9005");
    let (second, resets) = next(&first, &changed);
    assert_eq!(resets, [reset("pool", 9005)]);
    assert!(Arc::ptr_eq(&state(&first, 0, 0), &state(&second, 0, 0)));
}

#[test]
fn new_backends_and_gained_or_lost_health_are_not_resets() {
    let first = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("gains", &[9000], None),
                backend("loses", &[9001], Some(passive())),
            ],
            &[("gains", 1)],
        )),
        1,
    )
    .unwrap();
    let (second, resets) = next(
        &first,
        &doc(
            vec![
                backend("gains", &[9000], Some(passive())),
                backend("loses", &[9001], None),
                backend("fresh", &[9002], Some(passive())),
            ],
            &[("gains", 1)],
        ),
    );
    assert!(resets.is_empty(), "{resets:?}");
    assert!(second.health().backend(0).is_some());
    assert!(second.health().backend(1).is_none());
}

#[test]
fn equal_addresses_are_separate_endpoints_matched_by_ordinal() {
    let first_doc = doc(
        vec![backend("pool", &[9000, 9000, 9001], Some(passive()))],
        &[("pool", 1)],
    );
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    assert!(!Arc::ptr_eq(&state(&first, 0, 0), &state(&first, 0, 1)));
    assert!(
        state(&first, 0, 1)
            .record_passive(FAIL, None, Instant::now())
            .is_some()
    );
    assert_eq!(
        first
            .health()
            .backend(0)
            .unwrap()
            .status(Instant::now())
            .ejected,
        1
    );
    let (second, resets) = next(&first, &first_doc);
    assert!(resets.is_empty());
    for j in 0..3 {
        assert!(
            Arc::ptr_eq(&state(&first, 0, j), &state(&second, 0, j)),
            "endpoint {j}"
        );
    }
}

#[test]
fn status_and_gauge_list_only_backends_with_health() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("zeta", &[9000], Some(passive())),
                backend("plain", &[9001], None),
                backend("alpha", &[9002, 9003], Some(passive())),
            ],
            &[("zeta", 1)],
        )),
        1,
    )
    .unwrap();
    assert!(
        state(&s, 2, 1)
            .record_passive(FAIL, None, Instant::now())
            .is_some()
    );
    let now = Instant::now();
    let names: Vec<String> = s
        .health()
        .status(now)
        .into_iter()
        .map(|(id, _)| id)
        .collect();
    assert_eq!(names, ["zeta", "alpha"], "configuration order");
    let rows = s.health().gauge(now);
    let expected = [
        (("alpha".to_string(), "127.0.0.1:9002".to_string()), 1.0),
        (("alpha".to_string(), "127.0.0.1:9003".to_string()), 0.0),
        (("zeta".to_string(), "127.0.0.1:9000".to_string()), 1.0),
    ];
    assert_eq!(rows, expected, "backend id, then configuration order");
}

/// The first state of backend 0 is shared with `next` (no reset), or
/// replaced by a fresh one reported as a reset of `127.0.0.1:9000`.
fn assert_reset(first: &Snapshot, next: &Snapshot, resets: &[HealthReset]) {
    assert!(!Arc::ptr_eq(&state(first, 0, 0), &state(next, 0, 0)));
    assert_eq!(resets, [reset("pool", 9000)]);
}

#[test]
fn a_changed_protocol_is_a_reset() {
    let first_doc = doc(
        vec![backend("pool", &[9000], Some(passive()))],
        &[("pool", 1)],
    );
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["protocol"] = json!("HTTP2");
    let (second, resets) = next(&first, &changed);
    assert_reset(&first, &second, &resets);
}

#[test]
fn a_changed_tls_block_is_a_reset() {
    let mut first_doc = doc(
        vec![backend("pool", &[9000], Some(passive()))],
        &[("pool", 1)],
    );
    first_doc["spec"]["backends"][0]["tls"] =
        json!({ "enabled": true, "server_name": "a.internal" });
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    let (same, resets) = next(&first, &first_doc);
    assert!(resets.is_empty());
    assert!(Arc::ptr_eq(&state(&first, 0, 0), &state(&same, 0, 0)));
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["tls"]["server_name"] = json!("b.internal");
    let (second, resets) = next(&first, &changed);
    assert_reset(&first, &second, &resets);
    let mut plain = first_doc.clone();
    plain["spec"]["backends"][0]["tls"] = json!({ "enabled": false });
    let (third, resets) = next(&first, &plain);
    assert_reset(&first, &third, &resets);
}

#[test]
fn a_changed_resolved_address_or_pool_key_is_a_reset() {
    let config = compile(&doc(
        vec![backend("pool", &[9000], Some(passive()))],
        &[("pool", 1)],
    ));
    let addresses = vec![vec!["127.0.0.1:9000".parse().unwrap()]];
    let moved = vec![vec!["127.0.0.2:9000".parse().unwrap()]];
    let (baseline, _) = UpstreamHealth::carry_over(&config, &addresses, &[7], None);
    let (same, resets) = UpstreamHealth::carry_over(&config, &addresses, &[7], Some(&baseline));
    assert!(resets.is_empty());
    let kept = &baseline.backend(0).unwrap().states()[0];
    assert!(Arc::ptr_eq(kept, &same.backend(0).unwrap().states()[0]));
    for (addresses, pool_key) in [(&moved, 7), (&addresses, 8)] {
        let (next, resets) =
            UpstreamHealth::carry_over(&config, addresses, &[pool_key], Some(&baseline));
        assert_eq!(resets, [reset("pool", 9000)]);
        assert!(!Arc::ptr_eq(kept, &next.backend(0).unwrap().states()[0]));
    }
}

/// A self-signed certificate, distinct at every call (fresh key).
fn ca_pem() -> Vec<u8> {
    use openssl::asn1::Asn1Time;
    use openssl::ec::{EcGroup, EcKey};
    use openssl::hash::MessageDigest;
    use openssl::nid::Nid;
    use openssl::pkey::PKey;
    use openssl::x509::{X509, X509NameBuilder};

    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
    let mut name = X509NameBuilder::new().unwrap();
    name.append_entry_by_text("CN", "pool.internal").unwrap();
    let name = name.build();
    let mut builder = X509::builder().unwrap();
    builder.set_version(2).unwrap();
    builder.set_subject_name(&name).unwrap();
    builder.set_issuer_name(&name).unwrap();
    builder.set_pubkey(&key).unwrap();
    builder
        .set_not_before(&Asn1Time::days_from_now(0).unwrap())
        .unwrap();
    builder
        .set_not_after(&Asn1Time::days_from_now(1).unwrap())
        .unwrap();
    builder.sign(&key, MessageDigest::sha256()).unwrap();
    builder.build().to_pem().unwrap()
}

#[test]
fn new_ca_file_contents_at_the_same_path_are_a_reset() {
    let dir = std::env::temp_dir().join(format!("gw-health-ca-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("ca.pem");
    let pem = ca_pem();
    std::fs::write(&path, &pem).unwrap();
    let mut first_doc = doc(
        vec![backend("pool", &[9000], Some(passive()))],
        &[("pool", 1)],
    );
    first_doc["spec"]["backends"][0]["tls"] = json!({
        "enabled": true, "server_name": "pool.internal", "ca_file": path.to_str().unwrap()
    });
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    // The same contents written again: shared.
    std::fs::write(&path, &pem).unwrap();
    let (same, resets) = next(&first, &first_doc);
    assert!(resets.is_empty());
    assert!(Arc::ptr_eq(&state(&first, 0, 0), &state(&same, 0, 0)));
    // Another CA at the same path: reset.
    std::fs::write(&path, ca_pem()).unwrap();
    let (second, resets) = next(&first, &first_doc);
    assert_reset(&first, &second, &resets);
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn probe_targets_follow_the_host_rule_and_use_resolved_addresses() {
    let plain = backend(
        "plain",
        &[9000],
        Some(json!({ "active": { "path": "/healthz" } })),
    );
    let named = backend(
        "named",
        &[9001],
        Some(json!({ "active": { "path": "/healthz", "host": "API.Internal:8080" } })),
    );
    let mut tls = backend("tls", &[9002], Some(json!({ "active": {} })));
    tls["tls"] = json!({ "enabled": true, "server_name": "secure.internal" });
    let passive_only = backend("quiet", &[9003], Some(passive()));
    let s = Snapshot::prepare(
        compile(&doc(vec![plain, named, tls, passive_only], &[("plain", 1)])),
        1,
    )
    .unwrap();
    let targets = s.probe_targets();
    let summary: Vec<(String, String, Option<String>)> = targets
        .iter()
        .map(|(_, t)| (t.backend.clone(), t.host.clone(), t.path.clone()))
        .collect();
    assert_eq!(
        summary,
        [
            (
                "plain".to_string(),
                "127.0.0.1:9000".to_string(),
                Some("/healthz".to_string())
            ),
            (
                "named".to_string(),
                "api.internal:8080".to_string(),
                Some("/healthz".to_string())
            ),
            ("tls".to_string(), "secure.internal".to_string(), None),
        ],
        "only backends with active health; Host is active.host, else server_name, else the address"
    );
    let plain = &targets[0].1;
    assert_eq!(plain.address.port(), 9000);
    assert_eq!(
        (plain.interval, plain.timeout),
        (Duration::from_secs(5), Duration::from_secs(1))
    );
    assert_eq!(plain.status, (200, 399));
    assert!(!plain.http2 && plain.server_name.is_none());
    assert_eq!(targets[2].1.server_name.as_deref(), Some("secure.internal"));
    assert!(targets.iter().all(|(state, _)| state.upgrade().is_some()));
}
