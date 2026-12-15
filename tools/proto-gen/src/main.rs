//! Regenerates `crates/gateway-distribution/src/proto/gateway.control.v1.rs`
//! from `contracts/proto/gateway/control/v1/control.proto`, with `protox`
//! (pure Rust) instead of `protoc`. Run from anywhere:
//! `cargo run --locked -p proto-gen`. CI runs it and fails on a diff.

use std::path::Path;
use std::process::ExitCode;

fn main() -> ExitCode {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let includes = root.join("contracts/proto");
    let out_dir = root.join("crates/gateway-distribution/src/proto");
    let descriptors = match protox::compile(["gateway/control/v1/control.proto"], [&includes]) {
        Ok(descriptors) => descriptors,
        Err(error) => {
            eprintln!("proto-gen: {error}");
            return ExitCode::from(1);
        }
    };
    let generated = tonic_prost_build::configure()
        .build_client(true)
        .build_server(false)
        .build_transport(false)
        .out_dir(&out_dir)
        .compile_fds(descriptors);
    match generated {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("proto-gen: {error}");
            ExitCode::from(1)
        }
    }
}
