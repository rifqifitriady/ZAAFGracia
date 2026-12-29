//! Which configuration changes a reload cannot apply in place (spec §3.1):
//! listeners are bound once, and the admin socket and metrics endpoint are
//! opened once at startup.

use gateway_config::{CompiledConfig, CompiledListener, Problem, TlsSource};

pub const RESTART_REQUIRED: &str = "RESTART_REQUIRED";

/// Every change between `active` and `candidate` that needs a restart. Empty
/// means the candidate can be reloaded. Messages never contain values.
pub fn restart_required(active: &CompiledConfig, candidate: &CompiledConfig) -> Vec<Problem> {
    let mut problems = listener_changes(active, candidate);
    let (old, new) = (&active.native.spec, &candidate.native.spec);
    if old.admin.socket_path != new.admin.socket_path {
        problems.push(problem(
            "/spec/admin/socket_path".into(),
            "the admin socket path",
        ));
    }
    if old.telemetry.metrics_address != new.telemetry.metrics_address {
        problems.push(problem(
            "/spec/telemetry/metrics_address".into(),
            "the metrics address",
        ));
    }
    problems
}

/// Managed mode (C2 spec §3.5): the bootstrap owns the admin socket and the
/// metrics address, so only listener changes need a restart.
pub fn restart_required_managed(
    active: &CompiledConfig,
    candidate: &CompiledConfig,
) -> Vec<Problem> {
    listener_changes(active, candidate)
}

fn problem(pointer: String, what: &str) -> Problem {
    Problem::new(
        RESTART_REQUIRED,
        pointer,
        format!("changing {what} requires a restart"),
    )
}

/// Listener id, address, protocol, `http2` and TLS source changes, one problem
/// per changed pointer.
fn listener_changes(active: &CompiledConfig, candidate: &CompiledConfig) -> Vec<Problem> {
    let mut problems = Vec::new();
    let mut push = |pointer: String, what: &str| problems.push(problem(pointer, what));
    if active.listeners.len() != candidate.listeners.len() {
        push("/spec/listeners".into(), "the number of listeners");
    } else {
        for (i, (old, new)) in active
            .listeners
            .iter()
            .zip(&candidate.listeners)
            .enumerate()
        {
            if old.id != new.id {
                push(format!("/spec/listeners/{i}/id"), "a listener id");
            }
            if old.address != new.address {
                push(format!("/spec/listeners/{i}/address"), "a listener address");
            }
            if old.protocol != new.protocol {
                push(
                    format!("/spec/listeners/{i}/protocol"),
                    "a listener protocol",
                );
            }
            if old.http2 != new.http2 {
                push(
                    format!("/spec/listeners/{i}/http2"),
                    "a listener's http2 setting",
                );
            }
            if client_auth_needs_restart(old, new) {
                push(
                    format!("/spec/listeners/{i}/client_auth"),
                    "a listener's client_auth mode or chain depth, or adding or removing client_auth",
                );
            }
            if tls_needs_restart(old, new) {
                push(
                    format!("/spec/listeners/{i}/tls"),
                    "a listener's certificate source or file path",
                );
            }
        }
    }
    problems
}

/// The acceptor of a listener is built once, so whether it asks for a client
/// certificate, how strictly, and how deep a chain it follows are fixed for
/// the life of the process (E2 spec 8.5). What the trust bundle holds, and
/// whether it comes from a file or a secret, is not: the bundle is read again
/// on every reload and applies to the next handshake.
fn client_auth_needs_restart(old: &CompiledListener, new: &CompiledListener) -> bool {
    match (&old.client_auth, &new.client_auth) {
        (None, None) => false,
        (Some(a), Some(b)) => a.mode != b.mode || a.max_chain_depth != b.max_chain_depth,
        _ => true,
    }
}

/// Files to files with other paths, and any change of source kind, need a
/// restart. Reference to reference never does: the ids may change and the
/// certificate cell takes the new material (E2 spec 9.4).
fn tls_needs_restart(old: &CompiledListener, new: &CompiledListener) -> bool {
    fn source(listener: &CompiledListener) -> Option<TlsSource<'_>> {
        listener.tls.as_ref().and_then(|tls| tls.source())
    }
    match (source(old), source(new)) {
        (Some(TlsSource::Refs { .. }), Some(TlsSource::Refs { .. })) => false,
        (a, b) => a != b,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    fn doc() -> Value {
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

    fn pointers(problems: &[Problem]) -> Vec<&str> {
        problems.iter().map(|p| p.pointer.as_str()).collect()
    }

    #[test]
    fn identical_or_hot_changes_need_no_restart() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["timeouts"]["idle_ms"] = json!(12345);
        changed["spec"]["limits"]["max_in_flight"] = json!(7);
        changed["spec"]["telemetry"]["log_level"] = json!("debug");
        assert!(restart_required(&active, &compile(&doc())).is_empty());
        assert!(restart_required(&active, &compile(&changed)).is_empty());
    }

    #[test]
    fn routes_backends_and_limits_are_hot() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
        changed["spec"]["backends"][0]["endpoints"][0]["address"] = json!("127.0.0.1:9001");
        changed["spec"]["limits"]["max_body_bytes"] = json!(1024);
        changed["spec"]["timeouts"]["total_ms"] = json!(5000);
        assert!(restart_required(&active, &compile(&changed)).is_empty());
    }

    #[test]
    fn a_listener_client_ip_change_is_hot() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["listeners"][0]["client_ip"] =
            json!({ "trusted_proxies": ["10.0.0.0/8"], "max_hops": 2 });
        assert!(restart_required(&active, &compile(&changed)).is_empty());
        assert!(restart_required(&compile(&changed), &active).is_empty());
    }

    #[test]
    fn listener_admin_and_metrics_changes_need_a_restart() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18081");
        changed["spec"]["listeners"][0]["http2"] = json!(true);
        changed["spec"]["admin"]["socket_path"] = json!("/run/other/admin.sock");
        changed["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:19090");
        let problems = restart_required(&active, &compile(&changed));
        assert_eq!(
            pointers(&problems),
            [
                "/spec/listeners/0/address",
                "/spec/listeners/0/http2",
                "/spec/admin/socket_path",
                "/spec/telemetry/metrics_address",
            ]
        );
        assert!(problems.iter().all(|p| p.code == RESTART_REQUIRED));
        // Messages never echo values from either document.
        assert!(
            problems
                .iter()
                .all(|p| !p.message.contains("18081") && !p.message.contains("/run/other"))
        );
    }

    fn https_doc() -> Value {
        let mut doc = doc();
        doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] = json!({
            "certificate_file": "/etc/gateway/a.pem",
            "private_key_file": "/etc/gateway/a.key",
        });
        doc
    }

    #[test]
    fn managed_mode_ignores_the_admin_socket_and_metrics_address() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["admin"]["socket_path"] = json!("/run/other/admin.sock");
        changed["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:19090");
        assert!(restart_required_managed(&active, &compile(&changed)).is_empty());
        changed["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18081");
        changed["spec"]["listeners"][0]["http2"] = json!(true);
        assert_eq!(
            pointers(&restart_required_managed(&active, &compile(&changed))),
            ["/spec/listeners/0/address", "/spec/listeners/0/http2"]
        );
    }

    #[test]
    fn renaming_a_listener_needs_a_restart() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["listeners"][0]["id"] = json!("renamed");
        changed["spec"]["routes"][0]["listener_id"] = json!("renamed");
        assert_eq!(
            pointers(&restart_required(&active, &compile(&changed))),
            ["/spec/listeners/0/id"]
        );
    }

    #[test]
    fn switching_a_listener_to_tls_needs_a_restart() {
        let active = compile(&doc());
        assert_eq!(
            pointers(&restart_required(&active, &compile(&https_doc()))),
            ["/spec/listeners/0/protocol", "/spec/listeners/0/tls"]
        );
        // And back: the protocol and the dropped tls block both need one.
        assert_eq!(
            pointers(&restart_required(&compile(&https_doc()), &active)),
            ["/spec/listeners/0/protocol", "/spec/listeners/0/tls"]
        );
    }

    fn client_auth_doc(auth: Value) -> Value {
        let mut doc = https_doc();
        doc["spec"]["listeners"][0]["client_auth"] = auth;
        doc
    }

    #[test]
    fn the_client_ca_is_hot_but_the_mode_the_depth_and_the_presence_of_client_auth_are_not() {
        let active = compile(&client_auth_doc(
            json!({"ca_file": "/etc/gateway/a-ca.pem"}),
        ));
        // Another file, and a reference instead of a file: read again at the reload.
        let other_file = client_auth_doc(json!({"ca_file": "/etc/gateway/b-ca.pem"}));
        assert!(restart_required(&active, &compile(&other_file)).is_empty());
        let by_reference = client_auth_doc(json!({"ca_ref": "client-ca"}));
        assert!(restart_required(&active, &compile(&by_reference)).is_empty());
        // The acceptor is built once.
        for changed in [
            json!({"ca_file": "/etc/gateway/a-ca.pem", "mode": "required"}),
            json!({"ca_file": "/etc/gateway/a-ca.pem", "max_chain_depth": 5}),
        ] {
            assert_eq!(
                pointers(&restart_required(
                    &active,
                    &compile(&client_auth_doc(changed))
                )),
                ["/spec/listeners/0/client_auth"]
            );
        }
        // The defaults written out are no change.
        let explicit = client_auth_doc(
            json!({"ca_file": "/etc/gateway/a-ca.pem", "mode": "optional", "max_chain_depth": 3}),
        );
        assert!(restart_required(&active, &compile(&explicit)).is_empty());
        // Adding and removing the block.
        assert_eq!(
            pointers(&restart_required(&compile(&https_doc()), &active)),
            ["/spec/listeners/0/client_auth"]
        );
        assert_eq!(
            pointers(&restart_required(&active, &compile(&https_doc()))),
            ["/spec/listeners/0/client_auth"]
        );
    }

    #[test]
    fn changing_a_certificate_or_key_path_needs_a_restart() {
        let active = compile(&https_doc());
        let mut cert = https_doc();
        cert["spec"]["listeners"][0]["tls"]["certificate_file"] = json!("/etc/gateway/b.pem");
        assert_eq!(
            pointers(&restart_required(&active, &compile(&cert))),
            ["/spec/listeners/0/tls"]
        );
        let mut key = https_doc();
        key["spec"]["listeners"][0]["tls"]["private_key_file"] = json!("/etc/gateway/b.key");
        assert_eq!(
            pointers(&restart_required(&active, &compile(&key))),
            ["/spec/listeners/0/tls"]
        );
        assert!(restart_required(&active, &compile(&https_doc())).is_empty());
    }

    #[test]
    fn adding_a_listener_needs_a_restart() {
        let active = compile(&doc());
        let mut changed = doc();
        let mut second = changed["spec"]["listeners"][0].clone();
        second["id"] = json!("second");
        second["address"] = json!("127.0.0.1:18082");
        changed["spec"]["listeners"]
            .as_array_mut()
            .unwrap()
            .push(second);
        assert_eq!(
            pointers(&restart_required(&active, &compile(&changed))),
            ["/spec/listeners"]
        );
    }

    #[test]
    fn references_may_change_but_the_source_kind_may_not() {
        let mut files = doc();
        files["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
        files["spec"]["listeners"][0]["tls"] =
            json!({ "certificate_file": "/a.pem", "private_key_file": "/a.key" });
        let mut refs = files.clone();
        refs["spec"]["listeners"][0]["tls"] =
            json!({ "certificate_ref": "one-cert", "private_key_ref": "one-key" });
        let mut other_refs = files.clone();
        other_refs["spec"]["listeners"][0]["tls"] =
            json!({ "certificate_ref": "two-cert", "private_key_ref": "two-key" });
        let (files, refs, other_refs) = (compile(&files), compile(&refs), compile(&other_refs));
        assert!(restart_required_managed(&refs, &other_refs).is_empty());
        assert_eq!(
            pointers(&restart_required_managed(&files, &refs)),
            ["/spec/listeners/0/tls"]
        );
        assert_eq!(
            pointers(&restart_required_managed(&refs, &files)),
            ["/spec/listeners/0/tls"]
        );
    }
}
