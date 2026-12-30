# E2d: downstream client certificates

Two parts. The first is the static part (listener `client_auth`, policy `client_cert` with mappings in the document); the second, further down ("Managed part (E2d-2)"), is the key set of client certificates distributed by the control plane. What was run for the static part, where, and what was not run: every result below was produced on one development host (macOS 26 (arm64), OpenSSL 3.6.2, PostgreSQL 17 started as a throwaway cluster by the test harness) on 2026-12-29, on the finished branch, unless the row says otherwise. Nothing was run on Linux or on amd64, and no CI result exists yet. The managed part is covered by its own section below; the checks in the table that follows are those of the static part and were not repeated for it, except where the second section says so.

## Checks

| Check | Command | Result |
|---|---|---|
| Platform spike (resumption, hot CA reload, client purpose, depth) | `cargo test -p gateway-runtime --test client_auth_spike -- --nocapture --test-threads=1` | 9 passed. The resumption matrix it prints: no setting changed, TLS 1.2 and TLS 1.3 both resume; `NO_TICKET` alone, TLS 1.2 and 1.3 both still resume; `set_num_tickets(0)` alone, TLS 1.3 does not resume and TLS 1.2 does; the session cache off alone, both resume; all three together, neither resumes. So all three settings are needed and are set |
| Config parity | `cargo test -p gateway-config --test client_auth_config_parity` and `pnpm vitest run src/schema/clientAuthConfigParity.test.ts` (in `apps/web-console`) | Rust: 5 passed, over the 90 cases of `contracts/config/test-vectors/client-auth-config-parity-v1.json`; every refusal is held to its code and pointer. Console: 5 passed |
| Policy | `cargo test -p gateway-policy` | 146 passed, 0 failed (15 of them in `tests/client_cert.rs`) |
| Runtime TLS | `cargo test -p gateway-runtime --test client_auth` | 19 passed |
| gatewayd | `cargo test -p gatewayd --bin gatewayd` | 106 passed, 0 failed, 9 ignored (the ignored ones need a Python server with grpcio, which the `Rust` workflow runs with `--ignored`; not run here) |
| Control plane, the consumer of the outbox | `pytest python/control-plane/tests/test_outbox_consumer.py` | 48 passed |
| Control plane, whole suite | `pytest -q` in `python/control-plane` (PostgreSQL 17) | 1056 passed, 1 skipped, 2 failed in 377 s. The two failures are `tests/test_core_missing.py::test_importing_the_package_without_the_core_raises_one_line_that_names_the_install_command` and `::test_the_command_prints_that_line_and_exits_4_without_a_traceback`. They come from the development host (they depend on how the Python environment there is installed) and are not caused by this slice; they were not examined further and were not run on another host |
| Console | `pnpm check:types && pnpm check:validator && pnpm typecheck && pnpm lint && pnpm vitest run` (in `apps/web-console`) | all five steps exit 0; 148 test files, 2397 tests passed (on a heavily loaded host 12 tests in 11 files timed out in the full run and passed when those files were run again on their own) |
| End to end | `pytest tests/integration/test_client_cert.py` with `GATEWAYD_BIN` set to a `gatewayd` built from the branch | 21 passed in 17 s. A real `gatewayd` serves HTTPS with `client_auth`; the tests present certificates from a throwaway CA: mapping by each kind, no certificate, a wrong CA, expired, not yet valid, a server-only extended key usage, depth, ambiguous and unmapped, scope refusal as 403, certificate and key revocation on a keep-alive connection, expiry on a live connection, a removed CA ending live connections (also on a route that binds no policy), an unreadable bundle keeping the old one, restart for mode and depth, no resumption on TLS 1.2 and 1.3, the CA expiry gauge, `ca_ref` refused by a standalone node, and the response cache not used |
| Workspace | `cargo test --workspace --locked`, `cargo clippy --locked --workspace --all-targets -- -D warnings`, `cargo fmt --all -- --check` as the `Rust` workflow runs them | all three exit 0: 1470 passed, 0 failed, 72 ignored over 57 result lines (test binaries and doc tests). The same ignored tests as in earlier slices are among the 72; they were not examined one by one |
| Demonstration document | `gatewayd check --config examples/standalone/gateway-demo.json` | valid: 21 listeners, 30 routes, 26 backends, 33 policies (two of them `client_cert`), 8 plugins, 2 plugin servers; 11 `AUTHORIZATION_NOT_BOUND` warnings, as before this slice |
| Not measured | performance budgets of spec 13 for the certificate callback and the per-request checks | no load test is part of this slice |

## Names added by this slice (for the release notes)

| Kind | Names |
|---|---|
| Capabilities | `client_auth`, `client_cert` (listed by standalone and managed nodes alike: 24 names; a managed node listed 26 at the time of this evidence, adding `secret_bundle` and `kubernetes_source`, and lists 28 since the API key slice adds `credential_sets` and `api_key`) |
| Configuration | `listeners[].client_auth` (`mode`, `ca_file`, `ca_ref`, `max_chain_depth`), policy kind `client_cert` (`mappings`, `revoked`, `allow_any_authenticated`, `identity`) |
| `auth_reason` and `reason` values | `untrusted`, and for client certificates `unmapped`, `ambiguous`, `expired`, `revoked`, `malformed` (`missing` already existed) |
| Metric | `gatewayd_listener_client_ca_not_after_seconds{listener}` |
| Warning | `NOT_ENFORCED` at `/spec/routes/{i}/policy_ids` when a route that binds `response_cache` also binds a `client_cert` policy; `SECRET_REF_UNRESOLVED` at `/spec/listeners/{i}/client_auth/ca_ref` from `gatewayd check` |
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

- The `auth_policy` and `credential_id` log fields (they came with E2b2), a CRL file and OCSP are not built.
- Nothing ran on Linux or amd64; the end-to-end file was run against a `gatewayd` built on the development host only.
- The ignored tests (72 in the workspace, 9 in `gatewayd`) were not run.
- The two failures of the control-plane suite named above were not investigated beyond noting that they do not touch this slice.
- No performance was measured: no handshake latency, per-request overhead or memory figure for the callback, the bundle swap or the per-request checks.
- The public-key pin is the SHA-256 of the SubjectPublicKeyInfo as OpenSSL re-encodes it; an unusual encoding of a key could make that differ from the key bytes in the certificate. This was not tested with such a certificate.
- Streams (WebSocket, SSE, gRPC) admitted before an expiry, a revocation or the removal of a CA continue until they end; this was reasoned from the design (as for JWT), and the end-to-end file does not open such a stream.

# Managed part (E2d-2): a key set of client certificates from the control plane

Run on 2026-12-30 on the finished branch, on one development host (macOS 26 (arm64), PostgreSQL 17 started as a throwaway cluster by the test harness), with a `gatewayd` built from the branch in the debug profile. Nothing was run on Linux or amd64 and no CI result exists yet.

## Checks

| Check | Command | Result |
|---|---|---|
| End to end, real `gatewayd --managed` and the real control plane | `pytest tests/integration/test_client_cert_managed.py` with `GATEWAYD_BIN` set to that `gatewayd` | 12 passed (the stale-set test waits about two and a half minutes; the file runs in about 4 minutes) |
| Neighbouring managed files, to show nothing regressed | `pytest tests/integration/test_api_key.py tests/integration/test_credential_redaction.py tests/integration/test_client_cert.py` | 34 passed (21 in `test_client_cert.py` and 13 in the other two); the four files together, the new one included, gave 46 passed in 454 s |
| Control plane, whole suite | `pytest -q` in `python/control-plane` (PostgreSQL 17) | 1351 passed, 1 skipped, 2 failed in 421 s. The two failures are `tests/test_core_missing.py::test_importing_the_package_without_the_core_raises_one_line_that_names_the_install_command` and `::test_the_command_prints_that_line_and_exits_4_without_a_traceback`, which depend on how the Python environment of the development host is installed and are not caused by this slice (as in the static part) |
| Workspace | `cargo fmt --all -- --check`, `cargo clippy --locked --workspace --all-targets -- -D warnings`, `cargo test --workspace --locked` | all exit 0; `cargo test --workspace --locked`: 1849 passed, 0 failed, 72 ignored over 77 result lines (the ignored ones are the same kind as before and were not run) |
| Console | `pnpm check:types && pnpm check:validator && pnpm typecheck && pnpm lint && pnpm vitest run` in `apps/web-console` | all exit 0; 155 test files, 2493 tests passed (the console is unchanged by the managed part; the run shows it still agrees with the contract) |

What the end-to-end file covers: a registered certificate is admitted with its consumer (`x-zaaf-auth-consumer: client_cert:acme`, scopes from the consumer record, a route that binds no policy still serves); an unregistered certificate is 401 `unmapped`, and a certificate of a CA the listener does not trust never reaches the route; a registration made after the node is up is admitted with no new revision (no new `managed_apply`, same deployment set generation, no restart); a revoked certificate fingerprint is refused on an open keep-alive connection (the connection that served the earlier requests carries the refusal) while another certificate of the same name is still admitted; a revoked key hash refuses a renewed certificate of the same key and not a new key under the same name; two registrations of different consumers make a certificate `ambiguous`; rotation with overlap (both leaves admitted, the old entry removed, only the new one admitted); a node restarted while the control plane is down answers 503 `credentials_unavailable` on a route whose only authenticator is the set (with or without a certificate) and still serves a route that binds nothing, writes no URI into `credentials.v1`, and is admitted again when the control plane returns; a revoked fingerprint is written to `credentials.v1` as `cert:<hash>` (with no URI and without the hash of a certificate that was not revoked), a restart with the control plane down answers 503 and the fingerprint is refused again (401 `revoked`) once the set arrives; a stale set answers 503 `credentials_stale` after the 120-second minimum limit (one test of about two and a half minutes, the only one that waits for the limit); the audit trail names certificates by their ids and by the first 16 characters of a hash, and holds no URI, no DNS name and no whole hash.

The behaviour under test was built and unit tested before this file was written, so no run against missing behaviour on the branch exists. To show the file is not vacuous it was run against a `gatewayd` built without the dynamic part (an older build): the first test fails at the publish, with `UNKNOWN_FIELD` at `/spec/policies/0/credential_set`.

## Revocation latency: measured, not promised

`test_a_revocation_reaches_the_node_within_the_bound` registers a fresh leaf per run, opens a keep-alive connection, sends one request (200), revokes the certificate fingerprint through the Admin API, and then asks on the same connection every 100 ms until the first 401. The time is counted from the moment the Admin API answered the revoke to that first 401. Over 20 runs (one node, one control plane, one machine with no other load, debug build, polling resolution 100 ms):

| Runs | Minimum | Median | Maximum |
|---|---|---|---|
| 20 | 0.51 s | 0.54 s | 0.74 s |

All twenty, in run order (seconds): 0.54, 0.53, 0.54, 0.54, 0.53, 0.54, 0.53, 0.54, 0.53, 0.74, 0.53, 0.54, 0.54, 0.54, 0.54, 0.54, 0.53, 0.51, 0.54, 0.53.

What this is and is not: a functional timing check on one node, not a benchmark and not a figure for any other setup. The design bound is 3 seconds at the 99th percentile with notifications working and 10 seconds when notifications are lost (spec 5.3); the test asserts only that every run is within 10 seconds and the median within 3 seconds, so a slow machine does not fail a correct build, and 20 runs cannot support a 99th percentile. Not measured: 50 nodes, 1,000 simulated streams, a key set at its caps, a node that is partitioned or slow to acknowledge, mass reconnects and full resynchronisation, and the variant with lost notifications. That variant was **skipped**: the control plane has no test hook that stops its `NOTIFY` listener (the harness can stop and restart the whole distributor and the Admin API only), so the 10-second bound is a design figure and untested for this slice. The 3 s figure and the 10 s figure must not be quoted as promises.

## What the set can hold

The control plane refuses a change that would take a set past 1.8 MiB (1,887,436 bytes) with 409 `credential_set_full`, estimated from the real lengths of the match values, as well as past 10,000 live rows (entries, removed entries and revocations). The arithmetic is in `docs/OPERATIONS.md`, "Limits"; in short, with 1,000 consumers of about 120 bytes each the size limit allows about 3,068 `san_uri` entries of the longest URI (512 characters), about 5,575 `san_dns` entries of the longest name (about 1,999 and 3,632 if every consumer carries the largest claims, 736 bytes), and the full 10,000 of any entry of typical length or of key hashes. `test_the_size_estimate_is_an_upper_bound_of_the_serialized_set` and `test_a_set_at_the_size_limit_answers_409` (control-plane tests) check the estimate against the serialized message, and `test_the_per_entry_and_per_consumer_costs_are_the_ones_the_documents_state` pins the costs and the counts above.

## Names added by the managed part

| Kind | Names |
|---|---|
| Capability | `client_cert_sets` (managed nodes only; a managed node lists 29 names) |
| Configuration | `credential_sets[].kind: "client_cert"`, `client_cert.credential_set` |
| Control plane | key-set `kind: "client_cert"`; `GET/POST .../cert-credentials`, `POST .../cert-credentials/{id}/revoke`, `GET/POST .../cert-revocations`; tables `cert_credentials` and `cert_revocations` (migration `0007`); audit actions `cert_credential.create`, `cert_credential.revoke`, `cert_revocation.create`; error `key_set_kind_mismatch` |
| Node | `credentials.v1` holds the hashes of revoked certificates and keys (up to 56 MiB, was 24 MiB) |

## Not done, not covered, or not measured (managed part)

- The latency bound at scale and with lost notifications (above); performance of the set build and of the per-request lookup.
- Linux and amd64, and CI.
- The console does not register or revoke certificates (`client_cert` policies are listed read-only).
- A rollback of a node to a version without client certificate sets was reasoned from the file check (it refuses the whole file) and is documented as unsupported; it was not run.
- The effect of a revocation on a WebSocket, SSE or gRPC stream admitted earlier was not run (as for the static part).
