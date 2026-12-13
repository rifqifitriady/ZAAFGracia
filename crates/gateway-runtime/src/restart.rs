//! Which configuration changes a reload cannot apply in place (spec §3.1):
//! listeners are bound once, and the admin socket and metrics endpoint are
//! opened once at startup.

use gateway_config::{CompiledConfig, Problem};

pub const RESTART_REQUIRED: &str = "RESTART_REQUIRED";

/// Every change between `active` and `candidate` that needs a restart. Empty
/// means the candidate can be reloaded. Messages never contain values.
pub fn restart_required(active: &CompiledConfig, candidate: &CompiledConfig) -> Vec<Problem> {
    let mut problems = Vec::new();
    let mut push = |pointer: String, what: &str| {
        problems.push(Problem::new(
            RESTART_REQUIRED,
            pointer,
            format!("changing {what} requires a restart"),
        ));
    };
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
            if old.tls != new.tls {
                push(
                    format!("/spec/listeners/{i}/tls"),
                    "a listener's certificate or key path",
                );
            }
        }
    }
    let (old, new) = (&active.native.spec, &candidate.native.spec);
    if old.admin.socket_path != new.admin.socket_path {
        push("/spec/admin/socket_path".into(), "the admin socket path");
    }
    if old.telemetry.metrics_address != new.telemetry.metrics_address {
        push(
            "/spec/telemetry/metrics_address".into(),
            "the metrics address",
        );
    }
    problems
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
}
