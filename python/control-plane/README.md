# ZAAF Gracia control plane

`gateway-control` is the managed-mode admin service: authenticated, role-checked draft, validate
and publish of native gateway configuration per **deployment set**, an immutable revision store with
an audit log, and a transactional outbox (C1). Its distributor (C2) sends each registered node of
the set its desired revision over mTLS gRPC (revisions published while a node is busy or away
coalesce into the newest); see [Distributor (C2)](#distributor-c2). Every publish opens a rollout
(C3): the set's canary nodes get it first and the others follow after a soak; see
[Rollouts](#rollouts-c3), [Rollback](#rollback) and [Set policy](#set-policy).

- Browser console: `zaaf-console-managed` ([python/managed-console](../managed-console/README.md)) signs users in through the identity provider and forwards an allow-list of read and write calls (set creation, drafts, validate, publish, rollback, rollout halt and promote, the rollout policy) to this API with the user's Bearer token; this service stays Bearer-only.
- Storage: PostgreSQL 17. Validation: the real `gatewayd check`, run as a bounded subprocess.
- Admin authentication: Bearer tokens from any standard OIDC identity provider (RS256 or ES256).
  The control plane verifies tokens; it is not an OAuth server and sets no cookies.

## Install

Python 3.12 or newer. Every third-party dependency is pinned with hashes in `requirements.lock`. The
control plane imports the distributor core, the sibling package `python/distributor-core`
(`gateway_distributor`), which the Kubernetes controller will share; install it after the lock file, also
without dependencies (its pins are the same as this package's, and a test keeps them equal).

```sh
cd python/control-plane
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../distributor-core
```

A checkout that is updated with `git pull` alone, without that last command, cannot import the core:
importing `gateway_control` raises a `ModuleNotFoundError` whose message names the command, and the
`gateway-control` command prints that message as one line and exits 4. An environment installed before
K1a runs the `-e .` line once more, so that its `gateway-control` command is the new one.

## Configuration

One JSON file, read once at startup. Unknown keys are rejected; any error exits with status 2.

```json
{
  "listen": {"address": "127.0.0.1:8470"},
  "database": {"dsn_file": "/etc/gateway-control/dsn"},
  "gatewayd": {"binary": "/usr/local/bin/gatewayd"},
  "oidc": {
    "issuer": "https://keycloak.example.com/realms/zaaf",
    "audience": "gateway-control",
    "role_claim": ["realm_access", "roles"]
  },
  "role_mapping": {
    "global": {
      "gateway-viewer": "viewer",
      "gateway-editor": "editor",
      "gateway-publisher": "publisher",
      "gateway-admin": "admin"
    },
    "sets": {"payments": {"payments-publisher": "publisher"}}
  }
}
```

| Key | Meaning |
|---|---|
| `listen.address` | Default `127.0.0.1:8470`. A non-loopback address needs `listen.tls_cert_file` and `listen.tls_key_file`, else exit 2. |
| `database.dsn_file` | File holding the libpq DSN, mode 0600 or 0400. The DSN is never logged. Pool: 2 to 10 connections; waiting more than 5 s for one gives 503 `database_unavailable`. |
| `gatewayd.binary` | Absolute path to an executable `gatewayd`. Its `--version` is read once at startup. |
| `oidc.issuer` | Required `https://` URL, compared byte for byte with the token `iss` and the discovery `issuer`. |
| `oidc.audience` | Required; the token `aud` must contain it. |
| `oidc.discovery_url` | Default `<issuer>/.well-known/openid-configuration`. |
| `oidc.algorithms` | Subset of `["RS256", "ES256"]`; default both. |
| `oidc.role_claim` | Path to the role claim as a list of object keys, e.g. `["groups"]` or `["realm_access", "roles"]`. |
| `oidc.ca_file` | Optional PEM bundle for IdP fetches instead of the system trust store. |
| `role_mapping.global` | Claim value → role, for every deployment set. |
| `role_mapping.sets` | Deployment set **name** → (claim value → role). |
| `secrets.keks` | Optional. Key-encryption key files by key id (1 to 8 entries; an id is lowercase letters, digits and hyphens, at most 63 characters). See [Secrets (E2a)](#secrets-e2a). |
| `secrets.active` | Required with `secrets`: the id in `secrets.keks` that wraps new data keys. |

IdP fetches are HTTPS only, certificate-verified, never redirected, 5 s each, at most 64 KiB
(discovery) and 256 KiB (JWKS). Keys are refreshed after 300 s and stay usable for 900 s after the
last good fetch; an unknown `kid` triggers at most one refresh per 30 s. An IdP outage at startup is
not fatal: readiness reports `idp_unavailable` until a fetch succeeds, and a request that needs a
key while none is usable gets 503 `idp_unavailable`.

Signing-key rules. A JWKS entry is used only when it has a non-empty `kid`, its `use` is `sig` (or
absent) and its `alg`, if present, matches the token `alg`. An RS256 key must be RSA with a modulus
of 2048 to 8192 bits and an odd public exponent from 65537 up to 2^64. An ES256 key must be EC on
curve P-256. A JWK with any private member is refused, as is any other key type or curve. A refused
key is skipped and logged (`oidc_jwk_skipped`, with a reason and no key material); the other keys of
the set stay usable. A token whose `kid` matches no usable key for its `alg` is a 401.

## Database migrations

```sh
.venv/bin/gateway-control migrate --config /etc/gateway-control/config.json          # apply
.venv/bin/gateway-control migrate --config /etc/gateway-control/config.json --check  # exit 1 if pending
```

Migrations ship inside the package (`gateway_control/migrations/NNNN_name.sql`), run in order, each
in its own transaction, under an advisory lock (concurrent runners wait for each other). A migration
file that changed after it was applied stops both `migrate` and `serve` (`migration_checksum_mismatch`).

## Run

```sh
.venv/bin/gateway-control serve --config /etc/gateway-control/config.json
```

`serve` never migrates: it exits with status 3 when the schema is not at the latest migration or
the database is unreachable within 10 s. Exit codes, the same for both commands:

| Code | Meaning |
|---|---|
| 0 | Success (`--help` too). |
| 1 | `migrate --check` found pending migrations; nothing was changed. |
| 2 | Invalid arguments, or a config file that cannot be read, is not JSON, has an unknown key or a bad value, or whose `database.dsn_file` is not a connection string libpq can parse. The message names the key, never the value. |
| 3 | The database is unreachable within 10 s (`database_unavailable`), any other database error such as a failed statement or a missing privilege (`database_error`, with the error class and SQLSTATE but never the server's message), a migration file changed after it was applied (`migration_checksum_mismatch`), the database has a migration this release does not ship (`migration_unknown`), or `serve` found the schema not current (`schema_outdated`). |
| 4 | The distributor core package is not installed: the command prints one line that names the install command and does nothing else. |

`serve` also reads `gatewayd --version` and opens the database pool at startup; if either fails,
the process stops during startup instead of serving. Logs are JSON lines on stderr; the access log is
off, and no body, token, DSN or `gatewayd` output is logged. Library log records (uvicorn,
psycopg's pool, asyncio, Python warnings) become JSON events too, with the library's message
dropped: for example `listening`, `database_connect_failed` while the pool cannot reconnect, or
`library_log` with the logger name in `reason`.

Health, without authentication: `GET /health/live` (200) and `GET /health/ready` (200, or 503 with
`reasons` from `database_unavailable` and `idp_unavailable`).

## Roles

Four roles, each including the ones below it: `viewer` < `editor` < `publisher` < `admin`.
An editor edits and validates drafts but cannot publish.

Roles come from two sources:

1. **Claim mapping** in the config file: the values at `oidc.role_claim` (a string or an array of
   strings, matched exactly) mapped by `role_mapping.global` and `role_mapping.sets.<set name>`.
2. **Overrides** in the database, per user, global or per set, changed only by an admin through
   `PUT /api/v1/role-assignments` and `DELETE /api/v1/role-assignments`, always audited.

**Effective role on a set** = the highest of: the global claim role, the claim role for that set's
name, the global override, and the override for that set. The effective global role is the highest
of the global claim role and the global override. Because it is a maximum, an override can raise a
role but never lower one the IdP grants: remove access in the IdP. The first admin must come from
claim mapping. Roles are resolved on every request, so a change applies to the next request.

## API

All under `/api/v1`, Bearer token required. Errors are `application/problem+json` with a stable
`code` and the `request_id` (also in the `X-Request-ID` header).

| Method and path | Role |
|---|---|
| `GET /me` | any valid token |
| `GET /deployment-sets`, `GET /deployment-sets/{id}` | viewer |
| `POST /deployment-sets` `{name}` | global admin |
| `GET`, `PUT /deployment-sets/{id}/draft` | editor (`PUT` needs `If-Match: "<draft version>"`) |
| `POST /deployment-sets/{id}/draft/validate` | editor |
| `POST /deployment-sets/{id}/publish` `{draft_version, rollout?: {mode}}` | publisher (`If-Match: "<current generation>"`, `"0"` first); `mode: "immediate"` needs admin |
| `POST /deployment-sets/{id}/rollback` `{generation, reset_draft?, draft_version?}` | admin (`If-Match: "<current generation>"`) |
| `GET /deployment-sets/{id}/revisions[/{generation}]` | viewer |
| `GET /deployment-sets/{id}/rollouts[/{rollout_id}]` | viewer |
| `POST /deployment-sets/{id}/rollouts/{rollout_id}/promote` | admin (`If-Match: "<rollout version>"`) |
| `POST /deployment-sets/{id}/rollouts/{rollout_id}/halt` | publisher (`If-Match: "<rollout version>"`) |
| `GET /deployment-sets/{id}/policy` | viewer |
| `PUT /deployment-sets/{id}/policy` `{canary_soak_seconds, max_stale_seconds}` | admin (`If-Match: "<policy version>"`) |
| `GET`, `POST /deployment-sets/{id}/secrets`, `DELETE /deployment-sets/{id}/secrets/{secret_id}`, `POST .../secrets/{secret_id}/versions`, `POST .../versions/{n}/retire`, `POST .../versions/{n}/revoke` | admin of the set (see [Secrets (E2a)](#secrets-e2a)) |
| `GET /audit` | viewer on at least one set (or global); a caller sees the rows of the sets they can see, a global role sees all |
| `GET`, `PUT`, `DELETE /role-assignments` | admin of the scope (global rows need a global admin) |

A draft is one JSON object, stored as canonical bytes (sorted keys, no whitespace, UTF-8, no NaN or
infinity), at most 4 MiB. Those exact bytes are validated, hashed (`content_sha256`) and, on publish,
stored in the revision.

**Validation is tied to the `gatewayd` version.** A result is stored per (deployment set, content
hash, `gatewayd --version` string). Publishing needs a passing result for the exact draft bytes **by
the `gatewayd` version the control plane runs now**; otherwise it is 409 `not_validated`. That
version is read once, when the control plane starts. After a `gatewayd` upgrade, restart the control
plane and validate again before publishing; results from the old version stay stored but no longer
count. A validation belongs to the content, so restoring identical content keeps its earlier result.
The tie is the version string, so a rebuilt `gatewayd` that reports the same string keeps its
results. Publishing content equal to the current revision is refused (`no_changes`) unless the
set policy's staleness limit differs from that revision's (see [Set policy](#set-policy)). Generations
start at 1 and rise by exactly 1 per publish. A validation is `"validation_scope": "static"`:
`gatewayd check` cannot see the certificate, CA or plugin files on a node, so a node can still
reject a validated revision (C2).

`gatewayd check` runs without a shell, in a private temporary directory, with only `PATH` and
`LC_ALL=C` in its environment, for at most 5 s and at most 1 MiB of output per stream. At most 4
checks run at once; a request that waits more than 2 s for a slot gets 503 `validator_busy`.
Messages from `gatewayd` are stored with every character PostgreSQL cannot hold (control characters,
a lone surrogate) replaced by U+FFFD, at most 200 errors of 512 characters each.

**Control characters are refused in identifiers.** A role-assignment `subject` (body or query), the
`action`, `actor` and `result` filters of `GET /audit`, and a token `sub` must not contain a C0
control character (U+0000 to U+001F) or DEL; the API gives 422 `request_invalid`, and a token with
such a `sub` is a 401. Deployment set names are limited to `[a-z0-9-]`, 1 to 63 characters, starting
with a letter or digit. Draft documents are stored as bytes and are not subject to this rule.

## Errors

Every error is `application/problem+json`: `{type: "about:blank", title, status, code, request_id}`,
plus `errors[]` of `{code, pointer, message}` for 422. The `code` is stable; the title is not.

| Status | Codes |
|---|---|
| 400 | `if_match_invalid` |
| 401 | `authentication_required`, `invalid_token` (both with `WWW-Authenticate: Bearer`) |
| 403 | `forbidden` (names `required_role`) |
| 404 | `not_found`, `deployment_set_not_found`, `revision_not_found`, `role_assignment_not_found`, `rollout_not_found` |
| 405 | `method_not_allowed` (`OPTIONS` too: there is no CORS) |
| 409 | `deployment_set_exists`, `draft_empty`, `not_validated`, `no_changes`, `rollout_not_open` |
| 412 | `version_conflict` (draft, rollout, policy), `generation_conflict` (publish, rollback) |
| 413 | `payload_too_large`, `document_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `request_invalid`, `revision_invalid` (rollback content fails validation, with `errors[]`) |
| 428 | `precondition_required` |
| 500 | `internal` (details only in the log) |
| 502 | `gatewayd_failed`, `gatewayd_output_too_large` |
| 503 | `database_unavailable`, `database_timeout`, `set_busy`, `validator_busy`, `idp_unavailable` |
| 504 | `gatewayd_timeout` |

The four 503 codes you will retry:

- `set_busy`: **only** another publish or rollback held the deployment set, or another change held
  the rollout (promote, halt), longer than the 5 s lock timeout. `Retry-After: 1`.
- `database_timeout`: a statement ran past the 10 s `statement_timeout`, or a lock wait anywhere
  other than the publish set lock passed the 5 s `lock_timeout` (for example two writes to the same
  role assignment, or a concurrent creation of the same set name). `Retry-After: 1`.
- `validator_busy`: 4 validations were already running. `Retry-After: 2`.
- `idp_unavailable`: no usable signing key could be fetched. No `Retry-After`.

`database_unavailable` (no `Retry-After`) means no pool connection within 5 s or a lost connection.
A `gatewayd` that cannot run, exits with an unexpected status or prints something that is not the
expected JSON is `gatewayd_failed`; none of the `gatewayd_*` failures stores a validation. Every
response carries `X-Request-ID` (a fresh UUID, an incoming value is ignored), `Cache-Control:
no-store` and `X-Content-Type-Options: nosniff`.

## Concurrency, locks and timeouts

- Publish runs in one `READ COMMITTED` transaction and locks the deployment set row with
  `SELECT … FOR NO KEY UPDATE`. That serialises publishes of one set (two concurrent publishes: one
  201, the other 412) without blocking the `FOR KEY SHARE` locks that the foreign keys of draft,
  validation and audit writes take, so editing and validating continue while a publish waits.
- Every pool connection sets `lock_timeout` to 5 s and `statement_timeout` to 10 s; publish sets
  the same two with `SET LOCAL`. A timeout is always a 503 with the codes above, never a 500. A
  publish that fails leaves nothing behind: the revision, its audit row and its outbox row commit
  together or not at all.
- The pool has 2 to 10 connections and a request waits at most 5 s for one.
- Draft writes use `If-Match: "<draft version>"`; publish uses `If-Match: "<current generation>"`
  and `draft_version` in the body, so an edit after review or a publish by someone else is a 412.

## Audit and outbox

Every create, draft update, validation, publish, rollback, rollout promote or halt, policy update
and role-assignment change writes an audit row in the same transaction as the change, and a refused
or failed attempt is audited separately when the caller was authenticated (results `ok`, `invalid`,
`denied`, `conflict`, `error`). Reads, 400, 404, 413, 415, 422 (except a rollback's
`revision_invalid`, audited `invalid`) and 401 are not audited. The distributor's automatic halts and
promotions are rows by `system:distributor` with no role and `automatic: true`. Rows hold an allow-listed set of detail fields and never a document, a
token or a DSN; the table rejects `UPDATE` and `DELETE`.

Each publish also inserts one `outbox` row and sends `NOTIFY gateway_control_outbox` with the set
id in the same transaction. `gateway_control.store.outbox` offers `claim` (`FOR UPDATE SKIP LOCKED`)
and `mark_delivered`, which the distributor (C2) uses; delivery is at least once and the
notification is only a wake-up. No outbox row is ever deleted.

## Out of scope

- Secret bundles sent by the control plane (E2: TLS material is operator-mounted files), the node
  disk cache, offline restart and staleness enforcement on the node (C3b), metric-based rollout
  gates, distributor high availability (E9), the Python plugin (C4), the managed console UI, and
  packaging or deploying the control plane.
- Environment promotion, multi-tenancy (one organisation, many deployment sets).
- Deleting deployment sets, an idempotency key for publish, purging `validations` or `outbox`, and a
  browser OIDC login flow: tokens come from your IdP, the control plane only verifies them.
- Lowering a role from inside the control plane: overrides only raise.
- Hiding a set's existence: a caller with a valid token can tell a set UUID (403 when the role is
  too low) from an unknown one (404).

## Keycloak example

1. Create the realm `zaaf`. Its issuer is `https://<keycloak host>/realms/zaaf`.
2. Create the realm roles `gateway-viewer`, `gateway-editor`, `gateway-publisher` and
   `gateway-admin`, and assign them to users or groups. Keycloak puts realm roles in the access
   token at `realm_access.roles`, so `oidc.role_claim` is `["realm_access", "roles"]`.
3. Create the client that obtains tokens for administrators (for example `gateway-console`).
4. Give its tokens the audience: Client scopes → the client's dedicated scope → Add mapper →
   *Audience*, with *Included Custom Audience* `gateway-control` and *Add to access token* on.
   `oidc.audience` is then `gateway-control`.
5. Keep the realm's default RS256 signing key (or add an ES256 key). The control plane reads
   discovery and JWKS from the realm itself.
6. Map the roles as in the configuration example above. For one deployment set only, map a
   realm role under `role_mapping.sets.<set name>`.

## Distributor (C2)

`gateway-control distributor --config FILE` runs beside `serve`, with the same config file and
database (the schema is at version 4: run `gateway-control migrate` first). Run exactly one distributor per
installation. Exit codes:

| Code | Meaning |
|---|---|
| 0 | Stopped by SIGTERM or SIGINT. |
| 2 | An invalid config file, no `distributor` section, or a distributor file that is unusable (unreadable, a key file whose mode is not 0600 or 0400, a certificate and key that do not match, a CA file that is not PEM). |
| 3 | The database is unreachable within 10 s or fails during startup, the schema is behind, or the listen or health address cannot be bound. |
| 4 | The distributor core package is not installed: the command prints one line that names the install command and does nothing else. |

The example listens on every interface (`0.0.0.0:8471`), which nodes on other hosts need. Before
you do that, restrict the port as described under [Exposing the distributor](#exposing-the-distributor).

```json
"distributor": {
  "listen": {"address": "0.0.0.0:8471"},
  "tls_cert_file": "/etc/gateway-control/distributor.crt",
  "tls_key_file": "/etc/gateway-control/distributor.key",
  "client_ca_file": "/etc/gateway-control/node-ca.pem",
  "health_address": "127.0.0.1:8472"
}
```

- `listen.address` (default `127.0.0.1:8471`) is always TLS with a required client certificate
  from `client_ca_file`, the operator CA that issues node certificates. Only the distributor checks
  the section's files: `serve` and `migrate` ignore them, so a bad distributor file never stops the
  Admin API.
- `health_address` (default `127.0.0.1:8472`) serves plain HTTP `GET /health/live` and
  `GET /health/ready` (503 with `reasons[]` from `database_unavailable`, `listen_unavailable`).
- A node's identity is its certificate's single URI SAN `zaaf://node/<node-id>`. Its deployment
  set comes only from the node registry; the `deployment_set_id` a node sends is ignored.
- Refusals end the stream with a gRPC status and a code: `UNAUTHENTICATED identity_invalid`,
  `PERMISSION_DENIED node_not_registered`, `INVALID_ARGUMENT hello_required` or `hello_timeout`,
  `PERMISSION_DENIED node_id_mismatch`, and `RESOURCE_EXHAUSTED too_many_streams` (over 1000
  live streams, a superseded one counted until its handler has ended). A newer stream of the same
  node closes the older one with `ABORTED superseded`.
- A write to a node (snapshot or heartbeat) that does not complete within 30 s, because the node
  stopped reading, closes the stream with `UNAVAILABLE write_timeout`.
- On connect, a node gets its own desired revision (the newest one unless a canary rollout holds
  it on the baseline, see [Rollouts](#rollouts-c3)). A publish reaches every connected,
  compatible node within 2 s through `LISTEN`/`NOTIFY`, and within 7 s through the 5 s poll when
  notifications are lost. One snapshot per stream is unacknowledged at a time; while a node
  applies one, only the newest waiting revision is sent next. Nodes answer ACK or NACK within
  120 s, or the stream is closed with `DEADLINE_EXCEEDED apply_timeout`.
- A snapshot NACKed only with temporary codes (`RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`,
  `CREDENTIALS_PENDING`) is
  sent again on the same stream after 1 s, doubling to 60 s. The backoff starts over on an ACK, a
  newer revision or a new stream. Every other NACK (`RESTART_REQUIRED`, `GENERATION_STALE`,
  `GENERATION_CONFLICT`, `INTERNAL`, configuration errors, ...) is not resent on that stream: the
  node keeps its active revision until a newer snapshot arrives (a publish or a fence) or a new
  stream (a reconnect or a restart) sends the node's desired revision again.
- Compatibility: a snapshot lists `required_capabilities` derived from the document:
  - always `routing` and `managed`;
  - `https_listeners`, `upstream_tls`, `jwt`, `local_rate_limit` and `lua_plugins` (an entry
    that is not `kind: "python"`) when the document uses them;
  - `upstream_health` when a backend has a `health` block;
  - `client_ip` when a listener has a `client_ip` block, and `ip_access` or `cors` when a policy
    of that kind exists;
  - `route_filters` when a route has a `filters` list, even an empty one;
  - `managed_staleness` when the revision carries a `max_stale_seconds` limit (see
    [Set policy](#set-policy));
  - `python_plugins` when a plugin has `kind: "python"` or the document has a `plugin_servers`
    list (even an empty one). `gatewayd` lists it since C4b; a node that does not (an older one) is
    shown `incompatible` with such a document;
  - `response_cache` when the document has a `response_cache_store` object or a policy of kind
    `response_cache`. `gatewayd` lists it since E4a; an older node is shown `incompatible` with such a
    document instead of being sent one it would refuse at parse time.
  - `secret_bundle` when a listener that is HTTPS names its certificate or key by secret reference
    (`tls.certificate_ref`, `tls.private_key_ref`). Only a managed `gatewayd` lists it; a standalone
    one refuses such a document with `CAPABILITY_UNAVAILABLE`.
  - `jwt_identity` when a `jwt` policy sets `identity`, `allow_any_authenticated` or
    `forward_credential` (even with its default value), or when a `local_rate_limit` policy has the
    key `consumer`. A node without it would reject those fields or that key as unknown.
  - `authorization` when a policy has the kind `authorization`.
  - `jwt_profile` when a `jwt` policy sets `token_profile` or `required_claims` (a node that lists `jwt_identity` but not `jwt_profile` still rejects both fields).
  - `introspection` when a policy has the kind `introspection`. Only a managed `gatewayd` lists it; a standalone one refuses such a policy with `CAPABILITY_UNAVAILABLE`.

  The names are emitted in the order of `NAMES` in `distributor/capabilities.py`.

  A node whose Hello lacks one of them, or lacks the payload format, gets no snapshot and is shown
  `incompatible` with `missing_capabilities` in the nodes view. The node's own check stays the
  final authority.
- Logs are JSON lines on stderr. The main events are `distributor_listening{port}`,
  `stream_opened`, `stream_refused`, `stream_closed{code}`, `snapshot_sent`,
  `apply_result{status, error_codes}`, `apply_result_unexpected`, `outbox_processed` and
  `revision_digest_mismatch`. They never carry a payload, a certificate, a key, a DSN or a node's
  error message.
- Revocation: deleting a registration closes the node's stream within a second (within 60 s if
  notifications are lost), but there is no CRL or OCSP. Issue node certificates valid for at most
  30 days. A live stream is closed with `UNAUTHENTICATED certificate_expired` when its
  certificate's `notAfter` passes.

- gRPC limits: a keepalive PING every 20 s (also without data) that must be answered within
  10 s; a TLS handshake must complete within 5 s; a connection with no RPC for 30 s is closed; every
  connection is renewed after about 1 h (5 min grace for its stream); at most 1100 RPCs at once.
- Debugging refused handshakes: the distributor writes only JSON lines on stderr and silences
  gRPC's own C-core log (`GRPC_VERBOSITY=NONE`), so a TLS failure such as an untrusted node
  certificate leaves no line. Start it with `GRPC_VERBOSITY=INFO` (or `DEBUG`) in the environment to
  see gRPC's plain-text handshake errors on stderr, then remove it again.

### Exposing the distributor

Nothing in front of the TLS handshake limits connections: a peer that can reach the port, even
without a certificate, can hold idle TCP connections (each for up to the 5 s handshake timeout)
until the process runs out of file descriptors, and then no node can connect. Until E9 adds a cap
in front of TLS:

- Make `listen.address` reachable only from the node networks, with a firewall or security group
  (for example nftables `ip saddr 10.20.0.0/16 tcp dport 8471 accept` followed by a drop for port
  8471).
- Limit concurrent connections per source address, for example nftables
  `tcp dport 8471 ct state new meter dist { ip saddr ct count over 16 } reject`. A node uses one
  connection; allow a few for reconnects.
- Raise the file-descriptor limit of the unit that runs the distributor: `LimitNOFILE=65536` under
  `[Service]` (the systemd default of 1024 is exhausted by about 1000 idle connections).

The node side (bootstrap, identity rotation, NACK codes, reconnects) is described in
[Managed mode](../../docs/OPERATIONS.md#managed-mode-c2).

## Node registration

Only a global admin registers a node (`POST`); a set admin gets 403, even for its own set. Node
ids are one namespace across sets and the registration decides which set's config a node runs, so
a set admin could otherwise claim another team's node. Admins of the node's set read, describe and
delete it. Every change is audited (`node_identity.create`, `node_identity.update`,
`node_identity.delete`); the description never reaches the audit log.

| Method and path | Notes |
|---|---|
| `GET /api/v1/node-identities?set_id=&after=&limit=` | nodes of the sets where you are admin; `limit` ≤ 500 (default 100), `next_after` |
| `POST /api/v1/node-identities` | global admin; `{node_id, set_id, description?, canary?}` → 201; 409 `node_identity_exists` |
| `GET /api/v1/node-identities/{node_id}` | 404 `node_identity_not_found` |
| `PUT /api/v1/node-identities/{node_id}` | `{set_id, description, canary?}` (`canary` omitted: unchanged); another `set_id` is 409 `node_identity_set_immutable` |
| `DELETE /api/v1/node-identities/{node_id}` | 204; the node's live stream is closed, and it keeps serving its active config |

`canary` (default `false`) marks a canary node: it gets each publish first (see
[Rollouts](#rollouts-c3)). A change applies to the next rollout, never to an open one. Choose one
canary per failure domain. An invalid `node_id` is 422 `request_invalid`. To move a node to another set: `DELETE` it, `POST`
it with the new set, then restart the node, which otherwise refuses the new set's snapshots as
`SOURCE_CHANGED`.

## Fencing

`POST /api/v1/deployment-sets/{id}/fence` (admin, audited as `deployment_set.fence`) raises the
set's epoch to `max(current, highest epoch any node of the set reported) + 1` and resends each
node its desired revision with it. Use it after restoring a database backup that lost revisions: nodes refuse
re-used generations under the old epoch, and accept the restored history under the new one. It
answers 200 `{set_id, epoch, previous_epoch}`, or 503 `set_busy` with `Retry-After: 1` while a
publish holds the set.

Only a revision of the node's own set counts: a node moved from another set reports that set's
revision until it restarts, and it is ignored. A node can still report any epoch, so the fence is
bounded:

- 409 `reported_epoch_out_of_range` with `node_ids` when a node reports an epoch more than 1000
  above the current one. Investigate those nodes (a compromised node key is the likely cause),
  delete their registration, which drops what they reported, and fence again.
- 409 `epoch_exhausted` when the epoch would pass 2^63-1. Nothing changes.

The audit row's `reported_epochs` lists the nodes (at most 20) whose reported epoch was above the
current one, with their epochs.

## Rollouts (C3)

Every publish and every rollback creates exactly one rollout in its transaction; at most one per set
is open (`canary`, `blocked` or `halted`).

- **Cohort.** A publish takes the set's nodes with `canary: true`, plus the open rollout's cohort
  (a node that may already run a target stays in every later cohort), restricted to nodes registered
  in the set. The cohort is frozen. An empty cohort, `rollout.mode: "immediate"` (admin only) and a
  rollback give `immediate`: state `promoted` at once, every node gets it. So a set with no canary
  node rolls out at once.
- **Desired revision per node.** Promoted: the target. Open: the target for cohort nodes, the
  baseline (the newest promoted target) for the others. On a set's first publish with canaries the
  other nodes have no baseline and run nothing (no listener) until promotion.
- **Gate and soak.** The gate holds while every cohort node still registered in the set is
  connected (a heartbeat within 90 s) and runs the target at the current epoch. After it has held
  for the rollout's `soak_seconds` (the set policy's `canary_soak_seconds` when it was created), the
  distributor promotes it, at most 5 s late. A disconnect, a NACK, a fence or a distributor restart
  closes the gate; the next ACK of the target starts a full soak again.
- **Halt and block.** A permanent NACK from a cohort node, or a cohort node that lacks a required
  capability, halts the rollout (`halt_reason[]` of `{node_id, code, pointer}`, never a message;
  audited as `rollout.halt` by `system:distributor`). So does a cohort that has **no registered
  member left**: when every canary node of a rollout was deleted or replaced under a new node id
  (a new id is not in the frozen cohort), no canary ever ran the target, so the rollout is halted
  with `COHORT_LOST` (`node_id` null) instead of being promoted after the soak. Force-promote it
  with `POST …/promote` if that is what you want, or publish again. A set with no canary node is
  created `promoted` and is not affected. A NACK with `RESTART_REQUIRED` and only
  temporary codes blocks it until the node restarts and ACKs; temporary NACKs are resent (C2) and
  change nothing. A publisher halts with `POST …/halt`; an admin forces a promotion with
  `POST …/promote` from `canary`, `blocked` or `halted`. Nothing is reverted automatically.
- **Supersede.** A publish or rollback while a rollout is open marks it `superseded`; the other
  nodes never receive a superseded generation.

`GET …/rollouts?before=&limit=` lists the newest first (`limit` ≤ 200, default 50, `next_before`).
`GET …/rollouts/{id}` adds `target`, `baseline`, `gate_since`, `promote_after`, `halt_reason[]`,
`cohort[]` (per cohort node: `registered`, `connected`, `active`, `on_target`, `last_result`) and
`counts{on_target, on_baseline, other, none}`, with `ETag: "<version>"`. Promote and halt need that
ETag in `If-Match`; another state gives 409 `rollout_not_open` with `state`.

```sh
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'If-Match: "2"' \
  "$CP/api/v1/deployment-sets/$SET/rollouts/$ROLLOUT/promote"
```

The publish response (201) adds `kind`, `rollback_of`, `max_stale_seconds` and
`rollout{id, mode, state, cohort_size, soak_seconds}`.

## Rollback

`POST /api/v1/deployment-sets/{id}/rollback` `{generation}` (admin, `If-Match: "<current
generation>"`) republishes revision `generation`'s content as a new generation (`kind: "rollback"`,
`rollback_of`) to every node at once, superseding an open rollout. Generations stay gapless. The
content is validated with the running `gatewayd` first; failing content is 422 `revision_invalid`
with `errors[]` and an `invalid` audit row. Content equal to the current revision is 409
`no_changes`, unless the set policy's staleness limit differs from the current revision's (then the
rollback succeeds and records `rollback_of` as usual). The new revision takes the **current** policy's
staleness limit, not the old one's. With a limit set, a node that does not list `managed_staleness`
gets nothing from the rollback (it is shown `incompatible` and keeps what it runs): set the limit to
`null` first.

The draft is untouched unless `reset_draft: true` with the `draft_version` you reviewed (required
then, refused otherwise), which replaces the draft with that content (412 `version_conflict` when the
draft moved). The 201 response adds `rollout{id, mode, state}` and `draft_differs`.

## Secrets (E2a)

Secrets are write-only values (a certificate, a private key, a CA bundle) stored per deployment set,
encrypted in PostgreSQL, pinned by each revision that references them and sent to managed nodes in the
snapshot (see [Distributor (C2)](#distributor-c2) and the [runbook](../../docs/runbooks/managed.md#14a-secrets-and-key-rotation)).
A value is never returned, logged, put in an error, in an audit row or in the nodes view.

**Configuration.** The optional `secrets` object lists key-encryption key files by id and names the one
that wraps new data keys. Older ids stay listed while stored versions still use them (see key rotation
below). Without it every secret endpoint answers 503 `secrets_not_configured`, and the distributor holds a
revision that needs the bundle (`held_reason: "secret_provider_missing"`).

```json
{
  "secrets": {
    "keks": {"kek-2027-01": "/etc/gateway-control/keks/kek-2027-01"},
    "active": "kek-2027-01"
  }
}
```

A key file is 32 random bytes in a regular file (not a symbolic link, not a pipe), mode 0600 or 0400, owned
by the user the process runs as; any other file is refused at start with exit 2 and an error that names the
key id, never the path. The directory around the file is not checked.

**Endpoints** (all need `admin` on the set; 403 for a lower role):

| Endpoint | Success | Notes |
|---|---|---|
| `GET /deployment-sets/{id}/secrets` | 200 | `{"secrets": [...]}`: per secret `id`, `kind`, `created_by`, `created_at`, `versions_total` and the newest 20 versions |
| `POST /deployment-sets/{id}/secrets` `{id, kind, value, media_type?}` | 201 | `id` matches `^[a-z][a-z0-9-]{0,62}$`; `kind` is `tls_private_key`, `tls_certificate`, `ca_bundle` or `client_secret`; creates version 1 |
| `POST .../secrets/{secret_id}/versions` `{value, media_type?}` | 201 | adds the next version; the answer lists all versions |
| `POST .../secrets/{secret_id}/versions/{n}/retire` | 200 | new publishes stop pinning it; revisions that already pin it still send it; final |
| `POST .../secrets/{secret_id}/versions/{n}/revoke` | 200 | the distributor stops sending any revision that pins it; final |
| `DELETE .../secrets/{secret_id}` | 204 | only a secret no revision has pinned |

A version listing shows `version`, `media_type`, `sha256_prefix` (the first 8 hex digits of the value's SHA-256;
`null` for kind `client_secret`), `created_by`, `created_at`, `retired_at` and `revoked_at`. `value` is a JSON string
(PEM text), at most 1 MiB (1,048,576 bytes) as UTF-8. The form of the value is checked: a certificate holds
certificate blocks and nothing else, a private key is one unencrypted private-key block, a CA bundle holds
certificate blocks and nothing else (no key block, no text between or around them), and a client secret has at
least 16 bytes. A version in a path is ASCII digits without a leading zero.

**Problems.**

| Status | Code | When |
|---|---|---|
| 404 | `secret_not_found` | no such secret or version in this set (another set's secret is never reachable) |
| 409 | `secret_exists` | create with an id the set already has |
| 409 | `secret_in_use` | delete of a secret that a revision has pinned |
| 409 | `secret_limit` | the set holds 256 secrets, or the secret holds 100 versions (retired and revoked count) |
| 409 | `secret_revoked` | a forced promote of a rollout whose target revision pins a revoked version; `errors[]` has `SECRET_REVOKED` at `/secrets/<id>` |
| 422 | `secret_invalid` | the value does not have the form its kind needs |
| 422 | `secret_too_large` | the value is over 1,048,576 bytes |
| 422 | `secret_unavailable` | publish or rollback: a referenced secret has no usable version; `errors[]` has one entry per reference, `SECRET_REVOKED` or `SECRET_MISSING`, at the reference's pointer (a rollback names `/secrets/<id>`) |
| 422 | `secret_kind_mismatch` | publish: a reference names a secret of another kind (`certificate_ref` needs a `tls_certificate`, `private_key_ref` a `tls_private_key`); `errors[]` has `SECRET_KIND_MISMATCH` at the reference's pointer |
| 422 | `secrets_too_large` | publish: the referenced secrets exceed what one snapshot carries (64 secrets, 3 MiB in total) |
| 503 | `secrets_not_configured` | no `secrets` section |
| 503 | `secret_busy` | publish: a change to a referenced secret was still running; `Retry-After: 1` |

**Publishing.** A publish whose draft names a secret in a listener's `tls.certificate_ref` or
`tls.private_key_ref` pins, per secret, the highest version that is neither retired nor revoked, and the
distributor requires the `secret_bundle` capability of the node for that revision. A change of pinned
versions with the same document is a new revision. A rollback pins the versions of the revision it
republishes and is refused when one is revoked.

**Audit.** The actions are `secret.create`, `secret.version`, `secret.retire`, `secret.revoke`, `secret.delete`
and, written by a publish or rollback once per pinned version, `secret.pin`. `secret.list` is written only for
a refused (403) list, following the rule that refused requests are audited. Details hold secret ids, versions
and kinds, never a value.

**The nodes view** has a `held_reason` per node: `null`, or why the distributor sends the node nothing new
because of secrets: `secret_revoked`, `secret_provider_missing`, `secret_unavailable` or `tls_version` (the
stream is not TLS 1.3). The node keeps what it runs. Revisions without secrets are still sent.

**Key rotation.** `gateway-control rewrap-secrets --config FILE [--dry-run]` wraps the data key of every stored
secret version and of every verifier key of a key set again under `secrets.active`, one statement per row,
without reading a value; the counts it prints include both. Exit 0: nothing
failed; 1: some version names a key that is not configured (the command prints the key ids); 2: no `secrets`
section or an unusable key file; 3: the database is unavailable. After it changed rows it prints a reminder to
restart `gateway-control serve` and `gateway-control distributor` once the old key is out of the config. The
procedure is in the runbook.

## API keys (E2b2)

A key set belongs to one deployment set (`/api/v1/deployment-sets/{id}/key-sets`). It holds consumers (who may call: tenant, scopes, roles), credentials (the keys, each with an expiry) and the verifier keys that make the stored digests. A key set starts at generation 1, and every later change (a consumer, a key, a revocation, a verifier key) raises the generation by one in the same transaction that writes the audit row and wakes the distributor. Key sets, consumers and key ids are never reused, even after a delete.

| Endpoint | Role | Notes |
|---|---|---|
| `POST /key-sets`, `DELETE /key-sets/{k}` | admin | 409 `key_set_in_use` while the newest revision, or the baseline of an open rollout, declares the set |
| `GET /key-sets`, `GET /key-sets/{k}` | viewer | |
| `POST /key-sets/{k}/consumers`, `PUT`, `DELETE .../consumers/{c}` | publisher | `PUT` needs `If-Match` (428 without it, 412 when stale); a consumer with active keys cannot be deleted |
| `POST /key-sets/{k}/credentials` | publisher | body `{"consumer","expires_at"}`; the key is in the 201 answer only |
| `POST .../credentials/{id}/rotate` | publisher | a new key for the same consumer; the old one stays valid for `overlap_seconds` (default 86,400, at most 2,592,000) |
| `POST .../credentials/{id}/revoke` | publisher | final and idempotent |
| `POST /key-sets/{k}/verifier-keys/rotate`, `.../verifier-keys/{n}/retire` | admin | retiring a version that an unexpired key still verifies under answers 409 `verifier_key_in_use`; `?force=true` (for a leaked verifier key) revokes those keys and retires the version in one change; the last unretired version answers 409 `verifier_key_last` (rotate first) |
| `GET /credential-status` | viewer | per key set and node: the generation the node acknowledged and its lag |

Publishing a document that names a key set that does not exist is refused with 422 `credential_set_unknown` (error code `UNKNOWN_REFERENCE`, pointer `/spec/credential_sets/{i}`); so is a rollback to such a revision. `gateway-control rewrap-secrets` also wraps the verifier keys under the active key-encryption key, and its counts include them. The audit trail names ids and generations (`key_set.create`, `consumer.create`, `credential.create`, `credential.rotate`, `credential.revoke`, `verifier_key.rotate`, ...), never a key.

A node keeps a key set only while its desired or the newest published revision declares it. Once neither of them declares a key set, the distributor stops sending it (no more changes and no more confirmations), and the node's copy is dropped; the drop is bounded by the `max_stale_seconds` of the key set, so it fails closed. Publish the revision that stops using a key set only after the routes no longer need it.

**Upgrading (migration 0005).** Apply it (`gateway-control migrate`) and restart every API instance and the distributor, as for 0004; there is no down-migration, so take a backup first. Creating a key needs the `secrets` section (verifier keys are encrypted under its key). Upgrade the control plane before the nodes: a node without the `credential_sets` capability is shown `incompatible` for a document that uses key sets.

**Migration 0006.** It drops the `credential_outbox` table that 0005 created: nothing read it, since a key set change reaches nodes through `key_sets.generation`, the changelog and `NOTIFY gateway_control_credentials`. Apply it the same way; no other table changes.

## Client certificate key sets (E2d)

A key set of kind `client_cert` (`POST /key-sets` with `"kind":"client_cert"`; the kind never changes, it takes no verifier key and needs no `secrets` section) holds consumers, registered certificate matches and revocations. It uses the same generation, change log, audit trail and credential channel as an API key set. A client certificate has no secret half, so nothing is shown once.

| Endpoint | Role | Notes |
|---|---|---|
| `GET /key-sets/{k}/cert-credentials` | viewer | the registered matches with their state |
| `POST /key-sets/{k}/cert-credentials` | publisher | body `{"consumer","match_kind","match_value","expires_at"}`, `match_kind` `san_uri`, `san_dns` or `spki_sha256`; the value follows the node's grammar (422 `request_invalid` at `/match_value`); `expires_at` at most the key set's `max_lifetime_days` ahead; 409 `credential_limit` (10 active per consumer) and `credential_set_full` |
| `POST /key-sets/{k}/cert-credentials/{id}/revoke` | publisher | removes the match (the certificate is then `unmapped`); final, idempotent, never refused for size |
| `GET /key-sets/{k}/cert-revocations` | viewer | the certificate and key hashes that are refused |
| `POST /key-sets/{k}/cert-revocations` | publisher | body `{"kind","value","until"}`, `kind` `cert_sha256` or `spki_sha256`, `value` 64 lower-case hex; `until` from one minute to 1,830 days ahead (not bounded by `max_lifetime_days`); idempotent; a later `until` extends; counts toward the 10,000 per key set; 409 `credential_set_full` |

Every endpoint of the other kind answers 409 `key_set_kind_mismatch` in both directions (the API key endpoints on a client-certificate set, including the credential list, and these on an API key set). A set that would pass 1.8 MiB serialized is refused with 409 `credential_set_full`; the size is estimated from the real lengths of the match values (a URI of 512 characters counts 576 bytes). The audit actions are `cert_credential.create`, `cert_credential.revoke` and `cert_revocation.create`; a row holds the entry id, the consumer, the match kind or revocation kind, the expiry and, for a hash, its first 16 characters; a URI, a DNS name and a whole hash are never written. A node that does not list `client_cert_sets` is never sent the set: the distributor leaves it out of that node's lane and a revision that needs it is `incompatible` for the node.

**Migration 0007.** It adds the tables `cert_credentials` and `cert_revocations`. On tables that exist it changes `key_sets` (the kind `client_cert` is accepted, the kind can no longer change), refuses rows of a client-certificate set in `credentials` and `verifier_keys`, and widens the operation list and the `ref` bound (128 characters) of `credential_changes`. Apply it with `gateway-control migrate` and restart every API instance and the distributor, as for 0005; there is no down-migration, so take a backup first. Upgrade the control plane first, then the nodes, before publishing a document that declares a client-certificate set.

## Set policy

`GET /api/v1/deployment-sets/{id}/policy` (viewer) returns `{set_id, canary_soak_seconds,
max_stale_seconds, version, updated_by, updated_at}` with `ETag: "<version>"`. `PUT` (admin of the
set, `If-Match`) takes both fields, audited as `deployment_set.policy_update`:

- `canary_soak_seconds`: 0 to 86400, default 300.
- `max_stale_seconds`: `null` (default, no limit) or 1800 to 31536000. The limit is copied onto each
  new revision and sent with its snapshots (`Snapshot.max_stale_seconds`, with the
  `managed_staleness` capability required); a node that has heard nothing from the control plane for
  that long refuses new requests with 503 `config_stale` (see [the managed runbook](../../docs/runbooks/managed.md)).

A change applies from the next publish or rollback. The limit is stored on each revision outside its
content hash, so a publish or rollback succeeds when only the limit changed: after `PUT policy` with
a new, set or cleared (`null`) limit, publishing the unchanged draft (or rolling back to the current
content) makes a new generation with the new limit. It is 409 `no_changes` only when the content and
the limit both equal the newest revision's. The new generation is an ordinary one: it gets a rollout
(canary or immediate), an outbox row, and the draft is untouched. To drop a limit that a cohort node
cannot honour (the rollout halted `CAPABILITY_MISSING`), `PUT` the policy with `null` and publish
again.

**Nodes without `managed_staleness`.** `gatewayd` lists `managed_staleness` since C3b (18 capability
names). A node that does not (a C2 or older `gatewayd`) is shown `incompatible` with
`missing_capabilities: ["managed_staleness"]` for a revision with a limit and receives nothing; it keeps
serving its active config. An `incompatible` cohort node halts the rollout (`CAPABILITY_MISSING`): set
the limit to `null` and publish again, or upgrade the node.

## Upgrading from C2

Apply migration 0003 and then restart **every** API instance (`serve`) and the distributor before
anyone publishes or relies on rollouts (`gateway-control migrate`, then restart; `serve` and the
distributor refuse to start on a schema that is not at the latest migration, but a process that is
already running keeps running). **Take a backup before `migrate`:** there is no down-migration, and
a C2 binary refuses a database at schema 0003 (`migration_unknown`), so going back to C2 means
restoring the backup. The migration gives each set one rollout row, for its newest pre-C3 revision
only (promoted, created by `system:migration`); older revisions have none, so `/rollouts` lists only
that one for a set published before C3. An API instance still running the C2 code
writes a revision without a rollout row: its outbox row is never delivered and the distributor
re-fans it on every pass. Do not run old and new API instances side by side.

## Upgrading from C3 (migration 0004)

Apply migration 0004 (`gateway-control migrate`) and then restart **every** API instance (`serve`) and the
distributor; they refuse to start on a schema that is not at the latest migration, but a process that is
already running keeps running. **Take a backup before `migrate`:** there is no down-migration, and a C3 binary
refuses a database at schema 0004 (`migration_unknown`), so going back to C3 means restoring the backup. The
migration adds the tables for secrets, their versions and the versions each revision pins, and the
`held_reason` column of the node status; revisions published before it pin nothing. Secrets are used only
after the `secrets` section is added to the configuration (see Secrets above): without it the secret endpoints
answer 503. Upgrade the control plane, and any TLS terminator in front of the distributor, before the nodes: a
node of this release connects with TLS 1.3 as its minimum.

## The nodes view

`GET /api/v1/deployment-sets/{id}/nodes?after=&limit=` (viewer) returns:

- `desired`: `set_id`, `epoch`, `generation` and `content_sha256` of the current revision (the
  newest rollout's target);
- `rollout`: `id`, `state`, `mode`, `target_generation` and `baseline_generation` of the newest
  rollout, or `null`;
- `summary`: `registered`, `connected`, `converged`, `nacked`, `cohort` (registered members of the
  open rollout's cohort) and `generations[]` (`{epoch, generation, nodes}` by active revision,
  newest first, `null` for nodes running none);
- per node: `connected` (a heartbeat within 90 s), `runtime_version`, `capabilities`,
  `compatibility` and `missing_capabilities`, `certificate{serial, not_after}`, `active`, `canary`,
  `cohort`, its own `desired` (or `null`), `converged` (`active` equals that `desired`),
  `stale_after` (for a disconnected node whose active revision has a limit: when it should stop
  serving, an estimate; else `null`), `held_reason` (`null`, or `secret_revoked`,
  `secret_provider_missing`, `secret_unavailable` or `tls_version`; see [Secrets (E2a)](#secrets-e2a))
  and `last_result{status, epoch, generation, at, errors[]}`.

During a canary a node on the baseline is converged; `converged == registered` only after promotion.
A `RESTART_REQUIRED` error means the node must be restarted to apply a listener change.

The end-to-end tests use fake canary nodes only. A real `gatewayd` as canary (its real
missing-`ca_file` NACK, `RESTART_REQUIRED`, a SIGHUP reload) is not covered end to end; a real node runs
the default role (readiness and promotion are, in `test_rollout.py`).

## Development and tests

Tests need PostgreSQL 17 and a release `gatewayd`. One test is skipped where it cannot run: the check that a Linux process clears its dumpable flag skips on other systems (macOS).

```sh
cargo build --release --locked -p gatewayd            # from the repository root
brew install postgresql@17                             # macOS; Linux: the distribution's postgresql-17
export PG_BIN="$(brew --prefix postgresql@17)/bin"     # Debian/Ubuntu: PG_BIN=/usr/lib/postgresql/17/bin
cd python/control-plane && .venv/bin/python -m pytest -q
```

The test session starts a throwaway cluster with `initdb` and `pg_ctl` on a private Unix socket
(no TCP port) and clones a migrated template database per test. To use an existing server instead,
set `GATEWAY_CONTROL_TEST_DSN` (a superuser DSN; CI does this). `ZAAF_GATEWAYD` overrides the path
of `target/release/gatewayd`.

Generated gRPC code lives in `python/distributor-core/src/gateway_distributor/proto/`, the only
copy in the repository, and is checked in; after a change to `contracts/proto`, run
`../distributor-core/scripts/gen_proto.sh .venv/bin/python` (CI fails when it drifts). The core's own
tests run with `cd ../distributor-core && ../control-plane/.venv/bin/python -m pytest -q`. The managed-mode
end-to-end tests run a real `gatewayd --managed`, `gateway-control serve` and `distributor`:

```sh
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r ../../tests/integration/requirements.lock
cd ../.. && GATEWAYD_BIN=$PWD/target/release/gatewayd \
  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
    tests/integration/test_rollout.py tests/integration/test_cp_outage.py tests/integration/test_secret_bootstrap.py \
    tests/integration/test_secret_bundle.py tests/integration/test_python_plugin_managed.py
```

`tests/integration/test_cp_outage_30min.py` runs a 30-minute outage on a schedule (`nightly.yml`); run it
alone when you need it, with `ZAAF_RUN_30MIN=1` (without it the file is skipped).
