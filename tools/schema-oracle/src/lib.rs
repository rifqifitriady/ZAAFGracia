//! A test tool: `cargo test --manifest-path tools/schema-oracle/Cargo.toml --locked` runs the
//! conformance corpus, the public JSON Schema Test Suite and a seeded generator through the
//! reference JSON Schema library and compares the verdicts with the expected ones and with
//! `gateway-schema`. It is outside the gateway workspace on purpose: see `Cargo.toml`.
