# ZAAF Gracia — E2: API credential lifecycle, identity integrations, client certificates and secret distribution (M2-extension)

Date: 2026-12-24. Status: design written without an interactive owner. Every open question has a recommended decision in §21; the ones that are genuine owner choices (security posture, scope, operational trade-off) are to be confirmed or overridden at the spec gate. No code was written. Statements about code were checked against `main` at e35ebdd; statements about libraries are split in §22 into read locally and still to be checked.
Builds on: V4 (JWT, JWKS, local rate limit), E1 (request order, protected headers, capability names), C1 (revision store, RBAC, audit), C2 (mTLS distribution, outbox consumer, fencing), C3 (staleness anchor, disk cache, `files.allowed_roots`). Sources: `docs/IMPLEMENTATION_PLAN.md` §1, §4 (C3), §8 E2, §11, `docs/PRD.md` FR-18, FR-31, FR-32, FR-33, FR-35, FR-43, FR-46, FR-47, FR-49, FR-50, NFR-02, NFR-03, NFR-05, NFR-08, NFR-12, NFR-15, `docs/ACCEPTANCE_MATRIX.md` rows FR-31, FR-32, FR-33, FR-35, FR-43, FR-49, `docs/TECHNICAL_DESIGN.md` §4, §7, §8, §11 (E2 paragraphs), `docs/adr/DECISIONS.md` ADR-004, ADR-005, ADR-011, `docs/OPERATIONS.md` (Access log, Managed mode, Known limitations), `docs/CAPABILITY_GAP_ANALYSIS.md` rows S4, `contracts/config/native-v1alpha1.schema.json`, `contracts/proto/gateway/control/v1/control.proto`, `crates/gateway-policy/src/{jwt,jwks,policy_set,decision,rate_limit}.rs`, `crates/gateway-config/src/{model,structure,compile,protected,error}.rs`, `crates/gateway-runtime/src/{proxy,policy_step,tls,restart,capability,jwks_refresh,snapshot}.rs`, `crates/gateway-distribution/src/{envelope,client,cache,staleness}.rs`, `crates/gateway-lua/src/input.rs`, `crates/gateway-telemetry/src/{observation,redaction}.rs`, `apps/gatewayd/src/serve.rs`, `python/control-plane/src/gateway_control/{audit,logs,rbac,settings,publish,validate}.py`, `python/control-plane/src/gateway_control/store/outbox.py`, `python/control-plane/src/gateway_control/distributor/{capabilities,plan_cache,sessions}.py`, the specs C1, C2, C3 and E1, and the Kubernetes K1 design (`docs/design/specs/2026-12-24-kubernetes-k1-design.md`, in review when this was written; only its statements R5 and D11 about secrets are used).
Scope: one design, four slices (§18). **E2a** secret transport to nodes (`Snapshot.secrets`, listener certificates from references). **E2b** API keys, consumers, the credential-set channel, the identity model, `authorization` policy and header stripping. **E2c** JWT identity additions and opaque-token introspection. **E2d** downstream client certificates (mTLS). OAuth authorization servers, user databases, developer portals, usage plans and quotas (E7, E8), IAM-style identity (E10) and WAF (E12) are out (§19).

## 1. Goals and non-goals

Goals:

1. A gateway-issued **API key** credential with a complete lifecycle: shown once at creation, only a keyed verifier stored, tied to a consumer, always expiring, rotatable with an overlap, revocable, with a visible and bounded propagation delay to every node (FR-31).
2. **Bearer tokens from an identity provider**: JWT access tokens stay on the V4 path with stricter token-kind checks, opaque tokens are checked by introspection against a trusted endpoint, fail closed (FR-32). Admin sign-in (control-plane OIDC) stays separate; ID tokens and refresh tokens are never API credentials.
3. One **identity** per authenticated request (method, consumer, tenant, scopes, roles, a few allow-listed claims), a per-route **authorization** policy over it with default deny and deny precedence, and removal of client-supplied identity headers (FR-33).
4. **Downstream mTLS**: trust roots, chain checks, expiry, identity mapping, rotation and revocation with explicit long-lived connection behaviour, separate from the CP–DP stream and from upstream TLS (FR-35).
5. **Secret transport**: fill `Snapshot.secrets`, so that TLS private keys, the verifier key and introspection client secrets reach nodes over the existing mTLS stream, are verified by digest, live only in node memory and never appear in logs, metrics, status, cache or audit (plan E2 box 2, K1 risk R5, NFR-08).
6. Every new field is introduced the way the project rule requires: schema, IR, capability, validator, serializer and tests in the same task (§11).

Non-goals (each is a statement about this spec, not a promise for later):

- No OAuth/OIDC authorization server, no login, no refresh handling, no user password store for API users (plan E2 last box, PRD FR-32).
- No Basic or HMAC request signing (E6 study). No API key in a URL, cookie or body: header only.
- No ABAC, resource ACLs or domain authorization: scopes, roles and a few claims only (FR-33).
- No plans, subscriptions or quotas: E2 supplies the stable consumer id they bind to (FR-43), nothing more.
- No standalone (file-mode) or Kubernetes-native credential store in this spec. `api_key` and managed `client_cert` mappings need the control plane; standalone nodes refuse them visibly (§17).
- No per-request call to the control plane, ever. No revocation list fetched by OCSP/CRL on the request path (§8.5).
- No gateway-initiated injection of upstream credentials (README line "upstream credential injection belongs to E2" is corrected, §20 conflict C-3).

## 2. What exists today

| Fact | Where |
|---|---|
| One authenticator: RS256 JWT. `Identity { policy_id, subject }`. Order in a route: JWT first, then rate limits in listed order. | `crates/gateway-policy/src/policy_set.rs` (`PolicySet::evaluate`), `decision.rs` |
| JWT: single `Authorization: Bearer`, ≤ 8192 bytes, `typ` may be absent, `JWT` or `at+jwt`, `kid` required, issuer/audience from the policy, `exp` required, subject without control characters. No scope, role or claim is read. | `crates/gateway-policy/src/jwt.rs` |
| JWKS cache: monotonic freshness, one early refresh per 10 s on unknown `kid`, background fetch thread, never on the request path. | `jwks.rs`, `crates/gateway-runtime/src/jwks_refresh.rs` |
| A route binds at most one `jwt` policy and one `cors` policy; `jwt_subject` rate-limit key needs the JWT policy. | `crates/gateway-config/src/compile.rs` (`check_policy_binding`) |
| Rejections: 401 `unauthorized` (+ `WWW-Authenticate: Bearer`), 503 `jwks_unavailable`, 429. Policy outcomes `allowed`, `auth_rejected`, `rate_limited`, `ip_denied`, `unavailable`. | `decision.rs`, `crates/gateway-telemetry/src/observation.rs` |
| The `Authorization` header reaches the upstream unchanged after JWT validation; Lua/Python plugins never see `authorization`, `proxy-authorization`, `cookie`. | `tests/integration/test_policy.py` (`seen["authorization"]`), `crates/gateway-lua/src/input.rs` (`CREDENTIAL_HEADERS`) |
| Protected header list is fixed (16 names plus every `x-forwarded-*`), shared by Lua and route filters. | `crates/gateway-config/src/protected.rs` |
| Request order: client IP, route, `ip_access`, preflight, filters, JWT, rate limit, plugins. | `crates/gateway-runtime/src/proxy.rs` (`request_filter`), E1 §7 |
| Listener TLS is built once from two files at startup; any `tls` change is `RESTART_REQUIRED`. There is no client-certificate code on the listener. | `crates/gateway-runtime/src/tls.rs` (`listener_settings`), `restart.rs` (`listener_changes`) |
| `Snapshot.secrets` exists in the proto and is NACKed `SECRETS_UNSUPPORTED` whenever non-empty; the cache writes `secrets: Vec::new()`. `SecretMaterial` has `secret_id`, `version`, `media_type`, `value`, `sha256`. | `contracts/proto/gateway/control/v1/control.proto`, `crates/gateway-distribution/src/envelope.rs` (`verify`), `cache.rs` |
| Distribution limits: payload ≤ 4,194,304 bytes (`MAX_PAYLOAD_BYTES`), node decode cap 8 MiB (`DECODE_CAP`), distributor send cap 8 MiB and receive cap 256 KiB, one unacknowledged snapshot per stream, newest-only. | `envelope.rs`, `client.rs`, C2 §5.2, §7.1 |
| Staleness anchor: time of the last message from the control plane, persisted to `contact.v1`; the limit is per revision (≥ 1800 s). | `crates/gateway-distribution/src/staleness.rs`, C3 §10.6 |
| Outbox wake-up by `NOTIFY` plus a 5 s poll; publish-to-stream latency ≤ 2 s, ≤ 7 s without notifications; reconcile compares `(epoch, generation, sha)` of every cached set each pass. | C2 §7.3, `python/control-plane/src/gateway_control/store/outbox.py`, `distributor/plan_cache.py` |
| `unchanged()` makes a publish of the same bytes and the same staleness limit a no-op. | `python/control-plane/src/gateway_control/publish.py` |
| Admin roles `viewer < editor < publisher < admin`; audit rows with an allow-listed `details`; JSON logs with a fixed field list. | `rbac.py`, `settings.py` (`ROLES`), `audit.py` (`DETAIL_KEYS`), `logs.py` (`FIELDS`) |
| Control-plane admin OIDC has its own `issuer` and `audience`. | `python/control-plane/src/gateway_control/settings.py` (`OidcSettings`) |
| Node capability list is a fixed array (19 names) mirrored by `NAMES` in `capabilities.py`; `unavailable_capabilities()` is an empty refusal seam. | `apps/gatewayd/src/serve.rs` (`CAPABILITIES`), `distributor/capabilities.py`, `crates/gateway-runtime/src/capability.rs` |
| Dependencies: `openssl` 0.10.82, Pingora 0.9.1 (OpenSSL backend), `cryptography` 50.0.2 in the control plane. No `zeroize`, `secrecy` or `hmac` crate in `Cargo.lock`; `subtle` is present only transitively. systemd units set no `LimitCORE`. | `Cargo.toml`, `Cargo.lock`, `python/control-plane/pyproject.toml`, `deploy/vm/gatewayd-managed.service` |

## 3. Decisions in this spec

| Decision | Choice |
|---|---|
| Two kinds of secret material | **Config-bound secrets** (TLS keys, introspection client secret) travel in `Snapshot.secrets`, pinned per revision, rolled out and rolled back with it. **Credential state** (API key verifiers, revocations, client-certificate mappings) travels in a separate, independently versioned **credential set** message, outside revisions and rollouts (§5.2, §9.1). |
| API key | Server-generated 256-bit secret plus an 80-bit lookup id; only a keyed verifier (HMAC-SHA-256 under a per-key-set verifier key) is stored; mandatory expiry; header only (§4). |
| Where verification happens | On the node, against an in-memory verifier set pushed by the control plane. No per-request call to the control plane (§5.1). |
| Freshness | Each key set has `max_stale_seconds` (default 900, 60–86400) measured from the last credential-set message or beacon; past it the node refuses (`reject`, default) or serves the last set (`accept_last_known`, explicit) (§5.4). |
| Opaque tokens | Introspection (RFC 7662) against one trusted HTTPS endpoint, bounded cache, singleflight, deadline, fail closed with no stale-while-error (§6.3). |
| Authentication across methods | A route may bind several authenticators; every credential the client presents must verify, and at least one must be present; identity is the first in policy order (§7.2). |
| Authorization | New policy kind `authorization`: `require` (all conditions) and `deny` (any match), deny wins, over scopes, roles, a few claims, tenant and consumer (§7.4). |
| Identity headers | The reserved prefix `x-zaaf-auth-` is removed from every downstream request on every route; forwarded identity is opt-in per authentication policy (§7.5). |
| Client certificates | Listener `client_auth` (trust, depth, mode) plus policy `client_cert` (mapping by SAN URI, SAN DNS or SPKI pin); revocation by a distributed deny list of certificate fingerprints, not OCSP/CRL; identity re-checked on every request of a long-lived connection (§8). |
| Secrets at rest in the control plane | Envelope encryption with a key-encryption key held outside the database; values write-only through the API (§9.2). |
| Secrets on the node | Memory only, never in the disk cache; offline restart of HTTPS listeners keeps working through mounted files (§9.4). |

## 4. The API credential model

### 4.1 Kinds

| Kind | Issued by | Stored by the gateway | Verified by |
|---|---|---|---|
| API key | The control plane (E2b) | Verifier only, in the control-plane database and in node memory | Node, local verifier set (§5) |
| JWT access token | The identity provider | Nothing; JWKS public keys cached | Node, V4 path (§6.2) |
| Opaque access token | The identity provider | Nothing; a short in-memory result cache keyed by a keyed hash of the token | Node, introspection call (§6.3) |
| Client certificate | The operator's CA | Mapping rows and a deny list of fingerprints; no private key ever | Node, TLS handshake plus mapping (§8) |

Everything an identity provider issues (ID token, refresh token, authorization code, client secrets of end-user applications) is not an API credential and is never stored or accepted as one (FR-32).

### 4.2 API key format and verifier

Format (grammar, not an example): `zgk1` `_` `<lookup id>` `<secret>`, where the lookup id is 16 characters and the secret 52 characters, both RFC 4648 base32 without padding, upper case (`A-Z`, `2-7`), so the key is 73 characters. The fixed visible prefix makes leaked keys findable by secret scanners; the alphabet has no `.`, so a key is never mistaken for a three-part JWT. The lookup id carries 80 random bits and identifies the credential in consoles, logs and audit; the secret carries 256 random bits from the operating system's CSPRNG. Imported or customer-chosen keys are not supported, which is what makes the verifier below sufficient.

Verifier: `HMAC-SHA-256(verifier_key, "zaaf-api-key-v1" 0x00 lookup_id secret_bytes)`, 32 bytes. The label and the lookup id are inside the MAC for domain separation. `verifier_key` is 32 random bytes per key set, versioned (`vk_version`, an integer from 1), stored encrypted in the control plane (§9.2) and held in node memory only. Properties:

| Question | Answer |
|---|---|
| Why not a slow password hash? | The secret is 256 bits of randomness; guessing is infeasible at any speed. A work factor would be pure per-request CPU on the hot path (NFR-02: 1,000 req/s on 4 vCPU). No cost parameter exists; the "cost" is one HMAC over about 60 bytes, expected in the low microseconds (budget §13). |
| Why keyed, not plain SHA-256? | A leak of the database or a backup (verifiers only) is useless without the key, which lives outside the database. Write access to the database alone cannot mint a credential that nodes accept, because a forged verifier needs the key. A plain hash would give neither. |
| Salt? | Not needed for confidentiality (the secret is random per key). The lookup id inside the MAC gives per-credential separation. |
| Key rotation of `verifier_key` | New credentials use the newest `vk_version`; old versions are kept (and sent to nodes) while any unexpired credential uses them. Existing keys are not re-hashed (the raw secret is gone); they age out through expiry or rotation (§4.4). |
| Timing | Lookup by lookup id in a hash map (the id is not secret), MAC, then `openssl::memcmp::eq` (constant time). An unknown id compares against a fixed dummy verifier so that known and unknown ids cost the same. All failures return the same 401 and body; the closed reason is logged only. |
| Alternative | Unkeyed `SHA-256(label ‖ id ‖ secret)` is equally unguessable and has no key lifecycle. It loses the two properties above. Listed as D2 in §21. |

Parsing is strict before any lookup: exact length 73, the prefix, the alphabet, exactly one header value of that name (a duplicate is a 401, not "first wins"). The header name is configured per policy (default `x-api-key`), lower case, an HTTP token, not `authorization`, not in `PROTECTED_REQUEST_HEADERS`, not under `x-zaaf-auth-`.

### 4.3 Consumer and tenant scope

A **consumer** is the stable principal of a key set: `{id, tenant, description, scopes[], roles[]}`. `id` is a slug (`^[a-z][a-z0-9-]{0,62}$`, so it is never personal data by construction). Credentials belong to one consumer; rotating a credential never creates a consumer (FR-43). `tenant` is a slug that defaults to the deployment set's name until E7 introduces tenants and environments; the field exists now so that policies and logs do not change meaning later. Scope boundaries, in order of strength:

1. **Deployment set.** Verifier sets and `verifier_key`s are per deployment set and key set. A node only ever receives its own set's material; the distributor reads the set from `node_identities`, never from the message (C2 §7.2). A credential of set A is unknown to a node of set B because the id is absent, not because of a check.
2. **Key set.** A policy names exactly one key set. A key of key set `partners` is unknown to a route that binds `internal`.
3. **Tenant and consumer** conditions in `authorization` policies (§7.4): a route can require `tenants_any`; a key of another tenant is then authenticated but denied 403, which is the cross-tenant test of FR-33.

Limits per key set (sized so a whole set fits one message, §5.2): consumers ≤ 2,000; per consumer ≤ 16 scopes and ≤ 16 roles, each ≤ 64 bytes of visible ASCII without spaces, ≤ 1 KiB in total; credentials ≤ 20,000 including unexpired ones; active credentials per consumer ≤ 10.

### 4.4 Lifecycle

| Step | Behaviour |
|---|---|
| Create | Control-plane API returns the key once in the response (`201`, `Cache-Control: no-store`), after generating it in memory. The secret half is never written to the database, logs, audit, metrics or any cache. Losing the response means revoking and creating again. |
| Expiry | Mandatory. `expires_at` is required, at least 1 minute and at most `max_lifetime_days` of the key set (default 366, at most 1,830) ahead. Expiry is checked on the node against the wall clock on every request (nodes are assumed to run time synchronisation; a skewed node accepts keys until its own clock passes `expires_at`). |
| Rotate with overlap | One call creates a new credential for the same consumer and sets `expires_at` of the old one to `min(old.expires_at, now + overlap)`; `overlap_seconds` is 0 to 2,592,000 (30 days), default 86,400. Both keys verify during the overlap; both resolve to the same consumer. The new key is shown once. |
| Revoke | Immediate. The credential moves to a revoked tombstone `{lookup_id, until = original expires_at}` and leaves the active list. Revocation takes effect for new requests as soon as the node applies the new set (§5.3). |
| Tombstones | Kept in the set until the original `expires_at`, which mandatory expiry bounds (≤ 20,000). A node also remembers a tombstone it has seen until `until`, in memory only: if a later set (a restored database) lists the same id as active, the node refuses it and logs `credential_resurrected` (§5.5). |
| Disable consumer | Revokes nothing individually; the consumer is removed from the next set, so all its credentials fail with the same 401 as unknown keys. Re-enabling restores them (the verifiers stay in the database). |
| Delete consumer | Allowed only with no active credential; the id is not reused by the API (the audit trail keeps meaning). |

## 5. Where verification happens, distribution and failure behaviour

### 5.1 Options considered

| Option | Latency | CP outage (NFR-05) | Revocation | Verdict |
|---|---|---|---|---|
| A. Node-local verifier set pushed by the control plane | One HMAC, no I/O | Works until the freshness bound | Push latency (seconds) when connected; the freshness bound when partitioned | **Chosen** |
| B. Introspection call to the control plane per request | A network hop per request, or a cache that recreates A's staleness | Data path depends on the control plane | Cache TTL | Rejected: the control plane becomes a request-path dependency (ADR-001) |
| C. Verifiers inside every config snapshot | Same as A | Same as A | A new generation for every key event; canary soak and rollback semantics apply to revocation; 4 MiB payload cap | Rejected (§5.2) |

Opaque IdP tokens are the one case where B is right, because the identity provider, not the gateway, holds their state (§6.3).

### 5.2 The credential-set channel

Credential changes are not configuration revisions. Making each one a generation would put revocations behind the canary soak, make "rollback" able to resurrect revoked keys (TD §11 says rollback must not), and bloat revision history. So the control plane sends a **credential set** per key set on the same mTLS stream, with its own `(epoch, generation)`:

```
// additive in control.proto, within v1; field numbers chosen at implementation
ControlMessage.payload += CredentialSet credential_set;        // full set
ControlMessage.payload += CredentialSetStatus credential_status; // beacon
NodeMessage.payload    += CredentialApplyResult credential_result;

CredentialSet { key_set_id, kind (api_key | client_cert), epoch, generation, issued_at_unix,
                repeated Consumer consumers, repeated Credential credentials,
                repeated Revoked revoked, repeated SecretMaterial verifier_keys, bytes content_sha256 }
Credential    { lookup_id (10 bytes), vk_version, mac (32 bytes), consumer_index, expires_at_unix }
              // client_cert: { match_kind, match_value, consumer_index, expires_at_unix }
Revoked       { lookup_id | cert_sha256, until_unix }
CredentialSetStatus { key_set_id, epoch, generation }
CredentialApplyResult { node_id, key_set_id, epoch, generation, status, errors }
```

Rules:

- **Full set, not delta** (ADR-005). One message holds one key set. The control plane refuses to grow a set past 3.5 MiB serialized (`credential_set_full`, 409), which the §4.3 limits keep below; the node's decode cap is 8 MiB and the new message cap is 4 MiB. A delta mechanism is a follow-up only if measurements show bandwidth trouble (revisit trigger in §20).
- **Fencing**: a node applies a set only if `(epoch, generation)` is greater than what it holds; same epoch with a lower or equal generation is refused (ACK idempotent when the digest matches, NACK `GENERATION_CONFLICT` when it does not), a higher epoch only through the same administrative fence as C2 §6. `generation` per key set rises by exactly 1 per change and is stored with the set.
- **Integrity**: `content_sha256` over a canonical encoding is checked before activation; a failing set is NACKed `CREDENTIAL_SET_INVALID` and the previous set stays active.
- **Ordering**: the distributor sends a key set before the first snapshot that declares it. A snapshot declaring a key set the node does not hold yet is NACKed `CREDENTIALS_PENDING`, a temporary code that joins the C2 §5.2 step 6 retry list (`RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`).
- **Delivery**: only to nodes whose `Hello.capabilities` list `credential_sets`; a snapshot that declares a key set carries `credential_sets` in `required_capabilities`, so other nodes are shown `incompatible` instead of being sent a document they would NACK (the C2 §7.4 pattern).
- **Independence from rollouts**: the set goes to every capable node of the deployment set at once, canary cohort or not. It is not part of `SetPlan` and does not wait for an ACK of the configuration. In-flight old-generation snapshots keep working because policies read the live set, not a pinned one (§5.5).
- **Beacon**: each reconcile pass (5 s) that finds a stream's key set unchanged sends `CredentialSetStatus` at most every 30 s per stream. It proves the distributor consulted the database, which a heartbeat does not.
- **Standing in the node**: `PolicySet` is "owned by the snapshot, never process-global" (the comment in `policy_set.rs`). Credential state is the deliberate exception: a process-level `CredentialRegistry` of `ArcSwap` handles keyed by key set id, outside any snapshot, created by the managed client and cloned into each generation's `api_key` policy state at prepare. A generation that no longer declares a key set drops its handle; the registry drops the set when no live generation references it.

### 5.3 Propagation and freshness bound

| Measure | Bound | How it is shown |
|---|---|---|
| Control-plane commit to credential set written on every connected, idle, capable stream | ≤ 2 s with `NOTIFY`, ≤ 7 s with lost notifications (same as C2 §7.3), asserted in tests | Integration test with a real `gatewayd` and timestamps |
| Node decode, build and swap | ≤ 100 ms for a 20,000-credential set, off the request path (build a map, swap `Arc`) | Unit benchmark |
| **Revocation visible on a connected node** | ≤ 3 s healthy, ≤ 10 s with lost notifications, for new requests including new requests on existing connections | `test_api_key.py` revoke-then-request loop |
| **Revocation on a partitioned node** | Up to the key set's `max_stale_seconds` (default 900 s), then the node refuses (§5.4) | Test with the control plane stopped |
| Visibility | `/v1/status` shows per key set `generation`, `count`, `age_seconds`, `fresh`; `/nodes` of the control plane shows the generation each node ACKed (`CredentialApplyResult`); metrics §12 | Status and metrics tests |

Freshness anchor: the monotonic time of the last `CredentialSet` or matching `CredentialSetStatus` for that key set. It is separate from the config staleness limit (NFR-05 asks for them to be judged separately) and does not use the `contact.v1` file: a restarted node has no set at all (§5.4).

### 5.4 Failure behaviour

| Situation | Result | Configurable |
|---|---|---|
| No set received yet (cold start, first connect) | Node not ready (`credentials_pending` in the readiness reasons of C3 §10.7) when any route binds the key set; if a request arrives anyway: 503 `credentials_unavailable` | No |
| Set older than `max_stale_seconds` | `when_stale: reject` (default): 503 `credentials_stale` on routes that bind the key set; other routes keep serving and the node's readiness is not changed | `when_stale: accept_last_known` accepts keys in the last set (never unknown keys, never expired keys), counted in `gatewayd_credential_stale_accepts_total`, warned by `gatewayd check` |
| Control plane down | Same as above after `max_stale_seconds` | — |
| Set fails digest, size or fencing | NACK, previous set stays, event `credential_set_rejected` | No |
| Unknown, wrong, expired, revoked, resurrected key | 401 `unauthorized` with `WWW-Authenticate: ApiKey header="<name>"` (the scheme name is a convention, not a registered scheme; D8) | No |
| Valid key, route requires a scope the consumer lacks | 403 `forbidden` | No |
| Introspection endpoint down | 503 `introspection_unavailable`; fail closed | Deadline and cache only (§6.3) |
| Client certificate absent where required | 401 `unauthorized` | — |
| Process restart | No persisted set: API-key routes are unavailable until the first set arrives. Nothing is written to disk (§9.4) | A deployment that must serve API-key routes through a restart with the control plane down needs the standalone file source, which is a follow-up (D3) |

`fail-open` as "accept anything" does not exist. The only open choice is `accept_last_known`, which can accept a key revoked during the partition (that is the stated trade-off).

### 5.5 Established connections and streams

Authentication is evaluated at the start of every request, including every request on a keep-alive or HTTP/2 connection, against the live set. A key revoked at second 0 is refused on the next request of the same connection.

A request already admitted keeps running: SSE, WebSocket (after upgrade) and gRPC streams started with a key that is later revoked continue until they end or hit the existing stream idle and generation-drain limits. This is the same behaviour as V6 for configuration (TD §8: "revocation darurat menggunakan drain aktif"). Actively cutting streams by credential would need a registry of live streams by credential id and a cancellation path; it is deliberately not in v1 (D6) and is written into the runbook as an emergency step (restart or drain the node). For clients that must not keep a stream longer than their key, `expires_at` plus the client's own reconnect is the only bound.

Resurrection: after restoring an older control-plane database, previously revoked keys exist again in the database. The administrative fence (C2 §6) is required to publish after a restore, and the node-side tombstone memory refuses ids it has seen revoked (§4.4). The runbook states that restored revocations must be re-applied from the audit export; FR-47's "no revived access" is met for connected nodes, not for nodes restarted after the restore (their memory is empty). That residual risk is listed in §20.

## 6. JWT, opaque tokens and the OIDC separation

### 6.1 What is separate

- **Admin OIDC** (`OidcSettings` in the control plane) authenticates people to the admin API and console and maps roles. It never authenticates API traffic. The gateway never uses admin roles for API users (TD §7 end).
- **API tokens** are verified by `jwt` or `introspection` policies, whose `issuer` and `audience` are the API's, not the control plane's.
- Guard: the control plane refuses a publish in which any `jwt` or `introspection` policy has the same `issuer` and `audience` as its own admin OIDC settings (`ADMIN_AUDIENCE_REUSE`, 422 with the policy pointer). It cannot prevent every misuse (an IdP may issue one audience to both), but it removes the configuration where an admin token is accepted by an API route.
- ID tokens and refresh tokens are not accepted (§6.2). The gateway stores no user refresh token and implements no refresh flow (FR-32).

### 6.2 JWT additions (V4 stays the verifier)

The cryptographic path of `crates/gateway-policy/src/jwt.rs` does not change. New optional fields of the `jwt` policy (all defaults keep current behaviour, so no existing document changes meaning):

| Field | Type, bounds | Default | Meaning |
|---|---|---|---|
| `token_profile` | `generic`, `rfc9068` | `generic` | `rfc9068`: the header `typ` must be `at+jwt` (RFC 9068 §2.1) and the claims `client_id` and `jti` must be present strings. `generic` keeps the current rule (absent, `JWT` or `at+jwt`). |
| `required_claims` | array ≤ 8 of `{name, one_of}` | `[]` | A top-level claim, string or array of strings, must equal or contain one of 1–16 listed values. This is how an operator rejects ID and refresh tokens that the IdP signs with the same keys: for example the claim an IdP uses to mark the token kind (Keycloak `typ`, Cognito `token_use`; claim names are operator input and are verified against the IdP at pre-coding, §22). `aud` stays checked by the policy audience. |
| `identity.scope_claims` | array ≤ 4 of claim names | `["scope","scp"]` | Where scopes come from: a space-delimited string (`scope`) or an array of strings (`scp`). Values are unioned. |
| `identity.role_claim` | claim path, ≤ 4 segments | none | Roles from an array of strings at the path (for example a nested realm claim). |
| `identity.tenant_claim` | claim name | none | Tenant slug, if the IdP provides one; otherwise the consumer's tenant is the `default` slug. |
| `identity.claims` | array ≤ 8 of claim names | `[]` | Top-level string claims retained in the identity for `authorization.require.claims`; nothing else from the token is kept. |
| `identity.forward` | bool | false | §7.5. |

Bounds enforced at validation time: scopes and roles each ≤ 64 values of ≤ 128 bytes of visible ASCII; a token that exceeds them is refused 401 (fail closed: truncation could drop a value that a `deny` rule needs). The token's `sub` remains the identity subject and is used as the consumer id **only** if it matches the slug pattern; otherwise the consumer is absent and consumer-based conditions evaluate false. No claim is trusted before the signature is verified (the code already reads claims after the signature check).

### 6.3 Opaque tokens: introspection

New policy kind `introspection`. The gateway sends the presented bearer token to a configured RFC 7662 endpoint and trusts only an HTTPS response.

| Field | Type, bounds | Default | Meaning |
|---|---|---|---|
| `endpoint` | HTTPS URL with a DNS host, ≤ 2048 | required | Parsed with the same rules as `jwks_url` (`parse_jwks_url`: no IP literal, no user info, no fragment). Never derived from the request. |
| `ca_file` | path under `files.allowed_roots` | system store | Optional extra trust root. |
| `issuer`, `audience` | strings ≤ 512 | required | The response must carry `iss` equal to `issuer` and `aud` containing `audience`; a response without them is treated as inactive. |
| `client_auth` | `{type: "client_secret_basic", client_id, client_secret_ref}` or `{type: "bearer", token_ref}` | required | Credentials for the endpoint, always secret references (§9). |
| `timeout_ms` | 100–5000 | 1500 | Whole call: connect, TLS, request, body. |
| `cache_ttl_seconds` | 0–300 | 30 | Upper bound on how long an `active` result is trusted; the effective TTL is the lesser of this and the token's `exp - now`. |
| `negative_cache_seconds` | 0–60 | 5 | How long an inactive result is remembered, to blunt floods of bad tokens. |
| `max_cache_entries` | 100–100000 | 10000 | Sharded and bounded like `RateLimiter`; when full, only expired entries are evicted and a new token is verified without being cached. |
| `max_in_flight` | 1–256 | 32 | Concurrent calls to the endpoint. |
| `identity.*` | as §6.2 | `scope_claims` default `["scope"]` | Read from the response. |

Behaviour:

- **Cache key**: `HMAC-SHA-256(per-process random key, token)`; the token itself is not retained. Entries hold the identity and an expiry on the monotonic clock.
- **Singleflight**: concurrent requests for the same token hash share one call. Beyond `max_in_flight`, further misses fail immediately with 503 `introspection_unavailable` (no queue, no waiting beyond the deadline).
- **Response checks**: HTTP 200, `Content-Type` JSON, body ≤ 64 KiB, `active` a boolean true, `iss` and `aud` as above, `exp` required for caching (absent: not cached beyond one request), `token_type` absent or `Bearer`/`bearer`; scopes and roles bounded as §6.2.
- **Failure**: transport error, timeout, non-200, non-JSON, oversize: 503 `introspection_unavailable`, **fail closed, no stale-while-error**. A cached `active` entry is still honoured until its own expiry during an outage; that is the bound of the outage tolerance and equals the revocation freshness (`cache_ttl_seconds`).
- **Inactive**: 401 `unauthorized` with `WWW-Authenticate: Bearer error="invalid_token"`.
- **Why on the request path**: unlike JWKS (a background fetch), the check is a per-token network call. It runs on Pingora's async connector, never blocks a worker thread; DNS resolution must not block either (§22 O3).

A route binds at most one bearer-type policy (`jwt` or `introspection`), because both read `Authorization: Bearer` (`CONFLICTING_POLICIES`).

## 7. Identity, authentication across methods and authorization

### 7.1 The identity

`gateway_policy::Identity` becomes:

```
Identity { policy_id, method: ApiKey | Jwt | Introspection | ClientCert,
           subject: String,            // jwt/introspection sub, key lookup id, certificate fingerprint prefix
           consumer: Option<Arc<str>>, tenant: Arc<str>,
           scopes: Arc<[String]>, roles: Arc<[String]>,
           claims: Arc<[(String, String)]>, credential_id: Option<Arc<str>> }
```

The existing `Identity { policy_id, subject }` users (`proxy.rs` `ctx.identity`, the access log `jwt_policy`, the `jwt_subject` rate-limit key) keep working; `jwt_policy` is kept and the new `auth_policy`/`auth_method` fields are added (§12). Scopes, roles and claims of API keys and client certificates are `Arc` clones of the consumer record: no per-request allocation. Identity is request-scoped and is never stored beyond the request.

### 7.2 Several authenticators on one route

A route may bind: at most one `api_key`, one bearer-type (`jwt` or `introspection`) and one `client_cert` policy. Rule: **every credential the client presents must verify, and at least one must be presented.** A request with a valid key and an invalid bearer token is 401 (no silent fall-through, so a broken credential never hides behind a working one). The identity is that of the first verified policy in `policy_ids` order; the others add nothing. Presence: the configured API key header; an `Authorization` header with the `Bearer` scheme; a verified client certificate on the connection. With none present, the 401 carries one `WWW-Authenticate` challenge per bound method.

### 7.3 Scopes, roles and claims by method

| Method | Scopes | Roles | Tenant | Consumer |
|---|---|---|---|---|
| API key | Consumer record | Consumer record | Consumer record | Consumer id |
| JWT | `identity.scope_claims` | `identity.role_claim` | `identity.tenant_claim` or `default` | `sub` if a slug |
| Introspection | Response fields per `identity` | Same | Same | Same |
| Client certificate | Mapping row's consumer | Same | Same | Same |

### 7.4 The `authorization` policy

New kind, bound to a route like any policy. A route that binds an `authorization` policy must also bind an authenticator (`MISSING_DEPENDENCY`, the pattern of `jwt_subject`). Evaluation after authentication, before rate limits:

```json
{ "id": "orders-read", "kind": "authorization",
  "require": { "scopes_all": ["orders:read"], "roles_any": ["partner", "staff"],
               "tenants_any": ["acme"], "claims": [{ "name": "region", "one_of": ["eu", "apac"] }] },
  "deny":    { "consumers_any": ["suspended-partner"], "scopes_any": ["orders:blocked"] } }
```

| Rule | Behaviour |
|---|---|
| Deny precedence | Any `deny` condition that matches refuses the request 403 `forbidden`, before `require` is looked at. A `deny` that lists several fields matches if any one field matches. |
| Require | Every listed `require` field must hold: `scopes_all` all present; `scopes_any`, `roles_any`, `tenants_any`, `consumers_any` at least one present or equal; `claims` each entry: the retained claim equals one of `one_of`. A claim not retained by `identity.claims` is absent, so the condition fails (default deny). |
| Several policies | A route may bind several `authorization` policies; all must pass (intersection), any deny refuses. |
| No authorization policy | The route is authentication-only: any valid identity passes. "Protected" in FR-33 means "the route binds an `authorization` policy"; with one bound, an identity that lacks what it asks for is denied, never allowed by omission. |
| Empty policy | `require` and `deny` both empty or absent is refused at validation. |
| Bounds | Each list ≤ 32 values, each ≤ 128 bytes of visible ASCII without spaces; ≤ 8 `claims` entries. |
| Not ABAC | No expressions, no request attributes (path, method, body); path and method scoping is what routes already do. |

Error body for 403: `{"error":"forbidden"}` with the gateway error shape used today; no list of missing scopes (no oracle). The access log's `policy` outcome gains `forbidden`.

### 7.5 Identity headers

- **Always strip**: at the start of `request_filter` (step 1, before anything reads headers), every request header whose lower-case name starts with `x-zaaf-auth-` is removed from the downstream request, on every route and listener, authenticated or not. The prefix is added to `is_protected_request_header`, so filters (`request_header_modifier`), Lua and Python plugins cannot set it either; Lua's input hides it. This is the "spoofed identity header" control of FR-33, and it also keeps FR-49's future identity assertion off the client path.
- **Optional forward**: a policy with `identity.forward: true` (all four authentication kinds) sets, after authentication, `x-zaaf-auth-method`, `x-zaaf-auth-consumer`, `x-zaaf-auth-tenant`, `x-zaaf-auth-scopes` (space-separated, ≤ 2 KiB), `x-zaaf-auth-roles` (space-separated, ≤ 1 KiB), `x-zaaf-auth-credential` (lookup id or certificate fingerprint prefix; never a secret). Values are validated visible ASCII; oversize values are not truncated but dropped with the header and a counter. Default false: nothing new reaches upstreams unless configured.
- **Credential forwarding**: for `api_key`, `forward_credential` (default **false**) controls whether the key header reaches the upstream; by default it is removed in `upstream_request_filter`, so a key is never disclosed to a backend. For bearer policies the existing behaviour (header forwarded) is kept for compatibility and `forward_credential` (default **true** for `jwt` and `introspection`) can turn it off.
- Lua and Python plugin input already hide credential headers; the configured API key header name is added to the hidden set for routes that bind the policy (a per-route addition to `CREDENTIAL_HEADERS` in `crates/gateway-lua/src/input.rs`).

### 7.6 Request order

E1 §7 order, with the new steps in bold:

1. Client IP; **1b strip `x-zaaf-auth-*`**; 1a staleness gate; 2 admission and limits; 3 route match; 4 CORS decision; 5 `ip_access`; 6 preflight answer; 7 stream and deadline setup; 8 route filters; **9a authentication** (api key, bearer, client certificate: §7.2); **9b authorization**; 9c rate limits (key `client_ip`, `jwt_subject` or the new `consumer`); 10 plugins; upstream; response header modifier; CORS response headers.

Rate-limit key `consumer`: the existing `RateLimitKey` enum gains `consumer`, keyed by `policy id NUL consumer id`, requires an authenticator on the route (`MISSING_DEPENDENCY`), per node like every local limit. It is the minimal piece without which API keys have no per-caller limit until E8; it is not a quota.

## 8. Downstream mTLS (FR-35)

### 8.1 Two layers

- **Listener `client_auth`** (TLS layer): trust roots, depth and whether a certificate is required. It rejects wrong-CA, expired, not-yet-valid and non-client-auth certificates at the handshake. It decides nothing about who the caller is.
- **Policy `client_cert`** (HTTP layer): maps a verified certificate to a consumer and can be required per route. A route that binds `client_cert` needs a listener with `client_auth`; a connection without a verified certificate is then 401.

This keeps the three TLS contracts separate: CP–DP stream (existing `identity.*` in the bootstrap), upstream TLS (`backends[].tls`) and this one have different trust stores, identities and rotation.

### 8.2 Listener `client_auth`

```json
"tls": { "certificate_file": "/etc/gateway/tls/cert.pem", "private_key_file": "/etc/gateway/tls/key.pem" },
"client_auth": { "mode": "optional", "ca_file": "/etc/gateway/tls/clients-ca.pem", "max_chain_depth": 3 }
```

| Field | Bounds | Default | Meaning |
|---|---|---|---|
| `mode` | `optional`, `required` | `optional` | `required`: the handshake fails without a valid certificate (OpenSSL `PEER | FAIL_IF_NO_PEER_CERT`). `optional`: a presented certificate must verify, an absent one is allowed (`PEER`); routes decide with `client_cert`. |
| `ca_file` or `ca_ref` | exactly one; PEM bundle, 1–50 certificates | required | Trust anchors. A certificate chain served by the client is verified against these; the server never fetches issuers. `ca_ref` is a secret-bundle id (E2a); in managed mode a file path must lie under `files.allowed_roots`. |
| `max_chain_depth` | 1–8 | 3 | Verification depth. |

Only on `protocol: HTTPS` listeners (`MISSING_DEPENDENCY` otherwise). Purpose is `clientAuth`: a certificate without the client-auth extended key usage (or without any EKU where the CA policy requires it) fails verification. Checks at the handshake: chain to a trust anchor, validity window (`notBefore`/`notAfter`), purpose, depth. Not checked: hostnames (a client certificate is not a host certificate), revocation (§8.5).

### 8.3 Identity mapping: policy `client_cert`

```json
{ "id": "partner-mtls", "kind": "client_cert",
  "credential_set": "partner-certs",
  "mappings": [ { "san_uri": "spiffe://example.org/partner/acme", "consumer": "acme" } ],
  "identity": { "forward": true } }
```

`credential_set` (managed, dynamic) and `mappings` (static, in the document, ≤ 1,000) are exclusive. Each mapping has exactly one of `san_uri`, `san_dns` (exact, lower-case, no wildcard) or `spki_sha256` (64 hex characters of the leaf's public-key hash) plus `consumer`; the consumer's tenant, scopes and roles come from the consumer record in the key set (dynamic form) or from optional `tenant`, `scopes`, `roles` on the mapping (static form). Subject CN matching is not offered: it is not an identity under RFC 6125 practice. Match order: SPKI pin, then SAN URI, then SAN DNS; a certificate that matches two rows with different consumers is refused (`ambiguous`, 401), never "first wins". A verified certificate without a mapping is 401 (log reason `unmapped`).

Dynamic form: the key set has `kind: "client_cert"`; its credentials are `{match_kind, match_value, consumer_index, expires_at}` and its revocations are certificate SHA-256 fingerprints and SPKI pins. Mapping edits and revocations then use the same channel, bounds and latency as API keys (§5), with no configuration rollout.

### 8.4 Reading the certificate

Pingora's TLS acceptor calls `handshake_complete_callback` after the handshake and stores what it returns in the connection's `SslDigest.extension`. The listener installs a callback that reads `peer_certificate()` once per connection, extracts `{sha256 fingerprint, SPKI sha256, SAN URIs and DNS names (≤ 16 each), not_after}` into a small `ClientCertInfo` and returns it; `request_filter` reads it from `session.digest()`. Nothing is parsed per request. A certificate with more than 16 SANs of a kind is refused at the callback (fail closed).

### 8.5 Revocation, expiry and long-lived connections

| Aspect | Behaviour |
|---|---|
| Expiry | `not_after` is stored in `ClientCertInfo` and compared to the wall clock on **every request**, so a certificate that expires on a keep-alive connection is refused on the next request (the TLS stack only checks at the handshake). |
| Revocation | A distributed deny list of certificate fingerprints and SPKI pins (dynamic form) or the `revoked` list of the static form, checked on every request. Same propagation bound as API keys (§5.3). No OCSP or CRL fetch on the request path: it adds latency and an availability dependency, and the CP–DP stream already has no CRL (C2 §13). Operators are told to use certificates valid for at most 30 days. A CRL file option is a follow-up (D7). |
| Resumption | The verified peer certificate is part of a resumed TLS session, so a CA removed from the trust bundle must not be honoured through resumption: listeners with `client_auth` disable session tickets and the session cache (`SSL_OP_NO_TICKET`, cache mode off), at some handshake cost. Fingerprint revocation applies to resumed sessions anyway because it is checked per request. |
| Long-lived streams | A WebSocket, SSE or gRPC stream admitted before expiry or revocation continues (as §5.5). New requests on the same connection are refused. |
| CA rotation | Add the new CA to the bundle (old and new together), roll it to nodes, issue new leaf certificates, remove the old CA. Mappings by SAN survive leaf rotation; SPKI pins need both pins listed during the overlap. |
| Hot reload of the trust bundle | Target: the bundle (file or `ca_ref`) is swapped without a restart by setting the verify store per connection in the certificate callback. If that cannot be shown to work (§22 O1), a change to `client_auth` is `RESTART_REQUIRED` like any `tls` change today, and managed nodes need a rolling restart for CA rotation; this must be stated in the feature matrix before E2d ships. Mode and depth changes are `RESTART_REQUIRED` regardless in v1. |

## 9. Secrets distribution

### 9.1 Two kinds, two paths

| | Config-bound secrets | Credential state |
|---|---|---|
| Examples | Listener private key and certificate chain, `client_auth` CA bundle (if a ref), introspection client secret, outbound credentials of later extensions | API key verifiers, `verifier_key` of the key set, revocations, certificate mappings |
| Carrier | `Snapshot.secrets` (`SecretMaterial`) | `CredentialSet` (verifier keys inside it also use `SecretMaterial`) |
| Version binding | Pinned per revision at publish (id, version, sha256); changes with the revision | Own `(epoch, generation)` per key set |
| Rollout | Canary and promotion as the revision | Immediate to all capable nodes |
| Rollback | Old revision pins old versions; refused if one is revoked | Not rolled back; monotonic |
| In the document | Only the reference `secret_ref` id | Only the key set id |

Public material (certificate chains, CA bundles) may still use either a file path or a reference; only private keys, verifier keys and client secrets must be secret references in managed mode.

### 9.2 Control-plane storage

New tables (migration `0004_credentials.sql`, §10.2). Secret values are stored as envelope ciphertext:

- A random 256-bit data key per secret version encrypts the value with AES-256-GCM (random 96-bit nonce, `cryptography`'s `AESGCM`); additional authenticated data binds `(set_id, secret_id, version, kind)` so a row cannot be copied under another id.
- The data key is wrapped with a **key-encryption key (KEK)** that lives outside the database: a file read at start (mode 0400, owned by the control-plane user, checked like the distributor's TLS key in C2 §7.1), identified by `kek_id` stored with each row. Wrapping goes through a small `KeyWrap` interface so a KMS adapter can replace the file later (D4).
- The API never returns a secret value after creation (write-only): endpoints return metadata (`id`, `version`, `kind`, `sha256`, timestamps, `retired_at`, `revoked_at`). The `sha256` of a high-entropy secret reveals nothing usable; of a low-entropy one (a short client secret) it could, so metadata exposes only the first 8 hex characters.
- The control-plane API process (accepts new values) and the distributor (reads values to send) both need the KEK in v1; the HTTP surface and the audit log never hold plaintext. Splitting write and read with an asymmetric wrap is listed as a hardening option (D4).
- Every `verifier_key` is generated by the control plane (32 random bytes), never uploaded.
- Backups: the database backup holds ciphertext only; the KEK is backed up separately. Losing the KEK loses the secrets (re-upload and new credentials), documented in the runbook.

### 9.3 Transport and envelope

- Encryption in transit is the existing CP–DP mTLS stream (TLS 1.2 minimum on the node side, `crates/gateway-distribution/src/connector.rs`; the minimum on the distributor side is an open check, §22 O5). No secret travels on any other channel, and none is added to the HTTP admin API's responses.
- The node's `Hello` lists `secret_bundle`; the distributor sends non-empty `Snapshot.secrets` only to such nodes, and only secrets that the revision's document references (least privilege). A revision that references a secret needs `secret_bundle` in `required_capabilities`.
- `envelope::verify` replaces the early `SECRETS_UNSUPPORTED` return for capable nodes by these checks, in this order, each failure a NACK with a pointer `/secrets/<i>` and a fixed message that never contains a value:

| Code | Condition |
|---|---|
| `SECRET_INVALID` | `secret_id` not matching `^[a-z][a-z0-9-]{0,62}$`, duplicate id, empty or over-long `version` (≤ 64), `media_type` not `application/x-pem-file` or `application/octet-stream`, empty value |
| `SECRET_TOO_LARGE` | one value over 1 MiB, more than 64 secrets, or secrets over 3 MiB in total (payload ≤ 4 MiB plus secrets ≤ 3 MiB stays under the 8 MiB decode cap) |
| `SECRET_DIGEST_MISMATCH` | `sha256(value)` differs from `SecretMaterial.sha256` |
| `SECRET_MISSING` | a `*_ref` or `ca_ref` in the compiled document names an id not in the bundle |
| `SECRET_UNREFERENCED` | a bundled id is referenced nowhere |
| `SECRET_REUSED` | an id and version the node already holds arrives with a different digest (TD §11: ids and versions are never reused for other content) |

  `SECRETS_UNSUPPORTED` stays for nodes without the capability. The digest of each secret is also bound by the revision: the control plane stores `(secret_id, version, sha256)` per revision (`revision_secrets`), so a secret change is a change of the revision and cannot hide behind an identical config hash (TD §11).
- Secret-only rotation: publishing a revision whose bytes equal the previous one but whose pinned secret versions differ must create a new generation. `unchanged()` in `publish.py` therefore also compares the secret-binding digest (the same way it already compares `max_stale_seconds`).

### 9.4 Node handling and redaction

- **Memory only.** The disk cache (`snapshot.v1`, `contact.v1`) never contains secret values (`secrets: Vec::new()` in `cache.rs`; the no-secrets test of C3 §16.5 grows to cover bundle contents). A node restarted while the control plane is down cannot activate a cached revision that has `*_ref` fields; it waits for the stream like a cold start (the C3 startup wait). Deployments that must restart with the control plane down keep using mounted files for listener TLS (`certificate_file`/`private_key_file` still work and are mutually exclusive with the refs). Persisting secrets encrypted on the node (a TPM or a systemd credential) is not in v1 (D5).
- **Types.** Secret bytes live in one `Secret` newtype (new module in `gateway-distribution`) with no `Debug`, `Display`, `Serialize` or `Clone`; `Debug` prints `[redacted]`. It is zeroized on drop, which needs a small zeroizing dependency (`zeroize`, to be checked against the dependency baseline, §22 O4) or an in-tree helper that overwrites the buffer with volatile writes.
- **Consumption, then drop.** A private key is parsed into an OpenSSL key object at prepare, then the PEM bytes are zeroized; the verifier key becomes an HMAC key object and the raw bytes are zeroized; the introspection client secret stays in a `Secret` for the policy's life. Only the `Arc<Snapshot>` generation that uses a secret holds it; when the generation drains, it is freed.
- **Errors never echo.** Parse failures of secret material report `SECRET_INVALID` or `TLS_INVALID` with a pointer, not bytes (consistent with `tls.rs`: "Messages never contain file paths, file contents or key material").
- **Process hardening.** `LimitCORE=0` in `deploy/vm/gatewayd-managed.service` and `gatewayd.service`, `PR_SET_DUMPABLE` cleared at startup, swap guidance in the runbook (encrypted or disabled swap; `mlock` of OpenSSL heap pages is not achievable and is accepted as residual risk, §20).
- **Never visible**: `/v1/status`, `/metrics`, `explain`, `check`, the access log, event lines, panics and `ApplyError` messages carry ids, versions, counts and ages, never values (§12).

### 9.5 Listener certificates from references (the K1 R5 answer)

The `tls` object gains an alternative form: `{ "certificate_ref": "<id>", "private_key_ref": "<id>" }`, exactly one form per listener (`INVALID_VALUE` when mixed). With references a managed node builds the TLS acceptor from bundle material, and a certificate **rotation** is a new revision that pins new versions: the listener's certificate is served through Pingora's `certificate_callback` (an `ArcSwap` cell updated by the new generation), so rotation needs no restart. If the callback route proves unusable (§22 O1), the listener TLS change stays `RESTART_REQUIRED` and E2a ships delivery only, with rotation by rolling restart; the feature matrix says which. Either way this resolves the part of K1 R5 that is "key material reaches the data plane": the Kubernetes source adapter decides whether it fills `Snapshot.secrets` (needs Secret read access, which K1 D11 forbids for K1) or keeps mounting Secret volumes as files. E2 provides the transport; it does not decide for K3.

### 9.6 Rotation, revocation and rollback of a secret

| Event | Behaviour |
|---|---|
| New version | `POST .../secrets/{id}/versions`; the old version stays usable. Nothing changes on nodes until a revision pins the new version. |
| Roll out | A publish pins the newest non-revoked version of every referenced secret into `revision_secrets`; the usual canary path applies. |
| Retire | Marks a version not selectable for new pins; older revisions still pin it, so rollback works. A version unreferenced by every retained revision may be purged after 30 days. |
| Revoke | Marks a version unusable immediately: new pins refuse it (`SECRET_REVOKED`, 422 at publish preflight) and a rollback to a revision that pins it is refused with the same code (TD §11: rollback must not revive revoked credentials). Nodes that already hold it keep using it until a revision without it reaches them: revoking a leaked TLS key is therefore followed by an immediate publish of a revision that pins a new version (documented procedure, tested). |
| Delete | Only after revoke or retire plus no reference; ciphertext rows are removed, audit rows stay. |

## 10. Control-plane API, data and audit

### 10.1 Endpoints (`/api/v1`, no UI design)

| Endpoint | Role | Notes |
|---|---|---|
| `GET/POST /deployment-sets/{set_id}/key-sets`, `GET/DELETE …/{key_set}` | read `viewer`; create/delete `admin` | Create sets `kind`, `max_stale_seconds`, `when_stale`, `max_lifetime_days`, generates the first `verifier_key`. Delete only when unreferenced by the newest published revision. |
| `GET/POST …/key-sets/{key_set}/consumers`, `GET/PUT/DELETE …/{consumer}` | read `viewer`; write `publisher` | `If-Match` on a per-consumer version; limits of §4.3. |
| `GET …/key-sets/{key_set}/credentials` | `viewer` | Metadata only: lookup id, consumer, state, created, expires, last rotation. Never a secret; no last-used time in v1 (it would need node-to-CP writes). |
| `POST …/key-sets/{key_set}/credentials` | `publisher` | Body: consumer, description, `expires_at`. Response: lookup id and the key once, `Cache-Control: no-store`. |
| `POST …/credentials/{id}/rotate` | `publisher` | Body: `overlap_seconds`, optional new `expires_at`. Response as create. |
| `POST …/credentials/{id}/revoke` | `publisher` | Immediate; idempotent. |
| `GET/POST /deployment-sets/{set_id}/secrets`, `POST …/{id}/versions`, `POST …/{id}/versions/{v}/retire|revoke`, `DELETE …/{id}` | `admin` | Write-only values; list returns metadata. `kind`: `tls_private_key`, `tls_certificate`, `ca_bundle`, `client_secret`. |
| `GET /deployment-sets/{set_id}/credential-status` | `viewer` | Per key set: generation, count, and per node the ACKed generation and age (from `CredentialApplyResult`). |

Credential rows are scoped to the set through the existing `set_access(role, action)` dependency (`rbac.py`), so the 404-before-403 and audit behaviour of C1 apply. Publisher is chosen for credentials because creating a key grants API access; secrets are `admin` because they are infrastructure keys. Separating "key administrator" from "config publisher" is an E7 (tenant RBAC) topic (D9).

**Console needs** (behaviour, not layout): a key-set and consumer list with state and expiry; a create and rotate result view that shows the key exactly once, keeps it out of any persistent browser store, URL, history or log, and offers copy; revoke with a confirmation that states the propagation bound of §5.3; a per-node credential-generation view fed by `credential-status`; a secrets list that shows metadata only and never an edit-in-place of a value (a new version is created instead).

Responses and errors: validation errors for secret endpoints never echo the request body (the framework's default validation message can include the offending input; the secret endpoints use the same strict `read_json` path as C1 and the test in §15 sends a canary and checks the response). Creation requests are not idempotent by design.

Publish-time checks added to the C1 publish and rollback preflight (not in `gatewayd check`, which does not know control-plane state): every declared `credential_sets[].id` exists as a key set of this deployment set with a matching `kind` (`UNKNOWN_REFERENCE`), every `*_ref` resolves to a non-revoked secret (`SECRET_MISSING`, `SECRET_REVOKED`), and `ADMIN_AUDIENCE_REUSE` (§6.1).

### 10.2 Data model, migration `0004_credentials.sql`

| Table | Columns (all `NOT NULL` unless noted) | Notes |
|---|---|---|
| `key_sets` | `set_id`, `id`, `kind`, `max_stale_seconds`, `when_stale`, `max_lifetime_days`, `epoch` copied from `set_epochs`, `generation`, `created_*` | Primary key `(set_id, id)`. `generation` rises in the same transaction as every change below. |
| `verifier_keys` | `set_id`, `key_set`, `vk_version`, `ciphertext`, `wrapped_data_key`, `nonce`, `kek_id`, `created_at`, `retired_at NULL` | Never updated except `retired_at`. |
| `consumers` | `set_id`, `key_set`, `id`, `tenant`, `description NULL`, `scopes text[]`, `roles text[]`, `disabled`, `version` | Check constraints repeat the §4.3 limits. |
| `credentials` | `set_id`, `key_set`, `lookup_id` (unique per set), `consumer`, `vk_version`, `mac bytea(32)`, `created_by`, `created_at`, `expires_at`, `revoked_at NULL`, `replaced_by NULL` | Append-only trigger like `revisions`: only `expires_at` (rotation shortening), `revoked_at`, `replaced_by` may change. |
| `secrets`, `secret_versions` | id, kind, `version`, `sha256`, `ciphertext`, `wrapped_data_key`, `nonce`, `kek_id`, `created_by`, `retired_at NULL`, `revoked_at NULL` | `(set_id, id, version)` unique; value columns write-once. |
| `revision_secrets` | `set_id`, `generation`, `secret_id`, `version`, `sha256` | Written inside the publish transaction. Included in the C1 append-only protection. |
| `credential_outbox` | `set_id`, `key_set`, `generation`, `created_at`, `delivered_at NULL` | Same shape and `NOTIFY` as the revision outbox (a separate channel `gateway_control_credentials`). |

A credential change (create, rotate, revoke, consumer edit, disable) runs in one transaction: change rows, bump `key_sets.generation`, insert audit row, insert `credential_outbox`, `pg_notify`. This is the transactional-outbox pattern of C1 §10 applied to a second stream.

Distributor additions (`distributor/credential_consumer.py`, new): wake on `NOTIFY gateway_control_credentials` and a 5 s poll; build the `CredentialSet` from the tables, check size, sign nothing (integrity is the digest plus mTLS); keep the newest set per key set in memory; fan out to capable streams of the deployment set; send the beacon of §5.2; decrypt `verifier_key`s with the KEK for the message only.

### 10.3 Audit

New `action` values (the `DETAIL_KEYS` allow-list in `audit.py` gains `key_set`, `consumer_id`, `credential_id`, `credential_generation`, `expires_at`, `secret_id`, `secret_version`, `overlap_seconds`; `logs.py` `FIELDS` gains `key_set`, `credential_id`): `key_set.create`, `key_set.delete`, `consumer.create`, `consumer.update`, `consumer.disable`, `consumer.delete`, `credential.create`, `credential.rotate`, `credential.revoke`, `verifier_key.rotate`, `secret.create`, `secret.version`, `secret.retire`, `secret.revoke`, `secret.delete`, `secret.pin` (written by publish for each pinned version, so an auditor sees which revision used which version). Failed attempts follow C1 rules (`403`, `409`, `412`, `428`, server errors audited). Details are allow-listed ids, versions and times; never a key, a value, a digest of a short secret or a request body.

## 11. Configuration schema, IR, validator and serializer

The project rule (Global constraints, plan §0) applies: each new field changes `contracts/config/native-v1alpha1.schema.json`, the serde model in `crates/gateway-config/src/model.rs`, `structure.rs`, the semantic checks and compiled form in `compile.rs`, the capability lists (`apps/gatewayd/src/serve.rs` `CAPABILITIES`, `python/control-plane/.../distributor/capabilities.py` `NAMES`), the console contract (`apps/web-console/scripts/gen-types.mjs` regenerating `src/contract/native-config.ts`, `POLICY_KINDS` in `src/schema/schemaCheck.ts` and its test `schemaCheck.test.ts`), `contracts/config/test-vectors/`, and tests, in the same task.

### 11.1 Additions

| Where | Addition |
|---|---|
| `spec.credential_sets[]` (new, optional, default empty, ≤ 16, never written when empty) | `{id, kind: "api_key" | "client_cert", max_stale_seconds (60–86400, default 900), when_stale: "reject" | "accept_last_known" (default reject)}`. Declares which key sets this document uses. |
| `policies[]` kind `api_key` | `{id, kind, credential_set, header (default "x-api-key"), forward_credential (default false), identity: {forward}}` |
| `policies[]` kind `introspection` | §6.3 |
| `policies[]` kind `client_cert` | §8.3 |
| `policies[]` kind `authorization` | §7.4 |
| `policies[]` kind `jwt` | optional `token_profile`, `required_claims`, `identity`, `forward_credential` (§6.2, §7.5) |
| `policies[]` kind `local_rate_limit` | `key` enum gains `consumer` |
| `listeners[]` | `client_auth` (§8.2); `tls` alternative `{certificate_ref, private_key_ref}` (§9.5) |
| `$defs/secretRef` | string `^[a-z][a-z0-9-]{0,62}$` |
| `protected.rs` | `x-zaaf-auth-` prefix is protected (§7.5) |

Defaults are applied by `compile_config` and written as `default` annotations (annotation only, the E1 and E3 convention). The serializer never writes an absent optional field, so existing documents round-trip byte for byte (the compatibility test of §15).

### 11.2 Validation codes

Existing codes are reused where they fit; new ones are few.

| Case | Code | Pointer |
|---|---|---|
| Unknown key in a new object, wrong type | `UNKNOWN_FIELD`, `INVALID_VALUE` | the key |
| List over its bound, value out of range, empty `authorization` | `SCHEMA_VIOLATION` | the item |
| Policy names an undeclared `credential_set`, or one of the wrong `kind` | `UNKNOWN_REFERENCE` | `/spec/policies/{i}/credential_set` |
| Duplicate `credential_sets[].id` | `DUPLICATE_ID` | the entry |
| Two `api_key`, two bearer-type or two `client_cert` policies on one route | `CONFLICTING_POLICIES` | `/spec/routes/{i}/policy_ids` |
| `authorization` or `consumer` rate limit without an authenticator on the route | `MISSING_DEPENDENCY` | `…/policy_ids/{j}` |
| `client_cert` on a route whose listener has no `client_auth` | `MISSING_DEPENDENCY` | `…/policy_ids/{j}` |
| `client_auth` on an HTTP listener | `MISSING_DEPENDENCY` | `/spec/listeners/{i}/client_auth` |
| API key header protected, `authorization`, reserved prefix | `INVALID_VALUE` | `…/header` |
| Both file and ref forms, or both `ca_file` and `ca_ref`, both `mappings` and `credential_set` | `INVALID_VALUE` | the object |
| `endpoint` not a valid HTTPS URL | `INVALID_VALUE` | `…/endpoint` |
| `max_stale_seconds` outside 60–86400 | `SCHEMA_VIOLATION` | the field |

`gatewayd check` outcomes outside the document: a `*_ref` or `ca_ref` is reported `SECRET_REF_UNRESOLVED` as a warning (only the control plane can resolve it); `accept_last_known` is reported `CREDENTIAL_STALE_ACCEPT` as a warning; a standalone `serve` of a document with `credential_sets` or any `api_key` policy fails prepare with `CAPABILITY_UNAVAILABLE` through the existing `unavailable_capabilities()` seam (`capability.rs`), never silently serving a route as unprotected.

### 11.3 Runtime and wire surfaces

- Node capabilities (all listed in `CAPABILITIES` and `NAMES` together, and checked end to end by the existing test): `secret_bundle`, `credential_sets`, `api_key`, `introspection`, `authorization`, `jwt_identity`, `client_auth`, `client_cert`. Derivation in `required_capabilities`: `secret_bundle` if any `*_ref`; `credential_sets` if `credential_sets` is a non-empty list; `api_key`, `introspection`, `authorization`, `client_cert` by policy kind; `client_auth` if any listener has it; `jwt_identity` if any `jwt` policy uses a new field (an older node would reject the unknown field at parse time, so the name keeps the C2 "incompatible, not NACK" behaviour).
- `control.proto`: additive messages of §5.2. The descriptor pin in `python/control-plane/tests/test_proto.py` is updated on purpose, and both generated sides are regenerated (`proto-gen`, `scripts/gen_proto.sh`), as the file header requires.
- `restart_required`: `client_auth` and `tls` form changes follow §8.5 and §9.5; everything else (all new policies, `credential_sets`) is hot.

## 12. Observability and redaction

| Surface | Addition |
|---|---|
| Access log (schema stays 1, optional fields) | `auth_method` (`api_key`, `jwt`, `introspection`, `client_cert`), `auth_policy` (policy id; `jwt_policy` stays), `consumer_id` (a validated slug), `credential_id` (lookup id or certificate fingerprint prefix, 8 hex characters), `auth_reason` on failures (closed: `missing`, `malformed`, `unknown`, `expired`, `revoked`, `resurrected`, `inactive`, `unmapped`, `ambiguous`, `stale_set`, `unavailable`). `policy` gains `forbidden`. Never a key, token, certificate body, scope list or claim value. |
| Metrics (labels: policy ids and closed enums only; no consumer, tenant or credential label, TD §11; each family counts toward the 1024-series cap) | `gatewayd_auth_total{policy,method,outcome}`, `gatewayd_credential_set_entries{key_set}`, `gatewayd_credential_set_generation{key_set}`, `gatewayd_credential_set_age_seconds{key_set}`, `gatewayd_credential_set_apply_total{key_set,result}`, `gatewayd_credential_stale_accepts_total{key_set}`, `gatewayd_introspection_requests_total{policy,outcome}`, `gatewayd_introspection_duration_seconds{policy}`, `gatewayd_introspection_cache_entries{policy}`, `gatewayd_secret_bundle_apply_total{result}`. Client certificates are not exported one by one (cardinality); the existing `gatewayd_listener_certificate_not_after_seconds` is kept. |
| `/v1/status` | `capabilities` (new names), `credentials`: per key set `{generation, entries, age_seconds, fresh}`, `secrets`: `{count, versions: [{id, version}]}` (ids and versions only). |
| Events (through the access-log queue) | `credential_set_applied`, `credential_set_rejected{code}`, `credential_resurrected{count}` (count, not ids), `credential_set_stale`, `secret_bundle_applied`, `introspection_unavailable` (rate-limited to one per 10 s). |
| `gatewayd explain` | Prints which authentication and authorization policies a route binds and the key set ids; never values. |
| Control plane | New log events carry `key_set`, `credential_id`, `code`; secret and credential endpoints are on the same fixed-field logger, so a body cannot reach a log line (`logs.py` writes only `FIELDS`). |

Redaction canary (NFR-08, plan E2 box 1): the test creates a real key, uploads a real-format private key and a client secret, then makes every error path run (wrong key, expired, revoked, malformed header, introspection down, bad bundle, digest mismatch, validation failure on the secret endpoints), and greps stderr of the gateway and the control plane, `/metrics`, `/v1/status`, admin socket replies, `explain` and `check` output, NACK messages, audit rows, `nodes` and `rollouts` responses, the cache directory and database dumps for the key's secret half, the private key bytes and the client secret. The database dump may contain the verifier, the lookup id and ciphertext only.

## 13. Performance budgets

Measured on the NFR lab profile (4 vCPU, 4 GiB) before the slice is accepted; they are budgets for the new steps, not a claim about the baseline (NFR-12).

| Item | Budget |
|---|---|
| `api_key` verification (parse, map lookup, HMAC, compare, expiry), p99, warm | ≤ 25 µs added to `stage_ms.pre_upstream` |
| `authorization` evaluation, p99 | ≤ 5 µs for ≤ 10 conditions |
| Introspection cache hit, p99 | ≤ 30 µs; a miss is bounded by `timeout_ms` and reported in its own histogram, not added to the NFR-02 stage |
| JWT with identity extraction vs today | ≤ +10 µs p99 |
| Client certificate per-request check | ≤ 5 µs (fingerprint lookup, `not_after`) |
| Throughput | With all of the above enabled on one route, 1,000 req/s for 15 minutes with no increase in error rate over the V7 baseline, p99 stage reported separately |
| Node memory | ≤ 16 MiB for a 20,000-credential set plus 2,000 consumers; ≤ 8 MiB for 10,000 introspection cache entries; bundle ≤ 3 MiB; total within NFR-03 (512 MiB RSS) |
| Credential set build and swap on a node | ≤ 100 ms for 20,000 credentials, not on a worker thread that serves requests |
| Control plane | Create ≤ 50 ms p99; building a 20,000-credential set ≤ 200 ms; fan-out to 1,000 streams within the C2 8 MiB-per-send budget (the set message is ≤ 4 MiB, sent newest-only) |

## 14. Threat model (STRIDE)

| # | Category | Threat | Control | Residual |
|---|---|---|---|---|
| 1 | Spoofing | Client sends `x-zaaf-auth-*` to claim an identity upstream | Stripped on every request before anything else; protected from filters and plugins (§7.5); E2E sends each header on authenticated, unauthenticated and unbound routes | An upstream reachable around the gateway is out of scope |
| 2 | Spoofing | Stolen API key | Mandatory expiry, rotation with overlap, revocation ≤ 3 s, no key in URL, key removed before the upstream by default, secret-scanner prefix | A key valid until revoked or expired; established streams continue (§5.5) |
| 3 | Spoofing | ID or refresh token or an admin token presented as an API token | `required_claims`, `rfc9068` profile, separate audience, `ADMIN_AUDIENCE_REUSE` | An IdP that signs indistinguishable tokens for the same audience cannot be told apart; the operator must use a distinct audience |
| 4 | Spoofing | Certificate from another CA or a copied certificate chain | Handshake chain check against the listener bundle only; private-key possession proven by TLS; SAN or SPKI mapping | A stolen client private key works until expiry or revocation |
| 5 | Tampering | Forged verifier in the database | Verifier is keyed; the key is outside the database | An attacker with both database write and KEK read can mint keys |
| 6 | Tampering | Credential set altered or replayed on the wire | mTLS stream, `content_sha256`, `(epoch, generation)` fencing, tombstone memory | A compromised distributor can send any set (it is the authority) |
| 7 | Tampering | Secret swapped or substituted in a bundle | Digest check, per-revision pinning, `SECRET_REUSED`, AEAD with bound identifiers at rest | — |
| 8 | Repudiation | Who created or revoked a key | Append-only audit with credential id, actor, role, request id; `secret.pin` per revision | Audit is as trustworthy as the database role separation |
| 9 | Information disclosure | Key, key material or client secret in logs, metrics, status, errors, cache, audit | Fixed log fields, allow-listed audit details, `Secret` newtype, no persistence, write-only API, canary test (§12) | Memory of a compromised process; core dumps disabled, swap guidance |
| 10 | Information disclosure | Authentication oracle (which part of a key was wrong) | One 401 body and status for every failure; dummy comparison for unknown ids; reason only in the log | Network-level timing noise below the measured budget is not claimed away |
| 11 | Information disclosure | Introspection leaks the token to a hostile endpoint | Endpoint from configuration only, HTTPS and certificate verification, no redirects followed (to be enforced, §22 O3) | An operator pointing at the wrong endpoint |
| 12 | Denial of service | Flood of invalid keys or tokens | Invalid keys cost one HMAC; bad tokens are negative-cached; `max_in_flight` and cache bounds; rate limits are evaluated after authentication so a flood of bad credentials is not metered by the victim's bucket | A distributed flood still costs CPU; `ip_access` and upstream protection are the tools |
| 13 | Denial of service | Introspection endpoint slow or down used to stall the gateway | Deadline, in-flight cap, no queue, 503 fail closed; cache hits keep working | Routes using only uncached tokens are unavailable during an outage |
| 14 | Denial of service | Huge credential set or bundle | Caps on size and counts at the control plane and again on the node; the set is built off the request path | — |
| 15 | Elevation of privilege | Missing scope treated as allow | Default deny with a bound `authorization`; claims not retained are absent; oversize scope lists refuse the token | A route with no `authorization` policy is authentication-only (documented) |
| 16 | Elevation of privilege | Cross-tenant use of a key | Per-set and per-key-set isolation, `tenants_any`, no tenant taken from a header | Tenancy beyond the deployment set is E7 |
| 17 | Elevation of privilege | Revoked key revived by a restore or rollback | Config rollback does not touch credential state; secret revocation blocks rollback; node tombstone memory; fence required after restore | Nodes restarted after a restore have no tombstone memory (§5.5) |
| 18 | Elevation of privilege | Admin role confused with API role | Separate IdP settings, separate policies, no admin claim read by the gateway | — |
| 19 | Tampering | TLS session resumption outlives CA removal | Tickets and cache off on `client_auth` listeners; per-request fingerprint checks | Handshake cost on those listeners |

## 15. Testing strategy

Per the project rule every behaviour has a unit test, an integration test with a real `gatewayd`, and a redaction case. Names are proposed; all new files follow the layout of existing ones.

**Rust unit** (`crates/gateway-policy/src/{api_key,credential_set,identity,authorize,introspection}.rs` and tests in `crates/gateway-config/tests/*`, `crates/gateway-distribution/src/secrets.rs`):
- API key grammar (length, alphabet, prefix, duplicates), MAC vectors shared with Python in `contracts/config/test-vectors/api-key-v1.json`, constant-time path for unknown ids, expiry boundaries, tombstones, resurrection refusal, version selection.
- Credential set: digest, fencing matrix (equal/lower/higher generation, same/other epoch), size caps, swap atomicity under concurrent readers.
- Authorization: the whole rule table of §7.4 including deny precedence, intersection of two policies, absent claims, oversize lists.
- Introspection: response parsing (every §6.3 check), cache TTL arithmetic, singleflight, negative cache, eviction, `max_in_flight` with a fake clock and a fake transport.
- JWT: `rfc9068` profile, `required_claims`, scope extraction (string and array forms), caps, `sub` slug rule; all existing `jwt.rs` tests unchanged.
- Config: parse, structure, compile, effective defaults, every code of §11.2, round-trip of every existing example, schema/serde parity (the Ajv test in `schemaCheck.test.ts`).
- Secrets: every NACK code of §9.3, zeroizing, `Debug` redaction.
- Client auth: SAN and SPKI extraction from fixtures, SAN caps, ambiguity, per-request expiry.

**Integration** (`tests/integration`, real `gatewayd`, helpers `pki.py`, `jwks_server.py`, `fake_control_plane.py`, a new `introspection_server.py`):
- `test_api_key.py`: create-once flow against a real control plane, 200/401/403/503 matrix, expiry, rotation overlap (both keys work, old stops at the boundary), revoke-then-request latency (the §5.3 bound with timestamps), duplicate header, key never reaching the upstream by default, `forward_credential`.
- `test_credential_distribution.py`: capable and incapable nodes, canary cohort receives revocations immediately, fencing and restore, partition for `max_stale_seconds` with `reject` and `accept_last_known`, restart with the control plane down, beacon freshness, size limit, 20,000-credential load.
- `test_authorization.py`: cross-tenant deny, missing scope/role/claim, valid allow, deny precedence, spoofed `x-zaaf-auth-*` on every route kind, forwarded identity headers.
- `test_introspection.py`: active, inactive, expired, outage with cache hit and miss, deadline, overload, redirect refusal, cache eviction, ID/refresh token rejection, admin-token rejection.
- `test_client_cert.py`: wrong CA, expired, not yet valid, missing EKU, depth, mapping by each kind, ambiguity, unmapped, rotation overlap, fingerprint revocation on a live keep-alive connection, expiry on a live connection, resumption, hot CA reload (or the documented restart path).
- `test_secret_bundle.py`: managed HTTPS listener from references, certificate rotation without restart (or restart path), all NACK codes, offline restart with mounted files, cache directory has no secret, mixed capability fleet.
- `test_credential_redaction.py`: the canary of §12.
- Unchanged: `test_policy.py`, `test_proxy.py`, `test_upstream_retry.py`, `test_distribution.py` assertions on `SECRETS_UNSUPPORTED` for nodes without the capability.

**Python** (`python/control-plane/tests/test_credentials.py`, `test_secret_store.py`, `test_credential_consumer.py`, extensions to `test_audit.py`, `test_logs.py`, `test_proto.py`, `test_migrations.py`, `test_rbac.py`): key generation entropy source and one-time return, verifier parity with Rust vectors, append-only triggers, role matrix per endpoint, transaction atomicity (set bump, audit, outbox in one commit; crash injection like `publish.before_commit`), KEK handling (wrong key, missing file, mode checks), AEAD binding, validation errors never echo, `ADMIN_AUDIENCE_REUSE`, `unchanged()` with secret bindings, rollback refusal on revoked secret.

**Console** (`apps/web-console`): contract regeneration, form tests for the new policy kinds, a test that the create-once response is not kept in a persistent store.

**Load and soak** (extend `tests/performance/baseline.py`): the §13 budgets; the 24-hour soak adds credential churn (create, rotate, revoke every few seconds) to check memory, file descriptors and queue trends (NFR-10, NFR-12).

## 16. Requirement traceability

| Requirement | Where this spec answers it | Evidence (planned) |
|---|---|---|
| FR-31 key creation once, verifier protected, scope/expiry/rotate/revoke, propagation/freshness, canary redaction | §4, §5, §9, §10, §12 | `test_api_key.py`, `test_credential_distribution.py`, `test_credential_redaction.py` |
| FR-32 JWT V4, opaque introspection active/inactive/outage/cache bound, admin OIDC separate, ID/refresh not API credentials | §6 | `test_introspection.py`, `jwt` unit tests, `ADMIN_AUDIENCE_REUSE` test |
| FR-33 missing scope/role/claim deny, allow, precedence, spoofed identity header, cross-tenant | §7 | `test_authorization.py` |
| FR-35 client CA/chain/expiry/mapping, wrong certificate, rotation, revocation/freshness, long-lived connections | §8 | `test_client_cert.py` |
| FR-43 credential rotation preserves consumer | §4.3, §4.4 | rotation test asserts the same consumer id and header |
| FR-47 secret bootstrap, no revived access | §9, §5.5 | `test_secret_bundle.py`, fence-after-restore test; partly E9 |
| FR-46 readiness includes secrets | §5.4, §9.4 | readiness reasons `credentials_pending`, `secret_missing` |
| FR-49 trusted identity, header not identity | §7.5 (stripping and identity model); the assertion verifier itself is E10 | strip tests |
| FR-50 Cognito profile | `rfc9068` and `required_claims` are building blocks; the profile is E10 | — |
| NFR-05 CP outage, freshness separate | §5.3, §5.4 | partition tests |
| NFR-08 no canary in logs/metrics/errors | §9.4, §12 | canary test |
| NFR-12 bounds, outage, isolation, canary, performance | §6.3, §13, §14, §15 | per-slice gates |
| NFR-15 no cross-environment secret leak | §4.3 (per-set), §9.1 | two-set isolation test |
| NFR-02, NFR-03 | §13 | baseline run |

Acceptance rows to update when evidence exists: FR-31, FR-32, FR-33, FR-35 (E2 part), plan E2 boxes 1–6.

## 17. Compatibility, capabilities and modes

- **Existing documents** parse and behave identically: all new fields are optional, defaults preserve behaviour (`token_profile: generic`, `forward_credential: true` for bearer policies, no `client_auth`). The one behavioural addition for existing deployments is the unconditional stripping of `x-zaaf-auth-*` request headers; it is stated in the release notes and in `docs/OPERATIONS.md`.
- **Standalone** `serve`: `jwt` additions, `authorization` (over JWT identity), `client_auth` with `ca_file` and inline `mappings`, and `local_rate_limit` `consumer` are available (they need no control plane). `api_key`, `introspection` `client_secret_ref`, any `*_ref`, and `credential_sets` are refused with `CAPABILITY_UNAVAILABLE` (§11.2). Introspection with a literal client secret is not offered: the secret would sit in the config file.
- **Managed** (C2/C3): everything, gated by node capabilities and `required_capabilities` (§11.3). A fleet with old nodes keeps working for documents that do not use E2; a document that does shows old nodes `incompatible`.
- **Kubernetes-native** (K1–K3): no credential sets; `jwt`, `authorization` over JWT, and `client_auth` with mounted CA files work through whichever source translates them (K2/K3 decide the mapping of Gateway API fields; E2 defines no Gateway API extension). A secret-store provider for Kubernetes is a later decision tied to K3.
- **Consumers of the contracts**: `local-console` (`python/local-console`) and the managed console (`python/managed-console`) validate through `gatewayd`/the schema; they need the regenerated TypeScript contract and fixtures, not new logic.

## 18. Delivery

Dependency: `E2a → E2b → (E2c, E2d)`; E2c and E2d are independent of each other. E2b can start its identity, `authorization`, header stripping and rate-limit key work (no secrets involved) before E2a merges, using a test-only mounted verifier key.

| Slice | Content | Gate |
|---|---|---|
| **E2a** | `Secret` type and zeroizing; `envelope::verify` bundle checks and NACK codes; `Snapshot.secrets` fill by the distributor from `secrets`, `secret_versions`, `revision_secrets` (migration part 1); secret admin endpoints, KEK handling; `tls.certificate_ref/private_key_ref` with the callback-based certificate cell (or delivery-only if O1 fails); `secret_bundle` capability; `LimitCORE=0`, dumpable; redaction canary for secrets; plan box 2 | `test_secret_bundle.py`, no-secrets cache test |
| **E2b** | Identity struct, `authorization` policy, `x-zaaf-auth-` stripping and forwarding, rate-limit key `consumer`, `api_key` policy, credential tables and API, credential-set channel (proto, distributor consumer, node registry, readiness), freshness, audit and logs extensions; plan boxes 1, 4 and most of 6 | `test_api_key.py`, `test_credential_distribution.py`, `test_authorization.py`, canary |
| **E2c** | JWT `token_profile`, `required_claims`, `identity`; `introspection` policy and its I/O adapter; `ADMIN_AUDIENCE_REUSE`; plan box 3 | `test_introspection.py` |
| **E2d** | `client_auth`, `client_cert` (static first, dynamic key sets second), certificate callback, per-request expiry and deny list, resumption settings, CA hot reload or the restart path; plan box 5 | `test_client_cert.py` |

Each slice ends with its README, `docs/OPERATIONS.md` (new "Credentials and identity" section, Known limitations), `docs/runbooks/managed.md` additions (key and secret rotation, revoke-and-publish, restore and fence, KEK backup), plan boxes, acceptance rows and the dependency baseline check, and a final whole-branch review.

## 19. Out of scope

OAuth/OIDC server and refresh handling; Basic and HMAC signing; API keys in URLs, cookies or bodies; per-credential scope subsets and per-key IP binding (a possible extension of the consumer record); usage plans, subscriptions and quotas (E8) and environments and promotion of key sets (E7: key sets belong to one deployment set); IAM and SigV4 identity, Cognito profile and trusted-front-door assertions (E10; this spec supplies the identity model and the header stripping they need); WAF and body inspection (E12); OCSP/CRL on the request path and certificate-bound access tokens (RFC 8705); active termination of streams by credential; a delta credential protocol; encrypted secret persistence on nodes; KMS-backed key wrapping beyond the interface; standalone and Kubernetes-native credential stores; developer portal and self-service key issuance; last-used timestamps per key; SCIM or IdP-driven consumer provisioning.

## 20. Conflicts between documents and code, risks

### 20.1 Conflicts resolved here

| # | Conflict | Resolution |
|---|---|---|
| C-1 | TD §11 says the verifier uses "metadata+secret provider terpisah dari config" and the plan lists "CP secret bundle" and credentials under one box; one transport for both would put revocations behind rollouts and revision history. | Two paths (§3, §9.1); the plan's E2 box 2 is satisfied by `Snapshot.secrets` for config-bound secrets and by the credential set for credential state. Plan and TD text updated in the E2 docs change. |
| C-2 | PolicySet comment: state is "owned by the snapshot, never process-global"; credential sets must outlive and cross snapshot generations. | A process-level `CredentialRegistry` by key set id, referenced (not owned) by snapshots (§5.2); the comment is amended to name this exception. |
| C-3 | `README.md` says "upstream credential injection belongs to E2"; no FR in E2 asks for it and plan E2 does not list it. | Not in E2 (non-goal). The README sentence is changed to name no slice; injection would need its own requirement (outbound secret references are possible with §9 later). |
| C-4 | TD §11 "Revocation darurat menggunakan drain aktif" for upgraded connections vs a stream-level revocation request. | v1 documents the limitation for established streams (§5.5). |
| C-5 | C3 says "no secrets in the disk cache" and offline restart of managed nodes works; secret references break offline restart for HTTPS listeners using refs. | Files remain supported and are the documented offline path; refs trade offline restart for delivery (§9.4). |
| C-6 | K1 states HTTPS listeners wait for E2; K1 also forbids Secret access. | E2 supplies transport (§9.5); the Kubernetes source decides (K3). |

### 20.2 Risks

- **Revoked keys on partitioned nodes** are accepted up to `max_stale_seconds`; with `accept_last_known` without bound. The default (reject at 900 s) can take API-key routes down during a long control-plane outage; operators trade availability against revocation latency (NFR-05 asks for it to be tested separately).
- **Restore of an old database** can revive revoked keys for nodes that restart afterwards (§5.5). Runbook step: fence, then re-apply revocations from the audit export.
- **Shared KEK** between the control-plane API and the distributor means one compromised process holds all secrets (§9.2, D4).
- **Clock skew** on a node lets a key live beyond `expires_at` by the skew.
- **Credential-set size**: 20,000 credentials per key set is a sized assumption; the full-set resend is bandwidth heavy at the cap with many nodes. Revisit trigger: measured set bytes times node count times change rate exceeds what the lab stream carries, or any customer needs more than the cap; then a delta protocol, with its own ADR.
- **Introspection availability**: a request-path dependency by nature; fail closed. IdPs differ (some have no RFC 7662 endpoint); §22 O7.
- **Resumption and TLS 1.3** behaviour with client certificates differs by library version; handled by disabling tickets, to be proven (§22 O2).
- **Two secret transports** double the review surface (bundle and credential set); both share the `Secret` type and the same canary.
- **Standalone gap**: standalone users cannot use API keys until the file source (D3) is built.
- **`unchanged()` change** touches C1 publish semantics (secret binding digest); covered by existing publish tests plus new ones.

## 21. Decisions for the owner

Each has a recommendation; the spec is written to the recommendation.

| # | Decision | Options | Recommendation |
|---|---|---|---|
| D1 | Credential state as its own channel, not inside config snapshots | (a) own channel (b) in `Snapshot.secrets` per revision | **(a)**: keeps revocation off the rollout path, keeps rollback from reviving keys, avoids the 4 MiB cap (§5.2) |
| D2 | API key verifier | (a) HMAC-SHA-256 with a per-key-set verifier key (b) unkeyed SHA-256 (c) Argon2id | **(a)**; (b) acceptable if the owner prefers no key lifecycle (same guess resistance, no DB-write forgery protection); (c) rejected (hot-path cost, no benefit for 256-bit secrets) |
| D3 | Standalone (file) and Kubernetes credential sources | (a) managed only now, file source later (b) file source in E2b | **(a)**; the runtime abstraction is built for a second source, the CLI and file format are a separate task |
| D4 | Control-plane secret protection | (a) AES-GCM envelope with a file KEK shared by API and distributor (b) asymmetric wrap so only the distributor can read (c) KMS first | **(a)** with the `KeyWrap` seam; (b) as a hardening step later (the API process must read `verifier_key` to compute verifiers, so (b) needs a split first) |
| D5 | Node-side persistence of secrets | (a) none, mounted files for offline restart (b) encrypted on node | **(a)** |
| D6 | Revocation of already-admitted streams | (a) not in v1, documented, restart/drain as emergency (b) track streams by credential and cancel | **(a)**; (b) is a follow-up with its own registry and tests |
| D7 | Client-certificate revocation | (a) distributed fingerprint deny list plus short-lived certificates (b) CRL file support too (c) OCSP | **(a)** now; **(b)** after E2d if requested; (c) no |
| D8 | `WWW-Authenticate` for API keys | (a) non-registered scheme `ApiKey header="<name>"` (b) no challenge | **(a)**, noting the scheme is a convention; RFC 9110 expects a challenge on 401 |
| D9 | Who may create and revoke keys | (a) `publisher` for credentials, `admin` for secrets (b) new narrower roles | **(a)** now; narrower roles belong with E7 tenant RBAC |
| D10 | Freshness default and bounds | (a) 900 s default, 60–86400, `reject` default (b) longer default | **(a)** (matches the JWKS default; the outage consequence is documented) |
| D11 | Mandatory key expiry and maximum lifetime | (a) required, default max 366 days (b) optional expiry | **(a)**: it bounds leaked-key lifetime and tombstone size |
| D12 | Caps per key set (20,000 credentials, 2,000 consumers) | as listed / larger with delta | **As listed**; revisit by the measured trigger in §20.2 |
| D13 | Reserved header prefix and forwarding | (a) `x-zaaf-auth-` stripped always, forwarding opt-in (b) forwarding always on (c) configurable prefix | **(a)**; (c) makes the strip rule depend on config and is easy to get wrong |
| D14 | Multi-method routes | (a) any-of with strict presented-must-verify (b) single method per route | **(a)** |
| D15 | Rate-limit key `consumer` in E2b | (a) include (b) leave to E8 | **(a)**: without it API keys have no per-caller limit before E8 |
| D16 | Bearer credential forwarding defaults | (a) keep forwarding for `jwt`/`introspection` (b) strip by default | **(a)** for compatibility; API keys are stripped by default |
| D17 | Hot rotation of listener certificates and client CA bundles | (a) required for E2a/E2d acceptance, restart path as fallback if the callback route fails (b) restart only | **(a)** |

## 22. Pre-coding verification

Read locally while writing this spec (sources and versions in the local registry, no network used):

| # | Item | Result |
|---|---|---|
| L1 | Pingora 0.9.1 `TlsAccept` offers `certificate_callback` (mid-handshake, OpenSSL only) and `handshake_complete_callback` whose return value is stored in `SslDigest.extension`; `TlsSettings::with_callbacks`; `TlsSettings` derefs to the acceptor builder | Present (`pingora-core-0.9.1/src/listeners/mod.rs`, `listeners/tls/boringssl_openssl/mod.rs`, `protocols/tls/boringssl_openssl/`). Behaviour not yet exercised. |
| L2 | `openssl` 0.10.82: `SslRef::set_verify_cert_store`, `SslRef::set_verify`, `peer_certificate`, `peer_cert_chain`, `X509VerifyParamRef::{set_purpose,set_depth,set_flags}`, `SslOptions::NO_TICKET`, `SslContextBuilder::set_session_cache_mode`, `memcmp::eq` | Present (`openssl-0.10.82/src/ssl/mod.rs`, `x509/verify.rs`, `memcmp.rs`) |
| L3 | Node decode cap 8 MiB (`DECODE_CAP`), payload cap 4 MiB, `secrets: Vec::new()` in the cache, node TLS minimum 1.2 | Confirmed in `client.rs`, `envelope.rs`, `cache.rs`, `connector.rs` |
| L4 | `unchanged()` compares content and staleness only | Confirmed in `publish.py` |
| L5 | No `zeroize`, `secrecy`, `hmac` in `Cargo.lock`; `LimitCORE` absent in the units | Confirmed |
| L6 | `CAPABILITIES` has 19 entries and `NAMES` mirrors them; `unavailable_capabilities()` is the empty seam | Confirmed in `serve.rs`, `capabilities.py`, `capability.rs` |
| L7 | `jwt.rs` already reads claims only after the signature check and accepts `typ` absent, `JWT`, `at+jwt` | Confirmed |

Still to be checked before planning each slice (needs a build, the network or a running stack):

| # | Item | Why | Slice |
|---|---|---|---|
| O1 | `certificate_callback` runs before the client's certificate is verified and a verify store set there with `set_verify_cert_store` applies to that connection; a certificate cell swapped by `ArcSwap` is served to new handshakes; `handshake_complete_callback` sees the verified certificate | Decides hot CA reload and hot certificate rotation (§8.5, §9.5, D17) | E2a, E2d |
| O2 | Session tickets and cache off really prevent resumption on a listener with `client_auth`; TLS 1.3 post-handshake behaviour with client certificates; `X509_PURPOSE_SSL_CLIENT` rejects a certificate with only a server EKU | §8.2, §8.5 | E2d |
| O3 | Pingora's HTTP connector: POST with a small body, response size cap, redirect refusal, connection reuse, async DNS (no blocking resolver on a worker), per-call timeout covering every phase (the JWKS refresher already bounds a fetch at 10 s, `jwks_refresh.rs`) | §6.3, threat 11 | E2c |
| O4 | A zeroizing dependency passes the dependency baseline (advisories, licence, MSRV 1.99.1, `artifacts/dependency-baseline.json`), or the in-tree overwrite helper is adequate; the baseline file named by plan F0 (`artifacts/dependency-baseline.json`) is not tracked in this tree, so its current location is also to be found | §9.4 | E2a |
| O5 | The distributor's gRPC server minimum TLS version (grpcio defaults) and that secrets never ride a TLS 1.0/1.1 session; `cryptography` 50.0.2 provides `AESGCM`, key wrapping and constant-time comparisons used here | §9.3 | E2a |
| O6 | Whether C1 publish can create a generation with byte-identical content when only secret bindings changed (the `unchanged()` extension), and how rollback preflight reads `revision_secrets` | §9.3 | E2a |
| O7 | Introspection support and response fields of the IdPs the project documents (Keycloak and others; some products have no RFC 7662 endpoint), `typ`/`token_use` claim names used by `required_claims`, and RFC 9068 header and claim rules as published | §6.2, §6.3 | E2c |
| O8 | Duplicate header handling for `x-api-key` on HTTP/1.1 and HTTP/2 in Pingora (two values must be seen as two) and header-name case folding | §4.2 | E2b |
| O9 | The readiness reasons of C3 §10.7 accept new values (`credentials_pending`, `secret_missing`) without changing the endpoint shape | §5.4 | E2b |
| O10 | Proto additive oneof members: a node of the previous release receiving them (it is never sent them because of the capability check, but the behaviour on an unexpected oneof member decides how a mis-gated send fails) | §5.2 | E2b |
| O11 | Standards text as currently published: RFC 7662 (introspection), RFC 8725 (JWT BCP, cited in TD), RFC 9068 (access-token JWT profile), RFC 9110 (challenge on 401), RFC 6125 (identity matching), RFC 5280 (EKU, validity) | Citations and the `ApiKey` challenge convention (D8) | all |
| O12 | PostgreSQL 17: `text[]` constraints for consumers, trigger patterns copied from `0001_initial.sql`, `NOTIFY` payload size for the new channel, migration runner checksum rules | §10.2 | E2b |

## 23. Definition of done

Per slice: every test of §15 for the slice passes locally and on Linux amd64/arm64 CI; `pnpm check:types`, `pnpm test`, `pnpm test:e2e` and the control-plane and local-console suites are green; `test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass unchanged; the §13 budgets are measured and recorded with raw results; the redaction canary is clean for every output listed in §12; every metric, log field, error code and capability matches §11 and §12; README, `docs/OPERATIONS.md`, the managed runbook and the feature matrix state exactly what is enforced, including the standalone refusals (§17), the established-stream limit (§5.5) and the hot-rotation outcome of O1; plan boxes and acceptance rows name their evidence; the descriptor pin and both generated proto trees are regenerated; the dependency baseline (wherever it is kept after O4) is current; a final whole-branch review is clean.
