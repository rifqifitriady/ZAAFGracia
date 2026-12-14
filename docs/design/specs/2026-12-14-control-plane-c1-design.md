# ZAAF Gracia — Control plane C1: domain, OIDC/RBAC and revision store

Date: 2026-12-14. Status: design approved by the owner in conversation (2026-12-14); this document records it. To be reviewed by the controller.
Builds on: `main` after V8 (v0.1) and U3. Reuses the U2 `gatewayd` runner pattern (`python/local-console/src/zaaf_console/gatewayd.py`). Sources: `docs/IMPLEMENTATION_PLAN.md` §4 C1–C4, `docs/TECHNICAL_DESIGN.md` §7, §9, §10, §17, §22, ADR-001/004/005/006/010, `docs/PRD.md` FR-15, FR-18, FR-27, `contracts/proto/gateway/control/v1/control.proto` (C2 context only).
Scope: v0.2 (milestone M2, managed mode) starts with two parallel tracks: **C1** (this document) and **M1.1** (E1/E3, separate spec). C1 delivers a new service, `python/control-plane` (package `gateway_control`), with authenticated, role-checked draft, validate and publish of native gateway configuration per deployment set, an immutable revision store with audit, and a transactional outbox for C2. C1 sends nothing to any node and changes nothing in the Rust gateway or the config schema.

## 1. Decisions

| Decision | Choice |
|---|---|
| Service | New FastAPI service `python/control-plane`, package `gateway_control`, separate from `zaaf-console`. Python ≥ 3.12. Dependencies pinned with hashes in `requirements.lock` (same `uv pip compile --generate-hashes` tooling and `--require-hashes --only-binary=:all:` install as `python/local-console`). Runtime dependencies: `fastapi`, `uvicorn`, `psycopg` (binary wheel), `psycopg-pool`, `PyJWT`, `cryptography`, `httpx`. No ORM. |
| Storage | PostgreSQL 17 through psycopg 3 (async). Versioned SQL migrations and a small in-house runner with a `schema_migrations` table. |
| Tenancy | One organisation, many deployment sets. Environment promotion is E7 (later). Multi-tenancy is out of scope. |
| Admin authentication | Any standard OIDC IdP through config (issuer, audience, role claim, discovery, JWKS). Bearer tokens only; the control plane verifies tokens and is not an OAuth server (TD §10, §18). README carries a Keycloak example. |
| Roles | Ordered `viewer < editor < publisher < admin`; each includes the ones below. An editor cannot publish. |
| Role sources | (a) OIDC claim mapping in config, global or per deployment set; (b) per-user overrides in the database, changed only by an admin and always audited. Effective role = the highest from all sources that apply (§4). |
| Validation | `gatewayd check --output json` as a bounded subprocess (U2 pattern): no shell, private 0700 temp dir, 0600 file, 5 s timeout, 1 MiB output cap per stream. |
| Stored bytes | The draft is serialised once to canonical bytes (§5.2). Those exact bytes are validated, hashed, stored in the revision and later handed to C2. `content_sha256` is SHA-256 over them. |
| Concurrency | Draft writes use `If-Match` on the draft version. Publish locks the deployment set row and uses `If-Match` on the current generation; of two concurrent publishes one gets 201, the other 412. |
| Generation | Per deployment set, starts at 1, rises by exactly 1 per publish, never reused or decreased (ADR-005). Rollback is C3 and will create a new generation. |
| Runner reuse | `validate.py` carries a copy of the U2 `GatewaydRunner` (check only), not an import: the two services ship separately. A shared package is a later refactor (§13). |
| Out of scope | Distribution to nodes (C2); rollout and rollback (C3); Python plugin (C4); managed console UI (U3-managed); packaging and deploying the control plane; environment promotion (E7); multi-tenancy. |

## 2. Service layout and configuration

Files: `python/control-plane/{pyproject.toml,requirements.lock,requirements-build.in,README.md}`, `src/gateway_control/{app,cli,settings,auth,rbac,validate,publish,audit,problems,logs}.py`, `src/gateway_control/store/{pool,sets,drafts,validations,revisions,roles,audit,outbox,migrate}.py`, `src/gateway_control/migrations/0001_initial.sql` (package data, so an installed service can migrate itself), `tests/`.

**CLI.** `gateway-control serve --config FILE` and `gateway-control migrate --config FILE [--check]`. Exit codes mirror `gatewayd`: 0 ok, 1 `--check` found pending migrations, 2 invalid config or arguments, 3 database unreachable within 10 s, schema not at the latest migration, any other database error (`database_error: <class> (SQLSTATE …)`, never the server message or DSN) or an unknown recorded migration (`migration_unknown`) (`serve` never migrates by itself).

**Config file** (JSON, read once at startup, unknown keys rejected, exit 2 on any error):

| Key | Meaning |
|---|---|
| `listen.address` | Default `127.0.0.1:8470`. A non-loopback address requires both `listen.tls_cert_file` and `listen.tls_key_file`, else exit 2. |
| `database.dsn_file` | Path to a file holding the libpq DSN (mode 0600 or 0400, else exit 2). The DSN is never logged. Pool min 2, max 10 connections; waiting for a connection longer than 5 s gives 503 `database_unavailable`. |
| `gatewayd.binary` | Absolute path to `gatewayd`. Checked to be an executable regular file at startup. |
| `oidc.issuer` | Required, `https://` URL, compared byte for byte with the token `iss` and the discovery `issuer`. |
| `oidc.audience` | Required string; the token `aud` must contain it. |
| `oidc.discovery_url` | Optional; default `<issuer>/.well-known/openid-configuration`. |
| `oidc.algorithms` | Non-empty subset of `["RS256", "ES256"]`; default both. |
| `oidc.role_claim` | Path to the role claim as a list of object keys, e.g. `["groups"]` or `["realm_access", "roles"]` (a list, so claim names containing dots or slashes stay unambiguous). |
| `oidc.ca_file` | Optional PEM bundle trusted for IdP fetches instead of the system store (used by tests). |
| `role_mapping.global` | Object: claim value → role. |
| `role_mapping.sets` | Object: deployment set **name** → (claim value → role). Names are used because set ids are created at runtime. |

**Health** (unauthenticated, outside `/api/v1`): `GET /health/live` 200; `GET /health/ready` 200, or 503 with `reasons[]` from `database_unavailable` and `idp_unavailable`.

## 3. Authentication (`auth.py`)

**IdP fetches.** HTTPS only, certificate verified (system store or `oidc.ca_file`), redirects not followed, 5 s total timeout per fetch, response cap 64 KiB for discovery and 256 KiB for JWKS. Discovery is fetched at startup and every 3600 s; its `issuer` must equal `oidc.issuer` and its `jwks_uri` must be `https://`, else it is rejected and logged as `oidc_discovery_invalid`. An IdP outage at startup is not fatal: the service starts, readiness reports `idp_unavailable`, and requests needing a token get 503 `idp_unavailable`.

**JWKS cache.** Refreshed every 300 s. Keys stay usable for at most 900 s after the last successful fetch; after that, requests get 503 `idp_unavailable` until a fetch succeeds (TD §7 defaults). An unknown `kid` triggers one refresh, shared by concurrent callers (singleflight) and at most one per 30 s; if the `kid` is still unknown the token is rejected. Accepted keys: RSA ≥ 2048 bits for RS256, EC P-256 for ES256; a key's `use`, if present, must be `sig`, and its `alg`, if present, must equal the token's `alg`.

**Token checks**, in order; every failure is 401:
1. `Authorization: Bearer <token>` (scheme case-insensitive), token at most 8192 bytes. A missing header gives `authentication_required`; anything else gives `invalid_token`. Both carry `WWW-Authenticate: Bearer` (with `error="invalid_token"` for the second).
2. Header: `alg` in `oidc.algorithms` (so `none`, `HS*` and anything else are rejected before any key is touched); `kid` required; `typ`, if present, is `JWT` or `at+jwt`; `crit` present is rejected. `jku`, `x5u`, `jwk` and `x5c` are ignored and never fetched.
3. Signature with the JWKS key for `kid` whose key type matches `alg`.
4. Claims: `iss` equals `oidc.issuer`; `aud` (string or array) contains `oidc.audience`; `exp` required; `nbf` honoured if present; `iat`, if present, not in the future; clock skew 30 s for all time checks; `sub` required, 1–255 characters.

The precise reason (`malformed`, `too_large`, `alg_not_allowed`, `unknown_kid`, `bad_signature`, `issuer_mismatch`, `audience_mismatch`, `expired`, `not_yet_valid`, `missing_claim`) is logged with the `request_id`, never returned. The identity of a request is `(issuer, sub)`; `actor` in every table is `sub` (one issuer per installation).

## 4. Authorization (`rbac.py`)

- Rank: `viewer`=1, `editor`=2, `publisher`=3, `admin`=4. A requirement of role R is met by any role ≥ R.
- **Claim roles.** The value at `oidc.role_claim` must be a string or an array of strings; any other shape yields no claim role and logs `role_claim_invalid`. Each value is matched exactly (case-sensitive) against the mapping keys; several matches give the highest role.
- **Overrides.** Rows in `role_assignments` keyed by `(subject, set_id)`; `set_id` NULL means global.
- **Effective global role** = max(global claim role, global override). **Effective role on set S** = max(global claim role, claim role from `role_mapping.sets[S.name]`, global override, override for S). No source means no role.
- Because the result is a maximum, an override can raise but never lower a role granted by the IdP; removing access is done in the IdP. The first admin must therefore come from claim mapping.
- Roles are resolved on every request (no cache), so an override change takes effect on the next request.
- Order of checks: 401 (token) → 404 `deployment_set_not_found` (unknown set id) → 403 `forbidden` with `required_role` in the body. Set existence is not hidden from a caller without a role on it: one organisation, random UUID ids.

## 5. Data model (`store/`, `migrations/`)

### 5.1 Tables (`0001_initial.sql`)

| Table | Columns and rules |
|---|---|
| `deployment_sets` | `id uuid` PK (server-generated v4), `name text` unique, matching `^[a-z0-9][a-z0-9-]{0,62}$`, immutable, `created_at timestamptz`. Sets are never deleted in C1. |
| `drafts` | `set_id` PK and FK, `version bigint ≥ 0` (the ETag), `document bytea NULL` (canonical bytes, NULL until the first write), `updated_by text NULL`, `updated_at timestamptz`. Exactly one row per set, created with the set at version 0. |
| `validations` | PK `(set_id, content_sha256, gatewayd_version)`, `content_sha256 bytea` (32 bytes), `gatewayd_version text` (the `gatewayd --version` string of the binary that ran the check, read once at startup), `valid boolean`, `errors jsonb` (array, at most 200 items `{code, pointer, message}`, `message` cut at 512 characters), `checked_at timestamptz`. Re-validating the same content replaces the row. Not purged in C1. |
| `revisions` | PK `(set_id, generation)`, `generation bigint > 0`, `content_sha256 bytea`, `document bytea NOT NULL`, `published_by text`, `published_at timestamptz`, `draft_version bigint`. A `BEFORE INSERT` trigger rejects any generation other than current max + 1 (or 1); a trigger rejects every `UPDATE` and `DELETE`. |
| `audit_log` | `id bigint` identity PK, `ts timestamptz`, `actor text`, `role text NULL`, `action text`, `set_id uuid NULL`, `result text`, `request_id uuid`, `details jsonb`. `UPDATE` and `DELETE` rejected by trigger. Never a config body, token or secret (§9). |
| `outbox` | `id bigint` identity PK, `set_id`, `generation`, `created_at timestamptz`, `delivered_at timestamptz NULL`. Unique `(set_id, generation)`, FK to `revisions`. Consumed by C2 (§10). |
| `role_assignments` | `subject text` (1–255), `set_id uuid NULL` (NULL = global, FK otherwise), `role text` (one of the four), `granted_by text`, `ts timestamptz`. Unique `(subject, set_id) NULLS NOT DISTINCT`. |
| `schema_migrations` | `version int` PK, `name text`, `sha256 text` (of the file), `applied_at timestamptz`. |

The current generation of a set is `coalesce(max(generation), 0)` from `revisions`; there is no separate counter column, so it cannot drift. All timestamps come from the database (`now()`, UTC).

**Migration runner.** Files `NNNN_name.sql`, applied in numeric order, each in its own transaction, under `pg_advisory_lock` so concurrent runners serialise. A recorded migration whose file checksum differs makes `migrate` and `serve` refuse to run (exit 3, `migration_checksum_mismatch`). Down-migrations are not supported.

### 5.2 Canonical document bytes

`json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")`. Bytes, not `jsonb`, are stored because `jsonb` rewrites numbers and key order, which would change the hash. The cap is 4,194,304 bytes (the `gatewayd` config cap); over it is 413 `document_too_large`. In the API `content_sha256` is 64 lowercase hex characters.

## 6. Validation (`validate.py`)

`POST /api/v1/deployment-sets/{id}/draft/validate` (editor):
1. `If-Match` is optional here; if present and not equal to the draft version, 412 `version_conflict`.
2. Read `(version, document)` in a short transaction; no database connection is held while `gatewayd` runs. A NULL document gives 409 `draft_empty`.
3. Run the runner: `mkdtemp` (0700), `config.json` created `O_EXCL` 0600, argv `[binary, "check", "--config=<file>", "--output=json"]`, no shell, `stdin` closed, environment only `PATH` and `LC_ALL=C`, 5 s timeout then kill and reap, 1 MiB cap on stdout and on stderr, temp dir always removed.
4. At most 4 checks run at once per process; a request waits at most 2 s for a slot, else 503 `validator_busy` with `Retry-After: 2`.
5. Exit 0 → `valid: true`; exit 1 → `valid: false` with the JSON `errors[]`. Upsert the `validations` row and write the audit row (`draft.validate`, result `ok` or `invalid`) in one transaction.
6. Runner failures write no validation row and are audited as result `error`: timeout 504 `gatewayd_timeout`; output cap 502 `gatewayd_output_too_large`; exit 2, 3 or other, non-JSON output, or binary not startable 502 `gatewayd_failed` (same codes as U2). `gatewayd` stdout and stderr are never logged; only the exit status is.

Response 200 (also when invalid; invalidity is a result, not a request error): `{draft_version, content_sha256, valid, validation_scope: "static", errors[], checked_at}`. A validation belongs to a content hash, not to a draft version: editing the draft and then restoring identical content keeps the earlier result.

## 7. Drafts and publish (`publish.py`)

**`If-Match` rules** (draft writes and publish): the value is a strong ETag `"<decimal>"`. Missing gives 428 `precondition_required`; malformed (weak, `*`, list, non-numeric) gives 400 `if_match_invalid`; not current gives 412 (`version_conflict` for drafts, `generation_conflict` for publish). Responses carry `ETag` with the current value.

**`PUT …/draft`** (editor). Body `{"document": <JSON object>}`. Canonicalise (§5.2), then `UPDATE drafts … WHERE set_id = $1 AND version = $2` setting `version + 1`; zero rows is 412. The audit row (`draft.update`) is in the same transaction. 200 `{version, content_sha256, updated_by, updated_at}` with the new `ETag`. A write neither validates nor invalidates anything.

**`POST …/publish`** (publisher). Header `If-Match: "<current generation>"` (`"0"` before the first publish). Body `{"draft_version": <int>}`, required, so the publisher publishes the version they reviewed. One transaction, `READ COMMITTED`, `SET LOCAL lock_timeout = '5s'`, `SET LOCAL statement_timeout = '10s'`:
1. `SELECT … FROM deployment_sets WHERE id = $1 FOR NO KEY UPDATE` (serialises publishes of the set without blocking the `FOR KEY SHARE` locks that foreign-key checks from draft, validation and audit writes take; controller decision 2026-12-14). Lock timeout gives 503 `set_busy` with `Retry-After: 1`. A `statement_timeout` anywhere in a request gives 503 `database_timeout` with `Retry-After: 1`, never 500.
2. Current generation ≠ `If-Match` → 412 `generation_conflict`.
3. Read the draft; `version` ≠ `draft_version` → 412 `version_conflict`; NULL document → 409 `draft_empty`.
4. Compute `content_sha256` of the draft bytes; no `validations` row for `(set_id, sha, current gatewayd_version)` with `valid = true` → 409 `not_validated` (a passing result from an older or newer `gatewayd` does not count: after a `gatewayd` upgrade the draft must be validated again; owner decision 2026-12-14).
5. Same sha as the current revision → 409 `no_changes` (a re-publish of identical content is refused; C3 rollback publishes older content as a new generation).
6. Insert the revision at generation + 1, the audit row (`revision.publish`, result `ok`), the outbox row, and `pg_notify('gateway_control_outbox', '<set_id>')`; commit.

201 with `Location: /api/v1/deployment-sets/{id}/revisions/{generation}`, `ETag: "<generation>"`, body `{set_id, generation, content_sha256, draft_version, published_by, published_at}`. A refusal rolls back and is then audited in its own transaction (§9). A client that lost a 201 retries with the same `If-Match`, gets 412, and confirms through `GET …/revisions`; C1 has no idempotency key. A failed commit leaves no revision, audit row or outbox row; a committed publish always has all three.

## 8. Admin API (`/api/v1`)

| Method and path | Role | Notes |
|---|---|---|
| `GET /me` | any valid token | `{issuer, subject, global_role, set_roles: [{set_id, name, role}]}`; roles may be `null`. |
| `GET /deployment-sets` | viewer (global, or on the set) | Visible sets ordered by name: `{items: [{id, name, created_at, generation, draft_version}]}`. A caller with no role anywhere gets 200 with an empty list. |
| `POST /deployment-sets` | admin (global) | Body `{name}`. 201 with `Location`; creates the draft at version 0. Duplicate name 409 `deployment_set_exists`. |
| `GET /deployment-sets/{id}/draft` | editor | `{set_id, version, document, content_sha256, updated_by, updated_at, validation}`; `ETag: "<version>"`; `document` and `content_sha256` are `null` before the first write; `validation` is the row for the current sha or `null`. |
| `PUT /deployment-sets/{id}/draft` | editor | §7. |
| `POST /deployment-sets/{id}/draft/validate` | editor | §6. |
| `POST /deployment-sets/{id}/publish` | publisher | §7. |
| `GET /deployment-sets/{id}/revisions` | viewer | Newest first, metadata only, `?before=<generation>&limit=` (default 50, max 200); `ETag: "<current generation>"`; `next_before` for paging. |
| `GET /deployment-sets/{id}/revisions/{generation}` | viewer | Metadata plus `document` (parsed from the stored bytes). Unknown generation 404 `revision_not_found`. |
| `GET /audit` | viewer | Newest first; filters `set_id`, `action`, `actor`, `result`, `before=<id>`, `limit` (default 50, max 200). Returns rows for sets where the caller has a role, plus rows with `set_id` NULL only when the caller has a global role. |
| `GET /role-assignments` | admin | Filters `subject`, `set_id`; returns only assignments in scopes where the caller is admin. |
| `PUT /role-assignments` | admin of the scope | Body `{subject, set_id: uuid \| null, role}`; upsert; 200. Global rows need global admin; set rows need admin on that set. |
| `DELETE /role-assignments?subject=…[&set_id=…]` | admin of the scope | Omitted `set_id` means the global row. 204; absent row 404 `role_assignment_not_found`. |

**Errors.** Every error is `application/problem+json` `{type: "about:blank", title, status, code, request_id, errors?: [{code, pointer, message}]}`; `pointer` is an RFC 6901 pointer into the request body. Codes beyond those named above: 401 `authentication_required`, `invalid_token`; 403 `forbidden`; 404 `not_found`; 405 `method_not_allowed`; 413 `payload_too_large`; 415 `unsupported_media_type`; 422 `request_invalid`; 500 `internal` (generic title; details only in the log); 503 `database_unavailable`, `idp_unavailable`, `database_timeout` (a `statement_timeout`, or a `lock_timeout` outside the publish set lock; `Retry-After: 1`). `set_busy` is only the publish set-lock timeout.

**HTTP rules.**
- Request body cap 4 MiB (4,194,304 bytes): a larger `Content-Length` is refused before reading, and a streamed body is cut at the cap; both give 413 `payload_too_large`.
- A body must be `Content-Type: application/json`, else 415.
- Every request model has `extra="forbid"`; unknown or mistyped fields give 422 `request_invalid` with pointers.
- Bearer token only: no cookies are set or read, no CORS middleware, `OPTIONS` is 405.
- No filesystem path is ever taken from a request; the only paths come from the config file.
- Every response carries `X-Request-ID` (a server-generated UUIDv4; any incoming value is ignored), `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.

## 9. Audit and logging (`audit.py`, `logs.py`)

**Audited actions:** `deployment_set.create`, `draft.update`, `draft.validate`, `revision.publish`, `role_assignment.put`, `role_assignment.delete`. A mutating request is audited when it is authenticated and ends in 2xx, 403, 409, 412, 428 or a runner/server failure (502, 503, 504, 500). `result` is one of `ok`, `invalid` (validation found errors), `denied` (403), `conflict` (409, 412, 428), `error` (5xx). Malformed requests (400, 404, 413, 415, 422) and 401s are logged, not audited; reads are not audited. `role` is the caller's effective role in the action's scope.

**`details`** is built from an allow-list: `name`, `draft_version`, `content_sha256`, `generation`, `valid`, `error_count`, `error_codes` (unique, at most 20), `problem_code`, `subject`, `role`, `previous_role`. Never a document or part of one, gatewayd messages, a token, a claim set or a DSN.

**Logs.** JSON lines on stderr: `ts`, `level`, `event`, `request_id`, `method`, `route` (the path template), `status`, `duration_ms`, `actor`, `set_id`, `code`. Never a request or response body, the `Authorization` header, a token, the DSN, or `gatewayd` output. The uvicorn access log is disabled so this is the only request log.

## 10. Outbox interface for C2

C1 writes the outbox; C2 builds the consumer. The contract:
- **Write side (C1).** One row per committed revision, inserted in the publish transaction, plus `NOTIFY gateway_control_outbox` with payload `<set_id>`, delivered by PostgreSQL only on commit. Rows are never deleted by C1.
- **Claim.** `store/outbox.py` exposes `claim(conn, limit: int) -> list[OutboxItem]` (`OutboxItem = {id, set_id, generation, created_at}`): `SELECT … WHERE delivered_at IS NULL ORDER BY id FOR UPDATE SKIP LOCKED LIMIT $limit`, inside the caller's transaction, and `mark_delivered(conn, set_id, up_to_generation)` which stamps every undelivered row of that set with generation ≤ `up_to_generation`.
- **Semantics.** At-least-once. The consumer keys work by `(set_id, generation)` and is idempotent. Delivery is newest-full-snapshot (ADR-005): for a set, only the highest undelivered generation needs sending; older rows are marked delivered with it. `NOTIFY` is a wake-up only; the consumer also polls (C2 sets the interval) so a lost notification costs latency, not correctness.
- **Meaning of `delivered_at`.** The distributor has taken responsibility for the generation (snapshot built and queued for nodes). It is not a node ACK; per-node desired and active state, ACK/NACK and convergence are C2/C3 tables.
- **Read path.** The consumer reads bytes and sha from `revisions` by `(set_id, generation)`, and verifies `sha256(document) == content_sha256` before use.
- **Left to C2.** Epoch, lease and fencing (TD §22, `control.proto` `Revision.epoch`); compiling native bytes into the `gateway.runtime/v1alpha1+json` payload; node identity and enrollment tables. C2 adds them in its own migrations and must not change the meaning of the C1 tables.

## 11. Testing

Tests live in `python/control-plane/tests/` (`test_auth`, `test_rbac`, `test_drafts`, `test_validate`, `test_publication`, `test_audit`, `test_migrations`, `test_outbox`) and run with `python -m pytest -q`.

**Fixtures.**
- PostgreSQL 17, real. If `GATEWAY_CONTROL_TEST_DSN` is set (CI), use it. Otherwise start one per test session with `initdb` and `pg_ctl` from `PG_BIN` or `PATH`, in a temp dir, `listen_addresses=''` (Unix socket only), stopped and removed at session end. A server whose major version is not 17 fails the session with a clear message. Each test gets a fresh database cloned from a migrated template database.
- Fake OIDC issuer: an HTTPS server on `127.0.0.1` port 0 with a test CA generated at runtime (the `tests/integration/{jwks_server,pki}.py` pattern, copied into this package), serving discovery and JWKS, with RSA and P-256 signing keys that mint tokens. Keys are replaceable at runtime and fetches are counted.
- Real `gatewayd`: `$ZAAF_GATEWAYD`, else `target/release/gatewayd`; missing fails the run (as in `python/local-console`). Only the timeout and output-cap tests use a stub script in place of the binary.

**Required cases.**
- RBAC: an editor gets 403 on publish; each endpoint against each role, at the global and set level; claim mapping, string and array claims, nested `role_claim` path, unmatched values; an override raises a role and cannot lower an IdP role; only an admin changes overrides; every change is audited.
- Concurrency: two simultaneous publishes with the same `If-Match` give exactly one 201 and one 412; 20 parallel publishers give the same result.
- Validation binding: a draft edited after validation gives 409 `not_validated`; restoring identical content publishes without re-validating.
- Monotonic generation: generations are gapless 1..n; the trigger rejects a direct insert at a wrong generation and any `UPDATE`/`DELETE` on `revisions` and `audit_log`.
- Crash safety:
  - a backend terminated with `pg_terminate_backend` while the publish waits for the row lock leaves no revision, audit or outbox row;
  - an exception injected after the inserts and before commit rolls everything back;
  - after a stress run, the counts of revisions, outbox rows and `revision.publish`/`ok` audit rows are equal.
- Draft preconditions: 428, 400, 412 for `PUT` and publish; body over 4 MiB gives 413; unknown fields give 422; non-JSON content type gives 415.
- Validator: valid example (`examples/standalone/gateway.json`) passes; an invalid document gives `valid:false` with pointers; timeout gives 504; output cap gives 502; at most 4 concurrent runs; the temp dir is removed in every outcome.
- Token edge cases: valid RS256 and ES256; wrong issuer; wrong audience; expired beyond the 30 s skew (and accepted within it); `nbf` in the future; missing `sub`; unknown `kid` (one refresh, then 401; a second unknown `kid` within 30 s causes no fetch); `alg: none`; HS256 signed with the RSA public key bytes; `jku` header not fetched; oversize token; JWKS older than 900 s gives 503; discovery with a mismatched issuer is rejected.
- No secrets: a document with a canary string goes through draft, validate, publish and an invalid validation. The canary must not appear in any `audit_log` column, `outbox`, a problem response or the captured log; tokens and the DSN must not appear in the log.
- Migrations: fresh apply, re-run is a no-op, checksum tamper refused, two concurrent runners serialise, `serve` refuses a schema that is behind.
- Outbox: `claim` with `SKIP LOCKED` from two connections never returns the same row; `mark_delivered` covers older generations; `NOTIFY` arrives only after commit.

## 12. CI workflow

New `.github/workflows/control-plane.yml`, hardened like the others:
- **Triggers:** push to `main`, pull requests and `workflow_dispatch`, on changes to `python/control-plane/**`, `apps/gatewayd/**`, `crates/**`, `Cargo.toml`, `Cargo.lock`, `rust-toolchain.toml`, `contracts/config/**`, `examples/standalone/**` and the workflow file.
- **Hardening:** `permissions: contents: read`; actions pinned by full commit SHA; `actions/checkout` with `persist-credentials: false`; a concurrency group with `cancel-in-progress`.
- **Job:** `ubuntu-24.04`, `timeout-minutes: 30`. Service container `postgres:17`, pinned by image digest when the workflow is written, with a health check and a CI-only password.
- **Steps:**
  1. Build `gatewayd` with Rust 1.99.1 (`cargo build --release --locked -p gatewayd`), after restoring a cargo cache (registry and `target/`, `actions/cache` pinned by SHA, keyed on the toolchain and `Cargo.lock`) so the job stays well inside its 30 minutes.
  2. Install with `--require-hashes --only-binary=:all:`.
  3. Run `pytest -q` with `GATEWAY_CONTROL_TEST_DSN` and `ZAAF_GATEWAYD` set.

## 13. Out of scope, source notes and risks

- **Out of scope:** see §1. Also not in C1: deleting deployment sets, an idempotency key for publish, purging `validations` or `outbox`, an OIDC login flow for browsers (the console obtains tokens in U3-managed).
- **Source notes** (owner decisions of 2026-12-14 override older text):
  - TD §10 and IP C1 describe `/v1/sets/{set_id}/drafts` with many drafts per set, publish returning 202 with a `rollout_id`, and a validator fed through stdin/stdout. C1 instead has one draft per set under `/api/v1/deployment-sets`, publish returns 201 with the revision (rollout is C3), and the validator gets a private temp file, because `gatewayd check` reads only `--config`.
  - IP C1 asks for a "source ownership conflict stays 409" test. In C1 every set is owned by the control plane and no other source exists, so that test moves to C2, where a node with a file-owned config can enrol.
  - `PROJECT_STRUCTURE.md` lists `python/control-plane/migrations/0001_initial.sql` and module names `models`, `repository` and `publication`. C1 uses `src/gateway_control/migrations/`, `store/` and `publish.py`, and updates `PROJECT_STRUCTURE.md`.
- **Risks:**
  - Validation results are tied to the content and to the `gatewayd` version that ran the check (owner decision 2026-12-14): after a `gatewayd` upgrade a draft must be validated again before publish. The validator's version can still differ from a node's `gatewayd`; the node's own prepare (C2 NACK) stays the final authority.
  - `gatewayd check` is static: it cannot see certificate, CA or plugin files on nodes, so a validated revision can still be rejected by a node.
  - The copied runner can drift from U2. Mitigation: both copies carry the same tests for timeout, output cap and temp-dir cleanup.
  - Overrides can only raise roles, so an IdP misconfiguration that grants `admin` cannot be corrected inside the control plane.
  - Set existence is visible to any authenticated caller who knows a UUID.
  - Wall-clock timestamps come from the database server; ordering uses `id` and `generation`.

## 14. Definition of done

- `python/control-plane` installs from its hash-pinned lock and runs `serve` and `migrate`.
- Every §11 case passes locally against PostgreSQL 17 from `initdb`, the fake issuer and a real `gatewayd`, and in the new `control-plane.yml` workflow.
- No test is skipped for lack of PostgreSQL or `gatewayd`.
- The canary test proves no body, token, secret or DSN in audit, logs or problem responses.
- `python/control-plane/README.md` documents:
  - the config file;
  - running `migrate`;
  - the role model and effective-role rule;
  - a Keycloak example (realm, client, audience mapper, `realm_access.roles` claim path, mapping to the four roles).
- `docs/PROJECT_STRUCTURE.md` matches the layout in §2.
- The outbox interface in §10 is implemented with its tests, ready for C2.
- A final whole-branch review is clean.
