# E2a pre-coding spikes

Each section records one open item of the E2 spec (section 22), what was run, what happened, and what follows for the design. Results are copied as printed.

## S1: certificate callback with a swappable certificate (O1, O14)

- Command: `cargo test --locked -p gateway-runtime --test cert_callback`
- Versions: Pingora 0.9.1, openssl 0.10.82 (from `Cargo.lock`), OpenSSL 3.6.2 7 Apr 2026 (macOS host, Homebrew OpenSSL, `OPENSSL_NO_VENDOR=1`)
- Result: PASS
- Output: `test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.03s` (repeated eight more times, all 3 passed)
- What the three tests show: the callback ran once per full handshake on an acceptor that has no certificate (O14); a certificate cell swapped by `ArcSwap` between two handshakes was served to the second one (O1); a callback that sets no certificate fails the handshake; twenty concurrent handshakes against a cell that is swapped in a loop each saw one whole certificate.
- Not covered here: Linux, and the BoringSSL or rustls Pingora backends (the repository builds Pingora with the OpenSSL backend only).
- Consequence: PASS. The listener certificate can be rotated in place through the certificate callback, without restarting the process.
- Not exercised: session resumption. A resumed TLS session does not call the callback (as Pingora's acceptor is read), so a client holding a session ticket keeps the pre-rotation certificate until the ticket expires; rotation has to account for that. The concurrency test ran on a single-threaded runtime and the callback has no await point, so it cannot show a torn read; it shows only that every handshake saw one whole certificate.
- Resumption, checked again against the real certificate cell (`cert_cell::tests::a_resumed_tls_13_session_does_not_call_the_callback` and the TLS 1.2 twin, macOS host, OpenSSL 3.6.2): the server resumed the session, the callback was not called for it, and the client kept the certificate of the session it resumed; the next full handshake got the rotated certificate. So the assumption holds: a rotated certificate reaches new full handshakes at once and resumed sessions only after their ticket ends. The node sets no session lifetime, so that is the TLS library's default, 2 hours according to the OpenSSL documentation; the length was not measured and no test covers it. The test client has to reuse one SSL context across its handshakes; with a new context for each one the server never resumed, with or without a certificate callback.

## S2: generated code without Debug, zeroing, dependencies (O4, O13)

- skip_debug on `gateway.control.v1.SecretMaterial` with tonic-prost-build 0.14.9: PASS. With `.skip_debug(["gateway.control.v1.SecretMaterial"])` added to `tools/proto-gen/src/main.rs` for one run, the generated file gains `#[prost(skip_debug)]` on `SecretMaterial` and nowhere else (the plugin proto output is unchanged). `cargo build --locked -p gateway-distribution` then fails with `error[E0277]: `SecretMaterial` doesn't implement `std::fmt::Debug`` at the `Snapshot` message (its derived `Debug` needs it), so the attribute does remove the derived `Debug`. The generator and the generated file were restored from copies afterwards; `git status --short` printed nothing.
- `zeroize` in Cargo.lock: no. In the local registry: yes (`zeroize-1.9.1`).
- Checks applied to `zeroize` 1.9.1, in a scratch copy of the tree (the repository was not changed): one version (`cargo tree --locked -p gateway-config -i zeroize` prints only `zeroize v1.9.1`, used by `gateway-config`); licence `Apache-2.0 OR MIT`; `rust-version = "1.85"` (at most 1.99.1); its only dependencies are optional (`serde`, `zeroize_derive`), so with default features it adds no crate and no TLS backend; `scripts/check-tls-backend.sh` unchanged and run with the dependency added: `gatewayd and gateway-distribution have one TLS backend (OpenSSL)`.
- Note on adding it: resolving the new dependency with `cargo --offline` also rewrote unrelated lock entries (`ahash`, `hashbrown`, added `allocator-api2`). The scratch check was repeated with a lock file edited by hand to add only `zeroize` 1.9.1 and its edge from `gateway-config`, and passed. Add it with exactly that lock change (or with network access, so the resolver keeps the existing entries) and review the lock diff.
- `scripts/check-tls-backend.sh` on the unchanged tree: `gatewayd and gateway-distribution have one TLS backend (OpenSSL)`
- Decision: `zeroize` (pinned `=1.9.1`), because it is available and passed every check above; `wipe` calls `zeroize::Zeroize::zeroize`. An in-tree volatile-write helper remains a possible fallback if a new dependency is not wanted.
- Applied: `wipe` in `gateway-config` calls `zeroize::Zeroize::zeroize`, with `zeroize = "=1.9.1"` in the workspace dependencies. Resolving the dependency with network access also rewrote `ahash`, `hashbrown` and `allocator-api2`, so the lock file was restored and edited by hand: its diff is the `zeroize` 1.9.1 entry and the `gateway-config` edge only (7 added lines). With `--locked`, `cargo tree -p gateway-config -i zeroize` prints one `zeroize v1.9.1`, and `scripts/check-tls-backend.sh` still prints `gatewayd and gateway-distribution have one TLS backend (OpenSSL)`. `zeroize` 1.9.2 exists; 1.9.1 stays pinned as checked.
- `artifacts/dependency-baseline.json`: still not in the repository; the checks above are the baseline this slice adds to.

## S3: Python-side assumptions (O5, O6)

- Command: `python -m pytest -q -s python/control-plane/tests/test_e2a_assumptions.py`, with PostgreSQL 17.12 started by the test harness as a throwaway cluster, grpcio 1.85.4, cryptography 50.0.2, Python 3.15.0 on macOS. Output: `5 passed` (repeated three more times, all passed).
- AES-256-GCM binds the associated data: PASS (a changed identifier and a different key both raise `InvalidTag`)
- Key file owner check possible with `os.stat`: PASS (mode `0o400` and `st_uid == os.geteuid()` are readable)
- Two revisions with identical content stored at generations 1 and 2: PASS (the `revisions` table has no uniqueness on content)
- Distributor negotiates TLS 1.3 with a 1.3-only client: yes. Accepts a 1.2-only client: yes. Printed: `S3.tls: tls13=TLSv1.3 tls12_only_client=TLSv1.2`
- `auth_context()` keys on a stream: `['peer_uri', 'security_level', 'ssl_negotiated_key_exchange_group', 'ssl_session_reused', 'ssl_tls_version', 'transport_security_type', 'x509_common_name', 'x509_pem_cert', 'x509_subject', 'x509_subject_alternative_name']`; `ssl_tls_version` present with `TLSv1.3`: yes (the test asserts it)
- Consequence: `auth_context()` carries `ssl_tls_version` and it reads `TLSv1.3` on a TLS 1.3 stream (asserted). The distributor accepts a TLS 1.2-only client, but what `ssl_tls_version` reports on that stream was not observed. The rule "hold a snapshot that carries secret pins back unless the stream reports `TLSv1.3`" fails safe either way, because a missing or different value also holds it. The hold stores the reason `tls_version` so `/nodes` shows it and logs `snapshot_held`; the node keeps what it runs, and revisions without secrets are still sent.
- Not run here: Linux (the owner check and the TLS behaviour were run on macOS only), and `ruff` (not installed in this environment).
