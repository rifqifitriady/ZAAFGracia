# E2b2: API keys, consumers and the credential channel

What was run for this slice, where the outputs are, and what was not run. The results below were produced on one development host (macOS 27.3, Apple silicon, PostgreSQL 17.12 started as a throwaway server for the tests), on 2026-12-30, from the committed tree of this slice. Nothing ran on Linux, on amd64 or in CI.

## Priority

Features and capabilities come first in this slice. No load test, benchmark, fan-out run or timing measurement was written or run, and no performance figure appears in the code, the tests or the documents. The tests assert functional behaviour only.

## Checks

| Check | Command | Result |
|---|---|---|
| Formatting | `cargo fmt --all -- --check` | clean |
| Lints | `cargo clippy --workspace --all-targets --locked -- -D warnings` | exit 0 |
| Node-side tests | `cargo test --workspace --locked --no-fail-fast` | 57 `test result` lines, 1517 passed, 0 failed, 72 ignored (existing long-running tests; this slice adds none) |
| Control-plane tests | `pytest tests --ignore=tests/integration` in `python/control-plane` (PostgreSQL 17) | 1248 passed, 1 skipped, 2 failed. The 2 failures are the tests of the start-up error for a missing distributor core (`tests/test_core_missing.py`): they run a clean interpreter and need both Python packages installed with pip, which the interpreter of this run did not have. They were not run in a passing configuration |
| Distributor core tests | `pytest tests` in `python/distributor-core` | 68 passed, 1 failed. The failure is the independence test (`tests/test_independence.py`), which also needs the core installed with pip; not run in a passing configuration |
| End to end with a real node | `test_distribution.py`, `test_fencing.py`, `test_rollout.py`, `test_secret_bundle.py`, `test_secret_bootstrap.py`, `test_api_key.py`, `test_credential_redaction.py` in `tests/integration` (debug `gatewayd`) | 72 passed, of which 13 are new (12 in `test_api_key.py`, 1 in `test_credential_redaction.py`) |
| End to end, identity and cache | `test_authorization.py`, `test_identity_headers.py`, `test_response_cache.py` in `tests/integration` | 96 passed (existing files, run to show the slice leaves them unchanged) |
| Console | `pnpm exec vitest run`, `pnpm exec tsc --noEmit -p .`, `pnpm exec eslint .`, `pnpm check:types`, `pnpm check:validator` | 147 test files and 2318 tests passed; the contract files are up to date; lint and types clean |
| Standalone refusal | `gatewayd check` and `gatewayd serve` on `examples/standalone/gateway-demo.json` | `check` accepts it (21 listeners, 30 routes, 26 backends, 33 policies; 35 after the merge with main adds its two `client_cert` policies, still with 11 `AUTHORIZATION_NOT_BOUND` warnings); `serve` exits with `CAPABILITY_UNAVAILABLE` for the key sets and for each `api_key` policy |
| Shared vectors | `api-key-v1.json` read by `gateway-policy` and `test_api_keys.py`; `required-capabilities-v1.json` (two cases added) read by `test_outbox_consumer.py` and the `gatewayd` serve tests | passed on both sides (inside the suites above) |
| Dependency baseline | `grep -c '^name = "\(hmac\|secrecy\)"' Cargo.lock`, and `git diff main -- Cargo.lock` | no `hmac` or `secrecy` crate in `Cargo.lock`; the slice adds no crate (the keyed digest uses OpenSSL, as the node already does for JWT); `Cargo.lock` gains three dependency edges between crates it already holds: `gateway-distribution` on `gateway-policy`, and `gateway-policy` on `arc-swap` and on `zeroize`; `subtle` stays transitive only |
| Redaction | `tests/integration/test_credential_redaction.py` | the secret half of a key, its raw bytes and their hex, list and base64 spellings are found in no log, status, metrics, cache file, API answer or database row; the search finds them when they are planted |

The table above describes the slice before it was merged with main. After the merge with main and the final review fixes, on the same host and from the committed tree:

| Check | Result |
|---|---|
| `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings` | clean, exit 0 |
| `cargo test --workspace --locked` | 76 test binaries, 1803 passed, 0 failed, 72 ignored |
| Control-plane tests (PostgreSQL 17) | 1252 passed, 1 skipped, 2 failed (the same two `tests/test_core_missing.py` tests as above) |
| Distributor core tests | 73 passed, 1 failed (the independence test, as above) |
| Kubernetes controller tests | 509 passed |
| `test_client_cert.py`, `test_authorization.py`, `test_identity_headers.py` (release `gatewayd`) | 54 passed |
| `test_api_key.py`, `test_credential_redaction.py` (release `gatewayd`) | 13 passed |
| Console (after the merge; the final fixes change no console file) | 155 test files and 2492 tests passed; types, lint and both generator checks clean |

## Names added by this slice

Capabilities `credential_sets` and `api_key` (managed only; after the merge with main a standalone node lists 24 names and a managed node 28, with `secret_bundle`, `kubernetes_source`, `credential_sets` and `api_key`); policy kind `api_key`; `spec.credential_sets[]`; problem codes unchanged (`UNKNOWN_REFERENCE`, `DUPLICATE_ID`, `INVALID_VALUE`, `CONFLICTING_POLICIES`, `MISSING_DEPENDENCY`); start-up warnings `CREDENTIAL_STALE_ACCEPT` and `CREDENTIALS_NOT_PERSISTED`; events `credential_set_stale`, `credential_set_recovered` and `credential_key_sets_full`; NACK code `CREDENTIALS_PENDING` (temporary); NACK codes `CREDENTIAL_BASE_MISMATCH`, `CREDENTIAL_SET_INVALID`, `CREDENTIAL_SET_TOO_LARGE`, `GENERATION_CONFLICT`, `EPOCH_STALE`, `NOT_READY`; metric `gatewayd_auth_total`; the credential set families of `/metrics` and the `credentials` list of `/v1/status`; cache file `credentials.v1`; migration `0005_credentials.sql`; held reason `credentials_pending`; API error `credential_set_full`, `key_set_in_use`, `credential_set_unknown`.

## Known limitation: a key set that a revision stops declaring

A node keeps a key set only while its desired revision or the newest published revision declares it (design section 5.2, rules 6 and 7). Once neither of them declares a key set, the distributor stops sending it: no more changes (revocations included) and no more confirmations, and the node's copy is dropped. This is bounded by the `max_stale_seconds` of the key set, so it fails closed: a node that still runs an older revision which uses the key set answers 503 `credentials_stale` once the limit passes (or accepts what it holds for `stale_grace_seconds` more under `accept_last_known`). It does not keep serving old keys indefinitely. Operators should publish the revision that stops using a key set only after the routes no longer need it. The behaviour is covered by the lane tests (`test_credential_lane.py`, `test_credential_consumer.py`) and by the node registry tests; the time it takes was not measured.

## Not measured

Each row is a figure or a run that the design asks for and that this slice did not produce, by decision. The behaviour behind each row is tested functionally; the number is not known.

| Item | Where the design asks for it | State |
|---|---|---|
| Budgets for the key check, the credential lookup and the policy step | spec section 13 | not measured |
| Baseline run before the slice | spec section 18 | not run |
| Revocation reaching 50 connected nodes within 3 s (p99) | spec acceptance FR-31 | not measured; the end-to-end tests assert that a connected node refuses a revoked key within a few seconds |
| Fan-out to 1,000 simulated streams | spec section 13 | not run |
| Resync after a partition and after a restart of the control plane | spec section 13 | not measured; the behaviour is covered by the lane and channel tests |
| Soak run | spec section 18 | not run |
| CI on Linux, amd64 and arm64 | the `Rust` and `Control plane` workflows | not run |
| Canary of a release build with real keys against a staging control plane | spec section 23 | not run |
| Tests on Linux arm64 | spec section 23 | not run (the node-side and control-plane suites above ran on arm64 macOS only) |
