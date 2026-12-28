# Secret transport to nodes and listener certificates from references (E2a) Implementation Plan

**About this plan:** these are the design notes of E2a as they were written, kept as the record of the order of the work and of the decisions. The first three tasks were spikes (the certificate callback, the TLS facts on the Python side, and the generated-code and dependency checks); each ended with a pass or fail recorded in `docs/evidence/credentials-e2a/spikes.md`, and each states which fallback applied if it had failed. The slices E2b1, E2b2, E2c and E2d are outlined at the end; each gets its own detailed plan once the slice before it has merged.

**Goal:** a managed node can receive TLS private keys and certificates as secrets over the existing mutually authenticated stream, verifies them by digest, keeps them in memory only, serves an HTTPS listener from them and rotates the certificate without a restart (or, if the spikes say it cannot, with the documented restart path). The control plane stores the secrets encrypted under a key held outside the database, pins the versions each revision uses, refuses to send or promote a revision whose pinned version was revoked, and has a procedure and a command to rotate its key-encryption key. The same node-side transport serves the Kubernetes source (`docs/design/specs/2026-12-24-kubernetes-k1-design.md`), which supplies the same `SecretMaterial` messages from Kubernetes Secrets.

**Architecture:** `Snapshot.secrets` (already in `control.proto`, refused by every node today) becomes live behind the node capability `secret_bundle`. A new `Snapshot.secrets_sha256` binds the bundle to the snapshot. The node side gets one `Secret`/`SecretBundle` type (in `gateway-config`, because both the distribution client and the runtime need it and the runtime does not depend on the distribution crate), checks in `envelope::verify`, reference checks when a snapshot is compiled, a certificate cell per HTTPS listener that Pingora's `certificate_callback` reads on every full handshake, and a staged swap in the reloader so a bad certificate is a NACK and a good one replaces the old without a restart. The control plane gets migration `0004_secrets.sql`, a key-encryption-key module, a secret store with AES-256-GCM envelope encryption, the secret endpoints, per-revision pinning (`revision_secrets`), a provider seam (`SecretProvider`) that the distributor's plan loader and message builder call, a hold-back for revoked pins, a re-wrap command and example units with core dumps disabled.

**Tech Stack:** Rust (`gateway-config`, `gateway-distribution`, `gateway-runtime`, `gatewayd`, `proto-gen`; OpenSSL through the `openssl` crate and Pingora 0.9.1), Python 3.12 or newer (`gateway-control`: FastAPI, psycopg, grpcio, `cryptography` 50.0.2 for `AESGCM`), PostgreSQL 17 for the control-plane tests, bash for the unit file checks, the existing integration harness in `tests/integration`.

**Source of truth:** `docs/design/specs/2026-12-24-credentials-e2-design.md` (the spec; section numbers below refer to it). This plan implements only **E2a** (spec section 18). E2b1, E2b2, E2c and E2d are outlined in the last part and are not started. The managed control plane is C1, C2 and C3 (specs `docs/design/specs/2026-12-14-control-plane-c1-design.md`, `2026-12-14-distribution-c2-design.md`, `2026-12-15-managed-rollout-c3-design.md`; the Kubernetes design is `2026-12-24-kubernetes-k1-design.md`). The owner approved every recommendation of the spec (D1 to D17 and D-A to D-J); decisions that K1, K2 and K3 take and that touch E2a are working choices.

**Verified in the repository before this plan was written** (read, not remembered; line numbers are for the commit this plan is written on):

- `contracts/proto/gateway/control/v1/control.proto`: `Snapshot` uses field numbers 1 to 8 (`secrets = 6`, `max_stale_seconds = 7`, `minimum_runtime_version = 8`), so `9` is free; `SecretMaterial` has `secret_id`, `version`, `media_type`, `value`, `sha256` (1 to 5). The comment on `Snapshot.secrets` says nodes NACK a non-empty list with `SECRETS_UNSUPPORTED`. The generated Rust derives `Clone, PartialEq, Eq, Hash, ::prost::Message` for every message, so `Debug` of `SecretMaterial` prints `value`.
- `crates/gateway-distribution/src/envelope.rs`: `verify(snapshot, runtime_version)` returns `SECRETS_UNSUPPORTED` at pointer `/secrets` as its first check whenever the list is non-empty (line 146 onward); `MAX_PAYLOAD_BYTES = 4_194_304`; `RevisionKey` has five fields (`source_id`, `epoch`, `generation`, `snapshot_id`, `payload_sha256`) and is built at `envelope.rs:247`, `cache.rs:389`, and in tests at `client.rs:1574`, `status.rs:360` and `:407`, `apps/gatewayd/src/managed.rs:1069` and `:1094`. `VerifiedSnapshot` derives `Debug, Clone` and holds `payload: Vec<u8>`.
- `crates/gateway-distribution/src/client.rs`: `DECODE_CAP` is 8 MiB (line 41); `TEMPORARY` is `["RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY"]` (line 150); `ENVELOPE_CODES` (line 155) lists six codes, `SECRETS_UNSUPPORTED` among them; `Fencing::on_snapshot` calls `envelope::verify(snapshot, &self.runtime_version)` and then `fence::decide`. `crates/gateway-distribution/src/fence.rs` row 6 compares `payload_sha256` only.
- `crates/gateway-distribution/src/cache.rs` writes `secrets: Vec::new()` and rebuilds the envelope from the stored document (line 389 onward), so a cached snapshot never has a bundle.
- `crates/gateway-distribution/src/connector.rs` is where the node builds its TLS client for the stream; the minimum version there is TLS 1.2 (spec L3).
- `apps/gatewayd/src/serve.rs:35`: `pub(crate) const CAPABILITIES: [&str; 19]`, last name `python_plugins`; it feeds `/v1/status` in standalone (`serve.rs:721`) and managed mode (`managed.rs:752`) and the managed `Hello` through `capabilities()` (`managed.rs:143`).
- `unavailable_capabilities(&CompiledConfig)` (`crates/gateway-runtime/src/capability.rs:25`) is an empty function with three call sites: `serve.rs:680`, `reload.rs:364` and `managed.rs:584`; `crates/gateway-runtime/tests/runtime.rs` calls it ten times.
- `crates/gateway-runtime/src/tls.rs`: `listener_tls` builds one `TlsSettings` per HTTPS listener from two files with `SslAcceptor::mozilla_intermediate_v5`; `listener_certificate_not_after` reads the certificate file again; `restart.rs:listener_changes` compares `old.tls != new.tls` and reports `RESTART_REQUIRED`. `ListenerTls { certificate_file, private_key_file }` is in `crates/gateway-config/src/model.rs:105`, checked in `structure.rs:27-34`, required by `contracts/config/native-v1alpha1.schema.json` (lines 250 to 264).
- `crates/gateway-runtime/src/reload.rs`: `Reloader::apply_bytes(trigger, bytes)` and `run_loaded` (load, `unavailable_capabilities`, restart check, `prepare_with_deadline`, publish); `BytesLoader = dyn Fn(&[u8]) -> Result<Loaded, Vec<Problem>>`; `ReloaderParts` is built at seven places (`reload.rs:544` in tests, `tests/reload.rs:61` and `:692`, `sighup.rs:154`, `admin.rs:766`, `serve.rs:514` and `:729`), which is why this plan adds a builder method instead of a field.
- `apps/gatewayd/src/managed.rs`: `load_snapshot(bootstrap, bytes)` (line 348) is the one function every managed snapshot goes through; `snapshot_paths` (line 377) lists the files a snapshot names; `ManagedApply::apply` (line 487) calls `reloader.apply_bytes(Trigger::Managed, &snapshot.payload)` or `apply_first`; `prepare_first(bootstrap, load, snapshot)` (line 578) calls `serve::prepare_first(config, dir)` (`serve.rs:385`), which calls `listener_tls`.
- Pingora 0.9.1 (read in `~/.cargo/registry`): `pingora_core::listeners::TlsAccept` has `certificate_callback(&self, &mut TlsRef)` and `handshake_complete_callback`; `TlsSettings::with_callbacks(Box<dyn TlsAccept + Send + Sync>)` builds an acceptor with no certificate; `handshake_with_callback` (`protocols/tls/boringssl_openssl/server.rs:49`) calls `start_accept`, which installs a certificate callback that always suspends (`ext::suspend_when_need_ssl_cert`), then runs `certificate_callback` when the handshake paused, then resumes. A resumed session has no certificate selection and does not call it. `pingora_openssl::ext` has `ssl_use_certificate`, `ssl_add_chain_cert`, `ssl_use_private_key`. Pingora's own test `test_async_cert` does this with an acceptor that has no certificate.
- `prost-build 0.14.6` has `Config::skip_debug`, `tonic-prost-build 0.14.9` has `Builder::skip_debug` (line 731) and `prost-derive 0.14.6` implements the `skip_debug` attribute, so the generated `SecretMaterial` can be left without `Debug` and given a redacting one by hand (spec O13, read here, still to be shown by a build in Task 2).
- `Cargo.lock` has no `zeroize`, `secrecy` or `hmac`; spike S2 later found `zeroize` 1.9.1 in the local registry and decided to add it (pinned `=1.9.1`, workspace dependency); `arc-swap` is a workspace dependency; `subtle` is present only transitively. `scripts/check-tls-backend.sh` is the only dependency guard in CI (no `cargo deny` or `cargo audit` configuration exists in the tree); `artifacts/dependency-baseline.json`, named by the implementation plan (line 41), is not in the repository.
- `python/control-plane`: migrations `0001_initial.sql`, `0002_distribution.sql`, `0003_rollout.sql` (the runner records a checksum per file); `distributor/plan_cache.py` `SetSnapshot.message()` builds the snapshot message and `server.py:_send` (line 432) writes it; `distributor/capabilities.py` `NAMES` has 13 names and `required_capabilities(document, *, max_stale_seconds)`; `publish.py` `unchanged(latest, sha, policy)` compares content and staleness limit only and `revisions_store.insert` is called inside the publish transaction; `audit.py` `DETAIL_KEYS` is an allow-list; `settings.py` `_private_file` checks the mode (0600 or 0400) and not the owner; `tests/test_proto.py` pins `DESCRIPTOR_SHA256`; `problems.read_json` builds 422 messages from pydantic's `type`, `loc` and `msg`, never from the input.
- CI: `.github/workflows/rust.yml` job `verify` runs on amd64 and arm64 (`ubuntu-24.04`, `ubuntu-24.04-arm`) and runs `tests/integration` with an explicit `--ignore` list of the managed-mode files (lines 112 to 115); `.github/workflows/control-plane.yml` job `control-plane` runs only on `ubuntu-24.04` with a PostgreSQL 17 service and names the managed end-to-end files explicitly (lines 127 and 128); both regenerate the proto code and fail on a diff.
- Existing tests that assert `SECRETS_UNSUPPORTED` against a real node and must change when the node gets the capability: `tests/integration/test_fencing.py:125` and `tests/integration/test_secret_bootstrap.py:423`; `docs/OPERATIONS.md:383` lists the code.
- `deploy/` has units for `gatewayd` and `gatewayd-managed` and the plugin server only; there is no unit for the control plane or the distributor, and neither unit sets `LimitCORE`.

**Checked before this plan was written:** every symbol, file and line cited above exists as written; the proto field number 9 is unused; nothing here was compiled or run. Code in the tasks was written against the code read above and has not been compiled; each task's first step runs the new test and expects the stated failure, so a mismatch shows at once.

## Global Constraints

Every task's requirements include this section. Values are copied from the spec; the section is in brackets.

**Section 9 of the spec, in full (E2a implements all of it).**

#### 9.1 Two kinds, two paths

| | Config-bound secrets | Credential state |
|---|---|---|
| Examples | Listener private key and certificate chain, `client_auth` CA bundle (if a ref), introspection client secret, outbound credentials of later extensions | API key verifiers, `verifier_key` of the key set, revocations, certificate mappings |
| Carrier | `Snapshot.secrets` (`SecretMaterial`) | `CredentialSet` (verifier keys inside it also use `SecretMaterial`) |
| Version binding | Pinned per revision at publish (id, version, sha256); changes with the revision | Own `(epoch, generation)` per key set |
| Rollout | Canary and promotion as the revision | Immediate to all capable nodes |
| Rollback | Old revision pins old versions; refused if one is revoked | Not rolled back; monotonic |
| In the document | Only the reference `secret_ref` id | Only the key set id |

Public material (certificate chains, CA bundles) may still use either a file path or a reference; only private keys, verifier keys and client secrets must be secret references in managed mode.

The carrier is source-neutral. What fills `Snapshot.secrets` is a **provider** (§9.7): in managed mode the PostgreSQL tables of §9.2, in Kubernetes-native mode the Kubernetes source adapter reading Secrets. The node does not know which.

#### 9.2 Control-plane storage

New tables (migration `0004_secrets.sql` for E2a, `0005_credentials.sql` for E2b2, §10.2). Secret values are stored as envelope ciphertext:

- A random 256-bit data key per secret version encrypts the value with **AES-256-GCM** (random 96-bit nonce, `cryptography`'s `AESGCM`); additional authenticated data binds `(set_id, secret_id, version, kind)` so a row cannot be copied under another id.
- The data key is wrapped with a **key-encryption key (KEK)** that lives outside the database, with **AES-256-GCM** as well (a second random 96-bit nonce; so each row has two nonce columns, `nonce` for the value and `wrap_nonce` for the wrapped key; the wrapping AAD is `(kek_id, "wrap-v1")`). The KEK is a 32-byte file read at start, identified by `kek_id` stored with each row. Wrapping goes through a small `KeyWrap` interface so a KMS adapter can replace the file later (D4).
- `verifier_keys` rows use the same scheme; their value AAD is `(set_id, key_set, vk_version, "verifier-key")`.
- The API never returns a secret value after creation (write-only): endpoints return metadata (`id`, `version`, `kind`, `sha256`, timestamps, `retired_at`, `revoked_at`). The `sha256` of a high-entropy secret reveals nothing usable; of a low-entropy one (a short client secret) it could, so metadata exposes only the first 8 hex characters.
- The control-plane API process (accepts new values) and the distributor (reads values to send) both need the KEK in v1; the HTTP surface and the audit log never hold plaintext. Splitting write and read with an asymmetric wrap is listed as a hardening option (D4).
- Every `verifier_key` is generated by the control plane (32 random bytes), never uploaded.
- Backups: the database backup holds ciphertext only; the KEK is backed up separately. Losing the KEK loses the secrets (re-upload and new credentials), documented in the runbook.
- **KEK file check.** The file must have mode 0400 or 0600 **and** be owned by the user the process runs as; startup refuses otherwise. This adds an owner check to the C2 §7.1 mode check it is modelled on (the distributor's TLS key check), which today verifies the mode only.

#### 9.3 Transport and envelope

- Encryption in transit is the existing CP–DP mTLS stream (TLS 1.2 minimum on the node side, `crates/gateway-distribution/src/connector.rs`; the minimum on the distributor side is an open check, §22 O5). **Decision D-D (open):** a stream that carries private keys and verifier keys should not run below TLS 1.3. Recommendation: raise the minimum to TLS 1.3 on both the distributor and the node in the E2a release (the stream is gateway-to-gateway, so no third-party client is affected) and say so in the upgrade notes. Until the owner decides, the spec's text and tests assume the recommendation. No secret travels on any other channel, and none is added to the HTTP admin API's responses.
- The node's `Hello` lists `secret_bundle`; the distributor sends non-empty `Snapshot.secrets` only to such nodes, and only secrets that the revision's document references (least privilege). A revision that references a secret needs `secret_bundle` in `required_capabilities`.
- **The bundle is bound to the snapshot.** `Snapshot` gains `bytes secrets_sha256`: SHA-256 over the lines `"<secret_id> <version> <sha256 hex>\n"` of the bundle sorted by `secret_id` (an empty bundle has an empty field, not the digest of the empty input; a node refuses a non-empty digest for an empty bundle and an empty one for a non-empty bundle). It is the same definition the Kubernetes source ledger uses (§9.7). `envelope::verify` recomputes it from `Snapshot.secrets` and rejects a difference (`SECRETS_DIGEST_MISMATCH`). The duplicate-delivery rule of C2 §6 (same `(epoch, generation)`) now requires an equal payload digest **and** an equal `secrets_sha256`, else `GENERATION_CONFLICT`, and the node's `unchanged()` comparison includes it. Without this, a bundle could be swapped under an unchanged payload hash (TD §11 asks that every secret reference be bound to a version and a SHA-256; conflict C-7).
- `envelope::verify` replaces the early `SECRETS_UNSUPPORTED` return for capable nodes by these checks, in this order, each failure a NACK with a pointer `/secrets/<i>` and a fixed message that never contains a value:

| Code | Condition |
|---|---|
| `SECRET_INVALID` | `secret_id` not matching `^[a-z][a-z0-9-]{0,62}$` (the Kubernetes source's `s-<24 hex>-crt` ids match), duplicate id, empty or over-long `version` (≤ 64) or one with a character outside ASCII letters, digits, `.`, `_`, `-`, `media_type` not `application/x-pem-file` or `application/octet-stream`, empty value |
| `SECRET_TOO_LARGE` | one value over 1 MiB, more than 64 secrets, or secrets over 3 MiB in total (payload ≤ 4 MiB plus secrets ≤ 3 MiB stays under the 8 MiB decode cap) |
| `SECRET_DIGEST_MISMATCH` | `sha256(value)` differs from `SecretMaterial.sha256` |
| `SECRETS_DIGEST_MISMATCH` | the recomputed `secrets_sha256` differs from the snapshot's |
| `SECRET_MISSING` | a `*_ref` or `ca_ref` in the compiled document names an id not in the bundle |
| `SECRET_UNREFERENCED` | a bundled id is referenced nowhere |
| `SECRET_REUSED` | an id and version the node already holds arrives with a different digest (TD §11: ids and versions are never reused for other content) |

  `SECRETS_UNSUPPORTED` stays for nodes without the capability. The control plane stores `(secret_id, version, sha256)` per revision (`revision_secrets`), so a secret change is a change of the revision and cannot hide behind an identical config hash (TD §11).
- Secret-only rotation: publishing a revision whose bytes equal the previous one but whose pinned secret versions differ must create a new generation. `unchanged()` in `publish.py` therefore also compares the secret-binding digest (the same way it already compares `max_stale_seconds`).
- **Held back when a pinned version is revoked.** Before sending any snapshot, and before promoting a rollout, the distributor checks that every pinned `(secret_id, version)` is not revoked. If one is, the snapshot is not sent (the node stays on its active revision), the rollout cannot be promoted, and `/nodes` shows the reason `secret_revoked`; a log event names the secret id and version. This closes the case where a revocation arrives after a revision was published but before a node received it.

#### 9.4 Node handling and redaction

- **Memory only.** The disk cache (`snapshot.v1`, `contact.v1`) never contains secret values (`secrets: Vec::new()` in `cache.rs`; the no-secrets test of C3 §16.5 grows to cover bundle contents). A node restarted while the control plane is down cannot activate a cached revision that has `*_ref` fields; it waits for the stream like a cold start (the C3 startup wait). Deployments that must restart with the control plane down keep using mounted files for listener TLS (`certificate_file`/`private_key_file` still work and are mutually exclusive with the refs). Persisting secrets encrypted on the node (a TPM or a systemd credential) is not in v1 (D5). The only credential-related file on the node is the non-secret fence file `credentials.v1` of §5.2.
- **Types.** Secret bytes live in one `Secret` newtype (new module in `gateway-distribution`) with no `Serialize`, no `Display` and no `Clone`, and a hand-written `Debug` that prints `[redacted]`. The prost-generated `SecretMaterial` derives `Debug` and `Clone` and would print or copy the value, so: `envelope::verify` moves `value` out of the message with `std::mem::take` into a `Secret` as soon as the digest is checked, leaving an empty vector in the message; the message type used past that point is a wrapper without `Clone`; and the generated `Debug` is replaced by a redacting implementation if the pinned `prost-build` supports `skip_debug` (otherwise a wrapper type owns the field and the generated type is never formatted; §22 O13). A `{:?}` canary test formats every type that can hold a value. The buffers of the received protocol message (the decode buffer of tonic/prost) are **not** zeroized: that is an accepted residual risk, listed in §20.2 beside `mlock`. The value is zeroized on drop, which needs a small zeroizing dependency (`zeroize`, to be checked against the dependency baseline, §22 O4) or an in-tree helper with volatile writes.
- **Plaintext on the Python side.** In the distributor, decrypted values exist only inside the cached snapshot that is about to be sent and in the one `CredentialSet` message being built; they are not logged, not placed in exceptions (exceptions carry ids), and are dropped with the cache entry. Python cannot guarantee zeroing; this is stated, not hidden.
- **Consumption, then drop.** A private key is parsed into an OpenSSL key object at prepare, then the PEM bytes are zeroized; the verifier key becomes an HMAC key object and the raw bytes are zeroized; the introspection client secret stays in a `Secret` for the policy's life. Only the `Arc<Snapshot>` generation that uses a secret holds it; when the generation drains, it is freed.
- **Errors never echo.** Parse failures of secret material report `SECRET_INVALID` or `TLS_INVALID` with a pointer, not bytes (consistent with `tls.rs`: "Messages never contain file paths, file contents or key material").
- **Process hardening.** `LimitCORE=0` in `deploy/vm/gatewayd-managed.service` and `gatewayd.service`, `PR_SET_DUMPABLE` cleared at startup, swap guidance in the runbook (encrypted or disabled swap; `mlock` of OpenSSL heap pages is not achievable and is accepted as residual risk, §20). The control plane and the distributor hold the KEK and all plaintext, and `deploy/` has no unit for them today: E2a adds example units with `LimitCORE=0`, `NoNewPrivileges`, a private tmp, and the same dumpable setting at process start (D-I).
- **Never visible**: `/v1/status`, `/metrics`, `explain`, `check`, the access log, event lines, panics and `ApplyError` messages carry ids, versions, counts and ages, never values (§12).

#### 9.5 Listener certificates from references

The `tls` object gains an alternative form: `{ "certificate_ref": "<id>", "private_key_ref": "<id>" }`, exactly one form per listener (`INVALID_VALUE` when mixed). With references a managed node builds the TLS acceptor from bundle material, and a certificate **rotation** is a new revision that pins new versions: the listener's certificate is served through Pingora's `certificate_callback` (an `ArcSwap` cell updated by the new generation), so rotation needs no restart. If the callback route proves unusable (§22 O1), the listener TLS change stays `RESTART_REQUIRED` and E2a ships delivery only, with rotation by rolling restart; the feature matrix says which (D17).

The same mechanism serves the Kubernetes source: K1 reads Kubernetes TLS Secrets itself (the control-plane database does not exist in Kubernetes-native mode) and supplies them as `SecretMaterial` through the provider seam of §9.7; the node side is identical. E2 provides the transport, the reference fields, the node handling and the rotation behaviour; the Kubernetes source decides which Secrets to read and how to name them.

#### 9.6 Rotation, revocation and rollback of a secret

| Event | Behaviour |
|---|---|
| New version | `POST .../secrets/{id}/versions`; the old version stays usable. Nothing changes on nodes until a revision pins the new version. |
| Roll out | A publish pins the newest non-revoked version of every referenced secret into `revision_secrets`; the usual canary path applies. |
| Retire | Marks a version not selectable for new pins; older revisions still pin it, so rollback works. A version unreferenced by every retained revision may be purged after 30 days. |
| Revoke | Marks a version unusable immediately: new pins refuse it (`SECRET_REVOKED`, 422 at publish preflight), a rollback to a revision that pins it is refused with the same code (TD §11: rollback must not revive revoked credentials), and the distributor holds back any snapshot that pins it (§9.3). Nodes that already hold it keep using it until a revision without it reaches them: revoking a leaked TLS key is therefore followed by an immediate publish of a revision that pins a new version (documented procedure, tested). |
| Delete | Only after revoke or retire plus no reference; ciphertext rows are removed, audit rows stay. |

#### 9.7 What K1 needs from E2a (and the provider seam)

The Kubernetes source (`2026-12-24-kubernetes-k1-design.md`) is sequenced after E2a and has no control-plane database. It depends on E2a for the following; each row is a contract that E2a ships and tests, and that K1 follows by name.

| K1 needs | E2a provides |
|---|---|
| A carrier for key material | `Snapshot.secrets` (`SecretMaterial`: `secret_id`, `version`, `media_type`, `value`, `sha256`), sent only to nodes that list `secret_bundle`, and only the secrets the document references |
| A capability name | `secret_bundle` in `CAPABILITIES` and `NAMES`; derivation of `required_capabilities` per §11.3 |
| Bundle integrity | The checks and NACK codes of §9.3, including `SECRETS_DIGEST_MISMATCH` over `secrets_sha256` (same line format as the K1 ledger) |
| References in the document | `tls.certificate_ref` and `tls.private_key_ref` (exclusive with the file form), ids matching `^[a-z][a-z0-9-]{0,62}$` |
| No disk persistence | Memory only (§9.4); a node with an HTTPS revision cannot restart from its cache and waits for the stream |
| Rotation | Hot certificate swap through `certificate_callback` when O1 holds; otherwise a documented `RESTART_REQUIRED` fallback that K1 reports in its status (K1 follows the merged E2a code for which of the two applies) |
| A source-neutral provider | The distributor's snapshot assembly calls `secrets_for(snapshot) -> (list[SecretMaterial], secrets_sha256)`; the PostgreSQL tables of §9.2 are one implementation (the managed provider), the Kubernetes source supplies another; the node, the envelope and the checks do not depend on which one ran |
| Names that do not collide | The capability and NACK names of this spec are the only new ones E2 adds; K1 adds `kubernetes_source` and its source kind. One table of names (capabilities, NACK codes, the `control.proto` descriptor pin) is kept in the release notes so the two lines of work cannot claim one name twice |

K1's own decisions (which Secrets to read, RBAC, `tls_secrets` allow-list, how ids and versions are derived from Secret content) stay in the K1 spec. Open decision **D-H**: whether the provider seam exists from the start (recommended) or the PostgreSQL store is the only provider in E2a and K1 reaches the distributor core by its own extraction; the recommendation costs one small interface and removes a later rewrite of the envelope path.

#### 9.8 KEK and verifier-key rotation

| Item | Rule |
|---|---|
| KEK rotation | Several KEKs can be loaded at once (`kek_id` per row); the newest wraps new rows, any listed one unwraps old rows. A background command `controlplane rewrap-secrets --from <kek_id> --to <kek_id>` re-wraps data keys in batches (a short transaction per batch, resumable, no plaintext printed) and reports the count left on the old KEK; the old KEK is removed from the configuration only when the count is zero. Test: rewrap with a concurrent publish; wrong KEK; an interrupted run resumes. |
| Verifier-key rotation | A new `vk_version` is generated; new credentials use it; existing credentials keep verifying under the old version until they expire or are rotated; the old version is retired when no unexpired credential references it. Nodes receive both versions in the set during the overlap. |
| Compromised verifier key | Retiring a `vk_version` without waiting forces every credential that still uses it to be revoked and re-issued (the console states the number affected before it proceeds); a runbook step, with a test that a retired version no longer verifies on any node after the delta of §5.2. |
| Compromised KEK | Treat all secrets as exposed: re-upload secrets, rotate listener keys, retire all verifier keys, re-issue API keys; the runbook lists the order. |

D-I (open): whether E2a ships this procedure, the re-wrap command and the control-plane hardening units (recommended: yes, because a key that cannot be rotated is not a lifecycle), or documents a manual procedure and defers the command.

**Control-plane API and tables of section 10 that E2a implements** (the rows are copied; the other rows belong to E2b2):

| `GET/POST /deployment-sets/{set_id}/secrets`, `POST …/{id}/versions`, `POST …/{id}/versions/{v}/retire|revoke`, `DELETE …/{id}` | `admin` | Write-only values; list returns metadata. `kind`: `tls_private_key`, `tls_certificate`, `ca_bundle`, `client_secret`. |
| `secrets`, `secret_versions` | id, kind, `version`, `sha256`, `ciphertext`, `wrapped_data_key`, `nonce`, `wrap_nonce`, `kek_id`, `created_by`, `retired_at NULL`, `revoked_at NULL` | `(set_id, id, version)` unique; value columns write-once. |
| `revision_secrets` | `set_id`, `generation`, `secret_id`, `version`, `sha256` | Written inside the publish transaction. Included in the C1 append-only protection. |

**Audit [10.3]** (E2a implements the `secret.*` actions, and the `DETAIL_KEYS` and `FIELDS` entries they need):

New `action` values (the `DETAIL_KEYS` allow-list in `audit.py` gains `key_set`, `consumer_id`, `credential_id`, `credential_generation`, `expires_at`, `secret_id`, `secret_version`, `overlap_seconds`; `logs.py` `FIELDS` gains `key_set`, `credential_id`): `key_set.create`, `key_set.delete`, `consumer.create`, `consumer.update`, `consumer.disable`, `consumer.delete`, `credential.create`, `credential.rotate`, `credential.revoke`, `verifier_key.rotate`, `secret.create`, `secret.version`, `secret.retire`, `secret.revoke`, `secret.delete`, `secret.pin` (written by publish for each pinned version, so an auditor sees which revision used which version). Failed attempts follow C1 rules (`403`, `409`, `412`, `428`, server errors audited). Details are allow-listed ids, versions and times; never a key, a value, a digest of a short secret or a request body.

**Configuration surfaces [11.1] that E2a implements:**

| `listeners[]` | `client_auth` (§8.2); `tls` alternative `{certificate_ref, private_key_ref}` (§9.5) |
| `$defs/secretRef` | string `^[a-z][a-z0-9-]{0,62}$` |
| `Snapshot` (`control.proto`) | `bytes secrets_sha256` (§9.3) |

**Validation [11.2]:**

| Both file and ref forms, or both `ca_file` and `ca_ref`, both `mappings` and `credential_set` | `INVALID_VALUE` | the object |

`gatewayd check` outcomes outside the document: a `*_ref` or `ca_ref` is reported `SECRET_REF_UNRESOLVED` as a warning (only the control plane can resolve it); `accept_last_known` is reported `CREDENTIAL_STALE_ACCEPT` as a warning; a standalone `serve` of a document with `credential_sets` or any `api_key` policy fails prepare with `CAPABILITY_UNAVAILABLE` through the `unavailable_capabilities()` seam (`capability.rs`), never silently serving a route as unprotected. The seam gains a `Mode { Standalone, Managed }` argument, because today it has none and would otherwise either refuse everything or nothing: standalone refuses the names in §17 and managed refuses none. The call sites are `apps/gatewayd/src/serve.rs` (line 680), `crates/gateway-runtime/src/reload.rs` (line 364) and the managed client `managed.rs` (line 584), plus `crates/gateway-runtime/tests/runtime.rs`. `/v1/status` in standalone mode lists only the E2 capability names the standalone binary enforces.

**Runtime and wire surfaces [11.3]:**

- Node capabilities (all listed in `CAPABILITIES` and `NAMES` together, and checked end to end by the existing test): `secret_bundle`, `credential_sets`, `api_key`, `introspection`, `authorization`, `jwt_identity`, `client_auth`, `client_cert`. Derivation in `required_capabilities`: `secret_bundle` if any `*_ref`; `credential_sets` if `credential_sets` is a non-empty list; `api_key`, `introspection`, `authorization`, `client_cert` by policy kind; `client_auth` if any listener has it; `jwt_identity` if any `jwt` policy uses a new field (an older node would reject the unknown field at parse time, so the name keeps the C2 "incompatible, not NACK" behaviour). The derivation is pinned by a shared test vector (`contracts/config/test-vectors/required-capabilities-v1.json`, the pattern of `plugin-config-parity-v1.json`) read by both the Rust compiler and the Python distributor, so the two cannot drift. `NAMES` is a subset of the 19 `CAPABILITIES` names (13 today); its comment is corrected.
- `control.proto`: additive messages of §5.2 and `Snapshot.secrets_sha256`. The descriptor pin in `python/control-plane/tests/test_proto.py` is updated on purpose, and both generated sides are regenerated (`proto-gen`, `scripts/gen_proto.sh`), as the file header requires.
- `restart_required`: `client_auth` and `tls` form changes follow §8.5 and §9.5; everything else (all new policies, `credential_sets`) is hot.

## 12. Observability and redaction

**Listener secrets by mode [17]:**

| Listener secret (private key, certificate) | Files; rotation per existing `tls` rules | References; rotation by new revision, hot if O1 holds, else rolling restart; a revoked version blocks pinning, rollback and sending (§9.3); no offline restart with refs | K1 reads the TLS Secret and supplies it through the provider seam; same node behaviour as managed |

**Slice E2a [18]:**

| **E2a** | `Secret` type and zeroizing; `envelope::verify` bundle checks, NACK codes and `secrets_sha256`; `Snapshot.secrets` fill by the distributor through the provider seam (managed provider from `secrets`, `secret_versions`, `revision_secrets`, migration `0004`); secret admin endpoints, KEK handling, KEK check with owner, re-wrap command and rotation procedure (D-I); `tls.certificate_ref/private_key_ref` with the callback-based certificate cell (or delivery-only if O1 fails); `secret_bundle` capability; revoked-pin hold-back; minimum TLS decision (D-D); control-plane and distributor units with `LimitCORE=0`; `unavailable_capabilities` mode argument; redaction canary for secrets; plan box 2 | `test_secret_bundle.py`, no-secrets cache test, `{:?}` canary |

**Decisions [21] that E2a depends on** (all approved by the owner):

| D4 | Control-plane secret protection | (a) AES-GCM envelope with a file KEK shared by API and distributor (b) asymmetric wrap so only the distributor can read (c) KMS first | **(a)** with the `KeyWrap` seam; (b) as a hardening step later (the API process must read `verifier_key` to compute verifiers, so (b) needs a split first) |
| D5 | Node-side persistence of secrets | (a) none, mounted files for offline restart (b) encrypted on node | **(a)** |
| D17 | Hot rotation of listener certificates and client CA bundles | (a) hot rotation is the target, with the documented restart path as an accepted fallback; acceptance is the outcome of O1 recorded in the feature matrix (b) restart only | **(a)** |
| D-D | Minimum TLS version of the stream that carries secrets | (a) TLS 1.3 on distributor and node from the E2a release (b) keep 1.2 | **(a)** (§9.3) |
| D-H | Secret source | (a) a provider seam from the start (PostgreSQL is the managed provider, K1 supplies another) (b) PostgreSQL only in E2a | **(a)** (§9.7) |
| D-I | Scope of E2a for key lifecycle and hardening | (a) KEK and verifier-key rotation procedure, re-wrap command and control-plane hardening units in E2a (b) manual procedure now, command later | **(a)** (§9.8, §9.4) |

**Residual risk [20.2]:**

- **Transport buffers** of received secrets (the protocol decode buffers) are not zeroized and `mlock` is not achievable; a core dump or swap on a node could expose a key. Mitigations are `LimitCORE=0`, dumpable cleared and swap guidance; the residual risk is accepted.

- **Project rules (from the repository, not the spec):** a new field changes schema, serde model, validator, compiled form, capability list, tests and the console contract in the same task; plain English in code comments and in documents written in English; no secret value in any log, metric, status, error, cache, audit row or panic message; Rust commands use the toolchain named in `rust-toolchain.toml`; the existing integration, policy, proxy and retry tests (`test_policy.py`, `test_proxy.py`, `test_upstream_retry.py`) stay unchanged.
- **Out of scope for E2a [18, 19]:** API keys, consumers, credential sets and their channel (E2b2), identity, `authorization` and the header strip (E2b1), `jwt` additions and introspection (E2c), `client_auth` and `client_cert` (E2d), the console screens for secrets (a named follow-up in U3 and U4), the Kubernetes source itself (K1), encrypted persistence of secrets on nodes, KMS-backed wrapping beyond the `KeyWrap` interface.

## Decisions this plan takes by default (change before execution if you disagree)

The full list with reasons is in the section "Spec conflicts and decisions for the owner". The ones that change code, tests or behaviour are:

| # | Decision | Plan's default | Where it bites |
|---|---|---|---|
| P1 | Where the `Secret` and `SecretBundle` types live | `crates/gateway-config/src/secret.rs`, not `gateway-distribution` (the spec says the latter); `gateway-runtime` does not depend on `gateway-distribution`, and both need the type | Task 5 |
| P2 | Zeroing on drop | `zeroize` pinned `=1.9.1` as a workspace dependency (spike S2: available and passes the dependency checks); the in-tree helper (volatile overwrite plus a compiler fence) stays as the fallback | Task 2, Task 5 |
| P3 | `secrets_sha256` when the bundle is empty | The field is empty exactly when the bundle is empty; a non-empty bundle needs the 32-byte digest | Task 4, Task 6 |
| P4 | Where `SECRET_MISSING`, `SECRET_UNREFERENCED` and `SECRET_REUSED` run | In the node's compile stage (`load_snapshot`) and apply, not in `envelope::verify`: they need the parsed document and the node's held secrets. The NACK carries the same codes; its pointers are the reference's own pointer (`SECRET_MISSING`) and `/secrets/<id>` (`SECRET_UNREFERENCED`, `SECRET_REUSED`), which is not the spec's `/secrets/<i>`, so the text a publisher sees is not byte-identical to the spec's | Task 10 |
| P5 | `secret_bundle` in standalone `/v1/status` | Not listed. `CAPABILITIES` keeps its 19 names; a second constant `MANAGED_ONLY_CAPABILITIES` (`secret_bundle`) is added to the managed `Hello` and the managed `/v1/status` | Task 8 |
| P6 | File paths for listener TLS in managed mode | Still allowed. Spec 9.1 says private keys "must be secret references in managed mode", while 9.4 and conflict C-5 keep files as the offline path; the plan follows 9.4 and rejects nothing that works today; a managed node logs a `config_warning` `TLS_KEY_FILE_IN_MANAGED_MODE` for each listener that reads its private key from a file, so the weaker option is visible | Task 7, Task 8 |
| P7 | Which TLS changes are hot | A change of the certificate or key reference id, or a new version of the same id, is hot (certificate cell). A change between file form and reference form, or of a file path, stays `RESTART_REQUIRED` | Task 9 |
| P8 | Process-wide certificate registry | `listener_certs()` in `gateway-runtime`, a process-wide registry like `serve_gate()`, because the acceptor is built once and outlives generations | Task 9 |
| P9 | How secrets reach the reloader | `Reloader::with_certs` and `Reloader::apply_snapshot(trigger, bytes, secrets)`; no new field in `ReloaderParts` (seven construction sites) | Task 9, Task 10 |
| P10 | Minimum TLS version of the secret stream (D-D, TLS 1.3 on both sides) | The node connector raises its minimum to TLS 1.3 (Task 11). The distributor does not send a snapshot that carries secret pins on a stream whose negotiated version, read from the gRPC auth context key `ssl_tls_version`, is not `TLSv1.3` (a missing value holds too); it stores the reason `tls_version` so `/nodes` shows it. grpcio has no minimum-version setting, so a TLS 1.2 peer still connects and receives revisions without secrets. Spike S3 checks the auth context key as an automated assertion on the pinned grpcio | Task 3, Task 11, Task 12, Task 15 |
| P11 | Secret value format on the API | JSON string `value` holding PEM text for `tls_private_key`, `tls_certificate` and `ca_bundle`, UTF-8, at most 1,048,576 bytes (bytes, not characters); media type follows the kind | Task 13 |
| P12 | Hold-back | At send time in the distributor and at promotion in the rollout monitor; the node stays on its active revision and `/nodes` shows `held_reason`: `secret_revoked`, `secret_provider_missing` (the distributor has no `secrets` section), `secret_unavailable` (a value does not open) or `tls_version` (the stream is not TLS 1.3 and the snapshot carries secrets) | Task 15 |
| P13 | `SECRET_REF_UNRESOLVED` | A `warnings` array in the JSON output of `gatewayd check` and one stderr line in text mode; nothing in `startup_warnings`, which managed nodes run on every snapshot | Task 7 |
| P14 | arm64 | Every node-side Rust test runs on both architectures through `rust.yml`; the control-plane and PostgreSQL tests stay amd64 only (the only job with PostgreSQL); recorded in the slice README instead of adding an arm64 PostgreSQL job | Task 18 |
| P15 | The two integration tests that expect `SECRETS_UNSUPPORTED` from a real node | Changed to expect `SECRET_UNREFERENCED`; the old code stays covered by a Rust unit test of a node without the capability | Task 18 |
| P16 | Console contract | Regenerated (`gen:types`, `gen:validator`) in Task 7; no console screen | Task 7 |
| P17 | KEK rotation | `gateway-control rewrap-secrets`, a subcommand of the existing CLI, and a runbook section | Task 16 |
| P18 | The shared required-capabilities test vector of spec 9.5 | Not created in E2a: there is one derivation rule (`secret_bundle` when a document references a secret), tested on both sides from the same document shape (Task 8 and the end-to-end names test). The vector file is created by E2b1, when a second rule exists | Task 8 |
| P19 | Limits of the secret store | 256 secrets per set, 100 versions per secret (retired and revoked ones count), 64 secrets and 3 MiB per revision (the node's limits); `GET /secrets` lists the newest 20 versions of each secret with a `versions_total`. A publish over the revision limits is 422 `secrets_too_large`, a create or add over the store limits is 409 `secret_limit` | Task 13, Task 14 |
| P20 | Dumpable flag of the Python processes | `gateway_control.harden.clear_dumpable()` (ctypes `prctl`, Linux) is called by `serve`, `distributor` and `rewrap-secrets`; the spec's D-I asks for the same setting as the node | Task 17 |

## File structure

Created:

- `crates/gateway-config/src/secret.rs` - `Secret`, `SecretEntry`, `SecretBundle`, the limits, the reference check, the zeroing helper. `crates/gateway-config/tests/secret_refs.rs` - its tests.
- `crates/gateway-distribution/src/redact.rs` - the redacting `Debug` of `SecretMaterial` and its canary tests.
- `crates/gateway-runtime/src/cert_cell.rs` - `LeafMaterial`, `CertCell`, `CellAccept`, `ListenerCerts`, `listener_certs()`. `crates/gateway-runtime/tests/cert_callback.rs` - the spike of Task 1.
- `apps/gatewayd/src/secret_pins.rs` - the secrets a node holds, for `SECRET_REUSED`. `apps/gatewayd/src/harden.rs` - the dumpable flag.
- `contracts/config/test-vectors/secrets-sha256-v1.json` - the bundle digest vector shared by Rust and Python.
- `python/control-plane/src/gateway_control/migrations/0004_secrets.sql`; `secret_keys.py` (key-encryption key, envelope); `secret_api.py` (endpoints); `secret_refs.py` (references of a document); `secret_digest.py` (the bundle digest); `secret_rewrap.py` (key rotation); `store/secrets.py` (SQL); `distributor/secret_provider.py` (the provider seam and the managed provider).
- `python/control-plane/src/gateway_control/harden.py` (the dumpable flag of the Python processes).
- `python/control-plane/tests/test_e2a_assumptions.py`, `test_secret_keys.py`, `test_secret_api.py`, `test_secret_pins.py`, `test_secret_provider.py`, `test_rewrap.py`, `test_harden.py`.
- `tests/integration/test_secret_bundle.py` - the end-to-end scenarios and the redaction canary.
- `deploy/vm/gateway-control.service`, `deploy/vm/gateway-distributor.service`, `deploy/tests/units-hardening.sh`.
- `docs/evidence/credentials-e2a/spikes.md`, `docs/evidence/credentials-e2a/README.md`.

Modified: `contracts/proto/gateway/control/v1/control.proto`, both generated proto trees, `tools/proto-gen/src/main.rs`; `crates/gateway-config/src/{lib,model,structure}.rs`, `crates/gateway-config/tests/compile.rs`, `contracts/config/native-v1alpha1.schema.json`, `apps/web-console/src/contract/native-config.ts` and `apps/web-console/src/schema/generated/nativeValidator.js` (generated); `crates/gateway-distribution/src/{lib,envelope,client,fence,cache,connector,status}.rs`; `crates/gateway-runtime/src/{lib,capability,reload,restart,tls}.rs`, `crates/gateway-runtime/tests/{runtime,tls}.rs`; `apps/gatewayd/src/{serve,managed,check,main}.rs`, `apps/gatewayd/tests/config_cli.rs`, `apps/gatewayd/Cargo.toml`; `python/control-plane/src/gateway_control/{settings,audit,app,cli,logs,publish,rollouts,nodes,services}.py`, `distributor/{plan_cache,server,capabilities,rollout_monitor,status,outbox_consumer}.py`, `store/node_status.py`; `python/control-plane/tests/{conftest,fake_node,test_proto,test_migrations,test_settings,test_outbox_consumer,test_rollout_monitor,test_rollouts}.py`; `tests/integration/{fake_control_plane,control_plane,test_fencing,test_secret_bootstrap,test_distribution}.py`; `deploy/vm/{gatewayd,gatewayd-managed}.service`; `.github/workflows/{rust,control-plane,package}.yml`; `docs/OPERATIONS.md`, `docs/runbooks/managed.md`, `python/control-plane/README.md`, `README.md`.

## Task index

1. Spike S1: a certificate callback that serves a swappable certificate (O1, O14).
2. Spike S2: generated code without `Debug`, a zeroing helper, the dependency checks (O4, O13).
3. Spike S3: AES-GCM envelope, a publish with only pins changed, the distributor's TLS floor, the key file owner (O5, O6).
4. Proto: `Snapshot.secrets_sha256`, `SecretMaterial` without a derived `Debug`, regeneration, descriptor pin.
5. `gateway-config`: `Secret`, `SecretBundle`, the bundle digest, zeroing.
6. Node envelope: bundle checks, `VerifiedSnapshot.secrets`, the fencing rule, the capability switch.
7. Configuration: `tls.certificate_ref` and `tls.private_key_ref` (model, schema, validator, compile, console contract, `check`).
8. Capability `secret_bundle`, the `Mode` argument of `unavailable_capabilities`, derivation in the control plane with a shared vector.
9. Runtime: certificate cells, `TlsAccept` callback, staged swap in the reloader, restart rule.
10. `gatewayd` managed apply: bundle to the compile stage, first generation and reload, `SECRET_MISSING`, `SECRET_UNREFERENCED`, `SECRET_REUSED`, status, hardening of the process.
11. Node connector: TLS 1.3 floor for the secret stream.
12. Control plane: migration `0004`, key-encryption key file, owner check, settings, the existing migration tests (`test_migrations.py`, `test_cli.py`) that count migrations.
13. Control plane: secret store (envelope encryption), secret endpoints, audit, roles, no-echo.
14. Publish: per-revision pins, preflight, `unchanged()` with pins, rollback refusal.
15. Distributor: provider seam, secrets in the snapshot message, capability requirement, hold-back, promotion check, TLS floor.
16. Key rotation: `gateway-control rewrap-secrets`.
17. Example units for the control plane and the distributor, the hardening check, and the dumpable flag of the Python processes.
18. End-to-end scenarios, the redaction canary, changes to the two existing tests, CI wiring.
19. Documents, the table of names, the K1 acceptance checklist, evidence.

Working directory for every command is the repository root unless a `cd` is shown. Rust commands use the toolchain named in `rust-toolchain.toml`; CI runs `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings` and `cargo test --workspace --locked`, and so does each task that changes Rust. The Python tests of the control plane run in `python/control-plane/.venv` (`python/control-plane/.venv/bin/python -m pytest -q <files>`); the ones marked "PostgreSQL" need a reachable PostgreSQL 17 (`GATEWAY_CONTROL_TEST_DSN`, see `tests/conftest.py`) and run in the `control-plane` workflow. Regenerate the Rust proto code with `cargo run --locked -p proto-gen` and the Python proto code with `python/control-plane/scripts/gen_proto.sh python/control-plane/.venv/bin/python`.

---
### Task 1: Spike S1 - a certificate callback that serves a swappable certificate (spec O1, O14)

This spike decides whether hot certificate rotation (spec D17 (a), the first choice) is built or the documented restart path (D17's accepted fallback) is. It uses the same function Pingora's listener calls for every connection of an acceptor that has callbacks (`handshake_with_callback`), an acceptor with no certificate, and a cell that is swapped between two handshakes. It is also the regression test that Task 9 builds on.

**Files:**
- Create: `crates/gateway-runtime/tests/cert_callback.rs`
- Create: `docs/evidence/credentials-e2a/spikes.md`

**Interfaces:**
- Consumes: `pingora::listeners::TlsAccept`, `pingora::protocols::tls::server::handshake_with_callback`, `pingora::protocols::tls::{SslStream, TlsRef}`, `pingora::tls::ext::{ssl_use_certificate, ssl_use_private_key}` (all in Pingora 0.9.1, read in the registry), `arc_swap::ArcSwap`.
- Produces: a recorded pass or fail for spec O1 (a certificate cell swapped by `ArcSwap` is served to new handshakes) and O14 (the callback runs for a full handshake on an acceptor with no certificate), and the rule below.

- [ ] **Step 1: Write the test**

Create `crates/gateway-runtime/tests/cert_callback.rs`:

```rust
//! Spike S1 (spec O1 and O14): a Pingora `TlsAccept::certificate_callback`
//! that reads its certificate from an `ArcSwap` cell serves the new
//! certificate to the next handshake, on an acceptor that has none.

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use arc_swap::ArcSwap;
use async_trait::async_trait;
use openssl::asn1::Asn1Time;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{Ssl, SslAcceptor, SslContext, SslMethod};
use openssl::x509::{X509, X509Builder, X509NameBuilder};
use pingora::listeners::TlsAccept;
use pingora::protocols::tls::server::handshake_with_callback;
use pingora::protocols::tls::{SslStream, TlsRef};
use pingora::tls::ext;

struct Leaf {
    cert: X509,
    key: PKey<Private>,
}

/// A self-signed certificate for `common_name`, valid for a day.
fn leaf(common_name: &str) -> Leaf {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
    let mut name = X509NameBuilder::new().unwrap();
    name.append_entry_by_text("CN", common_name).unwrap();
    let name = name.build();
    let mut builder = X509Builder::new().unwrap();
    builder.set_version(2).unwrap();
    builder.set_subject_name(&name).unwrap();
    builder.set_issuer_name(&name).unwrap();
    builder.set_pubkey(&key).unwrap();
    builder
        .set_not_before(&Asn1Time::days_from_now(0).unwrap())
        .unwrap();
    builder
        .set_not_after(&Asn1Time::days_from_now(1).unwrap())
        .unwrap();
    builder.sign(&key, MessageDigest::sha256()).unwrap();
    Leaf {
        cert: builder.build(),
        key,
    }
}

/// Serves the certificate in `cell`; counts how often Pingora asked for it.
struct CellAccept {
    cell: Arc<ArcSwap<Leaf>>,
    calls: Arc<AtomicUsize>,
}

#[async_trait]
impl TlsAccept for CellAccept {
    async fn certificate_callback(&self, ssl: &mut TlsRef) {
        self.calls.fetch_add(1, Ordering::SeqCst);
        let leaf = self.cell.load();
        ext::ssl_use_certificate(ssl, &leaf.cert).unwrap();
        ext::ssl_use_private_key(ssl, &leaf.key).unwrap();
    }
}

/// Selects nothing: a callback that forgets to set a certificate.
struct EmptyAccept;

#[async_trait]
impl TlsAccept for EmptyAccept {}

/// The common name of the certificate the peer presented.
fn common_name(ssl: &openssl::ssl::SslRef) -> Option<String> {
    let peer = ssl.peer_certificate()?;
    let entry = peer.subject_name().entries().next()?;
    entry.data().to_string().ok()
}

/// One full handshake over an in-memory pipe. Returns the common name of the
/// certificate the client saw, or `None` when either side failed.
async fn handshake(
    acceptor: &SslAcceptor,
    callbacks: &(dyn TlsAccept + Send + Sync),
) -> Option<String> {
    let (client, server) = tokio::io::duplex(64 * 1024);
    let (done, finished) = tokio::sync::oneshot::channel::<()>();
    let client_task = tokio::spawn(async move {
        let context = SslContext::builder(SslMethod::tls()).unwrap().build();
        let mut stream = SslStream::new(Ssl::new(&context).unwrap(), client).unwrap();
        let seen = match stream.connect().await {
            Ok(()) => common_name(stream.ssl()),
            Err(_) => None,
        };
        // A TLS 1.3 client is finished before the server has sent its session tickets: keep the stream
        // (and the pipe) open until the server side is done, or the server's handshake fails with a
        // broken pipe.
        let _ = finished.await;
        drop(stream);
        seen
    });
    let served = handshake_with_callback(acceptor, server, callbacks).await;
    let _ = done.send(());
    let seen = client_task.await.unwrap();
    served.ok().and(seen)
}

fn acceptor_without_certificate() -> SslAcceptor {
    SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
        .unwrap()
        .build()
}

#[tokio::test]
async fn the_next_handshake_serves_the_swapped_certificate() {
    let cell = Arc::new(ArcSwap::from_pointee(leaf("first.test")));
    let calls = Arc::new(AtomicUsize::new(0));
    let accept = CellAccept {
        cell: Arc::clone(&cell),
        calls: Arc::clone(&calls),
    };
    let acceptor = acceptor_without_certificate();

    assert_eq!(handshake(&acceptor, &accept).await.as_deref(), Some("first.test"));
    cell.store(Arc::new(leaf("second.test")));
    assert_eq!(handshake(&acceptor, &accept).await.as_deref(), Some("second.test"));
    // O14: the callback ran once per full handshake, with no certificate on the acceptor.
    assert_eq!(calls.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn a_callback_that_sets_no_certificate_fails_the_handshake() {
    let acceptor = acceptor_without_certificate();
    assert_eq!(handshake(&acceptor, &EmptyAccept).await, None);
}

#[tokio::test]
async fn concurrent_handshakes_each_see_one_whole_certificate() {
    let cell = Arc::new(ArcSwap::from_pointee(leaf("a.test")));
    let accept = Arc::new(CellAccept {
        cell: Arc::clone(&cell),
        calls: Arc::new(AtomicUsize::new(0)),
    });
    let acceptor = Arc::new(acceptor_without_certificate());
    let swapper = {
        let cell = Arc::clone(&cell);
        tokio::spawn(async move {
            for i in 0..20 {
                cell.store(Arc::new(leaf(if i % 2 == 0 { "b.test" } else { "a.test" })));
                tokio::task::yield_now().await;
            }
        })
    };
    let mut tasks = Vec::new();
    for _ in 0..20 {
        let (acceptor, accept) = (Arc::clone(&acceptor), Arc::clone(&accept));
        tasks.push(tokio::spawn(async move {
            handshake(&acceptor, accept.as_ref()).await
        }));
    }
    for task in tasks {
        let seen = task.await.unwrap();
        assert!(matches!(seen.as_deref(), Some("a.test" | "b.test")), "{seen:?}");
    }
    swapper.await.unwrap();
}
```

- [ ] **Step 2: Run it**

```
cargo test --locked -p gateway-runtime --test cert_callback
```

Expected: `test result: ok. 3 passed`. A compile error about a path (`pingora::protocols::tls::server`, `pingora::tls::ext`) means the registry source read for this plan differs from the pinned version: fix the path from `cargo doc` or the registry source and note it in the record.

- [ ] **Step 3: Record the result**

Create `docs/evidence/credentials-e2a/spikes.md`:

```markdown
# E2a pre-coding spikes

Each section records one open item of the E2 spec (section 22), what was run, what happened, and the consequence for the plan. Results are copied as printed.

## S1: certificate callback with a swappable certificate (O1, O14)

- Command: `cargo test --locked -p gateway-runtime --test cert_callback`
- Versions: Pingora 0.9.1, openssl 0.10.82 (from `Cargo.lock`), OpenSSL <output of `openssl version`>
- Result: PASS / FAIL (keep one)
- Output: <paste the `test result:` line>
- Consequence: PASS: Task 9 builds the callback path (hot rotation). FAIL: Task 9 builds the fallback path (restart on every certificate change), and the feature matrix says "listener certificate rotation: rolling restart".
```

Fill in the three lines with what was printed.

- [ ] **Step 4: What to do if it fails**

- First test fails with the first certificate served twice, or the call count below 2: the callback does not run for this acceptor build (spec O14), or `ArcSwap` is not read per handshake. Do not build the callback path. Task 9 then takes its "Fallback B" branch (written out there): the acceptor is built once from the first generation's material with `set_certificate` and `set_private_key`, any change of a reference or its version is `RESTART_REQUIRED`, and Task 10 and Task 19 say so. Spec D17 accepts this outcome.
- Second test hangs or passes with a certificate: that result is not valid evidence. A handshake that succeeds without a certificate means the test client is not verifying the server, so the test itself is wrong and the finding is not worked around.
- Third test fails: the cell is shared incorrectly across the callback. An `ArcSwap<Leaf>` shared across the callback is not an accepted design; the swap is of one whole `Arc` value per handshake.

- [ ] **Step 5: Format, lint, commit**

```
cargo fmt --all
cargo clippy --locked -p gateway-runtime --tests -- -D warnings
git add crates/gateway-runtime/tests/cert_callback.rs docs/evidence/credentials-e2a/spikes.md
git commit -m "test(runtime): show that a TLS certificate callback serves a swapped certificate"
```

---
### Task 2: Spike S2 - generated code without `Debug`, a zeroing helper, the dependency checks (spec O4, O13)

This spike decides how a secret value is kept from being printed and wiped, with the repository's own checks. It changes no committed code: it generates the proto code with `skip_debug` into a scratch copy, reads the result and runs the dependency guard.

**Files:**
- Modify: `docs/evidence/credentials-e2a/spikes.md`

**Interfaces:**
- Consumes: `tonic_prost_build::Builder::skip_debug` (0.14.9), `tools/proto-gen/src/main.rs`, `scripts/check-tls-backend.sh`, `Cargo.lock`.
- Produces: a recorded decision for P2 (zeroing helper or `zeroize`) and a recorded yes or no for `skip_debug` on `gateway.control.v1.SecretMaterial`.

- [ ] **Step 1: Generate with `skip_debug` into a scratch directory**

Back up the checked-in file, change the generator for one run, look at the result, and put everything back by copying (nothing is committed from this step):

```
SCRATCH="$(mktemp -d)"
cp crates/gateway-distribution/src/proto/gateway.control.v1.rs "$SCRATCH/gateway.control.v1.rs.orig"
cp tools/proto-gen/src/main.rs "$SCRATCH/proto-gen-main.rs.orig"
python3 - <<'PY'
import re
p = "tools/proto-gen/src/main.rs"
s = open(p).read()
s = s.replace("        .build_transport(false)\n", "        .build_transport(false)\n        .skip_debug([\"gateway.control.v1.SecretMaterial\"])\n", 1)
open(p, "w").write(s)
PY
cargo run --locked -p proto-gen
grep -n "skip_debug" -B3 -A3 crates/gateway-distribution/src/proto/gateway.control.v1.rs | head -20
cargo build --locked -p gateway-distribution 2>&1 | grep -c "SecretMaterial.*Debug\|doesn't implement .Debug" || true
cp "$SCRATCH/gateway.control.v1.rs.orig" crates/gateway-distribution/src/proto/gateway.control.v1.rs
cp "$SCRATCH/proto-gen-main.rs.orig" tools/proto-gen/src/main.rs
git status --short
```

Expected: the `grep` shows `#[prost(skip_debug)]` on `SecretMaterial` (and nowhere else); the build prints errors that `SecretMaterial` does not implement `Debug` (because `Snapshot` derives it and now cannot), so the count is at least 1; `git status --short` prints nothing (everything restored).

- [ ] **Step 2: Check the dependency facts**

```
grep -c 'name = "zeroize"' Cargo.lock || true
ls ~/.cargo/registry/src/*/ | grep -c '^zeroize' || true
scripts/check-tls-backend.sh
```

Expected: `0`, `0` (zeroize is not in the tree and not in the local registry), and the guard ends with its success line. If `zeroize` is present in the lock or the registry by the time this is run, run `cargo tree --locked -p gateway-config -i zeroize` after adding it in a scratch branch and judge it by the same checks: one version, a permissive licence, no new TLS backend (`scripts/check-tls-backend.sh` unchanged), rust-version at most 1.99.1.

- [ ] **Step 3: Record the result**

Append to `docs/evidence/credentials-e2a/spikes.md`:

```markdown
## S2: generated code without Debug, zeroing, dependencies (O4, O13)

- skip_debug on `gateway.control.v1.SecretMaterial` with tonic-prost-build 0.14.9: PASS / FAIL
- `zeroize` in Cargo.lock: yes / no. In the local registry: yes / no.
- `scripts/check-tls-backend.sh`: <last line>
- Decision: in-tree zeroing helper (default) / `zeroize` (only if it was present and passed every check above)
- `artifacts/dependency-baseline.json`: still not in the repository; the checks above are the baseline this slice adds to.
```

- [ ] **Step 4: What to do if it fails**

- `skip_debug` is not applied (no attribute in the generated file): the work cannot go on from there. A derived `Debug` on `SecretMaterial` prints secret bytes, and a change of the generated type is a decision for the owner: either a hand-written prost message for `SecretMaterial` in `gateway-distribution`, or `bytes` fields of a redacting wrapper type through `Builder::bytes`. The later tasks depend on one of them being chosen and recorded here.
- The guard fails for a reason unrelated to this plan: record it and fix it separately; do not hide it.

- [ ] **Step 5: Commit**

```
git add docs/evidence/credentials-e2a/spikes.md
git commit -m "docs(evidence): record the generated-code and dependency checks for secret transport"
```

---
### Task 3: Spike S3 - envelope encryption, a publish with only pins changed, the distributor's TLS floor, the key file owner (spec O5, O6)

This spike runs the Python-side assumptions the control-plane tasks rely on. The test file stays in the repository as a regression test of those assumptions.

**Files:**
- Create: `python/control-plane/tests/test_e2a_assumptions.py`
- Modify: `docs/evidence/credentials-e2a/spikes.md`

**Interfaces:**
- Consumes: `cryptography.hazmat.primitives.ciphers.aead.AESGCM`, the `revisions` table, `gateway_control.distributor.server` (`Distributor`, and `peer_identity`, which the spike wraps to see the auth context), the `start_distributor`, `connect_node` and `database` fixtures, `insert_set`, `execute`, `rows` and `test_ca` in `tests/conftest.py`.
- Produces: recorded answers to: does AES-256-GCM with associated data reject a changed identifier (yes expected); does C1 allow two revisions with identical content at different generations (PostgreSQL); which TLS versions the distributor's gRPC server accepts; whether its auth context names the negotiated version (an assertion: Task 15 enforces decision D-D with it); the owner check on a key file.

- [ ] **Step 1: Write the tests**

Create `python/control-plane/tests/test_e2a_assumptions.py`:

```python
"""Spike S3 (E2a pre-coding items O5 and O6): facts the secret store, the publish pins and the
distributor depend on, shown once and kept as regression tests."""

from __future__ import annotations

import hashlib
import os
import socket
import ssl
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import RunningDistributor, execute, insert_set, rows
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pki import Issued, TestCa


def test_aes_gcm_binds_the_associated_data() -> None:
    key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, b"value", b"set|secret|1|tls_private_key")
    assert AESGCM(key).decrypt(nonce, sealed, b"set|secret|1|tls_private_key") == b"value"
    with pytest.raises(InvalidTag):
        AESGCM(key).decrypt(nonce, sealed, b"set|other|1|tls_private_key")
    with pytest.raises(InvalidTag):
        AESGCM(AESGCM.generate_key(bit_length=256)).decrypt(nonce, sealed, b"set|secret|1|tls_private_key")


def test_a_key_file_owner_check_is_possible(tmp_path: Path) -> None:
    path = tmp_path / "kek"
    path.write_bytes(os.urandom(32))
    path.chmod(0o400)
    info = path.stat()
    assert stat.S_IMODE(info.st_mode) == 0o400
    assert info.st_uid == os.geteuid()


def test_two_revisions_may_have_the_same_content(database: str) -> None:
    """O6, first half: the revision table has no uniqueness on content, so a publish whose only
    change is its secret pins can be stored as a new generation with the same document."""
    set_id = insert_set(database, "assumptions")
    document = b'{"kind":"x"}'
    for generation in (1, 2):
        execute(
            database,
            """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
               VALUES (%s, %s, %s, %s, 'tester', 0)""",
            (set_id, generation, hashlib.sha256(document).digest(), document),
        )
    stored = rows(database, "SELECT generation, content_sha256 FROM revisions WHERE set_id = %s ORDER BY generation", (set_id,))
    assert [row[0] for row in stored] == [1, 2]
    assert stored[0][1] == stored[1][1]


def _handshake(port: int, ca: TestCa, node: Issued, *, maximum: ssl.TLSVersion | None, minimum: ssl.TLSVersion | None = None) -> str | None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(str(ca.ca_file))
    context.load_cert_chain(str(node.cert_file), str(node.key_file))
    context.check_hostname = False
    if maximum is not None:
        context.maximum_version = maximum
    if minimum is not None:
        context.minimum_version = minimum
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
            return tls.version()
    except (ssl.SSLError, OSError):
        return None


def test_the_distributor_tls_versions(
    start_distributor: Callable[..., RunningDistributor], test_ca: TestCa
) -> None:
    """O5: which versions the distributor's gRPC server negotiates. Both outcomes are printed and
    recorded; only the 1.3 handshake is asserted (grpcio has no minimum-version setting, so a 1.2 client
    is expected to connect, and Task 15 holds secrets back on such a stream)."""
    running = start_distributor()
    node = test_ca.issue_client("s3-node", ["zaaf://node/s3-node"])
    tls13 = _handshake(running.port, test_ca, node, maximum=None, minimum=ssl.TLSVersion.TLSv1_3)
    tls12 = _handshake(running.port, test_ca, node, maximum=ssl.TLSVersion.TLSv1_2)
    print(f"S3.tls: tls13={tls13} tls12_only_client={tls12}")
    assert tls13 == "TLSv1.3"


def test_the_auth_context_of_a_stream_names_the_tls_version(
    start_distributor: Callable[..., RunningDistributor], connect_node: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """O5, second half, and the base of decision D-D on the distributor side (Task 15): the property
    list grpcio gives a server handler for a stream holds the negotiated protocol version. The spike wraps
    `peer_identity`, which the distributor calls first on every stream, and copies what it was given. The
    node is not registered, so the distributor refuses the stream after that call; that is enough."""
    from gateway_control.distributor import server as server_module

    seen: dict[str, list[bytes]] = {}
    real = server_module.peer_identity

    def spy(auth_context: Any) -> Any:
        seen.update({key: [bytes(value) for value in values] for key, values in auth_context.items()})
        return real(auth_context)

    monkeypatch.setattr(server_module, "peer_identity", spy)
    running = start_distributor()
    connect_node(running, "s3-node")
    deadline = time.monotonic() + 10
    while not seen:
        assert time.monotonic() < deadline, "the distributor never read an auth context"
        time.sleep(0.05)
    print(f"S3.auth_context_keys: {sorted(seen)}")
    assert seen.get("ssl_tls_version") == [b"TLSv1.3"], "the auth context does not name the TLS version: D-D cannot be enforced on the distributor (see the rule below)"
```

- [ ] **Step 2: Run it**

```
python/control-plane/.venv/bin/python -m pytest -q -s python/control-plane/tests/test_e2a_assumptions.py
```

Expected: 5 passed (the database test needs PostgreSQL, see the note at the top of the plan), one line `S3.tls: tls13=TLSv1.3 tls12_only_client=<None or TLSv1.2>` and one line `S3.auth_context_keys: [...]`, which holds `ssl_tls_version`. A failure of the third test with a missing column or constraint means C1's table differs from what this plan read; show the failing line in the record and stop.

- [ ] **Step 3: The auth context is an assertion, not an observation**

`test_the_auth_context_of_a_stream_names_the_tls_version` (Step 1) is the check. The distributor's per-call `context.auth_context()` returns a mapping of property names to lists of byte strings; on the pinned grpcio (1.85.4) it holds `ssl_tls_version` with the value `TLSv1.3` for a stream negotiated at 1.3, and the same server completes a handshake with a client limited to TLS 1.2 (the value is then `TLSv1.2`). If this test fails on the version the repository pins, stop: do not weaken the assertion. Record the printed keys and ask the owner, because the only remaining option (the floor on the node alone) is weaker than the approved decision D-D (see the rule in Step 4).

- [ ] **Step 4: Record the result and the rule**

Append to `docs/evidence/credentials-e2a/spikes.md`:

```markdown
## S3: Python-side assumptions (O5, O6)

- AES-256-GCM binds the associated data: PASS / FAIL
- Key file owner check possible with `os.stat`: PASS / FAIL
- Two revisions with identical content stored at generations 1 and 2: PASS / FAIL
- Distributor negotiates TLS 1.3 with a 1.3-only client: yes / no. Accepts a 1.2-only client: yes / no
- `auth_context()` keys on a stream: <list>; `ssl_tls_version` present with `TLSv1.3`: yes / no (the test asserts it)
- Consequence for D-D: <case 2, case 1 or case 3 below>
```

Rule for D-D (spec decision D-D, owner-approved: TLS 1.3 on the distributor and the node from the E2a release):

2. **Default, expected.** The server accepts 1.2 and `auth_context()` names the version (`ssl_tls_version`): Task 15 does not send a snapshot that carries secret pins on a stream whose version is not `TLSv1.3`, stores the reason `tls_version` so `/nodes` shows it, and logs `snapshot_held`; the node keeps what it runs, and revisions without secrets are still sent.
1. The server refuses a 1.2-only client (a later grpcio): nothing more is needed on the distributor; Task 15 adds only a test that asserts it. The check of case 2 stays as a second layer.
3. Only if the assertion of Step 1 fails: the distributor cannot read the version and the floor would be enforced by the node alone (the node connector's minimum is TLS 1.3, Task 11, and only nodes that list `secret_bundle` receive a bundle). That is weaker than D-D: the plan stops here and the owner decides before Task 15 is built.

- [ ] **Step 5: Lint and commit**

```
python/control-plane/.venv/bin/python -m ruff check python/control-plane/tests/test_e2a_assumptions.py
git add python/control-plane/tests/test_e2a_assumptions.py docs/evidence/credentials-e2a/spikes.md
git commit -m "test(control-plane): check the assumptions secret storage and distribution rely on"
```

If `ruff` is not installed in the virtual environment, skip the lint line; the control-plane workflow does not run it.

---
### Task 4: The proto field, redacting `Debug`, regenerated code

**Files:**
- Modify: `contracts/proto/gateway/control/v1/control.proto`
- Modify: `tools/proto-gen/src/main.rs`
- Create: `crates/gateway-distribution/src/redact.rs`
- Modify: `crates/gateway-distribution/src/lib.rs`
- Modify (generated): `crates/gateway-distribution/src/proto/gateway.control.v1.rs`, `python/control-plane/src/gateway_control/proto/gateway/control/v1/control_pb2.py`, `control_pb2_grpc.py` (only the files the generator changes)
- Modify: `python/control-plane/tests/test_proto.py`
- Modify: `crates/gateway-distribution/src/cache.rs`, `crates/gateway-distribution/src/envelope.rs` (test helper), any other literal `proto::Snapshot {` found by the grep in Step 6

**Interfaces:**
- Consumes: Task 2's recorded decision that `skip_debug` is honoured.
- Produces: `Snapshot.secrets_sha256` (field 9, `bytes`), a generated `SecretMaterial` without a derived `Debug`, and a hand-written `Debug` for it in `crates/gateway-distribution/src/redact.rs`.

- [ ] **Step 1: Write the failing tests**

In `python/control-plane/tests/test_proto.py` add, after `test_the_staleness_limit_is_field_7`:

```python
def test_the_secret_bundle_digest_is_field_9() -> None:
    field = pb.Snapshot.DESCRIPTOR.fields_by_name["secrets_sha256"]
    assert (field.number, field.type) == (9, field.TYPE_BYTES)
```

Create `crates/gateway-distribution/src/redact.rs`:

```rust
//! `Debug` for the generated `SecretMaterial`. The generator is told to skip
//! the derived `Debug` (`tools/proto-gen`), because the derived one prints
//! `value`. This one prints what an operator needs to find a secret and never
//! the bytes.

use std::fmt;

use crate::proto;

impl fmt::Debug for proto::SecretMaterial {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SecretMaterial")
            .field("secret_id", &self.secret_id)
            .field("version", &self.version)
            .field("media_type", &self.media_type)
            .field("value", &format_args!("[redacted; {} bytes]", self.value.len()))
            .field("sha256", &format_args!("[{} bytes]", self.sha256.len()))
            .finish()
    }
}

#[cfg(test)]
mod tests {
    use crate::proto;

    const CANARY: &[u8] = b"canary-value-do-not-print";

    #[test]
    fn a_secret_material_never_prints_its_value() {
        let message = proto::SecretMaterial {
            secret_id: "listener-cert".into(),
            version: "3".into(),
            media_type: "application/x-pem-file".into(),
            value: CANARY.to_vec(),
            sha256: vec![7; 32],
        };
        let printed = format!("{message:?} {message:#?}");
        assert!(!printed.contains("canary"));
        assert!(!printed.contains(&format!("{:?}", CANARY)));
        assert!(printed.contains("listener-cert"));
        assert!(printed.contains("[redacted; 25 bytes]"));
    }

    #[test]
    fn a_snapshot_holding_a_secret_never_prints_it() {
        let snapshot = proto::Snapshot {
            secrets: vec![proto::SecretMaterial {
                secret_id: "k".into(),
                value: CANARY.to_vec(),
                ..Default::default()
            }],
            ..Default::default()
        };
        let printed = format!("{snapshot:?}");
        assert!(!printed.contains("canary"));
        assert!(!printed.contains("99, 97, 110"), "the byte list of the canary");
    }
}
```

- [ ] **Step 2: Run them, expect failure**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_proto.py
cargo test --locked -p gateway-distribution redact
```

Expected: the Python test fails with `KeyError: 'secrets_sha256'`; the Rust filter matches no test yet (`redact` is not a module, so `cargo test ... redact` reports 0 tests; its tests are compiled once Step 6 adds the module).

- [ ] **Step 3: Change the proto**

In `contracts/proto/gateway/control/v1/control.proto`, in `message Snapshot` replace the comment and field 6 and add field 9:

```proto
  // Secret material for this revision, sent only to nodes that list the
  // capability secret_bundle and only the secrets the payload references.
  // Nodes without the capability NACK a non-empty list with
  // SECRETS_UNSUPPORTED. Never log, cache or format a value.
  repeated SecretMaterial secrets = 6;
```

and after `string minimum_runtime_version = 8;`:

```proto
  // SHA-256 over the lines "<secret_id> <version> <sha256 hex>\n" of the
  // bundle, sorted by secret_id. Empty if and only if `secrets` is empty.
  // Binds the bundle to the snapshot: a node recomputes it from `secrets`.
  bytes secrets_sha256 = 9;
```

Replace the comment above `message SecretMaterial`:

```proto
// One secret of a bundle. The value is sensitive: the generated Debug is
// skipped on purpose and replaced by a redacting one (gateway-distribution).
// `sha256` is the SHA-256 of `value`; ids and versions are never reused for
// other content.
```

and the comment of `value`:

```proto
  // Sensitive. In memory only on the node; never logged, never on disk.
```

- [ ] **Step 4: Tell the generator to skip `Debug` for that message**

In `tools/proto-gen/src/main.rs`, in `generate`, add one line after `.build_transport(false)`:

```rust
        .skip_debug(["gateway.control.v1.SecretMaterial"])
```

(The plugin proto has no such message, so the same builder call is harmless for it.)

- [ ] **Step 5: Regenerate both trees**

```
cargo run --locked -p proto-gen
cd python/control-plane && scripts/gen_proto.sh .venv/bin/python && cd ../..
git status --short
```

Expected: changes in `crates/gateway-distribution/src/proto/gateway.control.v1.rs` (a `secrets_sha256` field and `#[prost(skip_debug)]`-style handling on `SecretMaterial`) and in the generated Python files, and nothing else. `git diff --stat` for `gateway.plugin.v1.rs` is empty.

- [ ] **Step 6: Add the module and fix literal constructors**

In `crates/gateway-distribution/src/lib.rs` add `mod redact;` after `pub mod paths;`.

Find every place that builds a `proto::Snapshot` by listing all fields (these no longer compile):

```
rg -n "proto::Snapshot \{" crates apps --glob '*.rs'
```

Expected today: `cache.rs` (in `verify`) and `envelope.rs` (test helper `snapshot`); the test helpers of `client.rs` call `snapshot()` and need no change. Add `secrets_sha256: Vec::new(),` after `secrets` / `secrets: vec![]` in each, or `..Default::default()` where a struct update is already present.

- [ ] **Step 7: Pin the new descriptor**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_proto.py -k descriptor_is_pinned
```

Expected: the assertion shows the new digest. Put that value into `DESCRIPTOR_SHA256` in `python/control-plane/tests/test_proto.py` (it changes because a field was added, which is the point of the pin) and run the file again: all pass.

- [ ] **Step 8: Run the Rust tests**

```
cargo test --locked -p gateway-distribution
```

Expected: PASS, including `redact::tests::a_secret_material_never_prints_its_value` and `a_snapshot_holding_a_secret_never_prints_it`.

- [ ] **Step 9: Commit**

```
cargo fmt --all
git add contracts/proto tools/proto-gen crates/gateway-distribution python/control-plane/src/gateway_control/proto python/control-plane/tests/test_proto.py
git commit -m "feat(proto): add the secret bundle digest and stop SecretMaterial from printing its value"
```

---
### Task 5: `Secret` and `SecretBundle` in `gateway-config`

The spec places the `Secret` type in `gateway-distribution`. `gateway-runtime` does not depend on `gateway-distribution`, and both depend on `gateway-config`, so the types live in `gateway-config` (plan decision P1). The module does no network or file work, so the crate's description stays true.

**Files:**
- Create: `crates/gateway-config/src/secret.rs`
- Modify: `crates/gateway-config/src/lib.rs`

**Interfaces:**
- Consumes: nothing.
- Produces (all `pub`, re-exported from `gateway_config`; the three apply-time codes `SECRET_MISSING`, `SECRET_UNREFERENCED`, `SECRET_REUSED` are defined here as strings):
  - `wipe(bytes: &mut [u8])`
  - `Secret` (no `Clone`, no `Serialize`, redacting `Debug`, wipes on drop): `Secret::new(Vec<u8>)`, `expose(&self) -> &[u8]`, `len`, `is_empty`
  - `SecretEntry { id: String, version: String, media_type: String, sha256: [u8; 32], value: Secret }`
  - `SecretBundle`: `empty()`, `from_entries(Vec<SecretEntry>) -> Result<SecretBundle, DuplicateSecret>`, `get(&self, id: &str) -> Option<&SecretEntry>`, `iter()` (sorted by id), `len`, `is_empty`, `total_bytes`
  - constants `MAX_SECRET_BYTES = 1_048_576`, `MAX_SECRETS = 64`, `MAX_SECRET_TOTAL_BYTES = 3_145_728`
  - `is_secret_id(&str) -> bool` (`^[a-z][a-z0-9-]{0,62}$`)

- [ ] **Step 1: Write the failing tests and the module**

Create `crates/gateway-config/src/secret.rs`:

```rust
//! Secret material in memory (E2 spec 9.4). A value lives in one `Secret`:
//! no `Clone`, no `Serialize`, no `Display`, a `Debug` that prints nothing
//! of the bytes, and the bytes are overwritten when the value is dropped.
//!
//! The wipe uses volatile writes so the optimiser cannot remove them. It does
//! not reach copies the process made elsewhere (the receive buffer of the
//! stream, a core dump); the hardening in the deployment notes covers those.

use std::collections::BTreeMap;
use std::fmt;
use std::sync::atomic::{Ordering, compiler_fence};

#[cfg(test)]
thread_local! {
    /// Bytes `wipe` has overwritten on this thread. A test reads it to see that dropping a value calls
    /// `wipe` (no allocator hook, no read after free).
    static WIPED: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

pub const MAX_SECRET_BYTES: usize = 1_048_576;
pub const MAX_SECRETS: usize = 64;
pub const MAX_SECRET_TOTAL_BYTES: usize = 3_145_728;

/// NACK codes of the checks that need the parsed document or the node's own
/// state (spec 9.3). Defined here so the runtime, the client and the node
/// use one spelling; `gateway_distribution::envelope` re-exports them.
pub const SECRET_MISSING: &str = "SECRET_MISSING";
pub const SECRET_UNREFERENCED: &str = "SECRET_UNREFERENCED";
pub const SECRET_REUSED: &str = "SECRET_REUSED";

/// `^[a-z][a-z0-9-]{0,62}$`.
pub fn is_secret_id(text: &str) -> bool {
    let bytes = text.as_bytes();
    (1..=63).contains(&bytes.len())
        && bytes[0].is_ascii_lowercase()
        && bytes[1..]
            .iter()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'-')
}

/// Overwrites `bytes` with zeros in a way the compiler may not drop.
pub fn wipe(bytes: &mut [u8]) {
    for byte in bytes.iter_mut() {
        // SAFETY: `byte` is a valid, aligned, exclusive reference to a `u8`.
        unsafe { std::ptr::write_volatile(byte, 0) };
    }
    compiler_fence(Ordering::SeqCst);
    #[cfg(test)]
    WIPED.with(|wiped| wiped.set(wiped.get() + bytes.len()));
}

/// Bytes of a secret value. Wiped on drop.
pub struct Secret {
    bytes: Vec<u8>,
}

impl Secret {
    pub fn new(bytes: Vec<u8>) -> Self {
        Self { bytes }
    }

    pub fn expose(&self) -> &[u8] {
        &self.bytes
    }

    pub fn len(&self) -> usize {
        self.bytes.len()
    }

    pub fn is_empty(&self) -> bool {
        self.bytes.is_empty()
    }
}

impl Drop for Secret {
    fn drop(&mut self) {
        wipe(&mut self.bytes);
    }
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "Secret([redacted; {} bytes])", self.bytes.len())
    }
}

/// One verified secret of a bundle.
pub struct SecretEntry {
    pub id: String,
    pub version: String,
    pub media_type: String,
    pub sha256: [u8; 32],
    pub value: Secret,
}

impl fmt::Debug for SecretEntry {
    // No part of the digest is printed: for a short value even a prefix of it would confirm a guess.
    // The value prints through `Secret`'s own redaction (its length only).
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SecretEntry")
            .field("id", &self.id)
            .field("version", &self.version)
            .field("media_type", &self.media_type)
            .field("value", &self.value)
            .finish()
    }
}

/// Two entries with one id.
#[derive(Debug, PartialEq, Eq)]
pub struct DuplicateSecret(pub String);

/// The secrets of one snapshot, by id. At most one version per id.
#[derive(Debug, Default)]
pub struct SecretBundle {
    entries: BTreeMap<String, SecretEntry>,
}

impl SecretBundle {
    pub fn empty() -> Self {
        Self::default()
    }

    pub fn from_entries(entries: Vec<SecretEntry>) -> Result<Self, DuplicateSecret> {
        let mut map = BTreeMap::new();
        for entry in entries {
            let id = entry.id.clone();
            if map.insert(id.clone(), entry).is_some() {
                return Err(DuplicateSecret(id));
            }
        }
        Ok(Self { entries: map })
    }

    pub fn get(&self, id: &str) -> Option<&SecretEntry> {
        self.entries.get(id)
    }

    /// Entries sorted by id.
    pub fn iter(&self) -> impl Iterator<Item = &SecretEntry> {
        self.entries.values()
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn total_bytes(&self) -> usize {
        self.entries.values().map(|e| e.value.len()).sum()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(id: &str, value: &[u8]) -> SecretEntry {
        SecretEntry {
            id: id.into(),
            version: "1".into(),
            media_type: "application/octet-stream".into(),
            sha256: [0; 32],
            value: Secret::new(value.to_vec()),
        }
    }

    #[test]
    fn ids_follow_the_grammar() {
        for good in ["a", "listener-cert", "s-0123456789abcdef01234567-crt"] {
            assert!(is_secret_id(good), "{good}");
        }
        for bad in ["", "A", "1a", "a_b", "a b", "-a", &"a".repeat(64)] {
            assert!(!is_secret_id(bad), "{bad}");
        }
        assert!(is_secret_id(&"a".repeat(63)));
    }

    #[test]
    fn wipe_zeroes_every_byte() {
        let mut bytes = vec![0xAB; 64];
        wipe(&mut bytes);
        assert!(bytes.iter().all(|b| *b == 0));
    }

    fn wiped() -> usize {
        WIPED.with(std::cell::Cell::get)
    }

    #[test]
    fn dropping_a_secret_or_a_bundle_wipes_its_bytes() {
        let before = wiped();
        drop(Secret::new(vec![7; 32]));
        assert_eq!(wiped() - before, 32, "Secret::drop must call wipe over the whole value");
        let before = wiped();
        drop(SecretBundle::from_entries(vec![entry("a", b"12345"), entry("b", b"678")]).unwrap());
        assert_eq!(wiped() - before, 8, "every entry of a dropped bundle is wiped");
    }

    #[test]
    fn debug_prints_no_bytes() {
        let secret = Secret::new(b"canary-value".to_vec());
        let printed = format!("{secret:?} {secret:#?}");
        assert!(!printed.contains("canary"));
        assert!(printed.contains("12 bytes"));
        let bundle = SecretBundle::from_entries(vec![entry("a", b"canary-value")]).unwrap();
        let printed = format!("{bundle:?} {:?}", bundle.get("a").unwrap());
        assert!(!printed.contains("canary"));
        assert!(!printed.contains("99, 97, 110"));
    }

    #[test]
    fn a_bundle_is_sorted_and_refuses_a_repeated_id() {
        let bundle = SecretBundle::from_entries(vec![entry("b", b"22"), entry("a", b"1")]).unwrap();
        let ids: Vec<&str> = bundle.iter().map(|e| e.id.as_str()).collect();
        assert_eq!(ids, ["a", "b"]);
        assert_eq!((bundle.len(), bundle.total_bytes()), (2, 3));
        assert_eq!(
            SecretBundle::from_entries(vec![entry("a", b"1"), entry("a", b"2")]).unwrap_err(),
            DuplicateSecret("a".into())
        );
        assert!(SecretBundle::empty().is_empty());
    }
}
```

Add to `crates/gateway-config/src/lib.rs`: `mod secret;` after `mod route;`, and

```rust
pub use secret::{
    DuplicateSecret, MAX_SECRET_BYTES, MAX_SECRET_TOTAL_BYTES, MAX_SECRETS, SECRET_MISSING,
    SECRET_REUSED, SECRET_UNREFERENCED, Secret, SecretBundle, SecretEntry, is_secret_id, wipe,
};
```

- [ ] **Step 2: Run**

```
cargo test --locked -p gateway-config secret
```

Expected: `5 passed`.

- [ ] **Step 3: Commit**

```
cargo fmt --all
cargo clippy --locked -p gateway-config --all-targets -- -D warnings
git add crates/gateway-config
git commit -m "feat(config): add a secret type that is wiped on drop and never printed"
```

If Task 2 recorded that `zeroize` passed every check, replace the body of `wipe` with `zeroize::Zeroize::zeroize(bytes)`, add the dependency with the exact version from the registry and note the change in `docs/evidence/credentials-e2a/spikes.md`; the tests stay.

---
### Task 6: Envelope checks, bundle digest, fencing with the bundle

**Files:**
- Modify: `crates/gateway-distribution/src/envelope.rs`
- Modify: `crates/gateway-distribution/src/fence.rs`
- Modify: `crates/gateway-distribution/src/client.rs` (`ENVELOPE_CODES`, tests)
- Modify: `crates/gateway-distribution/src/cache.rs`, `status.rs`, `apps/gatewayd/src/managed.rs` (struct literals only)
- Create: `contracts/config/test-vectors/secrets-sha256-v1.json`

**Interfaces:**
- Consumes: Task 5 types; `proto::Snapshot.secrets_sha256` (Task 4).
- Produces:
  - new codes in `envelope`: `SECRET_INVALID`, `SECRET_TOO_LARGE`, `SECRET_DIGEST_MISMATCH`, `SECRETS_DIGEST_MISMATCH` (`SECRET_MISSING`, `SECRET_UNREFERENCED`, `SECRET_REUSED` are produced later, at apply time, Task 10: they need the parsed document or the node's held secrets)
  - `RevisionKey.secrets_sha256: Option<[u8; 32]>` (`None` when the bundle is empty)
  - `VerifiedSnapshot.secrets: Arc<SecretBundle>`
  - `pub fn secrets_digest(bundle: &SecretBundle) -> [u8; 32]` and `pub fn secrets_digest_of(lines: &[(&str, &str, [u8; 32])]) -> [u8; 32]`
  - `verify(snapshot, runtime_version)` keeps its signature. A binary of this version always supports bundles, so `SECRETS_UNSUPPORTED` is no longer produced by `verify` (the code constant stays: the distributor sends it nowhere, but a mixed fleet's older nodes still answer with it, and the client must keep treating it as an envelope code).
  - `fence::decide` compares `secrets_sha256` only for a serving duplicate (row 6a).

- [ ] **Step 1: Create the test vector**

`contracts/config/test-vectors/secrets-sha256-v1.json` (the values are fake text; the Python side reads the same file in Task 14):

```json
{
  "description": "secrets_sha256 is SHA-256 over the lines '<secret_id> <version> <sha256 hex of value>\\n' sorted by secret_id; an empty bundle has an empty digest field.",
  "cases": [
    {
      "name": "two secrets, given out of order",
      "secrets": [
        {"id": "beta", "version": "2", "value": "fake-beta-value"},
        {"id": "alpha", "version": "1", "value": "fake-alpha-value"}
      ],
      "value_sha256": {
        "alpha": "13e37fd82fa3cfecc6ba4a71ff205be722a7450ae6543d644acaeac57578d0d7",
        "beta": "aa896f0669fbb2fc307f60ae61976b2298353edaf795d1331d8c4228a32e5477"
      },
      "secrets_sha256": "a1f9c72da00cf3e7d86dd0ef9ea6b3f47d662a173e2c0f6190dd13ecbc30ba46"
    }
  ]
}
```

- [ ] **Step 2: Write the failing tests**

In `crates/gateway-distribution/src/envelope.rs`, inside `mod tests`, add helpers and tests (after `fn code`):

```rust
    pub fn material(id: &str, version: &str, value: &[u8]) -> proto::SecretMaterial {
        proto::SecretMaterial {
            secret_id: id.into(),
            version: version.into(),
            media_type: "application/x-pem-file".into(),
            value: value.to_vec(),
            sha256: openssl::sha::sha256(value).to_vec(),
        }
    }

    /// `snapshot(..)` with `secrets` and the digest a control plane would send.
    pub fn with_secrets(
        mut snapshot: proto::Snapshot,
        secrets: Vec<proto::SecretMaterial>,
    ) -> proto::Snapshot {
        let mut lines: Vec<(&str, &str, [u8; 32])> = secrets
            .iter()
            .map(|m| (m.secret_id.as_str(), m.version.as_str(), openssl::sha::sha256(&m.value)))
            .collect();
        lines.sort_by(|a, b| a.0.cmp(b.0));
        snapshot.secrets_sha256 = if lines.is_empty() {
            Vec::new()
        } else {
            secrets_digest_of(&lines).to_vec()
        };
        snapshot.secrets = secrets;
        snapshot
    }

    #[test]
    fn the_shared_vector_gives_the_same_digest() {
        let text = include_str!("../../../contracts/config/test-vectors/secrets-sha256-v1.json");
        let vector: serde_json::Value = serde_json::from_str(text).unwrap();
        for case in vector["cases"].as_array().unwrap() {
            let mut lines: Vec<(String, String, [u8; 32])> = case["secrets"]
                .as_array()
                .unwrap()
                .iter()
                .map(|s| {
                    let value = s["value"].as_str().unwrap().as_bytes();
                    (
                        s["id"].as_str().unwrap().to_string(),
                        s["version"].as_str().unwrap().to_string(),
                        openssl::sha::sha256(value),
                    )
                })
                .collect();
            lines.sort_by(|a, b| a.0.cmp(&b.0));
            let refs: Vec<(&str, &str, [u8; 32])> =
                lines.iter().map(|(a, b, c)| (a.as_str(), b.as_str(), *c)).collect();
            assert_eq!(
                hex(&secrets_digest_of(&refs)),
                case["secrets_sha256"].as_str().unwrap(),
                "{}",
                case["name"]
            );
            for (id, _, sha) in &lines {
                assert_eq!(hex(sha), case["value_sha256"][id].as_str().unwrap());
            }
        }
    }

    #[test]
    fn a_bundle_is_verified_and_its_values_leave_the_message() {
        let secrets = vec![material("beta", "2", b"fake-b"), material("alpha", "1", b"fake-a")];
        let verified =
            verify(with_secrets(snapshot(1, 1, b"{}"), secrets), "0.2.0").unwrap();
        assert_eq!(verified.secrets.len(), 2);
        assert_eq!(verified.secrets.get("alpha").unwrap().value.expose(), b"fake-a");
        assert_eq!(verified.revision.secrets_sha256, Some(secrets_digest(&verified.secrets)));
        let empty = verify(snapshot(1, 1, b"{}"), "0.2.0").unwrap();
        assert!(empty.secrets.is_empty() && empty.revision.secrets_sha256.is_none());
    }

    #[test]
    fn each_secret_rule_has_its_code_and_pointer() {
        let bad = |edit: &dyn Fn(&mut Vec<proto::SecretMaterial>)| {
            let mut secrets = vec![material("alpha", "1", b"fake-a"), material("beta", "1", b"fake-b")];
            edit(&mut secrets);
            let snapshot = with_secrets(snapshot(1, 1, b"{}"), secrets);
            let failure = verify(snapshot, "0.2.0").unwrap_err().remove(0);
            (failure.code, failure.pointer)
        };
        assert_eq!(bad(&|s| s[1].secret_id = "Beta".into()), (SECRET_INVALID.into(), "/secrets/1".into()));
        assert_eq!(bad(&|s| s[1].secret_id = "alpha".into()), (SECRET_INVALID.into(), "/secrets/1".into()));
        assert_eq!(bad(&|s| s[0].version = String::new()), (SECRET_INVALID.into(), "/secrets/0".into()));
        assert_eq!(bad(&|s| s[0].version = "v".repeat(65)), (SECRET_INVALID.into(), "/secrets/0".into()));
        assert_eq!(bad(&|s| s[0].media_type = "text/plain".into()), (SECRET_INVALID.into(), "/secrets/0".into()));
        assert_eq!(bad(&|s| s[0].value.clear()), (SECRET_INVALID.into(), "/secrets/0".into()));
        assert_eq!(bad(&|s| s[0].value = vec![1; MAX_SECRET_BYTES + 1]), (SECRET_TOO_LARGE.into(), "/secrets/0".into()));
        assert_eq!(bad(&|s| s[0].sha256 = vec![0; 32]), (SECRET_DIGEST_MISMATCH.into(), "/secrets/0/sha256".into()));
        assert_eq!(bad(&|s| s[0].sha256 = vec![0; 5]), (SECRET_INVALID.into(), "/secrets/0".into()));
    }

    #[test]
    fn counts_and_totals_are_capped() {
        let many: Vec<_> = (0..65).map(|i| material(&format!("s{i}"), "1", b"x")).collect();
        let failure = verify(with_secrets(snapshot(1, 1, b"{}"), many), "0.2.0").unwrap_err();
        assert_eq!(failure[0].code, SECRET_TOO_LARGE);
        let big: Vec<_> = (0..4)
            .map(|i| material(&format!("s{i}"), "1", &vec![1; 900_000]))
            .collect();
        let failure = verify(with_secrets(snapshot(1, 1, b"{}"), big), "0.2.0").unwrap_err();
        assert_eq!((failure[0].code.as_str(), failure[0].pointer.as_str()), (SECRET_TOO_LARGE, "/secrets"));
    }

    #[test]
    fn a_swapped_bundle_does_not_match_the_snapshot_digest() {
        let mut s = with_secrets(snapshot(1, 1, b"{}"), vec![material("alpha", "1", b"fake-a")]);
        s.secrets = vec![material("alpha", "1", b"fake-other")];
        let failure = verify(s, "0.2.0").unwrap_err();
        assert_eq!(failure[0].code, SECRETS_DIGEST_MISMATCH);
        let mut s = snapshot(1, 1, b"{}");
        s.secrets_sha256 = vec![9; 32];
        assert_eq!(verify(s, "0.2.0").unwrap_err()[0].code, SECRETS_DIGEST_MISMATCH);
        let mut s = with_secrets(snapshot(1, 1, b"{}"), vec![material("alpha", "1", b"fake-a")]);
        s.secrets_sha256.clear();
        assert_eq!(verify(s, "0.2.0").unwrap_err()[0].code, SECRETS_DIGEST_MISMATCH);
    }

    #[test]
    fn no_failure_message_carries_a_value() {
        let mut secrets = vec![material("alpha", "1", b"canary-value")];
        secrets[0].sha256 = vec![0; 32];
        let failures = verify(with_secrets(snapshot(1, 1, b"{}"), secrets), "0.2.0").unwrap_err();
        for f in failures {
            assert!(!format!("{f:?}").contains("canary"));
        }
    }
```

Replace the secrets part of `each_envelope_rule_has_its_code` (the first three lines that push a `SecretMaterial` and assert `SECRETS_UNSUPPORTED`) by nothing: that case moves to the tests above. In `crates/gateway-distribution/src/fence.rs` tests, change `key()` to build `secrets_sha256: None` and add:

```rust
    #[test]
    fn a_serving_duplicate_needs_the_same_bundle() {
        let floor = RevisionKey { secrets_sha256: Some([1; 32]), ..key("control-plane:a", 2, 10, 1) };
        let same = floor.clone();
        let other = RevisionKey { secrets_sha256: Some([2; 32]), ..floor.clone() };
        let none = RevisionKey { secrets_sha256: None, ..floor.clone() };
        assert_eq!(decide(Some(&floor), true, &same), Fence::Duplicate);
        assert_eq!(decide(Some(&floor), true, &other), Fence::Reject(GENERATION_CONFLICT));
        assert_eq!(decide(Some(&floor), true, &none), Fence::Reject(GENERATION_CONFLICT));
        // Not serving (a restart on the cache, which holds no bundle): accepted, the bundle is applied.
        assert_eq!(decide(Some(&none), false, &other), Fence::Accept);
    }
```

- [ ] **Step 3: Run, expect compile failures**

```
cargo test --locked -p gateway-distribution envelope fence 2>&1 | tail -20
```

Expected: errors for the missing codes, `secrets_digest_of`, `secrets_sha256` on `RevisionKey`, `VerifiedSnapshot.secrets`.

- [ ] **Step 4: Implement**

In `crates/gateway-distribution/src/envelope.rs`:

1. Imports and codes. After `pub const SECRETS_UNSUPPORTED...` add:

```rust
pub const SECRET_INVALID: &str = "SECRET_INVALID";
pub const SECRET_TOO_LARGE: &str = "SECRET_TOO_LARGE";
pub const SECRET_DIGEST_MISMATCH: &str = "SECRET_DIGEST_MISMATCH";
pub const SECRETS_DIGEST_MISMATCH: &str = "SECRETS_DIGEST_MISMATCH";
/// Produced at apply time (Task 9 and Task 10), spelled once in `gateway-config`.
pub use gateway_config::{SECRET_MISSING, SECRET_REUSED, SECRET_UNREFERENCED};

const MAX_VERSION_CHARS: usize = 64;
```

and `use std::sync::Arc;` and `use gateway_config::{MAX_SECRET_BYTES, MAX_SECRET_TOTAL_BYTES, MAX_SECRETS, Secret, SecretBundle, SecretEntry, is_secret_id, wipe};`.

2. `RevisionKey` gains `pub secrets_sha256: Option<[u8; 32]>,` (last field). `VerifiedSnapshot` gains `pub secrets: Arc<SecretBundle>,`. `VerifiedSnapshot` keeps `#[derive(Debug, Clone)]`: the bundle prints only ids and versions.

3. Digest functions, after `hex`:

```rust
/// SHA-256 over `"<id> <version> <sha256 hex>\n"` for each line, which the
/// caller has sorted by id.
pub fn secrets_digest_of(lines: &[(&str, &str, [u8; 32])]) -> [u8; 32] {
    let mut text = String::new();
    for (id, version, sha) in lines {
        text.push_str(id);
        text.push(' ');
        text.push_str(version);
        text.push(' ');
        text.push_str(&hex(sha));
        text.push('\n');
    }
    openssl::sha::sha256(text.as_bytes())
}

/// The digest of a bundle (its entries are sorted by id).
pub fn secrets_digest(bundle: &SecretBundle) -> [u8; 32] {
    let lines: Vec<(&str, &str, [u8; 32])> = bundle
        .iter()
        .map(|e| (e.id.as_str(), e.version.as_str(), e.sha256))
        .collect();
    secrets_digest_of(&lines)
}
```

4. Secret checks. Replace the early `if !snapshot.secrets.is_empty() { ... SECRETS_UNSUPPORTED ... }` block in `verify` by:

```rust
    let mut secrets = snapshot.secrets;
    let bundle = match check_secrets(&mut secrets, &snapshot.secrets_sha256) {
        Ok(bundle) => bundle,
        Err(failure) => {
            for message in &mut secrets {
                wipe(&mut message.value);
            }
            return Err(vec![failure]);
        }
    };
```

`snapshot` is used later for other fields; `snapshot.secrets` is moved out above, so change the remaining uses to field accesses (`snapshot.payload_format`, ...), which still compile because only that one field moved. At the end of `verify`, the returned struct gets `revision.secrets_sha256: (!bundle.is_empty()).then(|| secrets_digest(&bundle))` and `secrets: Arc::new(bundle)`.

Add the function:

```rust
/// The secret checks of spec 9.3, in table order. On success the values are
/// moved out of the messages into `Secret`s and the messages hold empty
/// vectors.
fn check_secrets(
    secrets: &mut [proto::SecretMaterial],
    claimed_digest: &[u8],
) -> Result<SecretBundle, ApplyFailure> {
    let failure = |code: &str, pointer: String, message: &str| ApplyFailure::new(code, pointer, message);
    let mut seen = std::collections::BTreeSet::new();
    for (i, m) in secrets.iter().enumerate() {
        let pointer = || format!("/secrets/{i}");
        let well_formed = is_secret_id(&m.secret_id)
            && !m.version.is_empty()
            && m.version.chars().count() <= MAX_VERSION_CHARS
            && matches!(m.media_type.as_str(), "application/x-pem-file" | "application/octet-stream")
            && !m.value.is_empty()
            && m.sha256.len() == 32;
        if !well_formed {
            return Err(failure(SECRET_INVALID, pointer(), "the secret is malformed"));
        }
        if !seen.insert(m.secret_id.clone()) {
            return Err(failure(SECRET_INVALID, pointer(), "the secret id is repeated"));
        }
    }
    let mut total = 0usize;
    if secrets.len() > MAX_SECRETS {
        return Err(failure(SECRET_TOO_LARGE, "/secrets".into(), "there are more than 64 secrets"));
    }
    for (i, m) in secrets.iter().enumerate() {
        if m.value.len() > MAX_SECRET_BYTES {
            return Err(failure(SECRET_TOO_LARGE, format!("/secrets/{i}"), "a secret is larger than 1048576 bytes"));
        }
        total += m.value.len();
    }
    if total > MAX_SECRET_TOTAL_BYTES {
        return Err(failure(SECRET_TOO_LARGE, "/secrets".into(), "the secrets are larger than 3145728 bytes in total"));
    }
    for (i, m) in secrets.iter().enumerate() {
        if openssl::sha::sha256(&m.value)[..] != m.sha256[..] {
            return Err(failure(SECRET_DIGEST_MISMATCH, format!("/secrets/{i}/sha256"), "a secret does not match its sha256"));
        }
    }
    let entries: Vec<SecretEntry> = secrets
        .iter_mut()
        .map(|m| SecretEntry {
            id: std::mem::take(&mut m.secret_id),
            version: std::mem::take(&mut m.version),
            media_type: std::mem::take(&mut m.media_type),
            sha256: <[u8; 32]>::try_from(m.sha256.as_slice()).expect("length checked above"),
            value: Secret::new(std::mem::take(&mut m.value)),
        })
        .collect();
    let bundle = SecretBundle::from_entries(entries).expect("ids checked above");
    let expected = if bundle.is_empty() { Vec::new() } else { secrets_digest(&bundle).to_vec() };
    if claimed_digest != expected.as_slice() {
        return Err(failure(SECRETS_DIGEST_MISMATCH, "/secrets_sha256".into(), "the bundle does not match secrets_sha256"));
    }
    Ok(bundle)
}
```

If the last check fails the entries (already moved) drop and wipe themselves; the messages hold empty vectors, so the wipe loop in `verify` is a no-op for that path, as intended.

Fix the test helper `snapshot` (`secrets_sha256: Vec::new()`), the `RevisionKey` literal in `verify`'s result (`secrets_sha256` as above) and the literals listed in Step 6 of Task 4 plus `status.rs` (lines near 360 and 407), `cache.rs` (`RevisionKey { ... }` near 389: `secrets_sha256: None`), `apps/gatewayd/src/managed.rs` test helpers `verified` (lines near 1066 and 1090: `secrets_sha256: None` and `secrets: Arc::new(SecretBundle::empty())`), `client.rs` test `key_of` and `verified`. Find them all with:

```
rg -n "RevisionKey \{|VerifiedSnapshot \{" crates apps --glob '*.rs'
```

In `crates/gateway-distribution/src/fence.rs`, row 6a becomes:

```rust
        std::cmp::Ordering::Equal if incoming.payload_sha256 == floor.payload_sha256 => {
            if serving {
                // The bundle is part of the revision: same bytes with another
                // bundle is a conflict, not a duplicate.
                if incoming.secrets_sha256 == floor.secrets_sha256 {
                    Fence::Duplicate // 6a
                } else {
                    Fence::Reject(GENERATION_CONFLICT) // 6a, other bundle
                }
            } else {
                Fence::Accept // 6b
            }
        }
```

In `client.rs` extend `ENVELOPE_CODES` (line ~153, six entries today) to the new length: `[&str; 10]` with `envelope::SECRET_INVALID`, `SECRET_TOO_LARGE`, `SECRET_DIGEST_MISMATCH`, `SECRETS_DIGEST_MISMATCH` added after `SECRETS_UNSUPPORTED`. A NACK with one of these codes is an envelope failure that never reached fencing; without the entries it would count as "arrived" and start the node's staleness clock. Add, in the `tests` module of `client.rs`, next to `envelope_and_capability_failures_are_nacked_with_the_attempted_id`:

```rust
    #[test]
    fn the_secret_envelope_codes_never_count_as_reaching_fencing() {
        for code in [
            envelope::SECRETS_UNSUPPORTED,
            envelope::SECRET_INVALID,
            envelope::SECRET_TOO_LARGE,
            envelope::SECRET_DIGEST_MISMATCH,
            envelope::SECRETS_DIGEST_MISMATCH,
        ] {
            assert!(ENVELOPE_CODES.contains(&code), "{code} must be an envelope code");
        }
        // A fence refusal and an apply refusal are not envelope codes.
        assert!(!ENVELOPE_CODES.contains(&"GENERATION_CONFLICT"));
        assert!(!ENVELOPE_CODES.contains(&"SECRET_MISSING"));
    }
```

In `cache.rs` the persisted floor is rebuilt with `secrets_sha256: None`; no change to what is stored (no secret and no digest on disk).

- [ ] **Step 5: Run**

```
cargo test --locked -p gateway-distribution
cargo test --locked -p gatewayd managed 2>&1 | tail -5
```

Expected: PASS. `cargo test -p gatewayd` compiles after the literal fixes.

- [ ] **Step 6: Commit**

```
cargo fmt --all
cargo clippy --locked -p gateway-distribution -p gatewayd --all-targets -- -D warnings
git add crates apps contracts/config/test-vectors/secrets-sha256-v1.json
git commit -m "feat(distribution): verify secret bundles and bind them to the snapshot"
```

---
### Task 7: `tls.certificate_ref` and `tls.private_key_ref` in the configuration

A listener's `tls` names its material either by files (as today) or by two secret references, never mixed. A reference is an id; the control plane pins the version per revision (Task 14).

**Files:**
- Modify: `crates/gateway-config/src/model.rs`, `structure.rs`, `lib.rs`
- Modify: `crates/gateway-config/tests/compile.rs`
- Modify: `contracts/config/native-v1alpha1.schema.json`
- Modify (generated): `apps/web-console/src/contract/native-config.ts`, `apps/web-console/src/schema/generated/nativeValidator.js`
- Modify: `crates/gateway-runtime/src/tls.rs`, `crates/gateway-runtime/src/restart.rs`, `apps/gatewayd/src/managed.rs` (call sites of the changed fields, see Step 5)
- Modify: `apps/gatewayd/src/check.rs`, `apps/gatewayd/tests/config_cli.rs`

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `ListenerTls { certificate_file: Option<String>, private_key_file: Option<String>, certificate_ref: Option<String>, private_key_ref: Option<String> }` (every field `#[serde(default, skip_serializing_if = "Option::is_none")]`)
  - `ListenerTls::source(&self) -> Option<TlsSource<'_>>` with `enum TlsSource<'a> { Files { certificate: &'a str, private_key: &'a str }, Refs { certificate: &'a str, private_key: &'a str } }` (`None` only for a value that the structure check already refused)
  - parse-time rule: exactly the file pair or exactly the reference pair (`INVALID_VALUE` at `/spec/listeners/<i>/tls`); each reference matches `^[a-z][a-z0-9-]{0,62}$` (`SCHEMA_VIOLATION` at `/spec/listeners/<i>/tls/certificate_ref`)
  - `gatewayd check` prints `warnings` with code `SECRET_REF_UNRESOLVED` for each reference (it has no secrets to resolve them against) and still exits 0 (plan decision P13)

- [ ] **Step 1: Write the failing tests**

Append to `crates/gateway-config/tests/compile.rs`:

```rust
fn https_with(tls: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] = tls;
    doc
}

#[test]
fn a_listener_may_name_its_material_by_reference() {
    let doc = https_with(json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" }));
    let compiled = compile(&doc).unwrap();
    let tls = compiled.listeners[0].tls.as_ref().unwrap();
    assert_eq!(
        tls.source(),
        Some(gateway_config::TlsSource::Refs { certificate: "edge-cert", private_key: "edge-key" })
    );
    assert!(tls.certificate_file.is_none() && tls.private_key_file.is_none());
}

#[test]
fn files_are_still_a_valid_source() {
    let doc = https_with(json!({ "certificate_file": "/etc/gw/c.pem", "private_key_file": "/etc/gw/k.pem" }));
    let compiled = compile(&doc).unwrap();
    assert_eq!(
        compiled.listeners[0].tls.as_ref().unwrap().source(),
        Some(gateway_config::TlsSource::Files { certificate: "/etc/gw/c.pem", private_key: "/etc/gw/k.pem" })
    );
}

#[test]
fn files_and_references_do_not_mix_and_pairs_are_whole() {
    let cases = [
        json!({ "certificate_file": "c.pem", "private_key_ref": "edge-key" }),
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem", "certificate_ref": "edge-cert" }),
        json!({ "certificate_ref": "edge-cert" }),
        json!({ "private_key_file": "k.pem" }),
        json!({}),
    ];
    for tls in cases {
        let err = compile_err(&https_with(tls.clone()));
        assert_eq!(
            codes_and_pointers(err),
            vec![(codes::INVALID_VALUE, "/spec/listeners/0/tls".to_string())],
            "{tls}"
        );
    }
}

#[test]
fn a_reference_is_an_identifier() {
    let doc = https_with(json!({ "certificate_ref": "Edge_Cert", "private_key_ref": "edge-key" }));
    assert_eq!(
        codes_and_pointers(compile_err(&doc)),
        vec![(codes::SCHEMA_VIOLATION, "/spec/listeners/0/tls/certificate_ref".to_string())]
    );
}
```

If `compile_err` does not exist in the file, add next to `compile`:

```rust
fn compile_err(doc: &Value) -> ConfigError {
    let native = match parse_config(&common::bytes(doc)) {
        Ok(native) => native,
        Err(error) => return error,
    };
    compile_config(native, &CompileContext::standalone()).expect_err("must be refused")
}
```

(`parse_config` runs the structure check, so these problems come from it; the helper accepts either stage.)

In `apps/gatewayd/tests/config_cli.rs` add:

```rust
#[test]
fn check_warns_that_references_cannot_be_resolved_offline() {
    let doc = json!({
        "apiVersion": "gateway.example.org/v1alpha1",
        "kind": "GatewayConfig",
        "metadata": { "name": "refs" },
        "spec": {
            "listeners": [{ "id": "https", "address": "127.0.0.1:8443", "protocol": "HTTPS", "http2": false,
                            "tls": { "certificate_ref": "edge-cert", "private_key_ref": "edge-key" } }],
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090", "log_level": "info" },
            "limits": { "max_in_flight": 1024, "max_header_bytes": 32768, "max_body_bytes": 16777216 },
            "timeouts": { "connect_ms": 1000, "upstream_header_ms": 5000, "idle_ms": 60000, "total_ms": 30000 },
            "backends": [{ "id": "echo", "protocol": "HTTP1", "load_balancing": "round_robin",
                           "endpoints": [{ "address": "127.0.0.1:9000", "weight": 1 }], "tls": { "enabled": false } }],
            "routes": [{ "id": "r", "listener_id": "https", "hostnames": ["api.localhost"],
                         "matches": [{ "path": { "type": "PathPrefix", "value": "/" }, "methods": ["GET"] }],
                         "action": { "type": "forward", "backend_refs": [{ "backend_id": "echo", "weight": 1 }] },
                         "policy_ids": [], "plugin_ids": [] }],
            "policies": [], "plugins": []
        }
    });
    let path = temp_file("refs.json", &serde_json::to_vec(&doc).unwrap());
    let out = gatewayd(&["check", "--config", path.to_str().unwrap(), "--output", "json"]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], json!(true));
    let warnings = body["warnings"].as_array().unwrap();
    let pointers: Vec<&str> = warnings.iter().map(|w| w["pointer"].as_str().unwrap()).collect();
    assert_eq!(
        pointers,
        ["/spec/listeners/0/tls/certificate_ref", "/spec/listeners/0/tls/private_key_ref"]
    );
    assert!(warnings.iter().all(|w| w["code"] == "SECRET_REF_UNRESOLVED"));
    // A document without references prints no `warnings` key at all (the test above).
}
```

- [ ] **Step 2: Run, expect failure**

```
cargo test --locked -p gateway-config --test compile 2>&1 | tail -15
```

Expected: compile errors (`source`, `TlsSource`, `Option` fields).

- [ ] **Step 3: Implement the model and the structure check**

In `crates/gateway-config/src/model.rs` replace `ListenerTls`:

```rust
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ListenerTls {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub certificate_file: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub private_key_file: Option<String>,
    /// Id of a secret holding the certificate chain (managed mode, E2a).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub certificate_ref: Option<String>,
    /// Id of a secret holding the private key (managed mode, E2a).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub private_key_ref: Option<String>,
}

/// Where a listener's certificate and key come from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TlsSource<'a> {
    Files { certificate: &'a str, private_key: &'a str },
    Refs { certificate: &'a str, private_key: &'a str },
}

impl ListenerTls {
    /// `None` only for a combination the structure check refuses.
    pub fn source(&self) -> Option<TlsSource<'_>> {
        match (
            self.certificate_file.as_deref(),
            self.private_key_file.as_deref(),
            self.certificate_ref.as_deref(),
            self.private_key_ref.as_deref(),
        ) {
            (Some(certificate), Some(private_key), None, None) => {
                Some(TlsSource::Files { certificate, private_key })
            }
            (None, None, Some(certificate), Some(private_key)) => {
                Some(TlsSource::Refs { certificate, private_key })
            }
            _ => None,
        }
    }
}
```

`model.rs` is re-exported with `pub use model::*`, so `TlsSource` is public through the crate root.

In `crates/gateway-config/src/structure.rs` replace the body of `if let Some(tls) = &l.tls { ... }`:

```rust
        if let Some(tls) = &l.tls {
            if tls.source().is_none() {
                c.problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{p}/tls"),
                    "tls takes either certificate_file and private_key_file, or certificate_ref and private_key_ref",
                ));
            }
            if let Some(file) = &tls.certificate_file {
                c.length(&format!("{p}/tls/certificate_file"), file, 1, 512);
            }
            if let Some(file) = &tls.private_key_file {
                c.length(&format!("{p}/tls/private_key_file"), file, 1, 512);
            }
            if let Some(id) = &tls.certificate_ref {
                c.identifier(&format!("{p}/tls/certificate_ref"), id);
            }
            if let Some(id) = &tls.private_key_ref {
                c.identifier(&format!("{p}/tls/private_key_ref"), id);
            }
        }
```

- [ ] **Step 4: Update the schema and regenerate the console contract**

In `contracts/config/native-v1alpha1.schema.json`, replace the `tls` object of a listener (the one with `certificate_file`) by:

```json
        "tls": {
          "type": "object",
          "properties": {
            "certificate_file": { "type": "string", "minLength": 1, "maxLength": 512 },
            "private_key_file": { "type": "string", "minLength": 1, "maxLength": 512 },
            "certificate_ref": { "type": "string", "pattern": "^[a-z][a-z0-9-]{0,62}$" },
            "private_key_ref": { "type": "string", "pattern": "^[a-z][a-z0-9-]{0,62}$" }
          },
          "oneOf": [
            {
              "required": ["certificate_file", "private_key_file"],
              "not": { "anyOf": [ { "required": ["certificate_ref"] }, { "required": ["private_key_ref"] } ] }
            },
            {
              "required": ["certificate_ref", "private_key_ref"],
              "not": { "anyOf": [ { "required": ["certificate_file"] }, { "required": ["private_key_file"] } ] }
            }
          ],
          "additionalProperties": false
        },
```

Then:

```
cd apps/web-console && pnpm gen:types && pnpm gen:validator && pnpm typecheck && pnpm test && cd ../..
git status --short apps/web-console
```

Expected: `native-config.ts` and `nativeValidator.js` changed, everything else in the console unchanged, typecheck and tests pass. If `pnpm test` shows a parity failure for a plugin case, the schema edit changed more than the `tls` object: compare with `git diff contracts/config`.

- [ ] **Step 5: Fix the code that read the old fields**

The compiler lists them; the sites known today:

1. `crates/gateway-runtime/src/tls.rs`: `listener_certificate_not_after` and `listener_settings` read `tls.certificate_file` / `tls.private_key_file` as `String`. Match on `tls.source()`; for `Files` do what the code does today, for `Refs` return `Err(Problem::new(TLS_UNAVAILABLE, pointer, "listener TLS by reference needs the secret bundle"))` in `listener_settings` for now (Task 9 replaces that branch) and skip the listener in `listener_certificate_not_after`. In the tests at the bottom of that file, `ListenerTls { certificate_file, private_key_file: "/unused.key".into() }` becomes `ListenerTls { certificate_file: Some(certificate_file), private_key_file: Some("/unused.key".into()), certificate_ref: None, private_key_ref: None }`.
2. `crates/gateway-runtime/src/restart.rs`: `old.tls != new.tls` keeps working (the type derives `PartialEq`); Task 9 refines it.
3. `apps/gatewayd/src/managed.rs` lines near 388-395 (`cwd.join(&tls.certificate_file)`): loop over the file form only:
   ```rust
   if let Some(gateway_config::TlsSource::Files { certificate, private_key }) = tls.source() { ... cwd.join(certificate) ... cwd.join(private_key) ... }
   ```
   keeping the same pointers and the same absolutising helper that surrounds it.
4. `crates/gateway-config/tests/compile.rs` lines 316-320: `assert_eq!(tls.certificate_file.as_deref(), Some("/etc/gw/cert.pem"));` and the same for the key.

- [ ] **Step 6: The `check` warning**

In `apps/gatewayd/src/check.rs`, before `match args.output`, add:

```rust
    let warnings = unresolved_references(&config.native.spec.listeners);
```

In the JSON branch, after `probed` handling and before `output::json(&body)`:

```rust
            if !warnings.is_empty() {
                body["warnings"] = json!(
                    warnings
                        .iter()
                        .map(|w| json!({ "code": w.code, "pointer": w.pointer, "message": w.message }))
                        .collect::<Vec<_>>()
                );
            }
```

In the Text branch after `println!("{line}");`:

```rust
            for warning in &warnings {
                eprintln!("warning: {warning}");
            }
```

and the function:

```rust
/// Secret references cannot be resolved by `check` (it has no bundle): each
/// one is reported so an operator knows the check did not cover it.
fn unresolved_references(listeners: &[gateway_config::Listener]) -> Vec<Problem> {
    let mut warnings = Vec::new();
    for (i, listener) in listeners.iter().enumerate() {
        let Some(tls) = &listener.tls else { continue };
        for (name, value) in [("certificate_ref", &tls.certificate_ref), ("private_key_ref", &tls.private_key_ref)] {
            if value.is_some() {
                warnings.push(Problem::new(
                    "SECRET_REF_UNRESOLVED",
                    format!("/spec/listeners/{i}/tls/{name}"),
                    "the secret is resolved by the control plane when the revision is published; check does not verify it",
                ));
            }
        }
    }
    warnings
}
```

`Problem::new` takes `&'static str` for the code: `"SECRET_REF_UNRESOLVED"` is one.

- [ ] **Step 7: Run**

```
cargo test --locked -p gateway-config
cargo test --locked -p gateway-runtime --lib tls restart
cargo test --locked -p gatewayd --test config_cli
```

Expected: PASS.

- [ ] **Step 8: Commit**

```
cargo fmt --all
cargo clippy --locked --workspace --all-targets -- -D warnings
git add contracts crates apps
git commit -m "feat(config): let a listener name its certificate and key by secret reference"
```

---
### Task 8: The `secret_bundle` capability and the mode of the capability check

**Files:**
- Modify: `crates/gateway-runtime/src/capability.rs`, `lib.rs`, `reload.rs` (two calls), `crates/gateway-runtime/tests/runtime.rs`
- Modify: `apps/gatewayd/src/serve.rs`, `apps/gatewayd/src/managed.rs`
- Create: `python/control-plane/src/gateway_control/secret_refs.py`
- Modify: `python/control-plane/src/gateway_control/distributor/capabilities.py`
- Modify: `python/control-plane/tests/test_outbox_consumer.py`, `python/control-plane/tests/fake_node.py`
- Modify: `tests/integration/test_distribution.py` (the list of names)

**Interfaces:**
- Consumes: Task 7's `ListenerTls::source`.
- Produces:
  - `gateway_runtime::Mode { Standalone, Managed }` and `unavailable_capabilities_in(config, mode)`. `unavailable_capabilities(config)` stays and means `Mode::Standalone`. Standalone refuses a listener that names its material by reference: `CAPABILITY_UNAVAILABLE` at `/spec/listeners/<i>/tls/certificate_ref` ("secret references need a managed node").
  - `gateway_runtime::managed_warnings(config)`: a `config_warning` `TLS_KEY_FILE_IN_MANAGED_MODE` for each listener that reads its private key from a file (OD4); logged by a managed node only
  - `gatewayd`: `MANAGED_ONLY_CAPABILITIES = ["secret_bundle"]`; the managed node's `Hello` and `/v1/status` list `CAPABILITIES` plus those. The 19-name `CAPABILITIES` array and its test stay as they are, so a standalone `/v1/status` never claims it.
  - Python: `secret_refs.references(document) -> list[(id, pointer)]` and `secret_refs.referenced_secret_ids(document) -> list[str]` (sorted, unique; E2a: listener `tls` references) and `capabilities.required_capabilities` adds `secret_bundle` when that list is not empty. `capabilities.NAMES` gains `secret_bundle` at the end.

- [ ] **Step 1: Write the failing tests**

`crates/gateway-runtime/tests/runtime.rs`, add:

```rust
#[test]
fn a_standalone_gateway_refuses_references_and_a_managed_one_accepts_them() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    let config = compile(&doc);
    let refused = gateway_runtime::unavailable_capabilities_in(&config, gateway_runtime::Mode::Standalone);
    assert_eq!(refused.len(), 1);
    assert_eq!(refused[0].code, gateway_runtime::CAPABILITY_UNAVAILABLE);
    assert_eq!(refused[0].pointer, "/spec/listeners/0/tls/certificate_ref");
    assert!(gateway_runtime::unavailable_capabilities_in(&config, gateway_runtime::Mode::Managed).is_empty());
    assert_eq!(gateway_runtime::unavailable_capabilities(&config).len(), 1);
}
```

(`example(name) -> serde_json::Value` and `compile(&Value) -> CompiledConfig` are helpers that file already has.)

`apps/gatewayd/src/serve.rs` tests, next to `the_capability_list_is_unique_and_ends_with_python_plugins`:

```rust
    #[test]
    fn managed_only_capabilities_are_not_in_the_common_list() {
        for name in MANAGED_ONLY_CAPABILITIES {
            assert!(!CAPABILITIES.contains(&name), "{name}");
        }
        assert_eq!(MANAGED_ONLY_CAPABILITIES, ["secret_bundle"]);
    }
```

Python, `python/control-plane/tests/test_outbox_consumer.py`:

```python
def test_a_listener_reference_requires_the_secret_bundle() -> None:
    document = {"spec": {"listeners": [{"id": "https", "protocol": "HTTPS",
                                        "tls": {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}}]}}
    assert capabilities.required_capabilities(document) == ["routing", "managed", "https_listeners", "secret_bundle"]
    files = {"spec": {"listeners": [{"id": "https", "protocol": "HTTPS",
                                     "tls": {"certificate_file": "/c", "private_key_file": "/k"}}]}}
    assert "secret_bundle" not in capabilities.required_capabilities(files)
    assert secret_refs.referenced_secret_ids(document) == ["edge-cert", "edge-key"]
    assert secret_refs.referenced_secret_ids({"spec": {"listeners": "nope"}}) == []
    assert secret_refs.referenced_secret_ids(None) == []


def test_references_on_a_plaintext_listener_are_not_references() -> None:
    """The node compiles `tls` for HTTPS listeners only, so a reference written on an HTTP listener names
    nothing there. Counting it here would pin a secret the node then refuses as SECRET_UNREFERENCED."""
    plain = {"spec": {"listeners": [{"id": "http", "protocol": "HTTP",
                                     "tls": {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}}]}}
    assert secret_refs.references(plain) == []
    assert secret_refs.referenced_secret_ids(plain) == []
    assert "secret_bundle" not in capabilities.required_capabilities(plain)
```

with `from gateway_control import secret_refs` in the imports. Two existing assertions of that file change:

1. In `test_required_capabilities_follow_the_document` the `full` document must now hold a reference for `required == list(NAMES)` to hold: its first listener is `{"protocol": "HTTPS", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]}}`; make it

```python
            "listeners": [{"protocol": "HTTPS", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]},
                           "tls": {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}}],
```

2. `test_plugin_kinds_require_their_own_capability` ends with `assert capabilities.NAMES[-3:] == ("route_filters", "managed_staleness", "python_plugins")`; with `secret_bundle` appended to `NAMES` it becomes

```python
    assert capabilities.NAMES[-4:] == ("route_filters", "managed_staleness", "python_plugins", "secret_bundle")
```

- [ ] **Step 2: Run, expect failure**

```
cargo test --locked -p gateway-runtime --test runtime a_standalone 2>&1 | tail -5
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_outbox_consumer.py
```

Expected: compile error (`Mode`), import error (`secret_refs`).

- [ ] **Step 3: Implement the Rust side**

`crates/gateway-runtime/src/capability.rs`: add after the constants

```rust
/// Which kind of process asks whether a configuration can be enforced.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// `gatewayd serve --config`: no control plane, so no secret bundle.
    Standalone,
    /// `gatewayd serve --managed`.
    Managed,
}

/// `unavailable_capabilities_in` for a standalone process.
pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
    unavailable_capabilities_in(config, Mode::Standalone)
}

/// Settings the document asks for that this process cannot enforce. A
/// listener that names its certificate by secret reference needs a managed
/// node: a standalone process has no bundle to resolve it from.
pub fn unavailable_capabilities_in(config: &CompiledConfig, mode: Mode) -> Vec<Problem> {
    let mut problems = Vec::new();
    if mode == Mode::Standalone {
        for (i, listener) in config.listeners.iter().enumerate() {
            let by_reference = listener
                .tls
                .as_ref()
                .is_some_and(|tls| matches!(tls.source(), Some(gateway_config::TlsSource::Refs { .. })));
            if by_reference {
                problems.push(Problem::new(
                    CAPABILITY_UNAVAILABLE,
                    format!("/spec/listeners/{i}/tls/certificate_ref"),
                    "secret references need a managed node; use certificate_file and private_key_file",
                ));
            }
        }
    }
    problems
}
```

Delete the old one-line `unavailable_capabilities` definition and fix its doc comment ("Empty since C4b ..." stays as the history of the seam but now say what it returns). In `lib.rs`, export `Mode` and `unavailable_capabilities_in` next to `unavailable_capabilities` (line 35). In `reload.rs` `run_loaded`, replace

```rust
        let unavailable = unavailable_capabilities(&loaded.config);
```

by

```rust
        let mode = if self.bytes_loader.is_some() { Mode::Managed } else { Mode::Standalone };
        let unavailable = unavailable_capabilities_in(&loaded.config, mode);
```

(and import `Mode`, `unavailable_capabilities_in` in the `use crate::capability::{...}` line). In `apps/gatewayd/src/managed.rs`, line ~584, call `unavailable_capabilities_in(&loaded.config, Mode::Managed)` (add to the `use gateway_runtime::{...}` list).

**The warning for a private key file in managed mode (OD4).** Spec 9.1 wants private keys to be references on a managed node; 9.4 keeps files, so the plan keeps them and says so. In `capability.rs`, next to `unavailable_capabilities_in`:

```rust
pub const TLS_KEY_FILE_IN_MANAGED_MODE: &str = "TLS_KEY_FILE_IN_MANAGED_MODE";

/// Notes for a managed node. A listener that reads its private key from a file keeps working, but the
/// key then lives on the node's disk and the control plane cannot rotate it (E2 spec 9.1).
pub fn managed_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let mut warnings = Vec::new();
    for (i, listener) in config.listeners.iter().enumerate() {
        let by_file = listener
            .tls
            .as_ref()
            .is_some_and(|tls| matches!(tls.source(), Some(gateway_config::TlsSource::Files { .. })));
        if by_file {
            warnings.push(Problem::new(
                TLS_KEY_FILE_IN_MANAGED_MODE,
                format!("/spec/listeners/{i}/tls/private_key_file"),
                "the private key is read from a file on the node; a private_key_ref keeps it out of the node's disk and lets the control plane rotate it",
            ));
        }
    }
    warnings
}
```

Export `managed_warnings` and `TLS_KEY_FILE_IN_MANAGED_MODE` from `lib.rs` with the others. In `reload.rs` `run_loaded`, `let warnings = startup_warnings(&loaded.config);` becomes

```rust
        let mut warnings = startup_warnings(&loaded.config);
        if mode == Mode::Managed {
            warnings.extend(managed_warnings(&loaded.config));
        }
```

(`mode` is the variable defined above for the capability check; add `managed_warnings` to the `use crate::capability::{...}` line). In `apps/gatewayd/src/managed.rs`, `prepare_first` emits the same warnings for the first snapshot, after the `startup_warnings` loop, and `outcome` emits the ones of a later snapshot:

```rust
    for warning in managed_warnings(&loaded.config) {
        emit(
            Level::Warn,
            "config_warning",
            json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
        );
    }
```

```rust
        ReloadOutcome::Applied { warnings, .. } => {
            for warning in warnings.iter().filter(|w| w.code == TLS_KEY_FILE_IN_MANAGED_MODE) {
                emit(
                    Level::Warn,
                    "config_warning",
                    json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
                );
            }
            ApplyOutcome::Applied
        }
```

(add `managed_warnings` and `TLS_KEY_FILE_IN_MANAGED_MODE` to the `use gateway_runtime::{...}` list; the other startup warnings of a later snapshot stay ignored, as today.) Test in `crates/gateway-runtime/tests/runtime.rs`:

```rust
#[test]
fn a_private_key_file_is_noted_for_a_managed_node_and_a_reference_is_not() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "/etc/gw/cert.pem", "private_key_file": "/etc/gw/key.pem" });
    let warnings = gateway_runtime::managed_warnings(&compile(&doc));
    assert_eq!(warnings.len(), 1);
    assert_eq!(warnings[0].code, gateway_runtime::TLS_KEY_FILE_IN_MANAGED_MODE);
    assert_eq!(warnings[0].pointer, "/spec/listeners/0/tls/private_key_file");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    assert!(gateway_runtime::managed_warnings(&compile(&doc)).is_empty());
}
```

`apps/gatewayd/src/serve.rs`: after `CAPABILITIES`:

```rust
/// Listed by a managed node only: the standalone `/v1/status` never claims
/// them (E2a).
pub(crate) const MANAGED_ONLY_CAPABILITIES: [&str; 1] = ["secret_bundle"];
```

`apps/gatewayd/src/managed.rs`: `AdminState::new` takes `Vec<&'static str>` (`admin.rs` line 159), so keep static strings. Replace `capabilities()` and the admin call by:

```rust
/// The names a managed node enforces: the common list and the managed-only ones.
fn capability_names() -> Vec<&'static str> {
    CAPABILITIES
        .iter()
        .chain(MANAGED_ONLY_CAPABILITIES.iter())
        .copied()
        .collect()
}

/// The capability list a managed node enforces and sends in `Hello`.
fn capabilities() -> Vec<String> {
    capability_names().into_iter().map(str::to_string).collect()
}
```

and `AdminState::new(capability_names(), Some(Arc::clone(&status)))` near line 752. Import `MANAGED_ONLY_CAPABILITIES` in the `use crate::serve::{...}` list at line 42.

- [ ] **Step 4: Implement the Python side**

Create `python/control-plane/src/gateway_control/secret_refs.py`:

```python
"""The secret ids a configuration document references (E2 spec 9.1). One place decides what counts as a
reference, so the capability list, the publish pins and the distributor's bundle all agree. Never raises: a
document of an unexpected shape references nothing (the node's own check stays the final authority)."""

from __future__ import annotations

from typing import Any


def references(document: Any) -> list[tuple[str, str]]:
    """`(secret id, JSON pointer of the reference)` in document order: `tls.certificate_ref` and
    `tls.private_key_ref` of each HTTPS listener. The node keeps `tls` for HTTPS listeners only, so a
    reference on an HTTP listener is not one."""
    spec = document.get("spec") if isinstance(document, dict) else None
    listeners = spec.get("listeners") if isinstance(spec, dict) else None
    found: list[tuple[str, str]] = []
    if isinstance(listeners, list):
        for index, listener in enumerate(listeners):
            if not isinstance(listener, dict) or listener.get("protocol") != "HTTPS":
                continue
            tls = listener.get("tls")
            if not isinstance(tls, dict):
                continue
            for key in ("certificate_ref", "private_key_ref"):
                value = tls.get(key)
                if isinstance(value, str):
                    found.append((value, f"/spec/listeners/{index}/tls/{key}"))
    return found


def referenced_secret_ids(document: Any) -> list[str]:
    """Sorted, unique ids named by `references(document)`."""
    return sorted({secret_id for secret_id, _ in references(document)})
```

`capabilities.py`: add `"secret_bundle"` last in `NAMES` with the comment `# E2a: listed by a managed gatewayd only; required when the document references a secret.`, import `from gateway_control.secret_refs import referenced_secret_ids`, change the comment above the `python_plugins` branch (`... re-appends its name at the end of NAMES, so this stays last.`) to `... re-appends its name at the end of NAMES, so this stays last before secret_bundle.`, and just before `return required`:

```python
    # E2a: a document that references a secret needs the node to take a bundle. Stays last, as `python_plugins` did.
    if referenced_secret_ids(document):
        required.append("secret_bundle")
```

`tests/fake_node.py`: add `"secret_bundle"` at the end of `GATEWAYD_CAPABILITIES` (a fake node stands for a current gatewayd). In `tests/integration/test_distribution.py` find the test that compares `NAMES` with the node's `/v1/status` list (search `capabilities.NAMES`): the managed node now lists 20 names, so the expected set there is `{*CAPABILITIES}`; adjust the assertion to `set(capabilities.NAMES) <= set(status["capabilities"])` if it was an equality.

- [ ] **Step 5: Run**

```
cargo test --locked -p gateway-runtime
cargo test --locked -p gatewayd --bin gatewayd
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_outbox_consumer.py python/control-plane/tests/test_distributor.py
```

Expected: PASS. (`test_distributor.py` uses fake nodes; its capability tests keep passing because `secret_bundle` is only required for documents with references.)

- [ ] **Step 6: Commit**

```
cargo fmt --all
cargo clippy --locked --workspace --all-targets -- -D warnings
git add crates apps python
git commit -m "feat: add the secret_bundle capability and refuse secret references outside managed mode"
```

---
### Task 9: Listener certificates from the bundle, served through a certificate cell

This is where Task 1's result decides the build. The text below is the path for **S1 passed** (hot rotation). The section "Fallback B" at the end of this task lists what changes when S1 failed.

**Files:**
- Modify: `crates/gateway-config/src/secret.rs` (reference check), `lib.rs`
- Create: `crates/gateway-runtime/src/cert_cell.rs`
- Modify: `crates/gateway-runtime/src/tls.rs`, `restart.rs`, `reload.rs`, `lib.rs`
- Modify: `apps/gatewayd/src/serve.rs` (`prepare_first` takes the bundle; the expiry gauge reads the registry)
- Modify: `crates/gateway-runtime/tests/tls.rs`

**Interfaces:**
- Consumes: `SecretBundle` (Task 5), `ListenerTls::source` (Task 7), `Mode` (Task 8), Task 1's finding.
- Produces:
  - `gateway_config::check_refs(config: &CompiledConfig, bundle: &SecretBundle) -> Vec<Problem>`: `SECRET_MISSING` at `/spec/listeners/<i>/tls/certificate_ref` (or `private_key_ref`) for a reference not in the bundle, `SECRET_UNREFERENCED` at `/secrets/<id>` for a bundled id nothing references. Messages are fixed text.
  - `gateway_runtime::{LeafMaterial, CertCell, CellAccept, ListenerCerts, Staged, listener_certs}`:
    - `LeafMaterial::from_pems(certificate_pem, private_key_pem, cert_pointer, key_pointer, cert_noun, key_noun) -> Result<LeafMaterial, Problem>` (the checks the file path already makes: PEM chain, unencrypted key, not expired, key matches; `TLS_INVALID`; the messages keep their present wording, with `cert_noun` and `key_noun` as their subject: `"certificate file"` and `"private key file"` for files, `"the certificate secret"` and `"the private key secret"` for references, so `tests/tls.rs`, `tests/integration/test_tls.py` and the operations guide do not change; the whole chain is also installed into a throwaway context, so a chain the TLS library cannot use is refused at staging and never reaches a handshake); `not_after_unix() -> Option<f64>`
    - `CertCell::new(LeafMaterial)`, `current() -> Arc<LeafMaterial>`
    - `CellAccept: pingora::listeners::TlsAccept`, serves `cell.current()` on every full handshake; sets nothing on error so the handshake fails closed
    - `ListenerCerts::register(&self, listener_id, LeafMaterial) -> Arc<CertCell>`, `current(&self, listener_id) -> Option<Arc<LeafMaterial>>`, `stage(&self, config, bundle) -> Result<Staged, Vec<Problem>>`, `not_after(&self) -> Vec<(String, f64)>`
    - `Staged::commit(self)` swaps every staged leaf in; dropping a `Staged` changes nothing; `Staged` has a hand-written `Debug` that prints only the number of listeners (the tests call `unwrap_err()` on a `Result<Staged, _>`, which needs `Debug`, and a derived one would print key material)
    - `listener_certs() -> &'static ListenerCerts` (process-wide, like `serve_gate()`; plan decision P8)
  - `listener_tls_with(listeners, bundle, certs)`; `listener_tls(listeners)` stays as the file-only wrapper
  - `Reloader::apply_snapshot(trigger, bytes, &SecretBundle)`; `apply_bytes` stays and means an empty bundle (plan decision P9)
  - `serve::prepare_first(config, config_dir, &SecretBundle)`
  - restart rule: files to files with another path, or files to refs, or refs to files need a restart; refs to refs never do.

- [ ] **Step 1: Write the failing tests**

Append to `crates/gateway-config/src/secret.rs` tests module:

```rust
    #[test]
    fn the_codes_are_spelled_once() {
        assert_eq!(
            [SECRET_MISSING, SECRET_UNREFERENCED, SECRET_REUSED],
            ["SECRET_MISSING", "SECRET_UNREFERENCED", "SECRET_REUSED"]
        );
    }
```

Create `crates/gateway-config/tests/secret_refs.rs`:

```rust
mod common;

use gateway_config::{
    CompileContext, Secret, SecretBundle, SecretEntry, check_refs, compile_config, parse_config,
    SECRET_MISSING, SECRET_UNREFERENCED,
};
use serde_json::json;

fn entry(id: &str) -> SecretEntry {
    SecretEntry {
        id: id.into(),
        version: "1".into(),
        media_type: "application/x-pem-file".into(),
        sha256: [0; 32],
        value: Secret::new(b"fake".to_vec()),
    }
}

fn compiled(tls: serde_json::Value) -> gateway_config::CompiledConfig {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] = tls;
    let native = parse_config(&common::bytes(&doc)).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

#[test]
fn every_reference_is_found_and_every_secret_is_used() {
    let config = compiled(json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" }));
    let ok = SecretBundle::from_entries(vec![entry("edge-cert"), entry("edge-key")]).unwrap();
    assert!(check_refs(&config, &ok).is_empty());

    let missing = SecretBundle::from_entries(vec![entry("edge-cert")]).unwrap();
    let problems = check_refs(&config, &missing);
    assert_eq!(
        problems.iter().map(|p| (p.code, p.pointer.as_str())).collect::<Vec<_>>(),
        [(SECRET_MISSING, "/spec/listeners/0/tls/private_key_ref")]
    );

    let extra = SecretBundle::from_entries(vec![entry("edge-cert"), entry("edge-key"), entry("stray")]).unwrap();
    let problems = check_refs(&config, &extra);
    assert_eq!(
        problems.iter().map(|p| (p.code, p.pointer.as_str())).collect::<Vec<_>>(),
        [(SECRET_UNREFERENCED, "/secrets/stray")]
    );
}

#[test]
fn a_plaintext_listener_references_nothing_whatever_its_document_names() {
    // Compilation keeps `tls` for HTTPS listeners only, so references written
    // on an HTTP listener are not references: the bundle entries they would
    // name are unreferenced, and the control plane (Task 8) counts the same way.
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    let native = parse_config(&common::bytes(&doc)).unwrap();
    let config = compile_config(native, &CompileContext::standalone()).unwrap();
    assert!(check_refs(&config, &SecretBundle::empty()).is_empty());
    let both = SecretBundle::from_entries(vec![entry("edge-cert"), entry("edge-key")]).unwrap();
    assert_eq!(
        check_refs(&config, &both).iter().map(|p| p.pointer.as_str()).collect::<Vec<_>>(),
        ["/secrets/edge-cert", "/secrets/edge-key"]
    );
}

#[test]
fn files_reference_nothing_so_any_secret_is_unreferenced() {
    let config = compiled(json!({ "certificate_file": "/c.pem", "private_key_file": "/k.pem" }));
    assert!(check_refs(&config, &SecretBundle::empty()).is_empty());
    let one = SecretBundle::from_entries(vec![entry("stray")]).unwrap();
    assert_eq!(check_refs(&config, &one).len(), 1);
}
```

Append to `crates/gateway-runtime/tests/tls.rs`:

```rust
use gateway_config::{Secret, SecretBundle, SecretEntry};
use gateway_runtime::{ListenerCerts, listener_tls_with};

fn entry(id: &str, pem: Vec<u8>) -> SecretEntry {
    SecretEntry {
        id: id.into(),
        version: "1".into(),
        media_type: "application/x-pem-file".into(),
        sha256: openssl::sha::sha256(&pem),
        value: Secret::new(pem),
    }
}

fn refs_config() -> CompiledConfig {
    let mut doc = minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
    compile_pass(&doc)
}

/// What `compile` does, but accepting the reference form (it needs no managed context to compile).
fn compile_pass(doc: &Value) -> CompiledConfig {
    compile(doc)
}

fn bundle(k: &PKey<Private>, from: i64, to: i64) -> SecretBundle {
    SecretBundle::from_entries(vec![
        entry("edge-cert", certificate(k, from, to).to_pem().unwrap()),
        entry("edge-key", k.private_key_to_pem_pkcs8().unwrap()),
    ])
    .unwrap()
}

fn fingerprint(certs: &ListenerCerts, listener: &str) -> Vec<u8> {
    certs.current(listener).unwrap().chain[0]
        .digest(MessageDigest::sha256())
        .unwrap()
        .to_vec()
}

#[test]
fn a_listener_by_reference_gets_settings_and_a_registered_cell() {
    let certs = ListenerCerts::default();
    let k = key();
    let config = refs_config();
    let settings = listener_tls_with(&config.listeners, &bundle(&k, -60, 86_400), &certs).unwrap();
    assert!(settings[0].is_some());
    assert_eq!(certs.not_after().len(), 1);
    assert_eq!(certs.not_after()[0].0, config.listeners[0].id);
}

#[test]
fn a_reference_problem_names_the_pointer_and_never_the_material() {
    let certs = ListenerCerts::default();
    let k = key();
    let config = refs_config();
    // Expired.
    let problem = match listener_tls_with(&config.listeners, &bundle(&k, -3600, -60), &certs) {
        Ok(_) => panic!("expected a problem"),
        Err(p) => p,
    };
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_ref");
    // The key of another certificate.
    let other = key();
    let mixed = SecretBundle::from_entries(vec![
        entry("edge-cert", certificate(&k, -60, 86_400).to_pem().unwrap()),
        entry("edge-key", other.private_key_to_pem_pkcs8().unwrap()),
    ])
    .unwrap();
    let problem = match listener_tls_with(&config.listeners, &mixed, &certs) {
        Ok(_) => panic!("expected a problem"),
        Err(p) => p,
    };
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_ref");
    assert!(!format!("{problem:?}").contains("BEGIN"));
}

#[test]
fn a_staged_leaf_is_served_only_after_commit_and_a_refused_one_changes_nothing() {
    let certs = ListenerCerts::default();
    let (first, second) = (key(), key());
    let config = refs_config();
    listener_tls_with(&config.listeners, &bundle(&first, -60, 86_400), &certs).unwrap();
    let before = fingerprint(&certs, "http");

    let staged = certs.stage(&config, &bundle(&second, -60, 86_400)).unwrap();
    assert_eq!(fingerprint(&certs, "http"), before, "staging serves nothing yet");
    drop(staged);
    assert_eq!(fingerprint(&certs, "http"), before, "a dropped stage changes nothing");

    let bad = certs.stage(&config, &bundle(&second, -3600, -60)).unwrap_err();
    assert_eq!(bad[0].code, TLS_INVALID);
    assert_eq!(fingerprint(&certs, "http"), before);

    certs.stage(&config, &bundle(&second, -60, 86_400)).unwrap().commit();
    assert_ne!(fingerprint(&certs, "http"), before);
}

#[test]
fn staging_a_listener_that_was_never_registered_is_refused() {
    let certs = ListenerCerts::default();
    let config = refs_config();
    let problems = certs.stage(&config, &bundle(&key(), -60, 86_400)).unwrap_err();
    assert_eq!(problems[0].code, gateway_runtime::RESTART_REQUIRED);
}
```

(`certs.current(listener)` is a small accessor used by the tests: `pub fn current(&self, listener_id: &str) -> Option<Arc<LeafMaterial>>`. It is part of the interface above; add it to the list in the implementation step.) The listener id in `minimal()` is `http`; if `minimal()` differs, use that id.

Add the real-handshake test to `crates/gateway-runtime/src/cert_cell.rs` (see Step 3, test module there).

Restart rule tests, in `crates/gateway-runtime/src/restart.rs` tests module:

```rust
    #[test]
    fn references_may_change_but_the_source_kind_may_not() {
        let mut files = doc();
        files["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
        files["spec"]["listeners"][0]["tls"] = json!({ "certificate_file": "/a.pem", "private_key_file": "/a.key" });
        let mut refs = files.clone();
        refs["spec"]["listeners"][0]["tls"] = json!({ "certificate_ref": "one-cert", "private_key_ref": "one-key" });
        let mut other_refs = files.clone();
        other_refs["spec"]["listeners"][0]["tls"] = json!({ "certificate_ref": "two-cert", "private_key_ref": "two-key" });
        let (files, refs, other_refs) = (compile(&files), compile(&refs), compile(&other_refs));
        assert!(restart_required_managed(&refs, &other_refs).is_empty());
        assert_eq!(pointers(&restart_required_managed(&files, &refs)), ["/spec/listeners/0/tls"]);
        assert_eq!(pointers(&restart_required_managed(&refs, &files)), ["/spec/listeners/0/tls"]);
    }
```

- [ ] **Step 2: Run, expect failure**

```
cargo test --locked -p gateway-config --test secret_refs 2>&1 | tail -5
cargo test --locked -p gateway-runtime --test tls 2>&1 | tail -5
```

Expected: unresolved imports (`check_refs`, `ListenerCerts`, `listener_tls_with`).

- [ ] **Step 3: Implement `check_refs`**

Append to `crates/gateway-config/src/secret.rs` (above the tests module):

```rust
/// Checks a compiled configuration against its bundle: every reference names a
/// bundled secret, and every bundled secret is named by a reference
/// (spec 9.3, `SECRET_MISSING` and `SECRET_UNREFERENCED`).
pub fn check_refs(config: &crate::CompiledConfig, bundle: &SecretBundle) -> Vec<crate::Problem> {
    let mut problems = Vec::new();
    let mut referenced = std::collections::BTreeSet::new();
    for (i, listener) in config.listeners.iter().enumerate() {
        let Some(crate::TlsSource::Refs { certificate, private_key }) =
            listener.tls.as_ref().and_then(|tls| tls.source())
        else {
            continue;
        };
        for (name, id) in [("certificate_ref", certificate), ("private_key_ref", private_key)] {
            referenced.insert(id.to_string());
            if bundle.get(id).is_none() {
                problems.push(crate::Problem::new(
                    SECRET_MISSING,
                    format!("/spec/listeners/{i}/tls/{name}"),
                    "the secret this reference names is not in the bundle",
                ));
            }
        }
    }
    for entry in bundle.iter() {
        if !referenced.contains(&entry.id) {
            problems.push(crate::Problem::new(
                SECRET_UNREFERENCED,
                format!("/secrets/{}", entry.id),
                "no reference names this secret",
            ));
        }
    }
    problems
}
```

Export `check_refs` from `lib.rs` in the `pub use secret::{...}` list.

- [ ] **Step 4: Implement the certificate cell**

Create `crates/gateway-runtime/src/cert_cell.rs`:

```rust
//! Listener certificates that are served from a cell (E2 spec 9.4, D17 (a)).
//! The acceptor of such a listener has no certificate; Pingora calls
//! `CellAccept::certificate_callback` on every full handshake, which installs
//! whatever the cell holds then. A new certificate therefore reaches the next
//! new connection with no restart; open connections and resumed sessions keep
//! the one they negotiated (resumption skips the callback; accepted).

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use arc_swap::ArcSwap;
use async_trait::async_trait;
use gateway_config::{CompiledConfig, Problem, TlsSource};
use openssl::asn1::Asn1Time;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{SslContextBuilder, SslMethod};
use openssl::x509::X509;
use pingora::listeners::TlsAccept;
use pingora::protocols::tls::TlsRef;
use pingora::tls::ext;

use crate::tls::{TLS_INVALID, invalid_chain, leaf_problem};

/// A parsed, checked certificate chain and its key.
pub struct LeafMaterial {
    pub chain: Vec<X509>,
    key: PKey<Private>,
}

impl LeafMaterial {
    /// The checks a file-based listener gets at startup, on bytes in memory:
    /// a PEM chain, an unencrypted PEM key that matches the leaf, a leaf
    /// that has not expired, and a chain the TLS library can install. The
    /// messages are the ones the file path always had, with `cert_noun` and
    /// `key_noun` as their subject; they never carry the bytes.
    pub fn from_pems(
        certificate_pem: &[u8],
        private_key_pem: &[u8],
        cert_pointer: &str,
        key_pointer: &str,
        cert_noun: &str,
        key_noun: &str,
    ) -> Result<Self, Problem> {
        let chain = match X509::stack_from_pem(certificate_pem) {
            Ok(chain) if !chain.is_empty() => chain,
            _ => {
                return Err(Problem::new(
                    TLS_INVALID,
                    cert_pointer,
                    format!("{cert_noun} is not a PEM certificate chain"),
                ));
            }
        };
        // The callback refuses every passphrase request, so an encrypted key
        // fails at once instead of prompting on the terminal.
        let key: PKey<Private> = PKey::private_key_from_pem_callback(private_key_pem, |_| Ok(0))
            .map_err(|_| {
                Problem::new(
                    TLS_INVALID,
                    key_pointer,
                    format!("{key_noun} is not an unencrypted PEM private key"),
                )
            })?;
        let leaf = &chain[0];
        let now = Asn1Time::days_from_now(0).map_err(|_| leaf_problem(cert_pointer))?;
        // Fails closed: a comparison error is a problem, never a pass.
        match now.compare(leaf.not_after()) {
            Ok(std::cmp::Ordering::Greater) => {
                return Err(Problem::new(TLS_INVALID, cert_pointer, "certificate has expired"));
            }
            Ok(_) => {}
            Err(_) => return Err(leaf_problem(cert_pointer)),
        }
        let mismatch = || {
            Problem::new(
                TLS_INVALID,
                key_pointer,
                "private key does not match the certificate",
            )
        };
        let matches = leaf
            .public_key()
            .map(|public| public.public_eq(&key))
            .unwrap_or(false);
        if !matches {
            return Err(mismatch());
        }
        // Install the whole chain and the key into a throwaway context, the
        // calls the acceptor of a file listener makes at startup. A chain the
        // library cannot use is refused here, at staging; the per-handshake
        // callback then installs material that is known to install.
        let mut probe =
            SslContextBuilder::new(SslMethod::tls()).map_err(|_| leaf_problem(cert_pointer))?;
        probe
            .set_certificate(leaf)
            .map_err(|_| invalid_chain(cert_pointer))?;
        for intermediate in &chain[1..] {
            probe
                .add_extra_chain_cert(intermediate.clone())
                .map_err(|_| invalid_chain(cert_pointer))?;
        }
        probe
            .set_private_key(&key)
            .and_then(|()| probe.check_private_key())
            .map_err(|_| mismatch())?;
        Ok(Self { chain, key })
    }

    /// Expiry of the leaf in Unix seconds.
    pub fn not_after_unix(&self) -> Option<f64> {
        let epoch = Asn1Time::from_unix(0).ok()?;
        let diff = epoch.diff(self.chain[0].not_after()).ok()?;
        Some((i64::from(diff.days) * 86_400 + i64::from(diff.secs)) as f64)
    }

    pub(crate) fn key(&self) -> &PKey<Private> {
        &self.key
    }
}

impl std::fmt::Debug for LeafMaterial {
    // Never prints the key or the certificate: only how long the chain is.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "LeafMaterial({} certificates)", self.chain.len())
    }
}

/// The material a listener serves, replaced as a whole.
pub struct CertCell {
    leaf: ArcSwap<LeafMaterial>,
}

impl CertCell {
    pub fn new(leaf: LeafMaterial) -> Self {
        Self {
            leaf: ArcSwap::from_pointee(leaf),
        }
    }

    pub fn current(&self) -> Arc<LeafMaterial> {
        self.leaf.load_full()
    }

    fn replace(&self, leaf: LeafMaterial) {
        self.leaf.store(Arc::new(leaf));
    }
}

/// Pingora's per-handshake hook for one listener.
pub struct CellAccept {
    cell: Arc<CertCell>,
}

impl CellAccept {
    pub fn new(cell: Arc<CertCell>) -> Self {
        Self { cell }
    }
}

#[async_trait]
impl TlsAccept for CellAccept {
    async fn certificate_callback(&self, ssl: &mut TlsRef) {
        let leaf = self.cell.current();
        // The hook returns `()`, so it cannot abort a handshake. It does not
        // need to: every leaf in a cell passed `LeafMaterial::from_pems`, which
        // installs the same chain and key into a throwaway context, so these
        // calls do not fail for it. Were one to fail anyway, the handshake is
        // left without a certificate (or, for a failure on an intermediate,
        // with this listener's own leaf and a shorter chain): it fails closed
        // or serves this listener's own material, never another listener's.
        if ext::ssl_use_certificate(ssl, &leaf.chain[0]).is_err()
            || ext::ssl_use_private_key(ssl, leaf.key()).is_err()
        {
            return;
        }
        for intermediate in &leaf.chain[1..] {
            if ext::ssl_add_chain_cert(ssl, intermediate).is_err() {
                return;
            }
        }
    }
}

/// Cells by listener id: one process, one registry (like `serve_gate()`).
#[derive(Default)]
pub struct ListenerCerts {
    cells: Mutex<HashMap<String, Arc<CertCell>>>,
}

/// Leaves checked and waiting for the generation that uses them to publish.
pub struct Staged {
    updates: Vec<(Arc<CertCell>, LeafMaterial)>,
}

impl std::fmt::Debug for Staged {
    // Never prints material: only how many listeners are waiting.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Staged({} listeners)", self.updates.len())
    }
}

impl Staged {
    /// Swaps every staged leaf in. Called after the snapshot is published.
    pub fn commit(self) {
        for (cell, leaf) in self.updates {
            cell.replace(leaf);
        }
    }
}

impl ListenerCerts {
    fn lock(&self) -> std::sync::MutexGuard<'_, HashMap<String, Arc<CertCell>>> {
        self.cells.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Creates (or replaces) the cell of `listener_id`; used when the first
    /// generation builds the listener's settings.
    pub fn register(&self, listener_id: &str, leaf: LeafMaterial) -> Arc<CertCell> {
        let cell = Arc::new(CertCell::new(leaf));
        self.lock().insert(listener_id.to_string(), Arc::clone(&cell));
        cell
    }

    pub fn current(&self, listener_id: &str) -> Option<Arc<LeafMaterial>> {
        self.lock().get(listener_id).map(|cell| cell.current())
    }

    /// Checks the leaf of every listener of `config` that names its material
    /// by reference, against `bundle`, and returns what `commit` will swap.
    /// A listener that was not built by reference at startup cannot change
    /// source without a restart, which the restart check reports first; if it
    /// still gets here it is refused with `RESTART_REQUIRED`.
    pub fn stage(
        &self,
        config: &CompiledConfig,
        bundle: &gateway_config::SecretBundle,
    ) -> Result<Staged, Vec<Problem>> {
        let cells = self.lock();
        let mut updates = Vec::new();
        let mut problems = Vec::new();
        for (i, listener) in config.listeners.iter().enumerate() {
            let Some(TlsSource::Refs { certificate, private_key }) =
                listener.tls.as_ref().and_then(|tls| tls.source())
            else {
                continue;
            };
            let cert_pointer = format!("/spec/listeners/{i}/tls/certificate_ref");
            let key_pointer = format!("/spec/listeners/{i}/tls/private_key_ref");
            let Some(cell) = cells.get(&listener.id) else {
                problems.push(Problem::new(
                    crate::restart::RESTART_REQUIRED,
                    format!("/spec/listeners/{i}/tls"),
                    "changing a listener's certificate source requires a restart",
                ));
                continue;
            };
            let (Some(cert), Some(key)) = (bundle.get(certificate), bundle.get(private_key)) else {
                problems.push(Problem::new(
                    gateway_config::SECRET_MISSING,
                    cert_pointer,
                    "the secret this reference names is not in the bundle",
                ));
                continue;
            };
            match LeafMaterial::from_pems(
                cert.value.expose(),
                key.value.expose(),
                &cert_pointer,
                &key_pointer,
                "the certificate secret",
                "the private key secret",
            ) {
                Ok(leaf) => updates.push((Arc::clone(cell), leaf)),
                Err(problem) => problems.push(problem),
            }
        }
        if problems.is_empty() {
            Ok(Staged { updates })
        } else {
            Err(problems)
        }
    }

    /// `(listener id, Unix seconds)` of each registered leaf, for
    /// `gatewayd_listener_certificate_not_after_seconds`.
    pub fn not_after(&self) -> Vec<(String, f64)> {
        let mut out: Vec<(String, f64)> = self
            .lock()
            .iter()
            .filter_map(|(id, cell)| Some((id.clone(), cell.current().not_after_unix()?)))
            .collect();
        out.sort_by(|a, b| a.0.cmp(&b.0));
        out
    }
}

static CERTS: std::sync::OnceLock<ListenerCerts> = std::sync::OnceLock::new();

/// The process-wide registry.
pub fn listener_certs() -> &'static ListenerCerts {
    CERTS.get_or_init(ListenerCerts::default)
}

#[cfg(test)]
mod tests {
    use super::*;
    use openssl::ec::{EcGroup, EcKey};
    use openssl::hash::MessageDigest;
    use openssl::nid::Nid;
    use openssl::ssl::{Ssl, SslAcceptor, SslContext, SslVersion};
    use openssl::x509::X509NameBuilder;
    use openssl::x509::extension::BasicConstraints;
    use pingora::protocols::tls::SslStream;
    use pingora::protocols::tls::server::handshake_with_callback;

    /// A certificate for `common_name`, valid for a day: self-signed, or
    /// signed by `issuer`; a CA when `is_ca`.
    fn make(
        common_name: &str,
        issuer: Option<(&X509, &PKey<Private>)>,
        is_ca: bool,
    ) -> (X509, PKey<Private>) {
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
        let mut name = X509NameBuilder::new().unwrap();
        name.append_entry_by_text("CN", common_name).unwrap();
        let name = name.build();
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name).unwrap();
        builder.set_pubkey(&key).unwrap();
        builder.set_not_before(&Asn1Time::days_from_now(0).unwrap()).unwrap();
        builder.set_not_after(&Asn1Time::days_from_now(1).unwrap()).unwrap();
        if is_ca {
            builder
                .append_extension(BasicConstraints::new().critical().ca().build().unwrap())
                .unwrap();
        }
        match issuer {
            Some((ca, signer)) => {
                builder.set_issuer_name(ca.subject_name()).unwrap();
                builder.sign(signer, MessageDigest::sha256()).unwrap();
            }
            None => {
                builder.set_issuer_name(&name).unwrap();
                builder.sign(&key, MessageDigest::sha256()).unwrap();
            }
        }
        (builder.build(), key)
    }

    fn material(chain_pem: &[u8], key: &PKey<Private>) -> LeafMaterial {
        LeafMaterial::from_pems(
            chain_pem,
            &key.private_key_to_pem_pkcs8().unwrap(),
            "/c",
            "/k",
            "the certificate secret",
            "the private key secret",
        )
        .unwrap()
    }

    fn leaf(common_name: &str) -> LeafMaterial {
        let (cert, key) = make(common_name, None, false);
        material(&cert.to_pem().unwrap(), &key)
    }

    /// A leaf signed by a CA, as one two-certificate PEM chain.
    fn two_certificate_chain() -> LeafMaterial {
        let (ca, ca_key) = make("ca.test", None, true);
        let (cert, key) = make("leaf.test", Some((&ca, &ca_key)), false);
        let mut pem = cert.to_pem().unwrap();
        pem.extend(ca.to_pem().unwrap());
        material(&pem, &key)
    }

    /// What a client saw in one full handshake.
    #[derive(Debug, PartialEq)]
    struct Seen {
        name: String,
        chain_len: usize,
        version: String,
    }

    /// What the client saw of the server's certificate and of the connection.
    fn describe(ssl: &openssl::ssl::SslRef) -> Option<Seen> {
        let peer = ssl.peer_certificate()?;
        let entry = peer.subject_name().entries().next()?;
        Some(Seen {
            name: entry.data().to_string().ok()?,
            chain_len: ssl.peer_cert_chain()?.len(),
            version: ssl.version_str().to_string(),
        })
    }

    /// One handshake over an in-memory pipe against the cell. `None` when
    /// either side failed. `client_max` caps the client's protocol version.
    async fn seen_by(cell: &Arc<CertCell>, client_max: Option<SslVersion>) -> Option<Seen> {
        let acceptor = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls()).unwrap().build();
        let accept = CellAccept::new(Arc::clone(cell));
        let (client, server) = tokio::io::duplex(64 * 1024);
        let (done, finished) = tokio::sync::oneshot::channel::<()>();
        let task = tokio::spawn(async move {
            let mut context = SslContext::builder(SslMethod::tls()).unwrap();
            context.set_max_proto_version(client_max).unwrap();
            let context = context.build();
            let mut stream = SslStream::new(Ssl::new(&context).unwrap(), client).unwrap();
            let seen = match stream.connect().await {
                Ok(()) => describe(stream.ssl()),
                Err(_) => None,
            };
            // A TLS 1.3 client is finished before the server has sent its session tickets: keep the
            // stream (and the pipe) open until the server side is done, or the server's handshake
            // fails with a broken pipe.
            let _ = finished.await;
            drop(stream);
            seen
        });
        let served = handshake_with_callback(&acceptor, server, &accept).await;
        let _ = done.send(());
        let seen = task.await.unwrap();
        served.ok().and(seen)
    }

    async fn served_name(cell: &Arc<CertCell>) -> Option<String> {
        seen_by(cell, None).await.map(|s| s.name)
    }

    #[tokio::test]
    async fn the_cell_serves_what_it_holds_at_each_handshake() {
        let cell = Arc::new(CertCell::new(leaf("one.test")));
        assert_eq!(served_name(&cell).await.as_deref(), Some("one.test"));
        cell.replace(leaf("two.test"));
        assert_eq!(served_name(&cell).await.as_deref(), Some("two.test"));
    }

    #[tokio::test]
    async fn a_two_certificate_chain_is_served_whole() {
        let cell = Arc::new(CertCell::new(two_certificate_chain()));
        let seen = seen_by(&cell, None).await.unwrap();
        assert_eq!(seen.name, "leaf.test");
        assert_eq!(seen.chain_len, 2, "the intermediate must follow the leaf");
    }

    #[tokio::test]
    async fn a_client_that_speaks_tls_12_only_gets_the_cell_certificate_too() {
        let cell = Arc::new(CertCell::new(leaf("one.test")));
        let seen = seen_by(&cell, Some(SslVersion::TLS1_2)).await.unwrap();
        assert_eq!(seen.name, "one.test");
        assert_eq!(seen.version, "TLSv1.2");
    }

    #[test]
    fn a_bad_pem_message_carries_no_material() {
        let error = match LeafMaterial::from_pems(
            b"not pem BEGIN canary",
            b"canary",
            "/c",
            "/k",
            "the certificate secret",
            "the private key secret",
        ) {
            Ok(_) => panic!("must fail"),
            Err(e) => e,
        };
        assert!(!format!("{error:?}").contains("canary"));
        assert_eq!(error.message, "the certificate secret is not a PEM certificate chain");
    }

    #[test]
    fn the_file_wording_is_kept_for_files() {
        let (cert, key) = make("one.test", None, false);
        let other = make("two.test", None, false).1;
        let error = match LeafMaterial::from_pems(
            &cert.to_pem().unwrap(),
            &other.private_key_to_pem_pkcs8().unwrap(),
            "/c",
            "/k",
            "certificate file",
            "private key file",
        ) {
            Ok(_) => panic!("must fail"),
            Err(e) => e,
        };
        assert_eq!(error.message, "private key does not match the certificate");
        let error = match LeafMaterial::from_pems(
            b"x",
            &key.private_key_to_pem_pkcs8().unwrap(),
            "/c",
            "/k",
            "certificate file",
            "private key file",
        ) {
            Ok(_) => panic!("must fail"),
            Err(e) => e,
        };
        assert_eq!(error.message, "certificate file is not a PEM certificate chain");
    }

    #[test]
    fn debug_of_the_material_and_of_a_stage_prints_no_bytes() {
        let leaf = leaf("one.test");
        assert_eq!(format!("{leaf:?}"), "LeafMaterial(1 certificates)");
        assert_eq!(format!("{:?}", Staged { updates: Vec::new() }), "Staged(0 listeners)");
    }
}
```

`crates/gateway-runtime/src/lib.rs`: add `mod cert_cell;` and

```rust
pub use cert_cell::{CellAccept, CertCell, LeafMaterial, ListenerCerts, Staged, listener_certs};
```

and extend the `pub use tls::{...}` with `listener_tls_with`.

- [ ] **Step 5: Use the cell in `tls.rs`**

Replace `listener_tls`, `listener_settings` and add the two helpers (`leaf_problem` is the old `internal`, made `pub(crate)`):

```rust
/// Builds the TLS settings of every HTTPS listener from files only (standalone).
pub fn listener_tls(listeners: &[CompiledListener]) -> Result<Vec<Option<TlsSettings>>, Problem> {
    listener_tls_with(listeners, &SecretBundle::empty(), crate::cert_cell::listener_certs())
}

/// The same, and a listener that names its material by reference takes it
/// from `bundle`, registers a certificate cell in `certs` and gets settings
/// whose acceptor has no certificate: the cell supplies it per handshake.
pub fn listener_tls_with(
    listeners: &[CompiledListener],
    bundle: &SecretBundle,
    certs: &ListenerCerts,
) -> Result<Vec<Option<TlsSettings>>, Problem> {
    listeners
        .iter()
        .enumerate()
        .map(|(i, listener)| match &listener.tls {
            Some(tls) => listener_settings(i, listener, tls, bundle, certs).map(Some),
            None => Ok(None),
        })
        .collect()
}

fn listener_settings(
    index: usize,
    listener: &CompiledListener,
    tls: &ListenerTls,
    bundle: &SecretBundle,
    certs: &ListenerCerts,
) -> Result<TlsSettings, Problem> {
    let alpn = if listener.http2 { ALPN::H2H1 } else { ALPN::H1 };
    match tls.source() {
        Some(TlsSource::Files { certificate, private_key }) => {
            let cert_pointer = format!("/spec/listeners/{index}/tls/certificate_file");
            let key_pointer = format!("/spec/listeners/{index}/tls/private_key_file");
            let cert_pem = read(certificate, &cert_pointer, "certificate file")?;
            let key_pem = read(private_key, &key_pointer, "private key file")?;
            let leaf = LeafMaterial::from_pems(
                &cert_pem,
                &key_pem,
                &cert_pointer,
                &key_pointer,
                "certificate file",
                "private key file",
            )?;
            let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
                .map_err(|_| leaf_problem(&cert_pointer))?;
            builder
                .set_certificate(&leaf.chain[0])
                .map_err(|_| invalid_chain(&cert_pointer))?;
            for intermediate in &leaf.chain[1..] {
                builder
                    .add_extra_chain_cert(intermediate.clone())
                    .map_err(|_| invalid_chain(&cert_pointer))?;
            }
            builder
                .set_private_key(leaf.key())
                .and_then(|()| builder.check_private_key())
                .map_err(|_| {
                    Problem::new(
                        TLS_INVALID,
                        key_pointer.clone(),
                        "private key does not match the certificate",
                    )
                })?;
            let mut settings = TlsSettings::from(builder);
            settings.set_alpn(alpn);
            Ok(settings)
        }
        Some(TlsSource::Refs { certificate, private_key }) => {
            let cert_pointer = format!("/spec/listeners/{index}/tls/certificate_ref");
            let key_pointer = format!("/spec/listeners/{index}/tls/private_key_ref");
            let (Some(cert), Some(key)) = (bundle.get(certificate), bundle.get(private_key)) else {
                return Err(Problem::new(
                    gateway_config::SECRET_MISSING,
                    cert_pointer,
                    "the secret this reference names is not in the bundle",
                ));
            };
            let leaf = LeafMaterial::from_pems(
                cert.value.expose(),
                key.value.expose(),
                &cert_pointer,
                &key_pointer,
                "the certificate secret",
                "the private key secret",
            )?;
            let cell = certs.register(&listener.id, leaf);
            let mut settings = TlsSettings::with_callbacks(Box::new(CellAccept::new(cell)))
                .map_err(|_| leaf_problem(&cert_pointer))?;
            settings.set_alpn(alpn);
            Ok(settings)
        }
        None => Err(leaf_problem(&format!("/spec/listeners/{index}/tls"))),
    }
}
```

`internal` is renamed `leaf_problem` and `invalid_chain` is made `pub(crate)` (both are used by `cert_cell.rs`); `TLS_INVALID` is already `pub`; `read` stays. Delete the old PEM parse, expiry and key-match code from `listener_settings` (now in `LeafMaterial::from_pems`, with the same messages: the file path passes the nouns `"certificate file"` and `"private key file"`, so `tests/tls.rs` lines asserting `certificate has expired` and `private key does not match the certificate`, `tests/integration/test_tls.py` and `docs/OPERATIONS.md` need no change). Add `use gateway_config::{SecretBundle, TlsSource};` and `use crate::cert_cell::{CellAccept, LeafMaterial, ListenerCerts};`.

`listener_certificate_not_after` keeps reading files, but must skip refs: it already does after Task 7 Step 5 (it matches `source()`).

- [ ] **Step 6: The restart rule**

In `crates/gateway-runtime/src/restart.rs` replace the `if old.tls != new.tls { ... }` block by

```rust
            if tls_needs_restart(old, new) {
                push(
                    format!("/spec/listeners/{i}/tls"),
                    "a listener's certificate source or file path",
                );
            }
```

and add:

```rust
/// Files to files with other paths, and any change of source kind, need a
/// restart. Reference to reference never does: the ids may change and the
/// certificate cell takes the new material (E2 spec 9.4).
fn tls_needs_restart(old: &CompiledListener, new: &CompiledListener) -> bool {
    let source = |l: &CompiledListener| l.tls.as_ref().and_then(|t| t.source());
    match (source(old), source(new)) {
        (Some(TlsSource::Refs { .. }), Some(TlsSource::Refs { .. })) => false,
        (a, b) => a != b,
    }
}
```

(import `CompiledListener`, `TlsSource` from `gateway_config`.)

- [ ] **Step 7: The reloader stages and commits**

In `crates/gateway-runtime/src/reload.rs`:

1. `apply_bytes` becomes a wrapper and a new method takes the bundle:

```rust
    pub fn apply_bytes(&self, trigger: Trigger, bytes: &[u8]) -> ReloadOutcome {
        self.apply_snapshot(trigger, bytes, &SecretBundle::empty())
    }

    /// `apply_bytes` with the snapshot's secret bundle (E2a): listeners that
    /// name their certificate by reference are checked against it before the
    /// generation is prepared and swap their certificate once it is published.
    pub fn apply_snapshot(&self, trigger: Trigger, bytes: &[u8], secrets: &SecretBundle) -> ReloadOutcome {
        let Some(bytes_loader) = self.bytes_loader.as_ref() else {
            return self.finish(trigger, ReloadOutcome::Internal);
        };
        self.reload_with(trigger, true, &|| bytes_loader(bytes), secrets)
    }
```

2. `reload()` calls `self.reload_with(trigger, wait, &|| (self.loader)(&self.path), &SecretBundle::empty())`.
3. `reload_with` gains a last parameter `secrets: &SecretBundle` and passes it to `self.run(load, secrets)`; `run` passes it to `run_loaded(loaded, secrets)`.
4. In `run_loaded`, after the capability gate and the restart check, before `startup_warnings`:

```rust
        let ref_problems = gateway_config::check_refs(&loaded.config, secrets);
        if !ref_problems.is_empty() {
            return ReloadOutcome::Invalid(ref_problems);
        }
        let staged = match listener_certs().stage(&loaded.config, secrets) {
            Ok(staged) => staged,
            Err(problems) => return ReloadOutcome::Invalid(problems),
        };
```

and right after `self.store.publish_shared(...)` succeeds (before the "Report the new generation" block):

```rust
        staged.commit();
```

If `publish_shared` fails or shutdown starts, `staged` is dropped and changes nothing. Import `SecretBundle` and `listener_certs`.

- [ ] **Step 8: gatewayd**

In `apps/gatewayd/src/serve.rs` `prepare_first(config, config_dir)` gains `secrets: &SecretBundle` and starts with

```rust
    let ref_problems = gateway_config::check_refs(&config, secrets);
    if let Some(problem) = ref_problems.into_iter().next() {
        return Err(problem);
    }
    let tls = gateway_runtime::listener_tls_with(&config.listeners, secrets, gateway_runtime::listener_certs())?;
```

(replacing `let tls = listener_tls(&config.listeners)?;`). Because `listener_tls` is no longer called in this file, remove `listener_tls` from the `use gateway_runtime::{...}` list at the top of `serve.rs` (line ~16) and delete the mention of `listener_tls` in the doc comment near line ~382; an unused import fails `clippy -D warnings`. The standalone caller passes `&SecretBundle::empty()`; the managed caller (Task 10) passes the snapshot's. In the same file, the expiry gauge (lines ~555-562) becomes

```rust
    let file_not_after =
        gateway_runtime::listener_certificate_not_after(&store.load().config().listeners);
    metrics.register_labelled_gauge(
        "listener_certificate_not_after_seconds",
        "Expiry of each HTTPS listener's certificate, in Unix seconds.",
        "listener",
        move || {
            let mut all = file_not_after.clone();
            all.extend(gateway_runtime::listener_certs().not_after());
            all
        },
    );
```

and its comment says: files are read once, references are read from the cell at scrape time.

- [ ] **Step 9: Run**

```
cargo test --locked -p gateway-config
cargo test --locked -p gateway-runtime
cargo build --locked -p gatewayd
```

Expected: PASS (the build fails until Task 10 adds the argument at the managed call site: in this task pass `&SecretBundle::empty()` there too and let Task 10 replace it).

- [ ] **Step 10: Commit**

```
cargo fmt --all
cargo clippy --locked --workspace --all-targets -- -D warnings
git add crates apps
git commit -m "feat(runtime): serve listener certificates from the secret bundle and swap them without a restart"
```

#### Fallback B (use only if Task 1 recorded FAIL)

The registry and the staging/validation stay (they give early `TLS_INVALID` and a place for `RESTART_REQUIRED`). Changes:

1. `listener_settings`, `Refs` branch: build the acceptor like the `Files` branch (`set_certificate`, `add_extra_chain_cert`, `set_private_key`, `check_private_key`) from the leaf, register the cell for expiry reporting only, and do not use `CellAccept`.
2. `ListenerCerts::stage`: for a listener that is registered, compare the staged leaf's certificate chain DER with the registered one; if they differ, return a `RESTART_REQUIRED` problem. The code of `stage` in this branch is:

```rust
            let current = cell.current();
            let same_chain = current.chain.len() == leaf.chain.len()
                && current
                    .chain
                    .iter()
                    .zip(&leaf.chain)
                    .all(|(a, b)| a.to_der().ok() == b.to_der().ok());
            if same_chain {
                continue;
            }
            problems.push(Problem::new(
                crate::restart::RESTART_REQUIRED,
                format!("/spec/listeners/{i}/tls"),
                "changing a listener's certificate requires a restart",
            ));
```

   (it replaces `updates.push(...)`; `commit` swaps nothing and `Staged` holds no updates). `run_loaded` must map a `RESTART_REQUIRED` problem from `stage` to `ReloadOutcome::RestartRequired(problems)`, not to `ReloadOutcome::Invalid`: in `reload.rs` replace the `Err(problems) => return ReloadOutcome::Invalid(problems)` arm of Step 7 by
   `Err(problems) if problems.iter().all(|p| p.code == crate::restart::RESTART_REQUIRED) => return ReloadOutcome::RestartRequired(problems),` followed by the `Invalid` arm. (`RESTART_REQUIRED` is a permanent NACK code: it is not in the distributor's `TEMPORARY` set, so the rollout monitor halts the rollout, and the operator rotates by restarting each node, which takes the new revision as its first snapshot. Tasks 15 and 19 say so.)
3. `restart.rs tls_needs_restart` stays as written (ids may change; a changed certificate is refused by `stage`).
4. Record "listener certificate rotation: rolling restart" in `docs/evidence/credentials-e2a/spikes.md`, in `docs/OPERATIONS.md` (Task 19) and tell the owner (spec D17 accepts this).
5. The test `a_staged_leaf_is_served_only_after_commit...` becomes: staging a different certificate returns `RESTART_REQUIRED` (and a reload through the reloader reports `ReloadOutcome::RestartRequired`), staging the same material succeeds.

---
### Task 10: The managed apply takes the bundle (first generation, reloads, reuse check, status, process hardening)

**Files:**
- Create: `apps/gatewayd/src/secret_pins.rs`, `apps/gatewayd/src/harden.rs`
- Modify: `apps/gatewayd/src/main.rs` (modules), `apps/gatewayd/src/managed.rs`, `apps/gatewayd/Cargo.toml` (`libc = "0.2"`), `Cargo.lock` (the `gatewayd` package gains the dependency `libc`; `libc` itself is already locked)
- Modify: `crates/gateway-distribution/src/status.rs`, `crates/gateway-distribution/src/client.rs` (`Attempt`)

**Interfaces:**
- Consumes: `VerifiedSnapshot.secrets` (Task 6), `Reloader::apply_snapshot` and `serve::prepare_first(config, dir, &SecretBundle)` (Task 9), `SECRET_REUSED` (Task 5).
- Produces:
  - `secret_pins::HeldPins { check(&self, &SecretBundle) -> Option<ApplyFailure>, record(&mut self, &SecretBundle) }`: digests (never values) of every `(id, version)` this process applied, capped at 1024 pairs
  - `ManagedApply::apply` refuses a reused `(id, version)` with another digest as `SECRET_REUSED` at `/secrets/<id>` (the control plane never lets an id and version change content, and refuses to create a secret with the id of a deleted one, Task 13; a node that sees the same pair with other bytes is therefore looking at a replayed or forged bundle), then applies with the bundle (first generation or reload), then records the pins only after an applied outcome
  - `ManagedStatus::set_secret_pins(Vec<(String, String)>)` and a `secrets: [{id, version}]` list in `/v1/status` under `managed`; ids and versions only
  - `harden::process()` (Linux): `prctl(PR_SET_DUMPABLE, 0)`, called first in `managed::run`; a failure is logged once as `harden_failed` and does not stop the node

- [ ] **Step 1: Write the failing tests**

Create `apps/gatewayd/src/secret_pins.rs` with its tests first (implementation follows in Step 3; the file compiles only once both are present, so write both, then run):

```rust
//! The `(id, version)` pairs this process has applied, with the digest of
//! their value (spec 9.3 `SECRET_REUSED`: an id and version are never reused
//! for other content). Values are not kept; only digests.

use std::collections::{HashMap, VecDeque};

use gateway_config::{SECRET_REUSED, SecretBundle};
use gateway_distribution::ApplyFailure;

const CAP: usize = 1024;

#[derive(Default)]
pub(crate) struct HeldPins {
    digests: HashMap<(String, String), [u8; 32]>,
    order: VecDeque<(String, String)>,
}

impl HeldPins {
    /// The first entry of `bundle` whose id and version this process already
    /// applied with another digest.
    pub(crate) fn check(&self, bundle: &SecretBundle) -> Option<ApplyFailure> {
        bundle.iter().find_map(|entry| {
            let held = self.digests.get(&(entry.id.clone(), entry.version.clone()))?;
            (held != &entry.sha256).then(|| {
                ApplyFailure::new(
                    SECRET_REUSED,
                    format!("/secrets/{}", entry.id),
                    "this secret id and version were applied before with other content",
                )
            })
        })
    }

    /// Remembers the pins of an applied bundle; the oldest are forgotten
    /// beyond the cap (a forgotten pair can be reused only after 1024 others).
    pub(crate) fn record(&mut self, bundle: &SecretBundle) {
        for entry in bundle.iter() {
            let key = (entry.id.clone(), entry.version.clone());
            if self.digests.insert(key.clone(), entry.sha256).is_none() {
                self.order.push_back(key);
            }
        }
        while self.order.len() > CAP {
            if let Some(old) = self.order.pop_front() {
                self.digests.remove(&old);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{Secret, SecretEntry};

    fn bundle(id: &str, version: &str, digest: u8) -> SecretBundle {
        SecretBundle::from_entries(vec![SecretEntry {
            id: id.into(),
            version: version.into(),
            media_type: "application/x-pem-file".into(),
            sha256: [digest; 32],
            value: Secret::new(b"fake".to_vec()),
        }])
        .unwrap()
    }

    #[test]
    fn the_same_content_again_is_fine_other_content_is_reuse() {
        let mut pins = HeldPins::default();
        assert!(pins.check(&bundle("edge-cert", "1", 1)).is_none());
        pins.record(&bundle("edge-cert", "1", 1));
        assert!(pins.check(&bundle("edge-cert", "1", 1)).is_none());
        assert!(pins.check(&bundle("edge-cert", "2", 9)).is_none(), "a new version is not reuse");
        let failure = pins.check(&bundle("edge-cert", "1", 2)).unwrap();
        assert_eq!((failure.code.as_str(), failure.pointer.as_str()), ("SECRET_REUSED", "/secrets/edge-cert"));
    }

    #[test]
    fn the_oldest_pins_are_forgotten_beyond_the_cap() {
        let mut pins = HeldPins::default();
        for i in 0..(CAP + 5) {
            pins.record(&bundle("edge-cert", &i.to_string(), 1));
        }
        assert_eq!(pins.digests.len(), CAP);
        assert!(pins.check(&bundle("edge-cert", "0", 2)).is_none(), "forgotten");
        assert!(pins.check(&bundle("edge-cert", &(CAP + 4).to_string(), 2)).is_some());
    }
}
```

Create `apps/gatewayd/src/harden.rs`:

```rust
//! Process hardening that needs no privilege. A node holds private keys in
//! memory (spec 9.4), so the process asks the kernel not to dump its memory
//! on a crash or to a debugger of the same user. The unit files of the
//! deployment add `LimitCORE=0`, so no core file is written either.

/// Clears the dumpable flag. Returns `false` when the kernel refused (the
/// caller logs it). On a platform without the call the function does nothing
/// and returns `true`. The test below also reads `/proc/self/fd` afterwards,
/// because the `process_open_fds` gauge reads that directory at scrape time.
pub(crate) fn process() -> bool {
    #[cfg(target_os = "linux")]
    {
        // SAFETY: prctl with PR_SET_DUMPABLE takes plain integers and has no pointers.
        unsafe { libc::prctl(libc::PR_SET_DUMPABLE, 0, 0, 0, 0) == 0 }
    }
    #[cfg(not(target_os = "linux"))]
    {
        true
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    /// The flag is process-wide, so the check runs in a child process: the
    /// test binary that runs every other test keeps its own flag.
    #[test]
    fn the_process_is_not_dumpable_afterwards() {
        if std::env::var_os("HARDEN_CHILD").is_some() {
            assert!(super::process());
            // SAFETY: PR_GET_DUMPABLE takes no pointers.
            let flag = unsafe { libc::prctl(libc::PR_GET_DUMPABLE, 0, 0, 0, 0) };
            assert_eq!(flag, 0);
            // The `process_open_fds` gauge reads this directory at scrape time (`metrics.rs`).
            assert!(
                std::fs::read_dir("/proc/self/fd").is_ok(),
                "a node that is not dumpable can no longer count its own descriptors"
            );
            return;
        }
        let exe = std::env::current_exe().unwrap();
        let status = std::process::Command::new(exe)
            .args(["--exact", "harden::tests::the_process_is_not_dumpable_afterwards"])
            .env("HARDEN_CHILD", "1")
            .status()
            .unwrap();
        assert!(status.success());
    }
}
```

Add a test to `apps/gatewayd/src/managed.rs` tests (next to `a_first_snapshot_that_cannot_compile_is_nacked_and_keeps_waiting`):

```rust
    fn https_refs_document() -> Vec<u8> {
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ))
        .unwrap();
        doc["spec"]["listeners"][0]["protocol"] = serde_json::json!("HTTPS");
        doc["spec"]["listeners"][0]["tls"] =
            serde_json::json!({ "certificate_ref": "edge-cert", "private_key_ref": "edge-key" });
        doc.to_string().into_bytes()
    }

    #[test]
    fn a_first_snapshot_whose_references_are_not_in_the_bundle_is_nacked_and_keeps_waiting() {
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let ApplyOutcome::Rejected(errors) = apply.apply(&verified(&https_refs_document())) else {
            panic!("a missing secret must be refused")
        };
        let seen: Vec<(&str, &str)> = errors.iter().map(|e| (e.code.as_str(), e.pointer.as_str())).collect();
        assert_eq!(seen[0], ("SECRET_MISSING", "/spec/listeners/0/tls/certificate_ref"));
        assert!(rx.try_recv().is_err());
        assert!(apply.first.lock().unwrap().is_some(), "still waiting for a first snapshot");
    }

    #[test]
    fn a_bundle_nothing_references_is_nacked() {
        let (tx, _rx) = mpsc::channel();
        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
        let mut snapshot = verified(include_bytes!("../../../examples/standalone/gateway-minimal.json"));
        snapshot.secrets = Arc::new(
            gateway_config::SecretBundle::from_entries(vec![gateway_config::SecretEntry {
                id: "stray".into(),
                version: "1".into(),
                media_type: "application/octet-stream".into(),
                sha256: [0; 32],
                value: gateway_config::Secret::new(b"fake".to_vec()),
            }])
            .unwrap(),
        );
        let ApplyOutcome::Rejected(errors) = apply.apply(&snapshot) else { panic!("must be refused") };
        assert_eq!((errors[0].code.as_str(), errors[0].pointer.as_str()), ("SECRET_UNREFERENCED", "/secrets/stray"));
    }
```

In `crates/gateway-distribution/src/status.rs` tests add:

```rust
    #[test]
    fn the_status_lists_secret_ids_and_versions_and_nothing_else() {
        let status = ManagedStatus::new("n", "e");
        let key = key_of(1, 1);
        status.set_active("s", &key);
        status.set_secret_pins(vec![("edge-cert".into(), "3".into())]);
        let body = status.to_json();
        assert_eq!(body["secrets"], json!([{ "id": "edge-cert", "version": "3" }]));
        status.set_active("s", &key);
        assert_eq!(status.to_json()["secrets"], json!([]), "a new activation clears the pins until they are set");
    }
```

Add to the `tests` module of `status.rs`, next to the existing literals at lines ~360 and ~407, the helper the test above uses (the `RevisionKey` literal there, copied, with `secrets_sha256: None`):

```rust
    fn key_of(epoch: u64, generation: u64) -> RevisionKey {
        RevisionKey {
            source_id: "control-plane:s".into(),
            epoch,
            generation,
            snapshot_id: format!("s/{epoch}/{generation}"),
            payload_sha256: [0xab; 32],
            secrets_sha256: None,
        }
    }
```

`secrets_sha256: None` is the field Task 6 adds; the other fields are the ones the existing literals have.

- [ ] **Step 2: Run, expect failure**

```
cargo test --locked -p gatewayd --bin gatewayd secret_pins 2>&1 | tail -5
```

Expected: unresolved module/`set_secret_pins`.

- [ ] **Step 3: Implement**

`apps/gatewayd/src/main.rs`: add `mod harden;` and `mod secret_pins;` with the other `mod` lines. `apps/gatewayd/Cargo.toml`: `libc = "0.2"` under `[dependencies]`. Then update the lock file without changing any resolved version: `cargo update -w` (no network is needed: `libc` is already resolved through `gateway-distribution`), and check `git diff Cargo.lock` shows only the added `"libc"` line in the `gatewayd` package entry.

`crates/gateway-distribution/src/status.rs`: in `Inner` add `secret_pins: Vec<(String, String)>,`; in `activate` set `inner.secret_pins.clear();`; add

```rust
    /// The ids and versions of the bundle the active revision was applied with
    /// (never values or digests).
    pub fn set_secret_pins(&self, pins: Vec<(String, String)>) {
        self.lock().secret_pins = pins;
    }
```

and in `to_json` add `"secrets": inner.secret_pins.iter().map(|(id, version)| json!({ "id": id, "version": version })).collect::<Vec<_>>(),` to the top-level object.

`crates/gateway-distribution/src/client.rs`: add `secret_pins: Vec<(String, String)>,` to `Attempt`, set in `Attempt::of` from `verified.secrets.iter().map(|e| (e.id.clone(), e.version.clone())).collect()`, and at the control-plane `set_active` call (line ~1254) add right after it `self.status.set_secret_pins(attempt.secret_pins.clone());`. The cache-origin call at ~1281 is unchanged (a cached revision has no bundle).

`apps/gatewayd/src/managed.rs`:

1. `struct ManagedApply` gains `pins: Mutex<HeldPins>,` (built with `Mutex::new(HeldPins::default())` in `new`); import `crate::secret_pins::HeldPins` and `gateway_config::SecretBundle`.
2. Replace `impl Apply for ManagedApply`:

```rust
impl Apply for ManagedApply {
    fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
        if let Some(failure) = self.pins.lock().unwrap_or_else(|e| e.into_inner()).check(&snapshot.secrets) {
            return ApplyOutcome::Rejected(vec![failure]);
        }
        let result = match self.reloader.get() {
            Some(reloader) => outcome(reloader.apply_snapshot(
                Trigger::Managed,
                &snapshot.payload,
                &snapshot.secrets,
            )),
            None => self.apply_first(snapshot),
        };
        if result == ApplyOutcome::Applied {
            self.pins.lock().unwrap_or_else(|e| e.into_inner()).record(&snapshot.secrets);
        }
        result
    }
}
```

3. In the free function `prepare_first(bootstrap, load, snapshot)`, change the capability call to `unavailable_capabilities_in(&loaded.config, Mode::Managed)` (Task 8) and the last call to `serve::prepare_first(loaded.config, bootstrap.directory(), &snapshot.secrets)`.
4. `load_snapshot` and `snapshot_paths` need nothing new: refs name no path.
5. In `run`, first statement: `if !harden::process() { warn_line("harden_failed", json!({})); }` (use the module's existing `warn_line`).

The bundle is not retained: `VerifiedSnapshot` (and with it the `Arc<SecretBundle>` and the PEM `Secret`s) is dropped by the client thread when the apply finishes, so the PEM bytes are wiped then; the listener keeps only the parsed `LeafMaterial` (OpenSSL key object). State this in the commit message.

- [ ] **Step 4: Run**

```
cargo test --locked -p gateway-distribution status
cargo test --locked -p gatewayd --bin gatewayd
```

Expected: PASS.

- [ ] **Step 5: Commit**

```
cargo fmt --all
cargo clippy --locked --workspace --all-targets -- -D warnings
git add Cargo.lock apps crates
git commit -m "feat(gatewayd): apply secret bundles in managed mode and report which secret versions serve"
```

`Cargo.lock` is part of this commit: every command of this plan runs with `--locked`, which refuses a build whose lock file does not list a new direct dependency.

---
### Task 11: The node's connector takes TLS 1.3 as its minimum

D-D: a stream that carries private keys does not run below TLS 1.3, on both sides. The node is the client of the stream, so its connector enforces its half whatever the distributor accepts; the distributor's half is Task 15 Step 8 (it reads the negotiated version from the auth context that spike S3 asserts, and holds a snapshot with secrets back on any other stream).

**Files:**
- Modify: `crates/gateway-distribution/src/connector.rs`
- Modify: `docs/OPERATIONS.md` (Task 19)

**Interfaces:**
- Consumes: `connector.rs` builder (`ssl_connector`, `set_min_proto_version(Some(SslVersion::TLS1_2))`).
- Produces: a constant `MINIMUM_TLS: SslVersion = SslVersion::TLS1_3` used there, and a test that a server limited to TLS 1.2 is refused.

- [ ] **Step 1: Write the failing test**

In the `tests` module of `crates/gateway-distribution/src/connector.rs`, after `serve`, add a server whose highest version is limited, and the test:

```rust
    /// Like `serve` with ALPN `h2`, but speaking at most `max`.
    async fn serve_at_most(max: SslVersion, (cert, key): (X509, PKey<openssl::pkey::Private>)) -> u16 {
        let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls_server()).unwrap();
        builder.set_certificate(&cert).unwrap();
        builder.set_private_key(&key).unwrap();
        builder.set_max_proto_version(Some(max)).unwrap();
        builder.set_alpn_select_callback(|_, offered| {
            select_next_proto(ALPN_H2, offered).ok_or(AlpnError::NOACK)
        });
        let acceptor = Arc::new(builder.build());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            while let Ok((tcp, _)) = listener.accept().await {
                let acceptor = Arc::clone(&acceptor);
                tokio::spawn(async move {
                    let ssl = Ssl::new(acceptor.context()).unwrap();
                    let mut stream = SslStream::new(ssl, tcp).unwrap();
                    if Pin::new(&mut stream).accept().await.is_ok() {
                        tokio::time::sleep(Duration::from_secs(5)).await;
                    }
                });
            }
        });
        port
    }

    #[tokio::test]
    async fn the_node_refuses_a_stream_below_tls_13() {
        let ca = testpki::ca_named("trusted CA");
        let trust = [ca.cert.clone()];
        let port = serve_at_most(SslVersion::TLS1_2, server(&ca, valid())).await;
        assert!(connect(&node(&ca), &trust, "cp.test", &https(port)).await.is_err());
        let port = serve_at_most(SslVersion::TLS1_3, server(&ca, valid())).await;
        let stream = connect(&node(&ca), &trust, "cp.test", &https(port)).await.unwrap();
        assert_eq!(stream.inner().ssl().version_str(), "TLSv1.3");
    }
```

- [ ] **Step 2: Run, expect failure**

```
cargo test --locked -p gateway-distribution the_node_refuses_a_stream_below_tls_13
```

Expected: FAIL on the first assertion (the TLS 1.2 server is accepted today).

- [ ] **Step 3: Implement**

In `crates/gateway-distribution/src/connector.rs` replace `SslVersion::TLS1_2` in the `set_min_proto_version(Some(...))` call of `ssl_connector` by `MINIMUM_TLS`, defined above it:

```rust
/// The stream carries private keys (E2 spec 9.3, D-D): nothing below TLS 1.3.
pub const MINIMUM_TLS: SslVersion = SslVersion::TLS1_3;
```

Also change the doc comment of `ssl_connector` (line ~29, "peer verification, TLS 1.2 or newer, ALPN `h2`") to say "TLS 1.3 or newer". This task and Task 8 ship in the same release: a node that lists `secret_bundle` must never run with the old floor, so do not release the capability without the floor.

- [ ] **Step 4: Run and commit**

```
cargo test --locked -p gateway-distribution
git add crates/gateway-distribution
git commit -m "feat(distribution): the node connects to the control plane with TLS 1.3 at least"
```

Release note (Task 19): control planes older than the E2a release whose distributor only offers TLS 1.2 stop working with this node; the distributor in this repository negotiates 1.3 (Task 3 records the proof).

---
### Task 12: Migration `0004_secrets.sql`, the key-encryption key and the `secrets` setting

**Files:**
- Create: `python/control-plane/src/gateway_control/migrations/0004_secrets.sql`
- Create: `python/control-plane/src/gateway_control/secret_keys.py`
- Modify: `python/control-plane/src/gateway_control/settings.py`, `cli.py`, `app.py`, `services.py`
- Modify: `python/control-plane/tests/conftest.py`, `tests/test_migrations.py` (the exact migration list, the table set, the comment), `tests/test_cli.py` (the migration lists it prints), `tests/test_settings.py`
- Create: `python/control-plane/tests/test_secret_keys.py`

**Interfaces:**
- Consumes: `cryptography.hazmat.primitives.ciphers.aead.AESGCM` (checked in Task 3).
- Produces:
  - tables `secrets`, `secret_versions`, `revision_secrets` (columns below), append-only `revision_secrets`, and the column `node_status.held_reason` (null, or one of `secret_revoked`, `secret_provider_missing`, `secret_unavailable`, `tls_version`; written by Task 15)
  - `settings.SecretsSettings(keks: dict[str, Path], active: str)`, `Settings.secrets: SecretsSettings | None`, `settings.load_keks(SecretsSettings) -> dict[str, bytes]` (a regular file reached without following a symbolic link, mode 0400 or 0600, owned by the process user, exactly 32 bytes, all checked on the open descriptor; else `ConfigError` naming the key and never the path or content)
  - `secret_keys.FileKeyWrap(keks, active)` with `seal(value, *, aad) -> Sealed`, `open(sealed, *, aad) -> bytes`, `rewrap(sealed) -> Sealed`; `Sealed(ciphertext, nonce, wrapped_key, wrap_nonce, kek_id)`; `value_aad(set_id, secret_id, version, kind) -> bytes`; `KeyWrapError`
  - `Services.key_wrap: FileKeyWrap | None`
  - config file section:
    ```json
    "secrets": { "keks": { "kek-2027-01": "/etc/gateway-control/kek-2027-01.key" }, "active": "kek-2027-01" }
    ```

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_secret_keys.py`:

```python
"""The key-encryption key, the envelope around a secret value, the `secrets` setting and migration 0004."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from conftest import execute, insert_set, rows

from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, value_aad
from gateway_control.settings import ConfigError, Settings, SecretsSettings, load_keks

KEK_A = bytes(range(32))
KEK_B = bytes(range(1, 33))


def wrap(**keks: bytes) -> FileKeyWrap:
    return FileKeyWrap(keks or {"kek-a": KEK_A}, next(iter(keks or {"kek-a": 0})))


def test_a_sealed_value_round_trips_and_hides_the_value() -> None:
    keys = wrap()
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    sealed = keys.seal(b"fake-private-key-value", aad=aad)
    assert b"fake-private" not in sealed.ciphertext
    assert sealed.kek_id == "kek-a" and len(sealed.nonce) == 12 and len(sealed.wrap_nonce) == 12
    assert keys.open(sealed, aad=aad) == b"fake-private-key-value"


def test_every_seal_uses_fresh_nonces_and_a_fresh_data_key() -> None:
    keys = wrap()
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    first, second = keys.seal(b"same", aad=aad), keys.seal(b"same", aad=aad)
    assert first.nonce != second.nonce and first.wrap_nonce != second.wrap_nonce
    assert first.wrapped_key != second.wrapped_key and first.ciphertext != second.ciphertext


def test_a_row_copied_under_another_identity_does_not_open() -> None:
    keys = wrap()
    set_id = uuid4()
    sealed = keys.seal(b"value", aad=value_aad(set_id, "edge-key", 1, "tls_private_key"))
    for other in (
        value_aad(uuid4(), "edge-key", 1, "tls_private_key"),
        value_aad(set_id, "other-key", 1, "tls_private_key"),
        value_aad(set_id, "edge-key", 2, "tls_private_key"),
        value_aad(set_id, "edge-key", 1, "tls_certificate"),
    ):
        with pytest.raises(KeyWrapError):
            keys.open(sealed, aad=other)


def test_a_wrong_or_unknown_kek_does_not_open() -> None:
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    sealed = wrap(**{"kek-a": KEK_A}).seal(b"value", aad=aad)
    with pytest.raises(KeyWrapError):
        FileKeyWrap({"kek-a": KEK_B}, "kek-a").open(sealed, aad=aad)
    with pytest.raises(KeyWrapError):
        FileKeyWrap({"kek-b": KEK_B}, "kek-b").open(sealed, aad=aad)


def test_rewrap_moves_the_data_key_to_the_active_kek_and_keeps_the_value() -> None:
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    old = FileKeyWrap({"kek-a": KEK_A}, "kek-a")
    sealed = old.seal(b"value", aad=aad)
    both = FileKeyWrap({"kek-a": KEK_A, "kek-b": KEK_B}, "kek-b")
    moved = both.rewrap(sealed)
    assert moved.kek_id == "kek-b" and moved.ciphertext == sealed.ciphertext and moved.nonce == sealed.nonce
    assert both.open(moved, aad=aad) == b"value"
    with pytest.raises(KeyWrapError):
        FileKeyWrap({"kek-a": KEK_A}, "kek-a").open(moved, aad=aad)


def test_an_error_never_carries_the_value_or_a_key() -> None:
    keys = wrap()
    aad = value_aad(uuid4(), "edge-key", 1, "tls_private_key")
    sealed = keys.seal(b"canary-value", aad=aad)
    with pytest.raises(KeyWrapError) as caught:
        keys.open(sealed, aad=b"other")
    assert "canary" not in str(caught.value) and "canary" not in repr(caught.value)


# --- the setting ---------------------------------------------------------------------------------


def write_kek(directory: Path, name: str = "kek.key", *, mode: int = 0o600, data: bytes = KEK_A) -> Path:
    path = directory / name
    path.write_bytes(data)
    path.chmod(mode)
    return path


def section(path: Path) -> dict[str, Any]:
    return {"keks": {"kek-a": str(path)}, "active": "kek-a"}


def parsed(make_settings: Callable[..., Settings], value: Any) -> Settings:
    return make_settings(secrets=value)


def test_no_section_means_no_secret_store(make_settings: Callable[..., Settings]) -> None:
    assert make_settings().secrets is None


def test_the_section_is_parsed(make_settings: Callable[..., Settings], tmp_path: Path) -> None:
    settings = make_settings(secrets=section(write_kek(tmp_path)))
    assert settings.secrets is not None and settings.secrets.active == "kek-a"
    assert load_keks(settings.secrets) == {"kek-a": KEK_A}


@pytest.mark.parametrize(
    "value",
    [
        {"keks": {}, "active": "kek-a"},
        {"keks": {"Kek_A": "/x"}, "active": "Kek_A"},
        {"keks": {"kek-a": "/x"}, "active": "kek-b"},
        {"keks": {"kek-a": "/x"}},
        {"keks": {"kek-a": "/x"}, "active": "kek-a", "extra": 1},
        {"keks": {"kek-a": ""}, "active": "kek-a"},
        "nope",
    ],
)
def test_a_malformed_section_is_refused(make_settings: Callable[..., Settings], value: Any) -> None:
    with pytest.raises(ConfigError):
        make_settings(secrets=value)


def test_the_key_file_must_be_private_owned_and_32_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def check(path: Path) -> None:
        load_keks(SecretsSettings({"kek-a": path}, "kek-a"))

    check(write_kek(tmp_path, "ok"))
    check(write_kek(tmp_path, "ro", mode=0o400))
    for mode in (0o640, 0o644, 0o660):
        with pytest.raises(ConfigError, match="mode"):
            check(write_kek(tmp_path, f"m{mode:o}", mode=mode))
    with pytest.raises(ConfigError, match="32 bytes"):
        check(write_kek(tmp_path, "short", data=b"x" * 31))
    with pytest.raises(ConfigError, match="32 bytes"):
        check(write_kek(tmp_path, "long", data=b"x" * 33))
    with pytest.raises(ConfigError, match="regular file"):
        check(tmp_path)
    with pytest.raises(ConfigError, match="cannot be read"):
        check(tmp_path / "missing")
    link = tmp_path / "link"
    link.symlink_to(write_kek(tmp_path, "target"))
    with pytest.raises(ConfigError, match="cannot be read"):
        check(link)  # a symbolic link is never followed
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
    with pytest.raises(ConfigError, match="owned"):
        check(write_kek(tmp_path, "mine"))


def test_a_setting_error_never_echoes_the_path_or_the_key(tmp_path: Path) -> None:
    path = write_kek(tmp_path, "secret-name-xyz", mode=0o644, data=b"canary" * 5 + b"xx")
    with pytest.raises(ConfigError) as caught:
        load_keks(SecretsSettings({"kek-a": path}, "kek-a"))
    assert "secret-name-xyz" not in str(caught.value) and "canary" not in str(caught.value)


# --- migration 0004 ------------------------------------------------------------------------------


def test_the_tables_exist_and_the_pins_are_append_only(database: str) -> None:
    names = {r[0] for r in rows(database, "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")}
    assert {"secrets", "secret_versions", "revision_secrets"} <= names
    set_id = insert_set(database, "tables")
    execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'edge-key', 'tls_private_key', 't')", (set_id,))
    execute(
        database,
        """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
           VALUES (%s, 'edge-key', 1, 'application/x-pem-file', %s, %s, %s, %s, %s, 'kek-a', 't')""",
        (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w" * 48, b"m" * 12),
    )
    with pytest.raises(psycopg.errors.CheckViolation):  # a wrapped 32-byte key is exactly 48 bytes
        execute(
            database,
            """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
               VALUES (%s, 'edge-key', 2, 'application/octet-stream', %s, %s, %s, %s, %s, 'kek-a', 't')""",
            (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w", b"m" * 12),
        )
    with pytest.raises(psycopg.errors.RestrictViolation):
        execute(database, "UPDATE secret_versions SET ciphertext = %s WHERE set_id = %s", (b"changed", set_id))
    execute(database, "UPDATE secret_versions SET retired_at = now() WHERE set_id = %s", (set_id,))
    with pytest.raises(psycopg.errors.RestrictViolation):
        execute(database, "UPDATE secret_versions SET sha256 = %s WHERE set_id = %s", (b"\x02" * 32, set_id))
    with pytest.raises(psycopg.errors.CheckViolation):
        execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'Bad_Id', 'tls_private_key', 't')", (set_id,))
    with pytest.raises(psycopg.errors.CheckViolation):
        execute(database, "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, 'ok-id', 'unknown', 't')", (set_id,))
    execute(database, "INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('held-1', %s, 't', 't')", (set_id,))
    execute(database, "INSERT INTO node_status (node_id, held_reason) VALUES ('held-1', 'secret_revoked')")
    for reason in ("secret_provider_missing", "secret_unavailable", "tls_version"):
        execute(database, "UPDATE node_status SET held_reason = %s WHERE node_id = 'held-1'", (reason,))
    with pytest.raises(psycopg.errors.CheckViolation):
        execute(database, "UPDATE node_status SET held_reason = 'other' WHERE node_id = 'held-1'")
```

In `tests/conftest.py` add fixtures:

```python
@pytest.fixture
def kek_file(tmp_path: Path) -> Path:
    path = tmp_path / "kek-test.key"
    path.write_bytes(bytes(range(32)))
    path.chmod(0o600)
    return path


@pytest.fixture
def secrets_section(kek_file: Path) -> dict[str, Any]:
    """A `secrets` config section with one key file (use as `make_settings(secrets=secrets_section)`)."""
    return {"keks": {"kek-test": str(kek_file)}, "active": "kek-test"}
```

Append to `tests/test_cli.py` (uses its `config_for` fixture and the `distributor_section` fixture the file already uses):

```python
def test_serve_and_the_distributor_exit_2_when_a_key_file_is_unusable(
    database: str, config_for: Any, distributor_section: dict[str, Any], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """E2a: a key-encryption key that cannot be used stops `serve` and `distributor` with exit 2, before any
    port is bound, and the message names the key id, never the path."""
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("serve must not start"))
    monkeypatch.setattr("gateway_control.distributor.server.serve", lambda settings: pytest.fail("must not start"))
    short = tmp_path / "short-kek-name.key"
    short.write_bytes(b"x" * 31)
    short.chmod(0o600)
    config = config_for(database, secrets={"keks": {"kek-a": str(short)}, "active": "kek-a"}, distributor=distributor_section)
    assert cli.main(["serve", "--config", config]) == 2
    assert cli.main(["distributor", "--config", config]) == 2
    err = capsys.readouterr().err
    assert err.count("secrets.keks.kek-a") == 2 and "short-kek-name" not in err
```

- [ ] **Step 2: Run, expect failure**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_keys.py
```

Expected: collection error (`gateway_control.secret_keys` does not exist).

- [ ] **Step 3: Write the migration**

`python/control-plane/src/gateway_control/migrations/0004_secrets.sql`:

```sql
-- ZAAF Gracia control plane E2a: secret storage and the secret pins of a revision (E2 spec 9.2).
-- Adds tables; no earlier table or column changes meaning. Never edit after release: the runner
-- refuses a database whose recorded checksum differs from this file.

CREATE TABLE secrets (
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    secret_id text NOT NULL CHECK (secret_id ~ '^[a-z][a-z0-9-]{0,62}$'),
    kind text NOT NULL CHECK (kind IN ('tls_private_key', 'tls_certificate', 'ca_bundle', 'client_secret')),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (set_id, secret_id)
);

-- One row per version. The value is envelope ciphertext: AES-256-GCM under a random data key
-- (`ciphertext`, `nonce`), the data key AES-256-GCM-wrapped under the key-encryption key named by
-- `kek_id` (`wrapped_key`, `wrap_nonce`). Only the wrapping may change (key rotation), and the two
-- timestamps that retire or revoke a version.
CREATE TABLE secret_versions (
    set_id uuid NOT NULL,
    secret_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    media_type text NOT NULL CHECK (media_type IN ('application/x-pem-file', 'application/octet-stream')),
    sha256 bytea NOT NULL CHECK (octet_length(sha256) = 32),
    ciphertext bytea NOT NULL CHECK (octet_length(ciphertext) BETWEEN 17 AND 1048592),  -- 1 byte to 1 MiB, plus the 16-byte tag
    nonce bytea NOT NULL CHECK (octet_length(nonce) = 12),
    wrapped_key bytea NOT NULL CHECK (octet_length(wrapped_key) = 48),  -- a 32-byte data key plus the 16-byte tag
    wrap_nonce bytea NOT NULL CHECK (octet_length(wrap_nonce) = 12),
    kek_id text NOT NULL CHECK (kek_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    retired_at timestamptz NULL,
    revoked_at timestamptz NULL,
    revoked_by text NULL,
    PRIMARY KEY (set_id, secret_id, version),
    FOREIGN KEY (set_id, secret_id) REFERENCES secrets (set_id, secret_id)
);

CREATE FUNCTION secret_versions_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.set_id, NEW.secret_id, NEW.version, NEW.media_type, NEW.sha256, NEW.ciphertext, NEW.nonce,
        NEW.created_by, NEW.created_at)
       IS DISTINCT FROM
       (OLD.set_id, OLD.secret_id, OLD.version, OLD.media_type, OLD.sha256, OLD.ciphertext, OLD.nonce,
        OLD.created_by, OLD.created_at) THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation',
            MESSAGE = 'secret_versions: only the key wrapping, retired_at and revoked_at may change';
    END IF;
    IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'secret_versions: a revocation is final';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER secret_versions_immutable BEFORE UPDATE ON secret_versions
    FOR EACH ROW EXECUTE FUNCTION secret_versions_immutable();

-- Which secret versions a revision pins, written in the publish transaction. A secret change is a
-- change of the revision, so it cannot hide behind an identical document hash (TD 11).
CREATE TABLE revision_secrets (
    set_id uuid NOT NULL,
    generation bigint NOT NULL,
    secret_id text NOT NULL,
    version integer NOT NULL,
    sha256 bytea NOT NULL CHECK (octet_length(sha256) = 32),
    PRIMARY KEY (set_id, generation, secret_id),
    FOREIGN KEY (set_id, generation) REFERENCES revisions (set_id, generation),
    FOREIGN KEY (set_id, secret_id, version) REFERENCES secret_versions (set_id, secret_id, version)
);

CREATE TRIGGER revision_secrets_append_only BEFORE UPDATE OR DELETE ON revision_secrets
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER revision_secrets_no_truncate BEFORE TRUNCATE ON revision_secrets
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- Why the distributor holds a node back from the revision it should run (Task 15). Cleared when the
-- stream connects and when a snapshot is sent.
ALTER TABLE node_status ADD COLUMN held_reason text NULL
    CHECK (held_reason IS NULL OR held_reason IN ('secret_revoked', 'secret_provider_missing', 'secret_unavailable', 'tls_version'));
```

The immutability trigger raises `restrict_violation` like the repository's `reject_change()`; the two `INSERT` assertions in the migration test hit the check constraints on `secret_id` and `kind`.

- [ ] **Step 4: Settings, key module, wiring**

`settings.py`:

1. `SecretsSettings` after `DistributorSettings`:

```python
@dataclass(frozen=True)
class SecretsSettings:
    """The optional `secrets` section (E2a): key-encryption key files by id, and which one wraps new
    data keys. Older ids stay listed while rows still use them (rotation, `rewrap-secrets`)."""

    keks: dict[str, Path]
    active: str
```

2. `Settings` gets `secrets: SecretsSettings | None = None` after `distributor`; the top-level allowed keys gain `"secrets"`; at the end of `_parse_settings` the call passes `secrets=_secrets(top["secrets"]) if "secrets" in top else None`.

3. After `_distributor`:

```python
KEK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
KEK_BYTES = 32
MAX_KEKS = 8


def _secrets(value: Any) -> SecretsSettings:
    section = _object(value, "secrets", {"keks", "active"}, {"keks", "active"})
    raw = _object(section["keks"], "secrets.keks", None)
    if not 1 <= len(raw) <= MAX_KEKS:
        raise ConfigError(f"secrets.keks: must list 1 to {MAX_KEKS} key files")
    keks: dict[str, Path] = {}
    for kek_id, path in raw.items():
        if not KEK_ID_RE.fullmatch(kek_id):
            raise ConfigError("secrets.keks: every key must be a key id (lowercase letters, digits, hyphens)")
        keks[kek_id] = Path(_string(path, f"secrets.keks.{kek_id}"))
    active = _string(section["active"], "secrets.active")
    if active not in keks:
        raise ConfigError("secrets.active: must name one of secrets.keks")
    return SecretsSettings(keks, active)


def load_keks(settings: SecretsSettings) -> dict[str, bytes]:
    """Reads every key-encryption key. Each file must be a regular file, mode 0600 or 0400, owned by the
    user this process runs as, and exactly 32 bytes. Raises ConfigError naming the key id, never the path
    or any content."""
    return {kek_id: _read_kek(path, f"secrets.keks.{kek_id}") for kek_id, path in settings.keks.items()}


def _read_kek(path: Path, key: str) -> bytes:
    """One key file, checked on the open descriptor, so nothing can change between the checks and the read,
    and opened without following a symbolic link or waiting on a pipe (the key file is the root of every stored
    secret; the regular-file check below refuses a pipe or a device)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)  # a FIFO at the path must not block the open
    except (OSError, ValueError) as error:
        raise ConfigError(f"{key}: cannot be read") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"{key}: must be a regular file")
        if stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
            raise ConfigError(f"{key}: mode must be 0600 or 0400")
        if info.st_uid != os.geteuid():
            raise ConfigError(f"{key}: must be owned by the user this process runs as")
        data = os.read(fd, KEK_BYTES + 1)
    except OSError as error:
        raise ConfigError(f"{key}: cannot be read") from error
    finally:
        os.close(fd)
    if len(data) != KEK_BYTES:
        raise ConfigError(f"{key}: must hold exactly 32 bytes")
    return data
```

4. `settings.py` needs `import os` (the other imports it uses, `stat` and `Path`, are already there). `_private_file` is not changed: the key files are read by `_read_kek` only.

`secret_keys.py`:

```python
"""Envelope encryption for secret values (E2 spec 9.2): AES-256-GCM under a random data key per
version, the data key AES-256-GCM-wrapped under a key-encryption key (KEK) from a file. Additional
authenticated data binds a value to (set, secret id, version, kind) and a wrapped key to its KEK id,
so a row copied under another identity does not open. Python cannot wipe memory: a plaintext lives as
long as the object that holds it, which is kept short (the distributor drops it with the cache entry)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class KeyWrapError(Exception):
    """A value or a data key could not be opened. Carries no value, key or id."""


@dataclass(frozen=True)
class Sealed:
    ciphertext: bytes
    nonce: bytes
    wrapped_key: bytes
    wrap_nonce: bytes
    kek_id: str


def value_aad(set_id: UUID, secret_id: str, version: int, kind: str) -> bytes:
    return json.dumps([str(set_id), secret_id, version, kind], separators=(",", ":")).encode()


def wrap_aad(kek_id: str) -> bytes:
    return json.dumps([kek_id, "wrap-v1"], separators=(",", ":")).encode()


class FileKeyWrap:
    """The `KeyWrap` of D4: KEKs from files. A KMS adapter implements the same three methods."""

    def __init__(self, keks: Mapping[str, bytes], active: str) -> None:
        if active not in keks:
            raise ValueError("the active key is not among the keys")
        self._keks = dict(keks)
        self.active = active

    def _data_key(self, sealed: Sealed) -> bytes:
        kek = self._keks.get(sealed.kek_id)
        if kek is None:
            raise KeyWrapError("the key-encryption key of this value is not configured")
        try:
            return AESGCM(kek).decrypt(sealed.wrap_nonce, sealed.wrapped_key, wrap_aad(sealed.kek_id))
        except InvalidTag:
            raise KeyWrapError("the data key does not open") from None

    def seal(self, value: bytes, *, aad: bytes) -> Sealed:
        data_key = AESGCM.generate_key(bit_length=256)
        nonce, wrap_nonce = os.urandom(12), os.urandom(12)
        ciphertext = AESGCM(data_key).encrypt(nonce, value, aad)
        wrapped = AESGCM(self._keks[self.active]).encrypt(wrap_nonce, data_key, wrap_aad(self.active))
        return Sealed(ciphertext, nonce, wrapped, wrap_nonce, self.active)

    def open(self, sealed: Sealed, *, aad: bytes) -> bytes:
        data_key = self._data_key(sealed)
        try:
            return AESGCM(data_key).decrypt(sealed.nonce, sealed.ciphertext, aad)
        except InvalidTag:
            raise KeyWrapError("the value does not open") from None

    def rewrap(self, sealed: Sealed) -> Sealed:
        """The same value under the active KEK: only the key wrapping changes."""
        data_key = self._data_key(sealed)
        wrap_nonce = os.urandom(12)
        wrapped = AESGCM(self._keks[self.active]).encrypt(wrap_nonce, data_key, wrap_aad(self.active))
        return Sealed(sealed.ciphertext, sealed.nonce, wrapped, wrap_nonce, self.active)
```

`services.py`: add `key_wrap: FileKeyWrap | None = None` (import under `TYPE_CHECKING`). `app.py` `create_app`: after building `services`:

```python
    if settings.secrets is not None:
        services.key_wrap = FileKeyWrap(load_keks(settings.secrets), settings.secrets.active)
```

(imports `FileKeyWrap` and `load_keks`.) `cli.py`: add

```python
def check_secrets(settings: Settings) -> int:
    """Exit 2 when the `secrets` section names an unusable key file (checked by `serve` and `distributor`
    only: `migrate` never reads a key)."""
    if settings.secrets is None:
        return EXIT_OK
    try:
        load_keks(settings.secrets)
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    return EXIT_OK
```

and call it first in `run_serve` and in `run_distributor` (after the distributor-files check): `if (status := check_secrets(settings)) != EXIT_OK: return status`. Import `load_keks` in `cli.py`.

In `tests/test_migrations.py` (the file is exact about what the package ships):

1. Rename `test_the_package_ships_0001_initial_0002_distribution_and_0003_rollout` to `test_the_package_ships_0001_initial_0002_distribution_0003_rollout_and_0004_secrets` and its expectation to `[(1, "initial"), (2, "distribution"), (3, "rollout"), (4, "secrets")]`.
2. Add `"secrets", "secret_versions", "revision_secrets"` to `TABLES` (the fresh-apply test compares `tables == TABLES`).
3. Change the comment `# [1, 2, 3] since C3` to `# [1, 2, 3, 4] since E2a`.

In `tests/test_cli.py`:

1. `test_migrate_then_check` expects `pending migrations: 0001, 0002, 0003, 0004` and `applied migrations: 0001, 0002, 0003, 0004`.
2. Rename `test_serve_and_the_distributor_need_schema_version_3` to `test_serve_and_the_distributor_need_the_latest_schema`, say in its docstring that a database migrated to 0002 is behind until `migrate` applies the rest, and change its last assertion to `"applied migrations: 0003, 0004"`.

- [ ] **Step 5: Run**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_keys.py python/control-plane/tests/test_migrations.py python/control-plane/tests/test_settings.py python/control-plane/tests/test_cli.py
```

Expected: PASS.

- [ ] **Step 6: Commit**

```
git add python/control-plane
git commit -m "feat(control-plane): add secret storage tables, envelope encryption and the key file setting"
```

---
### Task 13: The secret store and the secret endpoints

**Files:**
- Create: `python/control-plane/src/gateway_control/store/secrets.py`
- Create: `python/control-plane/src/gateway_control/secret_api.py`
- Modify: `python/control-plane/src/gateway_control/app.py` (router), `audit.py` (`DETAIL_KEYS`), `logs.py` (`FIELDS`)
- Create: `python/control-plane/tests/test_secret_api.py`

**Interfaces:**
- Consumes: `FileKeyWrap`, `value_aad` (Task 12), `set_access`, `audited`, `write`, `read_json`, `Problem`.
- Produces (all under `/api/v1/deployment-sets/{set_id}`, role `admin`, bodies capped at the global 4 MiB):
  - `POST /secrets` body `{"id", "kind", "media_type", "value"}` -> 201 metadata
  - `GET /secrets` -> `{"secrets": [metadata]}`
  - `POST /secrets/{id}/versions` body `{"media_type", "value"}` -> 201 metadata
  - `POST /secrets/{id}/versions/{version}/retire` and `/revoke` -> 200 metadata
  - `DELETE /secrets/{id}` -> 204; 409 `secret_in_use` when any revision pins a version. A secret that any revision pinned can therefore never be deleted (the pins are append-only), so an id and version that a node was ever sent are never reissued with other content: the node's `SECRET_REUSED` check (Task 10) cannot be triggered by a delete and re-create. The test `a_pinned_id_never_leaves_so_a_node_never_sees_it_reused` below pins this
  - limits: 256 secrets per set and 100 versions per secret (retired and revoked ones count), else 409 `secret_limit`; a value over 1,048,576 bytes is 422 `secret_too_large` (bytes, not characters); `GET /secrets` lists the newest 20 versions of each secret and a `versions_total`
  - metadata: `{"id", "kind", "created_by", "created_at", "versions_total", "versions": [{"version", "media_type", "sha256_prefix" (8 hex; null for the kind `client_secret`), "created_by", "created_at", "retired_at", "revoked_at"}]}`; a value is never returned
  - audit actions `secret.create`, `secret.version`, `secret.retire`, `secret.revoke`, `secret.delete`; detail keys `secret_id`, `secret_version`, `secret_kind`
  - store functions used by Tasks 14-16: `store.secrets.get_secret`, `versions_of`, `pin_candidates(conn, set_id, ids)`, `sealed_of`, `all_versions` (names below)

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_secret_api.py`:

```python
"""Secret endpoints (E2 spec 9.2): write-only values, admin only, every action audited, nothing echoed."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from conftest import create_set, execute, rows
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.settings import Settings

CANARY = "canary-secret-value-do-not-store-in-clear"


@pytest.fixture
def secret_client(make_client: Callable[..., TestClient], make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> TestClient:
    return make_client(settings=make_settings(secrets=secrets_section))


@pytest.fixture
def pems(test_ca: TestCa) -> dict[str, str]:
    issued = test_ca.issue("edge-secret-test", ["api.localhost"])
    return {"certificate": issued.cert_file.read_text(), "private_key": issued.key_file.read_text()}


def admin(token_for: Callable[..., dict[str, str]]) -> dict[str, str]:
    return token_for("alice", "gc-admins")


def create(client: TestClient, headers: dict[str, str], set_id: str, **body: Any) -> httpx2.Response:
    payload = {"id": "edge-key", "kind": "tls_private_key", "media_type": "application/x-pem-file", **body}
    return client.post(f"/api/v1/deployment-sets/{set_id}/secrets", json=payload, headers=headers)


def test_a_secret_is_created_without_echoing_its_value(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    response = create(secret_client, headers, set_id, value=pems["private_key"])
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] == "edge-key" and body["kind"] == "tls_private_key"
    assert [v["version"] for v in body["versions"]] == [1]
    assert len(body["versions"][0]["sha256_prefix"]) == 8
    assert "BEGIN" not in response.text and "value" not in body
    stored = rows(database, "SELECT ciphertext FROM secret_versions WHERE set_id = %s", (set_id,))
    assert len(stored) == 1 and b"BEGIN" not in bytes(stored[0][0])


def test_listing_shows_metadata_only(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    create(secret_client, headers, set_id, id="edge-cert", kind="tls_certificate", value=pems["certificate"])
    listing = secret_client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=headers)
    assert listing.status_code == 200
    assert [s["id"] for s in listing.json()["secrets"]] == ["edge-cert", "edge-key"]
    assert "BEGIN" not in listing.text


def test_only_an_admin_may_touch_secrets(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    set_id = create_set(secret_client, admin(token_for))
    for group in ("gc-viewers", "gc-editors", "gc-publishers"):
        headers = token_for("bob", group)
        assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 403
        assert secret_client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=headers).status_code == 403


def test_a_second_version_retire_and_revoke(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key"
    added = secret_client.post(f"{base}/versions", json={"media_type": "application/x-pem-file", "value": pems["private_key"]}, headers=headers)
    assert added.status_code == 201 and [v["version"] for v in added.json()["versions"]] == [1, 2]
    retired = secret_client.post(f"{base}/versions/1/retire", headers=headers)
    assert retired.status_code == 200 and retired.json()["versions"][0]["retired_at"] is not None
    revoked = secret_client.post(f"{base}/versions/2/revoke", headers=headers)
    assert revoked.json()["versions"][1]["revoked_at"] is not None
    assert secret_client.post(f"{base}/versions/9/revoke", headers=headers).status_code == 404


def test_an_invalid_value_is_refused_without_echo(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    for kind in ("tls_private_key", "tls_certificate", "ca_bundle"):
        response = create(secret_client, headers, set_id, id=f"bad-{kind.replace('_', '-')}", kind=kind, value=CANARY)
        assert response.status_code == 422, (kind, response.text)
        assert CANARY not in response.text
    assert create(secret_client, headers, set_id, id="Bad_Id", value=CANARY).status_code == 422
    assert create(secret_client, headers, set_id, value="").status_code == 422
    big = create(secret_client, headers, set_id, id="too-big", kind="client_secret", value="x" * (1_048_576 + 1))
    assert big.status_code == 422 and CANARY not in big.text
    short = create(secret_client, headers, set_id, id="short-secret", kind="client_secret", value="x" * 15)
    assert short.status_code == 422 and short.json()["code"] == "secret_invalid"


def test_a_client_secret_shows_no_digest_prefix(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    created = create(secret_client, headers, set_id, id="api-client", kind="client_secret", value="y" * 16)
    assert created.status_code == 201, created.text
    assert created.json()["versions"][0]["sha256_prefix"] is None


def test_the_size_limit_counts_bytes_not_characters(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    # 524,289 characters pass the field limit (1,048,576 characters) but are 1,048,578 bytes in UTF-8:
    # refused before anything is sealed.
    wide = create(secret_client, headers, set_id, id="wide", kind="client_secret", value="\u00e9" * 524_289)
    assert wide.status_code == 422 and wide.json()["code"] == "secret_too_large"
    assert rows(database, "SELECT count(*) FROM secrets WHERE set_id = %s", (set_id,)) == [(0,)]
    exact = create(secret_client, headers, set_id, id="exact", kind="client_secret", value="x" * 1_048_576)
    assert exact.status_code == 201, exact.text[:200]
    base = f"/api/v1/deployment-sets/{set_id}/secrets/exact/versions"
    wide_version = secret_client.post(base, json={"media_type": "application/octet-stream", "value": "\u00e9" * 524_289}, headers=headers)
    assert wide_version.status_code == 422 and wide_version.json()["code"] == "secret_too_large"


def test_the_number_of_secrets_and_versions_is_bounded(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 201
    # Fill the set and the secret straight in the database; the API check is what is under test.
    execute(
        database,
        "INSERT INTO secrets (set_id, secret_id, kind, created_by) SELECT %s, 'bulk-' || g, 'client_secret', 't' FROM generate_series(1, 255) g",
        (set_id,),
    )
    full = create(secret_client, headers, set_id, id="one-too-many", kind="client_secret", value="x" * 16)
    assert full.status_code == 409 and full.json()["code"] == "secret_limit"
    execute(
        database,
        """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id, created_by)
           SELECT %s, 'edge-key', g, 'application/octet-stream', %s, %s, %s, %s, %s, 'kek-test', 't' FROM generate_series(2, 100) g""",
        (set_id, b"\x01" * 32, b"c" * 17, b"n" * 12, b"w" * 48, b"m" * 12),
    )
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    more = secret_client.post(f"{base}/edge-key/versions", json={"media_type": "application/x-pem-file", "value": pems["private_key"]}, headers=headers)
    assert more.status_code == 409 and more.json()["code"] == "secret_limit"
    listing = secret_client.get(base, headers=headers).json()["secrets"]
    edge = next(s for s in listing if s["id"] == "edge-key")
    assert edge["versions_total"] == 100 and [v["version"] for v in edge["versions"]] == list(range(81, 101))


def test_a_repeated_id_conflicts_and_an_unknown_secret_is_404(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str]
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 201
    assert create(secret_client, headers, set_id, value=pems["private_key"]).status_code == 409
    missing = secret_client.post(f"/api/v1/deployment-sets/{set_id}/secrets/nope/versions", json={"media_type": "application/octet-stream", "value": "x"}, headers=headers)
    assert missing.status_code == 404


def test_delete_works_until_a_revision_pins_the_secret(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    from conftest import example_document, publish_document

    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    create(secret_client, headers, set_id, id="pinned-key", value=pems["private_key"])
    generation = publish_document(database, set_id, example_document())
    execute(
        database,
        """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
           SELECT set_id, %s, secret_id, version, sha256 FROM secret_versions WHERE secret_id = 'pinned-key'""",
        (generation,),
    )
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    assert secret_client.delete(f"{base}/edge-key", headers=headers).status_code == 204
    pinned = secret_client.delete(f"{base}/pinned-key", headers=headers)
    assert pinned.status_code == 409 and pinned.json()["code"] == "secret_in_use"


def test_a_pinned_id_never_leaves_so_a_node_never_sees_it_reused(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    """A node remembers (id, version, digest) and NACKs the same pair with other bytes as SECRET_REUSED.
    That cannot follow from a delete and re-create: whatever a node was sent was pinned by a revision, and a
    pinned secret cannot be deleted. An id that was never pinned may be re-created, and starts at version 1
    again because no node has seen it."""
    from conftest import example_document, publish_document

    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    create(secret_client, headers, set_id, value=pems["private_key"])
    generation = publish_document(database, set_id, example_document())
    execute(
        database,
        """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
           SELECT set_id, %s, secret_id, version, sha256 FROM secret_versions WHERE secret_id = 'edge-key'""",
        (generation,),
    )
    assert secret_client.delete(f"{base}/edge-key", headers=headers).status_code == 409
    assert rows(database, "SELECT count(*) FROM secret_versions WHERE secret_id = 'edge-key'") == [(1,)]
    create(secret_client, headers, set_id, id="never-sent", value=pems["private_key"])
    assert secret_client.delete(f"{base}/never-sent", headers=headers).status_code == 204
    again = create(secret_client, headers, set_id, id="never-sent", value=pems["private_key"])
    assert again.status_code == 201 and [v["version"] for v in again.json()["versions"]] == [1]


def test_every_action_is_audited_with_ids_and_never_the_value(
    secret_client: TestClient, token_for: Callable[..., dict[str, str]], pems: dict[str, str], database: str
) -> None:
    headers = admin(token_for)
    set_id = create_set(secret_client, headers)
    create(secret_client, headers, set_id, value=pems["private_key"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key"
    secret_client.post(f"{base}/versions", json={"media_type": "application/x-pem-file", "value": pems["private_key"]}, headers=headers)
    secret_client.post(f"{base}/versions/1/retire", headers=headers)
    secret_client.post(f"{base}/versions/2/revoke", headers=headers)
    secret_client.delete(base, headers=token_for("bob", "gc-publishers"))
    actions = [r[0] for r in rows(database, "SELECT action FROM audit_log WHERE action LIKE 'secret.%' ORDER BY id")]
    assert actions == ["secret.create", "secret.version", "secret.retire", "secret.revoke", "secret.delete"]
    details = rows(database, "SELECT details::text FROM audit_log WHERE action LIKE 'secret.%'")
    joined = " ".join(r[0] for r in details)
    assert "BEGIN" not in joined and "edge-key" in joined
    denied = rows(database, "SELECT result FROM audit_log WHERE action = 'secret.delete'")
    assert denied == [("denied",)]


def test_without_a_secrets_section_the_endpoints_answer_503(
    client: TestClient, token_for: Callable[..., dict[str, str]]
) -> None:
    headers = admin(token_for)
    set_id = create_set(client, headers)
    response = client.get(f"/api/v1/deployment-sets/{set_id}/secrets", headers=headers)
    assert response.status_code == 503 and response.json()["code"] == "secrets_not_configured"
```

Notes: `httpx2` is the HTTP client module the test suite already imports (`tests/conftest.py`). The denied `secret.delete` row exists because `set_access("admin", "secret.delete")` audits a refusal (as `set_policy` does).

- [ ] **Step 2: Run, expect failure**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_api.py 2>&1 | tail -5
```

Expected: 404s (the routes do not exist).

- [ ] **Step 3: The store**

Create `python/control-plane/src/gateway_control/store/secrets.py`:

```python
"""`secrets`, `secret_versions` and `revision_secrets` (E2 spec 9.2). Values are envelope ciphertext; this
module never sees plaintext. Call inside a transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.secret_keys import Sealed
from gateway_control.store.pool import Connection


class VersionLimit(Exception):
    """A secret already has `MAX_VERSIONS_PER_SECRET` versions (retired and revoked ones count)."""


@dataclass(frozen=True)
class SecretRow:
    set_id: UUID
    secret_id: str
    kind: str
    created_by: str
    created_at: datetime


@dataclass(frozen=True)
class VersionRow:
    set_id: UUID
    secret_id: str
    version: int
    media_type: str
    sha256: bytes
    created_by: str
    created_at: datetime
    retired_at: datetime | None
    revoked_at: datetime | None


_SECRET = "set_id, secret_id, kind, created_by, created_at"
_VERSION = "set_id, secret_id, version, media_type, sha256, created_by, created_at, retired_at, revoked_at"


async def create_secret(conn: Connection, set_id: UUID, secret_id: str, kind: str, actor: str) -> SecretRow:
    """Raises psycopg.errors.UniqueViolation when the id exists in the set."""
    cursor = await conn.execute(
        f"INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, %s, %s, %s) RETURNING {_SECRET}",
        (set_id, secret_id, kind, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return SecretRow(**row)


async def get_secret(conn: Connection, set_id: UUID, secret_id: str, *, lock: bool = False) -> SecretRow | None:
    cursor = await conn.execute(
        f"SELECT {_SECRET} FROM secrets WHERE set_id = %s AND secret_id = %s" + (" FOR UPDATE" if lock else ""),
        (set_id, secret_id),
    )
    row = await cursor.fetchone()
    return SecretRow(**row) if row else None


MAX_SECRETS_PER_SET = 256
MAX_VERSIONS_PER_SECRET = 100
LISTED_VERSIONS = 20


async def lock_set_secrets(conn: Connection, set_id: UUID) -> None:
    """Serialises the limit checks of one set (released at the end of the transaction)."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"secrets:{set_id}",))


async def count_secrets(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT count(*) AS n FROM secrets WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None
    return int(row["n"])


async def next_version(conn: Connection, set_id: UUID, secret_id: str) -> int:
    """The version a new row gets. The caller holds the secret row's lock (`get_secret(lock=True)`)."""
    cursor = await conn.execute(
        "SELECT coalesce(max(version), 0) + 1 AS next, count(*) AS total FROM secret_versions WHERE set_id = %s AND secret_id = %s",
        (set_id, secret_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    if int(row["total"]) >= MAX_VERSIONS_PER_SECRET:
        raise VersionLimit
    return int(row["next"])


async def add_version(
    conn: Connection, set_id: UUID, secret_id: str, version: int, media_type: str, sha256: bytes, sealed: Sealed, actor: str
) -> VersionRow:
    cursor = await conn.execute(
        f"""INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce,
                                         wrapped_key, wrap_nonce, kek_id, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_VERSION}""",
        (set_id, secret_id, version, media_type, sha256, sealed.ciphertext, sealed.nonce, sealed.wrapped_key,
         sealed.wrap_nonce, sealed.kek_id, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return VersionRow(**row)


async def versions_of(conn: Connection, set_id: UUID, secret_id: str) -> list[VersionRow]:
    cursor = await conn.execute(
        f"SELECT {_VERSION} FROM secret_versions WHERE set_id = %s AND secret_id = %s ORDER BY version", (set_id, secret_id)
    )
    return [VersionRow(**row) for row in await cursor.fetchall()]


async def all_secrets(conn: Connection, set_id: UUID) -> list[tuple[SecretRow, list[VersionRow]]]:
    cursor = await conn.execute(f"SELECT {_SECRET} FROM secrets WHERE set_id = %s ORDER BY secret_id", (set_id,))
    secrets = [SecretRow(**row) for row in await cursor.fetchall()]
    cursor = await conn.execute(f"SELECT {_VERSION} FROM secret_versions WHERE set_id = %s ORDER BY secret_id, version", (set_id,))
    versions = [VersionRow(**row) for row in await cursor.fetchall()]
    return [(s, [v for v in versions if v.secret_id == s.secret_id]) for s in secrets]


async def mark(conn: Connection, set_id: UUID, secret_id: str, version: int, *, revoke: bool, actor: str) -> VersionRow | None:
    """Sets `retired_at` (or `revoked_at` and `revoked_by`) once; a repeat keeps the first time."""
    if revoke:
        sql = """UPDATE secret_versions SET revoked_at = coalesce(revoked_at, now()), revoked_by = coalesce(revoked_by, %s)
                 WHERE set_id = %s AND secret_id = %s AND version = %s RETURNING """ + _VERSION
        args: tuple = (actor, set_id, secret_id, version)
    else:
        sql = """UPDATE secret_versions SET retired_at = coalesce(retired_at, now())
                 WHERE set_id = %s AND secret_id = %s AND version = %s RETURNING """ + _VERSION
        args = (set_id, secret_id, version)
    cursor = await conn.execute(sql, args)
    row = await cursor.fetchone()
    return VersionRow(**row) if row else None


async def is_pinned(conn: Connection, set_id: UUID, secret_id: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 AS one FROM revision_secrets WHERE set_id = %s AND secret_id = %s LIMIT 1", (set_id, secret_id)
    )
    return await cursor.fetchone() is not None


async def delete_secret(conn: Connection, set_id: UUID, secret_id: str) -> bool:
    await conn.execute("DELETE FROM secret_versions WHERE set_id = %s AND secret_id = %s", (set_id, secret_id))
    cursor = await conn.execute("DELETE FROM secrets WHERE set_id = %s AND secret_id = %s RETURNING 1 AS one", (set_id, secret_id))
    return await cursor.fetchone() is not None


async def pin_candidates(conn: Connection, set_id: UUID, ids: list[str]) -> dict[str, VersionRow]:
    """For each id, the highest version that is neither retired nor revoked (what a publish pins)."""
    if not ids:
        return {}
    cursor = await conn.execute(
        f"""SELECT DISTINCT ON (secret_id) {_VERSION} FROM secret_versions
            WHERE set_id = %s AND secret_id = ANY(%s) AND retired_at IS NULL AND revoked_at IS NULL
            ORDER BY secret_id, version DESC""",
        (set_id, ids),
    )
    return {row["secret_id"]: VersionRow(**row) for row in await cursor.fetchall()}


async def sealed_of(conn: Connection, set_id: UUID, secret_id: str, version: int) -> tuple[str, Sealed] | None:
    """`(kind, sealed)` of one stored version, for the distributor and rewrap."""
    cursor = await conn.execute(
        """SELECT s.kind, v.ciphertext, v.nonce, v.wrapped_key, v.wrap_nonce, v.kek_id
           FROM secret_versions v JOIN secrets s ON s.set_id = v.set_id AND s.secret_id = v.secret_id
           WHERE v.set_id = %s AND v.secret_id = %s AND v.version = %s""",
        (set_id, secret_id, version),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return row["kind"], Sealed(bytes(row["ciphertext"]), bytes(row["nonce"]), bytes(row["wrapped_key"]), bytes(row["wrap_nonce"]), row["kek_id"])
```

- [ ] **Step 4: The endpoints**

Create `python/control-plane/src/gateway_control/secret_api.py`:

```python
"""Secret endpoints (E2 spec 9.2, 10.4): write-only, `admin` on the set, every action audited. A value is
checked for form, sealed and stored; it is never returned, logged, put in an error or in the audit row."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

import psycopg
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from gateway_control.audit import audited, write
from gateway_control.problems import Problem, read_json
from gateway_control.rbac import SetAccess, set_access
from gateway_control.secret_keys import FileKeyWrap, value_aad
from gateway_control.services import get_services
from gateway_control.store import secrets as store
from gateway_control.store.pool import utc_iso

SECRET_ID_PATTERN = r"^[a-z][a-z0-9-]{0,62}$"
SECRET_ID_RE = re.compile(SECRET_ID_PATTERN)
MAX_VALUE_BYTES = 1_048_576  # the same limit the node enforces per secret (SECRET_TOO_LARGE)
MIN_CLIENT_SECRET_BYTES = 16  # the digest of a value is stored and sent as a plain SHA-256 (the node's contract), so a short, guessable `client_secret` is refused until E2c decides how such a digest is protected
MEDIA_TYPES = ("application/x-pem-file", "application/octet-stream")

router = APIRouter(prefix="/api/v1")


class CreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=SECRET_ID_PATTERN)
    kind: Literal["tls_private_key", "tls_certificate", "ca_bundle", "client_secret"]
    media_type: Literal["application/x-pem-file", "application/octet-stream"] = "application/x-pem-file"
    value: str = Field(min_length=1, max_length=MAX_VALUE_BYTES)


class VersionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    media_type: Literal["application/x-pem-file", "application/octet-stream"] = "application/x-pem-file"
    value: str = Field(min_length=1, max_length=MAX_VALUE_BYTES)


def _key_wrap(request: Request) -> FileKeyWrap:
    key_wrap = get_services(request).key_wrap
    if key_wrap is None:
        raise Problem(503, "secrets_not_configured", "The control plane has no secrets section in its configuration.")
    return key_wrap


def encode_value(text: str) -> bytes:
    """The value as stored: UTF-8 bytes, at most `MAX_VALUE_BYTES` of them. The request field limit counts
    characters, so a value of multi-byte characters is refused here, before anything is sealed."""
    raw = text.encode()
    if len(raw) > MAX_VALUE_BYTES:
        raise Problem(422, "secret_too_large", "The value is larger than 1048576 bytes.")
    return raw


def check_form(kind: str, value: bytes) -> None:
    """The value has the form its kind promises. The error never repeats any part of it."""
    invalid = Problem(422, "secret_invalid", "The value is not valid for this kind of secret.")
    try:
        if kind == "tls_private_key":
            serialization.load_pem_private_key(value, password=None)
        elif kind in ("tls_certificate", "ca_bundle"):
            if not x509.load_pem_x509_certificates(value):
                raise invalid
        elif kind == "client_secret" and len(value) < MIN_CLIENT_SECRET_BYTES:
            raise invalid
    except Problem:
        raise
    except Exception:  # cryptography raises ValueError, TypeError and UnsupportedAlgorithm
        raise invalid from None


def _version_json(version: store.VersionRow, kind: str) -> dict[str, Any]:
    return {
        "version": version.version,
        "media_type": version.media_type,
        # a prefix of the digest of a client secret would help to confirm a guess: not shown for that kind
        "sha256_prefix": None if kind == "client_secret" else version.sha256.hex()[:8],
        "created_by": version.created_by,
        "created_at": utc_iso(version.created_at),
        "retired_at": utc_iso(version.retired_at) if version.retired_at else None,
        "revoked_at": utc_iso(version.revoked_at) if version.revoked_at else None,
    }


def secret_json(secret: store.SecretRow, versions: list[store.VersionRow], *, newest: int | None = None) -> dict[str, Any]:
    """`newest` keeps only the last versions (the listing); `versions_total` always counts all of them."""
    shown = versions if newest is None else versions[-newest:]
    return {
        "id": secret.secret_id,
        "kind": secret.kind,
        "created_by": secret.created_by,
        "created_at": utc_iso(secret.created_at),
        "versions_total": len(versions),
        "versions": [_version_json(v, secret.kind) for v in shown],
    }


def _version_number(raw: str) -> int:
    if not raw.isdigit() or not 0 < int(raw) < 2**31:
        raise Problem(404, "secret_not_found", "No such secret version.")
    return int(raw)


@router.get("/deployment-sets/{set_id}/secrets")
async def list_secrets(request: Request, access: SetAccess = Depends(set_access("admin"))) -> JSONResponse:
    _key_wrap(request)
    async with get_services(request).db.connection() as conn, conn.transaction():
        found = await store.all_secrets(conn, access.deployment_set.id)
    return JSONResponse({"secrets": [secret_json(s, v, newest=store.LISTED_VERSIONS) for s, v in found]})


@router.post("/deployment-sets/{set_id}/secrets")
async def create_secret(request: Request, access: SetAccess = Depends(set_access("admin", "secret.create"))) -> JSONResponse:
    services = get_services(request)
    entry = access.audit_entry(request, "secret.create")
    async with audited(services.db, entry):
        key_wrap = _key_wrap(request)
        body = await read_json(request, CreateBody)
        entry.details.update(secret_id=body.id, secret_kind=body.kind)
        value = encode_value(body.value)
        check_form(body.kind, value)
        set_id = access.deployment_set.id
        try:
            async with services.db.connection() as conn, conn.transaction():
                await store.lock_set_secrets(conn, set_id)
                if await store.count_secrets(conn, set_id) >= store.MAX_SECRETS_PER_SET:
                    raise Problem(409, "secret_limit", "The set already holds the most secrets it may.")
                secret = await store.create_secret(conn, set_id, body.id, body.kind, access.caller.subject)
                sealed = key_wrap.seal(value, aad=value_aad(set_id, body.id, 1, body.kind))
                version = await store.add_version(
                    conn, set_id, body.id, 1, body.media_type, hashlib.sha256(value).digest(), sealed, access.caller.subject
                )
                entry.details.update(secret_version=1)
                await write(conn, entry, "ok")
        except psycopg.errors.UniqueViolation:
            raise Problem(409, "secret_exists", "A secret with this id exists in the set.") from None
    return JSONResponse(secret_json(secret, [version]), status_code=201)


@router.post("/deployment-sets/{set_id}/secrets/{secret_id}/versions")
async def add_version(
    request: Request, secret_id: str, access: SetAccess = Depends(set_access("admin", "secret.version"))
) -> JSONResponse:
    services = get_services(request)
    entry = access.audit_entry(request, "secret.version")
    async with audited(services.db, entry):
        key_wrap = _key_wrap(request)
        body = await read_json(request, VersionBody)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            secret = await store.get_secret(conn, set_id, secret_id, lock=True) if SECRET_ID_RE.fullmatch(secret_id) else None
            if secret is None:
                raise Problem(404, "secret_not_found", "No such secret.")
            entry.details.update(secret_id=secret_id, secret_kind=secret.kind)
            value = encode_value(body.value)
            check_form(secret.kind, value)
            try:
                number = await store.next_version(conn, set_id, secret_id)
            except store.VersionLimit:
                raise Problem(409, "secret_limit", "The secret already has the most versions it may.") from None
            sealed = key_wrap.seal(value, aad=value_aad(set_id, secret_id, number, secret.kind))
            await store.add_version(conn, set_id, secret_id, number, body.media_type, hashlib.sha256(value).digest(), sealed, access.caller.subject)
            entry.details.update(secret_version=number)
            versions = await store.versions_of(conn, set_id, secret_id)
            await write(conn, entry, "ok")
    return JSONResponse(secret_json(secret, versions), status_code=201)


async def _mark(request: Request, secret_id: str, raw_version: str, access: SetAccess, action: str, *, revoke: bool) -> JSONResponse:
    services = get_services(request)
    entry = access.audit_entry(request, action)
    async with audited(services.db, entry):
        _key_wrap(request)
        number = _version_number(raw_version)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            secret = await store.get_secret(conn, set_id, secret_id, lock=True) if SECRET_ID_RE.fullmatch(secret_id) else None
            if secret is None or await store.mark(conn, set_id, secret_id, number, revoke=revoke, actor=access.caller.subject) is None:
                raise Problem(404, "secret_not_found", "No such secret version.")
            entry.details.update(secret_id=secret_id, secret_version=number, secret_kind=secret.kind)
            versions = await store.versions_of(conn, set_id, secret_id)
            await write(conn, entry, "ok")
    return JSONResponse(secret_json(secret, versions))


@router.post("/deployment-sets/{set_id}/secrets/{secret_id}/versions/{version}/retire")
async def retire(request: Request, secret_id: str, version: str, access: SetAccess = Depends(set_access("admin", "secret.retire"))) -> JSONResponse:
    return await _mark(request, secret_id, version, access, "secret.retire", revoke=False)


@router.post("/deployment-sets/{set_id}/secrets/{secret_id}/versions/{version}/revoke")
async def revoke(request: Request, secret_id: str, version: str, access: SetAccess = Depends(set_access("admin", "secret.revoke"))) -> JSONResponse:
    return await _mark(request, secret_id, version, access, "secret.revoke", revoke=True)


@router.delete("/deployment-sets/{set_id}/secrets/{secret_id}")
async def delete_secret(request: Request, secret_id: str, access: SetAccess = Depends(set_access("admin", "secret.delete"))) -> Response:
    services = get_services(request)
    entry = access.audit_entry(request, "secret.delete")
    async with audited(services.db, entry):
        _key_wrap(request)
        set_id = access.deployment_set.id
        async with services.db.connection() as conn, conn.transaction():
            secret = await store.get_secret(conn, set_id, secret_id, lock=True) if SECRET_ID_RE.fullmatch(secret_id) else None
            if secret is None:
                raise Problem(404, "secret_not_found", "No such secret.")
            entry.details.update(secret_id=secret_id, secret_kind=secret.kind)
            if await store.is_pinned(conn, set_id, secret_id):
                raise Problem(409, "secret_in_use", "A published revision pins this secret; revoke its versions instead.")
            await store.delete_secret(conn, set_id, secret_id)
            await write(conn, entry, "ok")
    return Response(status_code=204)
```

`audit.py`: add `"secret_id", "secret_version", "secret_kind"` to `DETAIL_KEYS` (comment `# E2a`). `logs.py`: add `"secret_id"` and `"secret_version"` to `FIELDS` (ids and versions only; used by Task 15's hold-back event). `app.py`: `from gateway_control import ..., secret_api, ...` and `app.include_router(secret_api.router)` after `rollouts.router`.

- [ ] **Step 5: Run**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_api.py python/control-plane/tests/test_audit.py python/control-plane/tests/test_logs.py
```

Expected: PASS. If `test_audit.py` or `test_logs.py` assert the exact `DETAIL_KEYS` or `FIELDS`, extend those expectations by the new names.

- [ ] **Step 6: Commit**

```
git add python/control-plane
git commit -m "feat(control-plane): add write-only secret endpoints with audit and no value echo"
```

---
### Task 14: A revision pins the secret versions it uses

**Files:**
- Create: `python/control-plane/src/gateway_control/secret_digest.py`
- Modify: `python/control-plane/src/gateway_control/store/secrets.py`, `publish.py`, `audit.py` (action only, keys exist)
- Create: `python/control-plane/tests/test_secret_pins.py`
- Modify: `python/control-plane/tests/test_secret_api.py` (reuse), `python/control-plane/tests/test_publication.py` only if it calls `unchanged` (it does not today)

**Interfaces:**
- Consumes: `secret_refs.references` (Task 8), `store.secrets.pin_candidates` (Task 13), the vector `contracts/config/test-vectors/secrets-sha256-v1.json` (Task 6).
- Produces:
  - `secret_digest.secrets_sha256(lines: Iterable[tuple[str, str, bytes]]) -> bytes`: SHA-256 of the sorted lines `"<id> <version> <sha256 hex>\n"`, and `b""` for no lines (the same definition as the node's `secrets_digest`)
  - `store.secrets.Pin(secret_id, version, sha256)`, `insert_pins`, `pins_of(conn, set_id, generation)`
  - `publish` pins, in the publish transaction, for every id the draft references, the highest version that is neither retired nor revoked, writes `revision_secrets` and one audit row `secret.pin` per pin, and refuses with 422 `secret_unavailable` (spec 9.6: the publish preflight; errors `[{code, pointer, message}]`, `code` being `SECRET_REVOKED` when the id has a revoked version and no usable one, `SECRET_MISSING` otherwise: no such id, or only retired versions) when an id has no usable version, and with 422 `secrets_too_large` when the pins would be more than 64 secrets or 3 MiB of values (the node's own limits, Task 5)
  - the referenced secret rows are locked `FOR SHARE`, in id order, before the pins are chosen: a revoke, retire, new version or delete (they lock the same row `FOR UPDATE`, Task 13) either finishes before the publish reads or waits until it ends, so a version revoked while a publish is running is never pinned by it
  - `unchanged(latest, sha, policy, pins, latest_pins)` also compares the pin digests, so a publish whose only change is a new secret version is a new generation with the same content hash
  - `rollback` re-pins the source revision's versions (taking the same shared locks first) and refuses with 422 `secret_unavailable`, errors `SECRET_REVOKED` at `/secrets/<id>` (the same code and body as a publish, spec 9.6), when one is revoked

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_secret_pins.py`:

```python
"""A revision pins the secret versions it uses (E2 spec 9.3): publish, a secret-only change, rollback."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import create_set, example_document, publish, put_draft, rows, validate
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.secret_digest import secrets_sha256
from gateway_control.settings import Settings
from gateway_control.store import secrets as secrets_store

VECTOR = Path(__file__).resolve().parents[3] / "contracts/config/test-vectors/secrets-sha256-v1.json"


def test_the_digest_matches_the_shared_vector() -> None:
    for case in json.loads(VECTOR.read_text())["cases"]:
        lines = [
            (s["id"], s["version"], hashlib.sha256(s["value"].encode()).digest()) for s in case["secrets"]
        ]
        assert secrets_sha256(lines).hex() == case["secrets_sha256"], case["name"]
    assert secrets_sha256([]) == b""


@pytest.fixture
def api(make_client: Callable[..., TestClient], make_settings: Callable[..., Settings], secrets_section: dict[str, Any]) -> TestClient:
    return make_client(settings=make_settings(secrets=secrets_section))


@pytest.fixture
def roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "editor": token_for("ed", "gc-editors"),
        "publisher": token_for("pub", "gc-publishers"),
    }


def refs_document(name: str = "refs") -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = name
    document["spec"]["listeners"][0]["protocol"] = "HTTPS"
    document["spec"]["listeners"][0]["tls"] = {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}
    return document


def add_secrets(api: TestClient, roles: dict[str, dict[str, str]], set_id: str, ca: TestCa) -> None:
    issued = ca.issue("pins-test", ["api.localhost"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    for secret_id, kind, path in (("edge-cert", "tls_certificate", issued.cert_file), ("edge-key", "tls_private_key", issued.key_file)):
        response = api.post(base, json={"id": secret_id, "kind": kind, "media_type": "application/x-pem-file", "value": path.read_text()}, headers=roles["admin"])
        assert response.status_code == 201, response.text


def publish_draft(api: TestClient, roles: dict[str, dict[str, str]], set_id: str, document: dict[str, Any], version: int, generation: int) -> Any:
    put = put_draft(api, roles["editor"], set_id, document, version)
    assert put.status_code == 200, put.text
    assert validate(api, roles["editor"], set_id).json()["valid"] is True
    return publish(api, roles["publisher"], set_id, generation, put.json()["version"])


def test_publish_without_the_secrets_is_refused_with_the_pointer(api: TestClient, roles: dict[str, dict[str, str]]) -> None:
    set_id = create_set(api, roles["admin"])
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 422 and response.json()["code"] == "secret_unavailable"
    errors = response.json()["errors"]
    assert {(e["code"], e["pointer"]) for e in errors} == {
        ("SECRET_MISSING", "/spec/listeners/0/tls/certificate_ref"),
        ("SECRET_MISSING", "/spec/listeners/0/tls/private_key_ref"),
    }


def test_publish_pins_the_latest_usable_versions(api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 201, response.text
    pins = rows(database, "SELECT secret_id, version FROM revision_secrets WHERE set_id = %s AND generation = 1 ORDER BY secret_id", (set_id,))
    assert pins == [("edge-cert", 1), ("edge-key", 1)]
    audited = rows(database, "SELECT details FROM audit_log WHERE action = 'secret.pin' ORDER BY id")
    assert [(d[0]["secret_id"], d[0]["secret_version"], d[0]["generation"]) for d in audited] == [("edge-cert", 1, 1), ("edge-key", 1, 1)]


def test_a_document_without_references_pins_nothing(api: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(api, roles["admin"])
    assert publish_draft(api, roles, set_id, example_document(), 0, 0).status_code == 201
    assert rows(database, "SELECT count(*) FROM revision_secrets") == [(0,)]


def test_a_new_secret_version_alone_makes_a_new_generation_with_the_same_content(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    first = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert first.status_code == 201
    again = publish(api, roles["publisher"], set_id, 1, 1)
    assert again.status_code == 409 and again.json()["code"] == "no_changes"
    issued = test_ca.issue("pins-test-2", ["api.localhost"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    for secret_id, path in (("edge-cert", issued.cert_file), ("edge-key", issued.key_file)):
        added = api.post(f"{base}/{secret_id}/versions", json={"media_type": "application/x-pem-file", "value": path.read_text()}, headers=roles["admin"])
        assert added.status_code == 201
    second = publish(api, roles["publisher"], set_id, 1, 1)
    assert second.status_code == 201, second.text
    assert second.json()["generation"] == 2 and second.json()["content_sha256"] == first.json()["content_sha256"]
    pins = rows(database, "SELECT secret_id, version FROM revision_secrets WHERE generation = 2 ORDER BY secret_id")
    assert pins == [("edge-cert", 2), ("edge-key", 2)]
    # The same pins again is no change.
    assert publish(api, roles["publisher"], set_id, 2, 1).status_code == 409


def test_a_revoked_or_retired_only_secret_cannot_be_pinned_and_the_two_are_told_apart(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    assert api.post(f"{base}/edge-key/versions/1/revoke", headers=roles["admin"]).status_code == 200
    assert api.post(f"{base}/edge-cert/versions/1/retire", headers=roles["admin"]).status_code == 200
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 422 and response.json()["code"] == "secret_unavailable"
    assert {(e["code"], e["pointer"]) for e in response.json()["errors"]} == {
        ("SECRET_MISSING", "/spec/listeners/0/tls/certificate_ref"),  # only a retired version: nothing to publish
        ("SECRET_REVOKED", "/spec/listeners/0/tls/private_key_ref"),  # revoked: the operator must replace it
    }


def test_a_revoke_cannot_slip_in_between_choosing_the_pins_and_committing_them(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The publish transaction is open while `pin_candidates` has run. A second connection doing what the revoke
    endpoint does first (lock the secret row `FOR UPDATE`) must not get the lock until the publish ends."""
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    real = secrets_store.pin_candidates
    seen: dict[str, bool] = {}

    async def spying(conn: Any, the_set: Any, ids: list[str]) -> Any:
        found = await real(conn, the_set, ids)
        with psycopg.connect(database) as other:
            other.execute("SET lock_timeout = '300ms'")
            try:
                other.execute("SELECT 1 FROM secrets WHERE set_id = %s AND secret_id = 'edge-key' FOR UPDATE", (the_set,))
                seen["blocked"] = False
            except psycopg.errors.LockNotAvailable:
                seen["blocked"] = True
        return found

    monkeypatch.setattr(secrets_store, "pin_candidates", spying)
    response = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert response.status_code == 201, response.text
    assert seen == {"blocked": True}
    # Once the publish has committed, the revoke goes through and the next publish refuses it.
    base = f"/api/v1/deployment-sets/{set_id}/secrets/edge-key/versions/1"
    assert api.post(f"{base}/revoke", headers=roles["admin"]).status_code == 200


def test_pins_beyond_what_one_snapshot_can_carry_are_refused(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_SECRETS", 1)
    count = publish_draft(api, roles, set_id, refs_document(), 0, 0)
    assert count.status_code == 422 and count.json()["code"] == "secrets_too_large"
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_SECRETS", 64)
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_BYTES", 100)
    size = publish(api, roles["publisher"], set_id, 0, 1)
    assert size.status_code == 422 and size.json()["code"] == "secrets_too_large"
    monkeypatch.setattr(secrets_store, "MAX_BUNDLE_BYTES", 3_145_728)
    assert publish(api, roles["publisher"], set_id, 0, 1).status_code == 201


def test_rollback_repins_the_old_versions_and_refuses_a_revoked_one(
    api: TestClient, roles: dict[str, dict[str, str]], test_ca: TestCa, database: str
) -> None:
    set_id = create_set(api, roles["admin"])
    add_secrets(api, roles, set_id, test_ca)
    assert publish_draft(api, roles, set_id, refs_document("one"), 0, 0).status_code == 201
    issued = test_ca.issue("pins-test-3", ["api.localhost"])
    base = f"/api/v1/deployment-sets/{set_id}/secrets"
    for secret_id, path in (("edge-cert", issued.cert_file), ("edge-key", issued.key_file)):
        api.post(f"{base}/{secret_id}/versions", json={"media_type": "application/x-pem-file", "value": path.read_text()}, headers=roles["admin"])
    assert publish_draft(api, roles, set_id, refs_document("two"), 1, 1).status_code == 201
    rolled = api.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**roles["admin"], "If-Match": '"2"'})
    assert rolled.status_code == 201, rolled.text
    pins = rows(database, "SELECT secret_id, version FROM revision_secrets WHERE generation = 3 ORDER BY secret_id")
    assert pins == [("edge-cert", 1), ("edge-key", 1)]
    api.post(f"{base}/edge-key/versions/1/revoke", headers=roles["admin"])
    refused = api.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**roles["admin"], "If-Match": '"3"'})
    assert refused.status_code == 422
    # The revoked-pin check runs before the "same content and pins" check, so it is not hidden by it.
    assert refused.json()["code"] == "secret_unavailable"
    assert [(e["code"], e["pointer"]) for e in refused.json()["errors"]] == [("SECRET_REVOKED", "/secrets/edge-key")]
```

- [ ] **Step 2: Run, expect failure**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_pins.py 2>&1 | tail -5
```

Expected: import error for `secret_digest`.

- [ ] **Step 3: Implement**

`python/control-plane/src/gateway_control/secret_digest.py`:

```python
"""The digest that binds a secret bundle to a snapshot (E2 spec 9.3). The node recomputes it from the bundle
it received (`envelope::secrets_digest`); both must give the shared vector
`contracts/config/test-vectors/secrets-sha256-v1.json`."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable


def secrets_sha256(lines: Iterable[tuple[str, str, bytes]]) -> bytes:
    """SHA-256 over the lines `"<secret_id> <version> <sha256 hex>\\n"` sorted by id; `b""` for no lines
    (a snapshot without secrets carries an empty field)."""
    ordered = sorted(lines, key=lambda line: line[0])
    if not ordered:
        return b""
    text = "".join(f"{secret_id} {version} {sha.hex()}\n" for secret_id, version, sha in ordered)
    return hashlib.sha256(text.encode()).digest()
```

Add to `store/secrets.py`:

```python
@dataclass(frozen=True)
class Pin:
    secret_id: str
    version: int
    sha256: bytes


def pin_digest(pins: list[Pin]) -> bytes:
    from gateway_control.secret_digest import secrets_sha256

    return secrets_sha256([(p.secret_id, str(p.version), p.sha256) for p in pins])


async def insert_pins(conn: Connection, set_id: UUID, generation: int, pins: list[Pin]) -> None:
    for pin in pins:
        await conn.execute(
            "INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256) VALUES (%s, %s, %s, %s, %s)",
            (set_id, generation, pin.secret_id, pin.version, pin.sha256),
        )


async def pins_of(conn: Connection, set_id: UUID, generation: int) -> list[Pin]:
    cursor = await conn.execute(
        "SELECT secret_id, version, sha256 FROM revision_secrets WHERE set_id = %s AND generation = %s ORDER BY secret_id",
        (set_id, generation),
    )
    return [Pin(r["secret_id"], int(r["version"]), bytes(r["sha256"])) for r in await cursor.fetchall()]


MAX_BUNDLE_SECRETS = 64  # the node's MAX_SECRETS (Task 5)
MAX_BUNDLE_BYTES = 3_145_728  # the node's MAX_SECRET_TOTAL_BYTES (Task 5)


async def lock_referenced(conn: Connection, set_id: UUID, ids: list[str]) -> None:
    """A shared lock on each referenced secret row, in id order (the order makes two publishes that share
    secrets wait for each other instead of deadlocking). The endpoints that change a secret lock the same
    row `FOR UPDATE`, so one of two concurrent changes waits for the other. Statements of a transaction at the
    default READ COMMITTED level see what was committed before the lock was granted, which is what the
    `pin_candidates` read that follows needs."""
    if ids:
        await conn.execute(
            "SELECT secret_id FROM secrets WHERE set_id = %s AND secret_id = ANY(%s) ORDER BY secret_id FOR SHARE",
            (set_id, ids),
        )


async def revoked_ids(conn: Connection, set_id: UUID, ids: list[str]) -> set[str]:
    """Which of `ids` have a revoked version."""
    if not ids:
        return set()
    cursor = await conn.execute(
        "SELECT DISTINCT secret_id FROM secret_versions WHERE set_id = %s AND secret_id = ANY(%s) AND revoked_at IS NOT NULL",
        (set_id, ids),
    )
    return {row["secret_id"] for row in await cursor.fetchall()}


async def value_bytes(conn: Connection, set_id: UUID, pins: list[Pin]) -> int:
    """The total size of the values `pins` name, from the stored ciphertext (a GCM tag is 16 bytes)."""
    if not pins:
        return 0
    cursor = await conn.execute(
        """SELECT coalesce(sum(octet_length(v.ciphertext) - 16), 0) AS total
           FROM secret_versions v
           JOIN unnest(%s::text[], %s::int[]) AS p(secret_id, version) ON v.secret_id = p.secret_id AND v.version = p.version
           WHERE v.set_id = %s""",
        ([p.secret_id for p in pins], [p.version for p in pins], set_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row["total"])


async def revoked_among(conn: Connection, set_id: UUID, pins: list[Pin]) -> list[Pin]:
    """The pins whose version is revoked now."""
    revoked = []
    for pin in pins:
        cursor = await conn.execute(
            "SELECT revoked_at FROM secret_versions WHERE set_id = %s AND secret_id = %s AND version = %s",
            (set_id, pin.secret_id, pin.version),
        )
        row = await cursor.fetchone()
        if row is not None and row["revoked_at"] is not None:
            revoked.append(pin)
    return revoked
```

`publish.py`:

1. Imports: `from gateway_control.secret_refs import references`, `from gateway_control.store import secrets as secrets_store`.
2. `unchanged`:

```python
def unchanged(
    latest: revisions_store.Revision | None,
    sha: bytes,
    policy: policies_store.SetPolicy,
    pins: bytes = b"",
    latest_pins: bytes = b"",
) -> bool:
    """True when a new revision would repeat the newest one: the same content, the same staleness limit
    AND the same secret pins. The limit and the pins are stored with the revision outside
    `content_sha256`, so a policy change alone, or a secret-only change, is a change a publish or
    rollback may apply (C3 §7.2, E2 spec 9.3)."""
    return (
        latest is not None
        and latest.content_sha256 == sha
        and latest.max_stale_seconds == policy.max_stale_seconds
        and latest_pins == pins
    )
```

3. A helper:

```python
async def resolve_pins(conn: Connection, set_id: UUID, document: bytes) -> list[secrets_store.Pin]:
    """The versions a draft pins. 422 `secret_unavailable` (one error per reference, with its pointer) when an
    id has no version that is neither retired nor revoked: `SECRET_REVOKED` when it has a revoked version,
    `SECRET_MISSING` when it does not exist or only has retired ones. 422 `secrets_too_large` when the pins
    would not fit one snapshot (the node would refuse it with SECRETS_TOO_LARGE)."""
    refs = references(json.loads(document))
    ids = sorted({secret_id for secret_id, _ in refs})
    await secrets_store.lock_referenced(conn, set_id, ids)  # before the read: a concurrent revoke waits or is seen
    candidates = await secrets_store.pin_candidates(conn, set_id, ids)
    missing = [(secret_id, pointer) for secret_id, pointer in refs if secret_id not in candidates]
    if missing:
        revoked = await secrets_store.revoked_ids(conn, set_id, sorted({secret_id for secret_id, _ in missing}))
        raise Problem(
            422, "secret_unavailable", "A referenced secret has no usable version.",
            errors=[
                {
                    "code": "SECRET_REVOKED" if secret_id in revoked else "SECRET_MISSING",
                    "pointer": pointer,
                    "message": (
                        "every version of the secret that is not retired has been revoked; add a new version"
                        if secret_id in revoked
                        else "the secret does not exist or has no version that can be published"
                    ),
                }
                for secret_id, pointer in missing
            ],
        )
    pins = [secrets_store.Pin(c.secret_id, c.version, c.sha256) for c in (candidates[i] for i in sorted(candidates))]
    if len(pins) > secrets_store.MAX_BUNDLE_SECRETS or await secrets_store.value_bytes(conn, set_id, pins) > secrets_store.MAX_BUNDLE_BYTES:
        raise Problem(422, "secrets_too_large", "The secrets this document references are more than one snapshot can carry.")
    return pins
```

4. In `publish`, after `latest = ...` and before `if unchanged(...)`:

```python
            pins = await resolve_pins(conn, set_id, draft.document)
            latest_pins = await secrets_store.pins_of(conn, set_id, latest.generation) if latest is not None else []
            if unchanged(latest, bytes.fromhex(sha), policy, secrets_store.pin_digest(pins), secrets_store.pin_digest(latest_pins)):
                raise Problem(409, "no_changes", "The draft equals the current revision.")
```

(replacing the existing `if unchanged(...)`), and after `revisions_store.insert(...)`:

```python
            await secrets_store.insert_pins(conn, set_id, revision.generation, pins)
            for pin in pins:
                await write(conn, replace(entry, action="secret.pin", details={"secret_id": pin.secret_id, "secret_version": pin.version, "generation": revision.generation}), "ok")
```

5. In `rollback`, before the existing `if unchanged(latest, sha, policy):` (inside the locked transaction):

```python
            pins = await secrets_store.pins_of(conn, set_id, source.generation)
            await secrets_store.lock_referenced(conn, set_id, sorted({p.secret_id for p in pins}))
            revoked = await secrets_store.revoked_among(conn, set_id, pins)
            if revoked:
                raise Problem(422, "secret_unavailable", "A secret version this revision pins has been revoked.",
                              errors=[{"code": "SECRET_REVOKED", "pointer": f"/secrets/{p.secret_id}", "message": "revoked"} for p in revoked])
            latest_pins = await secrets_store.pins_of(conn, set_id, latest.generation) if latest is not None else []
            if unchanged(latest, sha, policy, secrets_store.pin_digest(pins), secrets_store.pin_digest(latest_pins)):
                raise Problem(409, "no_changes", "The revision's content equals the current revision.")
```

replacing the old `unchanged` call, and after `revisions_store.insert(...)` in rollback:

```python
            await secrets_store.insert_pins(conn, set_id, revision.generation, pins)
            for pin in pins:
                await write(conn, replace(entry, action="secret.pin", details={"secret_id": pin.secret_id, "secret_version": pin.version, "generation": revision.generation}), "ok")
```

so a rollback leaves the same `secret.pin` audit rows a publish does (add to `test_rollback_repins_the_old_versions_and_refuses_a_revoked_one`: `rows(database, "SELECT count(*) FROM audit_log WHERE action = 'secret.pin'")` is 6 after the three publishes and rollback of two pins each).


- [ ] **Step 4: Run**

```
cargo build --release --locked -p gatewayd
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_pins.py python/control-plane/tests/test_publication.py python/control-plane/tests/test_rollback.py
```

The control-plane tests validate documents with the real `gatewayd` binary (`gatewayd_bin` in `tests/conftest.py`: `target/release/gatewayd` or `$ZAAF_GATEWAYD`), and since Task 7 that binary must understand `certificate_ref`; build it first. Expected: PASS (existing publication and rollback tests have no references, so their pins are empty and `unchanged` behaves as before).

- [ ] **Step 5: Commit**

```
git add python/control-plane
git commit -m "feat(control-plane): pin secret versions per revision and treat a secret-only change as a new revision"
```

---
### Task 15: The distributor sends the pinned values, holds a node back from a revoked version, and the TLS floor

**Files:**
- Create: `python/control-plane/src/gateway_control/distributor/secret_provider.py`
- Modify: `python/control-plane/src/gateway_control/store/secrets.py` (`SealedPin`, `sealed_pins`), `store/node_status.py` (`held_reason`), `distributor/plan_cache.py`, `distributor/outbox_consumer.py`, `distributor/server.py`, `distributor/identity.py` (`PeerIdentity.tls_version`), `distributor/status.py`, `distributor/rollout_monitor.py`, `rollouts.py`, `nodes.py`
- Modify: `python/control-plane/tests/conftest.py` (`seed_secret`, `publish_document(pins=...)`, `restore_losing`), `tests/test_rollout_monitor.py`, `tests/test_rollouts.py`, `tests/test_e2a_assumptions.py` (only if spike S3 recorded case 1)
- Create: `python/control-plane/tests/test_secret_provider.py`

**Interfaces:**
- Consumes: `store.secrets.Pin`, `pins_of`, `revoked_among`, `pin_digest` (Task 14); `secret_keys.FileKeyWrap`, `value_aad`, `KeyWrapError`, `Sealed` (Task 12); `settings.load_keks`, `Settings.secrets` (Task 12); `capabilities.required_capabilities` already adds `secret_bundle` for a document with references (Task 8); `pb.Snapshot.secrets_sha256` and `pb.SecretMaterial` (Task 4); the column `node_status.held_reason` (Task 12).
- Produces:
  - `SecretProvider`, the seam for a source of secrets (the managed source here, the Kubernetes source in K1): `attach(conn, plan) -> SetPlan` (puts the pins of the plan's snapshots on them), `open_value(set_id, pin) -> bytes`, `revoked(conn, snapshot) -> list[Pin]`
  - `ManagedSecrets(key_wrap)`: the PostgreSQL provider. The plan cache holds only ciphertext and digests; a value is decrypted when the message is built and is not stored anywhere by the distributor
  - `SetSnapshot.pins: tuple[SealedPin, ...]`, `SetSnapshot.secrets_sha256` (empty without pins), `SetSnapshot.message(open_value=None)` filling `secrets` and `secrets_sha256`
  - `Distributor.secrets: SecretProvider | None` (set when the `secrets` section exists)
  - a snapshot that pins a revoked version is **not sent**; `node_status.held_reason = 'secret_revoked'`; `GET .../nodes` shows `held_reason`; a log line per revoked pin with `secret_id` and `secret_version`
  - a snapshot that needs the bundle (`secret_bundle` among its required capabilities) on a distributor that has no `secrets` section is **not sent** either: `held_reason = 'secret_provider_missing'`, log line `snapshot_held` with `reason` (without this the node would be sent a document with references and an empty bundle, and NACK it with `SECRET_MISSING`)
  - a snapshot that carries secret pins is **not sent** on a stream whose negotiated TLS version is not `TLSv1.3`, or is unknown (decision D-D on the distributor side): `PeerIdentity.tls_version` is read from the auth context key `ssl_tls_version` (spike S3 asserts it exists), `held_reason = 'tls_version'`, log line `snapshot_held` with `reason`; revisions without pins are still sent on such a stream
  - the rollout monitor does not promote, and a forced promote answers 409 `secret_revoked`, while the target pins a revoked version
- A snapshot whose value does not decrypt, or whose decrypted digest differs from its pin, is not sent either: logged `secret_open_failed` with the id and version, and `held_reason = 'secret_unavailable'` (a deployment fault, a wrong or missing key, not a revoked secret; the node list shows it, so the operator does not have to find the log line).

- [ ] **Step 1: Test helpers**

In `python/control-plane/tests/conftest.py`, add after `publish_document`'s imports section (top of file, with the other imports: `import hashlib`, `from uuid import UUID` if missing) and change `publish_document`:

```python
KEK_TEST = bytes(range(32))  # the key the `kek_file` fixture writes


def seed_secret(
    dsn: str, set_id: str, secret_id: str, value: bytes, *, kind: str = "tls_private_key", version: int = 1, kek: bytes = KEK_TEST
) -> bytes:
    """A stored secret version sealed the way the secret endpoints seal it, under `kek` (the test
    key by default). Returns the value's SHA-256."""
    from gateway_control.secret_keys import FileKeyWrap, value_aad

    sealed = FileKeyWrap({"kek-test": kek}, "kek-test").seal(value, aad=value_aad(UUID(set_id), secret_id, version, kind))
    digest = hashlib.sha256(value).digest()
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO secrets (set_id, secret_id, kind, created_by) VALUES (%s, %s, %s, 'test') ON CONFLICT DO NOTHING",
            (set_id, secret_id, kind),
        )
        conn.execute(
            """INSERT INTO secret_versions (set_id, secret_id, version, media_type, sha256, ciphertext, nonce, wrapped_key,
                                            wrap_nonce, kek_id, created_by)
               VALUES (%s, %s, %s, 'application/x-pem-file', %s, %s, %s, %s, %s, %s, 'test')""",
            (set_id, secret_id, version, digest, sealed.ciphertext, sealed.nonce, sealed.wrapped_key, sealed.wrap_nonce, sealed.kek_id),
        )
    return digest
```

`publish_document` gains a keyword `pins: tuple[tuple[str, int], ...] = ()` (after `soak_seconds`) and, right after the `INSERT INTO revisions` statement and before `add_rollout`:

```python
        for secret_id, version in pins:
            conn.execute(
                """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
                   SELECT set_id, %s, secret_id, version, sha256 FROM secret_versions
                   WHERE set_id = %s AND secret_id = %s AND version = %s""",
                (generation, set_id, secret_id, version),
            )
```

Its docstring gains: "`pins` are `(secret id, version)` of stored versions the revision pins."

`restore_losing` (the helper that deletes a set's revisions from a generation on) must also delete the pins of those revisions, or the foreign key from `revision_secrets` to `revisions` makes it fail for any revision that has pins. In its `switched` tuple add `("revision_secrets", "revision_secrets_append_only")` (the append-only trigger of migration 0004), and before the `DELETE FROM revisions ...` statement add

```python
        conn.execute("DELETE FROM revision_secrets WHERE set_id = %s AND generation >= %s", (set_id, from_generation))
```

(the `secret_versions` rows stay: a restore of an earlier backup would hold them too, and they are what a re-published revision pins again). No existing test pins a secret and restores, so nothing changes for them; a later test that does both relies on this.

- [ ] **Step 2: Write the failing tests**

Create `python/control-plane/tests/test_secret_provider.py`:

```python
"""Secrets in the snapshot the distributor sends (E2 spec 9.3, 9.6): the pinned values, the bundle
digest, and the hold-back of a node from a revoked version."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pytest
from conftest import RunningDistributor, example_document, execute, insert_set, publish_document, register_node, rows, seed_secret
from fake_node import FakeNode, apply_result
from fastapi.testclient import TestClient
from pki import TestCa

from gateway_control.distributor import server as server_module
from gateway_control.distributor.identity import REQUIRED_TLS_VERSION, peer_identity
from gateway_control.secret_digest import secrets_sha256

Start = Callable[..., RunningDistributor]
Connect = Callable[..., FakeNode]
PINS = (("edge-cert", 1), ("edge-key", 1))


def refs(n: int = 1) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"refs-{n}"
    document["spec"]["listeners"][0]["protocol"] = "HTTPS"
    document["spec"]["listeners"][0]["tls"] = {"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}
    return document


def plain(n: int = 1) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"plain-{n}"
    return document


def eventually(check: Callable[[], bool], seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "the condition did not become true"
        time.sleep(0.05)


@pytest.fixture
def payments(database: str) -> str:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-1", set_id)
    return set_id


@pytest.fixture
def start(start_distributor: Callable[..., RunningDistributor], make_settings: Callable[..., Any], distributor_section: dict[str, Any], secrets_section: dict[str, Any]) -> Start:
    """A distributor that has the `secrets` section, so it can open stored values."""
    return lambda **options: start_distributor(settings=make_settings(distributor=distributor_section, secrets=secrets_section), **options)


def held(database: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT held_reason FROM node_status WHERE node_id = 'edge-1'")


def test_a_snapshot_carries_the_pinned_values_and_their_digest(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    cert = seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    key = seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    snapshot = node.snapshot()
    got = {s.secret_id: (s.version, s.media_type, bytes(s.value), bytes(s.sha256)) for s in snapshot.secrets}
    assert got == {
        "edge-cert": ("1", "application/x-pem-file", b"fake-cert-pem", cert),
        "edge-key": ("1", "application/x-pem-file", b"fake-key-pem", key),
    }
    assert bytes(snapshot.secrets_sha256) == secrets_sha256([("edge-cert", "1", cert), ("edge-key", "1", key)])
    assert "secret_bundle" in snapshot.required_capabilities


def test_a_snapshot_without_references_carries_no_secrets_and_an_empty_digest(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-key", b"fake-key-pem")  # stored, but this revision does not pin it
    publish_document(database, payments, plain())
    snapshot = connect_node(start()).snapshot()
    assert (len(snapshot.secrets), bytes(snapshot.secrets_sha256)) == (0, b"")


def test_a_retired_version_that_a_revision_pins_is_still_sent(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    execute(database, "UPDATE secret_versions SET retired_at = now() WHERE set_id = %s", (payments,))
    assert len(connect_node(start()).snapshot().secrets) == 2


def test_a_revoked_version_is_not_sent_until_a_newer_revision_replaces_it(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(1), pins=PINS)
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s AND secret_id = 'edge-key'", (payments,))
    node = connect_node(start())
    node.no_snapshot(2.0)
    assert rows(database, "SELECT held_reason, last_sent_generation FROM node_status WHERE node_id = 'edge-1'") == [("secret_revoked", None)]
    seed_secret(database, payments, "edge-key", b"fake-key-two", version=2)
    publish_document(database, payments, refs(2), pins=(("edge-cert", 1), ("edge-key", 2)))
    snapshot = node.snapshot()
    assert snapshot.revision.generation == 2
    assert {s.secret_id: bytes(s.value) for s in snapshot.secrets}["edge-key"] == b"fake-key-two"
    eventually(lambda: held(database) == [(None,)])


def test_a_connection_starts_with_no_hold(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    execute(database, "INSERT INTO node_status (node_id, held_reason) VALUES ('edge-1', 'secret_revoked')")
    publish_document(database, payments, plain())
    connect_node(start()).snapshot()
    eventually(lambda: held(database) == [(None,)])


def test_a_value_the_distributor_cannot_open_is_not_sent(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate", kek=b"\x09" * 32)
    seed_secret(database, payments, "edge-key", b"fake-key-pem", kek=b"\x09" * 32)
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    node.no_snapshot(2.0)
    assert held(database) == [("secret_unavailable",)], "a key fault is told apart from a revocation"


def test_a_distributor_without_a_secrets_section_does_not_send_a_document_that_needs_the_bundle(
    start_distributor: Callable[..., RunningDistributor], connect_node: Connect, database: str, payments: str
) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start_distributor())  # no `secrets` section in its settings
    node.no_snapshot(2.0)
    assert held(database) == [("secret_provider_missing",)]
    publish_document(database, payments, plain(2))
    assert connect_node(start_distributor()).snapshot().revision.generation == 2, "a document without references is still offered"


def test_the_peer_identity_reads_the_negotiated_tls_version(test_ca: TestCa) -> None:
    """Decision D-D, the reader: a stubbed auth context (the key spike S3 asserts on a real stream)."""
    pem = test_ca.issue_client("tls-node", ["zaaf://node/tls-node"]).cert_file.read_bytes()
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3"]}).tls_version == REQUIRED_TLS_VERSION
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.2"]}).tls_version == "TLSv1.2"
    assert peer_identity({"x509_pem_cert": [pem]}).tls_version is None, "absent: unknown, which the distributor treats as not 1.3"
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"\xff"]}).tls_version is None
    assert peer_identity({"x509_pem_cert": [pem], "ssl_tls_version": [b"TLSv1.3", b"TLSv1.2"]}).tls_version is None


def test_a_stream_below_tls_13_is_not_sent_secrets(
    start: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision D-D on the distributor side. A raw TLS client cannot speak the gRPC stream, so the context
    is stubbed: the identity the stream gets says `TLSv1.2`, as it would for a client capped at 1.2."""
    from dataclasses import replace

    real = server_module.peer_identity
    monkeypatch.setattr(server_module, "peer_identity", lambda context: replace(real(context), tls_version="TLSv1.2"))
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    node.no_snapshot(2.0)
    assert held(database) == [("tls_version",)]
    publish_document(database, payments, plain(2))
    assert node.snapshot().revision.generation == 2, "a revision without secrets is still sent on that stream"
    eventually(lambda: held(database) == [(None,)])


def test_an_unknown_tls_version_is_treated_as_below_13(
    start: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    real = server_module.peer_identity
    monkeypatch.setattr(server_module, "peer_identity", lambda context: replace(real(context), tls_version=None))
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    connect_node(start()).no_snapshot(2.0)
    assert held(database) == [("tls_version",)]


def test_a_node_can_apply_what_it_was_sent(start: Start, connect_node: Connect, database: str, payments: str) -> None:
    seed_secret(database, payments, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    publish_document(database, payments, refs(), pins=PINS)
    node = connect_node(start())
    node.send(apply_result("edge-1", node.snapshot()))
    eventually(lambda: rows(database, "SELECT last_result, active_generation FROM node_status WHERE node_id = 'edge-1'") == [("ack", 1)])


def test_the_node_list_shows_why_a_node_is_held(make_client: Callable[..., TestClient], token_for: Callable[..., dict[str, str]], database: str, payments: str) -> None:
    execute(database, "INSERT INTO node_status (node_id, held_reason) VALUES ('edge-1', 'secret_revoked')")
    body = make_client().get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("root", "gc-admins")).json()
    assert [(item["node_id"], item["held_reason"]) for item in body["items"]] == [("edge-1", "secret_revoked")]
```

Append to `python/control-plane/tests/test_rollout_monitor.py` (below `logged`):

```python
def test_a_soak_does_not_promote_a_revision_whose_secret_was_revoked(
    harness: Harness, database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """E2 spec 9.6: the nodes of the cohort run the target, but a pinned version was revoked meanwhile:
    the rollout stays in canary until a person acts, and the log names the version."""
    set_id = insert_set(database, "pinned")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    seed_secret(database, set_id, "edge-key", b"fake-key-pem")
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",), pins=(("edge-key", 1),))
    status(database, "edge-a", active=2, result="ack")
    harness.at(0, set_id)  # the gate opens
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s", (set_id,))
    capsys.readouterr()
    harness.at(400, set_id)  # the soak (300 s) has elapsed
    assert rollout(database)[0] == "canary"
    events = logged(capsys, "rollout_promotion_held")
    assert [(e["secret_id"], e["secret_version"]) for e in events] == [("edge-key", 1)]
    harness.at(401, set_id)
    assert logged(capsys, "rollout_promotion_held") == [], "logged once per rollout, not once per tick"
```

and add `seed_secret` to the `from conftest import ...` line of that file.

Append to `python/control-plane/tests/test_rollouts.py`:

```python
def test_a_forced_promotion_of_a_revoked_pin_is_refused(
    client: TestClient, roles: dict[str, dict[str, str]], database: str, payments: str
) -> None:
    seed_secret(database, payments, "edge-key", b"fake-key-pem")
    execute(
        database,
        """INSERT INTO revision_secrets (set_id, generation, secret_id, version, sha256)
           SELECT set_id, 2, secret_id, version, sha256 FROM secret_versions WHERE set_id = %s""",
        (payments,),
    )
    execute(database, "UPDATE secret_versions SET revoked_at = now(), revoked_by = 'tester' WHERE set_id = %s", (payments,))
    [(rollout_id, version)] = rows(database, "SELECT id, version FROM rollouts WHERE set_id = %s AND state = 'canary'", (payments,))
    response = client.post(rollout_url(payments, str(rollout_id), "promote"), headers={**roles["admin"], "If-Match": f'"{version}"'})
    assert (response.status_code, response.json()["code"]) == (409, "secret_revoked")
    assert rows(database, "SELECT state FROM rollouts WHERE id = %s", (rollout_id,)) == [("canary",)]
```

with `seed_secret` added to that file's `from conftest import ...` line.

- [ ] **Step 3: Run, expect failure**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_provider.py python/control-plane/tests/test_rollout_monitor.py python/control-plane/tests/test_rollouts.py -x
```

Expected: the new tests fail (`SetSnapshot` has no `pins`, `node_status` rows have no `held_reason` in the API); nothing else changes.

- [ ] **Step 4: The store**

Append to `python/control-plane/src/gateway_control/store/secrets.py`:

```python
@dataclass(frozen=True)
class SealedPin:
    """A pinned version as the distributor needs it: the pin, the kind and media type, and the stored
    ciphertext. No plaintext."""

    pin: Pin
    kind: str
    media_type: str
    sealed: Sealed


async def sealed_pins(conn: Connection, set_id: UUID, generation: int) -> list[SealedPin]:
    cursor = await conn.execute(
        """SELECT p.secret_id, p.version, p.sha256, s.kind, v.media_type, v.ciphertext, v.nonce, v.wrapped_key,
                  v.wrap_nonce, v.kek_id
           FROM revision_secrets p
           JOIN secret_versions v ON v.set_id = p.set_id AND v.secret_id = p.secret_id AND v.version = p.version
           JOIN secrets s ON s.set_id = v.set_id AND s.secret_id = v.secret_id
           WHERE p.set_id = %s AND p.generation = %s ORDER BY p.secret_id""",
        (set_id, generation),
    )
    return [
        SealedPin(
            Pin(r["secret_id"], int(r["version"]), bytes(r["sha256"])),
            r["kind"],
            r["media_type"],
            Sealed(bytes(r["ciphertext"]), bytes(r["nonce"]), bytes(r["wrapped_key"]), bytes(r["wrap_nonce"]), r["kek_id"]),
        )
        for r in await cursor.fetchall()
    ]
```

`store/node_status.py`:

1. `accepted`: in the `DO UPDATE SET` list add `held_reason = NULL,` (after `compatibility = 'unknown', missing_capabilities = '{}'` add `, held_reason = NULL`).
2. `sent`: `SET last_sent_epoch = %s, last_sent_generation = %s, last_sent_at = now(), held_reason = NULL`.
3. New function after `compatibility`:

```python
async def held(conn: Connection, node_id: str, reason: str) -> None:
    """The distributor did not send the node's desired revision, and why (`secret_revoked`,
    `secret_provider_missing`, `secret_unavailable` or `tls_version`, the values the column allows)."""
    await conn.execute("UPDATE node_status SET held_reason = %s WHERE node_id = %s", (reason, node_id))
```

4. `NodeRow` gets `held_reason: str | None = None` as its last field; `_ROWS` selects `s.held_reason` (after `coalesce(s.last_errors, '[]') AS last_errors`, add `, s.held_reason`).

`nodes.py` `node_json`: add `"held_reason": row.held_reason,` after `"stale_after": stale_after(row),`.

`distributor/status.py`: add

```python
    async def held(self, session: Session, reason: str) -> None:
        async with self.db.connection() as conn, conn.transaction():
            await status_store.held(conn, session.node_id, reason)
```

- [ ] **Step 5: The snapshot and the provider**

`distributor/plan_cache.py`:

1. Imports: `from collections.abc import Callable`, `from dataclasses import dataclass, replace`, `from gateway_control.store.secrets import SealedPin, pin_digest`.
2. A new exception after `RevisionMissing`:

```python
class SecretOpenError(Exception):
    """A pinned value could not be opened or does not match its pin. Carries the id and the version, never a value or a key."""

    def __init__(self, secret_id: str, version: int) -> None:
        super().__init__("a pinned secret value could not be opened")
        self.secret_id = secret_id
        self.version = version
```

3. `SetSnapshot` gets a field after `max_stale_seconds`:

```python
    pins: tuple[SealedPin, ...] = ()
```

and a property and the new `message`:

```python
    @property
    def secrets_sha256(self) -> bytes:
        """Empty when the revision pins nothing; else the digest the node recomputes (Task 6)."""
        return pin_digest([p.pin for p in self.pins])

    def message(self, open_value: Callable[[UUID, SealedPin], bytes] | None = None) -> pb.ControlMessage:
        """The C1 canonical bytes, byte for byte, and the pinned values when the revision has any.
        `open_value` decrypts one pin; a revision with pins and no way to open them is a fault."""
        secrets = []
        for pinned in self.pins:
            if open_value is None:
                raise SecretOpenError(pinned.pin.secret_id, pinned.pin.version)
            secrets.append(
                pb.SecretMaterial(
                    secret_id=pinned.pin.secret_id,
                    version=str(pinned.pin.version),
                    media_type=pinned.media_type,
                    value=open_value(self.set_id, pinned),
                    sha256=pinned.pin.sha256,
                )
            )
        revision = pb.Revision(
            source_id=f"control-plane:{self.set_id}",
            epoch=str(self.epoch),
            generation=self.generation,
            snapshot_id=self.snapshot_id,
            payload_sha256=self.sha256,
        )
        return pb.ControlMessage(
            snapshot=pb.Snapshot(
                deployment_set_id=str(self.set_id),
                revision=revision,
                payload_format=PAYLOAD_FORMAT,
                runtime_config_json=self.document,
                required_capabilities=list(self.required),
                max_stale_seconds=self.max_stale_seconds or 0,
                secrets=secrets,
                secrets_sha256=self.secrets_sha256,
            )
        )
```

(replace the old `message`, and change its class docstring line "No secrets and no minimum version" accordingly: the module docstring of the class says "No minimum version (C3 section 8); the secrets are the revision's pins".)

4. `SetPlan` gets:

```python
    def with_pins(self, target: SetSnapshot, baseline: SetSnapshot | None) -> SetPlan:
        return replace(self, target=target, baseline=baseline)
```

`distributor/secret_provider.py`:

```python
"""Where the distributor gets the secret values a revision pins (E2 spec 9.3).

`SecretProvider` is the seam. `ManagedSecrets` reads the PostgreSQL tables of the control plane and
opens values with the configured key-encryption key. The plan cache keeps ciphertext only; a value
exists in plain form while one message is built and written. Python cannot wipe memory, so a value
lives until the garbage collector frees it: that is why it is never put in a long-lived structure, a
log line, an exception or a status row.

The Kubernetes source (K1) supplies its own provider: values from `Secret` objects, pins from the
same digests, `revoked` always empty."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Protocol
from uuid import UUID

from gateway_control.distributor.plan_cache import SecretOpenError, SetPlan, SetSnapshot
from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, value_aad
from gateway_control.store import secrets as secrets_store
from gateway_control.store.pool import Connection
from gateway_control.store.secrets import Pin, SealedPin


class SecretProvider(Protocol):
    async def attach(self, conn: Connection, plan: SetPlan) -> SetPlan:
        """The plan with the pins of its target and baseline snapshots."""

    def open_value(self, set_id: UUID, pinned: SealedPin) -> bytes:
        """The value of one pin; raises `SecretOpenError` when it does not open or does not match its digest."""

    async def revoked(self, conn: Connection, snapshot: SetSnapshot) -> list[Pin]:
        """The pins of `snapshot` whose version is revoked now."""


class ManagedSecrets:
    def __init__(self, key_wrap: FileKeyWrap) -> None:
        self.key_wrap = key_wrap

    async def _pinned(self, conn: Connection, snapshot: SetSnapshot) -> SetSnapshot:
        pins = await secrets_store.sealed_pins(conn, snapshot.set_id, snapshot.generation)
        return replace(snapshot, pins=tuple(pins)) if pins else snapshot

    async def attach(self, conn: Connection, plan: SetPlan) -> SetPlan:
        target = await self._pinned(conn, plan.target)
        baseline = await self._pinned(conn, plan.baseline) if plan.baseline is not None else None
        return plan.with_pins(target, baseline)

    def open_value(self, set_id: UUID, pinned: SealedPin) -> bytes:
        pin = pinned.pin
        try:
            value = self.key_wrap.open(pinned.sealed, aad=value_aad(set_id, pin.secret_id, pin.version, pinned.kind))
        except KeyWrapError:
            raise SecretOpenError(pin.secret_id, pin.version) from None
        if hashlib.sha256(value).digest() != pin.sha256:
            raise SecretOpenError(pin.secret_id, pin.version)
        return value

    async def revoked(self, conn: Connection, snapshot: SetSnapshot) -> list[Pin]:
        return await secrets_store.revoked_among(conn, snapshot.set_id, [p.pin for p in snapshot.pins])
```

`distributor/outbox_consumer.py`:

1. `from gateway_control.distributor.secret_provider import SecretProvider`.
2. `__init__` gets `secrets: SecretProvider | None = None` (keyword, after `listen`) and `self.secrets = secrets`.
3. A method:

```python
    async def _load(self, conn: Connection, set_id: UUID) -> SetPlan | None:
        """`load_plan`, then the pins of the plan's snapshots when the distributor has a provider."""
        loaded = await load_plan(conn, set_id)
        if loaded is not None and self.secrets is not None:
            loaded = await self.secrets.attach(conn, loaded)
        return loaded
```

4. Replace the three calls `await load_plan(conn, set_id)` (in `plan_for`, `_claim_all`, `_reconcile`) with `await self._load(conn, set_id)`. Import `Connection` from `gateway_control.store.pool` next to `Database`. The tests that replace `outbox_consumer.load_plan` keep working, since `_load` looks the name up when it runs.

- [ ] **Step 6: The server: provider, hold-back, open failures**

`distributor/server.py`:

1. Imports: `from gateway_control.distributor.identity import REQUIRED_TLS_VERSION, IdentityInvalid, PeerIdentity, peer_identity` (extend the existing import, line 28), `from gateway_control.distributor.plan_cache import SecretOpenError, SetSnapshot` (extend the existing import), `from gateway_control.distributor.secret_provider import ManagedSecrets, SecretProvider`, `from gateway_control.secret_keys import FileKeyWrap`, `from gateway_control.settings import load_keks` (extend the existing settings import if there is one).
2. In `Distributor.__init__`, before `self.consumer = ...`:

```python
        self.secrets: SecretProvider | None = (
            ManagedSecrets(FileKeyWrap(load_keks(settings.secrets), settings.secrets.active)) if settings.secrets is not None else None
        )
```

and pass `secrets=self.secrets` as the last argument of `OutboxConsumer(...)`. (`run_distributor` already checked the key files with `check_secrets`, so `load_keks` cannot raise here in production.)

3. Replace `_send` with:

```python
async def _held(d: Distributor, session: Session, snapshot: SetSnapshot) -> bool:
    """True when `snapshot` is not to be sent for a reason about secrets: it pins a revoked version, it
    carries secrets on a stream that is not TLS 1.3, or it needs the bundle and this distributor has no
    provider. The node keeps what it runs and
    `node_status.held_reason` says why. A newer revision (or a rollback) that does not have the problem
    replaces the hold: it is an ordinary offer."""
    if d.secrets is None:
        if "secret_bundle" not in snapshot.required:
            return False
        await d.status.held(session, "secret_provider_missing")
        log(
            "snapshot_held",
            level="error",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            reason="secret_provider_missing",
        )
        return True
    if not snapshot.pins:
        return False
    if session.peer.tls_version != REQUIRED_TLS_VERSION:  # also when the version is unknown: fail closed
        await d.status.held(session, "tls_version")
        log(
            "snapshot_held",
            level="warn",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            reason="tls_version",
        )
        return True
    async with d.db.connection() as conn, conn.transaction():
        revoked = await d.secrets.revoked(conn, snapshot)
    if not revoked:
        return False
    await d.status.held(session, "secret_revoked")
    for pin in revoked[:20]:
        log(
            "snapshot_held",
            level="warn",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            reason="secret_revoked",
            secret_id=pin.secret_id,
            secret_version=pin.version,
        )
    return True


async def _send(d: Distributor, session: Session, snapshot: SetSnapshot, context: grpc.aio.ServicerContext) -> float | None:
    """Writes `snapshot` and returns its apply deadline; None when it was held back or cannot be built."""
    if await _held(d, session, snapshot):
        return None
    try:
        message = snapshot.message(d.secrets.open_value if d.secrets is not None else None)
    except SecretOpenError as error:
        await d.status.held(session, "secret_unavailable")
        log(
            "secret_open_failed",
            level="error",
            node_id=session.node_id,
            set_id=session.set_id,
            snapshot_id=snapshot.snapshot_id,
            secret_id=error.secret_id,
            secret_version=error.version,
        )
        return None
    await _write(context, message)
    session.in_flight = snapshot
    await d.status.sent(session, snapshot)
    log("snapshot_sent", node_id=session.node_id, set_id=session.set_id, snapshot_id=snapshot.snapshot_id)
    return asyncio.get_running_loop().time() + sessions.APPLY_TIMEOUT_SECONDS
```

`_offer`'s return annotation is already `float | None`; the other callers of `_send` assign to variables that accept `None` (`apply_deadline`, the `_result` tuple).

- [ ] **Step 7: No promotion while a pin is revoked**

`distributor/rollout_monitor.py`:

1. `from gateway_control.store import secrets as secrets_store`.
2. In `__init__`: `self._held_logged: set[UUID] = set()`.
3. In `evaluate`, right after `result = plan.evaluate(...)` (the statement that ends with `cohort_size=len(rollout.cohort))`):

```python
                if result.state == "promoted" and rollout.state != "promoted":
                    pins = await secrets_store.pins_of(conn, set_id, rollout.target_generation)
                    revoked = await secrets_store.revoked_among(conn, set_id, pins)
                    if not revoked:
                        self._held_logged.discard(rollout.id)
                    if revoked:
                        if rollout.id not in self._held_logged:
                            if len(self._held_logged) >= 1024:
                                self._held_logged.clear()  # a repeated line at worst; the set never grows without bound
                            self._held_logged.add(rollout.id)
                            for pin in revoked[:20]:
                                log(
                                    "rollout_promotion_held",
                                    level="warn",
                                    set_id=set_id,
                                    rollout_id=rollout.id,
                                    secret_id=pin.secret_id,
                                    secret_version=pin.version,
                                )
                        return
```

(The rollout stays in `canary` with its gate as it is; a person promotes it after publishing a revision that does not pin the version, or halts it. The set `_held_logged` holds one id per held rollout, drops an id when its pins are no longer revoked, and is emptied at 1024 entries, so it cannot grow without bound.)

`rollouts.py` `_transition`, inside the transaction, after the `if rollout.state not in allowed:` check and before `previous = rollout.state`:

```python
            if action == "rollout.promote":
                pins = await secrets_store.pins_of(conn, set_id, rollout.target_generation)
                revoked = await secrets_store.revoked_among(conn, set_id, pins)
                if revoked:
                    raise Problem(
                        409,
                        "secret_revoked",
                        "The revision pins a secret version that has been revoked.",
                        errors=[{"code": "SECRET_REVOKED", "pointer": f"/secrets/{pin.secret_id}", "message": "revoked"} for pin in revoked],
                    )
```

with `from gateway_control.store import secrets as secrets_store` added to the imports.

- [ ] **Step 8: The TLS floor of the secret stream (decision D-D)**

Spike S3 (Task 3) asserts that the auth context of a stream names the negotiated version, so this is the default and no branch is needed. In `distributor/identity.py` add the two constants, the field and the reader, and pass the version to the constructor:

```python
TLS_VERSION_KEY = "ssl_tls_version"  # grpcio's auth-context property for the negotiated version (spike S3)
REQUIRED_TLS_VERSION = "TLSv1.3"  # decision D-D: a stream that carries secrets runs at 1.3
```

```python
@dataclass(frozen=True)
class PeerIdentity:
    node_id: str
    serial: str  # lower-case hex, no leading zeros (as gatewayd reports it)
    not_after: datetime  # UTC
    tls_version: str | None = None  # as grpcio reports it (`TLSv1.3`); None when the context did not say
```

```python
def _tls_version(auth_context: Mapping[str, Sequence[bytes]]) -> str | None:
    values = auth_context.get(TLS_VERSION_KEY) or []
    if len(values) != 1:
        return None
    try:
        return bytes(values[0]).decode("ascii")
    except UnicodeDecodeError:
        return None
```

and the last line of `peer_identity` becomes `return PeerIdentity(node_id, format(cert.serial_number, "x"), cert.not_valid_after_utc, _tls_version(auth_context))`. The check itself is the `tls_version` branch of `_held` (Step 6). grpcio has no minimum-version setting: a TLS 1.2 peer still completes its handshake and receives the revisions that carry no secrets; it does not receive a private key. The tests are in Step 2 (`test_secret_provider.py`: `test_the_peer_identity_reads_the_negotiated_tls_version`, `test_a_stream_below_tls_13_is_not_sent_secrets`); the first real stream test, `test_a_snapshot_carries_the_pinned_values_and_their_digest`, also proves the reader against a real TLS 1.3 stream, since a reader that returned nothing would hold that snapshot.

If spike S3 found that a later grpcio refuses a TLS 1.2 client altogether (case 1), keep this step and add `assert tls12 is None` to `test_the_distributor_tls_versions`, renaming it `test_the_distributor_refuses_tls_12`. If the assertion of spike S3 failed (case 3), this task stops at this step and the owner decides: the floor on the node alone is weaker than D-D. Write the case that applies into the record (`docs/evidence/credentials-e2a/spikes.md`, line "Consequence for D-D").

If spike S1 recorded FAIL (Task 9, "Fallback B"), a changed listener certificate reaches the node as `RESTART_REQUIRED`. That code is permanent (it is not in `TEMPORARY`), so the distributor does not retry it and the rollout monitor halts the rollout under its existing rule; the operator rotates a certificate by restarting each node, which takes the new revision as its first snapshot. Nothing in this task changes for that case; Tasks 18 and 19 describe it.

- [ ] **Step 9: Run**

```
cargo build --release --locked -p gatewayd
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_secret_provider.py python/control-plane/tests/test_rollout_monitor.py python/control-plane/tests/test_rollouts.py python/control-plane/tests/test_distributor.py python/control-plane/tests/test_outbox_consumer.py python/control-plane/tests/test_nodes.py python/control-plane/tests/test_e2a_assumptions.py
```

Expected: PASS. If an existing test of `test_distributor.py` or `test_outbox_consumer.py` fails because a snapshot now carries `secrets_sha256`, the test compared a whole `pb.Snapshot` with a literal; the field is empty for a revision without pins, so such a comparison does not fail. A failure that names `held_reason` means migration 0004 (Task 12) was not applied to the test database: the `database` fixture applies every migration, so look for a stale template database before changing code.

- [ ] **Step 10: Commit**

```
git add python/control-plane
git commit -m "feat(distributor): send pinned secret values with the snapshot and hold a node back from a revoked version"
```

---
### Task 16: `gateway-control rewrap-secrets` and the key rotation procedure

**Files:**
- Create: `python/control-plane/src/gateway_control/secret_rewrap.py`
- Modify: `python/control-plane/src/gateway_control/cli.py`
- Create: `python/control-plane/tests/test_rewrap.py`

**Interfaces:**
- Consumes: `FileKeyWrap.rewrap`, `Sealed`, `KeyWrapError` (Task 12), `load_keks`, `Settings.secrets` (Task 12), `cli.check_schema`, `cli._connect`, `cli._error`, the exit codes of `cli.py`.
- Produces:
  - `secret_rewrap.rewrap_all(conn, key_wrap, *, dry_run=False, batch=100) -> RewrapResult(current, rewrapped, failed)`: every stored version whose `kek_id` is not the active key has its data key unwrapped with the key it names and wrapped again under the active key. `ciphertext` and `nonce` do not change (the value is not decrypted, so the command needs no value access), only `wrapped_key`, `wrap_nonce` and `kek_id`, which the immutability trigger of Task 12 allows
  - `gateway-control rewrap-secrets --config FILE [--dry-run]`: prints `already under the active key: N`, `rewrapped: N` (`would rewrap: N` with `--dry-run`) and `failed: N`; exit 0 when `failed` is 0, 1 when some version names a key that is not configured or whose wrapping does not open, 2 without a `secrets` section or with an unusable key file, 3 for the database errors of the other commands. It prints counts and key ids, never a secret id, value or key

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_rewrap.py`:

```python
"""Key rotation (E2 spec 9.8): `gateway-control rewrap-secrets` moves stored versions to the active key."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from conftest import FakeIssuer, execute, insert_set, rows, seed_secret, write_config

from gateway_control import cli
from gateway_control.secret_keys import FileKeyWrap, Sealed, value_aad
from gateway_control.secret_rewrap import rewrap_all

OLD, NEW = bytes(range(32)), bytes(range(32, 64))


def config(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, *, active: str = "kek-new", old_bytes: bytes = OLD
) -> str:
    old, new = tmp_path / "old.key", tmp_path / "new.key"
    for path, data in ((old, old_bytes), (new, NEW)):
        path.write_bytes(data)
        path.chmod(0o600)
    section = {"keks": {"kek-test": str(old), "kek-new": str(new)}, "active": active}
    return str(write_config(tmp_path, dsn=database, issuer=issuer, gatewayd=gatewayd_bin, secrets=section))


@pytest.fixture
def stored(database: str) -> str:
    set_id = insert_set(database, "payments")
    seed_secret(database, set_id, "edge-key", b"fake-key-pem")
    seed_secret(database, set_id, "edge-cert", b"fake-cert-pem", kind="tls_certificate")
    return set_id


def test_rewrap_moves_every_version_to_the_active_key_and_keeps_the_values(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    before = rows(database, "SELECT secret_id, ciphertext, nonce FROM secret_versions ORDER BY secret_id")
    assert cli.main(["rewrap-secrets", "--config", config(tmp_path, database, issuer, gatewayd_bin)]) == 0
    out = capsys.readouterr().out
    assert "already under the active key: 0" in out and "rewrapped: 2" in out and "failed: 0" in out
    assert rows(database, "SELECT secret_id, ciphertext, nonce FROM secret_versions ORDER BY secret_id") == before
    assert {r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")} == {"kek-new"}
    [(ciphertext, nonce, wrapped, wrap_nonce, kek_id)] = rows(
        database, "SELECT ciphertext, nonce, wrapped_key, wrap_nonce, kek_id FROM secret_versions WHERE secret_id = 'edge-key'"
    )
    only_new = FileKeyWrap({"kek-new": NEW}, "kek-new")
    sealed = Sealed(bytes(ciphertext), bytes(nonce), bytes(wrapped), bytes(wrap_nonce), kek_id)
    assert only_new.open(sealed, aad=value_aad(UUID(stored), "edge-key", 1, "tls_private_key")) == b"fake-key-pem"


def test_a_second_run_has_nothing_to_do(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = config(tmp_path, database, issuer, gatewayd_bin)
    assert cli.main(["rewrap-secrets", "--config", path]) == 0
    capsys.readouterr()
    assert cli.main(["rewrap-secrets", "--config", path]) == 0
    out = capsys.readouterr().out
    assert "already under the active key: 2" in out and "rewrapped: 0" in out


def test_a_dry_run_changes_nothing(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["rewrap-secrets", "--dry-run", "--config", config(tmp_path, database, issuer, gatewayd_bin)]) == 0
    assert "would rewrap: 2" in capsys.readouterr().out
    assert {r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")} == {"kek-test"}


def test_a_version_under_a_key_that_is_not_configured_is_reported_and_the_others_still_move(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    execute(database, "UPDATE secret_versions SET kek_id = 'kek-gone' WHERE secret_id = 'edge-cert'")
    assert cli.main(["rewrap-secrets", "--config", config(tmp_path, database, issuer, gatewayd_bin)]) == 1
    out = capsys.readouterr().out
    assert "rewrapped: 1" in out and "failed: 1" in out
    assert rows(database, "SELECT secret_id, kek_id FROM secret_versions ORDER BY secret_id") == [
        ("edge-cert", "kek-gone"),
        ("edge-key", "kek-new"),
    ]


def test_a_key_file_with_the_right_id_and_the_wrong_bytes_fails_and_writes_nothing(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mistyped or swapped key file must not look like a rotation: every wrapping fails to open, the exit
    code says so, and no row changes."""
    before = rows(database, "SELECT secret_id, wrapped_key, wrap_nonce, kek_id FROM secret_versions ORDER BY secret_id")
    path = config(tmp_path, database, issuer, gatewayd_bin, old_bytes=bytes(reversed(OLD)))
    assert cli.main(["rewrap-secrets", "--config", path]) == 1
    out = capsys.readouterr().out
    assert "rewrapped: 0" in out and "failed: 2" in out
    assert rows(database, "SELECT secret_id, wrapped_key, wrap_nonce, kek_id FROM secret_versions ORDER BY secret_id") == before


def test_an_interrupted_run_resumes_where_it_stopped(database: str, stored: str) -> None:
    """Each version is its own statement in autocommit mode, so a run that dies half way leaves some versions
    moved and the rest as they were, and the next run does exactly the rest (it selects by `kek_id <> active`)."""

    class Dies(FileKeyWrap):
        calls = 0

        def rewrap(self, sealed: Sealed) -> Sealed:
            Dies.calls += 1
            if Dies.calls == 2:
                raise RuntimeError("interrupted")
            return super().rewrap(sealed)

    keks = {"kek-test": OLD, "kek-new": NEW}
    with psycopg.connect(database, autocommit=True) as conn:
        with pytest.raises(RuntimeError):
            rewrap_all(conn, Dies(keks, "kek-new"), batch=1)
        assert sorted(r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")) == ["kek-new", "kek-test"]
        result = rewrap_all(conn, FileKeyWrap(keks, "kek-new"), batch=1)
    assert (result.current, result.rewrapped, result.failed) == (1, 1, 0)
    assert {r[0] for r in rows(database, "SELECT kek_id FROM secret_versions")} == {"kek-new"}


def test_a_rewrap_neither_waits_for_a_publish_nor_changes_what_it_pinned(database: str, stored: str) -> None:
    """A publish holds its secret rows `FOR SHARE` and writes pins (id, version, value digest). The rewrap
    writes only the key wrapping of `secret_versions`: it does not wait for that lock, and the pinned digests
    do not move."""
    from conftest import example_document, publish_document

    publish_document(database, stored, example_document(), pins=(("edge-key", 1), ("edge-cert", 1)))
    pins_before = rows(database, "SELECT secret_id, version, sha256 FROM revision_secrets ORDER BY secret_id")
    with psycopg.connect(database) as publisher:
        publisher.execute("SELECT secret_id FROM secrets WHERE set_id = %s ORDER BY secret_id FOR SHARE", (stored,))
        with psycopg.connect(database, autocommit=True) as conn:
            conn.execute("SET lock_timeout = '1s'")
            result = rewrap_all(conn, FileKeyWrap({"kek-test": OLD, "kek-new": NEW}, "kek-new"))
    assert result.rewrapped == 2
    assert rows(database, "SELECT secret_id, version, sha256 FROM revision_secrets ORDER BY secret_id") == pins_before


def test_the_output_names_no_secret(
    tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, stored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["rewrap-secrets", "--config", config(tmp_path, database, issuer, gatewayd_bin)])
    seen = capsys.readouterr()
    assert "edge-key" not in seen.out + seen.err and "fake-" not in seen.out + seen.err


def test_no_secrets_section_is_a_usage_error(tmp_path: Path, database: str, issuer: FakeIssuer, gatewayd_bin: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = str(write_config(tmp_path, dsn=database, issuer=issuer, gatewayd=gatewayd_bin))
    assert cli.main(["rewrap-secrets", "--config", path]) == 2
    assert "no secrets section" in capsys.readouterr().err
```

- [ ] **Step 2: Run, expect failure**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_rewrap.py
```

Expected: FAIL (`gateway-control` has no `rewrap-secrets` command; argparse exits 2).

- [ ] **Step 3: The module**

Create `python/control-plane/src/gateway_control/secret_rewrap.py`:

```python
"""Key rotation of stored secrets (E2 spec 9.8): every version's data key is wrapped again under the
active key-encryption key. The value ciphertext is not touched and not decrypted: the command needs
the old key to unwrap a data key and the new key to wrap it, and reads no secret value. Each version
is one statement guarded by the key id it was read with, so two runs at once, or a run during a
write, cannot overwrite each other's work. The connection is in autocommit mode, so every version is
committed on its own: a run that is interrupted leaves the versions it finished under the new key, and
running it again does the rest (it selects the versions whose `kek_id` is not the active one), which makes
the command idempotent."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from gateway_control.secret_keys import FileKeyWrap, KeyWrapError, Sealed

_PAGE = """SELECT set_id, secret_id, version, ciphertext, nonce, wrapped_key, wrap_nonce, kek_id
           FROM secret_versions WHERE kek_id <> %s {after} ORDER BY set_id, secret_id, version LIMIT %s"""


@dataclass
class RewrapResult:
    current: int = 0  # versions already under the active key
    rewrapped: int = 0  # changed (with `dry_run`: that would be changed)
    failed: int = 0  # the key they name is not configured, or their wrapping does not open


def rewrap_all(conn: psycopg.Connection, key_wrap: FileKeyWrap, *, dry_run: bool = False, batch: int = 100) -> RewrapResult:
    """`conn` is a synchronous connection in autocommit mode (the one `cli._connect` makes)."""
    row = conn.execute("SELECT count(*) FROM secret_versions WHERE kek_id = %s", (key_wrap.active,)).fetchone()
    result = RewrapResult(current=int(row[0]) if row else 0)
    after: tuple[object, str, int] | None = None
    while True:
        if after is None:
            page = conn.execute(_PAGE.format(after=""), (key_wrap.active, batch)).fetchall()
        else:
            page = conn.execute(
                _PAGE.format(after="AND (set_id, secret_id, version) > (%s, %s, %s)"), (key_wrap.active, *after, batch)
            ).fetchall()
        if not page:
            return result
        for set_id, secret_id, version, ciphertext, nonce, wrapped, wrap_nonce, kek_id in page:
            after = (set_id, secret_id, version)
            sealed = Sealed(bytes(ciphertext), bytes(nonce), bytes(wrapped), bytes(wrap_nonce), kek_id)
            try:
                new = key_wrap.rewrap(sealed)
            except KeyWrapError:
                result.failed += 1
                continue
            if not dry_run:
                changed = conn.execute(
                    """UPDATE secret_versions SET wrapped_key = %s, wrap_nonce = %s, kek_id = %s
                       WHERE set_id = %s AND secret_id = %s AND version = %s AND kek_id = %s""",
                    (new.wrapped_key, new.wrap_nonce, new.kek_id, set_id, secret_id, version, kek_id),
                ).rowcount
                if changed == 0:
                    continue  # another run moved it first
            result.rewrapped += 1
```

- [ ] **Step 4: The command**

`cli.py`:

1. Imports: `from gateway_control.secret_keys import FileKeyWrap`, `from gateway_control.secret_rewrap import rewrap_all`; `load_keks` is already imported by Task 12.
2. In `_parser`, before `return parser`:

```python
    rewrap = commands.add_parser("rewrap-secrets", help="wrap the data keys of stored secrets again under the active key-encryption key")
    rewrap.add_argument("--config", required=True, type=Path)
    rewrap.add_argument("--dry-run", action="store_true", help="count what would change; change nothing")
```

3. A function after `run_distributor`:

```python
def run_rewrap(settings: Settings, *, dry_run: bool) -> int:
    """Exit 2 without a `secrets` section or with an unusable key file, the database exit codes of the
    other commands, and 1 when some version could not be moved (a key it names is not configured)."""
    if settings.secrets is None:
        _error("secrets: the config file has no secrets section")
        return EXIT_USAGE
    try:
        keks = load_keks(settings.secrets)
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    status = check_schema(settings)
    if status != EXIT_OK:
        return status
    try:
        with _connect(settings) as conn:
            result = rewrap_all(conn, FileKeyWrap(keks, settings.secrets.active), dry_run=dry_run)
    except psycopg.OperationalError:
        _error("database_unavailable: cannot connect to the database")
        return EXIT_UNAVAILABLE
    except psycopg.Error as error:
        _database_error(error)
        return EXIT_UNAVAILABLE
    print(f"already under the active key: {result.current}")
    print(f"{'would rewrap' if dry_run else 'rewrapped'}: {result.rewrapped}")
    print(f"failed: {result.failed}")
    return EXIT_OK if result.failed == 0 else EXIT_PENDING
```

4. In `main`, before `return run_serve(settings)`:

```python
    if args.command == "rewrap-secrets":
        return run_rewrap(settings, dry_run=args.dry_run)
```

and extend the module docstring's first line with "`gateway-control rewrap-secrets --config FILE [--dry-run]` (E2a)".

- [ ] **Step 5: Run**

```
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_rewrap.py python/control-plane/tests/test_cli.py
```

Expected: PASS.

- [ ] **Step 6: The procedure, as comments in the docs task**

The rotation steps are written in `docs/OPERATIONS.md` in Task 19; they are these, in this order, and no step is skipped:

1. Create a new 32-byte key file (`head -c 32 /dev/urandom`, mode 0600, owned by the control-plane user), outside the database backups.
2. Add it to `secrets.keks` and set `secrets.active` to it; keep the old key listed. Restart `gateway-control serve` and `gateway-control distributor` (a distributor that holds cached ciphertext wrapped under the old key still opens it, because the old key is still listed).
3. `gateway-control rewrap-secrets --config FILE --dry-run`, then without `--dry-run`. Exit 0 and `failed: 0` mean every version is under the new key.
4. Run it with `--dry-run` again: `would rewrap: 0`.
5. Remove the old key from `secrets.keks` only when no backup taken before step 3 has to be restorable with it, and restart both processes. A restored backup that holds versions wrapped under a removed key cannot be opened: keep the old key file as long as such a backup exists.

- [ ] **Step 7: Commit**

```
git add python/control-plane
git commit -m "feat(control-plane): add rewrap-secrets to move stored secrets to a new key-encryption key"
```

---
### Task 17: Process hardening in the units

**Files:**
- Modify: `deploy/vm/gatewayd.service`, `deploy/vm/gatewayd-managed.service`
- Create: `deploy/vm/gateway-control.service`, `deploy/vm/gateway-distributor.service`
- Create: `deploy/tests/units-hardening.sh`
- Modify: `.github/workflows/package.yml` (one step)
- Create: `python/control-plane/src/gateway_control/harden.py`, `python/control-plane/tests/test_harden.py`
- Modify: `python/control-plane/src/gateway_control/cli.py` (one call in `main`)

**Interfaces:**
- Consumes: the units of the gateway as they are today (read in this task), the node's `PR_SET_DUMPABLE` call (Task 10), `logs.log`.
- Produces: `LimitCORE=0` in both gateway units; two example units for the control plane and the distributor with `LimitCORE=0`, `NoNewPrivileges=yes`, `PrivateTmp=yes`, `ProtectSystem=strict`, `ProtectHome=yes` and `ReadOnlyPaths` of the key and certificate directories; `deploy/tests/units-hardening.sh`, which fails when any of the four units lacks one of those lines. The control plane and the distributor are not installed by `deploy/vm/install.sh`, and `deploy/package.sh` does not put them in the release archive; these units are examples a host operator copies from the repository (the runbook says so, Task 19).
  - `gateway_control.harden.clear_dumpable() -> bool`: `prctl(PR_SET_DUMPABLE, 0)` through `ctypes` on Linux, `True` without effect elsewhere, `False` when the call fails (never raises); `cli.main` calls it first for `serve`, `distributor` and `rewrap-secrets` and logs `dumpable_not_cleared` (warn) when it returns `False`. A process that is not dumpable cannot be read through `ptrace` by the same user and leaves no core file, whatever the unit says; the unit's `LimitCORE=0` is the second layer

- [ ] **Step 1: Write the check first**

Create `deploy/tests/units-hardening.sh`:

```bash
#!/usr/bin/env bash
# Checks that every systemd unit that can hold secret material in memory disables core dumps and keeps the
# basic sandbox. It reads the unit files only: no root, no systemd. Usage: deploy/tests/units-hardening.sh
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
units=(gatewayd.service gatewayd-managed.service gateway-control.service gateway-distributor.service)
required=(LimitCORE=0 NoNewPrivileges=yes PrivateTmp=yes ProtectSystem=strict ProtectHome=yes)
status=0
for unit in "${units[@]}"; do
  file="$repo/deploy/vm/$unit"
  if [ ! -f "$file" ]; then
    echo "FAIL: $unit does not exist" >&2
    status=1
    continue
  fi
  for line in "${required[@]}"; do
    if ! grep -qx "$line" "$file"; then
      echo "FAIL: $unit lacks $line" >&2
      status=1
    fi
  done
done
[ "$status" -eq 0 ] && echo "units-hardening: ok"
exit "$status"
```

```
chmod +x deploy/tests/units-hardening.sh
deploy/tests/units-hardening.sh
```

Expected: FAIL, with `gatewayd.service lacks LimitCORE=0`, `gatewayd-managed.service lacks LimitCORE=0` and two `does not exist` lines; exit status 1.

- [ ] **Step 2: The gateway units**

In both `deploy/vm/gatewayd.service` and `deploy/vm/gatewayd-managed.service`, add on the line after `LimitNOFILE=65536`:

```
# A core dump would hold the memory that carries private keys and credentials (docs/runbooks/managed.md).
LimitCORE=0
```

- [ ] **Step 3: The control-plane and distributor units**

Create `deploy/vm/gateway-control.service`:

```ini
# ZAAF Gracia control plane (admin API): an example unit, not installed by deploy/vm/install.sh.
# Adjust the paths to where the control plane is installed; docs/runbooks/managed.md describes the
# layout this unit assumes. The process holds the key-encryption key and the plaintext of a secret
# for the length of one request, so core dumps are off.
[Unit]
Description=ZAAF Gracia control plane
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=gateway-control
Group=gateway-control
ExecStart=/opt/zaaf-gracia/control-plane/.venv/bin/gateway-control serve --config /etc/gateway-control/config.json
Restart=on-failure
RestartSec=2
# Exit 2 (invalid configuration or key file) is not restarted: a restart cannot fix it. Exit 3 (database
# unreachable, schema behind) is, because the database may come back.
RestartPreventExitStatus=2
LimitNOFILE=65536
LimitCORE=0
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
# The configuration, the key files and the certificates are read, never written.
ReadOnlyPaths=/etc/gateway-control
CapabilityBoundingSet=
AmbientCapabilities=

[Install]
WantedBy=multi-user.target
```

Create `deploy/vm/gateway-distributor.service` with the same content except:

```ini
Description=ZAAF Gracia distributor
ExecStart=/opt/zaaf-gracia/control-plane/.venv/bin/gateway-control distributor --config /etc/gateway-control/config.json
```

and the header comment reading "ZAAF Gracia distributor (managed node stream): an example unit ... The process decrypts the secrets of a revision to send them, so core dumps are off." Everything else (`User=`, hardening lines, `ReadOnlyPaths`) is identical; the two processes may run as the same user so that both read the key files.

- [ ] **Step 3a: The Python process clears its dumpable flag**

Create `python/control-plane/tests/test_harden.py`:

```python
"""The control plane and the distributor ask the kernel not to dump their memory (E2 spec 9.4)."""

from __future__ import annotations

import subprocess
import sys

import pytest

from gateway_control import harden


@pytest.mark.skipif(sys.platform != "linux", reason="prctl exists on Linux only")
def test_the_flag_is_cleared_in_the_process_that_calls_it() -> None:
    # In a child process: the flag is process-wide and the test run keeps its own.
    code = (
        "import ctypes\n"
        "from gateway_control import harden\n"
        "assert harden.clear_dumpable() is True\n"
        "assert ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) == 0\n"  # PR_GET_DUMPABLE
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_another_platform_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    assert harden.clear_dumpable() is True


def test_a_refused_call_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(harden, "_prctl", lambda option, value: -1)
    assert harden.clear_dumpable() is False

    def broken(option: int, value: int) -> int:
        raise OSError("no libc")

    monkeypatch.setattr(harden, "_prctl", broken)
    assert harden.clear_dumpable() is False
```

Create `python/control-plane/src/gateway_control/harden.py`:

```python
"""Process hardening that needs no privilege. These processes hold the key-encryption key and, for the
length of one request or one message, the plaintext of a secret (spec 9.4); the kernel is asked not to
dump their memory on a crash and not to let a debugger of the same user read it. Python cannot wipe
memory, so this and the unit file's `LimitCORE=0` are what keep the plaintext out of a core file."""

from __future__ import annotations

import sys

PR_SET_DUMPABLE = 4


def _prctl(option: int, value: int) -> int:
    import ctypes

    return int(ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0))


def clear_dumpable() -> bool:
    """`True` when the flag is cleared, or when this platform has no such call (nothing to do there).
    `False` when the kernel refused or the call could not be made. Never raises."""
    if sys.platform != "linux":
        return True
    try:
        return _prctl(PR_SET_DUMPABLE, 0) == 0
    except Exception:  # noqa: BLE001 - hardening must not stop the process; the caller logs the result
        return False
```

In `cli.py`: `from gateway_control import harden`, `from gateway_control.logs import library_logs_as_json, log`, and in `main`, after `settings` is loaded and before the command runs:

```python
    if args.command in ("serve", "distributor", "rewrap-secrets") and not harden.clear_dumpable():
        log("dumpable_not_cleared", level="warn")
```

(`dumpable_not_cleared` is an event name, not a field: `log` accepts it as it is.) The test run of Step 5 also runs `tests/test_cli.py` and `tests/test_logs.py`; the call clears the flag of the pytest process on Linux, which changes nothing the tests observe.

- [ ] **Step 4: The workflow step**

In `.github/workflows/package.yml`, after the step `Dry-run the installer for standalone and managed hosts`, add:

```yaml
      - name: Check the hardening lines of the units
        run: deploy/tests/units-hardening.sh
```

- [ ] **Step 5: Run**

```
deploy/tests/units-hardening.sh
shellcheck deploy/tests/units-hardening.sh
deploy/tests/install-managed-dryrun.sh
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_harden.py python/control-plane/tests/test_cli.py python/control-plane/tests/test_logs.py
```

The `Package` job runs only the shell script of Step 4. The Python tests run in the control-plane job (they need the virtual environment and, for `test_cli.py`, PostgreSQL); do not add them to `package.yml`.

Expected: `units-hardening: ok`; shellcheck prints nothing; the dry-run test still passes (it copies the units, it does not compare their text). If `shellcheck` is not installed locally, skip that line: the workflow runs it.

- [ ] **Step 6: Commit**

```
git add deploy .github/workflows/package.yml python/control-plane
git commit -m "feat(deploy): disable core dumps in the gateway units and the Python processes, and add units for the control plane and the distributor"
```

---
### Task 18: End-to-end tests with a real node, the existing integration tests, and CI wiring

**Files:**
- Modify: `tests/integration/fake_control_plane.py` (`material`, `bundle_digest`, `secrets_sha256` argument), `tests/integration/control_plane.py` (a `secrets` section for the control plane it starts)
- Modify: `tests/integration/test_fencing.py` (one test), `tests/integration/test_secret_bootstrap.py` (one test)
- Create: `tests/integration/test_secret_bundle.py`
- Modify: `.github/workflows/rust.yml`, `.github/workflows/control-plane.yml`

**Interfaces:**
- Consumes: everything of Tasks 4 to 17; the harness of `tests/integration/control_plane.py` (`ControlPlane`, `ManagedNode`, `document`, `wait_for`), `managed_cache.py` (`plane`, `nodes`, `apply`, `served_and_cached`), `fake_control_plane.py`.
- Produces: scenarios that run a real `gatewayd --managed` against the real Admin API and distributor (rotation without a restart, hold-back, redaction canary) and against the fake control plane (bundle checks and their NACK codes); the two existing tests that expected `SECRETS_UNSUPPORTED` from a real node now expect `SECRET_UNREFERENCED` (P15).

- [ ] **Step 1: The fake control plane learns to send a valid bundle**

In `tests/integration/fake_control_plane.py` add after the imports (`from collections.abc import Iterable` joins the other imports):

```python
def material(secret_id: str, value: bytes, *, version: str = "1", media_type: str = "application/x-pem-file") -> pb.SecretMaterial:
    """A secret as the distributor sends it: with the SHA-256 of its value."""
    return pb.SecretMaterial(
        secret_id=secret_id, version=version, media_type=media_type, value=value, sha256=hashlib.sha256(value).digest()
    )


def bundle_digest(secrets: Iterable[pb.SecretMaterial]) -> bytes:
    """`Snapshot.secrets_sha256`: SHA-256 over the sorted lines `<id> <version> <sha256 hex>`, empty for no secrets."""
    ordered = sorted(secrets, key=lambda s: s.secret_id)
    if not ordered:
        return b""
    text = "".join(f"{s.secret_id} {s.version} {bytes(s.sha256).hex()}\n" for s in ordered)
    return hashlib.sha256(text.encode()).digest()
```

and in `snapshot(...)`: a new keyword `secrets_sha256: bytes | None = None` (after `secrets`), and in the `pb.Snapshot(...)` call add `secrets_sha256=secrets_sha256 if secrets_sha256 is not None else bundle_digest(secrets),`. Its docstring gains: "`secrets` come with the digest of the bundle unless `secrets_sha256` says otherwise."

In `tests/integration/control_plane.py`, `ControlPlane._start`, before `self.settings = {...}`:

```python
        kek = self.workdir / "kek.key"
        kek.write_bytes(os.urandom(32))
        kek.chmod(0o600)
```

and add to the settings dict, after the `"distributor"` entry: `"secrets": {"keks": {"kek-e2e": str(kek)}, "active": "kek-e2e"},`. The existing end-to-end tests do not use it; the distributor and the API start with a key either way.

- [ ] **Step 2: The two existing tests (P15)**

`tests/integration/test_fencing.py`, in `test_envelope_failures_are_nacked`: replace the two lines

```python
    secret = pb.SecretMaterial(secret_id="s", version="1", media_type="text/plain", value=canary.encode())
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, secrets=(secret,))) == "SECRETS_UNSUPPORTED"
```

with

```python
    secret = material("s", canary.encode(), media_type="application/octet-stream")
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, secrets=(secret,))) == "SECRET_UNREFERENCED"
```

and import `material` from `fake_control_plane` where `snapshot` is imported.

`tests/integration/test_secret_bootstrap.py`, in `test_the_cache_directory_never_holds_keys_or_secrets`: replace

```python
    secret = pb.SecretMaterial(secret_id="s", version="1", media_type="text/plain", value=CANARY.encode())
    refused = apply(plane(), data, 4, secrets=(secret,))
    assert refused.errors[0].code == "SECRETS_UNSUPPORTED"
```

with

```python
    secret = material("s", CANARY.encode(), media_type="application/octet-stream")
    refused = apply(plane(), data, 4, secrets=(secret,))
    assert refused.errors[0].code == "SECRET_UNREFERENCED"
```

and import `material` from `fake_control_plane` (the file already imports `SET_ID, pb` from it). The old code stays covered: Task 6 has a unit test of a node without the capability.

- [ ] **Step 3: Write the scenarios**

Create `tests/integration/test_secret_bundle.py`:

```python
"""E2a end to end: a real `gatewayd --managed` takes listener certificates from the secret bundle (E2 spec
9.3 to 9.7). Against the real Admin API and distributor: the certificate is served, a new version
replaces it without a restart, a revoked version holds the node back, and no private key reaches a
cache, a log, a status or an audit row. Against the fake control plane: what the node checks in a bundle."""

from __future__ import annotations

import json
import socket
import ssl
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from cryptography import x509

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import material
from managed_cache import Plane, apply, nodes, plane
from pgcluster import PgServer, postgres_17
from pki import Issued, TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK = 1  # pb.APPLY_STATUS_ACK
CANARY = "zcanary-secret-e2a-client"


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def start_node(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., ManagedNode]]:
    started: list[ManagedNode] = []

    def start(node_id: str = "edge-1") -> ManagedNode:
        node = ManagedNode(ca, node_id, cp.port)
        started.append(node)
        return node

    yield start
    for node in started:
        node.stop()


def refs_document(node: ManagedNode, port: int, echo: Any, name: str = "refs") -> dict[str, Any]:
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["metadata"]["name"] = name
    config["spec"]["listeners"][0].update(
        protocol="HTTPS", http2=True, tls={"certificate_ref": "edge-cert", "private_key_ref": "edge-key"}
    )
    return config


def store(cp: ControlPlane, set_id: str, issued: Issued, *, first: bool) -> None:
    """The listener's certificate and key as secrets: new secrets, or a new version of both."""
    for secret_id, kind, path in (("edge-cert", "tls_certificate", issued.cert_file), ("edge-key", "tls_private_key", issued.key_file)):
        body = {"media_type": "application/x-pem-file", "value": path.read_text()}
        if first:
            response = cp.call("POST", f"/deployment-sets/{set_id}/secrets", json={"id": secret_id, "kind": kind, **body})
        else:
            response = cp.call("POST", f"/deployment-sets/{set_id}/secrets/{secret_id}/versions", json=body)
        assert response.status_code == 201, response.text


def served_serial(port: int, ca: TestCa, *, tls12: bool = False) -> int:
    """The serial of the certificate a fresh TLS connection to `port` is given (a new full handshake);
    `tls12` limits the client to TLS 1.2."""
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    if tls12:
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
        der = tls.getpeercert(binary_form=True)
    assert der is not None
    return x509.load_der_x509_certificate(der).serial_number


def negotiated_protocol(port: int, ca: TestCa) -> str | None:
    """The ALPN protocol a client that offers `h2` and `http/1.1` gets from the listener."""
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    context.set_alpn_protocols(["h2", "http/1.1"])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as raw, context.wrap_socket(raw, server_hostname="127.0.0.1") as tls:
        return tls.selected_alpn_protocol()


def serial_of(issued: Issued) -> int:
    return x509.load_pem_x509_certificate(issued.cert_file.read_bytes()).serial_number


def converged(cp: ControlPlane, set_id: str, generation: int) -> bool:
    item = cp.node(set_id, "edge-1")
    return bool(item["converged"]) and item["active"]["generation"] == generation


def enrolled(cp: ControlPlane) -> str:
    set_id = cp.create_set("payments")
    cp.register("edge-1", set_id)
    return set_id


# --- the real control plane and a real node ------------------------------------------------------


def test_a_listener_serves_the_certificate_from_the_bundle_and_a_new_version_replaces_it_without_a_restart(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any
) -> None:
    """Needs the callback-based certificate cell (spike S1, Task 9). With Fallback B the second publish is
    NACKed `RESTART_REQUIRED` (a permanent code: the rollout halts and the distributor does not retry), and
    this test is replaced by the one after it."""
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    node, port = start_node(), free_port()
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 1), 20, "the first revision")
    assert served_serial(port, ca) == serial_of(first)
    # The listener built with a certificate callback still speaks h2 and still serves a TLS 1.2 client.
    assert negotiated_protocol(port, ca) == "h2"
    assert served_serial(port, ca, tls12=True) == serial_of(first)
    pid = node.proc.pid

    store(cp, set_id, second, first=False)
    generation, _ = cp.publish(set_id, refs_document(node, port, echo))  # the same document: only the pins changed
    assert generation == 2
    wait_for(lambda: converged(cp, set_id, 2), 20, "the revision that pins the new versions")
    assert served_serial(port, ca) == serial_of(second)
    assert node.proc.poll() is None and node.proc.pid == pid, "the node restarted"
    assert node.status()["managed"]["control_plane"]["connected"] is True


@pytest.mark.skip(reason="replaces the test above only when spike S1 recorded FAIL (Task 9, Fallback B); remove the marker then")
def test_fallback_b_a_new_certificate_needs_a_restart_of_the_node(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any
) -> None:
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    node, port = start_node(), free_port()
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 1), 20, "the first revision")
    store(cp, set_id, second, first=False)
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: "RESTART_REQUIRED" in json.dumps(cp.node(set_id, "edge-1")["last_result"]), 20, "the refusal")
    assert served_serial(port, ca) == serial_of(first), "the node keeps serving what it has"
    node.stop()
    node.start()  # a restarted node takes the newest revision as its first snapshot
    wait_for(lambda: converged(cp, set_id, 2), 30, "the restarted node")
    assert served_serial(port, ca) == serial_of(second)


def test_a_node_is_held_back_from_a_revoked_version_until_a_newer_revision_replaces_it(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    port = free_port()
    node = ManagedNode(ca, "edge-1", cp.port, start=False)
    try:
        cp.publish(set_id, refs_document(node, port, echo))
        revoked = cp.call("POST", f"/deployment-sets/{set_id}/secrets/edge-key/versions/1/revoke")
        assert revoked.status_code == 200, revoked.text
        node.start()
        wait_for(lambda: cp.node(set_id, "edge-1")["held_reason"] == "secret_revoked", 20, "the hold")
        assert node.ready()[0] == 503 and node.status()["generation"] == 0, "nothing was applied"
        held = cp.distributor_events("snapshot_held")
        assert any(e.get("secret_id") == "edge-key" and e.get("secret_version") == 1 for e in held)

        store(cp, set_id, second, first=False)  # version 2 of both
        cp.publish(set_id, refs_document(node, port, echo, name="refs-2"))
        wait_for(lambda: converged(cp, set_id, 2), 20, "the revision that replaces the revoked version")
        assert cp.node(set_id, "edge-1")["held_reason"] is None
        assert served_serial(port, ca) == serial_of(second)
    finally:
        if hasattr(node, "proc"):  # `start=False` leaves no process until `start()`
            node.stop()


def needles(*keys: Path) -> dict[str, bytes]:
    """Every base64 line of each PEM private key body, so a key embedded anywhere (wrapped, escaped) shows."""
    return {
        f"{key.parent.name}/{key.name}:{n}": line
        for key in keys
        for n, line in enumerate(key.read_bytes().splitlines()[1:-1])
        if len(line) >= 32
    }


def found_in(texts: dict[str, bytes], needle_set: dict[str, bytes]) -> set[str]:
    return {f"{where}: {name}" for where, data in texts.items() for name, needle in needle_set.items() if needle in data}


def test_no_private_key_or_secret_reaches_a_cache_a_log_a_status_or_an_audit_row(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any, tmp_path: Path
) -> None:
    set_id = enrolled(cp)
    first, second = ca.issue("listener-1", ["127.0.0.1"]), ca.issue("listener-2", ["127.0.0.1"])
    store(cp, set_id, first, first=True)
    stored = cp.call("POST", f"/deployment-sets/{set_id}/secrets", json={"id": "api-client", "kind": "client_secret", "media_type": "application/octet-stream", "value": CANARY})
    assert stored.status_code == 201, stored.text
    node, port = start_node(), free_port()
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 1), 20, "the first revision")
    store(cp, set_id, second, first=False)
    cp.publish(set_id, refs_document(node, port, echo))
    wait_for(lambda: converged(cp, set_id, 2), 20, "the second revision")
    assert served_serial(port, ca) == serial_of(second)

    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        audit = "\n".join(str(row[0]) for row in conn.execute("SELECT details::text FROM audit_log"))
        ciphertexts = b"".join(bytes(row[0]) for row in conn.execute("SELECT ciphertext FROM secret_versions"))
    texts: dict[str, bytes] = {
        "audit_log": audit.encode(),
        "secret_versions": ciphertexts,
        "api log": (tmp_path / "api.stderr").read_bytes(),
        "distributor log": (tmp_path / "distributor.stderr").read_bytes(),
        "node log": node.log_path.read_bytes(),
        "node status": json.dumps(node.status()).encode(),
        "node metrics": node.metrics().encode(),
        "nodes api": json.dumps(cp.nodes(set_id)).encode(),
        "secrets api": cp.call("GET", f"/deployment-sets/{set_id}/secrets").content,
    }
    for path in node.cache_dir.iterdir():
        if path.is_file():
            texts[f"cache {path.name}"] = path.read_bytes()
    keys = needles(first.key_file, second.key_file)
    assert len(keys) >= 4, "the key files were not read"
    everything = {**keys, "canary": CANARY.encode()}
    assert found_in(texts, everything) == set()
    # The scan can fail: the same search finds a key line and the canary planted in a copy of a log.
    planted = dict(texts)
    planted["planted"] = first.key_file.read_bytes() + second.key_file.read_bytes() + CANARY.encode()
    assert {name.split(": ")[1] for name in found_in({"planted": planted["planted"]}, everything)} == set(everything)


# --- the fake control plane: what the node checks in a bundle ------------------------------------


def test_the_node_checks_references_against_the_bundle_it_was_sent(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    tls = ca.issue("listener", ["127.0.0.1"])
    cert, key = material("edge-cert", tls.cert_file.read_bytes()), material("edge-key", tls.key_file.read_bytes())
    port = free_port()
    data = json.dumps(refs_document(node, port, echo)).encode()
    assert plane().hello().node_id == "edge-1"

    assert apply(plane(), data, 1).errors[0].code == "SECRET_MISSING"
    extra = material("unused", b"fake-unused-value", media_type="application/octet-stream")
    assert apply(plane(), data, 1, secrets=(cert, key, extra)).errors[0].code == "SECRET_UNREFERENCED"
    accepted = apply(plane(), data, 1, secrets=(cert, key))
    assert accepted.status == ACK, accepted
    assert httpx.get(f"https://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5, verify=False).status_code == 200

    # The same id and version with other bytes is a different secret under an old name. The certificate is
    # the one that changes: one more newline keeps it a valid chain for the same key, so no check but the
    # reuse check can refuse the bundle.
    changed = json.dumps(refs_document(node, port, echo, name="refs-2")).encode()
    reused = material("edge-cert", tls.cert_file.read_bytes() + b"\n")
    assert apply(plane(), changed, 2, secrets=(reused, key)).errors[0].code == "SECRET_REUSED"
    assert node.status()["managed"]["active"]["generation"] == 1


def test_the_node_refuses_a_damaged_bundle_before_it_applies_anything(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    tls = ca.issue("listener", ["127.0.0.1"])
    cert, key = material("edge-cert", tls.cert_file.read_bytes()), material("edge-key", tls.key_file.read_bytes())
    data = json.dumps(refs_document(node, free_port(), echo)).encode()
    assert plane().hello().node_id == "edge-1"
    broken = material("edge-key", tls.key_file.read_bytes())
    broken.sha256 = b"\x00" * 32
    assert apply(plane(), data, 1, secrets=(cert, broken)).errors[0].code == "SECRET_DIGEST_MISMATCH"
    assert apply(plane(), data, 1, secrets=(cert, key), secrets_sha256=b"\x01" * 32).errors[0].code == "SECRETS_DIGEST_MISMATCH"
    big = material("big", b"x" * (1024 * 1024 + 1), media_type="application/octet-stream")
    assert apply(plane(), data, 1, secrets=(cert, key, big)).errors[0].code == "SECRET_TOO_LARGE"
    assert node.status()["managed"]["state"] == "waiting_for_snapshot"
```

- [ ] **Step 4: Run**

```
cargo build --release --locked -p gatewayd
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_secret_bundle.py tests/integration/test_fencing.py tests/integration/test_secret_bootstrap.py
```

Expected: PASS (these need PostgreSQL 17 and a built `gatewayd`; set `GATEWAY_CONTROL_TEST_DSN` and `GATEWAYD_BIN` or `ZAAF_GATEWAYD` as `control-plane.yml` does). If `test_a_listener_serves_the_certificate...` fails on the second publish with a `RESTART_REQUIRED` NACK, spike S1 chose Fallback B: stop and read the Fallback B section of Task 9.

- [ ] **Step 5: CI wiring**

`.github/workflows/rust.yml`: in the `pytest tests/integration` command, add `--ignore=tests/integration/test_secret_bundle.py` to the ignore list (the file needs PostgreSQL, like `test_distribution.py`; the managed-mode files run in `control-plane.yml`). Nothing else changes there: the node-side tests of Tasks 1, 4 to 11 run on both architectures through `cargo test --workspace --locked`.

`.github/workflows/control-plane.yml`: add `tests/integration/test_secret_bundle.py` to the file list of the step `End-to-end managed-mode tests`, which becomes:

```yaml
          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
            tests/integration/test_rollout.py tests/integration/test_cp_outage.py tests/integration/test_secret_bootstrap.py \
            tests/integration/test_secret_bundle.py
```

The new control-plane test files of Tasks 3, 12 to 16 live in `python/control-plane/tests/`, which the step `Tests (PostgreSQL 17, real gatewayd)` already runs whole. The generated proto check of that job passes only when Task 4 committed the regenerated Python tree.

- [ ] **Step 6: Commit**

```
git add tests/integration .github/workflows
git commit -m "test: run a real node against secret bundles, rotation, a revoked version and the redaction canary"
```

---
### Task 19: Documentation, the evidence record and the release note

**Files:**
- Modify: `docs/OPERATIONS.md`, `docs/runbooks/managed.md`, `python/control-plane/README.md`, `README.md`
- Create: `docs/evidence/credentials-e2a/README.md`
- Modify: `docs/evidence/credentials-e2a/spikes.md` (the final outcome lines, if a spike was re-run)

**Interfaces:**
- Consumes: the behaviour of Tasks 1 to 18.
- Produces: operator-facing text for secrets, certificate references, the TLS floor, rotation and revocation; the table of names for the release notes; the evidence record of the slice.

- [ ] **Step 1: `docs/OPERATIONS.md`**

1. In the NACK code list of "ACK and NACK" (the line starting `  - envelope:`), replace `SECRETS_UNSUPPORTED` by `SECRETS_UNSUPPORTED` (a node without the `secret_bundle` capability), `SECRET_INVALID`, `SECRET_TOO_LARGE`, `SECRET_DIGEST_MISMATCH`, `SECRETS_DIGEST_MISMATCH`, and add a bullet after the `paths:` bullet:

```markdown
  - secrets: `SECRET_MISSING` (a reference names a secret that is not in the bundle, at the reference's pointer), `SECRET_UNREFERENCED` (the bundle holds a secret the document does not use), `SECRET_REUSED` (the same id and version as a secret the node already holds, with another digest). They are produced when the snapshot is applied, so the node keeps its active configuration.
```

2. In "Restart-required changes", change "TLS certificate or key path" to "TLS certificate or key path, or a change between a file path and a secret reference", and add the sentence: "A change of `certificate_ref` or `private_key_ref`, or a new version of the secret they name, is not restart-required: it takes effect for the next full TLS handshake."

3. Add this bullet after "Allowed roots":

```markdown
- **Secrets and listener certificates (E2a).** A listener's `tls` takes either `certificate_file` and `private_key_file`, or `certificate_ref` and `private_key_ref` (secret ids, `^[a-z][a-z0-9-]{0,62}$`); mixing the two is `INVALID_VALUE`. A referenced secret comes from the snapshot's bundle, which the distributor fills from the secrets of the deployment set (admin endpoints under `/deployment-sets/{id}/secrets`, values never returned). A node holds the values in memory only: they are not written to the disk cache, not logged, and not shown in `/v1/status`. A node that restarts while the control plane is down can therefore not serve a listener that uses references (its cached snapshot is NACKed `SECRET_MISSING` and it waits); use `certificate_file` and `private_key_file` where a listener must come up without the control plane. A new certificate replaces the old one for new connections without a restart; a connection that resumes a TLS session keeps the certificate of the session until the session ends. The expiry gauge `gatewayd_listener_certificate_not_after_seconds` follows the served certificate. Requires `secret_bundle`, which a managed node lists in `/v1/status` and its Hello (a standalone node does not).
- **TLS floor of the control stream (E2a).** From this release a managed node connects to the distributor with TLS 1.3 as its minimum (it was 1.2). Upgrade the control plane and its TLS terminator before the nodes: a node of this release cannot talk to a distributor, or a proxy in front of it, that offers only TLS 1.2. Nodes of an older release keep working against a TLS 1.3 server.
```

4. Statements that say a certificate change always needs a restart become wrong and are changed in the same commit (find them with `grep -n "restart" docs/OPERATIONS.md | grep -i "certificate\|TLS"`; at the time of writing lines 18, 77, 319, 389, 411 and 470):
   - line 18 ("Replacing a listener certificate or key requires a restart; a reload does not notice changed contents at an unchanged path"): add "for `certificate_file` and `private_key_file`; a listener that uses `certificate_ref` and `private_key_ref` takes a new secret version without a restart";
   - lines 77 and 411 (the expiry gauge "Read once from the first generation's certificate files ... not at scrape time"): the sample of a listener that uses references is read from the served certificate at scrape time; files are still read once;
   - line 319 (restart-required list) and line 389 (the "Restart-required changes" bullet): "TLS certificate or key path" is restart-required only for the file form, and a change between the file form and the reference form is restart-required;
   - line 470 ("Restart-only changes: certificate rotation, ..."): "certificate rotation of listeners that use files".
   If spike S1 recorded FAIL (Fallback B), none of these lines changes except that the reference form is also restart-required, and the runbook says "rotate a listener certificate by restarting each node: the restarted node takes the newest revision as its first snapshot; the distributor's publish of the new version is NACKed `RESTART_REQUIRED` and the rollout halts, which is expected".
5. Process hardening: the metrics rows (line 81, line 460) stay as they are. The test of Task 10 (`harden::tests`) asserts on Linux that a node that has cleared its dumpable flag can still read `/proc/self/fd`, which is all `process_open_fds` needs. Only if that test fails on the Linux runner, add to the `process_open_fds` row and to line 460: "a node that has cleared its dumpable flag may not report this gauge".
6. In "Known limitations" add:

```markdown
- Secret values live in process memory on the node, the distributor and the control plane. The node clears its copy when it is dropped; the transport buffers it was read from and the Python processes cannot be wiped, and `mlock` is not used. `LimitCORE=0` in the units and a cleared dumpable flag keep core files from holding them; use encrypted or no swap on these hosts.
```

- [ ] **Step 2: `docs/runbooks/managed.md`**

Add a section before "## 15. curl reference" and renumber nothing (call it "## 14a. Secrets and key rotation"; the existing numbers are cited elsewhere):

```markdown
## 14a. Secrets and key rotation

Prerequisites: the `secrets` section of the control-plane configuration (a key-encryption key file, 32 random bytes, mode 0600, owned by the control-plane user), `gateway-control` and `gateway-distributor` restarted with it. Without the section, the secret endpoints answer 503 `secrets_not_configured`. Example units with core dumps off are in `deploy/vm/gateway-control.service` and `deploy/vm/gateway-distributor.service`.

- **Store a certificate and key.** As an admin, `POST $API/deployment-sets/$SET/secrets` with `{"id":"edge-cert","kind":"tls_certificate","value":"<PEM text>"}` and the same for `edge-key` with kind `tls_private_key`. The answer lists the versions and the first 8 hex digits of each value's SHA-256, never the value. `kind` is checked (the PEM must parse; a key must not be encrypted). Limits: 1 MiB (1,048,576 bytes) per value, 256 secrets per set, 100 versions per secret, 64 secrets and 3 MiB in total per revision (the node's limits: a publish over them answers 422 `secrets_too_large`); `GET .../secrets` lists the newest 20 versions of each secret and a `versions_total`.
- **Use them.** In the draft, set the listener's `tls` to `{"certificate_ref":"edge-cert","private_key_ref":"edge-key"}`. Publish as usual: the revision pins the highest version of each referenced secret that is neither retired nor revoked, and a publish whose only change is a newer version is a new generation (the answer's `generation` rises and the document hash stays).
- **Rotate a certificate.** Add a version (`POST .../secrets/edge-cert/versions`, then the key), publish the same document again. Nodes apply it without a restart and answer ACK; `GET .../nodes` shows the new generation. A rollout with canary nodes soaks it like any other change.
- **Revoke.** `POST .../secrets/edge-key/versions/1/revoke`. The distributor then does not send a revision that pins that version: each affected node stays on what it runs and `GET .../nodes` shows `held_reason: "secret_revoked"`; a rollout whose target pins it is not promoted (a forced promote answers 409 `secret_revoked`), and a rollback to a revision that pins it answers 422 `secret_unavailable` with `SECRET_REVOKED` at `/secrets/<id>`. Publish a revision with a newer version to move the nodes on. Revoking does not stop a node that already serves the old key, and a TLS session that resumed with it keeps it until the session ends: after a leak, publish a revision with a new version and restart each node (a restarted node starts with no sessions and takes the newest revision as its first snapshot). A publish that references a secret whose every usable version is revoked answers 422 `secret_unavailable` with `SECRET_REVOKED` at the reference; one with no such secret or only retired versions gets `SECRET_MISSING`. `held_reason` can also be `secret_provider_missing` (the distributor has no `secrets` section), `secret_unavailable` (a stored value does not open: a wrong or missing key file) or `tls_version` (the node's stream is not TLS 1.3: upgrade the node, or its build is older than this release; revisions without secrets are still sent to it).
- **Retire** (`.../retire`) only stops new publishes from pinning a version; revisions that already pin it still send it. Retiring the newest version makes the next publish pin the next older version that is neither retired nor revoked, so retire an old version, not the current one.
- **Rotate the key-encryption key.**
  1. Create a new 32-byte key file (mode 0600, owned by the control-plane user), kept apart from database backups.
  2. Add it under `secrets.keks` and set `secrets.active` to it, keeping the old key listed. Restart `gateway-control serve` and `gateway-control distributor`.
  3. `gateway-control rewrap-secrets --config FILE --dry-run`, then without `--dry-run`. Exit 0 with `failed: 0` means every stored version is under the new key; exit 1 means some version names a key that is not configured.
  4. Run it with `--dry-run` once more: `would rewrap: 0`.
  5. Remove the old key from `secrets.keks` only when no database backup taken before step 3 has to be restorable with it, then restart both processes.
- **Back up the key file** apart from the database: a restored database without its key holds values nobody can open. The control plane checks the key file (a regular file, not a symbolic link, mode 0600 or 0400, owned by its user, 32 bytes) but not the directory around it: keep that directory writable by its user only.
- **A restart after a key leak needs the control plane.** A restarted node serves a listener that uses references only after the control plane has sent it the bundle again; with the control plane unreachable it keeps waiting. Plan the restart for a time when the distributor is up, or serve that listener from files.
- **Swap and core files.** Use encrypted or no swap on the control-plane, distributor and node hosts. The shipped units set `LimitCORE=0`.
```

- [ ] **Step 3: `python/control-plane/README.md`**

Add a section "## Secrets (E2a)" after "## Rollback" with: the `secrets` configuration object (example above), the six endpoints with their roles (all admin) and status codes (201 create and add version, 200 list, retire, revoke, 204 delete, 409 `secret_exists`, `secret_in_use` on delete of a pinned secret, 422 `secret_invalid`, 503 `secrets_not_configured`), the 422 `secret_unavailable` (publish and rollback; `SECRET_REVOKED` or `SECRET_MISSING` per reference), the 409 `secret_limit` and `secret_revoked` (forced promote of a rollout whose target pins a revoked version) problems, the 422 `secret_too_large` and `secrets_too_large` problems, the audit actions `secret.create`, `secret.version`, `secret.retire`, `secret.revoke`, `secret.delete`, `secret.pin` and the `held_reason` field of the nodes view. Use the same wording as the endpoints of Task 13.

- [ ] **Step 4: `README.md`**

In the table row that begins "Distribution and node enrollment (C2)", leave it unchanged. Add a new row after the row that begins "Rollout and offline behavior (C3)":

```markdown
| Secrets for managed nodes (E2a): write-only secrets per deployment set, stored encrypted in PostgreSQL under a key-encryption key file, pinned by each revision, sent to nodes in the snapshot over TLS 1.3 and kept in node memory only; listener `tls.certificate_ref` and `tls.private_key_ref` take a certificate and key from the bundle, and a new version replaces them without a restart; a revoked version is not sent. See [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) | Implemented (E2a) |
```

- [ ] **Step 5: The evidence record and the table of names**

Create `docs/evidence/credentials-e2a/README.md`:

```markdown
# E2a: secret transport and listener certificates from references

What was run for this slice, where the outputs are, and what was not run.

| Check | Command | Result |
|---|---|---|
| Spikes S1 to S3 | `cargo test -p gateway-runtime --test cert_callback`, `pytest python/control-plane/tests/test_e2a_assumptions.py -s` | see `spikes.md` |
| Node-side tests, both architectures | `cargo test --workspace --locked` (the `Rust` workflow, amd64 and arm64) | |
| Dependency guard | `scripts/check-tls-backend.sh` | |
| Control plane tests | `pytest -q` in `python/control-plane` (PostgreSQL 17, amd64 only) | |
| End to end with a real node | `pytest tests/integration/test_secret_bundle.py` (amd64 only: it needs PostgreSQL) | |
| Unit hardening lines | `deploy/tests/units-hardening.sh` | |
| Redaction canary | the canary tests of Tasks 4, 10 and 18 | |

Names added by this slice (for the release notes):

| Kind | Names |
|---|---|
| Capability | `secret_bundle` (managed nodes only) |
| NACK codes | `SECRET_INVALID`, `SECRET_TOO_LARGE`, `SECRET_DIGEST_MISMATCH`, `SECRETS_DIGEST_MISMATCH`, `SECRET_MISSING`, `SECRET_UNREFERENCED`, `SECRET_REUSED` |
| Proto field | `Snapshot.secrets_sha256 = 9` |
| Configuration | `tls.certificate_ref`, `tls.private_key_ref` |
| Control-plane configuration | `secrets.keks`, `secrets.active` |
| Command | `gateway-control rewrap-secrets` |
| API | `/deployment-sets/{id}/secrets...`, `held_reason` in the nodes view (`secret_revoked`, `secret_provider_missing`, `secret_unavailable`, `tls_version`), problems `secret_unavailable`, `secret_revoked`, `secrets_not_configured`, `secret_limit`, `secret_too_large`, `secrets_too_large` |
| Process | `gateway_control.harden` (dumpable flag of the Python processes), `harden_failed` (node) and `dumpable_not_cleared` (control plane) log events |

The results column is filled in by the person who runs the checks, with the date and the commit.
```

- [ ] **Step 6: Run the doc checks**

```
grep -n "SECRET_MISSING\|secret_bundle" docs/OPERATIONS.md docs/runbooks/managed.md | head
scripts/check-tls-backend.sh
```

Expected: the grep shows the new text; the script prints its usual success line. Search the changed documents for a stale statement: `grep -n "SECRETS_UNSUPPORTED" docs/OPERATIONS.md` must show the code only in the list, and in no sentence that says a node refuses all secrets.

- [ ] **Step 7: Commit**

```
git add docs README.md python/control-plane/README.md
git commit -m "docs: describe secrets, certificate references, the TLS floor and key rotation for managed nodes"
```

---
## What K1 needs from E2a (acceptance criteria)

The Kubernetes controller (K1) is the next consumer of this slice. E2a is complete for K1 when every line below can be shown by a test or a command, not by reading code:

| # | K1 needs | Shown by |
|---|---|---|
| 1 | `Snapshot.secrets` and `Snapshot.secrets_sha256` exist in both generated proto trees, and a provider other than the managed one can fill them | Task 4 tests; `SecretProvider` (Task 15) has three methods and no PostgreSQL type in its signature except `Connection`, which a Kubernetes provider ignores |
| 2 | `SetSnapshot.message()` builds the bundle from pins and an `open_value` callback | `test_secret_provider.py` (Task 15) |
| 3 | The node lists `secret_bundle`, and the distributor requires it for a document that references a secret | Tasks 8 and 15 tests, `test_distribution.py` names test |
| 4 | The node's bundle checks and NACK codes are the contract K1 reports in `Programmed` and `Accepted` conditions | the table of codes in `docs/evidence/credentials-e2a/README.md`, Task 6 vector, Task 18 scenarios |
| 5 | A listener with `certificate_ref` and `private_key_ref` serves the certificate from the bundle and a new version replaces it without a restart | Task 9 tests, Task 18 rotation scenario (or the recorded restart fallback of spike S1) |
| 6 | Secret values are held in memory only and never reach a log, a status, a cache or an error | Tasks 4, 10 and 18 canaries |
| 7 | `unavailable_capabilities(…, Mode)` exists, so a source without a standalone capability list does not report `secret_bundle` as available where it is not | Task 8 tests |
| 8 | A source kind `kubernetes:<set_id>` can be added to the envelope without changing the bundle checks | Task 6 (the checks do not read the source id except for fencing) |
| 9 | The `Secret` and `SecretBundle` types are importable by the runtime without the distribution crate | Task 5 (`gateway-config`) |

## Slices after E2a (outline)

Each slice below gets its own detailed plan, written when the slice before it has merged, with its own spikes and its own review. The lists are the tasks that plan will detail; their order is the order of work inside the slice. Where a slice says "baseline", the first task measures the current behaviour before any change, and later tasks compare to it.

### E2b1: identity and authorization

Depends on: nothing (it can start before E2a merges, with the test-only mounted verifier key the spec describes).

1. Spike: the identity struct crosses the request path without a measurable cost (baseline of `tests/performance`).
2. `Identity` struct and method-qualified consumers in `gateway-runtime`; `jwt` policy `identity.*` extraction.
3. `authorization` policy (`allow_any_authenticated`, rules by consumer, method and route) in `gateway-config`: schema, structure check, compiled form, capability `authorization`, console contract.
4. Normalised `x-zaaf-auth` strip and forward on every upstream request; rate-limit key `consumer`.
5. Capability `jwt_identity`; `POLICY_KINDS` and the regenerated contract.
6. Integration: `test_authorization.py`, `test_identity_headers.py`; plan box 4; docs.

### E2b2: API keys and the credential channel

Depends on: E2a and E2b1. Meets K1a as the spec's "where E2b2 and K1a meet" says.

1. Baseline run of fan-out and resync on the current distributor (the numbers the later tasks must keep).
2. Migration `0005`, credential tables and `credential_changes`; the credential API; audit and log extensions.
3. `api_key` policy in `gateway-config`; capabilities `api_key` and `credential_sets`.
4. The credential channel: proto messages (`CredentialSet`, `CredentialDelta`, `CredentialSetStatus`, `CredentialApplyResult`), distributor consumer, delta and full set, flow control, beacon.
5. Node registry of verifiers, persisted fence file, freshness and `stale_grace_seconds`; node credential status.
6. Integration: `test_api_key.py`, `test_credential_distribution.py`, fan-out and resync measurements, canary; plan boxes 1 and 6; docs.

### E2c: token profiles and introspection

Depends on: E2a and E2b1.

0. **Hard prerequisite, before any `client_secret` is used:** the digest of a secret value is a plain SHA-256 in the node's bundle contract (`SecretMaterial.sha256`, `secrets_sha256`, the K1 ledger) and in `secret_versions.sha256`, so a person who can read the database can test guesses against a low-entropy client secret offline. E2a limits the exposure (a `client_secret` of at least 16 bytes, no digest prefix in the API) but does not remove it. E2c decides, with the owner, one of: send a keyed digest for this kind (the key is held by the control plane and the node and is part of the wire contract, so K1 follows it), keep the plain digest and require the entropy of a generated secret (a documented minimum and a generator in the console), or leave the digest out of the database for this kind. No E2c task uses the kind until that is recorded.
1. Spike: the async I/O step in the request path of `gateway-runtime` (what Pingora allows between route match and upstream).
2. JWT `token_profile` and `required_claims`.
3. `introspection` policy, miss limiter, client secret from a secret reference; capability `introspection`.
4. `ADMIN_AUDIENCE_REUSE` check.
5. Integration: `test_introspection.py`; plan box 3; docs.

### E2d: client certificates

Depends on: E2b1; the dynamic key-set form after E2a and E2b2.

1. Spike: what Pingora's TLS acceptor exposes of the verified client certificate and of CA reload (the certificate callback of E2a is reused).
2. `client_auth` listener setting and `client_cert` policy, static form: schema, structure, compiled form, capabilities `client_auth` and `client_cert`.
3. Per-request certificate expiry, trust-bundle generation and deny list, resumption settings, CA hot reload or the restart path.
4. Dynamic form: `ca_ref` and key sets from the credential channel.
5. Integration: `test_client_cert.py`; plan box 5; docs.

## CI jobs

| Job | State | What this plan puts in it |
|---|---|---|
| `Rust` (`verify`, amd64 and arm64) | existing | `cargo test --workspace --locked` runs every node-side test of Tasks 1, 4 to 11 on both architectures; the end-to-end step of the job ignores `test_secret_bundle.py` |
| `Control plane` (`control-plane.yml`, amd64, PostgreSQL 17) | existing | the control-plane tests of Tasks 3, 12 to 16 (the whole `python/control-plane/tests` directory), the generated-proto drift check, and `test_secret_bundle.py` in the managed-mode end-to-end step |
| `Package` (`package.yml`) | existing, one new step | `deploy/tests/units-hardening.sh` (Task 17) |
| `check-tls-backend.sh` | existing script | run in Task 2 and Task 19; no new dependency is added by the default decisions |
| A dependency-baseline comparison | does not exist | the repository has no `dependency-baseline.json`; this plan adds none and compares `Cargo.lock` by hand in Task 2 |
| arm64 PostgreSQL job | does not exist | not added (P14): the arm64 node-side tests run in `Rust`; the end-to-end tests with PostgreSQL stay amd64 |

## What this plan could not verify

This plan was written by reading the repository at the commit named in the header. Most of its code was not compiled or run. What was, in a scratch copy of the repository outside the tree (Pingora 0.9.1, openssl 0.10.82, `cargo test` and `cargo clippy -D warnings`, on macOS), with the parts that need the other tasks replaced by minimal stand-ins:

- the three tests of spike S1 (Task 1) and the certificate cell of Task 9 without `stage`: `LeafMaterial::from_pems` with the file wording and the reference wording, the two-certificate chain served whole, a TLS 1.2 client, the redaction of `Debug`, and the swap between two handshakes: 9 tests pass, clippy clean. This run found two defects of the first version, both fixed in the text: a TLS 1.3 test client that closed the pipe before the server had finished (the server's handshake failed with a broken pipe), and a deprecated OpenSSL call that `-D warnings` refuses;
- the two tests of `secret_pins.rs` (Task 10), against stand-in types for `SecretBundle` and `ApplyFailure`;
- `harden.py` and its tests (Task 17; the Linux-only test was skipped on macOS) and the key-file reader of Task 12 with its checks (modes, owner, size, symbolic link, directory, and a named pipe at the path, which no longer blocks the open);
- `secret.rs` of Task 5 as a standalone crate (5 tests, clippy clean; the test of the drop counter fails when the call to `wipe` in `Drop` is removed);
- migration `0004_secrets.sql` of Task 12 applied to a PostgreSQL database after `0001` to `0003` (it applies; the `held_reason` check accepts `tls_version` and refuses another value);
- the reader of the negotiated TLS version (`PeerIdentity.tls_version`, Task 15 Step 8) against stubbed contexts, and a real grpcio 1.85.4 server with mutual TLS, whose auth context holds `ssl_tls_version` = `TLSv1.3` for a TLS 1.3 stream.

Not compiled or run: everything else, including `ListenerCerts::stage`, the reloader and `serve.rs` changes, `harden.rs` on Linux (it is `cfg(target_os = "linux")`), the migration, the control-plane endpoints, the distributor and the end-to-end tests.

- **Every other code block is unexecuted.** Names, signatures and file paths were read from the sources and checked with `grep`; a test or an implementation can still fail on the first run. The tasks say what to do then: stop at the first failing step and fix the plan's assumption, not the test.
- **The certificate callback in the real tree.** Spike S1 is the test that decides between the callback-based cell and Fallback B; it passed in the scratch copy, and it must be run in the repository (Task 1 Step 2) before Task 9 starts.
- **The distributor's TLS floor.** The pinned grpcio (1.85.4) was run with mutual TLS on macOS, by the re-review and again by the author: the server accepts a TLS 1.2 client, and `auth_context()` holds `ssl_tls_version` with `TLSv1.3` (or `TLSv1.2` for a client capped at 1.2). The plan therefore enforces D-D on the distributor by that key (Task 15 Step 8) and makes it an assertion of spike S3 (Task 3), to be run in the repository's own distributor and on Linux. The stubbed-stream tests and the real-stream test of Task 15 are not run.
- **`zeroize`** 1.9.1 is the wipe (spike S2 found it in the local registry); the in-tree volatile `wipe` helper is the fallback. That dropping a `Secret` or a bundle calls `wipe` over the whole value is tested with a counter inside `wipe` (Task 5); that the optimiser keeps the volatile writes, and that no other copy exists, cannot be proved by a test.
- **`prost-build`'s `skip_debug`** and the regeneration of both proto trees were not run; spike S2 does it on copies.
- **The console contract regeneration** (`pnpm gen:types`, `pnpm gen:validator`) was not run; its output is not known.
- **`gatewayd check`'s JSON** (the `warnings` array of Task 7) was designed from the existing output; the console server's reading of it was not checked and a console test may need the new field.
- **arm64.** No test was run on arm64. The volatile wipe, the certificate callback and the TLS tests are architecture independent by construction, not by observation.
- **A key rotation on a large database** (the batch size of `rewrap-secrets`) was not measured; a version is one small row.
- **TLS session resumption** behaviour of Pingora 0.9.1 with a callback (a resumed session skips the callback) was read in the OpenSSL documentation, not measured.
- **Spec 9.1 versus 9.4** disagree about private key files in managed mode (see P6 below); the plan follows 9.4.

## Spec conflicts and decisions for the owner

The defaults of the table "Decisions this plan takes by default" are decisions of this plan; those below are the ones that change behaviour an operator or the Kubernetes work will see, or that disagree with the spec. Each has the plan's recommendation.

| # | Question | Plan's default and recommendation |
|---|---|---|
| OD1 | The spec puts `Secret` and `SecretBundle` in `gateway-distribution`; `gateway-runtime` cannot depend on that crate and both need the type | Put them in `gateway-config` (P1). Recommended: accept; the alternative is a new crate for one file |
| OD2 | The empty-bundle digest wording in the spec is ambiguous | `secrets_sha256` is empty exactly when the bundle is empty (P3). Recommended: accept |
| OD3 | `SECRET_MISSING`, `SECRET_UNREFERENCED` need the parsed document, so they cannot run in `envelope::verify` | They run at apply time on the node (P4); the NACK carries the same codes at the reference's own pointer and `/secrets/<id>`, not the spec's `/secrets/<i>`. Recommended: accept |
| OD4 | Spec 9.1 says private keys must be references in managed mode, 9.4 and conflict C-5 keep file paths | File paths stay allowed (P6): nothing that works today is rejected, and a node that must restart without the control plane needs files. A managed node logs the warning `TLS_KEY_FILE_IN_MANAGED_MODE` at `/spec/listeners/<i>/tls/private_key_file` when it applies a snapshot with such a listener (Task 8), so the weaker option is visible in the log. Recommended: accept; revisit when a node-local encrypted store exists |
| OD5 | A node that restarts during a control-plane outage cannot serve a listener that uses references (no secret persistence on nodes; its cached snapshot waits as `SECRET_MISSING`) | Accepted by the spec's "no persistence"; documented in OPERATIONS. Recommended: accept, and tell operators to use files for listeners that must survive an outage |
| OD6 | TLS session resumption skips the certificate callback: a resumed session keeps the old certificate until it ends | Accept and document. Recommended: accept; a leaked key is answered by publishing a new version and restarting each node (revoking alone does not end a running session; the runbook says so) |
| OD7 | The minimum TLS version of the control stream is TLS 1.3 on both sides (D-D, owner-approved) | Node: the connector's minimum is TLS 1.3 (Task 11). Distributor: grpcio has no minimum-version setting, so the server still completes a TLS 1.2 handshake; the distributor reads the negotiated version from the auth context key `ssl_tls_version` (asserted by spike S3 on the pinned grpcio) and does not send a snapshot with secret pins on a stream that is not `TLSv1.3`, nor on one whose version is unknown; `/nodes` shows `held_reason: tls_version`. A TLS 1.2 peer therefore never receives a private key, and still receives revisions without secrets. Recommended: accept, upgrade order control plane first. The plan stops and asks the owner only if the S3 assertion fails on a later grpcio (a node-only floor would be weaker than D-D) |
| OD8 | `zeroize` as a new dependency | Decided by spike S2: `zeroize` pinned `=1.9.1`; the in-tree volatile wipe (P2) stays as the fallback if the owner prefers no new dependency |
| OD9 | `secret_bundle` is not one of the 19 standalone capability names | Separate managed-only constant (P5). Recommended: accept |
| OD10 | Hold-back semantics for a revoked version | Not sent, node stays on what it runs, `held_reason` (`secret_revoked`; also `secret_provider_missing` and `secret_unavailable` for a distributor without keys or a value that does not open, and `tls_version` for a stream below TLS 1.3), no promotion, rollback refused (P12). Recommended: accept; an automatic rollback is not done because it would change what is served without a person |
| OD11 | Publish pinning rule | Highest version that is neither retired nor revoked, taken under a shared lock on the secret rows so a concurrent revoke cannot slip in; a rollback re-pins the source revision's versions and refuses a revoked one. Two hazards stay with the operator: retiring a version does not stop a revision that pins it from being sent, and a certificate and key whose newest versions were added at different times can be pinned as a mismatched pair (the node refuses it with `TLS_INVALID`, which is permanent, so the rollout halts); add both versions before publishing. A publish-time check that the pinned certificate matches the pinned key needs the distributor's key and is left to E2b/E2c. Recommended: accept |
| OD12 | Two existing integration tests change their expected NACK code from `SECRETS_UNSUPPORTED` to `SECRET_UNREFERENCED` (P15) | Recommended: accept; the old code is still covered by a unit test of a node without the capability |
| OD13 | No arm64 PostgreSQL job (P14) | Recommended: accept; the arm64 node-side tests are the part that depends on the architecture |
| OD14 | Secret value API format: a JSON string holding PEM text, at most 1 MiB, kinds `tls_private_key`, `tls_certificate`, `ca_bundle`, `client_secret` | The kind `client_secret` is stored and sent but nothing consumes it before E2c; its value must be at least 16 bytes and the listing shows no digest prefix for it, because the stored digest is a plain SHA-256 (the node's contract and the K1 ledger's) and a database reader could use it to confirm a guess of a short secret. A keyed digest cannot be added without changing that contract: E2c must decide it before it uses the kind (hard prerequisite in the E2c outline). Recommended: accept; binary secrets are not needed before E2c |
| OD15 | Deleting a pinned secret is refused (409 `secret_in_use`); deleting an unpinned one removes its versions | Because pins are append-only and point at the versions with a restricting key, a secret that any revision ever pinned can never be deleted, and there is no purge job; a leaked key is revoked, not deleted. The same fact is what keeps a node from ever seeing an id and version reused with other content (Task 13). The ciphertext (and the wrapped data key) of a revoked version therefore stays in the database, and in every backup, for ever; spec 9.6 expects ciphertext to be purged after a retention time. Recommended: accept for E2a, and record a follow-up: a later step "erase value" that clears `ciphertext` and `wrapped_key` of versions that are revoked (or retired and unpinned by every retained revision) after the retention window, keeping the row and its digest, which is all the node-reuse rule needs; it needs a controlled exception in the immutability trigger and a CHECK that allows the cleared form. A purge of pins of old revisions is a separate decision |
| OD16 | The control-plane and distributor units are examples, not installed by `install.sh` and not packaged by `deploy/package.sh` | Recommended: accept; an installer for the control plane is a separate task |
| OD17 | The repository has no dependency-baseline file | Nothing to compare; `Cargo.lock` is reviewed by hand in Task 2. Recommended: add the baseline as its own change before E2b2 |
| OD18 | The spec asks for a shared required-capabilities vector read by Rust and Python | Not created in E2a (P18): one rule exists. Recommended: accept; E2b1 creates it with its second rule |
| OD19 | A publish or rollback that pins a secret with only revoked versions: which code and status | Spec 9.6 says 422 at the publish preflight and the same code for a rollback, and the plan follows it: 422 `secret_unavailable` with one error per reference, `SECRET_REVOKED` or `SECRET_MISSING`, the same body for publish and rollback (the family of `revision_invalid`, 422). A forced promote of a rollout whose target pins a revoked version stays 409 `secret_revoked`, because it is a state conflict of the rollout, not a problem of the request. Recommended: accept; no owner action |
| OD20 | The dumpable flag in the Python processes (spec D-I asks for it, the default plan of the first draft did not build it) | Built (P20): `harden.py`, one call in `cli.main`. Recommended: accept; alternative is to rely on `LimitCORE=0` alone and say so. Resolved by the plan, no owner action needed unless the alternative is wanted |
| OD21 | Limits the spec does not state: 256 secrets per set, 100 versions per secret, listing of the newest 20 versions (P19) | Recommended: accept; they bound the table and the response, and a set that needs more is a design discussion. **Needs the owner if a larger set is expected** |

## Review findings not applied

This section lists every Minor finding of the three reviews (A, B and the re-review, R) that is still not applied, or only in part; every Blocker and Important finding was applied. Each has its reason.

| Review | Finding | Why it was not applied |
|---|---|---|
| A-M5 | `register` runs inside `prepare_first` before later steps that can fail | Moving the registration after the whole first generation is prepared changes the shape of `serve::prepare_first`; a failed first attempt leaves one parsed key of a snapshot that never served in a process that is exiting or retrying, and the next attempt replaces it |
| A-M7 | The K1 design file is absent and `Mode` has no Kubernetes variant | The K1 file belongs to the K1 work; K1 decides whether it adds a third variant, and Task 8's `Mode` is an enum a variant can be added to without touching any caller that matches with a wildcard |
| A-M9 (part) | S3 test should set ALPN `h2` | The spike S3 handshake exists to read the TLS version and the auth context; ALPN is covered end to end in Task 18 against a listener built with a certificate callback |
| B-M3 | Trigger on `secret_versions`: dedicated function for the rewrap path | The trigger allows exactly the key wrapping, `retired_at`, `revoked_at` and `revoked_by` to change, on purpose, and Task 12's migration test already shows that a plain `UPDATE` of `ciphertext` or `sha256` fails |
| B-M5 (part) | Unsalted `sha256` of a low-entropy `client_secret` is stored | Applied in E2a: a `client_secret` of at least 16 bytes, no digest prefix in the API (OD14). Not applied: a salted or keyed digest, because the digest is the wire contract with the node (`SECRET_DIGEST_MISMATCH`) and the K1 ledger and no consumer exists before E2c; the E2c outline carries the decision as a hard prerequisite |
| B-M7 | Publish does not check the kind of the secret a reference names, or that certificate and key belong together | A kind check needs a new publish error code and a decision of its own; the pair hazard is stated under OD11 and the node refuses a mismatch with `TLS_INVALID` before anything is served |
| B-M9 | `check_form` accepts extra PEM blocks | A key file with trailing certificates is a form some operators use; the node's own chain check is the authority, and a test either way would be a policy decision |
| B-M10 | Test that `secret.create` details hold nothing but allow-listed keys | `audit.DETAIL_KEYS` is an allow-list of the keys a detail may have, and the test of the audit rows already searches the details for PEM text |
| B-M11 | A Python canary that `repr()` of a protobuf `SecretMaterial` never reaches a log | The Python code never logs a message object, and `logs.FIELDS` is an allow-list that raises on any other field; Task 18's scan of both service logs covers the real path |
| B-M12 | `hmac.compare_digest` for the digest comparison | Considered and not needed: the digest is derived from a value the caller already holds |
| B-M16 | `logs.FIELDS` additions in the same task as their first use | The fields are added in Task 13 and first used in Task 15, which land in the same slice with no merge between them; nothing fails in between |
| B-M19 | `systemd-analyze verify` in `units-hardening.sh` | The example units name binaries and directories that do not exist on a CI runner, so the tool reports errors that are not defects; the script checks the hardening lines, which is its purpose |
| B-M20 | The canary scan omits `gatewayd explain`, `gatewayd check` output and admin-socket replies | Those commands read a configuration document, which holds secret ids and never a value; the node's secrets exist only in the managed process, which Task 18 scans through its log, status, metrics and cache |
| R-M8 | Retiring the newest version silently makes the next publish pin an older one | The runbook line of Task 19 says so, which is enough for E2a; a warning at retire time needs a rule of its own (which versions count as "in use") |

## Self-review

- Every requirement of the E2a row of the spec's slice table has a task: `Secret` type (5), envelope checks and digest (6), distributor fill through a provider (15), migration and endpoints (12, 13), KEK handling and re-wrap (12, 16), `certificate_ref`/`private_key_ref` and the certificate cell (7, 9), `secret_bundle` (8), hold-back (15), TLS floor (3, 11, 15), units (17), `Mode` argument (8), redaction canary (4, 10, 18), plan box 2 (18, 19).
- No task refers to another for code: each shows its own tests and implementation. Where a task changes lines of an existing file, the old and new text are both given.
- The types agree across tasks: `Secret`, `SecretEntry`, `SecretBundle` (Task 5) are the ones Tasks 6, 9, 10 use; `Pin`, `SealedPin`, `Sealed` (Tasks 12, 14, 15) are the ones the distributor and `rewrap` use; the digest function exists once in Rust (`secrets_digest`) and once in Python (`secrets_sha256`) and both are tested against `secrets-sha256-v1.json`.
