//! Regenerates the checked-in Rust code for `contracts/proto`, with `protox`
//! (pure Rust) instead of `protoc`. Run from anywhere:
//! `cargo run --locked -p proto-gen`. CI runs it and fails on a diff.
//!
//! | proto | output |
//! |---|---|
//! | `gateway/control/v1/control.proto` | `crates/gateway-distribution/src/proto/gateway.control.v1.rs` |
//! | `gateway/plugin/v1/plugin.proto` | `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` |
//!
//! Both are client-only (`build_server(false)`, `build_transport(false)`):
//! the gateway is the client of the control plane and of a plugin server.

use std::path::Path;
use std::process::ExitCode;

/// One proto file and the directory its generated Rust goes to, relative to
/// the repository root.
const TARGETS: [(&str, &str); 2] = [
    (
        "gateway/control/v1/control.proto",
        "crates/gateway-distribution/src/proto",
    ),
    (
        "gateway/plugin/v1/plugin.proto",
        "crates/gateway-runtime/src/proto",
    ),
];

fn main() -> ExitCode {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let includes = root.join("contracts/proto");
    for (proto, out) in TARGETS {
        let out_dir = root.join(out);
        if let Err(error) = generate(proto, &includes, &out_dir) {
            eprintln!("proto-gen: {proto}: {error}");
            return ExitCode::from(1);
        }
    }
    ExitCode::SUCCESS
}

fn generate(proto: &str, includes: &Path, out_dir: &Path) -> Result<(), String> {
    std::fs::create_dir_all(out_dir).map_err(|e| e.to_string())?;
    let descriptors = protox::compile([proto], [includes]).map_err(|e| e.to_string())?;
    tonic_prost_build::configure()
        .build_client(true)
        .build_server(false)
        .build_transport(false)
        .skip_debug([
            "gateway.control.v1.SecretMaterial",
            "gateway.control.v1.VerifierKey",
        ])
        .out_dir(out_dir)
        .compile_fds(descriptors)
        .map_err(|e| e.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn both_protos_are_listed_with_distinct_output_directories() {
        assert_ne!(TARGETS[0].1, TARGETS[1].1);
        for (proto, out) in TARGETS {
            assert!(proto.ends_with(".proto"), "{proto}");
            assert!(out.ends_with("/src/proto"), "{out}");
        }
    }

    /// The wire contract of C4a: the existing numbers never move, the
    /// additions are new numbers and a new rpc (spec section 8).
    #[test]
    fn plugin_proto_keeps_v1_and_adds_append_and_describe() {
        let includes = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/proto");
        let set = protox::compile(["gateway/plugin/v1/plugin.proto"], [includes]).unwrap();
        let file = &set.file[0];
        assert_eq!(file.package(), "gateway.plugin.v1");

        let operation = file
            .enum_type
            .iter()
            .find(|e| e.name() == "MutationOperation")
            .unwrap();
        let values: Vec<(&str, i32)> = operation
            .value
            .iter()
            .map(|v| (v.name(), v.number()))
            .collect();
        assert_eq!(
            values,
            [
                ("MUTATION_OPERATION_UNSPECIFIED", 0),
                ("MUTATION_OPERATION_SET", 1),
                ("MUTATION_OPERATION_REMOVE", 2),
                ("MUTATION_OPERATION_APPEND", 3),
            ]
        );

        let service = &file.service[0];
        assert_eq!(service.name(), "PluginService");
        let methods: Vec<(&str, &str, &str)> = service
            .method
            .iter()
            .map(|m| (m.name(), m.input_type(), m.output_type()))
            .collect();
        assert_eq!(
            methods,
            [
                (
                    "Execute",
                    ".gateway.plugin.v1.ExecuteRequest",
                    ".gateway.plugin.v1.ExecuteResponse"
                ),
                (
                    "Describe",
                    ".gateway.plugin.v1.DescribeRequest",
                    ".gateway.plugin.v1.DescribeResponse"
                ),
            ]
        );

        let fields = |message: &str| -> Vec<(i32, String)> {
            file.message_type
                .iter()
                .find(|m| m.name() == message)
                .unwrap_or_else(|| panic!("no message {message}"))
                .field
                .iter()
                .map(|f| (f.number(), f.name().to_string()))
                .collect()
        };
        let named = |pairs: &[(i32, &str)]| -> Vec<(i32, String)> {
            pairs.iter().map(|(n, s)| (*n, s.to_string())).collect()
        };
        assert_eq!(
            fields("ExecuteRequest"),
            named(&[
                (1, "sdk_version"),
                (2, "request_id"),
                (3, "route_id"),
                (4, "plugin_id"),
                (5, "phase"),
                (6, "method"),
                (7, "path"),
                (8, "allowed_headers"),
                (9, "plugin_config_json"),
                (10, "remaining_timeout_ms"),
            ])
        );
        assert_eq!(fields("DescribeRequest"), named(&[]));
        assert_eq!(
            fields("PluginInfo"),
            named(&[
                (1, "name"),
                (2, "version"),
                (3, "sdk_version"),
                (4, "config_schema_json"),
                (5, "hooks"),
            ])
        );
        assert_eq!(
            fields("DescribeResponse"),
            named(&[
                (1, "protocol_version"),
                (2, "server_version"),
                (3, "plugins"),
            ])
        );
    }
}
