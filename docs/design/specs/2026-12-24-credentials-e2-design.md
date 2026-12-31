# ZAAF Gracia — E2: API credential lifecycle, identity integrations, client certificates and secret distribution (M2-extension)

Date: 2026-12-24 (revised after review). Status: proposed. The text is written to the recommendation of each decision in §21; the owner approved all 27 recommendations on 2026-12-24. Statements about code refer to `main` at e35ebdd; statements about libraries are split in §22 into confirmed and still to be checked.
Builds on: V4 (JWT, JWKS, local rate limit), E1 (request order, protected headers, capability names), C1 (revision store, RBAC, audit), C2 (mTLS distribution, outbox consumer, fencing), C3 (staleness anchor, disk cache, `files.allowed_roots`). Sources: `docs/IMPLEMENTATION_PLAN.md` §1, §4 (C3), §8 E2, §11, `docs/PRD.md` FR-18, FR-31, FR-32, FR-33, FR-35, FR-43, FR-46, FR-47, FR-49, FR-50, NFR-02, NFR-03, NFR-05, NFR-08, NFR-12, NFR-15, `docs/ACCEPTANCE_MATRIX.md` rows FR-31, FR-32, FR-33, FR-35, FR-43, FR-49, `docs/TECHNICAL_DESIGN.md` §4, §7, §8, §11 (E2 paragraphs), `docs/adr/DECISIONS.md` ADR-004, ADR-005, ADR-011, `docs/OPERATIONS.md` (Access log, Managed mode, Known limitations), `docs/CAPABILITY_GAP_ANALYSIS.md` rows S4, `contracts/config/native-v1alpha1.schema.json`, `contracts/proto/gateway/control/v1/control.proto`, `crates/gateway-policy/src/{jwt,jwks,policy_set,decision,rate_limit}.rs`, `crates/gateway-config/src/{model,structure,compile,protected,error}.rs`, `crates/gateway-runtime/src/{proxy,policy_step,tls,restart,capability,jwks_refresh,snapshot}.rs`, `crates/gateway-distribution/src/{envelope,client,cache,staleness}.rs`, `crates/gateway-lua/src/input.rs`, `crates/gateway-telemetry/src/{observation,redaction}.rs`, `apps/gatewayd/src/serve.rs`, `python/control-plane/src/gateway_control/{audit,logs,rbac,settings,publish,validate}.py`, `python/control-plane/src/gateway_control/store/outbox.py`, `python/control-plane/src/gateway_control/distributor/{capabilities,plan_cache,sessions}.py`, the specs C1, C2, C3 and E1, and the Kubernetes K1 design (`2026-12-24-kubernetes-k1-design.md`), which depends on slice E2a (§9.7).
Scope: one design, five slices (§18). **E2a** secret transport to nodes (`Snapshot.secrets`, a source-neutral provider seam, listener certificates from references). **E2b1** the identity model, JWT identity extraction, `authorization` policy, identity-header stripping and the `consumer` rate-limit key (no secrets, no database). **E2b2** API keys, consumers and the credential-set channel. **E2c** JWT token profiles and opaque-token introspection. **E2d** downstream client certificates (mTLS). OAuth authorization servers, user databases, developer portals, usage plans and quotas (E7, E8), IAM-style identity (E10) and WAF (E12) are out (§19).

## 1. Goals and non-goals

Goals:

1. A gateway-issued **API key** credential with a complete lifecycle: shown once at creation, only a keyed verifier stored, tied to a consumer, always expiring, rotatable with an overlap, revocable, with a visible and bounded propagation delay to every node (FR-31).
2. **Bearer tokens from an identity provider**: JWT access tokens stay on the V4 path with stricter token-kind checks, opaque tokens are checked by introspection against a trusted endpoint, fail closed (FR-32). Admin sign-in (control-plane OIDC) stays separate; ID tokens and refresh tokens are never API credentials.
3. One **identity** per authenticated request (method, consumer, tenant, scopes, roles, a few allow-listed claims), a per-route **authorization** policy over it with default deny and deny precedence, and removal of client-supplied identity headers (FR-33).
4. **Downstream mTLS**: trust roots, chain checks, expiry, identity mapping, rotation and revocation with explicit long-lived connection behaviour, separate from the CP–DP stream and from upstream TLS (FR-35).
5. **Secret transport**: fill `Snapshot.secrets`, so that TLS private keys, the verifier key and introspection client secrets reach nodes over the existing mTLS stream, are verified by digest, live only in node memory and never appear in logs, metrics, status, cache or audit (plan E2 box 2, the HTTPS listeners of the Kubernetes source, NFR-08).
6. Every new field is introduced the way the project rule requires: schema, IR, capability, validator, serializer and tests in the same task (§11).

Non-goals (each is a statement about this spec, not a promise for later):

- No OAuth/OIDC authorization server, no login, no refresh handling, no user password store for API users (plan E2 last box, PRD FR-32).
- No Basic or HMAC request signing (E6 study). No API key in a URL, cookie or body: header only.
- No ABAC, resource ACLs or domain authorization: scopes, roles and a few claims only (FR-33).
- No plans, subscriptions or quotas: E2 supplies the stable consumer id they bind to (FR-43), nothing more.
- No standalone (file-mode) or Kubernetes-native credential-set store in this spec (the secret transport of E2a is source-neutral and does serve the Kubernetes source, §9.7). `api_key` and managed `client_cert` mappings need the control plane; standalone nodes refuse them visibly (§17).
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
| Request order: client IP, route, `ip_access`, preflight, filters, JWT, rate limit, plugins. Snapshot state is documented as "owned by the snapshot, never process-global" (`snapshot.rs`, `policy_set.rs`). | `crates/gateway-runtime/src/proxy.rs` (`request_filter`), E1 §7 |
| Listener TLS is built once from two files at startup; any `tls` change is `RESTART_REQUIRED`. There is no client-certificate code on the listener. | `crates/gateway-runtime/src/tls.rs` (`listener_settings`), `restart.rs` (`listener_changes`) |
| `Snapshot.secrets` exists in the proto and is NACKed `SECRETS_UNSUPPORTED` whenever non-empty; the cache writes `secrets: Vec::new()`. `SecretMaterial` has `secret_id`, `version`, `media_type`, `value`, `sha256`. | `contracts/proto/gateway/control/v1/control.proto`, `crates/gateway-distribution/src/envelope.rs` (`verify`), `cache.rs` |
| Distribution limits: payload ≤ 4,194,304 bytes (`MAX_PAYLOAD_BYTES`), node decode cap 8 MiB (`DECODE_CAP`), distributor send cap 8 MiB and receive cap 256 KiB, one unacknowledged snapshot per stream, newest-only. | `envelope.rs`, `client.rs`, C2 §5.2, §7.1 |
| Staleness anchor: time of the last message from the control plane, persisted to `contact.v1`; the limit is per revision (≥ 1800 s). | `crates/gateway-distribution/src/staleness.rs`, C3 §10.6 |
| Outbox wake-up by `NOTIFY` plus a 5 s poll; publish-to-stream latency ≤ 2 s, ≤ 7 s without notifications; reconcile compares `(epoch, generation, sha)` of every cached set each pass. | C2 §7.3, `python/control-plane/src/gateway_control/store/outbox.py`, `distributor/plan_cache.py` |
| `unchanged()` makes a publish of the same bytes and the same staleness limit a no-op. | `python/control-plane/src/gateway_control/publish.py` |
| Admin roles `viewer < editor < publisher < admin`; audit rows with an allow-listed `details`; JSON logs with a fixed field list. | `rbac.py`, `settings.py` (`ROLES`), `audit.py` (`DETAIL_KEYS`), `logs.py` (`FIELDS`) |
| Control-plane admin OIDC has its own `issuer` and `audience`. | `python/control-plane/src/gateway_control/settings.py` (`OidcSettings`) |
| `CAPABILITIES` is a fixed array of 19 names, advertised in the managed `Hello` and listed by standalone `/v1/status`; `NAMES` in `capabilities.py` lists the 13 of them that a document can require. `unavailable_capabilities(config)` is an empty refusal seam called by `serve`, reload and the managed first snapshot, with no notion of mode. | `apps/gatewayd/src/serve.rs` (`CAPABILITIES`, call site), `reload.rs`, `apps/gatewayd/src/managed.rs`, `distributor/capabilities.py`, `crates/gateway-runtime/src/capability.rs` |
| Dependencies: `openssl` 0.10.82, Pingora 0.9.1 (OpenSSL backend), `cryptography` 50.0.2 in the control plane. No `zeroize`, `secrecy` or `hmac` crate in `Cargo.lock`; `subtle` is present only transitively. systemd units set no `LimitCORE`. | `Cargo.toml`, `Cargo.lock`, `python/control-plane/pyproject.toml`, `deploy/vm/gatewayd-managed.service` |

## 3. Decisions in this spec

| Decision | Choice |
|---|---|
| Two kinds of secret material | **Config-bound secrets** (TLS keys, introspection client secret) travel in `Snapshot.secrets`, pinned per revision, rolled out and rolled back with it. **Credential state** (API key verifiers, revocations, client-certificate mappings) travels in a separate, independently versioned **credential set** message, outside revisions and rollouts (§5.2, §9.1). |
| API key | Server-generated 256-bit secret plus an 80-bit lookup id; only a keyed verifier (HMAC-SHA-256 under a per-key-set verifier key) is stored; mandatory expiry; header only (§4). |
| Where verification happens | On the node, against an in-memory verifier set pushed by the control plane. No per-request call to the control plane (§5.1). |
| Credential delivery | Full set plus deltas on the stream, with their own flow control, acknowledgement and resync rules; sets are capped at 2 MiB so that a resync is bounded (§5.2). |
| Freshness | Each key set, declared in the configuration document, has `max_stale_seconds` (default 900, 120–86400) measured from the last credential message or beacon; past it the node refuses (`reject`, default) or serves the last set for at most `stale_grace_seconds` (`accept_last_known`, explicit) (§5.4). |
| Opaque tokens | Introspection (RFC 7662) against one trusted HTTPS endpoint, bounded cache, singleflight, deadline, fail closed with no stale-while-error (§6.3). |
| Authentication across methods | A route may bind several authenticators; every credential the client presents must verify, and at least one must be present; identity is the first in policy order (§7.2). |
| Authorization | New policy kind `authorization`: `require` (all conditions) and `deny` (any match), deny wins, over scopes, roles, a few claims, tenant and consumer (§7.4). |
| Identity headers | The reserved prefix `x-zaaf-auth-` is removed from every downstream request on every route, matching on a normalised name so that underscore, case and duplicate variants are removed too; forwarded identity is opt-in per authentication policy (§7.5). |
| Client certificates | Listener `client_auth` (trust, depth, mode) plus policy `client_cert` (mapping by SAN URI, SAN DNS or SPKI pin); revocation by a distributed deny list of certificate fingerprints, not OCSP/CRL; identity re-checked on every request of a long-lived connection (§8). |
| Secrets at rest in the control plane | Envelope encryption with a key-encryption key held outside the database; values write-only through the API (§9.2). |
| Secrets on the node | Memory only, never in the disk cache; offline restart of HTTPS listeners keeps working through mounted files (§9.4). Non-secret credential state (fence and tombstones) is persisted so that a restart cannot revive revoked keys (§5.5). |

## 4. The API credential model

### 4.1 Kinds

| Kind | Issued by | Stored by the gateway | Verified by |
|---|---|---|---|
| API key | The control plane (E2b2) | Verifier only, in the control-plane database and in node memory | Node, local verifier set (§5) |
| JWT access token | The identity provider | Nothing; JWKS public keys cached | Node, V4 path (§6.2) |
| Opaque access token | The identity provider | Nothing; a short in-memory result cache keyed by a keyed hash of the token | Node, introspection call (§6.3) |
| Client certificate | The operator's CA | Mapping rows and a deny list of fingerprints; no private key ever | Node, TLS handshake plus mapping (§8) |

Everything an identity provider issues (ID token, refresh token, authorization code, client secrets of end-user applications) is not an API credential and is never stored or accepted as one (FR-32).

### 4.2 API key format and verifier

Format (grammar, not an example): `zgk1` `_` `<lookup id>` `<secret>`, where the lookup id is 16 characters and the secret 52 characters, both RFC 4648 base32 without padding, upper case (`A-Z`, `2-7`), so the key is 73 characters. The last secret character carries 4 unused bits, which must be zero (a decoder that ignores them would accept up to 16 spellings of one key). The fixed visible prefix lets a secret scanner be taught the pattern (a registration the project would have to make; it is not assumed); the alphabet has no `.`, so a key is never mistaken for a three-part JWT. The lookup id carries 80 random bits and identifies the credential in consoles, logs and audit; the secret carries 256 random bits from the operating system's CSPRNG. Imported or customer-chosen keys are not supported, which is what makes the verifier below sufficient.

Verifier: `HMAC-SHA-256(verifier_key, "zaaf-api-key-v1" 0x00 lookup_id secret_bytes)`, 32 bytes, with the lookup id as its 10 raw bytes and the secret as its 32 raw bytes (decoded). The label and the lookup id are inside the MAC for domain separation. The shared vector file fixes this encoding. The key grammar is versioned by its prefix: a future `zgk2` would be a new grammar accepted alongside `zgk1` by the same set, with its own verifier label. `verifier_key` is 32 random bytes per key set, versioned (`vk_version`, an integer from 1), stored encrypted in the control plane (§9.2) and held in node memory only. Properties:

| Question | Answer |
|---|---|
| Why not a slow password hash? | The secret is 256 bits of randomness; guessing is infeasible at any speed. A work factor would be pure per-request CPU on the hot path (NFR-02: 1,000 req/s on 4 vCPU). No cost parameter exists; the "cost" is one HMAC over about 60 bytes, expected in the low microseconds (budget §13). |
| Why keyed, not plain SHA-256? | A leak of the database or a backup (verifiers only) is useless without the key, which lives outside the database. Write access to the database alone cannot mint a credential that nodes accept, because a forged verifier needs the key. A plain hash would give neither. |
| Salt? | Not needed for confidentiality (the secret is random per key). The lookup id inside the MAC gives per-credential separation. |
| Key rotation of `verifier_key` | New credentials use the newest `vk_version`; old versions are kept (and sent to nodes) while any unexpired credential uses them. Existing keys are not re-hashed (the raw secret is gone); they age out through expiry or rotation (§4.4). |
| Timing | Lookup by lookup id in a hash map (the id is not secret), MAC, then `openssl::memcmp::eq` (constant time). An unknown, expired or tombstoned id also computes a MAC and compares it against a fixed dummy verifier, so that every failure costs the same. All failures return the same 401 and body; the closed reason is logged only. |
| Alternative | Unkeyed `SHA-256(label ‖ id ‖ secret)` is equally unguessable and has no key lifecycle. It loses the two properties above. Listed as D2 in §21. |

Parsing is strict before any lookup: exact length 73, the prefix, the alphabet, zero trailing bits, exactly one header value of that name (a duplicate is a 401, not "first wins"). The header name is configured per policy (default `x-api-key`), lower case, an HTTP token without `_` (underscore headers are ambiguous to upstreams that fold them to `-`), not `authorization`, not in `PROTECTED_REQUEST_HEADERS`, and not matching the normalised reserved prefix of §7.5.

### 4.3 Consumer and tenant scope

A **consumer** is the stable principal of a key set: `{id, tenant, description, scopes[], roles[]}`. `id` is a consumer id (`^[a-z0-9][a-z0-9-]{0,62}$`, one grammar for every method; a JWT subject that matches it becomes a consumer, so a consumer id can be personal data when subjects are people, and log retention is the operator's job). Credentials belong to one consumer; rotating a credential never creates a consumer (FR-43). `tenant` is a slug that defaults to the fixed value `default` for every method until E7 introduces tenants and environments (a deployment set name can start with a digit and is not a valid slug); the field exists now so that policies and logs do not change meaning later. Scope boundaries, in order of strength:

1. **Deployment set.** Verifier sets and `verifier_key`s are per deployment set and key set. A node only ever receives its own set's material; the distributor reads the set from `node_identities`, never from the message (C2 §7.2). A credential of set A is unknown to a node of set B because the id is absent, not because of a check.
2. **Key set.** A policy names exactly one key set. A key of key set `partners` is unknown to a route that binds `internal`.
3. **Tenant and consumer** conditions in `authorization` policies (§7.4): a route can require `tenants_any`; a key of another tenant is then authenticated but denied 403, which is the cross-tenant test of FR-33.

Limits per key set (sized so that a whole set stays under 2 MiB, arithmetic in §5.2): consumers ≤ 1,000; per consumer ≤ 8 scopes and ≤ 8 roles, each ≤ 32 bytes of visible ASCII without spaces, ≤ 512 bytes in total; unexpired credentials, active and revoked together, ≤ 10,000; active credentials per consumer ≤ 10. Consumers of different methods live in different namespaces (§7.4): an API-key consumer `acme` and an IdP subject `acme` are different principals.

### 4.4 Lifecycle

| Step | Behaviour |
|---|---|
| Create | Control-plane API returns the key once in the response (`201`, `Cache-Control: no-store`), after generating it in memory. The secret half is never written to the database, logs, audit, metrics or any cache. Losing the response means revoking and creating again. |
| Expiry | Mandatory. `expires_at` is required, at least 1 minute and at most `max_lifetime_days` of the key set (default 366, at most 1,830) ahead. Expiry is checked on the node against the wall clock on every request (nodes are assumed to run time synchronisation; a skewed node accepts keys until its own clock passes `expires_at`). |
| Rotate with overlap | One call creates a new credential for the same consumer and sets `expires_at` of the old one to `min(old.expires_at, now + overlap)`; `overlap_seconds` is 0 to 2,592,000 (30 days), default 86,400. Both keys verify during the overlap; both resolve to the same consumer. The new key is shown once. |
| Revoke | Immediate. The credential moves to a revoked tombstone `{lookup_id, until = original expires_at}` and leaves the active list; it keeps its slot in the 10,000 cap, so a revocation is never refused for lack of room. Revocation takes effect for new requests as soon as the node applies the change (§5.3). |
| Tombstones | Kept in the set until the original `expires_at`, which mandatory expiry bounds. A node also remembers every tombstone it has seen until `until`, and persists them in its non-secret credential state file (§5.5): if a later set (a restored database) lists the same id as active, the node refuses it and logs `credential_resurrected`. |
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

### 5.2 The credential channel

Credential changes are not configuration revisions. Making each one a generation would put revocations behind the canary soak, make "rollback" able to resurrect revoked keys (TD §11 says rollback must not), and bloat revision history. So the control plane sends credential state per key set on the same mTLS stream, with its own `(epoch, generation)` per key set:

```
// additive in control.proto, within v1; field numbers chosen at implementation
ControlMessage.payload += CredentialSet credential_set;           // full set: baseline and resync
ControlMessage.payload += CredentialDelta credential_delta;       // changes base_generation -> generation
ControlMessage.payload += CredentialSetStatus credential_status;  // freshness beacon
NodeMessage.payload    += CredentialApplyResult credential_result;
Hello.credential_state += { key_set_id, epoch, generation }       // what the node holds in memory

CredentialSet { key_set_id, kind (api_key | client_cert), epoch, generation, issued_at_unix,
                repeated Consumer consumers, repeated Credential credentials,
                repeated Revoked revoked, repeated SecretMaterial verifier_keys, bytes content_sha256 }
CredentialDelta { key_set_id, epoch, base_generation, generation, issued_at_unix,
                  upserted consumers, removed consumer ids, upserted credentials, removed lookup ids,
                  new revoked entries, verifier keys added or retired, bytes result_sha256 }
Credential    { lookup_id (10 bytes), vk_version, mac (32 bytes), consumer_index, expires_at_unix }
              // consumer_index in a full set; consumer_id (the id itself) in a delta, because the
              // consumer indexes of a set shift when a consumer is added or removed
              // client_cert: { lookup_id (the entry id), match_kind, match_value, consumer_index, expires_at_unix }; no `mac`, `vk_version` 0, no verifier keys
              // match_value: UTF-8 for a URI or DNS name, 32 raw bytes for a key hash
Revoked       { lookup_id | revoked_kind (cert_sha256 | spki_sha256) + revoked_value (32 raw bytes), until_unix }
CredentialSetStatus { key_set_id, epoch, generation }
CredentialApplyResult { node_id, key_set_id, epoch, generation, status, errors }
```

**Size arithmetic (why the caps of §4.3).** Per consumer about 660 bytes (id up to 63, tenant up to 63, claims up to 512, framing); 1,000 consumers: about 0.66 MB. Per credential about 64 bytes (10-byte lookup id, 32-byte MAC, version, consumer index, expiry, framing); a revoked tombstone about 24 bytes and it replaces the credential's slot, so credentials plus tombstones are at most 10,000: at most 0.64 MB. Verifier keys (at most 8 versions) and digests: under 1 KB. Total at the caps: about 1.35 MB. The message cap is 2 MiB (node decode cap 8 MiB, distributor receive cap unaffected) and the control plane refuses a change that would take a set past 1.8 MiB serialized (`credential_set_full`, 409). Without deltas a change at the cap sent to 1,000 streams would be about 1.35 GB; with them it is about 150 KB (§5.3).

**Stream discipline** (the C2 loop in `distributor/sessions.py` is built around one in-flight snapshot; the credential lane is added beside it, the snapshot rules are unchanged):

1. **Lanes.** At most one unacknowledged credential message (set or delta) per key set per stream, so at most 16 per stream (the cap on declared key sets). A change that arrives while one is unacknowledged waits and is coalesced: when the result arrives, the distributor sends one delta from the acknowledged generation to the newest (newest wins, later operations on one id override earlier ones). At most one message per key set per stream per 500 ms.
2. **Write order and deadlines.** Per stream, writes go in this priority: heartbeat, credential delta or beacon, snapshot, full credential set. A credential write never delays a heartbeat. The C2 30 s write deadline applies to every write and a write that misses it closes the stream (`UNAVAILABLE write_timeout`). Full sets are sent under a distributor-wide limit of 16 concurrent sends (FIFO) so a reconnect storm cannot saturate the link or the process.
3. **Acknowledgement.** `CredentialApplyResult` is keyed by `(key_set_id, epoch, generation)`; a result that matches no pending message is logged `credential_result_unexpected` and ignored (the C2 rule for `ApplyResult`). No result within 120 s closes the stream `DEADLINE_EXCEEDED credential_apply_timeout`; the node reconnects and is resynchronised.
4. **Resync choice.** On `Hello` (and after any stream loss) the distributor compares `Hello.credential_state` with the newest generation. If the node's `(epoch, generation)` is inside the change log window it gets one coalesced delta; otherwise (nothing held, other epoch, more than 500 generations behind, a coalesced delta over 1,000 operations or 256 KiB) it gets the full set. The change log is a table of per-generation operations kept for the last 5,000 generations of a key set (§10.2).
5. **NACK handling.**

   | Node answer | Distributor action |
   |---|---|
   | `CREDENTIAL_BASE_MISMATCH` (delta base differs from what the node holds) | Send the full set at once, once per generation |
   | `CREDENTIAL_SET_INVALID` (digest, format) on a delta | Send the full set once |
   | `CREDENTIAL_SET_INVALID` on a full set | No retry on this stream: close it `UNAVAILABLE credential_nack`; the node reconnects with its normal backoff; shown in `/nodes` |
   | `RELOAD_BUSY`, `NOT_READY` | Retry with the C2 backoff (1 s doubling to 60 s), cancelled by a newer generation |
   | `GENERATION_CONFLICT`, `EPOCH_STALE`, `CREDENTIAL_SET_TOO_LARGE` | Not retried; shown in `/nodes`; an epoch problem is fixed through the administrative fence of C2 §6 |

6. **Snapshot gating.** The distributor sends the first snapshot that declares key set K to a stream only after K has been acknowledged on that stream at the generation planned with the snapshot. The node-side NACK `CREDENTIALS_PENDING` (retried like `RELOAD_BUSY`) stays as a safety net, so a cold start does not pay a backoff.
7. **Least privilege.** A key set is sent to a node only when the node's desired or newest revision declares it (the rule of step 6 still holds).

Other rules:

- **Fencing.** A node applies a set only if `(epoch, generation)` is greater than what it holds in memory; when it holds nothing (after a start), a set whose generation equals the generation of the fence on disk is accepted too, because that is the generation the node served before it stopped and the tombstones of the fence are applied with it, while an older set is refused; a delta only if its `(epoch, base_generation)` equals what it holds; in memory, the same epoch with a lower generation is refused, and an equal generation is an ACK when the digest matches and a NACK `GENERATION_CONFLICT` when it does not; a higher epoch only through the administrative fence. `generation` per key set rises by exactly 1 per change and is stored with the set.
- **Integrity.** `content_sha256` (full set) and `result_sha256` (the digest of the set a delta produces) are checksums against corruption and bugs; authenticity is the mTLS stream. A failing message is NACKed and the previous set stays active.
- **Delivery.** Only to nodes whose `Hello.capabilities` list `credential_sets`; a snapshot that declares a key set carries `credential_sets` in `required_capabilities`, so other nodes are shown `incompatible` instead of being sent a document they would NACK (the C2 §7.4 pattern).
- **Independence from rollouts.** A change goes to every capable node of the deployment set that declares the key set, canary cohort or not. It is not part of `SetPlan` and does not wait for an ACK of the configuration. In-flight old-generation snapshots keep working because policies read the live set (§5.5).
- **Beacon.** Each reconcile pass (5 s) that finds a stream's key set unchanged sends `CredentialSetStatus` at most every 10 s per stream. It proves the distributor consulted the database, which a heartbeat does not.
- **Standing in the node.** The snapshot types document their state as "owned by the snapshot, never process-global" (`snapshot.rs`, `policy_set.rs`). Credential state is the deliberate exception: a process-level `CredentialRegistry` of `ArcSwap` handles keyed by key set id, outside any snapshot, created by the managed client and cloned into each generation's policy state at prepare. A generation that no longer declares a key set drops its handle; the registry drops the set when no live generation references it. Both comments are amended to name the exception.
- **Persisted non-secret state.** The node writes `credentials.v1` in the cache directory (same 0700 directory, 0600 file, atomic replace and ownership checks as `snapshot.v1`, written before the ACK of a set or delta). It holds, per key set, `(epoch, generation)`, the tombstones `{lookup_id, until}` and revoked certificate fingerprints, and nothing else: no verifier, no key, no consumer. On start the node refuses any set or delta older than this fence (a set of the fence's own generation is accepted, see Fencing) and any id it lists, so a restart does not revive revoked credentials (§5.5). The verifier sets themselves are not persisted (D5).

### 5.3 Propagation and freshness bound

| Measure | Bound | Conditions and test |
|---|---|---|
| Control-plane commit to credential delta written on the stream | ≤ 2 s with `NOTIFY`, ≤ 7 s with lost notifications (C2 §7.3) | Real `gatewayd` and timestamps |
| Node decode, build and swap | Delta ≤ 5 ms; full set at the cap ≤ 100 ms, off the request path | Unit benchmark |
| **Revocation visible on a connected, acknowledging node** | p99 ≤ 3 s healthy, ≤ 10 s with lost notifications; applies to new requests including new requests on existing connections | Key set at its caps; 50 real nodes and 1,000 simulated streams (`fake_node`) on one distributor; revoke-then-request loop; the p99 is recorded with raw results |
| A node that does not acknowledge | The bound does not hold for that node until its outstanding message is acknowledged or the 120 s deadline closes the stream; it is then resynchronised. `/nodes` shows its generation lag | Test with a stalled fake node |
| **Mass reconnect and resync** | Not promised. At most 16 concurrent full sends of up to 2 MiB; the time for 1,000 simultaneous reconnects is measured and published | Test; a node meanwhile keeps its in-memory set and ages by the freshness bound |
| **Partitioned node** | Up to `max_stale_seconds` (default 900 s) and, with `accept_last_known`, up to `max_stale_seconds + stale_grace_seconds` (§5.4) | Test with the control plane stopped |
| Visibility | `/v1/status` per key set: `generation`, `entries`, `age_seconds`, `fresh`; `/nodes` shows the generation each node acknowledged; metrics §12 | Status and metrics tests |

The acceptance row for FR-31 reads: "revocation refused on every connected, acknowledging node within 3 s p99 (10 s with lost notifications) for a key set at its caps, 50 real nodes and 1,000 simulated streams; resync and partition bounds measured and published, not promised."

Freshness anchor: the monotonic time of the last `CredentialSet`, `CredentialDelta` or matching `CredentialSetStatus` for that key set. It is separate from the config staleness limit (NFR-05 asks for them to be judged separately) and does not use the `contact.v1` file.

### 5.4 Failure behaviour

Freshness posture lives in the configuration document only (`spec.credential_sets[]`, §11.1), so it rolls out, rolls back and is audited as a revision; the key-set API does not carry it (D-F).

| Situation | Result | Configurable |
|---|---|---|
| No set held yet (cold start, first connect, restart) | The node stays ready; requests to routes whose only authenticators read the key set get 503 `credentials_unavailable` (a route with another usable authenticator keeps the rules of §7.2); other routes serve. `/v1/status` shows the key set as `pending`. The configuration the node cached is applied at start without waiting for key sets: a snapshot from the control plane that declares a set the node does not hold is NACKed `CREDENTIALS_PENDING` and sent again, but the cached one is not. A restart with the control plane down therefore keeps public routes up (C3 §16.3, NFR-05) | D-C |
| Set older than `max_stale_seconds` | `when_stale: reject` (default): 503 `credentials_stale` on routes that bind the key set; other routes keep serving and readiness is unchanged | `when_stale: accept_last_known` accepts keys in the last set (never unknown or expired keys) for at most `stale_grace_seconds` more (default 86,400, at most 604,800), after which it rejects; counted in `gatewayd_credential_stale_accepts_total`, warned by `gatewayd check` |
| Control plane down | As above after `max_stale_seconds` | — |
| Database down, distributor and nodes healthy | The beacon is not sent, so API-key routes behave as a control-plane outage after `max_stale_seconds`, while config routes keep serving (separate staleness) | — |
| Set or delta fails digest, size or fencing | NACK, previous set stays, event `credential_set_rejected` | No |
| Unknown, wrong, expired, revoked, resurrected key | 401 `unauthorized` with `WWW-Authenticate: ApiKey header="<name>"` (the scheme name is a convention, not a registered scheme; D8) | No |
| Valid key, route requires a scope the consumer lacks | 403 `forbidden` | No |
| Introspection endpoint down | 503 `introspection_unavailable`; fail closed | Deadline and cache only (§6.3) |
| Client certificate absent where required | 401 `unauthorized` | — |
| Process restart | The fence and tombstones survive (`credentials.v1`); the verifier sets do not: API-key routes are unavailable until the first set arrives (first row). A deployment that must serve API-key routes through a restart with the control plane down needs the standalone file source, a follow-up (D3) | — |

What the NFR-05 test (control plane down 30 minutes) asserts for E2: static routes and JWT routes behave as before; routes that bind an API-key set serve until `max_stale_seconds` after the last beacon and then answer 503 `credentials_stale` (default); with `accept_last_known` they keep serving within the grace.

`fail-open` as "accept anything" does not exist. The only open choice is `accept_last_known`, which can accept a key revoked during the partition for at most `max_stale_seconds + stale_grace_seconds` (that is the stated trade-off).

### 5.5 Established connections, streams and restores

Authentication is evaluated at the start of every request, including every request on a keep-alive or HTTP/2 connection, against the live set. A key revoked at second 0 is refused on the next request of the same connection.

A request already admitted keeps running: SSE, WebSocket (after upgrade) and gRPC streams started with a key that is later revoked continue until they end or hit the existing stream idle and generation-drain limits. This is the same behaviour as V6 for configuration (TD §8: "revocation darurat menggunakan drain aktif"). Actively cutting streams by credential would need a registry of live streams by credential id and a cancellation path; it is deliberately not in v1 (D6) and is written into the runbook as an emergency step (restart or drain the node). For clients that must not keep a stream longer than their key, `expires_at` plus the client's own reconnect is the only bound.

Restores: after restoring an older control-plane database, previously revoked keys exist again in it and its generation counters are behind. The administrative fence (C2 §6) is required to publish after a restore. A node that received a revocation keeps refusing the id until its original expiry, whether or not it restarted, because the tombstone is in `credentials.v1` and in memory; a node that never received the revocation (it was offline, or the revocation was made after the backup and lost) cannot know it. The runbook therefore requires, after a restore, that revocations made after the backup time are re-applied from the audit log of a surviving replica or the operator's records. FR-47's "no revived access" is met for every node that ever saw the revocation; the residual case is listed in §20.2.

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
| `required_claims` | array ≤ 8 of `{name, one_of}` | `[]` | A top-level claim, string or array of strings, must equal or contain one of 1–16 listed values. This is how an operator rejects ID and refresh tokens that the IdP signs with the same keys: for example the claim an IdP uses to mark the token kind (for example Keycloak `typ`, Cognito `token_use`; claim names are operator input and are checked against the IdP's documentation at pre-coding, §22). `aud` stays checked by the policy audience. |
| `identity.scope_claims` | array ≤ 4 of claim names | `["scope","scp"]` | Where scopes come from: a space-delimited string (`scope`) or an array of strings (`scp`). Values are unioned. |
| `identity.role_claim` | claim path, ≤ 4 segments | none | Roles from an array of strings at the path (for example a nested realm claim). |
| `identity.tenant_claim` | claim name | none | Tenant slug, if the IdP provides one; otherwise the consumer's tenant is the `default` slug. |
| `identity.claims` | array ≤ 8 of claim names | `[]` | Top-level string claims retained in the identity for `authorization.require.claims`; nothing else from the token is kept. |
| `identity.forward` | bool | false | §7.5. |

Bounds enforced at validation time: scopes and roles each ≤ 64 values of ≤ 128 bytes of visible ASCII; a token that exceeds them is refused 401 (fail closed: truncation could drop a value that a `deny` rule needs). The token's `sub` remains the identity subject and becomes the consumer `jwt:<sub>` **only** if `sub` matches the consumer id pattern `^[a-z0-9][a-z0-9-]{0,62}$` (§7.4 on namespaces); otherwise the consumer is absent and consumer-based conditions evaluate false. A token without the tenant claim gets tenant `default`. No claim is trusted before the signature is verified (the code already reads claims after the signature check).

### 6.3 Opaque tokens: introspection

New policy kind `introspection` (slice E2c). The gateway sends the presented bearer token to a configured RFC 7662 endpoint and trusts only an HTTPS response.

| Field | Type, bounds | Default | Meaning |
|---|---|---|---|
| `endpoint` | HTTPS URL with a DNS host, ≤ 2048 | required | Parsed with the same rules as `jwks_url` (`parse_jwks_url`: no IP literal, no user info, no fragment). Never derived from the request. Redirects are not followed. |
| `ca_file` | path under `files.allowed_roots` | system store | When present it **replaces** the system store for this endpoint (it does not add to it), so a private IdP is trusted alone. |
| `issuer`, `audience` | strings ≤ 512 | required | The response must carry `iss` equal to `issuer` and `aud` containing `audience`; a response without them is treated as inactive. |
| `client_auth` | `{type: "client_secret_basic", client_id, client_secret_ref}` or `{type: "bearer", token_ref}` | required | Credentials for the endpoint, always secret references (§9). |
| `timeout_ms` | 100–5000 | 1500 | Whole call: connect, TLS, request, body; enforced as one deadline per call. The route's total deadline also ends a request's wait for it (504 `deadline_exceeded`); the call itself continues to its own deadline. |
| `cache_ttl_seconds` | 0–300 | 30 | Upper bound on how long an `active` result is trusted; the effective TTL is the lesser of this and the token's `exp - now`. |
| `negative_cache_seconds` | 0–60 | 5 | How long an inactive result is remembered. It blunts repeats of the same bad token only; it does nothing against distinct random tokens (see the miss limiter below). |
| `max_cache_entries` | 100–100000 | 10000 | Bounded, per policy: one lock guards the whole cache of a policy (it is not sharded, and the cost of that lock is not measured); when full, only expired entries are evicted and a new token is verified without being cached. The answers of a policy are also bounded by a fixed 64 MiB budget of estimated size (§13 Node memory); past either bound a new answer is not cached. |
| `max_in_flight` | 1–256 | 32 | Concurrent calls to the endpoint. |
| `miss_limit_per_ip` | 1–1000 per minute | 60 | Calls to the endpoint that one client IP may cause per minute through cache misses (§ below). |
| `identity.*` | as §6.2 | `scope_claims` default `["scope"]` | Read from the response. |
| `required_claims` | array ≤ 8 of `{name, one_of}` | `[]` | The match of §6.2, applied to the top-level members of an active response: a member that is missing or has none of the listed values makes the token inactive. This is how an operator refuses ID and refresh tokens from a provider that marks the token kind in a member other than `token_type` (Keycloak `typ`, Cognito `token_use`). |

Behaviour:

- **Before any outbound call.** The token must be at most 4,096 bytes and match the RFC 6750 `b64token` grammar (`[A-Za-z0-9._~+/-]+=*`); anything else is refused without a call with the answer of an inactive token (401 body code `unauthorized`, challenge `WWW-Authenticate: Bearer error="invalid_token"`, the same as the `jwt` policy). The outbound request is `POST` with `Content-Type: application/x-www-form-urlencoded`, body `token=<percent-encoded token>&token_type_hint=access_token`, `Accept: application/json`, and the configured client authentication.
- **Pre-authentication miss limiter.** A cache miss costs an outbound call and an unauthenticated client can mint distinct random tokens at will, so a per-source-IP limiter on misses (built on the existing `rate_limit.rs` machinery, key `introspection:<client ip>`) runs before the call. **Only the request that leads a call is charged** (the first one for a token that is not cached and has no call in flight; requests that wait for that call are not), a client over its limit gets 429 `rate_limited` with `Retry-After` and causes no call, and a charge is given back when the call was not made (`max_in_flight` reached) or failed (an outage is a 503, never a 429). An IPv6 client is keyed by its /64 (`introspection:<prefix>/64`) and an IPv4-mapped address as its IPv4 address. The refusal is logged with its own `auth_reason` `limited` so it is told apart from a route's `rate_limited`. `max_in_flight` caps the total; the two together bound what a flood can do to the IdP (threat 12).
- **Cache key**: `HMAC-SHA-256(per-process random key, token)`; the token itself is not retained. Entries hold the identity and an expiry on the monotonic clock.
- **Singleflight**: concurrent requests for the same token hash share one call (the first is its leader; the others wait for its answer). The call runs as a task of its own, so a request that stops waiting for it (the route's total deadline passes, or the client goes away) does not cancel it: the call goes on within its own deadline, caches its answer for later requests and hands it to the requests still waiting. Beyond `max_in_flight`, further misses fail immediately with 503 `introspection_unavailable` (no queue, no waiting beyond the deadline).
- **Response checks**: HTTP 200, `Content-Type` JSON, body ≤ 64 KiB (read with a hard cap, not buffered unbounded), `active` a boolean true, `iss` and `aud` as above, `exp` required for caching (absent: not cached beyond one request), `nbf` and `iat` in the future (beyond 60 s skew) make the token inactive, `token_type` absent or `Bearer`/`bearer`; scopes and roles bounded as §6.2.
- **Failure**: transport error, timeout, redirect, non-200, non-JSON, oversize: 503 `introspection_unavailable`, **fail closed, no stale-while-error**. A cached `active` entry is still honoured until its own expiry during an outage; that is the bound of the outage tolerance and equals the revocation freshness (`cache_ttl_seconds`).
- **Inactive**: 401 `unauthorized` with `WWW-Authenticate: Bearer error="invalid_token"`.
- **Why on the request path**: unlike JWKS (a background fetch), the check is a per-token network call. It runs on Pingora's async connector, never blocks a worker thread; DNS resolution must not block either (§22 O3).
- **Where the code lives.** `PolicySet::evaluate` and `policy_step::enforce` are synchronous today and `gateway-policy` has no network dependency. The introspection step is therefore an async step in `gateway-runtime` (it owns the HTTP client), called from `request_filter` between authentication and authorization; `gateway-policy` keeps only the pure parts (the cache, the response checks, the identity extraction), so the crate stays free of I/O. Making the evaluation async is part of E2c, not a change to E2b1 or E2b2.
- **Acceptance criteria that E2c must meet** (not left to implementation judgment): redirects refused; response body cap enforced while reading; one deadline per call; the 4,096-byte and `b64token` gates; the miss limiter; no worker thread blocked during a 5 s endpoint stall (test with a stalled fake endpoint while other routes keep their latency).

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

The existing `Identity { policy_id, subject }` users (`proxy.rs` `ctx.identity`, the access log `jwt_policy`, the `jwt_subject` rate-limit key) keep working; `jwt_policy` is kept and the new `auth_policy`/`auth_method` fields are added (§12). Scopes, roles and claims of API keys and client certificates are `Arc` clones of the consumer record: no per-request allocation. Identity is request-scoped and is never stored beyond the request. The `consumer` value is method-qualified, `api_key:<id>`, `jwt:<sub>`, `introspection:<sub>`, `client_cert:<id>`, so a JWT whose `sub` equals an API consumer's id is a different consumer and never inherits its rules or its rate-limit bucket (D-J).

### 7.2 Several authenticators on one route

A route may bind: at most one `api_key`, one bearer-type (`jwt` or `introspection`) and one `client_cert` policy. Rule: **every credential the client presents must verify, and at least one must be presented.** A request with a valid key and an invalid bearer token is 401 (no silent fall-through, so a broken credential never hides behind a working one). The identity is that of the first verified policy in `policy_ids` order; the others add nothing. Presence: the configured API key header; an `Authorization` header with the `Bearer` scheme; a verified client certificate on the connection. With none present, the 401 carries one `WWW-Authenticate` challenge per bound method that has a scheme (a client certificate has none), whatever the order of the bound policies (as built in E2d-1).

### 7.3 Scopes, roles and claims by method

| Method | Scopes | Roles | Tenant | Consumer |
|---|---|---|---|---|
| API key | Consumer record | Consumer record | Consumer record | `api_key:<consumer id>` |
| JWT | `identity.scope_claims` | `identity.role_claim` | `identity.tenant_claim` or `default` | `jwt:<sub>` if `sub` is a consumer id |
| Introspection | Response fields per `identity` | Same | Same | `introspection:<sub>` if a consumer id |
| Client certificate | Mapping row's consumer | Same | Same | `client_cert:<consumer>` |

### 7.4 The `authorization` policy

New kind, bound to a route like any policy. A route that binds an `authorization` policy must also bind an authenticator (`MISSING_DEPENDENCY`, the pattern of `jwt_subject`). Evaluation after authentication, before rate limits. `consumers_any` entries must carry the method prefix of §7.1 (`api_key:acme`); an entry without a known prefix is `INVALID_VALUE`, the part after the prefix must be a consumer id, and an entry whose method no policy of the route produces is `MISSING_DEPENDENCY`, so a rule written for one method cannot match another.

```json
{ "id": "orders-read", "kind": "authorization",
  "require": { "scopes_all": ["orders:read"], "roles_any": ["partner", "staff"],
               "tenants_any": ["acme"], "claims": [{ "name": "region", "one_of": ["eu", "apac"] }] },
  "deny":    { "consumers_any": ["api_key:suspended-partner"], "scopes_any": ["orders:blocked"] } }
```

| Rule | Behaviour |
|---|---|
| Deny precedence | Any `deny` condition that matches refuses the request 403 `forbidden`, before `require` is looked at. A `deny` that lists several fields matches if any one field matches. |
| Require | Every listed `require` field must hold: `scopes_all` all present; `scopes_any`, `roles_any`, `tenants_any`, `consumers_any` at least one present or equal; `claims` each entry: the retained claim equals one of `one_of`. A claim not retained by `identity.claims` is absent, so the condition fails (default deny). |
| Several policies | A route may bind several `authorization` policies; all must pass (intersection), any deny refuses. |
| No authorization policy | For `api_key`, `introspection` and `client_cert` (new kinds) a route that binds one of them must also bind an `authorization` policy, or the authenticator must set `allow_any_authenticated: true` to say that any valid identity passes (`MISSING_DEPENDENCY` otherwise), so a new authenticator is never silently "any holder of a key". The existing `jwt` policy keeps its behaviour (authentication-only is allowed) to leave current documents valid; `gatewayd check` warns about a `jwt` route without `authorization` (D-B). "Protected" in FR-33 means "the route binds an `authorization` policy"; with one bound, an identity that lacks what it asks for is denied, never allowed by omission. |
| Empty policy | `require` and `deny` both empty or absent is refused at validation. |
| Bounds | Each list ≤ 32 values, each ≤ 128 bytes of visible ASCII without spaces; ≤ 8 `claims` entries. |
| Not ABAC | No expressions, no request attributes (path, method, body); path and method scoping is what routes already do. |

Error body for 403: `{"error":"forbidden"}` with the gateway error shape used today; no list of missing scopes (no oracle). The access log's `policy` outcome gains `forbidden`.

### 7.5 Identity headers

- **Always strip, with normalisation.** A header name is compared after normalisation: ASCII lower-case, then every `_` replaced by `-`. A request header whose normalised name equals `x-zaaf-auth` or starts with `x-zaaf-auth-` is removed, **all occurrences** (duplicate header lines and, on HTTP/2 or HTTP/1.1, any case). This covers `X-Zaaf-Auth-Consumer`, `x_zaaf_auth_consumer`, `X_ZAAF_AUTH_CONSUMER` and mixed forms, because CGI-style upstreams (and some frameworks and proxies in front of them) map `_` and `-` to the same variable name, so an unstripped underscore variant would reach the application as the trusted header. The strip runs at the start of `request_filter` (step 1b of §7.6), before anything reads headers, on every route and listener, authenticated or not, and **again in `upstream_request_filter`** next to `sanitize_forwarding_headers` (`crates/gateway-runtime/src/proxy.rs:493`) before the opt-in identity headers are set, so nothing a filter, plugin or other code added in between survives. The same normalised test is used by `is_protected_request_header` (`crates/gateway-config/src/protected.rs:25-28`, today a literal prefix test), so `request_header_modifier`, Lua and Python plugins cannot set any variant, and Lua's input hides it. This is the "spoofed identity header" control of FR-33, and it also keeps FR-49's future identity assertion off the client path.
- **Optional forward**: a policy with `identity.forward: true` (all four authentication kinds) sets, after authentication, `x-zaaf-auth-method`, `x-zaaf-auth-consumer`, `x-zaaf-auth-tenant`, `x-zaaf-auth-scopes` (space-separated, ≤ 2 KiB), `x-zaaf-auth-roles` (space-separated, ≤ 1 KiB), `x-zaaf-auth-credential` (lookup id or certificate fingerprint prefix; never a secret). Values are validated visible ASCII; oversize values are not truncated but dropped with the header and a counter. Default false: nothing new reaches upstreams unless configured. Only the hyphen spelling is ever sent.
- **Credential forwarding**: for `api_key`, `forward_credential` (default **false**) controls whether the key header reaches the upstream; by default it is removed in `upstream_request_filter`, so a key is never disclosed to a backend. The removal also covers the underscore and case variants of the configured header name (the header name itself may not contain `_`, §4.2, but a client can send one). For bearer policies the existing behaviour (header forwarded) is kept for compatibility and `forward_credential` (default **true** for `jwt` and `introspection`) can turn it off. The removal runs after route filters and before plugins see the request, so a plugin never receives the key; a `request_header_modifier` that names the bound API key header is refused at validation like any other protected header (`check_header_operations` in `structure.rs` reports "is managed by the gateway and cannot be modified").
- **Plugin inputs.** Lua and Python plugin input already hide credential headers; the configured API key header name is added to the hidden set for routes that bind the policy. Both lists need the addition: `CREDENTIAL_HEADERS` in `crates/gateway-lua/src/input.rs` and the separate `CREDENTIAL_HEADERS` in `crates/gateway-config/src/python_plugin.rs` (lines 44 and 153).
- **Compatibility.** A document that today sets or removes a header with the `x-zaaf-auth` prefix or any `_` variant of it in `request_header_modifier` or in plugin configuration will fail validation after E2b1. This is a deliberate, narrow break, recorded in the release notes and covered by a compatibility test (§15).

### 7.6 Request order

E1 §7 order, with the new steps in bold:

1. Client IP; **1b strip `x-zaaf-auth*` (normalised, all occurrences)**; 1a staleness gate; 2 admission and limits; 3 route match; 4 CORS decision; 5 `ip_access`; 6 preflight answer; 7 stream and deadline setup; 8 route filters; **9a authentication** (api key, bearer, client certificate: §7.2); **9b authorization**; 9c rate limits (key `client_ip`, `jwt_subject` or the new `consumer`); 10 plugins; upstream (`upstream_request_filter`: **strip again, then opt-in identity headers and credential removal**); response header modifier; CORS response headers.

The strip comes first so that CORS evaluation, route matching and `ip_access` never see an identity header, and there is one numbering: step 1b precedes everything that reads request headers.

Rate-limit key `consumer`: the existing `RateLimitKey` enum gains `consumer`, keyed by `policy id NUL method-qualified consumer` (§7.1), requires an authenticator on the route (`MISSING_DEPENDENCY`), per node like every local limit. It is the minimal piece without which API keys have no per-caller limit until E8; it is not a quota.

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
| `ca_file` or `ca_ref` | exactly one; PEM bundle, 1–50 certificates | required | Trust anchors. A certificate chain served by the client is verified against these; the server never fetches issuers. `ca_ref` is a secret-bundle id (E2a); in managed mode a file path must lie under `files.allowed_roots`. A managed node counts a `ca_ref` as a reference of the revision, and the secret is held in memory only, so a node that restarts while the control plane is unreachable cannot start the listener (use `ca_file` there). |
| `max_chain_depth` | 1–8 | 3 | Verification depth: the number of intermediate CAs a chain may contain between the leaf and the trust anchor (OpenSSL's depth), so 1 allows leaf, one intermediate and the root. |

Only on `protocol: HTTPS` listeners (`MISSING_DEPENDENCY` otherwise). Purpose is `clientAuth`: a certificate whose extended key usage does not include client authentication fails verification; a certificate with no extended key usage extension at all is accepted, because RFC 5280 reads its absence as no restriction (as built in E2d-1, pinned by `test_a_certificate_without_extended_key_usage_is_accepted`). Checks at the handshake: chain to a trust anchor, validity window (`notBefore`/`notAfter`), purpose, depth. Not checked: hostnames (a client certificate is not a host certificate), revocation (§8.5).

### 8.3 Identity mapping: policy `client_cert`

```json
{ "id": "partner-mtls", "kind": "client_cert",
  "credential_set": "partner-certs",
  "mappings": [ { "san_uri": "spiffe://example.org/partner/acme", "consumer": "acme" } ],
  "identity": { "forward": true } }
```

`credential_set` (managed, dynamic) and `mappings` (static, in the document, ≤ 1,000) are exclusive. Each mapping has exactly one of `san_uri`, `san_dns` (exact, lower-case, no wildcard) or `spki_sha256` (64 hex characters of the leaf's public-key hash) plus `consumer`; the consumer's tenant, scopes and roles come from the consumer record in the key set (dynamic form) or from optional `tenant`, `scopes`, `roles` on the mapping (static form). Subject CN matching is not offered: it is not an identity under RFC 6125 practice. Match order: SPKI pin, then SAN URI, then SAN DNS; a certificate that matches two rows with different consumers is refused (`ambiguous`, 401), never "first wins". A verified certificate without a mapping is 401 (log reason `unmapped`). Every row that matches counts, across the three kinds; rows of one consumer agree and the strongest kind (SPKI pin, SAN URI, SAN DNS; ties by document order) supplies the tenant, scopes and roles. The static `revoked` list holds entries `{cert_sha256}` or `{spki_sha256}` (64 lower-case hex characters, at most 1,000, unique).

Dynamic form (built in E2d-2): the document declares `credential_sets: [{"id": "partner-certs", "kind": "client_cert", ...}]` and the policy names it with `credential_set`; with it `mappings` and `revoked` must be absent, even as `[]`. The key set has `kind: "client_cert"`, fixed at creation. A credential of the set is a registered certificate match `{match_kind, match_value, consumer, expires_at}` (`match_kind` `san_uri`, `san_dns` or `spki_sha256`, `match_value` in the grammar of the static form, an entry has an id of 10 random bytes shown as 16 base32 characters) and has no secret half, no `mac` and no verifier key. Its revocations are of two kinds: an entry is removed by its id (the certificate is then `unmapped`), and a certificate SHA-256 fingerprint or an SPKI pin is denied, registered or not, until `until` (`revoked`, 401). `until` is at least one minute and at most 1,830 days ahead, whatever the key set's `max_lifetime_days` (a revocation must not lapse while the certificate is still valid); for a certificate fingerprint it is the certificate's `notAfter` or later, for a key pin the operator chooses the time after which no certificate of the key can still be accepted; a later `until` extends a revocation and a shorter one changes nothing. Entries and revocations count together toward the 10,000 of §4.3 until their expiry; a revocation that would pass the cap, or the 1.8 MiB of §5.2 (the size is estimated from the real lengths of the match values), is refused with 409 `credential_set_full`, while removing an entry by id never is. The three kinds of match are checked as in the static form: all rows that match count, two consumers are `ambiguous`, and the strongest kind supplies the claims. The consumer's tenant, scopes and roles come from the consumer record. A request to a route whose only authenticators read a key set that the node does not hold (`pending`) or holds older than `max_stale_seconds` allows (`stale`, posture `reject`) is 503 `credentials_unavailable` or `credentials_stale`, whether or not a certificate was presented, and never an identity (a certificate the listener has already refused, as `untrusted` or `malformed`, is refused for that reason with a 401, which needs no set); a route that also binds another usable authenticator (a `jwt` policy, a static `client_cert` policy, or a key set policy whose set is usable) keeps the presence rules of §7.2. Mapping edits and revocations then use the same channel, bounds and latency as API keys (§5), with no configuration rollout. The node's fence (`credentials.v1`) keeps the revoked fingerprints and pins with their `until`, in the same file as the tombstones, and nothing about the entries. Revisions that declare a `client_cert` set require the capability `client_cert_sets` (§11.3).

### 8.4 Reading the certificate

Pingora's TLS acceptor calls `handshake_complete_callback` after the handshake and stores what it returns in the connection's `SslDigest.extension`. The listener installs a callback that reads `peer_certificate()` once per connection, extracts `{sha256 fingerprint, SPKI sha256, SAN URIs and DNS names (≤ 16 each), not_after}` into a small `ClientCertInfo` and returns it; `request_filter` reads it from `session.digest()`. Nothing is parsed per request. A certificate with more than 16 SANs of a kind, or one that cannot be read, is read as malformed and fails closed: the callback cannot abort the handshake, so the handshake completes and every request of that connection that binds a `client_cert` policy is refused with 401 and `auth_reason` `malformed`.

### 8.5 Revocation, expiry and long-lived connections

| Aspect | Behaviour |
|---|---|
| Expiry | `not_after` is stored in `ClientCertInfo` and compared to the wall clock on **every request**, so a certificate that expires on a keep-alive connection is refused on the next request (the TLS stack only checks at the handshake). |
| Revocation | A distributed deny list of certificate fingerprints and SPKI pins (dynamic form) or the `revoked` list of the static form, checked on every request. Same propagation bound as API keys (§5.3). No OCSP or CRL fetch on the request path: it adds latency and an availability dependency, and the CP–DP stream already has no CRL (C2 §13). Operators are told to use certificates valid for at most 30 days. A CRL file option is a follow-up (D7). |
| Resumption | The verified peer certificate is part of a resumed TLS session, so a CA removed from the trust bundle must not be honoured through resumption: listeners with `client_auth` disable session tickets (`SSL_OP_NO_TICKET` **and** `set_num_tickets(0)` for TLS 1.3, which the option alone does not stop), turn the server session cache off and set a session id context, at some handshake cost. Fingerprint revocation applies to resumed sessions anyway because it is checked per request. Both settings are verified against the pinned `openssl` and Pingora versions by a test that attempts resumption (§22 O2). |
| Trust-bundle generation | The bundle is versioned. `ClientCertInfo` stores the trust-bundle generation under which the connection's certificate was verified, and every request compares it with the listener's current generation (one atomic load), on every route of the listener whether or not the route binds a `client_cert` policy. A mismatch (a CA was removed or replaced after the handshake) is 401 `unauthorized` with `auth_reason` `untrusted`; the refusal is a gateway error response, which ends an HTTP/1.1 connection, so a connection verified under a removed CA cannot keep serving for days (on HTTP/2 each request is refused). Test: remove the CA, then the next request on a live keep-alive connection is refused. |
| Long-lived streams | A WebSocket, SSE or gRPC stream admitted before expiry or revocation continues (as §5.5). New requests on the same connection are refused. |
| CA rotation | Add the new CA to the bundle (old and new together), roll it to nodes, issue new leaf certificates, remove the old CA. Mappings by SAN survive leaf rotation; SPKI pins need both pins listed during the overlap. |
| Hot reload of the trust bundle | Built and tested (E2d-1, O1 answered yes): the bundle (file or `ca_ref`) is read again at every reload and swapped without a restart by setting the verify store per connection in the certificate callback; the next handshake uses it, and connections verified under a removed or replaced CA are refused by the trust-bundle generation. Mode, depth and the presence of `client_auth` are `RESTART_REQUIRED` in v1. A bundle that cannot be read refuses the reload and keeps the old one. |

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

The carrier is source-neutral. What fills `Snapshot.secrets` is a **provider** (§9.7): in managed mode the PostgreSQL tables of §9.2, in Kubernetes-native mode the Kubernetes source adapter reading Secrets. The node does not know which.

### 9.2 Control-plane storage

New tables (migration `0004_secrets.sql` for E2a, `0005_credentials.sql` for E2b2, §10.2). Secret values are stored as envelope ciphertext:

- A random 256-bit data key per secret version encrypts the value with **AES-256-GCM** (random 96-bit nonce, `cryptography`'s `AESGCM`); additional authenticated data binds `(set_id, secret_id, version, kind)` so a row cannot be copied under another id.
- The data key is wrapped with a **key-encryption key (KEK)** that lives outside the database, with **AES-256-GCM** as well (a second random 96-bit nonce; so each row has two nonce columns, `nonce` for the value and `wrap_nonce` for the wrapped key; the wrapping AAD is `(kek_id, "wrap-v1")`). The KEK is a 32-byte file read at start, identified by `kek_id` stored with each row. Wrapping goes through a small `KeyWrap` interface so a KMS adapter can replace the file later (D4).
- `verifier_keys` rows use the same scheme; their value AAD is `(set_id, key_set, vk_version, "verifier-key")`.
- The API never returns a secret value after creation (write-only): endpoints return metadata (`id`, `version`, `kind`, `sha256`, timestamps, `retired_at`, `revoked_at`). The `sha256` of a high-entropy secret reveals nothing usable; of a low-entropy one (a short client secret) it could, so metadata exposes only the first 8 hex characters.
- The control-plane API process (accepts new values) and the distributor (reads values to send) both need the KEK in v1; the HTTP surface and the audit log never hold plaintext. Splitting write and read with an asymmetric wrap is listed as a hardening option (D4).
- Every `verifier_key` is generated by the control plane (32 random bytes), never uploaded.
- Backups: the database backup holds ciphertext only; the KEK is backed up separately. Losing the KEK loses the secrets (re-upload and new credentials), documented in the runbook.
- **KEK file check.** The file must have mode 0400 or 0600 **and** be owned by the user the process runs as; startup refuses otherwise. This adds an owner check to the C2 §7.1 mode check it is modelled on (the distributor's TLS key check), which today verifies the mode only.

### 9.3 Transport and envelope

- Encryption in transit is the existing CP–DP mTLS stream (TLS 1.2 minimum on the node side, `crates/gateway-distribution/src/connector.rs`; the minimum on the distributor side is checked in §22 O5). **Decision D-D (decided 2026-12-24):** a stream that carries private keys and verifier keys does not run below TLS 1.3. The owner chose TLS 1.3 on both the distributor and the node in the E2a release (the stream is gateway-to-gateway, so no third-party client is affected), and the upgrade notes say so. As built: the node's minimum is TLS 1.3; the distributor's gRPC server cannot set a minimum version, so the distributor does not send a snapshot that carries secrets on a stream whose negotiated version is not `TLSv1.3` and shows `held_reason: "tls_version"`. No secret travels on any other channel, and none is added to the HTTP admin API's responses.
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

### 9.4 Node handling and redaction

- **Memory only.** The disk cache (`snapshot.v1`, `contact.v1`) never contains secret values (`secrets: Vec::new()` in `cache.rs`; the no-secrets test of C3 §16.5 grows to cover bundle contents). A node restarted while the control plane is down cannot activate a cached revision that has `*_ref` fields; it waits for the stream like a cold start (the C3 startup wait). Deployments that must restart with the control plane down keep using mounted files for listener TLS (`certificate_file`/`private_key_file` still work and are mutually exclusive with the refs). Persisting secrets encrypted on the node (a TPM or a systemd credential) is not in v1 (D5). The only credential-related file on the node is the non-secret fence file `credentials.v1` of §5.2.
- **Types.** Secret bytes live in one `Secret` newtype (new module in `gateway-distribution`) with no `Serialize`, no `Display` and no `Clone`, and a hand-written `Debug` that prints `[redacted]`. The prost-generated `SecretMaterial` derives `Debug` and `Clone` and would print or copy the value, so: `envelope::verify` moves `value` out of the message with `std::mem::take` into a `Secret` as soon as the digest is checked, leaving an empty vector in the message; the message type used past that point is a wrapper without `Clone`; and the generated `Debug` is replaced by a redacting implementation if the pinned `prost-build` supports `skip_debug` (otherwise a wrapper type owns the field and the generated type is never formatted; §22 O13). A `{:?}` canary test formats every type that can hold a value. The buffers of the received protocol message (the decode buffer of tonic/prost) are **not** zeroized: that is an accepted residual risk, listed in §20.2 beside `mlock`. The value is zeroized on drop, which needs a small zeroizing dependency (`zeroize`, to be checked against the dependency baseline, §22 O4) or an in-tree helper with volatile writes.
- **Plaintext on the Python side.** In the distributor, decrypted values exist only inside the cached snapshot that is about to be sent and in the one `CredentialSet` message being built; they are not logged, not placed in exceptions (exceptions carry ids), and are dropped with the cache entry. Python cannot guarantee zeroing; this is stated, not hidden.
- **Consumption, then drop.** A private key is parsed into an OpenSSL key object at prepare, then the PEM bytes are zeroized; the verifier key becomes an HMAC key object and the raw bytes are zeroized; the introspection client secret stays in a `Secret` for the policy's life. Only the `Arc<Snapshot>` generation that uses a secret holds it; when the generation drains, it is freed.
- **Errors never echo.** Parse failures of secret material report `SECRET_INVALID` or `TLS_INVALID` with a pointer, not bytes (consistent with `tls.rs`: "Messages never contain file paths, file contents or key material").
- **Process hardening.** `LimitCORE=0` in `deploy/vm/gatewayd-managed.service` and `gatewayd.service`, `PR_SET_DUMPABLE` cleared at startup, swap guidance in the runbook (encrypted or disabled swap; `mlock` of OpenSSL heap pages is not achievable and is accepted as residual risk, §20). The control plane and the distributor hold the KEK and all plaintext, and `deploy/` has no unit for them today: E2a adds example units with `LimitCORE=0`, `NoNewPrivileges`, a private tmp, and the same dumpable setting at process start (D-I).
- **Never visible**: `/v1/status`, `/metrics`, `explain`, `check`, the access log, event lines, panics and `ApplyError` messages carry ids, versions, counts and ages, never values (§12).

### 9.5 Listener certificates from references

The `tls` object gains an alternative form: `{ "certificate_ref": "<id>", "private_key_ref": "<id>" }`, exactly one form per listener (`INVALID_VALUE` when mixed). With references a managed node builds the TLS acceptor from bundle material, and a certificate **rotation** is a new revision that pins new versions: the listener's certificate is served through Pingora's `certificate_callback` (an `ArcSwap` cell updated by the new generation), so rotation needs no restart. If the callback route proves unusable (§22 O1), the listener TLS change stays `RESTART_REQUIRED` and E2a ships delivery only, with rotation by rolling restart; the feature matrix says which (D17).

The same mechanism serves the Kubernetes source: K1 reads Kubernetes TLS Secrets itself (the control-plane database does not exist in Kubernetes-native mode) and supplies them as `SecretMaterial` through the provider seam of §9.7; the node side is identical. E2 provides the transport, the reference fields, the node handling and the rotation behaviour; the Kubernetes source decides which Secrets to read and how to name them.

### 9.6 Rotation, revocation and rollback of a secret

| Event | Behaviour |
|---|---|
| New version | `POST .../secrets/{id}/versions`; the old version stays usable. Nothing changes on nodes until a revision pins the new version. |
| Roll out | A publish pins the newest non-revoked version of every referenced secret into `revision_secrets`; the usual canary path applies. |
| Retire | Marks a version not selectable for new pins; older revisions still pin it, so rollback works. A version unreferenced by every retained revision may be purged after 30 days. |
| Revoke | Marks a version unusable immediately: new pins refuse it (`SECRET_REVOKED`, 422 at publish preflight), a rollback to a revision that pins it is refused with the same code (TD §11: rollback must not revive revoked credentials), and the distributor holds back any snapshot that pins it (§9.3). Nodes that already hold it keep using it until a revision without it reaches them: revoking a leaked TLS key is therefore followed by an immediate publish of a revision that pins a new version (documented procedure, tested). |
| Delete | Only after revoke or retire plus no reference; ciphertext rows are removed, audit rows stay. |

### 9.7 What K1 needs from E2a (and the provider seam)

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

K1's own decisions (which Secrets to read, RBAC, `tls_secrets` allow-list, how ids and versions are derived from Secret content) stay in the K1 spec. Decision **D-H** (decided 2026-12-24): the provider seam exists from the start, rather than the PostgreSQL store being the only provider in E2a with K1 reaching the distributor core by its own extraction; it costs one small interface and removes a later rewrite of the envelope path.

### 9.8 KEK and verifier-key rotation

| Item | Rule |
|---|---|
| KEK rotation | Several KEKs can be loaded at once (`kek_id` per row); the newest wraps new rows, any listed one unwraps old rows. The command `gateway-control rewrap-secrets --config FILE [--dry-run]` re-wraps the data key of every secret version and of every verifier key that is not under the active KEK (the `secrets.active` key of the configuration, so there is no `--from` or `--to`), one statement per version in autocommit mode (no batch transaction; an interrupted run is finished by running it again), reads no secret value and prints counts only (they include the verifier keys as well as the secret versions): already under the active key, rewrapped (or would rewrap), failed, and the key ids of the versions that failed. Exit 1 when some version names a key that is not configured. Procedure: add the new key and make it active, restart the control plane and the distributor, run the command, run it with `--dry-run` again (a version written under the old key during the run shows up there), remove the old KEK from the configuration only when no backup that must stay restorable needs it, and restart both processes. Test: rewrap with a concurrent publish; wrong KEK; an interrupted run resumes. |
| Verifier-key rotation | A new `vk_version` is generated; new credentials use it; existing credentials keep verifying under the old version until they expire or are rotated; the old version is retired when no unexpired credential references it. Nodes receive both versions in the set during the overlap. |
| Compromised verifier key | Retiring a `vk_version` without waiting forces every credential that still uses it to be revoked and re-issued (the console states the number affected before it proceeds); a runbook step, with a test that a retired version no longer verifies on any node after the delta of §5.2. The retire call refuses a version that unexpired credentials still use (409 `verifier_key_in_use`); with `force=true` it revokes those credentials and retires the version in one change, and the audit entry carries the number of credentials revoked. |
| Compromised KEK | Treat all secrets as exposed: re-upload secrets, rotate listener keys, retire all verifier keys, re-issue API keys; the runbook lists the order. |

D-I (decided 2026-12-24): E2a ships this procedure, the re-wrap command and the control-plane hardening units, because a key that cannot be rotated is not a lifecycle; the alternative was a manual procedure with the command deferred.

## 10. Control-plane API, data and audit

### 10.1 Endpoints (`/api/v1`, no UI design)

| Endpoint | Role | Notes |
|---|---|---|
| `GET/POST /deployment-sets/{set_id}/key-sets`, `GET/DELETE …/{key_set}` | read `viewer`; create/delete `admin` | Create sets `kind` and `max_lifetime_days` and, for an `api_key` set only, generates the first `verifier_key` (a `client_cert` set has none). The freshness posture is not here: it lives in the configuration document only (§5.4, D-F). Delete only when unreferenced by the newest published revision or the baseline of an open rollout (owner decision 2026-12-30: nodes outside a canary cohort still run the baseline). |
| `GET/POST …/key-sets/{key_set}/consumers`, `GET/PUT/DELETE …/{consumer}` | read `viewer`; write `publisher` | `If-Match` on a per-consumer version; limits of §4.3. |
| `GET …/key-sets/{key_set}/credentials` | `viewer` | Metadata only: lookup id, consumer, state, created, expires, last rotation. Never a secret; no last-used time in v1 (it would need node-to-CP writes). |
| `POST …/key-sets/{key_set}/credentials` | `publisher` | Body: consumer, description, `expires_at`. Response: lookup id and the key once, `Cache-Control: no-store`. |
| `POST …/credentials/{id}/rotate` | `publisher` | Body: `overlap_seconds`, optional new `expires_at`. Response as create. |
| `POST …/credentials/{id}/revoke` | `publisher` | Immediate; idempotent. |
| `GET/POST …/key-sets/{key_set}/cert-credentials`, `POST …/cert-credentials/{id}/revoke` | read `viewer`; write `publisher` | Only for a key set of kind `client_cert`: register a certificate match (`consumer`, `match_kind`, `match_value`, optional `description`, `expires_at`), list, and remove one by id (idempotent, never refused for size). Answers 409 `key_set_kind_mismatch` on a key set of the other kind, and the five API key write endpoints and the credential list answer it on a `client_cert` set. 409 `credential_limit` (10 active per consumer) and `credential_set_full`. |
| `GET/POST …/key-sets/{key_set}/cert-revocations` | read `viewer`; write `publisher` | A certificate fingerprint (`cert_sha256`) or key pin (`spki_sha256`), 64 lower-case hex characters, with `until` (one minute to 1,830 days ahead). Registered or not. Idempotent; a later `until` extends. Audit actions `cert_credential.create`, `cert_credential.revoke` and `cert_revocation.create` carry ids and the first 16 characters of a hash, never a value. |
| `GET/POST /deployment-sets/{set_id}/secrets`, `POST …/{id}/versions`, `POST …/{id}/versions/{v}/retire|revoke`, `DELETE …/{id}` | `admin` | Write-only values; list returns metadata. `kind`: `tls_private_key`, `tls_certificate`, `ca_bundle`, `client_secret`. |
| `GET /deployment-sets/{set_id}/credential-status` | `viewer` | Per key set: generation, count, and per node the acknowledged generation and age (from `CredentialApplyResult`, kept in `node_credential_status`, §10.2). |
| `POST …/key-sets/{key_set}/verifier-keys/rotate`, `…/{vk_version}/retire` | `admin` | §9.8. |

Credential rows are scoped to the set through the existing `set_access(role, action)` dependency (`rbac.py`), so the 404-before-403 and audit behaviour of C1 apply. Publisher is chosen for credentials because creating a key grants API access; secrets are `admin` because they are infrastructure keys. Separating "key administrator" from "config publisher" is an E7 (tenant RBAC) topic (D9).

**Console.** The console work for this API (key-set and consumer lists, a create and rotate view that shows the key exactly once and keeps it out of any persistent browser store, URL, history and log, revoke confirmation that states the propagation bound of §5.3, a per-node credential-generation view, a secrets metadata list with no edit-in-place) is **not** an E2 slice. It is a named follow-up for the console tasks (U3 for the managed console, U4 where it applies); E2 delivers the API, the regenerated contract types and `POLICY_KINDS`, and records these behaviours so the follow-up has its requirements. Console tests for them belong to that task (D-G).

Responses and errors: validation errors for secret endpoints never echo the request body (the framework's default validation message can include the offending input; the secret endpoints use the same strict `read_json` path as C1 and the test in §15 sends a canary and checks the response). Creation requests are not idempotent by design.

Publish-time checks added to the C1 publish and rollback preflight (not in `gatewayd check`, which does not know control-plane state): every declared `credential_sets[].id` exists as a key set of this deployment set with a matching `kind` (`UNKNOWN_REFERENCE`), every `*_ref` resolves to a non-revoked secret (`SECRET_MISSING`, `SECRET_REVOKED`), and `ADMIN_AUDIENCE_REUSE` (§6.1).

### 10.2 Data model, migrations `0004_secrets.sql` (E2a), `0005_credentials.sql` (E2b2) and `0007_client_cert_credentials.sql` (E2d)

| Table | Columns (all `NOT NULL` unless noted) | Notes |
|---|---|---|
| `key_sets` | `set_id`, `id`, `kind`, `max_lifetime_days`, `generation`, `created_*` | Primary key `(set_id, id)`. `generation` rises in the same transaction as every change below. The `epoch` is read live from `set_epochs` when a message is built; it is not copied, so the administrative fence of C2 §6 cannot leave a stale copy. |
| `verifier_keys` | `set_id`, `key_set`, `vk_version`, `ciphertext`, `wrapped_key`, `nonce`, `wrap_nonce`, `kek_id`, `created_at`, `retired_at NULL` | Never updated except `retired_at`. |
| `consumers` | `set_id`, `key_set`, `id`, `tenant`, `description NULL`, `scopes text[]`, `roles text[]`, `disabled`, `version` | Check constraints repeat the §4.3 limits. |
| `credentials` | `set_id`, `key_set`, `lookup_id` (unique per set), `consumer`, `vk_version`, `mac bytea(32)`, `created_by`, `created_at`, `expires_at`, `revoked_at NULL`, `replaced_by NULL` | Append-only trigger like `revisions`: only `expires_at` (rotation shortening), `revoked_at`, `replaced_by` may change. A trigger enforces the §4.3 cap (credentials plus tombstones ≤ 10,000 per key set). |
| `credential_changes` | `set_id`, `key_set`, `generation`, `op` (`upsert_credential`, `remove_credential`, `revoke`, `upsert_consumer`, `remove_consumer`, `vk_add`, `vk_retire`), `ref`, `created_at` | The changelog from which deltas are built (§5.2 step 4). Written in the same transaction as the change. Kept for the last 5,000 generations of a key set, older rows pruned by a periodic job. |
| `cert_credentials` | `set_id`, `key_set`, `set_kind` (always `client_cert`), `id` (10 bytes), `consumer`, `match_kind`, `match_value`, `description NULL`, `created_by`, `created_at`, `expires_at`, `revoked_at NULL`, `revoked_by NULL`, `replaced_by NULL` | Only for a key set of kind `client_cert` (a composite foreign key on the kind). The value is checked in the table by the grammar of the node. Append-only like `credentials`: only a shortened `expires_at`, `revoked_at` and `replaced_by` may change. |
| `cert_revocations` | `set_id`, `key_set`, `set_kind` (always `client_cert`), `kind` (`cert_sha256`, `spki_sha256`), `value` (64 lower-case hex), `until`, `created_by`, `created_at` | Unique per `(set_id, key_set, kind, value)`; `until` can only grow; no delete. A trigger counts unexpired entries (revoked included) and unexpired revocations together against the 10,000 of §4.3, also when a lapsed revocation is extended. The changelog `credential_changes` gains the operations `upsert_cert_credential`, `remove_cert_credential` and `cert_revoke` and a reference of up to 128 characters (`cert:<hash>` or `spki:<hash>` names a fingerprint). Migration `0006_drop_credential_outbox.sql` is an earlier change (the outbox of `0005` is removed); this slice's tables are `0007`. |
| `node_credential_status` | `set_id`, `node_id`, `key_set`, `epoch`, `generation`, `result`, `updated_at` | Written by the distributor from `CredentialApplyResult`; source of `credential-status` and `/nodes`. Pruned with `node_status`. |
| `secrets`, `secret_versions` | id, kind, `version`, `sha256`, `ciphertext`, `wrapped_key`, `nonce`, `wrap_nonce`, `kek_id`, `created_by`, `retired_at NULL`, `revoked_at NULL` | `(set_id, id, version)` unique; value columns write-once. |
| `revision_secrets` | `set_id`, `generation`, `secret_id`, `version`, `sha256` | Written inside the publish transaction. Included in the C1 append-only protection. |

A credential change (create, rotate, revoke, consumer edit, disable) runs in one transaction: change rows, bump `key_sets.generation`, insert `credential_changes`, insert audit row, `pg_notify` on `gateway_control_credentials`. Changes reach nodes through `key_sets.generation`, the changelog and that `NOTIFY` (the distributor reads the generation on a notification and every 5 s), so no outbox table is kept for this stream: nothing would read it and its rows could never be deleted (owner decision 2026-12-30; migration `0006_drop_credential_outbox.sql` removes the table `0005` created).

Distributor additions (`distributor/credential_consumer.py`, new): wake on `NOTIFY gateway_control_credentials` and a 5 s poll; keep the newest full set per key set in memory (built from the tables, size-checked against the 1.8 MiB limit of §5.2) and the acknowledged generation per stream; build the coalesced delta from `credential_changes` for a node; apply the stream discipline of §5.2 (lanes, priority, global limit on full sends, deadlines, NACK table); send the beacon; decrypt `verifier_key`s with the KEK for the message only; write `node_credential_status`. Sign nothing (integrity is the digest plus mTLS). The module is written on the extracted distributor core if K1a has merged, otherwise on the current `sessions.py` loop and rebased (§18).

### 10.3 Audit

New `action` values (the `DETAIL_KEYS` allow-list in `audit.py` gains `key_set`, `consumer_id`, `credential_id`, `credential_generation`, `expires_at`, `secret_id`, `secret_version`, `overlap_seconds`; `logs.py` `FIELDS` gains `key_set`, `credential_id`): `key_set.create`, `key_set.delete`, `consumer.create`, `consumer.update`, `consumer.disable`, `consumer.delete`, `credential.create`, `credential.rotate`, `credential.revoke`, `verifier_key.rotate`, `secret.create`, `secret.version`, `secret.retire`, `secret.revoke`, `secret.delete`, `secret.list` (written only for a refused (403) list, following the rule that refused requests are audited), `secret.pin` (written by publish for each pinned version, so an auditor sees which revision used which version). Failed attempts follow C1 rules (`403`, `409`, `412`, `428`, server errors audited). Details are allow-listed ids, versions and times; never a key, a value, a digest of a short secret or a request body.

## 11. Configuration schema, IR, validator and serializer

The project rule (Global constraints, plan §0) applies: each new field changes `contracts/config/native-v1alpha1.schema.json`, the serde model in `crates/gateway-config/src/model.rs`, `structure.rs`, the semantic checks and compiled form in `compile.rs`, the capability lists (`apps/gatewayd/src/serve.rs` `CAPABILITIES`, `python/control-plane/.../distributor/capabilities.py` `NAMES`), the console contract (`apps/web-console/scripts/gen-types.mjs` regenerating `src/contract/native-config.ts`, `POLICY_KINDS` in `src/schema/schemaCheck.ts` and its test `schemaCheck.test.ts`), `contracts/config/test-vectors/`, and tests, in the same task.

### 11.1 Additions

| Where | Addition |
|---|---|
| `spec.credential_sets[]` (new, optional, default empty, ≤ 16, never written when empty) | `{id, kind: "api_key" | "client_cert", max_stale_seconds (120–86400, default 900), when_stale: "reject" | "accept_last_known" (default reject), stale_grace_seconds (0–604800, default 86400, used only with accept_last_known)}`. Declares which key sets this document uses and the freshness posture; the posture exists only here (D-F). |
| `policies[]` kind `api_key` | `{id, kind, credential_set, header (default "x-api-key"), forward_credential (default false), allow_any_authenticated (default false), identity: {forward}}` |
| `policies[]` kind `introspection` | §6.3 (plus `allow_any_authenticated`) |
| `policies[]` kind `client_cert` | §8.3 (plus `allow_any_authenticated`) |
| `policies[]` kind `authorization` | §7.4 |
| `policies[]` kind `jwt` | optional `token_profile`, `required_claims`, `identity`, `forward_credential` (§6.2, §7.5) |
| `policies[]` kind `local_rate_limit` | `key` enum gains `consumer` |
| `listeners[]` | `client_auth` (§8.2); `tls` alternative `{certificate_ref, private_key_ref}` (§9.5) |
| `$defs/secretRef` | string `^[a-z][a-z0-9-]{0,62}$` |
| `protected.rs` | The normalised `x-zaaf-auth` prefix (case-insensitive, `_` equals `-`) is protected (§7.5) |
| `Snapshot` (`control.proto`) | `bytes secrets_sha256` (§9.3) |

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
| API key header protected, `authorization`, reserved prefix (normalised), containing `_` | `INVALID_VALUE` | `…/header` |
| `request_header_modifier` or plugin configuration names a header with the normalised reserved prefix or a bound API key header | `INVALID_VALUE` (the existing message "is managed by the gateway and cannot be modified") | the filter entry |
| `api_key`, `introspection` or `client_cert` route without `authorization` and without `allow_any_authenticated: true` | `MISSING_DEPENDENCY` | `…/policy_ids` |
| `consumers_any` entry without a method prefix | `INVALID_VALUE` | the entry |
| Both file and ref forms, or both `ca_file` and `ca_ref`, both `mappings` and `credential_set` | `INVALID_VALUE` | the object |
| `endpoint` not a valid HTTPS URL | `INVALID_VALUE` | `…/endpoint` |
| `max_stale_seconds` outside 120–86400, `stale_grace_seconds` outside 0–604800 | `SCHEMA_VIOLATION` | the field |

`gatewayd check` outcomes outside the document: a `*_ref` or `ca_ref` is reported `SECRET_REF_UNRESOLVED` as a warning (only the control plane can resolve it); `accept_last_known` is reported `CREDENTIAL_STALE_ACCEPT` as a warning; a standalone `serve` of a document with `credential_sets` or any `api_key` policy fails prepare with `CAPABILITY_UNAVAILABLE` through the `unavailable_capabilities()` seam (`capability.rs`), never silently serving a route as unprotected. The seam gains a `Mode { Standalone, Managed }` argument, because today it has none and would otherwise either refuse everything or nothing: standalone refuses the names in §17 and managed refuses none. The call sites are `apps/gatewayd/src/serve.rs` (line 680), `crates/gateway-runtime/src/reload.rs` (line 364) and the managed client `managed.rs` (line 584), plus `crates/gateway-runtime/tests/runtime.rs`. `/v1/status` in standalone mode lists only the E2 capability names the standalone binary enforces.

### 11.3 Runtime and wire surfaces

- Node capabilities (all listed in `CAPABILITIES` and `NAMES` together, and checked end to end by the existing test): `secret_bundle`, `credential_sets`, `api_key`, `client_cert_sets`, `introspection`, `authorization`, `jwt_identity`, `jwt_profile`, `client_auth`, `client_cert`. Derivation in `required_capabilities`: `secret_bundle` if any `*_ref`; `credential_sets` if the document has a `credential_sets` list, even an empty one (an older node refuses the unknown key whatever its value, so the name keeps it `incompatible` instead of NACKing); `api_key`, `introspection`, `authorization`, `client_cert` by policy kind; `client_auth` if any listener has it; `jwt_identity` if any `jwt` policy uses an E2b1 field (`identity`, `allow_any_authenticated`, `forward_credential`), and `jwt_profile` if any `jwt` policy sets `token_profile` or `required_claims` (an older node would reject the unknown field at parse time, so each name keeps the C2 "incompatible, not NACK" behaviour; a node of E2b1 lists `jwt_identity` and not `jwt_profile`); `client_cert_sets` if the document declares a credential set of kind `client_cert` (a managed node lists it when it can hold such a set). A node that does not list `client_cert_sets` is never sent a client-certificate key set: the distributor drops it from that node's lane (an API key set still goes to it), and the revision that needs it is `incompatible` for that node, so an older node never sees a set it would refuse. A control plane that can send client-certificate sets therefore needs no minimum node version beyond this name. The derivation is pinned by a shared test vector (`contracts/config/test-vectors/required-capabilities-v1.json`, the pattern of `plugin-config-parity-v1.json`) read by both the Rust compiler and the Python distributor, so the two cannot drift. `NAMES` is a subset of `CAPABILITIES`; its comment is corrected, and the tests assert the order and the membership of the names, never a count, so a later slice can add a name without editing them.
- `control.proto`: additive messages of §5.2 and `Snapshot.secrets_sha256`. The descriptor pin in `python/control-plane/tests/test_proto.py` is updated on purpose, and both generated sides are regenerated (`proto-gen`, `scripts/gen_proto.sh`), as the file header requires.
- `restart_required`: `client_auth` and `tls` form changes follow §8.5 and §9.5; everything else (all new policies, `credential_sets`) is hot.

## 12. Observability and redaction

| Surface | Addition |
|---|---|
| Access log (schema stays 1, optional fields) | `auth_method` (`api_key`, `jwt`, `introspection`, `client_cert`), `auth_policy` (policy id; `jwt_policy` stays, for a JWT identity only), `consumer_id` (method-qualified, `api_key:<id>`, `jwt:<sub>`, `introspection:<sub>` or `client_cert:<id>`, the form of §7.1, so two methods with the same id cannot be confused; personal data when subjects are people), `credential_id` (lookup id or certificate fingerprint prefix, 8 hex characters), `auth_reason` on failures (closed: `missing`, `malformed`, `unknown`, `expired`, `revoked`, `resurrected`, `inactive`, `unmapped`, `ambiguous`, `stale_set`, `unavailable`, `untrusted`, `limited`). `policy` gains `forbidden`. Never a key, token, certificate body, scope list or claim value. |
| Metrics (labels: policy ids and closed enums only; no consumer, tenant or credential label, TD §11; each family counts toward the 1024-series cap) | `gatewayd_auth_total{policy,method,outcome}`, `gatewayd_credential_set_entries{key_set}`, `gatewayd_credential_set_generation{key_set}`, `gatewayd_credential_set_age_seconds{key_set}`, `gatewayd_credential_set_apply_total{key_set,result}`, `gatewayd_credential_stale_accepts_total{key_set}`, `gatewayd_credential_delta_total{key_set,result}`, `gatewayd_introspection_requests_total{policy,outcome}`, `gatewayd_introspection_duration_seconds{policy}`, `gatewayd_introspection_cache_entries{policy}`, `gatewayd_secret_bundle_apply_total{result}`. Client certificates are not exported one by one (cardinality); the existing `gatewayd_listener_certificate_not_after_seconds` is kept, and `gatewayd_listener_client_ca_not_after_seconds{listener}` (the earliest `notAfter` of a listener's client CA bundle; one series per listener with `client_auth`) is added. |
| `/v1/status` | `capabilities` (new names; standalone lists only the names it enforces, §11.2), `credentials`: per key set `{state (`pending`, `fresh`, `stale`), generation, entries, age_seconds}`, `secrets`: `{count, versions: [{id, version}]}` (ids and versions only). |
| Events (through the access-log queue) | `credential_set_applied`, `credential_set_rejected{code}`, `credential_resurrected{count}` (count, not ids), `credential_set_stale`, `credential_result_unexpected`, `credential_apply_timeout` (distributor side), `secret_bundle_applied`, `introspection_unavailable` (rate-limited to one per 10 s). |
| `gatewayd explain` | Prints which authentication and authorization policies a route binds and the key set ids; never values. |
| Control plane | New log events carry `key_set`, `credential_id`, `code`; `/nodes` shows per node the acknowledged credential generation, the reason a snapshot is held (`secret_revoked`, `credentials_pending`) and the last credential NACK code; secret and credential endpoints are on the same fixed-field logger, so a body cannot reach a log line (`logs.py` writes only `FIELDS`). |

Redaction canary (NFR-08, plan E2 box 1): the test creates a real key, uploads a real-format private key and a client secret, then makes every error path run (wrong key, expired, revoked, malformed header, introspection down, bad bundle, digest mismatch, validation failure on the secret endpoints), and greps stderr of the gateway and the control plane, `/metrics`, `/v1/status`, admin socket replies, `explain` and `check` output, NACK messages, audit rows, `nodes` and `rollouts` responses, the cache directory and database dumps for the key's secret half, the private key bytes and the client secret. The database dump may contain the verifier, the lookup id and ciphertext only.

## 13. Performance budgets

Budgets for the new steps, to be measured on the NFR lab profile (4 vCPU, 4 GiB) before the slice is accepted. They are not a claim about the baseline (NFR-12): no V7 baseline exists, `docs/releases/v0.1.0.md` records the 15-minute run as "Not measured", so the first E2b2 task is a baseline run of the current build on the lab profile; the budgets below are then judged against that run, and none of the numbers is measured yet.

| Item | Budget |
|---|---|
| `api_key` verification (parse, map lookup, HMAC, compare, expiry), p99, warm | ≤ 25 µs added to `stage_ms.pre_upstream` |
| `authorization` evaluation, p99 | ≤ 5 µs for ≤ 10 conditions |
| Introspection cache hit, p99 | ≤ 30 µs; a miss is bounded by `timeout_ms` and reported in its own histogram, not added to the NFR-02 stage |
| JWT with identity extraction vs today | ≤ +10 µs p99 |
| Client certificate per-request check | ≤ 5 µs (fingerprint lookup, `not_after`, trust-bundle generation) |
| Header strip with normalisation | ≤ 2 µs p99 on a request with 30 headers |
| Throughput | With all of the above enabled on one route, 1,000 req/s for 15 minutes with no increase in error rate over the baseline run, p99 stage reported separately |
| Node memory | ≤ 8 MiB for a set at the caps of §4.3 (10,000 credentials and tombstones, 1,000 consumers); about 8.4 MiB for the 10,000 default introspection cache entries of one policy when every identity is typical (a subject of at most 32 bytes and up to 8 scopes of at most 24 bytes, no roles or extra claims: about 879 bytes an entry by the estimate, so 10,000 entries are about 8.4 MiB); the answers of one policy are bounded by a fixed 64 MiB budget of estimated size (counted from the lengths of the stored identities, 400 bytes for an inactive answer) as well as by `max_cache_entries`, and past the budget an answer is not cached (the path of a full cache, nothing valid is dropped), so an entry whose scopes, roles and claims are at their bounds (about 22 KiB) lets one policy cache about 2,900 answers, not 10,000 or 100,000; a node holds at most 64 MiB of answers per introspection policy (an estimate worked out from the limits, not measured; `docs/OPERATIONS.md` says to allow a margin and to count the policies); bundle ≤ 3 MiB; the total is within NFR-03 (512 MiB RSS) whatever `max_cache_entries` is, for a node with a few introspection policies (the number of policies is not bounded, so the sum is the operator's to size) |
| Credential set build and swap on a node | Full set at the caps ≤ 100 ms and delta ≤ 5 ms, not on a worker thread that serves requests |
| Control plane | Create ≤ 50 ms p99; building a full set at the caps ≤ 200 ms; building a coalesced delta ≤ 20 ms |
| **Fan-out** | A one-credential change at the caps reaches 1,000 simulated streams (about 150 KB in total as deltas, not 1.35 GB as full sets) with the revocation bound of §5.3: the measured p99 is recorded; the test also reports distributor CPU and memory during the fan-out |
| **Resync** | 1,000 simultaneous reconnects with full sets at the caps, under the limit of 16 concurrent sends: the time to complete is measured and published (not a promise), with the peak distributor memory |

## 14. Threat model (STRIDE)

| # | Category | Threat | Control | Residual |
|---|---|---|---|---|
| 1 | Spoofing | Client sends `x-zaaf-auth-*` to claim an identity upstream | Stripped on every request before anything else; protected from filters and plugins (§7.5); E2E sends each header on authenticated, unauthenticated and unbound routes | An upstream reachable around the gateway is out of scope |
| 2 | Spoofing | Stolen API key | Mandatory expiry, rotation with overlap, revocation bound of §5.3, no key in URL, key removed before the upstream by default, a recognisable prefix that helps scanners to find leaked keys (§4.2) | A key valid until revoked or expired; established streams continue (§5.5) |
| 3 | Spoofing | ID or refresh token or an admin token presented as an API token | `required_claims`, `rfc9068` profile, separate audience, `ADMIN_AUDIENCE_REUSE` | An IdP that signs indistinguishable tokens for the same audience cannot be told apart; the operator must use a distinct audience |
| 4 | Spoofing | Certificate from another CA or a copied certificate chain | Handshake chain check against the listener bundle only; private-key possession proven by TLS; SAN or SPKI mapping | A stolen client private key works until expiry or revocation |
| 5 | Tampering | Forged verifier in the database | Verifier is keyed; the key is outside the database | An attacker with both database write and KEK read can mint keys |
| 6 | Tampering | Credential set altered or replayed on the wire | mTLS stream, fencing by `(epoch, generation)` and delta base, persisted tombstones (§5.2); `content_sha256` and `result_sha256` are corruption checks only, authenticity is the mTLS stream | A compromised distributor can send any set (it is the authority) |
| 7 | Tampering | Secret swapped or substituted in a bundle | Digest check, per-revision pinning, `SECRET_REUSED`, AEAD with bound identifiers at rest | — |
| 8 | Repudiation | Who created or revoked a key | Append-only audit with credential id, actor, role, request id; `secret.pin` per revision | Audit is as trustworthy as the database role separation |
| 9 | Information disclosure | Key, key material or client secret in logs, metrics, status, errors, cache, audit | Fixed log fields, allow-listed audit details, `Secret` newtype, no persistence, write-only API, canary test (§12) | Memory of a compromised process; core dumps disabled, swap guidance |
| 10 | Information disclosure | Authentication oracle (which part of a key was wrong) | One 401 body and status for every failure; dummy comparison for unknown ids; reason only in the log | Network-level timing noise below the measured budget is not claimed away |
| 11 | Information disclosure | Introspection leaks the token to a hostile endpoint | Endpoint from configuration only, HTTPS and certificate verification, no redirects followed (to be enforced, §22 O3) | An operator pointing at the wrong endpoint |
| 12 | Denial of service | Flood of invalid keys or tokens | Invalid keys cost one HMAC; distinct random bearer tokens are not stopped by the negative cache (it helps only against repeats), so introspection has a per-source-IP limiter on misses before the call plus `max_in_flight` and cache bounds (§6.3); rate limits are evaluated after authentication so a flood of bad credentials is not metered by the victim's bucket | A distributed flood still costs CPU and IdP calls up to the in-flight cap; `ip_access` and upstream protection are the tools |
| 13 | Denial of service | Introspection endpoint slow or down used to stall the gateway | Deadline, in-flight cap, no queue, 503 fail closed; cache hits keep working | Routes using only uncached tokens are unavailable during an outage |
| 14 | Denial of service | Huge credential set or bundle | Caps on size and counts at the control plane and again on the node; the set is built off the request path | — |
| 15 | Elevation of privilege | Missing scope treated as allow | Default deny with a bound `authorization`; claims not retained are absent; oversize scope lists refuse the token | A route with no `authorization` policy is authentication-only (documented) |
| 16 | Elevation of privilege | Cross-tenant use of a key | Per-set and per-key-set isolation, `tenants_any`, no tenant taken from a header | Tenancy beyond the deployment set is E7 |
| 17 | Elevation of privilege | Revoked key revived by a restore or rollback | Config rollback does not touch credential state; secret revocation blocks rollback and holds back a snapshot that pins it; tombstones persisted on the node in `credentials.v1`; fence required after restore | A node that never saw the revocation (offline, or revoked after the backup) cannot know it (§5.5) |
| 18 | Elevation of privilege | Admin role confused with API role | Separate IdP settings, separate policies, no admin claim read by the gateway | — |
| 19 | Tampering | TLS session resumption or a long-lived connection outlives CA removal | Tickets (`NO_TICKET` and `set_num_tickets(0)`) and cache off on `client_auth` listeners; trust-bundle generation compared per request; per-request fingerprint checks | Handshake cost on those listeners |
| 20 | Spoofing | Identity header sent in a spelling that an upstream normalises (`x_zaaf_auth_consumer`, mixed case, duplicate lines) | Normalised strip of all occurrences at the start of the request and again before the upstream (§7.5); tests for each spelling on every route kind | An upstream that applies a normalisation other than case and `_`/`-` folding is not covered; the matrix of tested spellings is documented |
| 21 | Denial of service | One slow or silent node holds credential traffic, or a reconnect storm sends full sets to every node | One unacknowledged message per key set per stream, 120 s deadline then close, coalescing, global limit of 16 concurrent full sends, heartbeat priority (§5.2) | Mass resync time is measured and published, not bounded by a promise |
| 22 | Information disclosure | Secret value copied by a derived `Debug`/`Clone` of a generated message, or left in transport buffers | Value moved out of the message into `Secret` at once, redacting `Debug`, `{:?}` canary (§9.4) | Transport buffers are not zeroized (§20.2) |

## 15. Testing strategy

Per the project rule every behaviour has a unit test, an integration test with a real `gatewayd`, and a redaction case. Names are proposed; all new files follow the layout of existing ones.

**Rust unit** (`crates/gateway-policy/src/{api_key,credential_set,identity,authorize,introspection}.rs` and tests in `crates/gateway-config/tests/*`, `crates/gateway-distribution/src/secrets.rs`):
- API key grammar (length, alphabet, prefix, duplicates), MAC vectors shared with Python in `contracts/config/test-vectors/api-key-v1.json`, constant-time path for unknown ids, expiry boundaries, tombstones, resurrection refusal, version selection.
- Credential set and delta: digest, fencing matrix (equal/lower/higher generation, same/other epoch, wrong delta base), size caps, delta application equals the full set (property test with random operation sequences, including coalesced and overriding operations), tombstone persistence across a simulated restart, swap atomicity under concurrent readers.
- Header strip: normalisation function over names (`x_zaaf_auth_consumer`, `X_Zaaf_Auth_Consumer`, `x-zaaf-auth`, `x-zaaf-auth-`, `x-zaaf-authx` which is not the prefix and stays, duplicates), `is_protected_request_header` with the same cases, Lua and Python plugin input hiding.
- Authorization: the whole rule table of §7.4 including deny precedence, intersection of two policies, absent claims, oversize lists.
- Introspection: response parsing (every §6.3 check), cache TTL arithmetic, singleflight, negative cache, eviction, `max_in_flight` with a fake clock and a fake transport.
- JWT: `rfc9068` profile, `required_claims`, scope extraction (string and array forms), caps, `sub` consumer-id rule; all existing `jwt.rs` tests unchanged.
- Config: parse, structure, compile, effective defaults, every code of §11.2, round-trip of every existing example, schema/serde parity (the Ajv test in `schemaCheck.test.ts`).
- Secrets: every NACK code of §9.3 including `SECRETS_DIGEST_MISMATCH` and the duplicate-delivery rule with a different bundle under an equal payload, zeroizing, `Debug` redaction of every type that can hold a value (`{:?}` canary), the `mem::take` move.
- Test-only verifier key: compiled only under a test feature; a release-binary test asserts the symbol and the loader are absent.
- Client auth: SAN and SPKI extraction from fixtures, SAN caps, ambiguity, per-request expiry, trust-bundle generation mismatch.

**Integration** (`tests/integration`, real `gatewayd`, helpers `pki.py`, `jwks_server.py`, `fake_control_plane.py`, a new `introspection_server.py`):
- `test_api_key.py`: create-once flow against a real control plane, 200/401/403/503 matrix, expiry, rotation overlap (both keys work, old stops at the boundary), revoke-then-request latency (the §5.3 bound with timestamps), duplicate header, key never reaching the upstream by default (including the `x_api_key` and mixed-case spellings), `forward_credential`.
- `test_credential_distribution.py`: capable and incapable nodes, canary cohort receives revocations immediately, fencing and restore, partition for `max_stale_seconds` with `reject` and `accept_last_known` (and the end of `stale_grace_seconds`), restart with the control plane down (tombstones survive, verifier sets do not, public routes stay up and bound routes answer 503 `credentials_unavailable`), beacon freshness, size limit, a change at the caps delivered as a delta, `CREDENTIAL_BASE_MISMATCH` then full set, a node that never acknowledges (closed at 120 s, resynced), unexpected result ignored, coalescing under a burst of changes, heartbeat never delayed by a full set, database outage row of §5.4, the first snapshot of a key set waits for its acknowledgement, a snapshot that pins a revoked secret is held back.
- `test_authorization.py`: cross-tenant deny, missing scope/role/claim, valid allow, deny precedence, forwarded identity headers, a JWT whose `sub` equals an API consumer id does not match `api_key:` rules, a new-kind route without `authorization` refused unless `allow_any_authenticated`.
- `test_identity_headers.py`: each of `x-zaaf-auth-consumer`, `X-Zaaf-Auth-Consumer`, `x_zaaf_auth_consumer`, `X_ZAAF_AUTH_CONSUMER`, a mixed-case underscore form, two header lines of the same name, the bare `x-zaaf-auth`, over HTTP/1.1 and HTTP/2 (lower-case on the wire), on an authenticated route, an unauthenticated route and an unbound route: the upstream receives none of them and receives only the hyphen spelling that the gateway itself sets when `identity.forward` is on; the access log is unaffected. A compatibility test shows that a document with a `request_header_modifier` naming such a header fails validation, and that every other existing example still passes.
- `test_introspection.py`: active, inactive, expired, outage with cache hit and miss, deadline, overload, redirect refusal, response body cap, token over 4,096 bytes and non-`b64token` characters refused without a call, per-IP miss limiter (429, no outbound call), flood of distinct random tokens with a bounded call count, a stalled endpoint while other routes keep their latency, cache eviction, ID/refresh token rejection, admin-token rejection.
- `test_client_cert.py`: wrong CA, expired, not yet valid, missing EKU, depth, mapping by each kind, ambiguity, unmapped, rotation overlap, fingerprint revocation on a live keep-alive connection, expiry on a live connection, CA removed then the next request on a live keep-alive connection refused (trust-bundle generation), resumption attempt refused, hot CA reload (or the documented restart path).
- `test_client_cert_managed.py` (E2d-2, a real `gatewayd --managed` and the real control plane): a registered certificate admitted with its consumer, unregistered certificate 401 `unmapped`, a registration applied with no new revision, a revoked fingerprint refused on a live keep-alive connection, a revoked key pin refusing a reissued certificate, two consumers `ambiguous`, rotation with overlap, a restart with the control plane down (503 `credentials_unavailable`, the revoked fingerprint kept in the fence), a stale set (503 `credentials_stale`), the audit trail naming a certificate by its id only, and the revoke-then-request time recorded over 20 runs (only a functional bound is asserted, every run within 10 s and the median within 3 s, and the measurement is printed; the bound of §5.3 is not verified; the variant with lost notifications is not tested because the control plane has no hook to stop its listener).
- `test_secret_bundle.py`: managed HTTPS listener from references, certificate rotation without restart (or restart path), all NACK codes, offline restart with mounted files, cache directory has no secret, mixed capability fleet, a revoked pinned secret holds the snapshot back, the bundle supplied by a second provider (a stub standing in for the Kubernetes source) passes the same checks.
- `test_credential_redaction.py`: the canary of §12.
- Unchanged: `test_policy.py`, `test_proxy.py`, `test_upstream_retry.py`, `test_distribution.py` assertions on `SECRETS_UNSUPPORTED` for nodes without the capability.

**Python** (`python/control-plane/tests/test_credentials.py`, `test_secret_store.py`, `test_credential_consumer.py`, extensions to `test_audit.py`, `test_logs.py`, `test_proto.py`, `test_migrations.py`, `test_rbac.py`): key generation entropy source and one-time return, verifier parity with Rust vectors, append-only triggers, role matrix per endpoint, transaction atomicity (set bump, changelog rows, audit in one commit; crash injection like `publish.before_commit`), KEK handling (wrong key, missing file, mode checks), AEAD binding, validation errors never echo, `ADMIN_AUDIENCE_REUSE`, `unchanged()` with secret bindings, rollback refusal on revoked secret.

**Console** (`apps/web-console`): contract regeneration and `POLICY_KINDS` with their existing tests only. The form tests for the new policy kinds and the create-once display test belong to the console follow-up (§10.1, D-G).

**Load and soak** (extend `tests/performance/baseline.py`): the §13 budgets after a baseline run of the current build; the fan-out test with 50 real nodes and 1,000 simulated streams (`fake_node`); a bounded churn variant of `tests/performance/short_soak.py` (create, rotate, revoke every few seconds, memory, file descriptors and queue trends) runs per slice, and the 24-hour soak needs a scheduled job that does not exist yet (NFR-10, NFR-12).

**New CI and test infrastructure** (the tests above do not run until these exist):

- `.github/workflows/rust.yml` (lines 112 to 115) runs `tests/integration` with an explicit `--ignore` list for the PostgreSQL-dependent files. Every new managed-mode file (`test_credential_distribution.py`, `test_secret_bundle.py`, `test_api_key.py` where it needs the control plane, `test_credential_redaction.py`) must be added to that list, and `.github/workflows/control-plane.yml` (the step with the explicit file list, lines 127 and 128) must name them, or they run in neither job or in the wrong one.
- `control-plane.yml` is the only workflow with a PostgreSQL service and runs on `ubuntu-24.04` only. The arm64 requirement of the definition of done (§23) therefore cannot be met for control-plane tests without a new arm64 job with PostgreSQL; either that job is added in E2a or the arm64 requirement is stated as not applicable for the control-plane tests (decision recorded in the slice README).
- No performance baseline exists (§13), so the first E2b2 task is a baseline run on the lab profile; the fan-out and resync tests need a node simulator (`fake_node`, built on the existing `fake_control_plane.py` patterns) that can hold 1,000 streams.
- `tests/integration/pki.py` is extended: DNS SANs, certificates without EKU, a chain with an intermediate, a certificate with server-only EKU, short validity. A new `tests/integration/introspection_server.py` (HTTPS, configurable latency, redirects, oversize, bad JSON) serves E2c.
- A scheduled job for the soak (`nightly.yml` already hosts the 30-minute outage run).

## 16. Requirement traceability

| Requirement | Where this spec answers it | Evidence (planned) |
|---|---|---|
| FR-31 key creation once, verifier protected, scope/expiry/rotate/revoke, propagation/freshness, canary redaction | §4, §5, §9, §10, §12. Acceptance wording: revocation refused on every connected, acknowledging node within 3 s p99 (10 s with lost notifications) for a key set at its caps, measured with 50 real nodes and 1,000 simulated streams; resync and partition bounds measured and published, not promised (§5.3) | `test_api_key.py`, `test_credential_distribution.py`, `test_credential_redaction.py` |
| FR-32 JWT V4, opaque introspection active/inactive/outage/cache bound, admin OIDC separate, ID/refresh not API credentials | §6 | `test_introspection.py`, `jwt` unit tests, `ADMIN_AUDIENCE_REUSE` test |
| FR-33 missing scope/role/claim deny, allow, precedence, spoofed identity header, cross-tenant | §7 | `test_authorization.py` |
| FR-35 client CA/chain/expiry/mapping, wrong certificate, rotation, revocation/freshness, long-lived connections | §8 | `test_client_cert.py`, `test_client_cert_managed.py` |
| FR-43 credential rotation preserves consumer | §4.3, §4.4 | rotation test asserts the same consumer id and header |
| FR-47 secret bootstrap, no revived access | §9, §5.2 (persisted tombstones), §5.5 | `test_secret_bundle.py`, restart-keeps-tombstones test, fence-after-restore test; partly E9 |
| FR-46 readiness includes secrets | §5.4, §9.3, §9.4. A revision with a missing secret is NACKed (`SECRET_MISSING`) and never becomes active, so the node stays ready on its previous revision; credential key sets that have not arrived are shown as `pending` in `/v1/status` and answered 503 on bound routes only (D-C). No new readiness reason is added unless D-C is decided the other way | `test_secret_bundle.py`, `test_credential_distribution.py` |
| FR-49 trusted identity, header not identity | §7.5 (stripping and identity model); the assertion verifier itself is E10 | strip tests |
| FR-50 Cognito profile | `rfc9068` and `required_claims` are building blocks; the profile is E10 | — |
| NFR-05 CP outage, freshness separate | §5.3, §5.4 | partition tests |
| NFR-08 no canary in logs/metrics/errors | §9.4, §12 | canary test |
| NFR-12 bounds, outage, isolation, canary, performance | §6.3, §13, §14, §15 | per-slice gates |
| NFR-15 no cross-environment secret leak | §4.3 (per-set), §9.1 | two-set isolation test |
| NFR-02, NFR-03 | §13 | baseline run |

Acceptance rows to update when evidence exists: FR-31, FR-32, FR-33, FR-35 (E2 part), plan E2 boxes 1–6. Plan box 6 (to show the outage and revocation bounds per mode, `docs/IMPLEMENTATION_PLAN.md` line 357) is answered by the table of §17 and is part of every slice gate: a slice does not merge until its row of that table is true and tested.

## 17. Compatibility, capabilities and modes

- **Existing documents** parse and behave identically: all new fields are optional, defaults preserve behaviour (`token_profile: generic`, `forward_credential: true` for bearer policies, no `client_auth`, `jwt` routes may stay authentication-only). Two narrow behavioural additions are stated in the release notes and in `docs/OPERATIONS.md`: the unconditional stripping of `x-zaaf-auth*` request headers in all case and underscore spellings (§7.5), and validation now refusing a `request_header_modifier` or plugin configuration that names such a header. A third is that every JWT route logs `auth_method`, `consumer_id` and `jwt_policy`, also on 403 and 429.
- **Standalone** `serve`: `jwt` additions, `authorization` (over JWT identity), `client_auth` with `ca_file` and inline `mappings`, and `local_rate_limit` `consumer` are available (they need no control plane). `api_key`, `introspection` (its client credentials are secret references), any `*_ref`, and `credential_sets` are refused with `CAPABILITY_UNAVAILABLE` (§11.2). Introspection with a literal client secret is not offered: the secret would sit in the config file.
- **Managed** (C2/C3): everything, gated by node capabilities and `required_capabilities` (§11.3). A fleet with old nodes keeps working for documents that do not use E2; a document that does shows old nodes `incompatible`.
- **Kubernetes-native** (K1 and later): K1 supports HTTPS by reading Kubernetes TLS Secrets itself and supplying them through the provider seam of §9.7, which needs slice E2a; there are no API-key credential sets (no credential store; D3). `jwt`, `authorization` over JWT, and `client_auth` with mounted CA files work through whichever source translates them; E2 defines no Gateway API extension.
- **Consumers of the contracts**: `local-console` (`python/local-console`) and the managed console (`python/managed-console`) validate through `gatewayd`/the schema; they need the regenerated TypeScript contract and fixtures, not new logic.

**Revocation and outage by credential type and mode** (plan box 6; each cell names the test that must show it before the slice merges):

| Credential | Standalone | Managed | Kubernetes-native |
|---|---|---|---|
| API key | Not available (`CAPABILITY_UNAVAILABLE`); file source is a follow-up (D3) | Revocation refused within 3 s p99 on acknowledging nodes, 10 s with lost notifications (§5.3). Outage: served until `max_stale_seconds`, then 503 `credentials_stale` (or `accept_last_known` for at most `stale_grace_seconds` more). Restart with the control plane down: routes whose only authenticators read the set 503, others serve. Tests: `test_api_key.py`, `test_credential_distribution.py` | Not available (no store) |
| JWT / JWKS | Key rotation and revocation follow the V4 JWKS refresh and stale rules, unchanged by E2; a token is revoked only by its `exp` (no per-token revocation). Test: existing `test_policy.py` JWKS cases | Same | Same |
| Introspection | Not available (needs secret references) | Revocation visible within `cache_ttl_seconds` (≤ 300, default 30); outage: cached `active` entries serve until their expiry, misses 503, fail closed. Tests: `test_introspection.py` | Possible once the Kubernetes provider supplies the client secret (§9.7); not committed by K1 |
| Client certificate | Static mappings and `revoked` list change at the next config reload; expiry checked per request; the CA bundle is hot (O1 answered in E2d-1); presence, mode and depth of `client_auth` need a restart. Tests: `test_client_cert.py` | Static as left; dynamic key sets: as API keys; CA change per O1 | Static mappings with mounted CA files |
| Listener secret (private key, certificate) | Files; rotation per existing `tls` rules | References; rotation by new revision, hot if O1 holds, else rolling restart; a revoked version blocks pinning, rollback and sending (§9.3); no offline restart with refs | K1 reads the TLS Secret and supplies it through the provider seam; same node behaviour as managed |

## 18. Delivery

Slices and dependencies:

```
E2a  secret transport                      (independent; first)
E2b1 identity, authorization, header strip (no secrets, no database; independent of E2a)
E2b2 api_key and the credential channel    (after E2a and E2b1)
E2c  JWT token_profile, introspection      (after E2a for client secret refs, and E2b1)
E2d  client_auth, client_cert              (after E2b1 and E2a; the dynamic form after E2b2)
```

E2c and E2d are independent of each other. **K1 depends on E2a only.** E2b1, E2b2, E2c and E2d do not depend on K1 and K1 does not depend on them. E2b1 can start before E2a merges, using a test-only mounted verifier key that is compiled only under a test feature and is absent from release builds (a release-binary test asserts it).

| Slice | Content | Gate |
|---|---|---|
| **E2a** | `Secret` type and zeroizing; `envelope::verify` bundle checks, NACK codes and `secrets_sha256`; `Snapshot.secrets` fill by the distributor through the provider seam (managed provider from `secrets`, `secret_versions`, `revision_secrets`, migration `0004`); secret admin endpoints, KEK handling, KEK check with owner, re-wrap command and rotation procedure (D-I); `tls.certificate_ref/private_key_ref` with the callback-based certificate cell (or delivery-only if O1 fails); `secret_bundle` capability; revoked-pin hold-back; minimum TLS decision (D-D); control-plane and distributor units with `LimitCORE=0`; `unavailable_capabilities` mode argument; redaction canary for secrets; plan box 2 | `test_secret_bundle.py`, no-secrets cache test, `{:?}` canary |
| **E2b1** | Identity struct and method-qualified consumers, JWT `identity.*` extraction, `authorization` policy and `allow_any_authenticated`, normalised `x-zaaf-auth` strip and forward, rate-limit key `consumer`, `jwt_identity` and `authorization` capabilities, regenerated contract and `POLICY_KINDS`; plan box 4 | `test_authorization.py`, `test_identity_headers.py`, unit tests |
| **E2b2** | Baseline run (first task), `api_key` policy, credential tables and API (migration `0005`), `credential_changes`, the credential channel of §5.2 (proto, distributor consumer, node registry, persisted fence file, delta and full set, flow control, beacon), freshness and `stale_grace_seconds`, audit and logs extensions, node credential status; plan boxes 1 and most of 6 | `test_api_key.py`, `test_credential_distribution.py`, fan-out and resync measurements, canary |
| **E2c** | JWT `token_profile`, `required_claims`; `introspection` policy and its async I/O step in `gateway-runtime`; miss limiter; `ADMIN_AUDIENCE_REUSE`; plan box 3 | `test_introspection.py` |
| **E2d** | `client_auth`, `client_cert` (static first, dynamic key sets second), certificate callback, per-request expiry, trust-bundle generation and deny list, resumption settings, CA hot reload or the restart path; plan box 5 | `test_client_cert.py`, `test_client_cert_managed.py` |

**Where E2b2 and K1a meet.** K1a extracts the distributor core (`python/distributor-core`) after E2a merges; E2b2 adds `credential_consumer.py` and touches `sessions.py`, `plan_cache.py`, `server.py` and `capabilities.py`. Rule: if K1a has merged when E2b2 starts, E2b2 builds its consumer on the extracted core; if not, E2b2 proceeds on the current files and K1a rebases over it (E2b2 does not wait). The slice that merges second resolves the conflict, and neither changes the node protocol names of the other.

**One table of names** (capabilities, NACK codes, `control.proto` descriptor pin) is kept in the release notes from E2a on; the descriptor pin in `python/control-plane/tests/test_proto.py` is regenerated by whichever change lands, in order, never in parallel:

| Owner | Capabilities | Codes and fields |
|---|---|---|
| E2a | `secret_bundle` | `SECRET_*`, `SECRETS_DIGEST_MISMATCH`, `Snapshot.secrets_sha256` |
| E2b1 | `authorization`, `jwt_identity` | — |
| E2b2 | `api_key`, `credential_sets` | `CREDENTIAL_*`, `CredentialSet`, `CredentialDelta`, `CredentialSetStatus`, `CredentialApplyResult` |
| E2c | `introspection`, `jwt_profile` | — |
| E2d | `client_auth`, `client_cert` | — |
| K1 | `kubernetes_source` | source kind `kubernetes:<set_id>` |

Each slice ends with its README, `docs/OPERATIONS.md` (new "Credentials and identity" section, Known limitations), `docs/runbooks/managed.md` additions (key and secret rotation, KEK rotation, revoke-and-publish, restore and fence, KEK backup, compromised verifier key), plan boxes, acceptance rows, its row of the §17 table, and the dependency baseline check, and a final whole-branch review.

## 19. Out of scope

OAuth/OIDC server and refresh handling; Basic and HMAC signing; API keys in URLs, cookies or bodies; per-credential scope subsets and per-key IP binding (a possible extension of the consumer record); usage plans, subscriptions and quotas (E8) and environments and promotion of key sets (E7: key sets belong to one deployment set); IAM and SigV4 identity, Cognito profile and trusted-front-door assertions (E10; this spec supplies the identity model and the header stripping they need); WAF and body inspection (E12); OCSP/CRL on the request path and certificate-bound access tokens (RFC 8705); active termination of streams by credential; encrypted secret persistence on nodes; persisting verifier sets on nodes; KMS-backed key wrapping beyond the interface; standalone and Kubernetes-native credential stores; developer portal and self-service key issuance; last-used timestamps per key; SCIM or IdP-driven consumer provisioning; the console screens and tests for credentials and secrets (behaviours recorded in §10.1 for the U3 and U4 console tasks).

## 20. Conflicts between documents and code, risks

### 20.1 Conflicts resolved here

| # | Conflict | Resolution |
|---|---|---|
| C-1 | TD §11 says the verifier uses "metadata+secret provider terpisah dari config" and the plan lists "CP secret bundle" and credentials under one box; one transport for both would put revocations behind rollouts and revision history. | Two paths (§3, §9.1); the plan's E2 box 2 is satisfied by `Snapshot.secrets` for config-bound secrets and by the credential set for credential state. Plan and TD text updated in the E2 docs change. |
| C-2 | Comments in `snapshot.rs` (line 45) and `policy_set.rs` (line 83) say policy state is "owned by the snapshot, never process-global"; credential sets must outlive and cross snapshot generations. | A process-level `CredentialRegistry` by key set id, referenced (not owned) by snapshots (§5.2); both comments are amended to name this exception. |
| C-3 | `README.md` says "upstream credential injection belongs to E2"; no FR in E2 asks for it and plan E2 does not list it. | Not in E2 (non-goal). The README sentence is changed to name no slice; injection would need its own requirement (outbound secret references are possible with §9 later). |
| C-4 | TD §11 "Revocation darurat menggunakan drain aktif" for upgraded connections vs a stream-level revocation request. | v1 documents the limitation for established streams (§5.5). |
| C-5 | C3 says "no secrets in the disk cache" and offline restart of managed nodes works; secret references break offline restart for HTTPS listeners using refs, and API-key sets are memory-only so bound routes are unavailable after a restart with the control plane down. | Files remain supported and are the documented offline path for listener TLS; refs trade offline restart for delivery (§9.4). The node stays ready after such a restart; routes that bind an absent key set answer 503, others serve (§5.4, D-C), and the runbook and OPERATIONS known limitations say so. |
| C-6 | The Kubernetes design (`2026-12-24-kubernetes-k1-design.md`) supports HTTPS, is sequenced after E2a, and reads Kubernetes TLS Secrets itself. An earlier reading had K1 forbidding Secret access and deferring the choice to a later slice. | E2a supplies transport, references, checks, hot rotation or its restart fallback, and the provider seam; K1 supplies the material (§9.5, §9.7). |
| C-7 | TD §11 binds every secret reference to a version and a SHA-256; the C2 envelope today compares only the payload digest, so a bundle could change under an unchanged payload. | `Snapshot.secrets_sha256` is verified by the node and is part of the duplicate-delivery rule and of `unchanged()` (§9.3). |

### 20.2 Risks

- **Revoked keys on partitioned nodes** are accepted up to `max_stale_seconds`; with `accept_last_known` up to `max_stale_seconds + stale_grace_seconds` (default 86,400 s more, at most 604,800). The default (reject at 900 s) can take API-key routes down during a long control-plane or database outage; operators trade availability against revocation latency (NFR-05 asks for it to be tested separately).
- **Restore of an old database** can revive keys whose revocation the restored database lost, on nodes that never saw the revocation (§5.5); nodes that did see it keep refusing the id through their persisted tombstones. Runbook step: fence, then re-apply revocations from the audit export.
- **Shared KEK** between the control-plane API and the distributor means one compromised process holds all secrets (§9.2, D4).
- **Clock skew** on a node lets a key live beyond `expires_at` by the skew.
- **Credential-set size**: the caps (10,000 credentials plus tombstones, 1,000 consumers, 2 MiB) are sized assumptions. Deltas keep a change small, but a mass reconnect still sends full sets to every node (limited to 16 concurrent sends); that resync time is measured and published, not promised. Revisit trigger: measured resync time or distributor memory exceeds what the lab can accept, or any customer needs more than the caps; then chunked full sets or higher caps, with their own decision.
- **Transport buffers** of received secrets (the protocol decode buffers) are not zeroized and `mlock` is not achievable; a core dump or swap on a node could expose a key. Mitigations are `LimitCORE=0`, dumpable cleared and swap guidance; the residual risk is accepted.
- **Underscore and case variants** of identity headers are stripped; an upstream with a normalisation other than case and `_`/`-` folding is not covered (threat 20).
- **Introspection availability**: a request-path dependency by nature; fail closed. IdPs differ (some have no RFC 7662 endpoint); §22 O7.
- **Resumption and TLS 1.3** behaviour with client certificates differs by library version; handled by disabling tickets, to be proven (§22 O2).
- **Two secret transports** double the review surface (bundle and credential set); both share the `Secret` type and the same canary. The provider seam adds a third place (the Kubernetes source) that can fill the bundle; it passes the same node checks.
- **Standalone gap**: standalone users cannot use API keys until the file source (D3) is built.
- **`unchanged()` change** touches C1 publish semantics (secret binding digest); covered by existing publish tests plus new ones.

## 21. Decisions for the owner

Each has a recommendation; the spec is written to the recommendation. D1 to D17 are as proposed (D12 and D17 reworded below); D-A to D-J were raised by review. The owner approved all 27 recommendations on 2026-12-24, so the text follows them.

| # | Decision | Options | Recommendation |
|---|---|---|---|
| D1 | Credential state as its own channel, not inside config snapshots | (a) own channel (b) in `Snapshot.secrets` per revision | **(a)**: keeps revocation off the rollout path, keeps rollback from reviving keys, avoids the 4 MiB cap (§5.2) |
| D2 | API key verifier | (a) HMAC-SHA-256 with a per-key-set verifier key (b) unkeyed SHA-256 (c) Argon2id | **(a)**; (b) acceptable if the owner prefers no key lifecycle (same guess resistance, no DB-write forgery protection); (c) rejected (hot-path cost, no benefit for 256-bit secrets) |
| D3 | Standalone (file) and Kubernetes credential sources | (a) managed only now, file source later (b) file source in E2b2 | **(a)**; the runtime abstraction is built for a second source, the CLI and file format are a separate task |
| D4 | Control-plane secret protection | (a) AES-GCM envelope with a file KEK shared by API and distributor (b) asymmetric wrap so only the distributor can read (c) KMS first | **(a)** with the `KeyWrap` seam; (b) as a hardening step later (the API process must read `verifier_key` to compute verifiers, so (b) needs a split first) |
| D5 | Node-side persistence of secrets | (a) none, mounted files for offline restart (b) encrypted on node | **(a)** |
| D6 | Revocation of already-admitted streams | (a) not in v1, documented, restart/drain as emergency (b) track streams by credential and cancel | **(a)**; (b) is a follow-up with its own registry and tests |
| D7 | Client-certificate revocation | (a) distributed fingerprint deny list plus short-lived certificates (b) CRL file support too (c) OCSP | **(a)** now; **(b)** after E2d if requested; (c) no |
| D8 | `WWW-Authenticate` for API keys | (a) non-registered scheme `ApiKey header="<name>"` (b) no challenge | **(a)**, noting the scheme is a convention; RFC 9110 expects a challenge on 401 |
| D9 | Who may create and revoke keys | (a) `publisher` for credentials, `admin` for secrets (b) new narrower roles | **(a)** now; narrower roles belong with E7 tenant RBAC |
| D10 | Freshness default and bounds | (a) 900 s default, 120–86400, `reject` default (b) longer default | **(a)** (matches the JWKS default; the outage consequence is documented) |
| D11 | Mandatory key expiry and maximum lifetime | (a) required, default max 366 days (b) optional expiry | **(a)**: it bounds leaked-key lifetime and tombstone size |
| D12 | Caps per key set and the delivery form | (a) 10,000 credentials plus tombstones, 1,000 consumers, 2 MiB set, deltas as the primary form with the full set as baseline and resync (b) larger caps with full sets only | **(a)**: the arithmetic and the fan-out bound are in §5.2 and §5.3; revisit by the measured trigger in §20.2 |
| D13 | Reserved header prefix and forwarding | (a) `x-zaaf-auth-` stripped always, forwarding opt-in (b) forwarding always on (c) configurable prefix | **(a)**; (c) makes the strip rule depend on config and is easy to get wrong |
| D14 | Multi-method routes | (a) any-of with strict presented-must-verify (b) single method per route | **(a)** |
| D15 | Rate-limit key `consumer` in E2b1 | (a) include (b) leave to E8 | **(a)**: without it API keys have no per-caller limit before E8 |
| D16 | Bearer credential forwarding defaults | (a) keep forwarding for `jwt`/`introspection` (b) strip by default | **(a)** for compatibility; API keys are stripped by default |
| D17 | Hot rotation of listener certificates and client CA bundles | (a) hot rotation is the target, with the documented restart path as an accepted fallback; acceptance is the outcome of O1 recorded in the feature matrix (b) restart only | **(a)** |

**Owner decisions raised by review** (all approved on 2026-12-24):

| # | Decision | Options | Recommendation |
|---|---|---|---|
| D-A | Persist non-secret credential state on nodes (`credentials.v1`: fence, tombstones, revoked fingerprints) | (a) persist (b) memory only | **(a)**: without it a restart revives revoked keys that the node had already been told about; it holds no secret (§5.2) |
| D-B | Authenticated-only routes | (a) new kinds (`api_key`, `introspection`, `client_cert`) require `authorization` or `allow_any_authenticated: true`; `jwt` unchanged with a `check` warning (b) any valid identity passes everywhere | **(a)** (§7.4) |
| D-C | Cold-start behaviour when no credential set has arrived | (a) node ready, 503 `credentials_unavailable` only on bound routes (b) node not ready until sets arrive | **(a)**: keeps public routes and the C3 offline-restart guarantee (§5.4) |
| D-D | Minimum TLS version of the stream that carries secrets | (a) TLS 1.3 on distributor and node from the E2a release (b) keep 1.2 | **(a)** (§9.3). Decided 2026-12-24: (a) |
| D-E | Bound on `accept_last_known` | (a) hard cap through `stale_grace_seconds` (default 86,400, max 604,800) (b) unbounded | **(a)** (§5.4) |
| D-F | Where the freshness posture lives | (a) configuration document only (b) also on the key set in the database | **(a)**: it rolls out, rolls back and is audited as a revision (§5.4, §11.1) |
| D-G | Split of E2b and the home of console work | (a) E2b1 (identity, authorization, strip; no secrets) and E2b2 (api key and channel); console screens as a named follow-up in U3 and U4 (b) one E2b slice including console | **(a)** (§10.1, §18) |
| D-H | Secret source | (a) a provider seam from the start (PostgreSQL is the managed provider, K1 supplies another) (b) PostgreSQL only in E2a | **(a)** (§9.7). Decided 2026-12-24: (a) |
| D-I | Scope of E2a for key lifecycle and hardening | (a) KEK and verifier-key rotation procedure, re-wrap command and control-plane hardening units in E2a (b) manual procedure now, command later | **(a)** (§9.8, §9.4). Decided 2026-12-24: (a) |
| D-J | Consumer namespace across methods | (a) method-qualified (`api_key:acme`, `jwt:<sub>`) in rules and rate-limit buckets (b) one flat namespace | **(a)** (§7.1, §7.4) |

Decided 2026-12-29 for E2d (the amendments in §7.2, §8.2 to §8.5, §12 and §18 state them): a certificate without an extended key usage extension is accepted; `max_chain_depth` is OpenSSL's verify depth, intermediates counted; `auth_reason` gains `untrusted`; the gauge `gatewayd_listener_client_ca_not_after_seconds{listener}` is added; `ca_ref` is part of the static form; more than 16 names of a kind is a per-request 401 `malformed`; the static `revoked` list holds `{cert_sha256}` or `{spki_sha256}` entries; a client certificate sends no `WWW-Authenticate` challenge; the response-cache bypass reuses the `authorization` reason. Decided 2026-12-29 and 2026-12-30 for the dynamic form (E2d-2): the capability name is `client_cert_sets`; the unused credential outbox table is dropped (migration `0006`); a client-certificate set keeps `max_lifetime_days` for its entries, while a revocation is bounded by 1,830 days, not by it; revocations count toward the 10,000 per key set and the 1.8 MiB limit stays, with the estimate by real lengths.

## 22. Pre-coding verification

Facts read from the local sources and the vendored dependency versions at the time of writing:

| # | Item | Result |
|---|---|---|
| L1 | Pingora 0.9.1 `TlsAccept` offers `certificate_callback` (mid-handshake, OpenSSL only) and `handshake_complete_callback` whose return value is stored in `SslDigest.extension`; `TlsSettings::with_callbacks`; `TlsSettings` derefs to the acceptor builder | Present (`pingora-core-0.9.1/src/listeners/mod.rs`, `listeners/tls/boringssl_openssl/mod.rs`, `protocols/tls/boringssl_openssl/`). Behaviour not yet exercised. |
| L2 | `openssl` 0.10.82: `SslRef::set_verify_cert_store`, `SslRef::set_verify`, `peer_certificate`, `peer_cert_chain`, `X509VerifyParamRef::{set_purpose,set_depth,set_flags}`, `SslOptions::NO_TICKET`, `SslContextBuilder::{set_session_cache_mode,set_num_tickets,set_session_id_context}`, `memcmp::eq` | Present (`openssl-0.10.82/src/ssl/mod.rs`, `x509/verify.rs`, `memcmp.rs`) |
| L3 | Node decode cap 8 MiB (`DECODE_CAP`), payload cap 4 MiB, `secrets: Vec::new()` in the cache, node TLS minimum 1.2 | Confirmed in `client.rs`, `envelope.rs`, `cache.rs`, `connector.rs` |
| L4 | `unchanged()` compares content and staleness only | Confirmed in `publish.py` |
| L5 | No `zeroize`, `secrecy`, `hmac` in `Cargo.lock`; `LimitCORE` absent in the units | Confirmed |
| L6 | `CAPABILITIES` has 19 entries and `NAMES` lists 13 of them; `unavailable_capabilities()` is an empty seam with no mode argument and three call sites | Confirmed in `serve.rs`, `capabilities.py`, `capability.rs`, `reload.rs`, `managed.rs` |
| L7 | `jwt.rs` already reads claims only after the signature check and accepts `typ` absent, `JWT`, `at+jwt` | Confirmed |

Still to be checked before planning each slice (needs a build, the network or a running stack):

| # | Item | Why | Slice |
|---|---|---|---|
| O1 | `certificate_callback` runs before the client's certificate is verified and a verify store set there with `set_verify_cert_store` applies to that connection; a certificate cell swapped by `ArcSwap` is served to new handshakes; `handshake_complete_callback` sees the verified certificate | Decides hot CA reload and hot certificate rotation (§8.5, §9.5, D17) | E2a, E2d |
| O2 | `NO_TICKET` plus `set_num_tickets(0)`, session cache off and a session id context really prevent resumption on a listener with `client_auth` (a resumption attempt is refused); TLS 1.3 post-handshake behaviour with client certificates; `X509_PURPOSE_SSL_CLIENT` rejects a certificate with only a server EKU | §8.2, §8.5 | E2d |
| O3 | Pingora's HTTP connector: POST with a small body, response size cap, redirect refusal, connection reuse, async DNS (no blocking resolver on a worker), per-call timeout covering every phase (the JWKS refresher already bounds a fetch at 10 s, `jwks_refresh.rs`) | §6.3, threat 11 | E2c |
| O4 | A zeroizing dependency and a base32 implementation (or an in-tree encoder, §4.2) pass the dependency baseline (advisories, licence, MSRV 1.99.1, `artifacts/dependency-baseline.json`), or the in-tree helpers are adequate; the baseline file named by plan F0 (`artifacts/dependency-baseline.json`) is not tracked in this tree, so its current location is also to be found | §4.2, §9.4 | E2a, E2b2 |
| O5 | The distributor's gRPC server minimum TLS version (grpcio defaults) and that secrets never ride a TLS 1.0/1.1 session; `cryptography` 50.0.2 provides `AESGCM`, key wrapping and constant-time comparisons used here | §9.3 | E2a |
| O6 | Whether C1 publish can create a generation with byte-identical content when only secret bindings changed (the `unchanged()` extension), and how rollback preflight reads `revision_secrets` | §9.3 | E2a |
| O7 | Introspection support and response fields of the IdPs the project documents (Keycloak and others; some products have no RFC 7662 endpoint), `typ`/`token_use` claim names used by `required_claims`, and RFC 9068 header and claim rules as published | §6.2, §6.3 | E2c |
| O8 | Duplicate header handling for `x-api-key` on HTTP/1.1 and HTTP/2 in Pingora (two values must be seen as two) and header-name case folding | §4.2, §7.5 | E2b1, E2b2 |
| O9 | The readiness reasons of C3 §10.7 stay unchanged under D-C(a); if D-C is decided as (b), the endpoint accepts a new reason `credentials_pending` without changing its shape | §5.4 | E2b2 |
| O10 | Proto additive oneof members: a node of the previous release receiving them (it is never sent them because of the capability check, but the behaviour on an unexpected oneof member decides how a mis-gated send fails) | §5.2 | E2b2 |
| O11 | Standards text as currently published: RFC 7662 (introspection), RFC 8725 (JWT BCP, cited in TD), RFC 9068 (access-token JWT profile), RFC 9110 (challenge on 401), RFC 6125 (identity matching), RFC 5280 (EKU, validity) | Citations and the `ApiKey` challenge convention (D8) | all |
| O12 | PostgreSQL 17: `text[]` constraints for consumers, trigger patterns copied from `0001_initial.sql`, `NOTIFY` payload size for the new channel, migration runner checksum rules, the cap trigger of §10.2, pruning of `credential_changes` | §10.2 | E2b2 |
| O13 | The pinned `prost-build` supports `skip_debug` (or an equivalent) so the generated `SecretMaterial` does not derive `Debug`; otherwise the wrapper-owns-the-field design of §9.4 is used | §9.4 | E2a |
| O14 | Pingora invokes `certificate_callback` only when the handshake pauses for it; whether that depends on how the acceptor is built; part of the O1 experiment | §9.5, §8.5 | E2a |
| O15 | Behaviour of specific upstream frameworks on underscore headers is general knowledge (CGI-style mapping), not tested here; the matrix of spellings of §15 is the contract, and the documentation lists what was tested | §7.5 | E2b1 |
| O16 | RFC 9068 `client_id` and `jti` requirements and the exact claim names of IdPs, to be read from the published text; grpcio's default minimum TLS on the distributor side | §6.2, §9.3 | E2c, E2a |
| O17 | The budgets of §13 are unmeasured (no baseline exists); the assertion that a second stream sees the 2 s and 7 s outbox bounds of C2 §7.3 under fan-out; the cap logic of `jwks_refresh.rs` was not read for this spec | §13, §5.3 | E2b2, E2c |

## 23. Definition of done

Per slice: every test of §15 for the slice passes locally and on Linux amd64 CI, and on arm64 for every test that does not need the PostgreSQL job (the control-plane tests follow the decision of §15 on an arm64 job); `pnpm check:types`, `pnpm test`, `pnpm test:e2e` and the control-plane and local-console suites are green; `test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass unchanged; the §13 budgets and the §5.3 revocation bound are measured against a recorded baseline run and published with raw results; the redaction canary is clean for every output listed in §12; every metric, log field, error code and capability matches §11 and §12; README, `docs/OPERATIONS.md`, the managed runbook and the feature matrix state exactly what is enforced, including the standalone refusals (§17), the established-stream limit (§5.5) and the hot-rotation outcome of O1; plan boxes and acceptance rows name their evidence; the descriptor pin and both generated proto trees are regenerated; the dependency baseline (wherever it is kept after O4) is current; a final whole-branch review is clean.
