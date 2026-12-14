# ZAAF Gracia control plane (C1)

`gateway-control` is the managed-mode admin service: authenticated, role-checked draft, validate
and publish of native gateway configuration per **deployment set**, an immutable revision store with
an audit log, and a transactional outbox that the distributor (C2) will consume. C1 sends nothing to
any node and never changes a gateway.

- Storage: PostgreSQL 17. Validation: the real `gatewayd check`, run as a bounded subprocess.
- Admin authentication: Bearer tokens from any standard OIDC identity provider (RS256 or ES256).
  The control plane verifies tokens; it is not an OAuth server and sets no cookies.

## Install

Python 3.12 or newer. Every dependency is pinned with hashes in `requirements.lock`.

```sh
cd python/control-plane
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
```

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
| `POST /deployment-sets/{id}/publish` `{draft_version}` | publisher (`If-Match: "<current generation>"`, `"0"` first) |
| `GET /deployment-sets/{id}/revisions[/{generation}]` | viewer |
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
results. Publishing content equal to the current revision is refused (`no_changes`). Generations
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
| 404 | `not_found`, `deployment_set_not_found`, `revision_not_found`, `role_assignment_not_found` |
| 405 | `method_not_allowed` (`OPTIONS` too: there is no CORS) |
| 409 | `deployment_set_exists`, `draft_empty`, `not_validated`, `no_changes` |
| 412 | `version_conflict` (draft), `generation_conflict` (publish) |
| 413 | `payload_too_large`, `document_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `request_invalid` |
| 428 | `precondition_required` |
| 500 | `internal` (details only in the log) |
| 502 | `gatewayd_failed`, `gatewayd_output_too_large` |
| 503 | `database_unavailable`, `database_timeout`, `set_busy`, `validator_busy`, `idp_unavailable` |
| 504 | `gatewayd_timeout` |

The four 503 codes you will retry:

- `set_busy`: **only** another publish held the deployment set longer than the 5 s lock timeout.
  `Retry-After: 1`.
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

Every create, draft update, validation, publish and role-assignment change writes an audit row in the
same transaction as the change, and a refused or failed attempt is audited separately when the caller
was authenticated (results `ok`, `invalid`, `denied`, `conflict`, `error`). Reads, 400, 404, 413, 415,
422 and 401 are not audited. Rows hold an allow-listed set of detail fields and never a document, a
token or a DSN; the table rejects `UPDATE` and `DELETE`.

Each publish also inserts one `outbox` row and sends `NOTIFY gateway_control_outbox` with the set
id in the same transaction. `gateway_control.store.outbox` offers `claim` (`FOR UPDATE SKIP LOCKED`)
and `mark_delivered` for the C2 distributor; delivery is at least once and the notification is only
a wake-up. C1 never deletes an outbox row and sends nothing to a node.

## Out of scope for C1

- Distribution to nodes (C2), rollout and rollback (C3), the Python plugin (C4), the managed console
  UI, and packaging or deploying the control plane.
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

## Development and tests

Tests need PostgreSQL 17 and a release `gatewayd`; none are skipped.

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
