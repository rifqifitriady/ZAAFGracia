# E2a pre-coding spikes

Each section records one open item of the E2 spec (section 22), what was run, what happened, and the consequence for the plan. Results are copied as printed.

## S1: certificate callback with a swappable certificate (O1, O14)

- Command: `cargo test --locked -p gateway-runtime --test cert_callback`
- Versions: Pingora 0.9.1, openssl 0.10.82 (from `Cargo.lock`), OpenSSL 3.6.2 7 Apr 2026 (macOS host, Homebrew OpenSSL, `OPENSSL_NO_VENDOR=1`)
- Result: PASS
- Output: `test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.03s` (repeated eight more times, all 3 passed)
- What the three tests show: the callback ran once per full handshake on an acceptor that has no certificate (O14); a certificate cell swapped by `ArcSwap` between two handshakes was served to the second one (O1); a callback that sets no certificate fails the handshake; twenty concurrent handshakes against a cell that is swapped in a loop each saw one whole certificate.
- Not covered here: Linux, and the BoringSSL or rustls Pingora backends (the repository builds Pingora with the OpenSSL backend only).
- Consequence: PASS: Task 9 builds the callback path (hot rotation). FAIL: Task 9 builds the fallback path (restart on every certificate change), and the feature matrix says "listener certificate rotation: rolling restart".

## S2: generated code without Debug, zeroing, dependencies (O4, O13)

- skip_debug on `gateway.control.v1.SecretMaterial` with tonic-prost-build 0.14.9: PASS. With `.skip_debug(["gateway.control.v1.SecretMaterial"])` added to `tools/proto-gen/src/main.rs` for one run, the generated file gains `#[prost(skip_debug)]` on `SecretMaterial` and nowhere else (the plugin proto output is unchanged). `cargo build --locked -p gateway-distribution` then fails with `error[E0277]: `SecretMaterial` doesn't implement `std::fmt::Debug`` at the `Snapshot` message (its derived `Debug` needs it), so the attribute does remove the derived `Debug`. The generator and the generated file were restored from copies afterwards; `git status --short` printed nothing.
- `zeroize` in Cargo.lock: no. In the local registry: yes (`zeroize-1.9.1`, present by the time this was run; the plan text read earlier found none).
- Checks applied to `zeroize` 1.9.1, in a scratch copy of the tree (the repository was not changed): one version (`cargo tree --locked -p gateway-config -i zeroize` prints only `zeroize v1.9.1`, used by `gateway-config`); licence `Apache-2.0 OR MIT`; `rust-version = "1.85"` (at most 1.99.1); its only dependencies are optional (`serde`, `zeroize_derive`), so with default features it adds no crate and no TLS backend; `scripts/check-tls-backend.sh` unchanged and run with the dependency added: `gatewayd and gateway-distribution have one TLS backend (OpenSSL)`.
- Caveat for whoever adds it: resolving the new dependency with `cargo --offline` also rewrote unrelated lock entries (`ahash`, `hashbrown`, added `allocator-api2`). The scratch check was repeated with a lock file edited by hand to add only `zeroize` 1.9.1 and its edge from `gateway-config`, and passed. Add it with exactly that lock change (or with network access, so the resolver keeps the existing entries) and review the lock diff.
- `scripts/check-tls-backend.sh` on the unchanged tree: `gatewayd and gateway-distribution have one TLS backend (OpenSSL)`
- Decision: `zeroize` (pinned `=1.9.1`), because it was present and passed every check above; Task 5 replaces the body of `wipe` with `zeroize::Zeroize::zeroize` as its note says. The in-tree volatile helper stays the fallback if the owner prefers no new dependency (plan item OD8).
- `artifacts/dependency-baseline.json`: still not in the repository; the checks above are the baseline this slice adds to.
