# E2a: secret transport and listener certificates from references

What was run for this slice, where the outputs are, and what was not run. The results below were produced on one development host (macOS, Apple silicon, OpenSSL 3.6.2, PostgreSQL 17 started as a throwaway cluster by the test harness) unless the row says CI. The CI cells come from the first CI run (pull request 26, commit 9f24c51, 2026-12-28); the runs are listed under "First CI run" below.

## Checks

| Check | Command | Result |
|---|---|---|
| Spikes S1 to S3 | `cargo test --locked -p gateway-runtime --test cert_callback`, `pytest python/control-plane/tests/test_e2a_assumptions.py -s` | passed on the development host, outputs in [spikes.md](spikes.md); not run on Linux |
| Node-side tests, both architectures | `cargo test --workspace --locked` (the `Rust` workflow, amd64 and arm64) | development host, arm64 macOS only: see "Local runs" below. CI (`Rust` workflow, amd64 and arm64 Linux): 1167 passed, 0 failed, 72 ignored on each architecture, including `harden::tests::the_process_is_not_dumpable_afterwards` (the Linux `prctl` branch) |
| Lints | `cargo clippy --locked --workspace --all-targets -- -D warnings` | clean on the development host while the node-side code was written (last full run recorded with the node-side work, before the control-plane and deployment changes, which do not touch Rust). CI: the `Lint` and `Check formatting` steps passed on amd64 and arm64 |
| Dependency guard | `scripts/check-tls-backend.sh` | prints `gatewayd and gateway-distribution have one TLS backend (OpenSSL)`, exit 0, development host, 2026-12-27, with the dependency `zeroize =1.9.1` in the lock. CI: the same line on amd64 and arm64 |
| Control-plane tests | `pytest -q` in `python/control-plane` (PostgreSQL 17, amd64 only in CI) | development host: the full suite gave 1009 passed in 262 s after the key-rotation command was added, and 1011 passed, 1 skipped (the Linux-only dumpable test) after the process hardening was added; the fixes made after those runs (rotation checks, the end-to-end scaffolding) were covered by `test_rewrap.py` and the integration run, not by another full run. Earlier full runs showed one or two failures each, all caused by access tokens that expired during a slow run or by a timing limit under load (`401 invalid_token`, a 1 s validator timeout, a lock-wait timing test); each passed when rerun alone. A full run after the final review fixes (2026-12-28, development host) gave 1041 passed, 1 skipped (the Linux-only dumpable test) in 256 s. CI (`control-plane` workflow, amd64 Linux, PostgreSQL 17): 1044 passed, none skipped, so the dumpable test ran on Linux |
| Key rotation command | `pytest -q tests/test_rewrap.py` | 14 passed on the development host |
| End to end with a real node | `pytest tests/integration/test_secret_bundle.py` (amd64 only: it needs PostgreSQL) | development host (2026-12-28, after the final review fixes), together with `test_fencing.py` and `test_secret_bootstrap.py`: 39 passed, none skipped. An earlier run of the same files had one skipped test, a restart fallback that applied only if the certificate callback had failed; the callback works, so that test was removed. `test_distribution.py` once showed a `401 invalid_token` from the Admin API in a slow run and passed on rerun (12 passed). CI (`control-plane` workflow, end-to-end step with a real `gatewayd --managed`): 81 passed across the managed-mode files, `test_secret_bundle.py` included |
| Unit hardening lines | `deploy/tests/units-hardening.sh` | prints `units-hardening: ok`, exit 0, development host, 2026-12-28. The check reads the last assignment of each required line in the `[Service]` section of the unit and its drop-ins, and fails when a later line changes it (shown on scratch copies: an appended `LimitCORE=infinity`, an empty `LimitCORE=`, a drop-in and a commented-out line all fail). The two control-plane units are checked for the same five lines as the node units, which is a lighter sandbox than a node needs (no system-call filter). CI (`Package` workflow, amd64 and arm64): `units-hardening: ok` |
| Redaction canary | Rust: the `Debug` output of a secret value and of a bundle (`crates/gateway-distribution/src/redact.rs`), the error text of a bad certificate or key (`crates/gateway-runtime/tests/tls.rs`). Python: `tests/test_secret_api.py` (the audit rows hold no value). End to end: `test_no_private_key_or_secret_reaches_a_cache_a_log_a_status_or_an_audit_row` in `tests/integration/test_secret_bundle.py` | passed on the development host. The end-to-end canary searches these outputs: the audit rows, the stored ciphertext, the log of the API process, the log of the distributor, the log, status and metrics of the node, every file of the node's cache, the nodes view, the secrets listing and the answers to the create calls. It looks for each base64 line of the body of both test keys (32 characters or more), the raw private scalar of each key, that scalar in hex in lower and in upper case, as a decimal byte list, and the base64 of the whole PEM file, plus the canary text of the client secret. It does not search for the whole DER encoding of a key or for the hex of the whole file (only the scalar is searched in raw, hex and list form). The search is shown to be able to fail: the same search finds every one of those forms when they are planted in an output. The client secret it creates is not referenced by any document, so it is never sent to the node |

### Local runs

`cargo test --workspace --locked`, run on 2026-12-27 at commit 610eb94 (macOS, arm64): 45 test binaries, 1080 passed, 0 failed, 72 ignored (the ignored tests were not examined one by one; the ones seen in the output need a Python server with grpcio, which the `Rust` workflow runs with `--ignored`). The same command in CI on amd64 and arm64 Linux: see "First CI run".

### First CI run

Pull request 26, merge commit 9f24c51 (the branch with main merged in), 2026-12-28. Every workflow passed: `Rust` (run 52217403473: lint, formatting, one TLS backend, tests and end-to-end proxy tests on amd64 and arm64), `control-plane` (run 52217403463: unit tests with PostgreSQL 17 and the managed-mode end-to-end tests), `Package` (run 52217403452: packaging and `units-hardening.sh` on amd64 and arm64), `plugin-server` (run 52217403531), `web-console` (run 52217403459), `local-console` (run 52217403494) and `managed-console` (run 52217403506). Logs are kept by the CI service, not in this repository.

## Names added by this slice (for the release notes)

| Kind | Names |
|---|---|
| Capability | `secret_bundle` (managed nodes only; a standalone node never lists it and refuses a listener that uses references with `CAPABILITY_UNAVAILABLE`) |
| NACK codes | `SECRET_INVALID`, `SECRET_TOO_LARGE`, `SECRET_DIGEST_MISMATCH`, `SECRETS_DIGEST_MISMATCH` (checked on the envelope), `SECRET_MISSING`, `SECRET_UNREFERENCED`, `SECRET_REUSED` (checked when the snapshot is applied). `SECRETS_UNSUPPORTED` stays as a code, but a node of this release never produces it; an older node answers with it |
| Warning | `TLS_KEY_FILE_IN_MANAGED_MODE` (a managed node applied a listener that reads its private key from a file) |
| Proto field | `Snapshot.secrets_sha256 = 9` |
| Configuration | `tls.certificate_ref`, `tls.private_key_ref` (secret ids, `^[a-z][a-z0-9-]{0,62}$`; mixing with the file form is `INVALID_VALUE`) |
| Control-plane configuration | `secrets.keks`, `secrets.active` |
| Command | `gateway-control rewrap-secrets --config FILE [--dry-run]` |
| API | `/deployment-sets/{id}/secrets...`, `held_reason` in the nodes view (`secret_revoked`, `secret_provider_missing`, `secret_unavailable`, `tls_version`), problems `secret_unavailable`, `secret_revoked`, `secrets_not_configured`, `secret_limit`, `secret_too_large`, `secrets_too_large`, `secret_in_use`, `secret_invalid`, `secret_exists`, `secret_not_found`, `secret_busy`, `secret_kind_mismatch` (a reference names a secret of another kind: `certificate_ref` needs a `tls_certificate`, `private_key_ref` a `tls_private_key`) |
| Audit actions | `secret.create`, `secret.version`, `secret.retire`, `secret.revoke`, `secret.delete`, `secret.pin`, `secret.list` (written only for a refused list) |
| Process | `gateway_control.harden` (dumpable flag of the Python processes `serve`, `distributor` and `rewrap-secrets`), `LimitCORE=0` in the gateway units and the two example units, `harden_failed` (node) and `dumpable_not_cleared` (control plane) log events |
| Limits | 1 MiB (1,048,576 bytes) per value, 64 secrets and 3 MiB (3,145,728 bytes) per snapshot, 256 secrets per set, 100 versions per secret, 20 versions listed per secret, secret versions of 1 to 64 characters of `A-Z a-z 0-9 . _ -` |
| Dependency | `zeroize =1.9.1` (see below) |
| Behaviour | a managed node connects with TLS 1.3 as its minimum (it was 1.2) |

## Decisions that differ from the design text

- **Key rotation command.** The design text described `rewrap-secrets --from <kek_id> --to <kek_id>` in batch transactions. The command as shipped takes the active key from the `secrets` section, moves one version per statement in autocommit mode, can be interrupted and run again, and prints counts and, for failures, the ids of the keys involved. The design text now says so.
- **Audit actions.** `secret.list` was added to the design's action list: a refused (403) list is audited like every refused request, and nothing else about a list is.
- **Private key files in managed mode.** The design text disagreed with itself (references required, or files allowed). Files stay allowed, so a node that must restart without the control plane can still serve a listener; the node logs `TLS_KEY_FILE_IN_MANAGED_MODE` so the weaker option is visible.
- **`SECRET_MISSING` and `SECRET_UNREFERENCED`** are produced when the snapshot is applied (they need the parsed document), at the pointer of the reference or at `/secrets/<id>`.
- **Revoked versions.** A revoked version is not sent, the node keeps what it runs, and the nodes view shows `held_reason`. A version a node already holds stays in use there until a new revision is sent. No automatic rollback.
- **Deleting a secret** that any revision has pinned is refused, so the ciphertext of a revoked version stays in the database and in its backups. The design text expects ciphertext to be purged after a retention time; that purge is not built.
- **A `client_secret` kind** is stored and sent but nothing consumes it. Its digest is a plain SHA-256 (the node's contract), so a person who can read the database can test guesses against a short secret. The control plane requires at least 16 bytes and shows no digest prefix for that kind; whoever first uses the kind has to decide how its digest is protected.
- **Dependency `zeroize =1.9.1`** was chosen instead of an in-tree helper that overwrites memory with volatile writes. It was available, has one version in the lock, is licensed `Apache-2.0 OR MIT`, needs Rust 1.85 or newer, adds no crate and no TLS backend with default features, and left `scripts/check-tls-backend.sh` passing. The lock diff is the `zeroize` entry and the edge from `gateway-config` only. Version 1.9.2 exists; 1.9.1 stays pinned as checked.

## Not done, not covered, or not measured

These are stated as they are; none is softened.

- A certificate that is not yet valid is accepted when it is loaded. Only expiry is checked, for files and for secrets.
- The wipe of a secret after a failed verify is not observable by a test. A test counts calls to the wipe function when a value or a bundle is dropped; that the compiler keeps the writes, and that no other copy of the value exists (transport buffers, the Python processes), cannot be shown by a test.
- The Linux branches of the process hardening (`prctl(PR_SET_DUMPABLE, 0)` in the node and in the Python processes) can only be compiled and run on Linux, so they are exercised in CI only. They were not run on the development host, and no CI result exists yet. The test of the node asserts that `/proc/self/fd` is still readable after the flag is cleared, which the `process_open_fds` gauge needs; if it fails on the first Linux run, the metrics table of `docs/OPERATIONS.md` has to say that such a node may not report that gauge.
- The integration tests that need Linux run in CI only, and so do the tests of both Linux architectures; nothing ran on Linux, arm64 or amd64, on the development host, and no CI result exists yet.
- The bound on TLS session resumption is untested. The node sets no session lifetime, so the TLS library default applies (2 hours according to the OpenSSL documentation, not measured). What was tested is that a resumed session does not call the certificate callback and keeps the certificate it resumed, and that the next full handshake gets the new one (macOS host, TLS 1.2 and TLS 1.3).
- What the distributor's gRPC server reports as `ssl_tls_version` for a client limited to TLS 1.2 was not observed; it accepts such a client. The rule that holds a snapshot with secrets unless the stream reports `TLSv1.3` is safe either way, and the hold is shown as `held_reason: "tls_version"`.
- A key rotation on a large database was not measured (a version is one small row, and each is committed on its own).
- No performance was measured for this slice: no latency, throughput or memory figure for the bundle, the certificate callback or the rewrap.
- `ruff` and `mypy` were not run on the Python code and `shellcheck`, `systemd-analyze` and `actionlint` were not run on the scripts, units and workflows (not installed on the development host); the workflows' own lint steps run them in CI.
- The unit files were checked for their hardening lines only (`units-hardening.sh` reads the files); no unit was started under systemd. The control-plane and distributor units are examples that `install.sh` does not install.
- The console contract was regenerated for the new listener fields (`pnpm gen:types`, `pnpm gen:validator`; commit 7e9cb16): `ListenerTls` has the two reference fields and all four fields are optional, and the embedded schema accepts exactly one of the file pair or the reference pair. Both generators pass their `--check` and `tsc --noEmit` is clean. The console UI was not changed: it has no editor for the reference fields, and the listener pages label any listener that has a `tls` block as using files, also when it uses references.
- Two hazards stay with the operator: retiring a version does not stop a revision that already pins it from being sent, and a certificate and key whose newest versions were added at different times can be pinned as a mismatched pair (the node refuses it with `TLS_INVALID`, which is permanent, so the rollout halts). A publish-time check that the pinned certificate matches the pinned key is not built.
- A node that restarts while the control plane is down cannot serve a listener that uses references; this is the design (no secret on the node's disk), documented in `docs/OPERATIONS.md`.

## Where the checks of the Kubernetes work look for E2a

| # | What the Kubernetes controller needs | Shown by |
|---|---|---|
| 1 | `Snapshot.secrets` and `Snapshot.secrets_sha256` exist in both generated proto trees; a provider other than the managed one can fill them | `tests/test_proto.py` (`test_the_secret_bundle_digest_is_field_9`); the `SecretProvider` seam in `distributor/secret_provider.py` |
| 2 | The snapshot message is built from pins and an `open_value` callback | `tests/test_secret_provider.py` |
| 3 | The node lists `secret_bundle`, and the distributor requires it for a document that references a secret | `apps/gatewayd/src/serve.rs` (managed-only capability list), `apps/gatewayd/tests/managed_cli.rs` and `tests/test_secret_provider.py` |
| 4 | The node's bundle checks and NACK codes are the contract: the table above, the digest vector `contracts/config/test-vectors/secrets-sha256-v1.json` and the end-to-end scenarios in `tests/integration/test_secret_bundle.py` | as listed |
| 5 | A listener with `certificate_ref` and `private_key_ref` serves the certificate from the bundle and a new version replaces it without a restart | `crates/gateway-runtime` tests (`cert_cell`, `reload`, `tests/tls.rs`) and the rotation scenario of `test_secret_bundle.py` |
| 6 | Secret values are held in memory only and never reach a log, a status, a cache or an error | the redaction canary row above (with its limits) |
