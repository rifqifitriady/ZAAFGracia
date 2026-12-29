# E2d (static part): downstream client certificates

What was run for the static part of this slice (listener `client_auth`, policy `client_cert` with mappings in the document), where, and what was not run. Every result below was produced on one development host (macOS 26 (arm64), OpenSSL 3.6.2, PostgreSQL 17 started as a throwaway cluster by the test harness) on 2026-12-29, on the finished branch, unless the row says otherwise. Nothing was run on Linux or on amd64, and no CI result exists yet. The part that distributes mappings and revocations from the control plane (E2d-2) is not built, so nothing here covers it.

## Checks

| Check | Command | Result |
|---|---|---|
| Platform spike (resumption, hot CA reload, client purpose, depth) | `cargo test -p gateway-runtime --test client_auth_spike -- --nocapture --test-threads=1` | 9 passed. The resumption matrix it prints: no setting changed, TLS 1.2 and TLS 1.3 both resume; `NO_TICKET` alone, TLS 1.2 and 1.3 both still resume; `set_num_tickets(0)` alone, TLS 1.3 does not resume and TLS 1.2 does; the session cache off alone, both resume; all three together, neither resumes. So all three settings are needed and are set |
| Config parity | `cargo test -p gateway-config --test client_auth_config_parity` and `pnpm vitest run src/schema/clientAuthConfigParity.test.ts` (in `apps/web-console`) | Rust: 5 passed, over the 89 cases of `contracts/config/test-vectors/client-auth-config-parity-v1.json`. Console: 4 passed |
| Policy | `cargo test -p gateway-policy` | 146 passed, 0 failed (15 of them in `tests/client_cert.rs`) |
| Runtime TLS | `cargo test -p gateway-runtime --test client_auth` | 19 passed |
| gatewayd | `cargo test -p gatewayd --bin gatewayd` | 106 passed, 0 failed, 9 ignored (the ignored ones need a Python server with grpcio, which the `Rust` workflow runs with `--ignored`; not run here) |
| Control plane, the consumer of the outbox | `pytest python/control-plane/tests/test_outbox_consumer.py` | 48 passed |
| Control plane, whole suite | `pytest -q` in `python/control-plane` (PostgreSQL 17) | 1056 passed, 1 skipped, 2 failed in 377 s. The two failures are `tests/test_core_missing.py::test_importing_the_package_without_the_core_raises_one_line_that_names_the_install_command` and `::test_the_command_prints_that_line_and_exits_4_without_a_traceback`. They come from the development host (they depend on how the Python environment there is installed) and are not caused by this slice; they were not examined further and were not run on another host |
| Console | `pnpm check:types && pnpm check:validator && pnpm typecheck && pnpm lint && pnpm vitest run` (in `apps/web-console`) | all five steps exit 0; 148 test files, 2321 tests passed |
| End to end | `pytest tests/integration/test_client_cert.py` with `GATEWAYD_BIN` set to a `gatewayd` built from the branch | 21 passed in 17 s. A real `gatewayd` serves HTTPS with `client_auth`; the tests present certificates from a throwaway CA: mapping by each kind, no certificate, a wrong CA, expired, not yet valid, a server-only extended key usage, depth, ambiguous and unmapped, scope refusal as 403, certificate and key revocation on a keep-alive connection, expiry on a live connection, a removed CA ending live connections (also on a route that binds no policy), an unreadable bundle keeping the old one, restart for mode and depth, no resumption on TLS 1.2 and 1.3, the CA expiry gauge, `ca_ref` refused by a standalone node, and the response cache not used |
| Workspace | `cargo test --workspace --locked`, `cargo clippy --locked --workspace --all-targets -- -D warnings`, `cargo fmt --all -- --check` as the `Rust` workflow runs them | all three exit 0: 1470 passed, 0 failed, 72 ignored over 57 result lines (test binaries and doc tests). The same ignored tests as in earlier slices are among the 72; they were not examined one by one |
| Demonstration document | `gatewayd check --config examples/standalone/gateway-demo.json` | valid: 21 listeners, 30 routes, 26 backends, 33 policies (two of them `client_cert`), 8 plugins, 2 plugin servers; 11 `AUTHORIZATION_NOT_BOUND` warnings, as before this slice |
| Not measured | performance budgets of spec 13 for the certificate callback and the per-request checks | no load test is part of this slice |

One build note for whoever repeats the checks: with several worktrees building into one shared `CARGO_TARGET_DIR`, a crate such as `gateway-telemetry` can be taken from another worktree's build and the compile then fails on fields that do not exist in this tree. It happened once during these runs, after the workspace run had passed; touching the sources forced a rebuild and the spike test then passed. It is a property of sharing the directory, not of the code.

## Names added by this slice (for the release notes)

| Kind | Names |
|---|---|
| Capabilities | `client_auth`, `client_cert` (listed by standalone and managed nodes alike: 24 names, 25 on a managed node) |
| Configuration | `listeners[].client_auth` (`mode`, `ca_file`, `ca_ref`, `max_chain_depth`), policy kind `client_cert` (`mappings`, `revoked`, `allow_any_authenticated`, `identity`) |
| `auth_reason` and `reason` values | `untrusted`, and for client certificates `unmapped`, `ambiguous`, `expired`, `revoked`, `malformed` (`missing` already existed) |
| Metric | `gatewayd_listener_client_ca_not_after_seconds{listener}` |
| Warning | `NOT_ENFORCED` at `/spec/routes/{i}/policy_ids` when a route that binds `response_cache` also binds a `client_cert` policy |
| NACK codes and proto fields | none |

## Decisions that differ from the design text

The amendments are in `docs/design/specs/2026-12-24-credentials-e2-design.md`; in short:

- **Extended key usage.** A certificate with no extended key usage extension is accepted (RFC 5280 reads its absence as no restriction); one whose extension lacks client authentication is refused.
- **Depth.** `max_chain_depth` counts the intermediate CAs between the leaf and the trust anchor.
- **More than 16 names, or an unreadable certificate.** The handshake completes and every request of that connection that binds a `client_cert` policy is a 401 with `auth_reason` `malformed`, because the callback cannot abort the handshake.
- **Revoked list.** Entries are `{cert_sha256}` or `{spki_sha256}`.
- **Hot reload.** Built: the trust bundle is read again at every reload and applies to the next handshake; mode, depth and the presence of `client_auth` need a restart.
- **`untrusted`.** Every request on a connection verified under a bundle that is no longer the listener's is refused, on every route of the listener.
- **No challenge for a certificate.** A 401 for a missing credential carries the challenge of the other bound methods, never one for a certificate.
- **`ca_ref` in memory.** A bundle taken from a secret is held in memory only, so a managed node cannot restart that listener without the control plane.

## Not done, not covered, or not measured

- Mappings and revocations distributed by the control plane as a credential set, the `auth_policy` and `credential_id` log fields, a CRL file and OCSP are not built; revocation latency across a fleet is therefore not measured. The plan box for E2 stays open for that reason.
- Nothing ran on Linux or amd64; the end-to-end file was run against a `gatewayd` built on the development host only.
- The ignored tests (72 in the workspace, 9 in `gatewayd`) were not run.
- The two failures of the control-plane suite named above were not investigated beyond noting that they do not touch this slice.
- No performance was measured: no handshake latency, per-request overhead or memory figure for the callback, the bundle swap or the per-request checks.
- The public-key pin is the SHA-256 of the SubjectPublicKeyInfo as OpenSSL re-encodes it; an unusual encoding of a key could make that differ from the key bytes in the certificate. This was not tested with such a certificate.
- Streams (WebSocket, SSE, gRPC) admitted before an expiry, a revocation or the removal of a CA continue until they end; this was reasoned from the design (as for JWT), and the end-to-end file does not open such a stream.
