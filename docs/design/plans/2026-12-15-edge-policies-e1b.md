# E1b: route filters and version routing — Implementation Plan

**Goal:** A route may carry up to four `filters`: `url_rewrite` (the path sent upstream by prefix or full path, and the upstream host), `request_header_modifier`, `response_header_modifier` and `request_query_modifier`. Together with ordinary route matching they give version routing by path or by header. The matched route's policies always run on the original request; credential, framing and forwarding headers cannot be edited; the access log, `gatewayd explain`, the web console and the control plane's capability check know about the filters. This is E1b of spec `docs/design/specs/2026-12-15-edge-policies-e1-design.md` (§5, §6, §7 steps 8, 10, 11 and 12, §8.3, §9.2, §10.2, §10.3, §11, §12, §14).

**Architecture:**
- **Config.** `gateway-config` gains the `Route.filters` model (a hand-written, nested-pointer deserialiser like `Policy`), the structure checks and `compile_filters`, a pure `filters.rs` (`CompiledFilters::effective`, `Operations::apply_to_query`, `Operations::apply_to_headers`), `path.rs` (`has_dot_segment`, moved from the runtime so the check-time and run-time rules are one function), the protected response-header list next to the request list, and `select_route_match`. `contracts/config/test-vectors/url-rewrite-v1.json` is one table run by Rust and by the console's preview.
- **Runtime.** `rewrite.rs` computes the effective request once at step 8 (after the body-size check, before JWT and rate limits) and applies it in `upstream_request_filter` after `sanitize_forwarding_headers` and before the Lua mutations; `apply_response` runs in `upstream_response_filter` on the final upstream head. The downstream request is never changed, so logging, stream detection and the stale-connection retry see the original. Plugins see the effective path and the modified headers.
- **Observability.** `gateway-telemetry` gains `original_path`, `effective_path`, `effective_host` (schema stays 1). No metric is added.
- **Surfaces.** `gatewayd` lists `route_filters` and `explain` reports a `rewrite` block; the control plane requires `route_filters` from a node whose document has a `filters` list; the web console gets step 5 "Filters" in the route editor, a Filters fact in the inspector and the rewrite block in Explain; the local console needs no logic change.

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1 (OpenSSL), `http` header maps, serde. Python 3 pytest E2E with `httpx` (venv `/tmp/scratch/venv-e2e`). Web console: React 19, Vite, Vitest, Playwright with axe, Ajv 8.20, `json-schema-to-typescript` through `pnpm gen:types`. Local console: FastAPI `zaaf-console`. Control plane: Python and PostgreSQL 17.

**Base:** `main` at `2b80e4f` (it contains C2 and E1a), branch `feat/edge-e1b` (worktree `.worktrees/feat-edge-e1b`). Spec: `docs/design/specs/2026-12-15-edge-policies-e1-design.md`.

## Global Constraints

- **Toolchain:** Rust `1.99.1`, `pingora = "=0.9.1"` (OpenSSL), `Cargo.lock` committed, every command uses `--locked`. No new package enters `Cargo.lock` (no new `http` dependency: `gateway-runtime` builds the new URI with `TryFrom` on `http::uri::Parts`, which `pingora::http` re-exports no type for).
- **macOS build environment** (every `cargo` command): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake`. Use `-j 4` on a shared machine, and run a timing-sensitive test alone before calling it a failure.
- **Scope:** E1b = route `filters`, version routing by composing matches with a rewrite, `route_filters`, the console step 5, explain, the access-log fields, the local-console tests and the docs. Body transforms (E12), PROXY protocol and outbound `Forwarded` (R1), redirects and security-header middleware (FR-71), upstream credential injection (E2) are out.
- **Contract:** `gateway.example.org/v1alpha1` unchanged; `filters` is optional on `$defs/route`, `additionalProperties: false`, and `filters: []` is accepted but never written by the console. An older `gatewayd` refuses `filters` with `UNKNOWN_FIELD` at `/spec/routes/{r}/filters`; nothing is silently ignored.
- **Order (spec §7):** route match → body-size check → filters computed (step 8) → JWT and rate limits → Lua → upstream request (forwarding headers, request header modifier, URL and host rewrite, Lua mutations, `x-request-id`) → upstream response head (response header modifier) → CORS response headers. There is no second routing after a rewrite.
- **Protected names:** the request list is E1a's `protected.rs` (16 names plus every `x-forwarded-*`, the credentials `authorization`, `proxy-authorization` and `cookie` included); the response list is `content-length`, `transfer-encoding`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `upgrade`, `x-request-id` plus every `access-control-*`. The schema carries both lists as `not.enum`; the console reads them from the schema.
- **Capabilities:** `/v1/status` gains `route_filters` (17 names on `main` with C2's `managed` and E1a's three); `unavailable_capabilities` stays empty. The distributor requires `route_filters` when a route has a `filters` list, even an empty one.
- **Access log (schema 1):** `original_path` and `effective_path` only on a route with `url_rewrite`, `effective_host` only when it sets a hostname; `path` stays the original path; no query, header value or body is ever logged.
- **Hot reload:** `filters` are hot; `restart_required` does not change; no carry-over, no `state_reset`.
- **Test hygiene:** E2E upstreams bind port 0 and `metrics_address` is `127.0.0.1:0`; poll instead of fixed sleeps. `tests/integration/test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass **unchanged** (this plan edits none of them).
- Each commit adds only the files its task names; never `git add -A`. Do not push.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/`.

### Spec rules this plan implements (copied verbatim from the spec)

#### 5. Configuration: route `filters` (E1b)

##### 5.1 Shape

```json
"filters": [
  { "type": "url_rewrite", "hostname": "orders.internal", "path": { "type": "replace_prefix_match", "value": "/orders" } },
  { "type": "request_header_modifier", "set": [{ "name": "x-api-version", "value": "1" }], "add": [], "remove": ["x-debug"] },
  { "type": "response_header_modifier", "set": [{ "name": "cache-control", "value": "private" }], "remove": ["server"] },
  { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] }
]
```

Optional `filters` on `$defs/route`, internally tagged by `type` (the `{type, value}` shape of `PathMatch` and `RouteAction`), deserialised by a hand-written dispatcher that keeps nested error pointers (the `Policy` pattern with `error::nested`). Serialised only when non-empty (`skip_serializing_if = "Vec::is_empty"`); the console never writes `filters: []` (§8.3).

| Filter field | Bounds | Meaning |
|---|---|---|
| `url_rewrite.hostname` | optional; the route-hostname rules (`normalise_route_hostname`), no port | Host sent upstream (`Host` for HTTP/1.1, `:authority` for HTTP/2). Never changes backend selection, SNI or the verified name. |
| `url_rewrite.path.type` | `replace_prefix_match` \| `replace_full_path` | §5.3. |
| `url_rewrite.path.value` | 1–1024 chars | Starts with `/`; visible ASCII except `?`, `#`, `\`; `%` followed by two hex digits; no dot segment (literal, `%2e` or `;` forms, the `has_dot_segment` rules). |
| `url_rewrite` | `hostname`, `path` or both required | — |
| `*_modifier.set` / `.add` | arrays of `{name, value}` | `set` replaces every value of the name (or adds it); `add` appends one value. |
| `*_modifier.remove` | array of names | Removes every value of the name. |
| Operations per modifier | `set` + `add` + `remove` 1–16 | Owner bound. |
| Header `name` | lowercase token, 1–128 bytes, not protected (§5.4) | — |
| Header `value` | 0–4096 bytes; visible ASCII, SP, HTAB; no leading or trailing SP/HTAB | Rejects CR, LF, NUL, other controls, DEL, non-ASCII (the Lua `is_value_byte` rule). |
| Bytes per modifier | names + values ≤ 16 KiB | Matches Lua's `MAX_MUTATION_BYTES`. |
| Query `name` / `value` | 1–128 / 0–1024 chars, raw percent-encoded | The `query_params` match rules: name without `&`, `=`, `#`, whitespace or controls; value without `&`, `#`, whitespace or controls. |
| Filters per route | 0–4, each `type` at most once | — |

##### 5.2 Validation

| Case | Code | Pointer (below `/spec/routes/{r}/filters/{k}`) | Message |
|---|---|---|---|
| Unknown `type`, unknown key, wrong JSON type | `INVALID_VALUE` / `UNKNOWN_FIELD` | `/type` or the key | existing parser messages |
| Lengths, counts, patterns, protected name, empty modifier, `url_rewrite` without `hostname` or `path` | `SCHEMA_VIOLATION` | the field | `must contain at most 16 operations`; `must be a lowercase HTTP header name`; `is managed by the gateway and cannot be modified`; `must set at least one operation`; `must set hostname, path or both` |
| A `type` repeated on the route | `INVALID_VALUE` | the repeat (`/filters/{k}`) | `each filter type may appear once per route` |
| One name in two operations of a modifier | `INVALID_VALUE` | the second occurrence | `a name may appear in only one operation of a modifier` |
| Header value bytes, whitespace edges | `INVALID_VALUE` | `/set/{j}/value` or `/add/{j}/value` | `header value must be visible ASCII, space or tab, without leading or trailing whitespace` |
| Path `value` rules, `hostname` rules | `INVALID_VALUE` | `/path/value`, `/hostname` | `must start with / and contain no ?, #, backslash, invalid percent-encoding or dot segment` / existing hostname message |
| `replace_prefix_match` on a route with any `Exact` match | `INVALID_VALUE` | `/path/type` | `replace_prefix_match needs every match of the route to be a PathPrefix match` |
| Modifier over 16 KiB | `INVALID_VALUE` | the modifier | `header changes are too large in total` |

Because a name may appear in only one operation, the order of `set`, `add` and `remove` inside a modifier cannot change the result: each modifier is deterministic by construction.

##### 5.3 Path rewrite semantics

The path is the raw on-the-wire path, never percent-decoded, before or after the rewrite. `select_route` gains a sibling `select_route_match(config, request) -> Option<(&CompiledRoute, usize)>` returning the index of the match that selected the request; `select_route` stays for callers that need only the route (the CORS preflight selection), and `explain` uses `select_route_match` because it prints the rewrite.

- `replace_full_path`: the effective path is `value`.
- `replace_prefix_match`: `prefix` is the selecting match's compiled prefix (all trailing `/` removed, `/` for the root). `rest` is the path after `prefix` (empty or starting with `/`); for the root prefix, `rest` is the whole path unless it is `/`, then empty. `head` is `value` with all trailing `/` removed (decision 10). Effective path = `head + rest`, or `/` if that is empty.
- The query is unchanged by `url_rewrite`; `request_query_modifier` edits it (§5.5).
- The effective path has no dot segment: `value` has none (check time) and `rest` comes from a path that passed `has_dot_segment` and starts at a segment boundary. A unit test asserts it over the rewrite vectors.

| Prefix | `value` | Request path | Effective path |
|---|---|---|---|
| `/v1` | `/` | `/v1/orders/7` | `/orders/7` |
| `/v1` | `/` | `/v1` | `/` |
| `/v1/` (compiled `/v1`) | `/api/v1/` | `/v1/orders` | `/api/v1/orders` |
| `/` | `/api` | `/orders` | `/api/orders` |
| `/` | `/api` | `/` | `/api` |
| `/v1` | `/orders` | `/v1/a%2Fb%3F` | `/orders/a%2Fb%3F` (bytes kept) |
| (any) `replace_full_path` `/health` | — | `/v1/x?y=1` | `/health?y=1` |

The vectors live in `contracts/config/test-vectors/url-rewrite-v1.json` and are run by both the Rust unit tests and the console's preview tests (§10.2), so the two implementations cannot drift.

##### 5.4 Protected headers *(spec, includes the owner's list)*

Request modifier cannot name: `host`, `content-length`, `transfer-encoding`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `upgrade`, `expect`, `forwarded`, `x-real-ip`, `x-request-id`, any `x-forwarded-*`, **`authorization`, `proxy-authorization`, `cookie`**. This is exactly the set `gateway_lua::output::is_protected` refuses today (its 16 names plus every `x-forwarded-*`); the list moves to `gateway-config` (`protected.rs`) and `gateway-lua` re-exports it, so plugins and filters share one list. Justification for the credential headers: the JWT step runs after filters (§7) and reads `authorization`; a filter that removed it would turn a route into "always 401", and one that set it would put a static credential in a config that is not a secret store (configs are logged in diffs, audited and shown in the console) and could satisfy the route's own JWT check. Upstream credential injection belongs to E2's secret provider. `host` changes only through `url_rewrite.hostname`.

Response modifier cannot name: `content-length`, `transfer-encoding`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `upgrade`, `x-request-id`, any `access-control-*` (owned by `cors`). `vary`, `set-cookie`, `cache-control` and `server` may be modified.

The schema expresses both lists: request names are the header-name pattern with a `(?!x-forwarded-)` lookahead plus `not: {enum: [the 16 names above]}`; response names the same with `(?!access-control-)` and `not: {enum: [the 9 names above]}`. `structure.rs` hand-codes the same rules, so Ajv, Rust and the console agree; names are lowercase, so no case folding is needed.

##### 5.5 Header and query semantics

- **Request headers**: applied to the upstream request only, after `sanitize_forwarding_headers`, before Lua mutations. `remove` deletes every line of the name; `set` deletes every line then adds one; `add` appends one line, keeping existing ones.
- **Response headers**: applied in `upstream_response_filter` to the final upstream head (status 101 or ≥ 200), never to interim 1xx heads, gateway-generated responses or trailers. The body is never touched or buffered: streaming (SSE, chunked, gRPC) is unchanged.
- **Query**: the raw query is split on `&` into pairs (`name` before the first `=`, a pair without `=` has name = whole pair); names compare byte-for-byte in their encoded form (`a%62` is not `ab`). `remove` drops every pair of the name; `set` replaces the first pair of the name by `name=value` and drops the others, or appends `name=value`; `add` appends `name=value`. Empty pairs (`&&`) are kept as received. An empty result drops the `?`. Duplicate incoming parameters are therefore handled deterministically: `set` collapses them to one, `remove` removes all.

##### 5.6 Application

Filters are computed once in `request_filter` into `RequestCtx.rewrite: Option<EffectiveRequest { path_and_query, host, request_header_ops }>` and applied in `upstream_request_filter` to the request Pingora sends upstream; the downstream `session.req_header()` is never mutated, so logging, `is_stream_request` and the ADR-019 retry (which rebuilds the upstream request per try) all see the original. A filter cannot fail at runtime: every value was validated at check time and the effective path is valid by construction.

#### 6. Version routing (E1b)

Version routing is route matching plus a rewrite; there is no version primitive. Route precedence is the existing compiled order: `Exact` before `PathPrefix`, then the longer path, then more header and query predicates, then configuration order.

**A. Version in the path.** Upstreams expose unversioned paths.

```json
{ "id": "orders-v1", "listener_id": "public", "hostnames": ["api.example.com"],
  "matches": [{ "path": { "type": "PathPrefix", "value": "/v1/orders" }, "methods": ["GET", "POST"] }],
  "action": { "type": "forward", "backend_refs": [{ "backend_id": "orders-v1", "weight": 1 }] },
  "policy_ids": ["orders-jwt"], "plugin_ids": [],
  "filters": [{ "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/orders" } }] },
{ "id": "orders-v2", "listener_id": "public", "hostnames": ["api.example.com"],
  "matches": [{ "path": { "type": "PathPrefix", "value": "/v2/orders" }, "methods": ["GET", "POST"] }],
  "action": { "type": "forward", "backend_refs": [{ "backend_id": "orders-v2", "weight": 1 }] },
  "policy_ids": ["orders-jwt"], "plugin_ids": [],
  "filters": [{ "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/orders" } }] }
```

**B. Version in a header, path default.** `orders-v2-header` matches `PathPrefix /orders` with header `api-version: 2`; `orders-default` matches `PathPrefix /orders` alone. The header route wins on equal path length because it has one more predicate. In this example it also strips the selector before forwarding with `{"type":"request_header_modifier","remove":["api-version"]}`; neither route rewrites the path.

| Request | Route | Upstream receives |
|---|---|---|
| `GET /v1/orders/7` | `orders-v1` | backend `orders-v1`, `GET /orders/7` |
| `GET /v2/orders/7?x=1` | `orders-v2` | backend `orders-v2`, `GET /orders/7?x=1` |
| `GET /orders/7` + `api-version: 2` | `orders-v2-header` | backend `orders-v2`, `GET /orders/7`, no `api-version` |
| `GET /orders/7` | `orders-default` | backend `orders-v1`, `GET /orders/7` |
| `GET /orders/7` + `api-version: 3` | `orders-default` | backend `orders-v1` (no route asks for 3) |
| `GET /orders/7` + `api-version: 1` and `api-version: 2` | `orders-v2-header` | the existing match rule: any value equal matches; deterministic and tested |
| `GET /v1%2Forders/7` | none of these routes (404 `no_route` when no other route matches) | raw paths are never decoded |

Authorization follows the route that matched: each version route binds its own policies, and since there is no re-routing after the rewrite, the policies that ran are exactly those of the route whose backend receives the effective path. The access log shows both paths (§9.2). The plan's "ambiguous auth/rewrite configuration is refused" is met by: one `url_rewrite` per route, `replace_prefix_match` only with PathPrefix matches, no credential or framing header edits, and no re-routing.

#### 7. Request order

| # | Step | Where (Pingora callback) | Outcome on refusal |
|---|---|---|---|
| 1 | Client IP (§2.5) | first in `request_filter` | none (fallback is logged) |
| 2 | Admission, header size, dot segments (unchanged) | `request_filter` | 503 `overloaded`, 431, 400 |
| 3 | Route match (`select_route` in E1a, `select_route_match` from E1b, §5.3); preflight re-selection with ACRM (§3.4) | `request_filter` | 404 `no_route` |
| 4 | CORS decision for actual requests (pure, no response yet) | `request_filter` | — |
| 5 | `ip_access` (§2.6) | `request_filter` | 403 `ip_denied` |
| 6 | CORS preflight answer (§3.4) | `request_filter` | 204 or 403 `cors_preflight_denied`; stops |
| 7 | Stream and deadline setup, declared body limit (unchanged) | `request_filter` | 413 |
| 8 | Request filters and rewrite computed (§5.6) | `request_filter` | — (cannot fail) |
| 9 | JWT, then rate limits (`policy_step`, unchanged; `client_ip` key = resolved client) | `request_filter` | 401, 503 `jwks_unavailable`, 429 |
| 10 | Lua plugins (input per below) | `request_filter` | 500 `plugin_failed`, 503 `plugin_overloaded` |
| 11 | Upstream pick, then the upstream request: forwarding headers, request header modifier, URL and host rewrite, Lua mutations, `x-request-id` | `upstream_peer`, `upstream_request_filter` | 503 `no_healthy_upstream`, 5xx |
| 12 | Response header modifier (§5.5) | `upstream_response_filter` | — |
| 13 | CORS response headers and `Vary` (§3.4); `x-request-id` | `response_filter` (upstream) and `respond_with` (gateway-generated) | — |

This matches the plan's "route match → bounded rewrite → auth resource context → policy → upstream": the rewrite (8) precedes the auth step (9). `ip_access` (5) is a policy that sits before the rewrite; it reads only the client IP, never the path, so its position cannot make the auth context ambiguous, and it must precede the preflight so a denied network cannot probe CORS.

**Lua plugins and the rewrite** *(spec)*. `PluginInput` gets the effective path (after `url_rewrite`, without the query) and the request headers after the request header modifier; credential headers stay hidden (`CREDENTIAL_HEADERS`). Forwarding headers in the plugin view stay as received from the client, as today (plugins must not trust them; documented). A plugin's mutations apply after the filter's operations, so a plugin can re-set a header the filter removed; both use the same protected list. Plugins cannot change the path (unchanged). Without `filters`, the plugin input is byte-for-byte what it is today.

#### 8. Compatibility, reload and managed mode

##### 8.1 Hot reload

Every E1 field is hot. `client_ip` is read per request from the listener entry of the request's pinned snapshot, so a reload changes it for new requests while in-flight requests finish on their generation. `restart.rs` compares listener fields one by one and is not changed (its unit test gains a case: changing `client_ip` needs no restart); `python/local-console/src/zaaf_console/restart_check.py` likewise needs no change and gains the same test. `ip_access`, `cors` and `filters` hold no runtime state: no carry-over, no `state_reset` event.

##### 8.2 Backward compatibility

- A configuration without the new fields is valid and behaves exactly as before, with one deliberate exception: IPv4-mapped peer addresses are normalised everywhere (§2.5), so a dual-stack listener now logs, keys rate limits and forwards `x-forwarded-for` as `1.2.3.4` instead of `::ffff:1.2.3.4` (§8.4, item 2).
- The existing E2E `test_client_forwarding_headers_are_replaced_not_trusted` passes unchanged.
- An older `gatewayd` refuses a document with new fields at `check`, reload or managed apply: `client_ip` and `filters` give `UNKNOWN_FIELD` at `/spec/listeners/{i}/client_ip` and `/spec/routes/{r}/filters`; a new kind gives `INVALID_VALUE` at `/spec/policies/{i}/kind` (the existing message `invalid value, expected one of …`, listing the kinds that build knows). Nothing is silently ignored (deny_unknown_fields), so an old node never runs a route without the policy it was given.
- The schema stays `gateway.example.org/v1alpha1`; every addition is optional.

##### 8.3 Capabilities and C2 managed mode

`CAPABILITIES` in `apps/gatewayd/src/serve.rs` (13 names on `main`: the 12 of E3, with `upstream_health`, and C2's `managed`) gains `client_ip`, `ip_access` and `cors` in E1a (16 names) and `route_filters` in E1b (17 names, the count on the E1b branch). `/v1/status` lists them; `capability::unavailable_capabilities` stays empty (all enforced).

On `feat/distribution-c2`, `distributor/capabilities.py` derives `Snapshot.required_capabilities` from the document. Its rules extend as follows (same tolerant style, never raising):

| Capability | Required when |
|---|---|
| `client_ip` | any `/spec/listeners/*/client_ip` is an object |
| `ip_access` | any `/spec/policies/*/kind` is `ip_access` |
| `cors` | any `/spec/policies/*/kind` is `cors` |
| `route_filters` | any `/spec/routes/*` has a `filters` key whose value is a list (even empty: an older node rejects the key itself) |

`NAMES` gains the four; `tests/fake_node.py` `GATEWAYD_CAPABILITIES` gains them; the existing subset test (names ⊆ a real node's list) covers drift. **Merge dependency:** C2 was merged into `main` (`2b80e4f`) before E1b started; while it was unmerged, whichever landed second carried the Python change: an E1 PR that merges after C2 updates `capabilities.py`, `fake_node.py` and their tests for its own capabilities; if C2 merges after an E1 PR, its rebase adds the rules for every E1 capability already on `main`. Either way C2's spec and README sentence "13 in total" must be updated to the new count (17 in total on the E1b branch). The node's own check stays the final authority.

##### 9.2 Access log (schema 1)

| Field | Presence | Meaning |
|---|---|---|
| `client_ip` | always (existing) | The **resolved client** (§2.5); equal to `peer_ip` unless the listener has `client_ip` and the peer is trusted. Canonical form. Personal data. |
| `peer_ip` | always (new) | The TCP peer, canonical form, null for non-IP sockets. Personal data. |
| `client_ip_fallback` | only on fallback | `malformed` or `too_many_hops`. |
| `policy` | existing | Gains the value `ip_denied`. |
| `cors` | only on a route with `cors` when the request had `Origin` | `preflight`, `preflight_denied`, `allowed` or `origin_not_allowed`. |
| `original_path`, `effective_path` | both, only when the route has `url_rewrite` | Raw paths without query, each through `log_path` (512-byte cut; `path_truncated` covers `path` only, and a cut is marked by `original_path_truncated` / `effective_path_truncated`). `path` stays the original path. |
| `effective_host` | only when `url_rewrite.hostname` is set | The rewritten host. |

Query, header values and bodies are never logged (unchanged). Preflights log `status` 204 or 403, `route_id`, `backend_id: null`. `OPERATIONS.md` documents that `client_ip` is the resolved client and that consumers wanting the TCP peer read `peer_ip`.

##### 10.2 E1b

**Contract.** Titles `RouteFilter`, `UrlRewriteFilter`, `PathRewrite`, `HeaderModifier`, `QueryModifier`, `HeaderValue`; regenerated types. `describe()` messages for protected names ("This header is managed by the gateway and cannot be changed here.") and `maxItems` on operations.

**Route editor step 5 "Filters"** (`RouteEditorPage.tsx`, new `filtersForm.ts`). Four sub-sections:
- **Rewrite URL**: checkbox "Rewrite the URL sent upstream"; "Path" select — "Keep path", "Replace matched prefix" (disabled with help "Available only when every match of this route is PathPrefix." when any match is Exact), "Replace full path"; "With" input (monospace); "Upstream host" input (optional). A live preview line under the inputs: `GET /v1/orders/7 → /orders/7` (example path = the match value plus `/example`), computed by `rewritePreview()` in TS and tested against `contracts/config/test-vectors/url-rewrite-v1.json`.
- **Request headers**, **Response headers**, **Query parameters**: each a table of rows (operation select Set/Add/Remove, name, value — value disabled for Remove), an "Add change" button disabled at 16 rows with "At most 16 changes.", a remove button per row. Empty states: "No changes. Headers are forwarded as received.", "No changes. Response headers are returned as the upstream sent them.", "No changes. The query is forwarded as received.".
- Names are lowercased on save. Immediate non-blocking console checks: protected names (the shared list, exported from the regenerated schema's enum), duplicate names in one table ("Each name may appear once in this table."), CR/LF in values. Rust issues map by pointer to the row.
- A route without any filter writes no `filters` key.

**Route inspector** (`RouteInspector.tsx`): a "Filters" fact listing the active filter types, and "Rewrites /v1 → /orders" when a prefix rewrite is set.

**Explain**: JSON gains `"rewrite": {"original_target", "effective_target", "effective_host": string|null, "request_headers": {set, add, remove}|null, "response_headers": {set, add, remove}|null}` when the matched route has filters (targets include the query, so the query modifier is visible); text output adds `rewrite: /v1/orders/7 -> /orders/7`. `ExplainPage` shows a "Rewrite" block with the same lines.

##### 10.3 Local console

`zaaf-console` validates with `gatewayd check`, explains with `gatewayd explain` and applies through the admin socket, so it accepts the new fields once the paired `gatewayd` does; no Python logic changes. Tests are added (§11.6).

#### 11. Testing

##### 11.1 Acceptance matrix mapping

| Matrix check | Unit (Rust/TS) | Config check | Runtime / E2E | Console |
|---|---|---|---|---|
| FR-28 preflight allowed/denied | `cors.rs` decision table | origin grammar, `*` rules | `test_cors.py::test_preflight_allowed_is_204_and_never_forwarded`, `::test_preflight_denied_origin_method_header_is_403_without_cors_headers` | `PolicyEditorPage.test.tsx` (cors form) |
| FR-28 credentials + origin | normalisation, no reflection | `*` + credentials → `INVALID_VALUE` | `::test_credentialed_cors_echoes_the_configured_origin` | Origins inline check |
| FR-28 Vary | merge rules | — | `::test_vary_origin_on_every_response_including_no_origin_and_errors`, preflight `Vary` | — |
| FR-28 expose/max-age | header formatting | `max_age_seconds` 0–86400 | `::test_expose_headers_and_max_age` | form fields |
| FR-28 error response CORS | — | — | `::test_gateway_errors_carry_cors_headers` (401, 403 `ip_denied`, 413, 429, 502, 503 `no_healthy_upstream`) | — |
| FR-28 actual request still authenticated | — | — | `::test_preflight_does_not_authorise_the_actual_request` (204, then actual without token → 401 with CORS headers; rate-limit bucket untouched by 20 preflights) | — |
| FR-29 path/query/header | rewrite vectors, query ops, header ops | §5.2 rows | `test_route_filters.py::test_prefix_and_full_path_rewrite`, `::test_query_modifier`, `::test_request_and_response_header_modifiers` | `filtersForm.test.ts`, preview vectors |
| FR-29 version | precedence | — | `test_version_routing.py` (every row of §6) | `RouteEditorPage.test.tsx` |
| FR-29 original/effective auth resource | `select_route_match` | — | `::test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth` (route A with JWT rewrites into route B's public prefix: 401 without token, upstream sees effective path, log has both paths) | explain rewrite block |
| FR-29 CRLF / protected mutation | value bytes, protected list shared with Lua | every protected name rejected; CRLF/NUL rejected | `::test_protected_and_framing_headers_reach_upstream_unchanged` | inline protected check |
| FR-29 duplicate / encoded values | query dupes, encoded names | — | `::test_duplicate_query_and_header_values_are_deterministic`, `::test_encoded_path_bytes_are_kept_and_never_decoded` | — |
| FR-29 response streaming | — | — | `::test_response_modifier_keeps_sse_and_chunked_streaming` (first event arrives before the upstream finishes) | — |
| FR-29 response header limits, backward compat | 16-op and 16 KiB caps | over-cap rejected | `::test_routes_without_filters_are_unchanged` | contract drift check |
| FR-34 IPv4/IPv6/CIDR | `cidr.rs` parse, merge, contains, mapped addresses | host bits, mapped, zone ids, `/0` in trusted | `test_ip_access.py::test_ipv4_allow_and_deny`, `::test_ipv6_listener` (on `[::1]`, skipped only where the host has no IPv6 loopback) | Allow/Deny line issues |
| FR-34 deny precedence | evaluation table | — | `::test_deny_wins_over_allow`, `::test_empty_allow_admits_everyone_not_denied`, `::test_two_policies_are_an_intersection` | — |
| FR-34 trusted proxy chain | `client_ip.rs` every row of §2.5 | `max_hops`, list bounds | `test_client_ip.py::test_trusted_chain_resolves_client`, `::test_forwarded_header_mode`, `::test_too_many_hops_and_malformed_fall_back_and_are_counted` | `ListenerEditorPage.test.tsx` |
| FR-34 spoof does not affect authorization | a fallback is refused by every policy; `Forwarded` lines tokenised separately | — | `::test_untrusted_peer_cannot_spoof_xff_into_an_allow_list`, `::test_forced_fallback_is_denied_by_allow_lists`, `::test_spoofed_xff_does_not_change_rate_limit_key_or_identity` | — |

##### 11.2 Unit (Rust)

`gateway-config`: `cidr.rs` (IPv4/IPv6 parse, prefix bounds, host bits, mapped addresses, merge, boundaries of `contains`); origin normalisation (case, default ports, IDN rejection, `null`, paths); every error row of §2.2, §3.3, §5.2 in `tests/{parse,compile}.rs`; `select_route_match`; rewrite vectors; protected list equality with `gateway-lua`. `gateway-runtime`: `client_ip::resolve` table (§2.5 plus quoted `Forwarded`, multiple header lines, ports, IPv6 brackets, 10 hops, a garbage prefix left of the client that fills `max_header_bytes` and still resolves without fallback); `cors.rs` (preflight detection, ACRH parsing, `Vary` merge with existing and `*`); `ip_access` evaluation including fallback and non-IP; header and query op application; `restart_required` unchanged by `client_ip`. `gateway-policy`: `Native` state skipped, no reset. `gateway-telemetry`: new fields present only when due, schema stays 1, new metric families and overflow.

##### 11.3 E2E (`tests/integration`)

E1a: `test_client_ip.py`, `test_ip_access.py`, `test_cors.py` (names in §11.1), plus in `test_reload.py` a case where a reload changes `trusted_proxies` and the next request resolves differently with no restart, and in `test_telemetry.py` the new metric families and log fields. The local tests run on loopback: a listener with `trusted_proxies: ["127.0.0.1/32"]` makes the test client a trusted proxy whose `X-Forwarded-For` simulates remote clients; `["192.0.2.0/24"]` makes it untrusted. E1b: `test_route_filters.py`, `test_version_routing.py`; the echo upstream (`upstreams.py`) already reports the received path, query and headers. `test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass unchanged.

##### 11.4 gatewayd CLI

`apps/gatewayd/tests/config_cli.rs`: `check` on the new examples; `explain` JSON for a preflight (`cors_preflight`) and a rewrite (`rewrite`); `/v1/status` lists the new capabilities (`admin_cli.rs`).

##### 11.5 Console

Vitest: `policyForm.test.ts` (blank policies, list/method/boolean encodings, lowercasing, empty optional lists omitted), new `PolicyEditorPage.test.tsx` (ip_access and cors forms, line-numbered issues, wildcard-credentials check), `PoliciesPage.test.tsx` (filters, facts), `listenerForm.test.ts`, `ListenersPage.test.tsx`, `ListenerEditorPage.test.tsx` (toggle writes/removes `client_ip`), `schemaCheck.test.ts` (four policy branches, new messages), `ExplainPage.test.tsx` (preflight and rewrite blocks), `filtersForm.test.ts` and `RouteEditorPage.test.tsx` (E1b: rows, 16 cap, protected names, Exact disables prefix rewrite, no `filters: []`), `idSafety.test.tsx` for the new listener URLs. Playwright: `tests/e2e/console.spec.ts` creates a CORS policy, binds it, edits a listener's client IP and (E1b) adds a rewrite, with the existing axe scan covering the new pages; `tests/e2e-local/local-console.spec.ts` shows the Rust `*`-with-credentials error inline and the explain rewrite.

##### 11.6 Python

`python/local-console/tests`: `test_restart_check.py` (a `client_ip` change is not restart-required), `test_api_console.py` (explain passes `cors_preflight` and `rewrite` through), `test_apply_real_gateway.py` (apply a document with `client_ip`, `ip_access`, `cors` and, in E1b, `filters`). With C2 merged: `python/control-plane/tests/test_distributor.py` derivation cases for the four capabilities and the mixed-capability case with a fake node lacking `cors`.

#### 12. Delivery

**E1a** (branch `feat/edge-e1a`): schema (`client_ip`, `ip_access`, `cors`, `$defs/cidr`); `gateway-config` (`model`, `structure` with `max_items`, `compile`, new `cidr.rs` and `cors` origin module, `protected.rs` moved from `gateway-lua`); `gateway-policy` `Native` state; `gateway-runtime` (`client_ip.rs`, `cors.rs`, `proxy.rs` steps 1–7 and 13, `sanitize_forwarding_headers` with the chain); `gateway-telemetry` (fields, `PolicyOutcome::IpDenied`, metrics); `gatewayd` (`CAPABILITIES`, explain preflight); `examples/standalone/gateway-edge.json`; tests §11 for FR-28 and FR-34; console §10.1; Python tests; README (status row, Features, Metrics, error codes), `docs/OPERATIONS.md` (new "Client IP, IP access and CORS" section, Access log table, Metrics table, Known limitations), `IMPLEMENTATION_PLAN.md` E1 boxes 2 and 4 with evidence, `ACCEPTANCE_MATRIX.md` rows FR-28 and FR-34.

**E1b** (branch from `main` after E1a merges): schema `filters`; `gateway-config` filters model, checks, `select_route_match`, rewrite vectors; `gateway-runtime` steps 8, 11 (filter part) and 12, Lua input; telemetry path fields; `route_filters` capability; explain rewrite; `examples/standalone/gateway-versioning.json` (§6 A and B); tests for FR-29; console §10.2; docs (OPERATIONS "Route filters and version routing", Lua input change), plan boxes 1 and 3, matrix row FR-29.

**E1b depends on E1a for:** the reordered `request_filter` pipeline and its `RequestCtx` fields (filters slot in at step 8, after the preflight short-circuit); the CORS response step (the response header modifier runs before it and may not touch `access-control-*`); the chain-aware `sanitize_forwarding_headers` the request modifier runs after; `protected.rs`, the lowercase header-name rule and `Checker::max_items`; the access-log and `Observation` extensions; the explain JSON extension point; the console's list-field and line-issue helpers and `policyKindLabel`. E1b needs no E1a runtime state.

#### 14. Definition of done

E1a and E1b each: every test of §11 for their scope passes locally and on Linux amd64/arm64 CI; `pnpm check:types`, `pnpm test`, `pnpm test:e2e` and the local-console suite are green; `test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass unchanged; every metric, log field, error code and capability matches §4, §8.3 and §9; README and OPERATIONS state exactly what is enforced, with no new `NOT_ENFORCED` claim; the plan boxes and matrix rows name their evidence; a final whole-branch review is clean.


## Pingora 0.9.1 facts this plan relies on

Paths are relative to `~/.cargo/registry/src/index.crates.io-*/`. They answer the spec's §13 "verify before coding" items that belong to E1b.

- **The upstream authority comes from `Host`.** For an HTTP/2 upstream `:authority` is populated from the request's `Host` header when the URI has no authority (`pingora-core-0.9.1/src/protocols/http/v2/client.rs:98-118`; a missing `Host` is an error); HTTP/1.1 sends `Host` as it stands. Setting `Host` in `upstream_request_filter` therefore changes both, which is how `url_rewrite.hostname` works. Task 4's `test_host_rewrite_reaches_http2_upstreams` pins it against a real h2c upstream.
- **The URI can be replaced in `upstream_request_filter`.** `RequestHeader::set_uri` (`pingora-http-0.9.1/src/lib.rs:300`) replaces path and query; the request line sent upstream is built from it afterwards. The new URI is built with `http::uri::Parts` and `TryFrom` (the `Uri` type itself is not re-exported by `pingora`, and no `http` dependency is added). `http`'s `PathAndQuery` rejects `<`, `>`, a backtick, a space and `#`, which is why the path and query rules refuse them at check time (decisions 2 and 4): a filter cannot fail at runtime.
- **Header edits.** `insert_header` replaces every line of a name, `append_header` adds one and returns `Result<bool>`, `remove_header` removes every line (`pingora-http-0.9.1/src/lib.rs:198-240` for `RequestHeader`, `:552-589` for `ResponseHeader`); `append_header` rejects invalid bytes as a second layer behind the check-time value rules.
- **`upstream_response_filter` runs before `response_filter`.** The h1 and h2 paths call `upstream_response_filter` on the upstream head and `response_filter` afterwards on the head that will be sent (`pingora-proxy-0.9.1/src/proxy_trait.rs:374`, `proxy_h1.rs:854-956`), so a header the response modifier edits is visible to the CORS step; `apply_response` returns at once for every status below 200 except 101, so an interim head is never edited.
- **Gateway responses bypass both hooks.** `respond_with` writes directly (E1a), so a 401, 413, 429 or 502 the gateway generates never meets the response modifier.

## Plan decisions beyond the spec text

Reviewers should check these against the spec rather than treat them as defects:

1. **`has_dot_segment` moves to `gateway-config/src/path.rs`** (public, exported), and its unit tests move to `crates/gateway-config/tests/path.rs`. The spec says the path rule uses "the `has_dot_segment` rules"; one function serves the check and the request hygiene check, so the two cannot drift.
2. **A path `value` also refuses `<`, `>`, a backtick and any non-ASCII byte.** The spec lists `?`, `#`, `\`; the `http` crate cannot represent the others in a request target, and §5.6 says a filter cannot fail at runtime. The message is extended: `must start with / and contain no ?, #, backslash, <, >, backtick, invalid percent-encoding or dot segment`.
3. **`url_rewrite.hostname` errors are `INVALID_VALUE` at `/hostname`** with the existing `normalise_route_hostname` messages (the spec table says "existing hostname message" and gives no code; `INVALID_HOSTNAME` is the route-hostname code and would point at the wrong field).
4. **Query character rules are `SCHEMA_VIOLATION`s on visible ASCII only.** A name cannot contain `& = # " < >`, a value cannot contain `& # " < >` (what the URI parser accepts; the spec's "whitespace or controls" is included by "visible ASCII"). `%XX` is not validated: the value is written as it should reach the upstream.
5. **A name repeated anywhere in a modifier is reported once, at the later occurrence**, scanning `set`, then `add`, then `remove`, including a repeat inside one operation (the spec's "second occurrence" leaves the scan order open).
6. **The 16 KiB cap applies to all three modifiers.** The spec states it for headers ("matches Lua's `MAX_MUTATION_BYTES`"); the query modifier gets the same cap with the message `query changes are too large in total`; remove names count toward it.
7. **Where each rule lives.** `structure.rs` reports counts, lengths, patterns, protected names and `must set hostname, path or both` (`SCHEMA_VIOLATION`); `compile_filters` reports `INVALID_VALUE` (type once, a name once, value bytes, path and hostname rules, `Exact` + prefix, 16 KiB). The JSON schema carries what Ajv can express (patterns, `maxItems`, `not.enum`, an `anyOf` of required for "at least one operation"); "each type once", "a name once" and the total operation count are Rust-only, and the console mirrors them as non-blocking checks.
8. **`explain` omits `rewrite` for a CORS preflight** (the gateway answers it, nothing is forwarded) **and for a route without filters.** It selects with `select_route_match`; the text output adds `rewrite: A -> B` and `rewrite host: H`.
9. **Console type titles are `RequestHeaderModifier`, `ResponseHeaderModifier` and `QueryModifier`** (plus `RequestHeaderChange`, `ResponseHeaderChange`, `QueryChange`), not the spec's single `HeaderModifier`: the request and response modifiers have different protected lists and therefore separate `$defs`, and `json-schema-to-typescript` needs distinct names. `Ajv` reports errors from a `$ref`'d definition without the `oneOf` branch, so `schemaCheck.relevant()` tells a policy branch from a filter branch by the instance path and maps each definition to its filter type.
10. **A prefix rewrite's `head` is `value` with every trailing `/` removed** (`trim_end_matches('/')`, like the match prefix); `/` becomes the empty head, and an effective path that would be empty is `/`.
11. **Query semantics at the edges.** An empty query string has no pairs; an empty result drops the `?`; a route without a query modifier passes the query through unchanged, even an empty one. Query names are case-sensitive; header names are lowercase.
12. **Log fields.** `original_path` and `effective_path` appear whenever the route has `url_rewrite` (a host-only rewrite logs both, equal); a header or query modifier alone logs nothing new.
13. **The spec's `test_request_and_response_header_modifiers` is two tests** (`test_request_header_modifier`, Task 4; `test_response_header_modifier`, Task 5), because the two halves ship in different tasks. `docs/ACCEPTANCE_MATRIX.md` cites the real names.
14. **The response modifier runs only on a final upstream head** (101 or status ≥ 200), before CORS, and never on a gateway-generated response or a 1xx.
15. **The console never writes `filters: []` and never writes a half-empty filter.** `filtersFromForm` writes no `url_rewrite` when the box is checked but nothing is set, drops a modifier whose table is empty, keeps the original order and any field it does not edit, and lowercases and trims header names only.
16. **The H2 test upstream reports `:authority` in a response header (`x-upstream-authority`), not in its JSON body**, so `test_h2c_upstream` and the rest of `test_proxy.py` stay unchanged as spec §14 requires.
17. **Lua view.** A plugin sees the effective path and the request headers after the request header modifier; its own mutations still apply after the filter's, through the same protected list. A route without filters shows the plugin exactly the old input.
18. **Capability count: 17.** `CAPABILITIES` is 16 names on `main` (C2's `managed`, E1a's three) and 17 with `route_filters`; C2's spec and plan and `OPERATIONS.md` say "16 in total" and are updated in Task 7 (spec §8.4 item 7).
19. **E1a deferred Minors.** Folded: T6 M2 (`merge_vary` kept only readable `Vary` lines; Task 5), T7 M1 and T9 #7 (the explain preflight copy "Allowed by the CORS policy: 204" and the unreachable `reason ?? 'origin_not_allowed'` fallback; Task 10). Left, as the E1a reviews accepted them: T6 M1 (non-UTF-8 `Origin` and `Access-Control-Request-Method` counting), the denied-preflight keep-alive wording, the `select_preflight` clone.
20. **Tasks 4 and 5 split the runtime** into the request side (steps 8 and 11, version routing, the Lua input) and the response side (step 12 and the `Vary` Minor), so each ends with a green workspace and its own E2E.

## C2 and capability names

C2 is merged into `main` (`2b80e4f`), so this branch carries every Python and documentation change for `route_filters` (spec §8.3):

- `apps/gatewayd/src/serve.rs`: `const CAPABILITIES: [&str; 17]`, ending `"managed", "client_ip", "ip_access", "cors", "route_filters"` (Task 6), with the count in `apps/gatewayd/tests/managed_cli.rs` (16 → 17), the loop in `apps/gatewayd/tests/admin_cli.rs` and `tests/integration/test_admin.py`.
- `python/control-plane/src/gateway_control/distributor/capabilities.py`: `NAMES` gains `route_filters`; the rule is any `/spec/routes/*` object whose `filters` is a list, even empty. `python/control-plane/tests/fake_node.py` (`GATEWAYD_CAPABILITIES`), `test_outbox_consumer.py` and `test_distributor.py` follow (Task 7).
- `docs/OPERATIONS.md` (the managed-mode capability sentence), `docs/design/specs/2026-12-14-distribution-c2-design.md` and `docs/design/plans/2026-12-14-distribution-c2.md`: "16 in total" becomes "17 in total" (Task 7).

## Interfaces across tasks

| Produced by | Name | Used by |
|---|---|---|
| 1 | `RouteFilter`, `Route.filters`, `CompiledFilters`, `Operations`, `has_dot_segment`, `is_protected_response_header` | 2, 4, 5, 6 |
| 1 | schema `$defs` and generated types | 8, 9 |
| 2 | `select_route_match`, `Effective`, `CompiledFilters::effective`, `Operations::apply_to_{query,headers}` | 4, 6 |
| 2 | `url-rewrite-v1.json` | 2 (Rust), 8 (TypeScript) |
| 3 | `RewriteObservation`, `Observation.rewrite` | 4 |
| 4 | `rewrite::{compute, plugin_view, apply}`, `RequestCtx.rewrite` | 5 |
| 5 | `rewrite::apply_response` | — |
| 6 | explain `rewrite` JSON, `route_filters` capability | 7, 10, 11 |
| 8 | `filtersForm.ts` | 9, 10 |

## File map

| Task | Files |
|---|---|
| 1 | `apps/gatewayd/tests/config_cli.rs`, `apps/web-console/scripts/gen-types.mjs`, `apps/web-console/src/contract/native-config.ts`, `apps/web-console/src/schema/schemaCheck.test.ts`, `apps/web-console/src/schema/schemaCheck.ts`, `contracts/config/native-v1alpha1.schema.json`, `crates/gateway-config/src/compile.rs`, `crates/gateway-config/src/filters.rs`, `crates/gateway-config/src/lib.rs`, `crates/gateway-config/src/model.rs`, `crates/gateway-config/src/path.rs`, `crates/gateway-config/src/protected.rs`, `crates/gateway-config/src/structure.rs`, `crates/gateway-config/tests/compile.rs`, `crates/gateway-config/tests/parse.rs`, `crates/gateway-config/tests/path.rs`, `crates/gateway-config/tests/protected.rs`, `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/tests/runtime.rs`, `examples/standalone/gateway-versioning.json` |
| 2 | `contracts/config/test-vectors/url-rewrite-v1.json`, `crates/gateway-config/src/filters.rs`, `crates/gateway-config/src/lib.rs`, `crates/gateway-config/src/route.rs`, `crates/gateway-config/tests/effective.rs`, `crates/gateway-config/tests/routing.rs` |
| 3 | `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-telemetry/src/lib.rs`, `crates/gateway-telemetry/src/logs.rs`, `crates/gateway-telemetry/src/observation.rs` |
| 4 | `crates/gateway-runtime/src/lib.rs`, `crates/gateway-runtime/src/plugin_step.rs`, `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/src/rewrite.rs`, `tests/integration/test_lua.py`, `tests/integration/test_route_filters.py`, `tests/integration/test_version_routing.py`, `tests/integration/upstreams.py` |
| 5 | `crates/gateway-runtime/src/cors.rs`, `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/src/rewrite.rs`, `tests/integration/test_route_filters.py` |
| 6 | `apps/gatewayd/src/explain.rs`, `apps/gatewayd/src/serve.rs`, `apps/gatewayd/tests/admin_cli.rs`, `apps/gatewayd/tests/config_cli.rs`, `apps/gatewayd/tests/managed_cli.rs`, `tests/integration/test_admin.py` |
| 7 | `docs/OPERATIONS.md`, `docs/design/plans/2026-12-14-distribution-c2.md`, `docs/design/specs/2026-12-14-distribution-c2-design.md`, `python/control-plane/src/gateway_control/distributor/capabilities.py`, `python/control-plane/tests/fake_node.py`, `python/control-plane/tests/test_distributor.py`, `python/control-plane/tests/test_outbox_consumer.py` |
| 8 | `apps/web-console/src/pages/routes/filtersForm.test.ts`, `apps/web-console/src/pages/routes/filtersForm.ts` |
| 9 | `apps/web-console/src/i18n/strings.ts`, `apps/web-console/src/pages/routes/FiltersFieldset.module.css`, `apps/web-console/src/pages/routes/FiltersFieldset.tsx`, `apps/web-console/src/pages/routes/RouteEditorPage.test.tsx`, `apps/web-console/src/pages/routes/RouteEditorPage.tsx`, `apps/web-console/src/pages/routes/RouteInspector.tsx`, `apps/web-console/src/pages/routes/RoutesPage.test.tsx`, `apps/web-console/src/pages/routes/routeForm.test.ts`, `apps/web-console/src/pages/routes/routeForm.ts` |
| 10 | `apps/web-console/src/api/types.ts`, `apps/web-console/src/i18n/strings.ts`, `apps/web-console/src/pages/explain/ExplainPage.test.tsx`, `apps/web-console/src/pages/explain/ExplainPage.tsx`, `apps/web-console/tests/e2e-local/local-console.spec.ts`, `apps/web-console/tests/e2e/console.spec.ts` |
| 11 | `python/local-console/tests/test_api_console.py`, `python/local-console/tests/test_apply_real_gateway.py`, `python/local-console/tests/test_gatewayd.py`, `python/local-console/tests/test_restart_check.py` |
| 12 | `README.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/OPERATIONS.md`, `docs/releases/v0.2.0.md`, `examples/standalone/README.md` |

## Common commands

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
export PY=/tmp/scratch/venv-e2e/bin/python
export LPY=/tmp/scratch/venv-local/bin/python   # has zaaf-console's dependencies

cargo fmt --all -- --check
cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
cargo test --locked -j 4 --workspace
cargo build --release --locked -j 4 -p gatewayd
$PY -m pytest -q -p no:cacheprovider tests/integration/test_route_filters.py tests/integration/test_version_routing.py
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm vitest run)
```

The commands in the steps assume those exports. E2E tests use `target/release/gatewayd` (or `GATEWAYD_BIN`), so rebuild it before an E2E run. Every task ends with `cargo fmt --all -- --check` and `cargo clippy` clean before its commit. A step's `Expected:` block shows the shape of the output with run times removed; counts are the ones of the planning machine.


---

### Task 1: Route `filters` contract: schema, model, structure checks, compile rules, shared protected lists and console schema check

Spec §5.1, §5.2, §5.4, §8.3 (capability stays for Task 6), §10.2 Contract. Everything every later task reads: the `filters` field, the four filter types, the structure and compile checks with their pointers and messages, the protected request and response lists shared with the console through the schema, the `has_dot_segment` rules moved next to them, the compiled form, the servable example `gateway-versioning.json` and the console's regenerated types and `schemaCheck` messages. The gateway ignores nothing: a document with filters compiles and `check` accepts it, the runtime applies them from Task 4.

**Files:**
- Create: `crates/gateway-config/src/filters.rs`, `crates/gateway-config/src/path.rs`, `crates/gateway-config/tests/path.rs`, `crates/gateway-config/tests/protected.rs`, `examples/standalone/gateway-versioning.json`
- Modify: `apps/gatewayd/tests/config_cli.rs`, `apps/web-console/scripts/gen-types.mjs`, `apps/web-console/src/contract/native-config.ts`, `apps/web-console/src/schema/schemaCheck.test.ts`, `apps/web-console/src/schema/schemaCheck.ts`, `contracts/config/native-v1alpha1.schema.json`, `crates/gateway-config/src/compile.rs`, `crates/gateway-config/src/lib.rs`, `crates/gateway-config/src/model.rs`, `crates/gateway-config/src/protected.rs`, `crates/gateway-config/src/structure.rs`, `crates/gateway-config/tests/compile.rs`, `crates/gateway-config/tests/parse.rs`, `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/tests/runtime.rs`

**Interfaces:**
- Consumes: E1a's `protected.rs` (`PROTECTED_REQUEST_HEADERS`, `is_protected_request_header`), `Checker::max_items`, the lowercase header-name rule, `normalise_route_hostname`, `error::nested` and the `Policy` hand-written deserialiser pattern; `gateway-runtime/src/proxy.rs::has_dot_segment`.
- Produces:
  - `gateway_config::{has_dot_segment, PROTECTED_RESPONSE_HEADERS, is_protected_response_header}`; `has_dot_segment` moves from `proxy.rs` to `path.rs` (decision 1).
  - `Route.filters: Vec<RouteFilter>` (omitted when empty); `RouteFilter` (tagged by `type`, hand-written `Deserialize`), `UrlRewrite`, `PathRewrite { kind: PathRewriteType }`, `HeaderModifier`, `QueryModifier`, `RouteFilter::type_name()`.
  - `structure.rs::check_filters` (`SCHEMA_VIOLATION`: at most 4 filters, 1–16 operations, lowercase header names, protected names, lengths, query character rules, `must set hostname, path or both`); `filters.rs::compile_filters` (`INVALID_VALUE`: each type once, a name once per modifier, header-value bytes, path and hostname rules, `replace_prefix_match` with an `Exact` match, 16 KiB caps).
  - `CompiledRoute.filters: Option<CompiledFilters { rewrite: Option<CompiledRewrite { hostname, path: Option<CompiledPathRewrite::{Prefix(String), FullPath(String)}> }>, request_headers, response_headers, query: Option<Operations { set, add, remove }> }>`; `MAX_MODIFIER_BYTES`.
  - Schema `$defs` `requestHeaderName`, `responseHeaderName`, `headerValue`, `queryName`, `queryValue`, `requestHeaderChange`, `responseHeaderChange`, `queryChange`, `routeFilter` and `route.properties.filters`; `examples/standalone/gateway-versioning.json` (spec §6, patterns A and B).
  - Console: generated `RouteFilter`, `UrlRewriteFilter`, `PathRewrite`, `RequestHeaderModifier`, `ResponseHeaderModifier`, `QueryModifier`, `RequestHeaderChange`, `ResponseHeaderChange`, `QueryChange`, `HeaderValue` types; `schemaCheck` messages "This header is managed by the gateway and cannot be changed here.", "Set the upstream host, the path or both.", "Add at least one change.".

- [ ] **Step 1: Write the failing tests**

Patch for `apps/gatewayd/tests/config_cli.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/tests/config_cli.rs b/apps/gatewayd/tests/config_cli.rs
--- a/apps/gatewayd/tests/config_cli.rs
+++ b/apps/gatewayd/tests/config_cli.rs
@@ -228,6 +228,24 @@ fn check_accepts_the_edge_example() {
     assert_eq!(stdout_json(&out)["name"], "standalone-edge");
 }
 
+#[test]
+fn check_accepts_the_versioning_example() {
+    let out = gatewayd(&[
+        "check",
+        "--config",
+        &example("gateway-versioning.json"),
+        "--output",
+        "json",
+    ]);
+    assert_eq!(
+        out.status.code(),
+        Some(0),
+        "{}",
+        String::from_utf8_lossy(&out.stdout)
+    );
+    assert_eq!(stdout_json(&out)["name"], "standalone-versioning");
+}
+
 fn explain_edge(method: &str, headers: &[&str]) -> Value {
     let config = example("gateway-edge.json");
     let mut args = vec![
```

Patch for `apps/web-console/src/schema/schemaCheck.test.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/schema/schemaCheck.test.ts b/apps/web-console/src/schema/schemaCheck.test.ts
--- a/apps/web-console/src/schema/schemaCheck.test.ts
+++ b/apps/web-console/src/schema/schemaCheck.test.ts
@@ -1,7 +1,8 @@
 import { describe, expect, it } from 'vitest';
 import { loadExampleConfig } from '../draft/example';
 import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
-import { checkSchema, issuesUnder, POLICY_KINDS, unchangedIssues } from './schemaCheck';
+import { checkSchema, FILTER_TYPES, issuesUnder, POLICY_KINDS, unchangedIssues } from './schemaCheck';
+import type { RouteFilter } from '../contract/native-config';
 
 describe('checkSchema', () => {
   it('accepts the bundled example', () => {
@@ -175,6 +176,87 @@ describe('checkSchema: E1a messages', () => {
   });
 });
 
+describe('checkSchema: E1b route filters', () => {
+  function withFilters(...filters: unknown[]) {
+    const config = loadExampleConfig();
+    config.spec.routes[0]!.filters = filters as RouteFilter[];
+    return config;
+  }
+
+  it('accepts every filter shape', () => {
+    expect(
+      checkSchema(
+        withFilters(
+          { type: 'url_rewrite', hostname: 'orders.internal', path: { type: 'replace_prefix_match', value: '/orders' } },
+          { type: 'request_header_modifier', set: [{ name: 'x-api-version', value: '1' }], add: [], remove: ['x-debug'] },
+          { type: 'response_header_modifier', set: [{ name: 'cache-control', value: 'private' }], remove: ['server'] },
+          { type: 'request_query_modifier', set: [{ name: 'a%62', value: 'x=1%2Fy?z[0]' }], remove: ['debug'] },
+        ),
+      ),
+    ).toEqual([]);
+  });
+
+  it('filters on exactly the four filter types, in the order of the schema branches', () => {
+    const branches = schema.$defs.routeFilter.oneOf.map((branch) => branch.properties.type.const);
+    expect([...FILTER_TYPES]).toEqual(branches);
+    expect(FILTER_TYPES).toHaveLength(4);
+  });
+
+  it('reports only the branch of the filter type, below the filter', () => {
+    const config = withFilters(
+      { type: 'request_header_modifier', set: [{ name: 'x-a', value: 'v', colour: 1 }] },
+      { type: 'request_query_modifier', remove: [''] },
+    );
+    expect(checkSchema(config)).toEqual([
+      { code: 'schema.unknown_field', pointer: '/spec/routes/0/filters/0/set/0/colour', message: 'Unknown field "colour".' },
+      { code: 'schema.minLength', pointer: '/spec/routes/0/filters/1/remove/0', message: 'Value must NOT have fewer than 1 characters.' },
+    ]);
+  });
+
+  it('explains protected names, value bytes, query characters and sizes', () => {
+    const managed = 'This header is managed by the gateway and cannot be changed here.';
+    const config = withFilters(
+      {
+        type: 'request_header_modifier',
+        set: [{ name: 'authorization', value: 'v' }, { name: 'x-forwarded-for', value: 'v' }, { name: 'X-Mixed', value: 'v' }],
+        add: [{ name: 'x-ok', value: ' edge' }, { name: 'x-ok2', value: 'a\r\nb' }],
+      },
+      { type: 'response_header_modifier', remove: ['access-control-allow-origin', 'x-request-id', 'authorization', 'set-cookie'] },
+      { type: 'request_query_modifier', add: [{ name: 'a&b', value: 'c#d' }] },
+    );
+    expect(checkSchema(config)).toEqual([
+      { code: 'schema.not', pointer: '/spec/routes/0/filters/0/set/0/name', message: managed },
+      { code: 'schema.pattern', pointer: '/spec/routes/0/filters/0/set/1/name', message: managed },
+      { code: 'schema.pattern', pointer: '/spec/routes/0/filters/0/set/2/name', message: 'Must be a lowercase HTTP header name.' },
+      { code: 'schema.pattern', pointer: '/spec/routes/0/filters/0/add/0/value', message: 'Must be visible ASCII, space or tab, without spaces at either end.' },
+      { code: 'schema.pattern', pointer: '/spec/routes/0/filters/0/add/1/value', message: 'Must be visible ASCII, space or tab, without spaces at either end.' },
+      { code: 'schema.pattern', pointer: '/spec/routes/0/filters/1/remove/0', message: managed },
+      { code: 'schema.not', pointer: '/spec/routes/0/filters/1/remove/1', message: managed },
+      { code: 'schema.pattern', pointer: '/spec/routes/0/filters/2/add/0/name', message: 'Must be visible ASCII without &, =, #, ", < or >.' },
+      { code: 'schema.pattern', pointer: '/spec/routes/0/filters/2/add/0/value', message: 'Must be visible ASCII without &, #, ", < or >.' },
+    ]);
+  });
+
+  it('limits the filters and the operations, and asks for something to do', () => {
+    const many = Array.from({ length: 17 }, (_, i) => `x-n${i}`);
+    const config = withFilters(
+      { type: 'url_rewrite' },
+      { type: 'response_header_modifier' },
+      { type: 'request_header_modifier', remove: many },
+      { type: 'request_query_modifier', remove: ['a'] },
+      { type: 'url_rewrite', hostname: 'a.internal' },
+    );
+    config.spec.policies.push({ id: 'nobody', kind: 'ip_access', allow: [], deny: [] });
+    expect(checkSchema(config)).toEqual([
+      { code: 'schema.max_items', pointer: '/spec/routes/0/filters', message: 'Remove items: at most 4.' },
+      { code: 'schema.anyOf', pointer: '/spec/routes/0/filters/0', message: 'Set the upstream host, the path or both.' },
+      { code: 'schema.anyOf', pointer: '/spec/routes/0/filters/1', message: 'Add at least one change.' },
+      { code: 'schema.max_items', pointer: '/spec/routes/0/filters/2/remove', message: 'Remove items: at most 16.' },
+      { code: 'schema.anyOf', pointer: '/spec/policies/1', message: 'Add at least one range to Allow or Deny.' },
+    ]);
+  });
+});
+
 describe('issuesUnder', () => {
   it('selects issues for one resource without matching sibling prefixes', () => {
     const issues = [
```

Patch for `crates/gateway-config/tests/compile.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/tests/compile.rs b/crates/gateway-config/tests/compile.rs
--- a/crates/gateway-config/tests/compile.rs
+++ b/crates/gateway-config/tests/compile.rs
@@ -1,8 +1,8 @@
 mod common;
 
 use gateway_config::{
-    AllowedOrigins, CompileContext, ConfigError, ForwardedHeader, PathRule, codes, compile_config,
-    parse_config,
+    AllowedOrigins, CompileContext, CompiledPathRewrite, ConfigError, ForwardedHeader, PathRule,
+    codes, compile_config, parse_config,
 };
 use serde_json::{Value, json};
 
@@ -40,6 +40,7 @@ fn compiles_every_shipped_example() {
         "gateway-jwt.json",
         "gateway-lua.json",
         "gateway-edge.json",
+        "gateway-versioning.json",
     ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
@@ -913,3 +914,292 @@ fn a_route_binds_at_most_one_cors_policy() {
     doc["spec"]["routes"][0]["policy_ids"] = json!(["ip", "a"]);
     compile(&doc).unwrap();
 }
+
+// --- E1b: route filters --------------------------------------------------------
+
+fn with_filters(filters: Value) -> Value {
+    let mut doc = common::minimal();
+    doc["spec"]["routes"][0]["filters"] = filters;
+    doc
+}
+
+const F: &str = "/spec/routes/0/filters";
+const PATH_MESSAGE: &str = "must start with / and contain no ?, #, backslash, <, >, backtick, invalid percent-encoding or dot segment";
+const VALUE_MESSAGE: &str =
+    "header value must be visible ASCII, space or tab, without leading or trailing whitespace";
+const ONCE: &str = "a name may appear in only one operation of a modifier";
+
+#[test]
+fn filters_compile_onto_the_route_and_none_means_no_filters() {
+    assert!(
+        compile(&common::minimal()).unwrap().routes[0]
+            .filters
+            .is_none()
+    );
+    let doc = with_filters(json!([
+        { "type": "url_rewrite", "hostname": "Orders.Internal.",
+          "path": { "type": "replace_prefix_match", "value": "/orders/" } },
+        { "type": "request_header_modifier", "set": [{ "name": "x-a", "value": "1" }],
+          "add": [{ "name": "x-b", "value": "2" }], "remove": ["x-c"] },
+        { "type": "response_header_modifier", "remove": ["server"] },
+        { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }],
+          "add": [{ "name": "v", "value": "2" }], "remove": ["debug"] },
+    ]));
+    let compiled = compile(&doc).unwrap();
+    let filters = compiled.routes[0].filters.as_ref().unwrap();
+    let rewrite = filters.rewrite.as_ref().unwrap();
+    assert_eq!(rewrite.hostname.as_deref(), Some("orders.internal"));
+    assert_eq!(
+        rewrite.path,
+        Some(CompiledPathRewrite::Prefix("/orders".into()))
+    );
+    let request = filters.request_headers.as_ref().unwrap();
+    assert_eq!(request.set, [("x-a".to_string(), "1".to_string())]);
+    assert_eq!(request.add, [("x-b".to_string(), "2".to_string())]);
+    assert_eq!(request.remove, ["x-c"]);
+    assert_eq!(
+        filters.response_headers.as_ref().unwrap().remove,
+        ["server"]
+    );
+    let query = filters.query.as_ref().unwrap();
+    assert_eq!(
+        (query.set.len(), query.add.len(), query.remove.len()),
+        (1, 1, 1)
+    );
+
+    let doc = with_filters(json!([
+        { "type": "url_rewrite", "path": { "type": "replace_full_path", "value": "/health" } }
+    ]));
+    let rewrite = compile(&doc).unwrap().routes[0]
+        .filters
+        .clone()
+        .unwrap()
+        .rewrite
+        .unwrap();
+    assert_eq!(rewrite.hostname, None);
+    assert_eq!(
+        rewrite.path,
+        Some(CompiledPathRewrite::FullPath("/health".into()))
+    );
+}
+
+#[test]
+fn a_filter_type_may_appear_once_per_route() {
+    let doc = with_filters(json!([
+        { "type": "request_header_modifier", "remove": ["x-a"] },
+        { "type": "url_rewrite", "hostname": "a.internal" },
+        { "type": "request_header_modifier", "remove": ["x-b"] },
+        { "type": "url_rewrite", "hostname": "b.internal" },
+    ]));
+    let once = "each filter type may appear once per route";
+    assert_eq!(
+        compile_problems(&doc),
+        [
+            invalid(&format!("{F}/2"), once),
+            invalid(&format!("{F}/3"), once)
+        ]
+    );
+}
+
+#[test]
+fn a_name_may_appear_in_one_operation_only() {
+    let doc = with_filters(json!([
+        { "type": "request_header_modifier",
+          "set": [{ "name": "x-a", "value": "1" }, { "name": "x-b", "value": "1" }],
+          "add": [{ "name": "x-a", "value": "2" }, { "name": "x-c", "value": "2" }],
+          "remove": ["x-b", "x-c", "x-d", "x-d"] },
+        { "type": "response_header_modifier",
+          "set": [{ "name": "x-a", "value": "1" }, { "name": "x-a", "value": "2" }] },
+        { "type": "request_query_modifier",
+          "add": [{ "name": "q", "value": "1" }], "remove": ["q"] },
+    ]));
+    assert_eq!(
+        compile_problems(&doc),
+        [
+            invalid(&format!("{F}/0/add/0/name"), ONCE),
+            invalid(&format!("{F}/0/remove/0"), ONCE),
+            invalid(&format!("{F}/0/remove/1"), ONCE),
+            invalid(&format!("{F}/0/remove/3"), ONCE),
+            invalid(&format!("{F}/1/set/1/name"), ONCE),
+            invalid(&format!("{F}/2/remove/0"), ONCE),
+        ]
+    );
+}
+
+#[test]
+fn header_values_are_visible_ascii_without_edge_whitespace() {
+    for good in [
+        "",
+        "a",
+        "a b",
+        "a\tb",
+        "text/html; charset=utf-8",
+        "\"quoted\"",
+        "~!@#$%^&*()",
+    ] {
+        let doc = with_filters(json!([
+            { "type": "response_header_modifier", "set": [{ "name": "x-a", "value": good }] }
+        ]));
+        compile(&doc).unwrap_or_else(|e| panic!("{good:?}: {e}"));
+    }
+    let bad = [
+        "a\r\nx-injected: 1",
+        "a\nb",
+        "a\rb",
+        "a\u{0}b",
+        "a\u{1}b",
+        "a\u{7f}b",
+        "é",
+        "a€b",
+        " lead",
+        "trail ",
+        "tab\t",
+        "\tlead",
+        " ",
+    ];
+    for value in bad {
+        for (kind, op) in [
+            ("request_header_modifier", "set"),
+            ("request_header_modifier", "add"),
+            ("response_header_modifier", "set"),
+            ("response_header_modifier", "add"),
+        ] {
+            let doc =
+                with_filters(json!([{ "type": kind, op: [{ "name": "x-a", "value": value }] }]));
+            assert_eq!(
+                compile_problems(&doc),
+                [invalid(&format!("{F}/0/{op}/0/value"), VALUE_MESSAGE)],
+                "{kind} {op} {value:?}"
+            );
+        }
+    }
+}
+
+#[test]
+fn rewrite_path_and_hostname_rules() {
+    for good in [
+        "/",
+        "/orders",
+        "/api/v1/",
+        "/a%2Fb%3f",
+        "/a;b",
+        "/a.b/c..d",
+        "/~user/%7E",
+        "/a{b}|c^d[e]",
+    ] {
+        let doc = with_filters(json!([
+            { "type": "url_rewrite", "path": { "type": "replace_full_path", "value": good } }
+        ]));
+        compile(&doc).unwrap_or_else(|e| panic!("{good:?}: {e}"));
+    }
+    for bad in [
+        "orders",
+        "/a?b",
+        "/a#b",
+        "/a\\b",
+        "/a%zz",
+        "/a%2",
+        "/a%",
+        "/a/../b",
+        "/a/./b",
+        "/a/%2e%2E/b",
+        "/a/..;x/b",
+        "/a/..%3b/b",
+        "/a<b",
+        "/a>b",
+        "/a`b",
+        "/a b",
+        "/a\nb",
+        "/é",
+    ] {
+        let doc = with_filters(json!([
+            { "type": "url_rewrite", "path": { "type": "replace_full_path", "value": bad } }
+        ]));
+        assert_eq!(
+            compile_problems(&doc),
+            [invalid(&format!("{F}/0/path/value"), PATH_MESSAGE)],
+            "{bad:?}"
+        );
+    }
+    for (host, message) in [
+        (
+            "a.internal:8080",
+            "hostname must not include a port or be an IPv6 literal",
+        ),
+        ("*.internal", "wildcard hostnames are not supported"),
+        (
+            "bad host",
+            "hostname must be DNS labels of letters, digits and hyphens",
+        ),
+        (
+            "-a.internal",
+            "hostname must be DNS labels of letters, digits and hyphens",
+        ),
+    ] {
+        let doc = with_filters(json!([{ "type": "url_rewrite", "hostname": host }]));
+        assert_eq!(
+            compile_problems(&doc),
+            [invalid(&format!("{F}/0/hostname"), message)],
+            "{host}"
+        );
+    }
+}
+
+#[test]
+fn replace_prefix_match_needs_every_match_to_be_a_prefix() {
+    let mut doc = with_filters(json!([
+        { "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/orders" } }
+    ]));
+    compile(&doc).unwrap();
+    doc["spec"]["routes"][0]["matches"] = json!([
+        { "path": { "type": "PathPrefix", "value": "/api" }, "methods": ["GET"] },
+        { "path": { "type": "Exact", "value": "/api/health" }, "methods": ["GET"] },
+    ]);
+    assert_eq!(
+        compile_problems(&doc),
+        [invalid(
+            &format!("{F}/0/path/type"),
+            "replace_prefix_match needs every match of the route to be a PathPrefix match"
+        )]
+    );
+    doc["spec"]["routes"][0]["filters"][0]["path"]["type"] = json!("replace_full_path");
+    compile(&doc).unwrap();
+}
+
+#[test]
+fn a_modifier_may_change_at_most_16_kib() {
+    let op = |name: &str, len: usize| json!({ "name": name, "value": "v".repeat(len) });
+    // 4 x (3 + 4093) bytes is exactly 16384.
+    let at_limit = json!({
+        "type": "request_header_modifier",
+        "set": [op("x-a", 4093), op("x-b", 4093), op("x-c", 4093), op("x-d", 4093)]
+    });
+    compile(&with_filters(json!([at_limit]))).unwrap();
+    // Names of `remove` count too: the same four operations plus one byte more.
+    assert_eq!(
+        compile_problems(&with_filters(json!([{
+            "type": "response_header_modifier",
+            "set": [op("x-a", 4093), op("x-b", 4093), op("x-c", 4093), op("x-d", 4092)],
+            "remove": ["x-ee"]
+        }]))),
+        [invalid(
+            &format!("{F}/0"),
+            "header changes are too large in total"
+        )]
+    );
+    // 16 query changes of 1147 bytes are 18352 bytes.
+    let changes: Vec<Value> = (0..16)
+        .map(
+            |i| json!({ "name": format!("q{i:02}{}", "n".repeat(120)), "value": "v".repeat(1024) }),
+        )
+        .collect();
+    assert_eq!(
+        compile_problems(&with_filters(
+            json!([{ "type": "request_query_modifier", "add": changes }])
+        )),
+        [invalid(
+            &format!("{F}/0"),
+            "query changes are too large in total"
+        )]
+    );
+}
```

Patch for `crates/gateway-config/tests/parse.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/tests/parse.rs b/crates/gateway-config/tests/parse.rs
--- a/crates/gateway-config/tests/parse.rs
+++ b/crates/gateway-config/tests/parse.rs
@@ -17,6 +17,7 @@ fn all_shipped_examples_parse() {
         "gateway-lua.json",
         "gateway-health.json",
         "gateway-edge.json",
+        "gateway-versioning.json",
     ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
@@ -824,3 +825,307 @@ fn cors_bounds_are_schema_violations() {
         (codes::INVALID_VALUE, "/spec/policies/0/allow_methods/0")
     );
 }
+
+// --- E1b: route filters --------------------------------------------------------
+
+fn with_filters(filters: Value) -> Value {
+    let mut doc = common::minimal();
+    doc["spec"]["routes"][0]["filters"] = filters;
+    doc
+}
+
+fn first_filter_problems(filter: Value) -> Vec<(String, String, String)> {
+    problems(&with_filters(json!([filter])))
+}
+
+const F: &str = "/spec/routes/0/filters";
+
+#[test]
+fn filters_are_optional_and_every_shape_round_trips() {
+    let config = parse_config(&common::bytes(&common::minimal())).unwrap();
+    assert!(config.spec.routes[0].filters.is_empty());
+    assert!(
+        serde_json::to_value(&config.spec.routes[0])
+            .unwrap()
+            .get("filters")
+            .is_none(),
+        "an empty filters list is never written"
+    );
+    let filters = json!([
+        { "type": "url_rewrite", "hostname": "orders.internal",
+          "path": { "type": "replace_prefix_match", "value": "/orders" } },
+        { "type": "request_header_modifier", "set": [{ "name": "x-api-version", "value": "1" }],
+          "remove": ["x-debug"] },
+        { "type": "response_header_modifier", "set": [{ "name": "cache-control", "value": "private" }],
+          "add": [{ "name": "vary", "value": "accept" }], "remove": ["server"] },
+        { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }],
+          "remove": ["debug"] }
+    ]);
+    let config = parse_config(&common::bytes(&with_filters(filters.clone()))).unwrap();
+    assert_eq!(config.spec.routes[0].filters.len(), 4);
+    assert_eq!(
+        serde_json::to_value(&config.spec.routes[0].filters).unwrap(),
+        filters
+    );
+}
+
+#[test]
+fn unknown_types_keys_and_json_types_keep_their_pointers() {
+    let cases = [
+        (
+            json!({ "type": "redirect" }),
+            codes::INVALID_VALUE,
+            format!("{F}/0/type"),
+        ),
+        (
+            json!({ "type": 7 }),
+            codes::INVALID_VALUE,
+            format!("{F}/0/type"),
+        ),
+        (
+            json!({ "type": "url_rewrite", "hostname": "a.internal", "extra": 1 }),
+            codes::UNKNOWN_FIELD,
+            format!("{F}/0/extra"),
+        ),
+        (
+            json!({ "type": "request_header_modifier", "set": "x" }),
+            codes::INVALID_VALUE,
+            format!("{F}/0/set"),
+        ),
+        (
+            json!({ "type": "request_query_modifier", "set": [{ "name": "a", "value": 1 }] }),
+            codes::INVALID_VALUE,
+            format!("{F}/0/set/0/value"),
+        ),
+        (
+            json!({ "type": "url_rewrite", "path": { "type": "rewrite_all", "value": "/x" } }),
+            codes::INVALID_VALUE,
+            format!("{F}/0/path/type"),
+        ),
+    ];
+    for (filter, code, pointer) in cases {
+        let found = problems(&with_filters(json!([filter.clone()])));
+        assert_eq!(found.len(), 1, "{filter}: {found:?}");
+        assert_eq!(
+            (found[0].0.as_str(), found[0].1.as_str()),
+            (code, pointer.as_str()),
+            "{filter}"
+        );
+    }
+    let kinds = &problems(&with_filters(json!([{ "type": "redirect" }])))[0].2;
+    assert!(
+        kinds.contains("url_rewrite") && !kinds.contains("redirect"),
+        "{kinds}"
+    );
+}
+
+#[test]
+fn filter_counts_and_operation_bounds_are_schema_violations() {
+    let five = json!([
+        { "type": "url_rewrite", "hostname": "a.internal" },
+        { "type": "request_header_modifier", "remove": ["x-a"] },
+        { "type": "response_header_modifier", "remove": ["x-a"] },
+        { "type": "request_query_modifier", "remove": ["a"] },
+        { "type": "url_rewrite", "hostname": "b.internal" },
+    ]);
+    assert_eq!(
+        problems(&with_filters(five)),
+        [violation(F, "must contain at most 4 item(s)")]
+    );
+    assert_eq!(
+        first_filter_problems(json!({ "type": "url_rewrite" })),
+        [violation(
+            &format!("{F}/0"),
+            "must set hostname, path or both"
+        )]
+    );
+    for kind in [
+        "request_header_modifier",
+        "response_header_modifier",
+        "request_query_modifier",
+    ] {
+        assert_eq!(
+            first_filter_problems(json!({ "type": kind })),
+            [violation(
+                &format!("{F}/0"),
+                "must set at least one operation"
+            )],
+            "{kind}"
+        );
+        let many: Vec<String> = (0..17).map(|i| format!("x-n{i}")).collect();
+        assert_eq!(
+            first_filter_problems(json!({ "type": kind, "remove": many })),
+            [violation(
+                &format!("{F}/0"),
+                "must contain at most 16 operations"
+            )],
+            "{kind}"
+        );
+        // 16 operations spread over the three lists are the limit.
+        let sixteen = json!({
+            "type": kind,
+            "set": (0..6).map(|i| json!({ "name": format!("x-s{i}"), "value": "v" })).collect::<Vec<_>>(),
+            "add": (0..5).map(|i| json!({ "name": format!("x-a{i}"), "value": "v" })).collect::<Vec<_>>(),
+            "remove": (0..5).map(|i| format!("x-r{i}")).collect::<Vec<_>>(),
+        });
+        parse_config(&common::bytes(&with_filters(json!([sixteen])))).unwrap();
+    }
+}
+
+#[test]
+fn header_names_are_lowercase_tokens_and_never_protected() {
+    let managed = "is managed by the gateway and cannot be modified";
+    let lowercase = "must be a lowercase HTTP header name";
+    for name in gateway_config::PROTECTED_REQUEST_HEADERS
+        .into_iter()
+        .chain(["x-forwarded-for", "x-forwarded-whatever"])
+    {
+        assert_eq!(
+            first_filter_problems(json!({
+                "type": "request_header_modifier",
+                "set": [{ "name": name, "value": "v" }]
+            })),
+            [violation(&format!("{F}/0/set/0/name"), managed)],
+            "{name}"
+        );
+    }
+    assert_eq!(
+        first_filter_problems(
+            json!({ "type": "request_header_modifier", "remove": ["x-ok", "cookie"] })
+        ),
+        [violation(&format!("{F}/0/remove/1"), managed)]
+    );
+    assert_eq!(
+        first_filter_problems(json!({
+            "type": "request_header_modifier",
+            "add": [{ "name": "X-Api-Version", "value": "1" }, { "name": "", "value": "1" }]
+        })),
+        [
+            violation(&format!("{F}/0/add/0/name"), lowercase),
+            violation(&format!("{F}/0/add/1/name"), lowercase),
+        ]
+    );
+    for name in gateway_config::PROTECTED_RESPONSE_HEADERS
+        .into_iter()
+        .chain(["access-control-allow-origin", "access-control-x"])
+    {
+        assert_eq!(
+            first_filter_problems(json!({ "type": "response_header_modifier", "remove": [name] })),
+            [violation(&format!("{F}/0/remove/0"), managed)],
+            "{name}"
+        );
+    }
+    // Direction matters: credentials are the gateway's on requests only, CORS on responses only.
+    for (kind, name) in [
+        ("response_header_modifier", "authorization"),
+        ("response_header_modifier", "set-cookie"),
+        ("response_header_modifier", "vary"),
+        ("response_header_modifier", "cache-control"),
+        ("response_header_modifier", "server"),
+        ("request_header_modifier", "access-control-request-method"),
+        ("request_header_modifier", "x-api-version"),
+    ] {
+        parse_config(&common::bytes(&with_filters(json!([
+            { "type": kind, "set": [{ "name": name, "value": "v" }] }
+        ]))))
+        .unwrap_or_else(|e| panic!("{kind} {name}: {e}"));
+    }
+}
+
+#[test]
+fn value_and_query_bounds_and_characters_are_schema_violations() {
+    let long = "v".repeat(4097);
+    assert_eq!(
+        first_filter_problems(json!({
+            "type": "response_header_modifier", "set": [{ "name": "x-a", "value": long }]
+        })),
+        [violation(
+            &format!("{F}/0/set/0/value"),
+            "length must be between 0 and 4096"
+        )]
+    );
+    let name = "n".repeat(129);
+    let value = "v".repeat(1025);
+    assert_eq!(
+        first_filter_problems(json!({
+            "type": "request_query_modifier",
+            "set": [{ "name": name, "value": value }],
+            "remove": [""]
+        })),
+        [
+            violation(
+                &format!("{F}/0/set/0/name"),
+                "length must be between 1 and 128"
+            ),
+            violation(
+                &format!("{F}/0/set/0/value"),
+                "length must be between 0 and 1024"
+            ),
+            violation(
+                &format!("{F}/0/remove/0"),
+                "length must be between 1 and 128"
+            ),
+        ]
+    );
+    let bad_name =
+        "must be a percent-encoded query name: visible ASCII without &, =, #, \", < or >";
+    let bad_value = "must be a percent-encoded query value: visible ASCII without &, #, \", < or >";
+    for bad in [
+        "a&b", "a=b", "a b", "a#b", "a\"b", "a<b", "a>b", "ünï", "a\tb",
+    ] {
+        assert_eq!(
+            first_filter_problems(json!({
+                "type": "request_query_modifier", "add": [{ "name": bad, "value": "v" }]
+            })),
+            [violation(&format!("{F}/0/add/0/name"), bad_name)],
+            "{bad:?}"
+        );
+    }
+    for bad in ["a&b", "a b", "a#b", "a\"b", "a<b", "a>b", "ünï", "a\nb"] {
+        assert_eq!(
+            first_filter_problems(json!({
+                "type": "request_query_modifier", "set": [{ "name": "q", "value": bad }]
+            })),
+            [violation(&format!("{F}/0/set/0/value"), bad_value)],
+            "{bad:?}"
+        );
+    }
+    // `=`, `%`, `?`, `[` and the other query characters of RFC 3986 are fine in a value.
+    parse_config(&common::bytes(&with_filters(json!([{
+        "type": "request_query_modifier",
+        "set": [{ "name": "a%62", "value": "x=1%2Fy?z[0]" }],
+        "add": [{ "name": "empty", "value": "" }]
+    }]))))
+    .unwrap();
+}
+
+#[test]
+fn url_rewrite_lengths_are_schema_violations() {
+    let path = |value: String| json!({ "type": "url_rewrite", "path": { "type": "replace_full_path", "value": value } });
+    assert_eq!(
+        first_filter_problems(path(String::new())),
+        [violation(
+            &format!("{F}/0/path/value"),
+            "length must be between 1 and 1024"
+        )]
+    );
+    assert_eq!(
+        first_filter_problems(path(format!("/{}", "a".repeat(1024)))),
+        [violation(
+            &format!("{F}/0/path/value"),
+            "length must be between 1 and 1024"
+        )]
+    );
+    assert_eq!(
+        first_filter_problems(json!({ "type": "url_rewrite", "hostname": "h".repeat(256) })),
+        [violation(
+            &format!("{F}/0/hostname"),
+            "length must be between 1 and 255"
+        )]
+    );
+    parse_config(&common::bytes(&with_filters(json!([path(format!(
+        "/{}",
+        "a".repeat(1023)
+    ))]))))
+    .unwrap();
+}
```

Create `crates/gateway-config/tests/path.rs`:

```rust
use gateway_config::has_dot_segment;

#[test]
fn detects_literal_and_encoded_dot_segments() {
    for path in [
        "/api/../admin",
        "/api/./x",
        "/api/..",
        "/..",
        "/api/%2e%2e/x",
        "/api/%2E%2E/x",
        "/api/.%2e/x",
        "/api/%2E./x",
        "/api/%2e/x",
        "/api/x/%2e%2E",
        "/api/..;/admin",
        "/api/..;jsessionid=x/admin",
        "/api/.;x/y",
        "/api/%2e%2e;x/admin",
        "/api/..%3b/admin",
        "/api/..%3B/admin",
        "/api/x/..;",
    ] {
        assert!(has_dot_segment(path), "{path}");
    }
}

#[test]
fn accepts_paths_without_dot_segments() {
    for path in [
        "/",
        "/api",
        "/api/x.y",
        "/api/.hidden",
        "/api/..x",
        "/api/x..",
        "/api/...",
        "/api/%2e%2e%2e",
        "/api/a%2Fb/%7euser",
        "/api//double//slash",
        "/api/%2",
        "/api/é/%2ex",
        "/api/a;b/c",
        "/api/;/x",
        "/api/...;x",
        "/api/x..;y",
        "/api/%3b../x",
    ] {
        assert!(!has_dot_segment(path), "{path}");
    }
}
```

Create `crates/gateway-config/tests/protected.rs`:

```rust
use gateway_config::{
    PROTECTED_REQUEST_HEADERS, PROTECTED_RESPONSE_HEADERS, is_protected_request_header,
    is_protected_response_header,
};
use serde_json::Value;

fn schema() -> Value {
    let path = format!(
        "{}/../../contracts/config/native-v1alpha1.schema.json",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

#[test]
fn the_response_list_and_every_access_control_header_are_protected_in_any_case() {
    assert_eq!(PROTECTED_RESPONSE_HEADERS.len(), 9);
    for name in PROTECTED_RESPONSE_HEADERS {
        assert!(is_protected_response_header(name), "{name}");
        assert!(
            is_protected_response_header(&name.to_ascii_uppercase()),
            "{name}"
        );
    }
    assert!(is_protected_response_header("Access-Control-Allow-Origin"));
    assert!(is_protected_response_header("access-control-anything"));
    for name in [
        "vary",
        "set-cookie",
        "cache-control",
        "server",
        "authorization",
        "cookie",
        "x-api-version",
    ] {
        assert!(!is_protected_response_header(name), "{name}");
    }
}

#[test]
fn the_two_lists_differ_by_direction() {
    for name in [
        "authorization",
        "proxy-authorization",
        "cookie",
        "host",
        "expect",
        "forwarded",
        "x-real-ip",
    ] {
        assert!(is_protected_request_header(name), "{name}");
        assert!(!is_protected_response_header(name), "{name}");
    }
    assert!(is_protected_request_header("x-forwarded-proto"));
    assert!(!is_protected_request_header("access-control-allow-origin"));
}

#[test]
fn the_schema_names_exactly_the_protected_lists() {
    let schema = schema();
    let enum_of = |def: &str| -> Vec<String> {
        schema["$defs"][def]["not"]["enum"]
            .as_array()
            .unwrap_or_else(|| panic!("{def} has no not.enum"))
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect()
    };
    assert_eq!(enum_of("requestHeaderName"), PROTECTED_REQUEST_HEADERS);
    assert_eq!(enum_of("responseHeaderName"), PROTECTED_RESPONSE_HEADERS);
    let pattern = |def: &str| {
        schema["$defs"][def]["pattern"]
            .as_str()
            .unwrap()
            .to_string()
    };
    assert!(pattern("requestHeaderName").starts_with("^(?!x-forwarded-)"));
    assert!(pattern("responseHeaderName").starts_with("^(?!access-control-)"));
}
```

Patch for `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -1137,9 +1137,9 @@ fn next_request_id() -> String {
 mod tests {
     use super::{
         H1_HEAD_READ_CONTEXT, RequestCtx, RetryFacts, admit, classify, declares_body,
-        failure_outcome, has_dot_segment, head_outcome, is_stream_request, no_response_head_bytes,
-        passive_failure, replayable_request, sanitize_forwarding_headers, stale_reuse_retry,
-        stale_signal, tls_sni_is_valid, upload_unfinished,
+        failure_outcome, head_outcome, is_stream_request, no_response_head_bytes, passive_failure,
+        replayable_request, sanitize_forwarding_headers, stale_reuse_retry, stale_signal,
+        tls_sni_is_valid, upload_unfinished,
     };
     use crate::health::{Cause, PassiveOutcome};
     use crate::limits::InFlight;
@@ -1475,56 +1475,6 @@ mod tests {
         assert!(tls_sni_is_valid(false, ""));
     }
 
-    #[test]
-    fn detects_literal_and_encoded_dot_segments() {
-        for path in [
-            "/api/../admin",
-            "/api/./x",
-            "/api/..",
-            "/..",
-            "/api/%2e%2e/x",
-            "/api/%2E%2E/x",
-            "/api/.%2e/x",
-            "/api/%2E./x",
-            "/api/%2e/x",
-            "/api/x/%2e%2E",
-            "/api/..;/admin",
-            "/api/..;jsessionid=x/admin",
-            "/api/.;x/y",
-            "/api/%2e%2e;x/admin",
-            "/api/..%3b/admin",
-            "/api/..%3B/admin",
-            "/api/x/..;",
-        ] {
-            assert!(has_dot_segment(path), "{path}");
-        }
-    }
-
-    #[test]
-    fn accepts_paths_without_dot_segments() {
-        for path in [
-            "/",
-            "/api",
-            "/api/x.y",
-            "/api/.hidden",
-            "/api/..x",
-            "/api/x..",
-            "/api/...",
-            "/api/%2e%2e%2e",
-            "/api/a%2Fb/%7euser",
-            "/api//double//slash",
-            "/api/%2",
-            "/api/é/%2ex",
-            "/api/a;b/c",
-            "/api/;/x",
-            "/api/...;x",
-            "/api/x..;y",
-            "/api/%3b../x",
-        ] {
-            assert!(!has_dot_segment(path), "{path}");
-        }
-    }
-
     #[test]
     fn forwarding_headers_are_replaced_by_the_peer_ip() {
         let mut request = RequestHeader::build("GET", b"/", None).unwrap();
```

Patch for `crates/gateway-runtime/tests/runtime.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/tests/runtime.rs b/crates/gateway-runtime/tests/runtime.rs
--- a/crates/gateway-runtime/tests/runtime.rs
+++ b/crates/gateway-runtime/tests/runtime.rs
@@ -36,6 +36,7 @@ fn every_example_is_servable() {
         "gateway-lua.json",
         "gateway-health.json",
         "gateway-edge.json",
+        "gateway-versioning.json",
     ] {
         let unavailable = unavailable_capabilities(&compile(&example(name)));
         assert!(
```

- [ ] **Step 2: Run them and watch them fail**

```bash
cargo test --locked -j 4 -p gateway-config
```

Expected:

```text
error[E0432]: unresolved import `gateway_config::has_dot_segment`
error: could not compile `gateway-config` (test "path") due to 1 previous error
error[E0432]: unresolved imports `gateway_config::PROTECTED_RESPONSE_HEADERS`, `gateway_config::is_protected_response_header`
error: could not compile `gateway-config` (test "protected") due to 1 previous error
error[E0425]: cannot find value `PROTECTED_RESPONSE_HEADERS` in crate `gateway_config`
error[E0609]: no field `filters` on type `Route`
error: could not compile `gateway-config` (test "parse") due to 4 previous errors
```

```bash
(cd apps/web-console && pnpm vitest run src/schema)
```

Expected:

```text
FAIL src/schema/schemaCheck.test.ts
Test Files  1 failed (1)
Tests  5 failed | 15 passed (20)
```

- [ ] **Step 3: Implement**

Patch for `apps/web-console/scripts/gen-types.mjs` (apply with `git apply`):

```diff
diff --git a/apps/web-console/scripts/gen-types.mjs b/apps/web-console/scripts/gen-types.mjs
--- a/apps/web-console/scripts/gen-types.mjs
+++ b/apps/web-console/scripts/gen-types.mjs
@@ -39,6 +39,27 @@ defs.route.properties.matches.items.title = 'RouteMatch';
 defs.route.properties.matches.items.properties.path.title = 'PathMatch';
 defs.route.properties.matches.items.properties.headers.items.title = 'HeaderMatch';
 defs.route.properties.matches.items.properties.query_params.items.title = 'QueryParamMatch';
+defs.routeFilter.title = 'RouteFilter';
+// A filter is a oneOf; each branch needs a name of its own. "Some operation is present" is an
+// anyOf of required clauses, enforced by Ajv and Rust and left out of the generated types, like
+// the health and ip_access ones above.
+const filterBranches = defs.routeFilter.oneOf;
+filterBranches[0].title = 'UrlRewriteFilter';
+filterBranches[0].properties.path.title = 'PathRewrite';
+filterBranches[1].title = 'RequestHeaderModifier';
+filterBranches[2].title = 'ResponseHeaderModifier';
+filterBranches[3].title = 'QueryModifier';
+for (const branch of filterBranches) delete branch.anyOf;
+// maxItems would make json-schema-to-typescript write every length from 0 to 16 as a tuple.
+// Ajv (schemaCheck.ts) and Rust enforce the bounds; the types use plain arrays.
+delete defs.route.properties.filters.maxItems;
+for (const branch of filterBranches.slice(1)) {
+  for (const list of ['set', 'add', 'remove']) delete branch.properties[list].maxItems;
+}
+defs.requestHeaderChange.title = 'RequestHeaderChange';
+defs.responseHeaderChange.title = 'ResponseHeaderChange';
+defs.queryChange.title = 'QueryChange';
+defs.headerValue.title = 'HeaderValue';
 defs.route.properties.action.title = 'ForwardAction';
 defs.route.properties.action.properties.backend_refs.items.title = 'BackendRef';
 
```

Patch for `apps/web-console/src/contract/native-config.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/contract/native-config.ts b/apps/web-console/src/contract/native-config.ts
--- a/apps/web-console/src/contract/native-config.ts
+++ b/apps/web-console/src/contract/native-config.ts
@@ -22,6 +22,37 @@ export type BackendTls = {
   server_name?: string;
   ca_file?: string;
 };
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "routeFilter".
+ */
+export type RouteFilter =
+  UrlRewriteFilter | RequestHeaderModifier | ResponseHeaderModifier | QueryModifier;
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "requestHeaderName".
+ */
+export type RequestHeaderName = string;
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "headerValue".
+ */
+export type HeaderValue = string;
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "responseHeaderName".
+ */
+export type ResponseHeaderName = string;
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "queryName".
+ */
+export type QueryName = string;
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "queryValue".
+ */
+export type QueryValue = string;
 /**
  * This interface was referenced by `GatewayConfig`'s JSON-Schema
  * via the `definition` "policy".
@@ -138,6 +169,7 @@ export interface Route {
   plugin_ids: string[];
   total_timeout_ms?: number;
   max_body_bytes?: number;
+  filters?: RouteFilter[];
 }
 export interface RouteMatch {
   path: PathMatch;
@@ -167,6 +199,57 @@ export interface BackendRef {
   backend_id: string;
   weight: number;
 }
+export interface UrlRewriteFilter {
+  type: 'url_rewrite';
+  hostname?: string;
+  path?: PathRewrite;
+}
+export interface PathRewrite {
+  type: 'replace_prefix_match' | 'replace_full_path';
+  value: string;
+}
+export interface RequestHeaderModifier {
+  type: 'request_header_modifier';
+  set?: RequestHeaderChange[];
+  add?: RequestHeaderChange[];
+  remove?: RequestHeaderName[];
+}
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "requestHeaderChange".
+ */
+export interface RequestHeaderChange {
+  name: RequestHeaderName;
+  value: HeaderValue;
+}
+export interface ResponseHeaderModifier {
+  type: 'response_header_modifier';
+  set?: ResponseHeaderChange[];
+  add?: ResponseHeaderChange[];
+  remove?: ResponseHeaderName[];
+}
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "responseHeaderChange".
+ */
+export interface ResponseHeaderChange {
+  name: ResponseHeaderName;
+  value: HeaderValue;
+}
+export interface QueryModifier {
+  type: 'request_query_modifier';
+  set?: QueryChange[];
+  add?: QueryChange[];
+  remove?: QueryName[];
+}
+/**
+ * This interface was referenced by `GatewayConfig`'s JSON-Schema
+ * via the `definition` "queryChange".
+ */
+export interface QueryChange {
+  name: QueryName;
+  value: QueryValue;
+}
 export interface LocalRateLimitPolicy {
   id: string;
   kind: 'local_rate_limit';
```

Patch for `apps/web-console/src/schema/schemaCheck.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/schema/schemaCheck.ts b/apps/web-console/src/schema/schemaCheck.ts
--- a/apps/web-console/src/schema/schemaCheck.ts
+++ b/apps/web-console/src/schema/schemaCheck.ts
@@ -15,16 +15,36 @@ export interface SchemaIssue {
 const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false });
 const validate = ajv.compile(schema);
 
-// `$defs/policy` refers to `$defs/cidr` and `$defs/headerName` (E1a), so Ajv compiles it as its own
-// function and reports its paths from that schema's root (`#/oneOf/N/...`); `#/$defs/policy/oneOf/N/...`
-// is the form of an inlined policy schema.
-const POLICY_BRANCH = /^#(?:\/\$defs\/policy)?\/oneOf\/(\d+)\//;
+// `$defs/policy` refers to `$defs/cidr` and `$defs/headerName` (E1a), and `$defs/routeFilter` to the
+// header, query and change defs (E1b), so Ajv compiles each as its own function and reports its paths
+// from that schema's root (`#/oneOf/N/...`); `#/$defs/policy/oneOf/N/...` is the form of an inlined
+// schema. Both oneOf lists therefore look alike and `oneOfKind` tells them apart by the instance path.
+const ONE_OF_BRANCH = /^#(?:\/\$defs\/(?:policy|routeFilter))?\/oneOf\/(\d+)\//;
 export const POLICY_KINDS = ['local_rate_limit', 'jwt', 'ip_access', 'cors'] as const;
-/** The `ip_access` branch's "allow, deny or both" anyOf: its clauses are reported once, as the anyOf. */
-const IP_ACCESS_ANY_OF = /^#(?:\/\$defs\/policy)?\/oneOf\/2\/anyOf(\/|$)/;
+export const FILTER_TYPES = [
+  'url_rewrite',
+  'request_header_modifier',
+  'response_header_modifier',
+  'request_query_modifier',
+] as const;
+/** The `anyOf` of "allow, deny or both" (ip_access) and "something to do" (filters): clauses are reported once, as the anyOf. */
+const ANY_OF = /^#(?:\/\$defs\/(?:policy|routeFilter))?\/oneOf\/(\d+)\/anyOf(\/|$)/;
 /** Address list entries (`$defs/cidr`) and header-name list entries (`$defs/headerName`). */
 const CIDR_ENTRY = /\/(allow|deny|trusted_proxies)\/\d+$/;
 const HEADER_ENTRY = /\/(allow_headers|expose_headers)\/\d+$/;
+/** Names in a filter: `/set/N/name`, `/add/N/name` and `/remove/N`; values: `/set/N/value`, `/add/N/value`. */
+const FILTER_NAME = /^\/spec\/routes\/\d+\/filters\/\d+\/(?:(?:set|add)\/\d+\/name|remove\/\d+)$/;
+const FILTER_VALUE = /^\/spec\/routes\/\d+\/filters\/\d+\/(?:set|add)\/\d+\/value$/;
+
+type OneOfKind = { list: 'policy' | 'filter'; resource: string };
+
+/** Which oneOf an error belongs to, and the pointer of the policy or filter it is about. */
+function oneOfKind(instancePath: string): OneOfKind | undefined {
+  const parts = instancePath.split('/');
+  if (parts[2] === 'policies') return { list: 'policy', resource: parts.slice(0, 4).join('/') };
+  if (parts[2] === 'routes' && parts[4] === 'filters') return { list: 'filter', resource: parts.slice(0, 6).join('/') };
+  return undefined;
+}
 
 /** The value at an RFC 6901 pointer, or undefined when the path does not exist. */
 export function valueAt(document: unknown, pointer: string): unknown {
@@ -39,18 +59,67 @@ export function valueAt(document: unknown, pointer: string): unknown {
     );
 }
 
-/** Policies are a oneOf; keep only errors from the branch that matches the policy's `kind`. */
+/** The defs a filter's names and values are checked against, by filter type; every other filter def is noise. */
+const FILTER_DEFS: Record<(typeof FILTER_TYPES)[number], readonly string[]> = {
+  url_rewrite: [],
+  request_header_modifier: ['requestHeaderName', 'headerValue'],
+  response_header_modifier: ['responseHeaderName', 'headerValue'],
+  request_query_modifier: ['queryName', 'queryValue'],
+};
+const FILTER_DEF = /^#\/\$defs\/(requestHeaderName|responseHeaderName|headerValue|queryName|queryValue)\//;
+
+/**
+ * Policies (by `kind`) and route filters (by `type`) are oneOf lists; keep only errors from the
+ * branch that matches the item's discriminator. A filter's name and value defs are compiled on
+ * their own, so their errors carry no branch: they are kept when the filter's type uses the def.
+ */
 function relevant(error: ErrorObject, document: unknown): boolean {
-  const branch = POLICY_BRANCH.exec(error.schemaPath);
-  if (!branch) return true;
-  const policyPointer = error.instancePath.split('/').slice(0, 4).join('/');
-  const kind = (valueAt(document, policyPointer) as { kind?: unknown } | undefined)?.kind;
-  const index = POLICY_KINDS.indexOf(kind as (typeof POLICY_KINDS)[number]);
+  const where = oneOfKind(error.instancePath);
+  const def = FILTER_DEF.exec(error.schemaPath);
+  if (def && where?.list === 'filter') {
+    const type = (valueAt(document, where.resource) as { type?: string } | undefined)?.type;
+    return !(type! in FILTER_DEFS) || FILTER_DEFS[type as keyof typeof FILTER_DEFS].includes(def[1]!);
+  }
+  const branch = ONE_OF_BRANCH.exec(error.schemaPath);
+  if (!branch || !where) return true;
+  const item = valueAt(document, where.resource) as { kind?: unknown; type?: unknown } | undefined;
+  const index =
+    where.list === 'policy'
+      ? POLICY_KINDS.indexOf(item?.kind as (typeof POLICY_KINDS)[number])
+      : FILTER_TYPES.indexOf(item?.type as (typeof FILTER_TYPES)[number]);
   return index === -1 || index === Number(branch[1]);
 }
 
-function describe(error: ErrorObject): SchemaIssue {
+const MANAGED = 'This header is managed by the gateway and cannot be changed here.';
+
+function describe(error: ErrorObject, document: unknown): SchemaIssue {
   const { keyword, params, instancePath } = error;
+  if (FILTER_NAME.test(instancePath) && (keyword === 'pattern' || keyword === 'not')) {
+    const value = String(valueAt(document, instancePath));
+    const filterType = (valueAt(document, instancePath.split('/').slice(0, 6).join('/')) as { type?: string }).type;
+    const query = filterType === 'request_query_modifier';
+    const owned = keyword === 'not' || value.startsWith('x-forwarded-') || value.startsWith('access-control-');
+    return {
+      code: `schema.${keyword}`,
+      pointer: instancePath,
+      message: query
+        ? 'Must be visible ASCII without &, =, #, ", < or >.'
+        : owned
+          ? MANAGED
+          : 'Must be a lowercase HTTP header name.',
+    };
+  }
+  if (FILTER_VALUE.test(instancePath) && keyword === 'pattern') {
+    const filterType = (valueAt(document, instancePath.split('/').slice(0, 6).join('/')) as { type?: string }).type;
+    return {
+      code: 'schema.pattern',
+      pointer: instancePath,
+      message:
+        filterType === 'request_query_modifier'
+          ? 'Must be visible ASCII without &, #, ", < or >.'
+          : 'Must be visible ASCII, space or tab, without spaces at either end.',
+    };
+  }
   if (CIDR_ENTRY.test(instancePath) && ['pattern', 'minLength', 'maxLength'].includes(keyword)) {
     return {
       code: `schema.${keyword}`,
@@ -90,10 +159,21 @@ function describe(error: ErrorObject): SchemaIssue {
       const limit = (params as { limit: number }).limit;
       return { code: 'schema.max_items', pointer: instancePath, message: `Remove items: at most ${limit}.` };
     }
-    case 'anyOf':
-      return IP_ACCESS_ANY_OF.test(error.schemaPath)
-        ? { code: 'schema.anyOf', pointer: instancePath, message: 'Add at least one range to Allow or Deny.' }
-        : { code: 'schema.anyOf', pointer: instancePath, message: `Value ${error.message ?? 'is invalid'}.` };
+    case 'anyOf': {
+      const branch = ANY_OF.exec(error.schemaPath);
+      const list = oneOfKind(instancePath)?.list;
+      if (branch && list === 'policy') {
+        return { code: 'schema.anyOf', pointer: instancePath, message: 'Add at least one range to Allow or Deny.' };
+      }
+      if (branch && list === 'filter') {
+        return {
+          code: 'schema.anyOf',
+          pointer: instancePath,
+          message: branch[1] === '0' ? 'Set the upstream host, the path or both.' : 'Add at least one change.',
+        };
+      }
+      return { code: 'schema.anyOf', pointer: instancePath, message: `Value ${error.message ?? 'is invalid'}.` };
+    }
     case 'pattern':
       return {
         code: 'schema.pattern',
@@ -116,8 +196,8 @@ export function checkSchema(document: unknown): SchemaIssue[] {
   const issues: SchemaIssue[] = [];
   for (const error of validate.errors ?? []) {
     if (error.keyword === 'oneOf' || error.keyword === 'if' || !relevant(error, document)) continue;
-    if (error.keyword !== 'anyOf' && IP_ACCESS_ANY_OF.test(error.schemaPath)) continue;
-    const issue = describe(error);
+    if (error.keyword !== 'anyOf' && ANY_OF.test(error.schemaPath) && oneOfKind(error.instancePath)) continue;
+    const issue = describe(error, document);
     const key = `${issue.pointer}|${issue.code}`;
     if (!seen.has(key)) {
       seen.add(key);
```

Patch for `contracts/config/native-v1alpha1.schema.json` (apply with `git apply`):

```diff
diff --git a/contracts/config/native-v1alpha1.schema.json b/contracts/config/native-v1alpha1.schema.json
--- a/contracts/config/native-v1alpha1.schema.json
+++ b/contracts/config/native-v1alpha1.schema.json
@@ -695,6 +695,13 @@
           "type": "integer",
           "minimum": 0,
           "maximum": 1073741824
+        },
+        "filters": {
+          "type": "array",
+          "items": {
+            "$ref": "#/$defs/routeFilter"
+          },
+          "maxItems": 4
         }
       },
       "required": [
@@ -987,6 +994,317 @@
     "headerName": {
       "type": "string",
       "pattern": "^[a-z0-9!#$%&'*+.^_`|~-]{1,128}$"
+    },
+    "requestHeaderName": {
+      "type": "string",
+      "pattern": "^(?!x-forwarded-)[a-z0-9!#$%&'*+.^_`|~-]{1,128}$",
+      "not": {
+        "enum": [
+          "host",
+          "content-length",
+          "transfer-encoding",
+          "connection",
+          "keep-alive",
+          "proxy-connection",
+          "te",
+          "trailer",
+          "upgrade",
+          "expect",
+          "authorization",
+          "proxy-authorization",
+          "cookie",
+          "forwarded",
+          "x-real-ip",
+          "x-request-id"
+        ]
+      }
+    },
+    "responseHeaderName": {
+      "type": "string",
+      "pattern": "^(?!access-control-)[a-z0-9!#$%&'*+.^_`|~-]{1,128}$",
+      "not": {
+        "enum": [
+          "content-length",
+          "transfer-encoding",
+          "connection",
+          "keep-alive",
+          "proxy-connection",
+          "te",
+          "trailer",
+          "upgrade",
+          "x-request-id"
+        ]
+      }
+    },
+    "headerValue": {
+      "type": "string",
+      "maxLength": 4096,
+      "pattern": "^(?:[\\x21-\\x7e](?:[\\x09\\x20-\\x7e]*[\\x21-\\x7e])?)?$"
+    },
+    "queryName": {
+      "type": "string",
+      "minLength": 1,
+      "maxLength": 128,
+      "pattern": "^(?:(?![&=#\"<>])[\\x21-\\x7e])*$"
+    },
+    "queryValue": {
+      "type": "string",
+      "minLength": 0,
+      "maxLength": 1024,
+      "pattern": "^(?:(?![&#\"<>])[\\x21-\\x7e])*$"
+    },
+    "requestHeaderChange": {
+      "type": "object",
+      "properties": {
+        "name": {
+          "$ref": "#/$defs/requestHeaderName"
+        },
+        "value": {
+          "$ref": "#/$defs/headerValue"
+        }
+      },
+      "required": [
+        "name",
+        "value"
+      ],
+      "additionalProperties": false
+    },
+    "responseHeaderChange": {
+      "type": "object",
+      "properties": {
+        "name": {
+          "$ref": "#/$defs/responseHeaderName"
+        },
+        "value": {
+          "$ref": "#/$defs/headerValue"
+        }
+      },
+      "required": [
+        "name",
+        "value"
+      ],
+      "additionalProperties": false
+    },
+    "queryChange": {
+      "type": "object",
+      "properties": {
+        "name": {
+          "$ref": "#/$defs/queryName"
+        },
+        "value": {
+          "$ref": "#/$defs/queryValue"
+        }
+      },
+      "required": [
+        "name",
+        "value"
+      ],
+      "additionalProperties": false
+    },
+    "routeFilter": {
+      "oneOf": [
+        {
+          "type": "object",
+          "properties": {
+            "type": {
+              "const": "url_rewrite"
+            },
+            "hostname": {
+              "type": "string",
+              "minLength": 1,
+              "maxLength": 255
+            },
+            "path": {
+              "type": "object",
+              "properties": {
+                "type": {
+                  "enum": [
+                    "replace_prefix_match",
+                    "replace_full_path"
+                  ]
+                },
+                "value": {
+                  "type": "string",
+                  "minLength": 1,
+                  "maxLength": 1024,
+                  "pattern": "^/"
+                }
+              },
+              "required": [
+                "type",
+                "value"
+              ],
+              "additionalProperties": false
+            }
+          },
+          "required": [
+            "type"
+          ],
+          "additionalProperties": false,
+          "anyOf": [
+            {
+              "required": [
+                "hostname"
+              ]
+            },
+            {
+              "required": [
+                "path"
+              ]
+            }
+          ]
+        },
+        {
+          "type": "object",
+          "properties": {
+            "type": {
+              "const": "request_header_modifier"
+            },
+            "set": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/requestHeaderChange"
+              },
+              "maxItems": 16
+            },
+            "add": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/requestHeaderChange"
+              },
+              "maxItems": 16
+            },
+            "remove": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/requestHeaderName"
+              },
+              "maxItems": 16
+            }
+          },
+          "required": [
+            "type"
+          ],
+          "additionalProperties": false,
+          "anyOf": [
+            {
+              "required": [
+                "set"
+              ]
+            },
+            {
+              "required": [
+                "add"
+              ]
+            },
+            {
+              "required": [
+                "remove"
+              ]
+            }
+          ]
+        },
+        {
+          "type": "object",
+          "properties": {
+            "type": {
+              "const": "response_header_modifier"
+            },
+            "set": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/responseHeaderChange"
+              },
+              "maxItems": 16
+            },
+            "add": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/responseHeaderChange"
+              },
+              "maxItems": 16
+            },
+            "remove": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/responseHeaderName"
+              },
+              "maxItems": 16
+            }
+          },
+          "required": [
+            "type"
+          ],
+          "additionalProperties": false,
+          "anyOf": [
+            {
+              "required": [
+                "set"
+              ]
+            },
+            {
+              "required": [
+                "add"
+              ]
+            },
+            {
+              "required": [
+                "remove"
+              ]
+            }
+          ]
+        },
+        {
+          "type": "object",
+          "properties": {
+            "type": {
+              "const": "request_query_modifier"
+            },
+            "set": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/queryChange"
+              },
+              "maxItems": 16
+            },
+            "add": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/queryChange"
+              },
+              "maxItems": 16
+            },
+            "remove": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/queryName"
+              },
+              "maxItems": 16
+            }
+          },
+          "required": [
+            "type"
+          ],
+          "additionalProperties": false,
+          "anyOf": [
+            {
+              "required": [
+                "set"
+              ]
+            },
+            {
+              "required": [
+                "add"
+              ]
+            },
+            {
+              "required": [
+                "remove"
+              ]
+            }
+          ]
+        }
+      ]
     }
   }
 }
```

Patch for `crates/gateway-config/src/compile.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/compile.rs b/crates/gateway-config/src/compile.rs
--- a/crates/gateway-config/src/compile.rs
+++ b/crates/gateway-config/src/compile.rs
@@ -8,6 +8,7 @@ use std::sync::Arc;
 use crate::cidr::{Cidr, CidrSet};
 use crate::cors::{CompiledCors, compile_cors};
 use crate::error::{ConfigError, Problem, codes};
+use crate::filters::{CompiledFilters, compile_filters};
 use crate::model::*;
 
 /// Inputs that change how a configuration compiles. Standalone file mode is
@@ -176,6 +177,8 @@ pub struct CompiledRoute {
     pub ip_access: Vec<Arc<CompiledIpAccess>>,
     /// The route's `cors` policy (at most one).
     pub cors: Option<Arc<CompiledCors>>,
+    /// `None` when the route has no `filters` (E1b).
+    pub filters: Option<CompiledFilters>,
 }
 
 #[derive(Debug, Clone, PartialEq, Eq)]
@@ -435,6 +438,7 @@ pub fn compile_config(
                 .filter_map(|id| ip_policies.get(id).cloned())
                 .collect(),
             cors: dedup_ids(&r.policy_ids).find_map(|id| cors_policies.get(id).cloned()),
+            filters: compile_filters(r, &p, &mut problems),
         });
     }
 
```

Create `crates/gateway-config/src/filters.rs`:

```rust
//! Route `filters` (E1b): the compiled form and the check-time rules that
//! `structure.rs` (shapes and bounds) leaves to semantic compilation.
//!
//! A filter cannot fail at runtime: everything that could make the
//! effective request invalid is refused here, at check time.

use std::collections::HashSet;

use crate::compile::normalise_route_hostname;
use crate::error::{Problem, codes};
use crate::model::{
    HeaderModifier, NameValue, PathMatchType, PathRewrite, PathRewriteType, QueryModifier, Route,
    RouteFilter, UrlRewrite,
};
use crate::path::has_dot_segment;

/// Names and values of one modifier may add up to this many bytes (the
/// Lua `MAX_MUTATION_BYTES` bound).
pub const MAX_MODIFIER_BYTES: usize = 16 * 1024;

/// The compiled `filters` of one route; every field is `None` when the
/// route has no filter of that type.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct CompiledFilters {
    pub rewrite: Option<CompiledRewrite>,
    pub request_headers: Option<Operations>,
    pub response_headers: Option<Operations>,
    pub query: Option<Operations>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledRewrite {
    /// Lowercase, no port, no trailing dot.
    pub hostname: Option<String>,
    pub path: Option<CompiledPathRewrite>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompiledPathRewrite {
    /// `replace_prefix_match`: the value without its trailing slashes
    /// (`head`, empty for `/`), to put in front of the unmatched rest.
    Prefix(String),
    /// `replace_full_path`: the value.
    FullPath(String),
}

/// The `set`, `add` and `remove` operations of one modifier. Header names
/// are lowercase; query names and values are raw (percent-encoded).
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Operations {
    pub set: Vec<(String, String)>,
    pub add: Vec<(String, String)>,
    pub remove: Vec<String>,
}

const PATH_MESSAGE: &str = "must start with / and contain no ?, #, backslash, <, >, backtick, invalid percent-encoding or dot segment";
const VALUE_MESSAGE: &str =
    "header value must be visible ASCII, space or tab, without leading or trailing whitespace";
const ONCE_MESSAGE: &str = "a name may appear in only one operation of a modifier";

/// Compiles `route.filters`; `None` when the route has none. Problems are
/// reported below `{pointer}/filters`.
pub(crate) fn compile_filters(
    route: &Route,
    pointer: &str,
    problems: &mut Vec<Problem>,
) -> Option<CompiledFilters> {
    if route.filters.is_empty() {
        return None;
    }
    let mut compiled = CompiledFilters::default();
    let mut seen = HashSet::new();
    for (k, filter) in route.filters.iter().enumerate() {
        let fp = format!("{pointer}/filters/{k}");
        if !seen.insert(filter.type_name()) {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                fp,
                "each filter type may appear once per route",
            ));
            continue;
        }
        match filter {
            RouteFilter::UrlRewrite(rewrite) => {
                compiled.rewrite = Some(compile_rewrite(route, rewrite, &fp, problems));
            }
            RouteFilter::RequestHeaderModifier(m) => {
                compiled.request_headers = Some(compile_header_modifier(m, &fp, problems));
            }
            RouteFilter::ResponseHeaderModifier(m) => {
                compiled.response_headers = Some(compile_header_modifier(m, &fp, problems));
            }
            RouteFilter::RequestQueryModifier(m) => {
                compiled.query = Some(compile_query_modifier(m, &fp, problems));
            }
        }
    }
    Some(compiled)
}

fn compile_rewrite(
    route: &Route,
    rewrite: &UrlRewrite,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> CompiledRewrite {
    let hostname =
        rewrite
            .hostname
            .as_deref()
            .and_then(|host| match normalise_route_hostname(host) {
                Ok(host) => Some(host),
                Err(message) => {
                    problems.push(Problem::new(
                        codes::INVALID_VALUE,
                        format!("{fp}/hostname"),
                        message,
                    ));
                    None
                }
            });
    let path = rewrite
        .path
        .as_ref()
        .map(|path| compile_path_rewrite(route, path, fp, problems));
    CompiledRewrite {
        hostname,
        path: path.flatten(),
    }
}

fn compile_path_rewrite(
    route: &Route,
    path: &PathRewrite,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> Option<CompiledPathRewrite> {
    let mut ok = true;
    if !path_value_ok(&path.value) {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{fp}/path/value"),
            PATH_MESSAGE,
        ));
        ok = false;
    }
    if path.kind == PathRewriteType::ReplacePrefixMatch
        && route
            .matches
            .iter()
            .any(|m| m.path.kind == PathMatchType::Exact)
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{fp}/path/type"),
            "replace_prefix_match needs every match of the route to be a PathPrefix match",
        ));
        ok = false;
    }
    ok.then(|| match path.kind {
        PathRewriteType::ReplacePrefixMatch => {
            CompiledPathRewrite::Prefix(path.value.trim_end_matches('/').to_string())
        }
        PathRewriteType::ReplaceFullPath => CompiledPathRewrite::FullPath(path.value.clone()),
    })
}

/// Starts with `/`; visible ASCII except `?`, `#`, `\`, `<`, `>` and the
/// backtick (the `http` crate would refuse the last three in a URI);
/// every `%` followed by two hex digits; no dot segment.
fn path_value_ok(value: &str) -> bool {
    let bytes = value.as_bytes();
    if !value.starts_with('/') {
        return false;
    }
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if !(0x21..=0x7e).contains(&b) || b"?#\\<>`".contains(&b) {
            return false;
        }
        if b == b'%' {
            let hex = |at: usize| bytes.get(at).is_some_and(u8::is_ascii_hexdigit);
            if !hex(i + 1) || !hex(i + 2) {
                return false;
            }
            i += 2;
        }
        i += 1;
    }
    !has_dot_segment(value)
}

fn header_value_ok(value: &str) -> bool {
    let bytes = value.as_bytes();
    let edge = |b: &u8| *b == b' ' || *b == b'\t';
    bytes
        .iter()
        .all(|&b| b == b'\t' || (0x20..=0x7e).contains(&b))
        && !bytes.first().is_some_and(edge)
        && !bytes.last().is_some_and(edge)
}

fn compile_header_modifier(
    modifier: &HeaderModifier,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> Operations {
    for (op, list) in [("set", &modifier.set), ("add", &modifier.add)] {
        for (j, entry) in list.iter().enumerate() {
            if !header_value_ok(&entry.value) {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{fp}/{op}/{j}/value"),
                    VALUE_MESSAGE,
                ));
            }
        }
    }
    operations(
        &modifier.set,
        &modifier.add,
        &modifier.remove,
        fp,
        "header changes are too large in total",
        problems,
    )
}

fn compile_query_modifier(
    modifier: &QueryModifier,
    fp: &str,
    problems: &mut Vec<Problem>,
) -> Operations {
    operations(
        &modifier.set,
        &modifier.add,
        &modifier.remove,
        fp,
        "query changes are too large in total",
        problems,
    )
}

/// Shared by the three modifiers: a name appears in one operation only
/// (reported at its later occurrence, scanning `set`, `add`, `remove`) and
/// the whole modifier stays within `MAX_MODIFIER_BYTES`.
fn operations<'a>(
    set: &'a [NameValue],
    add: &'a [NameValue],
    remove: &'a [String],
    fp: &str,
    too_large: &str,
    problems: &mut Vec<Problem>,
) -> Operations {
    let mut seen: HashSet<&str> = HashSet::new();
    let mut once = |name: &'a str, pointer: String| {
        if !seen.insert(name) {
            problems.push(Problem::new(codes::INVALID_VALUE, pointer, ONCE_MESSAGE));
        }
    };
    for (j, entry) in set.iter().enumerate() {
        once(&entry.name, format!("{fp}/set/{j}/name"));
    }
    for (j, entry) in add.iter().enumerate() {
        once(&entry.name, format!("{fp}/add/{j}/name"));
    }
    for (j, name) in remove.iter().enumerate() {
        once(name, format!("{fp}/remove/{j}"));
    }
    let bytes: usize = set
        .iter()
        .chain(add)
        .map(|e| e.name.len() + e.value.len())
        .sum::<usize>()
        + remove.iter().map(String::len).sum::<usize>();
    if bytes > MAX_MODIFIER_BYTES {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            fp.to_string(),
            too_large,
        ));
    }
    let pairs = |list: &[NameValue]| {
        list.iter()
            .map(|e| (e.name.clone(), e.value.clone()))
            .collect()
    };
    Operations {
        set: pairs(set),
        add: pairs(add),
        remove: remove.to_vec(),
    }
}
```

Patch for `crates/gateway-config/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/lib.rs b/crates/gateway-config/src/lib.rs
--- a/crates/gateway-config/src/lib.rs
+++ b/crates/gateway-config/src/lib.rs
@@ -7,8 +7,10 @@ mod compile;
 mod cors;
 mod duplicate;
 mod error;
+mod filters;
 mod model;
 mod parse;
+mod path;
 mod protected;
 mod request;
 mod route;
@@ -27,8 +29,15 @@ pub use cors::{
 };
 pub use duplicate::find_duplicate_key;
 pub use error::{ConfigError, Problem, codes};
+pub use filters::{
+    CompiledFilters, CompiledPathRewrite, CompiledRewrite, MAX_MODIFIER_BYTES, Operations,
+};
 pub use model::*;
 pub use parse::parse_config;
-pub use protected::{PROTECTED_REQUEST_HEADERS, is_protected_request_header};
+pub use path::has_dot_segment;
+pub use protected::{
+    PROTECTED_REQUEST_HEADERS, PROTECTED_RESPONSE_HEADERS, is_protected_request_header,
+    is_protected_response_header,
+};
 pub use request::{RequestMeta, RequestMetaError};
 pub use route::select_route;
```

Patch for `crates/gateway-config/src/model.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/model.rs b/crates/gateway-config/src/model.rs
--- a/crates/gateway-config/src/model.rs
+++ b/crates/gateway-config/src/model.rs
@@ -273,6 +273,10 @@ pub struct Route {
     pub total_timeout_ms: Option<u64>,
     #[serde(default, skip_serializing_if = "Option::is_none")]
     pub max_body_bytes: Option<u64>,
+    /// Bounded request and response rewriting (E1b): at most four, each
+    /// `type` once. Never written when empty.
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub filters: Vec<RouteFilter>,
 }
 
 #[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
@@ -376,6 +380,136 @@ pub struct BackendRef {
     pub weight: u64,
 }
 
+/// `routes[].filters[]` (E1b), internally tagged by `type`.
+#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
+#[serde(tag = "type")]
+pub enum RouteFilter {
+    #[serde(rename = "url_rewrite")]
+    UrlRewrite(UrlRewrite),
+    #[serde(rename = "request_header_modifier")]
+    RequestHeaderModifier(HeaderModifier),
+    #[serde(rename = "response_header_modifier")]
+    ResponseHeaderModifier(HeaderModifier),
+    #[serde(rename = "request_query_modifier")]
+    RequestQueryModifier(QueryModifier),
+}
+
+impl RouteFilter {
+    /// The `type` tag as written in the document.
+    pub fn type_name(&self) -> &'static str {
+        match self {
+            RouteFilter::UrlRewrite(_) => "url_rewrite",
+            RouteFilter::RequestHeaderModifier(_) => "request_header_modifier",
+            RouteFilter::ResponseHeaderModifier(_) => "response_header_modifier",
+            RouteFilter::RequestQueryModifier(_) => "request_query_modifier",
+        }
+    }
+}
+
+/// Reads `type` first and deserializes the matching struct on its own, like
+/// `Policy`, so the error path below `/spec/routes/N/filters/K` survives.
+impl<'de> Deserialize<'de> for RouteFilter {
+    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
+        use serde::de::Error;
+        use serde_json::Value;
+
+        const TYPES: &[&str] = &[
+            "url_rewrite",
+            "request_header_modifier",
+            "response_header_modifier",
+            "request_query_modifier",
+        ];
+
+        let Value::Object(mut object) = Value::deserialize(deserializer)? else {
+            return Err(D::Error::custom("invalid value, expected a filter object"));
+        };
+        let kind = match object.remove("type") {
+            None => return Err(D::Error::missing_field("type")),
+            Some(Value::String(kind)) => kind,
+            Some(_) => {
+                return Err(D::Error::custom(nested(
+                    "/type",
+                    "invalid value, expected a string",
+                )));
+            }
+        };
+        let value = Value::Object(object);
+        match kind.as_str() {
+            "url_rewrite" => from_value(value).map(RouteFilter::UrlRewrite),
+            "request_header_modifier" => from_value(value).map(RouteFilter::RequestHeaderModifier),
+            "response_header_modifier" => {
+                from_value(value).map(RouteFilter::ResponseHeaderModifier)
+            }
+            "request_query_modifier" => from_value(value).map(RouteFilter::RequestQueryModifier),
+            other => Err(nested(
+                "/type",
+                &D::Error::unknown_variant(other, TYPES).to_string(),
+            )),
+        }
+        .map_err(D::Error::custom)
+    }
+}
+
+/// `type: url_rewrite`: the host and/or path sent upstream. `structure.rs`
+/// requires at least one.
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct UrlRewrite {
+    /// The `Host` (or `:authority`) sent upstream; never changes backend
+    /// selection, SNI or the verified name.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub hostname: Option<String>,
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub path: Option<PathRewrite>,
+}
+
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct PathRewrite {
+    #[serde(rename = "type")]
+    pub kind: PathRewriteType,
+    pub value: String,
+}
+
+#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
+pub enum PathRewriteType {
+    /// Replaces the matched prefix; only with `PathPrefix` matches.
+    #[serde(rename = "replace_prefix_match")]
+    ReplacePrefixMatch,
+    /// Replaces the whole path.
+    #[serde(rename = "replace_full_path")]
+    ReplaceFullPath,
+}
+
+/// `request_header_modifier` and `response_header_modifier`: at most 16
+/// operations in all, and a name appears once (`compile.rs`).
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct HeaderModifier {
+    /// Replaces every value of the name, or adds it.
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub set: Vec<NameValue>,
+    /// Appends one value.
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub add: Vec<NameValue>,
+    /// Removes every value of the name.
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub remove: Vec<String>,
+}
+
+/// `request_query_modifier`: the same operations on raw, percent-encoded
+/// query parameters.
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct QueryModifier {
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub set: Vec<NameValue>,
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub add: Vec<NameValue>,
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub remove: Vec<String>,
+}
+
 #[derive(Debug, Clone, PartialEq, Eq, Serialize)]
 #[serde(tag = "kind")]
 pub enum Policy {
```

Create `crates/gateway-config/src/path.rs`:

```rust
//! Raw request-path helpers shared by the proxy and the route filters.

/// True when any segment of the raw path is `.` or `..`, including
/// percent-encoded dots (`%2e`, any case). A `;` parameter (`..;x`, also as
/// `%3b`) ends the segment, as servlet containers treat it. Nothing else is
/// decoded.
pub fn has_dot_segment(path: &str) -> bool {
    path.split('/').any(|segment| {
        let mut decoded = String::with_capacity(segment.len());
        let mut rest = segment;
        while !rest.is_empty() {
            if rest.starts_with(';') {
                break;
            }
            match rest.get(..3) {
                Some(p) if p.eq_ignore_ascii_case("%3b") => break,
                Some(p) if p.eq_ignore_ascii_case("%2e") => {
                    decoded.push('.');
                    rest = &rest[3..];
                }
                _ => {
                    let c = rest.chars().next().expect("non-empty");
                    decoded.push(c);
                    rest = &rest[c.len_utf8()..];
                }
            }
            if decoded.len() > 2 {
                return false;
            }
        }
        decoded == "." || decoded == ".."
    })
}
```

Patch for `crates/gateway-config/src/protected.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/protected.rs b/crates/gateway-config/src/protected.rs
--- a/crates/gateway-config/src/protected.rs
+++ b/crates/gateway-config/src/protected.rs
@@ -1,8 +1,9 @@
-//! Request headers that configuration-driven changes may never touch:
-//! framing, routing, identity, credentials and gateway-owned headers. Lua
-//! plugins (V5) refuse them today through `gateway_lua::is_protected`, a
+//! Headers that configuration-driven changes may never touch: framing,
+//! routing, identity, credentials and gateway-owned headers. Lua plugins
+//! (V5) refuse the request list through `gateway_lua::is_protected`, a
 //! re-export of `is_protected_request_header`; E1b route filters use the
-//! same list, so the two can never disagree.
+//! same request list, so the two can never disagree. The response list is
+//! the filters' own (spec §5.4).
 
 /// Every `x-forwarded-*` header is protected too (see
 /// `is_protected_request_header`).
@@ -32,6 +33,29 @@ pub fn is_protected_request_header(name: &str) -> bool {
     PROTECTED_REQUEST_HEADERS.contains(&name.as_str()) || name.starts_with("x-forwarded-")
 }
 
+/// Response headers a `response_header_modifier` may not name: framing and
+/// hop-by-hop headers, and the gateway's `x-request-id`. Every
+/// `access-control-*` header is protected too (see
+/// `is_protected_response_header`): the route's `cors` policy owns them.
+pub const PROTECTED_RESPONSE_HEADERS: [&str; 9] = [
+    "content-length",
+    "transfer-encoding",
+    "connection",
+    "keep-alive",
+    "proxy-connection",
+    "te",
+    "trailer",
+    "upgrade",
+    "x-request-id",
+];
+
+/// True for a response header no filter may set, add or remove.
+/// Case-insensitive.
+pub fn is_protected_response_header(name: &str) -> bool {
+    let name = name.to_ascii_lowercase();
+    PROTECTED_RESPONSE_HEADERS.contains(&name.as_str()) || name.starts_with("access-control-")
+}
+
 #[cfg(test)]
 mod tests {
     use super::*;
```

Patch for `crates/gateway-config/src/structure.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/structure.rs b/crates/gateway-config/src/structure.rs
--- a/crates/gateway-config/src/structure.rs
+++ b/crates/gateway-config/src/structure.rs
@@ -7,6 +7,7 @@ use std::collections::HashSet;
 
 use crate::error::{Problem, codes};
 use crate::model::*;
+use crate::protected::{is_protected_request_header, is_protected_response_header};
 
 pub(crate) fn check(config: &NativeConfig) -> Vec<Problem> {
     let mut c = Checker::default();
@@ -182,6 +183,7 @@ pub(crate) fn check(config: &NativeConfig) -> Vec<Problem> {
         if let Some(v) = r.max_body_bytes {
             c.range(&format!("{p}/max_body_bytes"), v, 0, 1_073_741_824);
         }
+        check_filters(&mut c, &format!("{p}/filters"), &r.filters);
     }
 
     for (i, policy) in spec.policies.iter().enumerate() {
@@ -384,6 +386,112 @@ fn check_cors(c: &mut Checker, p: &str, cors: &CorsPolicy) {
 }
 
 /// `$defs/cidr`: `^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$`, 2 to 49 characters.
+/// Route `filters` (E1b): counts, lengths, patterns, protected names and
+/// the "something to do" rules. Value bytes and path rules are semantic
+/// (`filters.rs`).
+fn check_filters(c: &mut Checker, p: &str, filters: &[RouteFilter]) {
+    c.max_items(p, filters.len(), 4);
+    for (k, filter) in filters.iter().enumerate() {
+        let fp = format!("{p}/{k}");
+        match filter {
+            RouteFilter::UrlRewrite(rewrite) => {
+                if rewrite.hostname.is_none() && rewrite.path.is_none() {
+                    c.problem(&fp, "must set hostname, path or both");
+                }
+                if let Some(host) = &rewrite.hostname {
+                    c.length(&format!("{fp}/hostname"), host, 1, 255);
+                }
+                if let Some(path) = &rewrite.path {
+                    c.length(&format!("{fp}/path/value"), &path.value, 1, 1024);
+                }
+            }
+            RouteFilter::RequestHeaderModifier(m) => {
+                check_operation_count(c, &fp, m.set.len() + m.add.len() + m.remove.len());
+                check_header_operations(c, &fp, m, is_protected_request_header);
+            }
+            RouteFilter::ResponseHeaderModifier(m) => {
+                check_operation_count(c, &fp, m.set.len() + m.add.len() + m.remove.len());
+                check_header_operations(c, &fp, m, is_protected_response_header);
+            }
+            RouteFilter::RequestQueryModifier(m) => {
+                check_operation_count(c, &fp, m.set.len() + m.add.len() + m.remove.len());
+                for (op, list) in [("set", &m.set), ("add", &m.add)] {
+                    for (j, entry) in list.iter().enumerate() {
+                        check_query_name(c, &format!("{fp}/{op}/{j}/name"), &entry.name);
+                        c.length(&format!("{fp}/{op}/{j}/value"), &entry.value, 0, 1024);
+                        if !query_value_ok(&entry.value) {
+                            c.problem(
+                                &format!("{fp}/{op}/{j}/value"),
+                                "must be a percent-encoded query value: visible ASCII without &, #, \", < or >",
+                            );
+                        }
+                    }
+                }
+                for (j, name) in m.remove.iter().enumerate() {
+                    check_query_name(c, &format!("{fp}/remove/{j}"), name);
+                }
+            }
+        }
+    }
+}
+
+fn check_operation_count(c: &mut Checker, fp: &str, count: usize) {
+    if count == 0 {
+        c.problem(fp, "must set at least one operation");
+    } else if count > 16 {
+        c.problem(fp, "must contain at most 16 operations");
+    }
+}
+
+/// Names: lowercase tokens that the gateway does not own; values: at most
+/// 4096 characters (the byte rules are semantic).
+fn check_header_operations(
+    c: &mut Checker,
+    fp: &str,
+    modifier: &HeaderModifier,
+    protected: fn(&str) -> bool,
+) {
+    let name = |c: &mut Checker, pointer: String, name: &str| {
+        if !header_name_ok(name) {
+            c.problem(&pointer, "must be a lowercase HTTP header name");
+        } else if protected(name) {
+            c.problem(&pointer, "is managed by the gateway and cannot be modified");
+        }
+    };
+    for (op, list) in [("set", &modifier.set), ("add", &modifier.add)] {
+        for (j, entry) in list.iter().enumerate() {
+            name(c, format!("{fp}/{op}/{j}/name"), &entry.name);
+            c.length(&format!("{fp}/{op}/{j}/value"), &entry.value, 0, 4096);
+        }
+    }
+    for (j, n) in modifier.remove.iter().enumerate() {
+        name(c, format!("{fp}/remove/{j}"), n);
+    }
+}
+
+fn check_query_name(c: &mut Checker, pointer: &str, name: &str) {
+    c.length(pointer, name, 1, 128);
+    if !query_name_ok(name) {
+        c.problem(
+            pointer,
+            "must be a percent-encoded query name: visible ASCII without &, =, #, \", < or >",
+        );
+    }
+}
+
+/// Visible ASCII; `&`, `=`, `#`, `"`, `<` and `>` would split or end the
+/// pair, or be refused by the `http` crate's URI parser.
+fn query_name_ok(name: &str) -> bool {
+    name.bytes()
+        .all(|b| (0x21..=0x7e).contains(&b) && !b"&=#\"<>".contains(&b))
+}
+
+fn query_value_ok(value: &str) -> bool {
+    value
+        .bytes()
+        .all(|b| (0x21..=0x7e).contains(&b) && !b"&#\"<>".contains(&b))
+}
+
 fn cidr_shape_ok(value: &str) -> bool {
     let (address, prefix) = match value.split_once('/') {
         Some((address, prefix)) => (address, Some(prefix)),
```

Patch for `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -7,7 +7,8 @@ use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
 use async_trait::async_trait;
 use bytes::Bytes;
 use gateway_config::{
-    BackendProtocol, PreflightDecision, RequestMeta, select_preflight, select_route, single_origin,
+    BackendProtocol, PreflightDecision, RequestMeta, has_dot_segment, select_preflight,
+    select_route, single_origin,
 };
 use gateway_policy::{Identity, Rejection};
 use gateway_telemetry::{
@@ -952,38 +953,6 @@ const FORWARDING_HEADERS: [&str; 5] = [
     "x-real-ip",
 ];
 
-/// True when any segment of the raw path is `.` or `..`, including
-/// percent-encoded dots (`%2e`, any case). A `;` parameter (`..;x`, also as
-/// `%3b`) ends the segment, as servlet containers treat it. Nothing else is
-/// decoded.
-fn has_dot_segment(path: &str) -> bool {
-    path.split('/').any(|segment| {
-        let mut decoded = String::with_capacity(segment.len());
-        let mut rest = segment;
-        while !rest.is_empty() {
-            if rest.starts_with(';') {
-                break;
-            }
-            match rest.get(..3) {
-                Some(p) if p.eq_ignore_ascii_case("%3b") => break,
-                Some(p) if p.eq_ignore_ascii_case("%2e") => {
-                    decoded.push('.');
-                    rest = &rest[3..];
-                }
-                _ => {
-                    let c = rest.chars().next().expect("non-empty");
-                    decoded.push(c);
-                    rest = &rest[c.len_utf8()..];
-                }
-            }
-            if decoded.len() > 2 {
-                return false;
-            }
-        }
-        decoded == "." || decoded == ".."
-    })
-}
-
 /// Writes a gateway-generated error and stops processing the request.
 async fn respond(
     session: &mut Session,
```

Create `examples/standalone/gateway-versioning.json`:

```json
{
  "apiVersion": "gateway.example.org/v1alpha1",
  "kind": "GatewayConfig",
  "metadata": {
    "name": "standalone-versioning"
  },
  "spec": {
    "listeners": [
      {
        "id": "http",
        "address": "127.0.0.1:8080",
        "protocol": "HTTP",
        "http2": false
      }
    ],
    "admin": {
      "socket_path": "/run/gateway/admin.sock"
    },
    "telemetry": {
      "metrics_address": "127.0.0.1:9090",
      "log_level": "info"
    },
    "limits": {
      "max_in_flight": 1024,
      "max_header_bytes": 32768,
      "max_body_bytes": 16777216
    },
    "timeouts": {
      "connect_ms": 1000,
      "upstream_header_ms": 5000,
      "idle_ms": 60000,
      "total_ms": 30000
    },
    "backends": [
      {
        "id": "orders-v1",
        "protocol": "HTTP1",
        "load_balancing": "round_robin",
        "endpoints": [
          {
            "address": "127.0.0.1:9000",
            "weight": 1
          }
        ],
        "tls": {
          "enabled": false
        }
      },
      {
        "id": "orders-v2",
        "protocol": "HTTP1",
        "load_balancing": "round_robin",
        "endpoints": [
          {
            "address": "127.0.0.1:9001",
            "weight": 1
          }
        ],
        "tls": {
          "enabled": false
        }
      }
    ],
    "routes": [
      {
        "id": "orders-v1",
        "listener_id": "http",
        "hostnames": [
          "api.example.com"
        ],
        "matches": [
          {
            "path": {
              "type": "PathPrefix",
              "value": "/v1/orders"
            },
            "methods": [
              "GET",
              "POST"
            ]
          }
        ],
        "action": {
          "type": "forward",
          "backend_refs": [
            {
              "backend_id": "orders-v1",
              "weight": 1
            }
          ]
        },
        "policy_ids": [
          "orders-jwt"
        ],
        "plugin_ids": [],
        "filters": [
          {
            "type": "url_rewrite",
            "path": {
              "type": "replace_prefix_match",
              "value": "/orders"
            }
          }
        ]
      },
      {
        "id": "orders-v2",
        "listener_id": "http",
        "hostnames": [
          "api.example.com"
        ],
        "matches": [
          {
            "path": {
              "type": "PathPrefix",
              "value": "/v2/orders"
            },
            "methods": [
              "GET",
              "POST"
            ]
          }
        ],
        "action": {
          "type": "forward",
          "backend_refs": [
            {
              "backend_id": "orders-v2",
              "weight": 1
            }
          ]
        },
        "policy_ids": [
          "orders-jwt"
        ],
        "plugin_ids": [],
        "filters": [
          {
            "type": "url_rewrite",
            "path": {
              "type": "replace_prefix_match",
              "value": "/orders"
            }
          }
        ]
      },
      {
        "id": "orders-v2-header",
        "listener_id": "http",
        "hostnames": [
          "api.example.com"
        ],
        "matches": [
          {
            "path": {
              "type": "PathPrefix",
              "value": "/orders"
            },
            "methods": [
              "GET",
              "POST"
            ],
            "headers": [
              {
                "name": "api-version",
                "value": "2"
              }
            ]
          }
        ],
        "action": {
          "type": "forward",
          "backend_refs": [
            {
              "backend_id": "orders-v2",
              "weight": 1
            }
          ]
        },
        "policy_ids": [
          "orders-jwt"
        ],
        "plugin_ids": [],
        "filters": [
          {
            "type": "request_header_modifier",
            "remove": [
              "api-version"
            ]
          }
        ]
      },
      {
        "id": "orders-default",
        "listener_id": "http",
        "hostnames": [
          "api.example.com"
        ],
        "matches": [
          {
            "path": {
              "type": "PathPrefix",
              "value": "/orders"
            },
            "methods": [
              "GET",
              "POST"
            ]
          }
        ],
        "action": {
          "type": "forward",
          "backend_refs": [
            {
              "backend_id": "orders-v1",
              "weight": 1
            }
          ]
        },
        "policy_ids": [
          "orders-jwt"
        ],
        "plugin_ids": []
      }
    ],
    "policies": [
      {
        "id": "orders-jwt",
        "kind": "jwt",
        "algorithm": "RS256",
        "issuer": "https://issuer.example.test",
        "audience": "orders-api",
        "jwks_url": "https://issuer.example.test/.well-known/jwks.json",
        "refresh_seconds": 300,
        "max_stale_seconds": 900,
        "clock_skew_seconds": 30
      }
    ],
    "plugins": []
  }
}
```

`native-config.ts` above is the output of `pnpm gen:types`; `pnpm check:types` in Step 4 proves it is up to date.

- [ ] **Step 4: Run the tests and the whole suite**

```bash
cargo test --locked -j 4 -p gateway-config
```

Expected:

```text
test result: ok. 21 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 43 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 42 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 16 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

```bash
cargo test --locked -j 4 -p gatewayd --test config_cli
```

Expected:

```text
test result: ok. 15 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

```bash
(cd apps/web-console && pnpm vitest run src/schema)
```

Expected:

```text
Test Files  1 passed (1)
Tests  20 passed (20)
```

Whole suite and lint:

```bash
cargo test --locked -j 4 --workspace 2>&1 | grep -E "^test result|FAILED|^error" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
all green
```

```bash
cargo fmt --all -- --check && cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
```

Expected:

```text
(fmt: no output)
Finished `dev` profile [unoptimized + debuginfo] target(s)
```

```bash
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm vitest run)
```

Expected:

```text
$ node scripts/gen-types.mjs --check
$ tsc -p tsconfig.json
$ eslint .
Contract types are up to date.
Test Files  55 passed (55)
Tests  709 passed (709)
```

- [ ] **Step 5: Commit**

```bash
git add apps/gatewayd/tests/config_cli.rs \
  apps/web-console/scripts/gen-types.mjs \
  apps/web-console/src/contract/native-config.ts \
  apps/web-console/src/schema/schemaCheck.test.ts \
  apps/web-console/src/schema/schemaCheck.ts \
  contracts/config/native-v1alpha1.schema.json \
  crates/gateway-config/src/compile.rs \
  crates/gateway-config/src/filters.rs \
  crates/gateway-config/src/lib.rs \
  crates/gateway-config/src/model.rs \
  crates/gateway-config/src/path.rs \
  crates/gateway-config/src/protected.rs \
  crates/gateway-config/src/structure.rs \
  crates/gateway-config/tests/compile.rs \
  crates/gateway-config/tests/parse.rs \
  crates/gateway-config/tests/path.rs \
  crates/gateway-config/tests/protected.rs \
  crates/gateway-runtime/src/proxy.rs \
  crates/gateway-runtime/tests/runtime.rs \
  examples/standalone/gateway-versioning.json
git commit -m "feat(config): route filters contract, compile rules and console schema check (E1b)"
```

---

### Task 2: The effective request: `select_route_match`, `CompiledFilters::effective`, query and header operations, shared rewrite vectors

Spec §5.3, §5.5 and the vector list of §11.2. Pure functions, no I/O: the path rewrite (prefix and full path), the query operations over the raw query, the header operations over a list of lines, and `select_route_match`, which names the match that selected the request. `contracts/config/test-vectors/url-rewrite-v1.json` is the table both this crate and the console's preview (Task 8) run.

**Files:**
- Create: `contracts/config/test-vectors/url-rewrite-v1.json`, `crates/gateway-config/tests/effective.rs`
- Modify: `crates/gateway-config/src/filters.rs`, `crates/gateway-config/src/lib.rs`, `crates/gateway-config/src/route.rs`, `crates/gateway-config/tests/routing.rs`

**Interfaces:**
- Consumes: Task 1's `CompiledFilters`, `CompiledRewrite`, `CompiledPathRewrite`, `Operations`; E1a's `select_route`, `PathRule`, `RequestMeta`.
- Produces:
  - `select_route_match(config, request) -> Option<(&CompiledRoute, usize)>` (`select_route` delegates to it).
  - `Effective { path, query: Option<String>, host: Option<String> }` with `target() -> String`; `CompiledFilters::effective(&self, rule: &PathRule, path: &str, query: Option<&str>) -> Effective`.
  - `Operations::apply_to_query(&self, query: Option<&str>) -> Option<String>` and `Operations::apply_to_headers(&self, headers: &mut Vec<(String, String)>)` (`remove`, then `set`, then `add`).
  - `contracts/config/test-vectors/url-rewrite-v1.json`: `path_cases` (13) and `query_cases` (15).

- [ ] **Step 1: Write the failing tests**

Create `contracts/config/test-vectors/url-rewrite-v1.json`:

```json
{
  "version": 1,
  "description": "Shared by gateway-config (Rust) and the web console (TypeScript): what a url_rewrite filter and a request_query_modifier do to a request target. Paths are raw and never decoded.",
  "path_cases": [
    { "name": "prefix replaced by the root keeps the rest", "match": { "type": "PathPrefix", "value": "/v1" }, "rewrite": { "type": "replace_prefix_match", "value": "/" }, "request": "/v1/orders/7", "effective": "/orders/7" },
    { "name": "the bare prefix becomes the root", "match": { "type": "PathPrefix", "value": "/v1" }, "rewrite": { "type": "replace_prefix_match", "value": "/" }, "request": "/v1", "effective": "/" },
    { "name": "a trailing slash on the prefix and on the value is ignored", "match": { "type": "PathPrefix", "value": "/v1/" }, "rewrite": { "type": "replace_prefix_match", "value": "/api/v1/" }, "request": "/v1/orders", "effective": "/api/v1/orders" },
    { "name": "the root prefix puts the value in front of the whole path", "match": { "type": "PathPrefix", "value": "/" }, "rewrite": { "type": "replace_prefix_match", "value": "/api" }, "request": "/orders", "effective": "/api/orders" },
    { "name": "the root path under the root prefix is the value", "match": { "type": "PathPrefix", "value": "/" }, "rewrite": { "type": "replace_prefix_match", "value": "/api" }, "request": "/", "effective": "/api" },
    { "name": "encoded bytes of the rest are kept", "match": { "type": "PathPrefix", "value": "/v1" }, "rewrite": { "type": "replace_prefix_match", "value": "/orders" }, "request": "/v1/a%2Fb%3F", "effective": "/orders/a%2Fb%3F" },
    { "name": "the query is kept by a prefix rewrite", "match": { "type": "PathPrefix", "value": "/v2/orders" }, "rewrite": { "type": "replace_prefix_match", "value": "/orders" }, "request": "/v2/orders/7?x=1", "effective": "/orders/7?x=1" },
    { "name": "a trailing slash of the request is kept", "match": { "type": "PathPrefix", "value": "/v1" }, "rewrite": { "type": "replace_prefix_match", "value": "/" }, "request": "/v1/orders/", "effective": "/orders/" },
    { "name": "an empty rest segment is kept as received", "match": { "type": "PathPrefix", "value": "/v1" }, "rewrite": { "type": "replace_prefix_match", "value": "/" }, "request": "/v1//x", "effective": "//x" },
    { "name": "an empty query is kept when no query modifier is set", "match": { "type": "PathPrefix", "value": "/v1" }, "rewrite": { "type": "replace_prefix_match", "value": "/" }, "request": "/v1/a?", "effective": "/a?" },
    { "name": "a full path replaces everything but the query", "match": { "type": "PathPrefix", "value": "/v1" }, "rewrite": { "type": "replace_full_path", "value": "/health" }, "request": "/v1/x?y=1", "effective": "/health?y=1" },
    { "name": "a full path may end with a slash", "match": { "type": "Exact", "value": "/old" }, "rewrite": { "type": "replace_full_path", "value": "/api/v1/" }, "request": "/old", "effective": "/api/v1/" },
    { "name": "a full path keeps its percent-encoding", "match": { "type": "PathPrefix", "value": "/" }, "rewrite": { "type": "replace_full_path", "value": "/a%2Fb" }, "request": "/anything/at/all", "effective": "/a%2Fb" }
  ],
  "query_cases": [
    { "name": "set replaces the first pair and drops the others", "query": { "set": [["a", "9"]] }, "request": "/p?a=1&b=2&a=3", "effective": "/p?a=9&b=2" },
    { "name": "set appends a missing name", "query": { "set": [["a", "1"]] }, "request": "/p?b=2", "effective": "/p?b=2&a=1" },
    { "name": "set creates the query", "query": { "set": [["a", "1"]] }, "request": "/p", "effective": "/p?a=1" },
    { "name": "add keeps the existing pairs", "query": { "add": [["a", "2"]] }, "request": "/p?a=1", "effective": "/p?a=1&a=2" },
    { "name": "remove drops every pair of the name", "query": { "remove": ["a"] }, "request": "/p?a=1&b=2&a=3", "effective": "/p?b=2" },
    { "name": "an empty result drops the question mark", "query": { "remove": ["a"] }, "request": "/p?a=1", "effective": "/p" },
    { "name": "a pair without = has the whole pair as its name", "query": { "remove": ["flag"], "set": [["other", "1"]] }, "request": "/p?flag&b=2", "effective": "/p?b=2&other=1" },
    { "name": "the name ends at the first =", "query": { "remove": ["a"] }, "request": "/p?a=b=c&d=e", "effective": "/p?d=e" },
    { "name": "names are compared in their encoded form", "query": { "remove": ["ab"] }, "request": "/p?a%62=1&ab=2", "effective": "/p?a%62=1" },
    { "name": "an encoded name removes its own pair", "query": { "remove": ["a%62"] }, "request": "/p?a%62=1&ab=2", "effective": "/p?ab=2" },
    { "name": "empty pairs are kept as received", "query": { "add": [["c", "3"]] }, "request": "/p?a=1&&b=2", "effective": "/p?a=1&&b=2&c=3" },
    { "name": "an empty query has no pairs", "query": { "set": [["a", "1"]] }, "request": "/p?", "effective": "/p?a=1" },
    { "name": "an empty query with only removals drops the question mark", "query": { "remove": ["x"] }, "request": "/p?", "effective": "/p" },
    { "name": "values stay percent-encoded", "query": { "set": [["q", "a%20b"]] }, "request": "/p?q=1", "effective": "/p?q=a%20b" },
    { "name": "set, add and remove together", "query": { "set": [["a", "9"]], "add": [["d", "4"]], "remove": ["b"] }, "request": "/p?a=1&b=2&c=3", "effective": "/p?a=9&c=3&d=4" }
  ]
}
```

Create `crates/gateway-config/tests/effective.rs`:

```rust
mod common;

use gateway_config::{
    CompileContext, CompiledConfig, PathRule, RequestMeta, compile_config, has_dot_segment,
    parse_config, select_route_match,
};
use serde_json::{Value, json};

fn compile(doc: &Value) -> CompiledConfig {
    compile_config(
        parse_config(&common::bytes(doc)).unwrap(),
        &CompileContext::standalone(),
    )
    .unwrap()
}

fn vectors() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../contracts/config/test-vectors/url-rewrite-v1.json"
    );
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

/// One route on `api.localhost` with one match and the given filters.
fn config(path_match: Value, filters: Value) -> CompiledConfig {
    let mut doc = common::minimal();
    let route = &mut doc["spec"]["routes"][0];
    route["hostnames"] = json!(["api.localhost"]);
    route["matches"] = json!([{ "path": path_match, "methods": ["GET"] }]);
    route["filters"] = filters;
    compile(&doc)
}

/// The effective target (`path?query`) the route's filters produce for `target`.
fn effective_target(config: &CompiledConfig, target: &str) -> String {
    let request = RequestMeta::new("api.localhost", "GET", target).unwrap();
    let (route, index) = select_route_match(config, &request).expect("a route");
    let filters = route.filters.as_ref().expect("filters");
    let effective = filters.effective(&route.matches[index].path, request.path(), request.query());
    assert!(
        !has_dot_segment(&effective.path),
        "{target}: effective path {:?} has a dot segment",
        effective.path
    );
    effective.target()
}

#[test]
fn every_path_vector_gives_its_effective_target() {
    let vectors = vectors();
    assert_eq!(vectors["version"], 1);
    let cases = vectors["path_cases"].as_array().unwrap();
    assert!(cases.len() >= 12);
    for case in cases {
        let config = config(
            case["match"].clone(),
            json!([{ "type": "url_rewrite", "path": case["rewrite"] }]),
        );
        let target = effective_target(&config, case["request"].as_str().unwrap());
        assert_eq!(
            target,
            case["effective"].as_str().unwrap(),
            "{}",
            case["name"]
        );
        // The effective path has no dot segment: the value has none and the rest starts at a boundary.
        let path = target.split('?').next().unwrap();
        assert!(!has_dot_segment(path), "{}: {target}", case["name"]);
    }
}

#[test]
fn every_query_vector_gives_its_effective_target() {
    let vectors = vectors();
    let cases = vectors["query_cases"].as_array().unwrap();
    assert!(cases.len() >= 15);
    for case in cases {
        let pairs = |key: &str| -> Value {
            Value::Array(
                case["query"][key]
                    .as_array()
                    .map(Vec::as_slice)
                    .unwrap_or_default()
                    .iter()
                    .map(|pair| json!({ "name": pair[0], "value": pair[1] }))
                    .collect(),
            )
        };
        let mut modifier = json!({ "type": "request_query_modifier" });
        for key in ["set", "add"] {
            if case["query"].get(key).is_some() {
                modifier[key] = pairs(key);
            }
        }
        if let Some(remove) = case["query"].get("remove") {
            modifier["remove"] = remove.clone();
        }
        let config = config(
            json!({ "type": "PathPrefix", "value": "/p" }),
            json!([modifier]),
        );
        assert_eq!(
            effective_target(&config, case["request"].as_str().unwrap()),
            case["effective"].as_str().unwrap(),
            "{}",
            case["name"]
        );
    }
}

#[test]
fn the_query_modifier_and_the_url_rewrite_compose() {
    let config = config(
        json!({ "type": "PathPrefix", "value": "/v1" }),
        json!([
            { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] },
            { "type": "url_rewrite", "hostname": "Orders.Internal", "path": { "type": "replace_prefix_match", "value": "/orders" } },
        ]),
    );
    let request = RequestMeta::new("api.localhost", "GET", "/v1/7?debug=1&x=2").unwrap();
    let (route, index) = select_route_match(&config, &request).unwrap();
    let effective = route.filters.as_ref().unwrap().effective(
        &route.matches[index].path,
        request.path(),
        request.query(),
    );
    assert_eq!(effective.path, "/orders/7");
    assert_eq!(effective.query.as_deref(), Some("x=2&format=json"));
    assert_eq!(effective.host.as_deref(), Some("orders.internal"));
    assert_eq!(effective.target(), "/orders/7?x=2&format=json");
}

#[test]
fn without_a_rewrite_the_path_and_host_are_untouched() {
    let config = config(
        json!({ "type": "PathPrefix", "value": "/p" }),
        json!([{ "type": "request_header_modifier", "remove": ["x-a"] }]),
    );
    let request = RequestMeta::new("api.localhost", "GET", "/p/a%2Fb?x=1").unwrap();
    let (route, index) = select_route_match(&config, &request).unwrap();
    let effective = route.filters.as_ref().unwrap().effective(
        &route.matches[index].path,
        request.path(),
        request.query(),
    );
    assert_eq!(effective.target(), "/p/a%2Fb?x=1");
    assert_eq!(effective.host, None);
    assert!(matches!(route.matches[index].path, PathRule::Prefix(_)));
}

#[test]
fn header_operations_remove_then_set_then_add() {
    let config = config(
        json!({ "type": "PathPrefix", "value": "/p" }),
        json!([{
            "type": "request_header_modifier",
            "set": [{ "name": "x-set", "value": "new" }],
            "add": [{ "name": "x-add", "value": "two" }],
            "remove": ["x-remove"]
        }]),
    );
    let operations = config.routes[0]
        .filters
        .as_ref()
        .unwrap()
        .request_headers
        .as_ref()
        .unwrap();
    let mut headers: Vec<(String, String)> = [
        ("x-set", "old1"),
        ("x-keep", "k"),
        ("x-remove", "r1"),
        ("x-add", "one"),
        ("x-set", "old2"),
        ("x-remove", "r2"),
    ]
    .map(|(n, v)| (n.to_string(), v.to_string()))
    .to_vec();
    operations.apply_to_headers(&mut headers);
    let pairs: Vec<(&str, &str)> = headers
        .iter()
        .map(|(n, v)| (n.as_str(), v.as_str()))
        .collect();
    assert_eq!(
        pairs,
        [
            ("x-keep", "k"),
            ("x-add", "one"),
            ("x-set", "new"),
            ("x-add", "two")
        ]
    );
}
```

Patch for `crates/gateway-config/tests/routing.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/tests/routing.rs b/crates/gateway-config/tests/routing.rs
--- a/crates/gateway-config/tests/routing.rs
+++ b/crates/gateway-config/tests/routing.rs
@@ -3,6 +3,7 @@ mod common;
 use gateway_config::{
     CompileContext, CompiledConfig, PreflightDecision, PreflightDenial, RequestMeta,
     RequestMetaError, compile_config, parse_config, select_preflight, select_route,
+    select_route_match,
 };
 use serde_json::{Value, json};
 
@@ -341,3 +342,26 @@ fn anything_else_is_an_ordinary_options_request() {
         .is_none()
     );
 }
+
+#[test]
+fn select_route_match_returns_the_index_of_the_selecting_match() {
+    let mut doc = common::minimal();
+    doc["spec"]["routes"][0]["hostnames"] = json!(["api.localhost"]);
+    doc["spec"]["routes"][0]["matches"] = json!([
+        { "path": { "type": "PathPrefix", "value": "/a" }, "methods": ["GET"] },
+        { "path": { "type": "Exact", "value": "/b" }, "methods": ["GET"] },
+        { "path": { "type": "PathPrefix", "value": "/c" }, "methods": ["POST"] },
+    ]);
+    let config = compile(&doc);
+    let found = |method: &str, target: &str| {
+        let request = RequestMeta::new("api.localhost", method, target).unwrap();
+        select_route_match(&config, &request).map(|(route, index)| (route.id.clone(), index))
+    };
+    assert_eq!(found("GET", "/a/x"), Some(("echo-route".to_string(), 0)));
+    assert_eq!(found("GET", "/b"), Some(("echo-route".to_string(), 1)));
+    assert_eq!(found("POST", "/c"), Some(("echo-route".to_string(), 2)));
+    assert_eq!(found("GET", "/c"), None);
+    // `select_route` agrees on the route.
+    let request = RequestMeta::new("api.localhost", "GET", "/b").unwrap();
+    assert_eq!(selected(&config, &request), Some("echo-route"));
+}
```

- [ ] **Step 2: Run them and watch them fail**

```bash
cargo test --locked -j 4 -p gateway-config
```

Expected:

```text
error[E0432]: unresolved import `gateway_config::select_route_match`
error[E0599]: no method named `apply_to_headers` found for reference `&Operations` in the current scope
error: could not compile `gateway-config` (test "routing") due to 1 previous error
error: could not compile `gateway-config` (test "effective") due to 2 previous errors
```

- [ ] **Step 3: Implement**

Patch for `crates/gateway-config/src/filters.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/filters.rs b/crates/gateway-config/src/filters.rs
--- a/crates/gateway-config/src/filters.rs
+++ b/crates/gateway-config/src/filters.rs
@@ -6,6 +6,7 @@
 
 use std::collections::HashSet;
 
+use crate::compile::PathRule;
 use crate::compile::normalise_route_hostname;
 use crate::error::{Problem, codes};
 use crate::model::{
@@ -53,6 +54,118 @@ pub struct Operations {
     pub remove: Vec<String>,
 }
 
+/// What the upstream is sent for one request, computed once from the
+/// original path and query (spec 5.3 and 5.5). The path and query are raw,
+/// never percent-decoded.
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct Effective {
+    pub path: String,
+    /// `None` when there is no query (and `?` is not sent).
+    pub query: Option<String>,
+    /// The `Host` to send; `None` keeps the one the request carries.
+    pub host: Option<String>,
+}
+
+impl Effective {
+    /// `path` or `path?query`: the origin-form request target.
+    pub fn target(&self) -> String {
+        match &self.query {
+            Some(query) => format!("{}?{query}", self.path),
+            None => self.path.clone(),
+        }
+    }
+}
+
+impl CompiledFilters {
+    /// The path, query and host sent upstream for a request that `rule`
+    /// (the selecting match's path rule) matched with `path` and `query`.
+    /// Without a `url_rewrite` path the path is unchanged; without a query
+    /// modifier the query is unchanged, even when it is empty.
+    pub fn effective(&self, rule: &PathRule, path: &str, query: Option<&str>) -> Effective {
+        let rewritten = match self.rewrite.as_ref().and_then(|r| r.path.as_ref()) {
+            None => path.to_string(),
+            Some(CompiledPathRewrite::FullPath(value)) => value.clone(),
+            Some(CompiledPathRewrite::Prefix(head)) => {
+                let rest = match rule {
+                    PathRule::Prefix(prefix) if prefix == "/" => {
+                        if path == "/" {
+                            ""
+                        } else {
+                            path
+                        }
+                    }
+                    PathRule::Prefix(prefix) => path.get(prefix.len()..).unwrap_or(""),
+                    // Check time refuses a prefix rewrite next to an Exact match.
+                    PathRule::Exact(_) => "",
+                };
+                if head.is_empty() && rest.is_empty() {
+                    "/".to_string()
+                } else {
+                    format!("{head}{rest}")
+                }
+            }
+        };
+        let query = match &self.query {
+            None => query.map(str::to_string),
+            Some(operations) => operations.apply_to_query(query),
+        };
+        Effective {
+            path: rewritten,
+            query,
+            host: self.rewrite.as_ref().and_then(|r| r.hostname.clone()),
+        }
+    }
+}
+
+impl Operations {
+    /// Applies the operations to a raw query (spec 5.5). The query is split
+    /// on `&`; a pair's name is what precedes its first `=`; names compare
+    /// byte for byte, in their encoded form. An empty query has no pairs,
+    /// and an empty result is `None`, so the `?` is dropped.
+    pub fn apply_to_query(&self, query: Option<&str>) -> Option<String> {
+        let name_of = |pair: &str| {
+            pair.split_once('=')
+                .map_or(pair.to_string(), |(n, _)| n.to_string())
+        };
+        let mut pairs: Vec<String> = match query {
+            None | Some("") => Vec::new(),
+            Some(query) => query.split('&').map(str::to_string).collect(),
+        };
+        pairs.retain(|pair| !self.remove.contains(&name_of(pair)));
+        for (name, value) in &self.set {
+            let pair = format!("{name}={value}");
+            match pairs.iter().position(|p| name_of(p) == *name) {
+                Some(first) => {
+                    pairs[first] = pair;
+                    // Later pairs of the same name are dropped.
+                    let mut index = 0;
+                    pairs.retain(|p| {
+                        let keep = index <= first || name_of(p) != *name;
+                        index += 1;
+                        keep
+                    });
+                }
+                None => pairs.push(pair),
+            }
+        }
+        for (name, value) in &self.add {
+            pairs.push(format!("{name}={value}"));
+        }
+        (!pairs.is_empty()).then(|| pairs.join("&"))
+    }
+
+    /// Applies the operations to header lines (lowercase names): `remove`
+    /// and `set` delete every line of the name, `set` then adds one line
+    /// and `add` appends one, both at the end.
+    pub fn apply_to_headers(&self, headers: &mut Vec<(String, String)>) {
+        headers.retain(|(name, _)| {
+            !self.remove.contains(name) && !self.set.iter().any(|(set, _)| set == name)
+        });
+        headers.extend(self.set.iter().cloned());
+        headers.extend(self.add.iter().cloned());
+    }
+}
+
 const PATH_MESSAGE: &str = "must start with / and contain no ?, #, backslash, <, >, backtick, invalid percent-encoding or dot segment";
 const VALUE_MESSAGE: &str =
     "header value must be visible ASCII, space or tab, without leading or trailing whitespace";
```

Patch for `crates/gateway-config/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/lib.rs b/crates/gateway-config/src/lib.rs
--- a/crates/gateway-config/src/lib.rs
+++ b/crates/gateway-config/src/lib.rs
@@ -30,7 +30,8 @@ pub use cors::{
 pub use duplicate::find_duplicate_key;
 pub use error::{ConfigError, Problem, codes};
 pub use filters::{
-    CompiledFilters, CompiledPathRewrite, CompiledRewrite, MAX_MODIFIER_BYTES, Operations,
+    CompiledFilters, CompiledPathRewrite, CompiledRewrite, Effective, MAX_MODIFIER_BYTES,
+    Operations,
 };
 pub use model::*;
 pub use parse::parse_config;
@@ -40,4 +41,4 @@ pub use protected::{
     is_protected_response_header,
 };
 pub use request::{RequestMeta, RequestMetaError};
-pub use route::select_route;
+pub use route::{select_route, select_route_match};
```

Patch for `crates/gateway-config/src/route.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-config/src/route.rs b/crates/gateway-config/src/route.rs
--- a/crates/gateway-config/src/route.rs
+++ b/crates/gateway-config/src/route.rs
@@ -10,13 +10,23 @@ pub fn select_route<'a>(
     config: &'a CompiledConfig,
     request: &RequestMeta,
 ) -> Option<&'a CompiledRoute> {
+    select_route_match(config, request).map(|(route, _)| route)
+}
+
+/// Like `select_route`, and also returns the index in `route.matches` of the
+/// match that selected the request. Route filters need it: a prefix rewrite
+/// replaces the prefix of that match.
+pub fn select_route_match<'a>(
+    config: &'a CompiledConfig,
+    request: &RequestMeta,
+) -> Option<(&'a CompiledRoute, usize)> {
     config.order.iter().find_map(|&(r, m)| {
         let route = &config.routes[r];
         let listener_ok = request
             .listener_id()
             .is_none_or(|id| id == route.listener_id);
         let host_ok = route.hostnames.iter().any(|h| h == request.host());
-        (listener_ok && host_ok && matches(&route.matches[m], request)).then_some(route)
+        (listener_ok && host_ok && matches(&route.matches[m], request)).then_some((route, m))
     })
 }
 
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
cargo test --locked -j 4 -p gateway-config
```

Expected:

```text
test result: ok. 21 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 43 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 5 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 42 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 17 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

Whole suite and lint:

```bash
cargo test --locked -j 4 --workspace 2>&1 | grep -E "^test result|FAILED|^error" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
all green
```

```bash
cargo fmt --all -- --check && cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
```

Expected:

```text
(fmt: no output)
Finished `dev` profile [unoptimized + debuginfo] target(s)
```

- [ ] **Step 5: Commit**

```bash
git add contracts/config/test-vectors/url-rewrite-v1.json \
  crates/gateway-config/src/filters.rs \
  crates/gateway-config/src/lib.rs \
  crates/gateway-config/src/route.rs \
  crates/gateway-config/tests/effective.rs \
  crates/gateway-config/tests/routing.rs
git commit -m "feat(config): effective request for route filters, select_route_match, shared url-rewrite vectors (E1b)"
```

---

### Task 3: Access log: `original_path`, `effective_path` and `effective_host`

Spec §9.2. `Observation` gains an optional `RewriteObservation`; `access_line` writes the two paths through `log_path` (the 512-byte cut, marked `original_path_truncated` / `effective_path_truncated`) and `effective_host` only when a hostname is set. The runtime fills it in Task 4; this task keeps the workspace compiling with `rewrite: None`.

**Files:**
- Modify: `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-telemetry/src/lib.rs`, `crates/gateway-telemetry/src/logs.rs`, `crates/gateway-telemetry/src/observation.rs`

**Interfaces:**
- Consumes: E1a's `Observation`, `access_line`, `log_path`.
- Produces:
  - `RewriteObservation<'a> { original_path: &str, effective_path: &str, effective_host: Option<&str> }`, `Observation.rewrite: Option<RewriteObservation>`, both exported from `gateway_telemetry`.

- [ ] **Step 1: Write the failing tests**

Patch for `crates/gateway-telemetry/src/logs.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-telemetry/src/logs.rs b/crates/gateway-telemetry/src/logs.rs
--- a/crates/gateway-telemetry/src/logs.rs
+++ b/crates/gateway-telemetry/src/logs.rs
@@ -87,6 +87,7 @@ pub fn access_line(level: LogLevel, obs: &Observation<'_>) -> Option<Value> {
 #[cfg(test)]
 mod tests {
     use super::*;
+    use crate::observation::RewriteObservation;
 
     fn obs(status: Option<u16>, error: Option<&'static str>) -> Observation<'static> {
         Observation {
@@ -179,6 +180,76 @@ mod tests {
         assert_eq!(line["policy"], "ip_denied");
     }
 
+    #[test]
+    fn rewrite_fields_are_written_only_when_the_route_rewrites() {
+        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
+        for key in ["original_path", "effective_path", "effective_host"] {
+            assert!(plain.get(key).is_none(), "{key}");
+        }
+        let rewritten = Observation {
+            path: "/v1/orders/7",
+            rewrite: Some(RewriteObservation {
+                original_path: "/v1/orders/7",
+                effective_path: "/orders/7",
+                effective_host: None,
+            }),
+            ..obs(Some(200), None)
+        };
+        let line = access_line(LogLevel::Info, &rewritten).unwrap();
+        assert_eq!(line["path"], "/v1/orders/7");
+        assert_eq!(line["original_path"], "/v1/orders/7");
+        assert_eq!(line["effective_path"], "/orders/7");
+        assert!(line.get("effective_host").is_none());
+        assert!(line.get("original_path_truncated").is_none());
+        assert!(line.get("effective_path_truncated").is_none());
+
+        let hosted = Observation {
+            rewrite: Some(RewriteObservation {
+                original_path: "/a",
+                effective_path: "/a",
+                effective_host: Some("orders.internal"),
+            }),
+            ..obs(Some(200), None)
+        };
+        let line = access_line(LogLevel::Info, &hosted).unwrap();
+        assert_eq!(line["effective_host"], "orders.internal");
+        assert_eq!(line["effective_path"], "/a");
+    }
+
+    #[test]
+    fn rewritten_paths_are_cut_and_marked_on_their_own() {
+        let long = format!("/api/{}", "x".repeat(600));
+        let long: &'static str = Box::leak(long.into_boxed_str());
+        let o = Observation {
+            path: long,
+            rewrite: Some(RewriteObservation {
+                original_path: long,
+                effective_path: "/short",
+                effective_host: None,
+            }),
+            ..obs(Some(200), None)
+        };
+        let line = access_line(LogLevel::Info, &o).unwrap();
+        assert_eq!(line["path_truncated"], true);
+        assert_eq!(line["original_path_truncated"], true);
+        assert_eq!(line["original_path"].as_str().unwrap().len(), 512);
+        assert!(line.get("effective_path_truncated").is_none());
+        assert_eq!(line["effective_path"], "/short");
+
+        let o = Observation {
+            rewrite: Some(RewriteObservation {
+                original_path: "/short",
+                effective_path: long,
+                effective_host: None,
+            }),
+            ..obs(Some(200), None)
+        };
+        let line = access_line(LogLevel::Info, &o).unwrap();
+        assert!(line.get("original_path_truncated").is_none());
+        assert_eq!(line["effective_path_truncated"], true);
+        assert_eq!(line["effective_path"].as_str().unwrap().len(), 512);
+    }
+
     #[test]
     fn debug_adds_diagnostics() {
         let line = access_line(LogLevel::Debug, &obs(Some(200), None)).unwrap();
```

- [ ] **Step 2: Run them and watch them fail**

```bash
cargo test --locked -j 4 -p gateway-telemetry
```

Expected:

```text
error[E0432]: unresolved import `crate::observation::RewriteObservation`
error[E0560]: struct `observation::Observation<'_>` has no field named `rewrite`
error: could not compile `gateway-telemetry` (lib test) due to 5 previous errors
```

- [ ] **Step 3: Implement**

Patch for `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -632,6 +632,7 @@ impl ProxyHttp for GatewayProxy {
             policy: ctx.policy_outcome,
             plugin: ctx.plugin_outcome,
             retried: ctx.retried,
+            rewrite: None,
         };
         self.telemetry.observe(&obs);
         if let Some(line) = access_line(events::level().into(), &obs) {
```

Patch for `crates/gateway-telemetry/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-telemetry/src/lib.rs b/crates/gateway-telemetry/src/lib.rs
--- a/crates/gateway-telemetry/src/lib.rs
+++ b/crates/gateway-telemetry/src/lib.rs
@@ -13,6 +13,6 @@ mod server;
 
 pub use logs::{LogLevel, access_line, should_log};
 pub use metrics::{MAX_SERIES, Metrics, OTHER, StreamGuard, UNMATCHED};
-pub use observation::{CorsOutcome, Observation, PluginOutcome, PolicyOutcome};
+pub use observation::{CorsOutcome, Observation, PluginOutcome, PolicyOutcome, RewriteObservation};
 pub use redaction::{MAX_LOGGED_PATH_BYTES, log_path};
 pub use server::{METRICS_THREAD, MetricsServer};
```

Patch for `crates/gateway-telemetry/src/logs.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-telemetry/src/logs.rs b/crates/gateway-telemetry/src/logs.rs
--- a/crates/gateway-telemetry/src/logs.rs
+++ b/crates/gateway-telemetry/src/logs.rs
@@ -78,6 +78,21 @@ pub fn access_line(level: LogLevel, obs: &Observation<'_>) -> Option<Value> {
     if let Some(cors) = obs.cors {
         map.insert("cors".into(), Value::from(cors.as_str()));
     }
+    if let Some(rewrite) = obs.rewrite {
+        for (key, value) in [
+            ("original_path", rewrite.original_path),
+            ("effective_path", rewrite.effective_path),
+        ] {
+            let (logged, cut) = log_path(value);
+            map.insert(key.into(), Value::from(logged));
+            if cut {
+                map.insert(format!("{key}_truncated"), Value::Bool(true));
+            }
+        }
+        if let Some(host) = rewrite.effective_host {
+            map.insert("effective_host".into(), Value::from(host));
+        }
+    }
     if level == LogLevel::Debug {
         map.insert("stream".into(), Value::Bool(obs.stream));
     }
```

Patch for `crates/gateway-telemetry/src/observation.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-telemetry/src/observation.rs b/crates/gateway-telemetry/src/observation.rs
--- a/crates/gateway-telemetry/src/observation.rs
+++ b/crates/gateway-telemetry/src/observation.rs
@@ -52,6 +52,17 @@ pub struct Observation<'a> {
     /// pooled upstream connection closed before answering (the gateway's
     /// only retry). The fields above describe the final try.
     pub retried: bool,
+    /// Set when the matched route has a `url_rewrite` filter (E1b).
+    pub rewrite: Option<RewriteObservation<'a>>,
+}
+
+/// What a `url_rewrite` did to this request: raw paths without the query,
+/// and the rewritten host when `hostname` is set.
+#[derive(Debug, Clone, Copy, PartialEq, Eq)]
+pub struct RewriteObservation<'a> {
+    pub original_path: &'a str,
+    pub effective_path: &'a str,
+    pub effective_host: Option<&'a str>,
 }
 
 /// Result of the route's native policies (V4). Reasons are a closed set.
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
cargo test --locked -j 4 -p gateway-telemetry
```

Expected:

```text
test result: ok. 49 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out
test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

Whole suite and lint:

```bash
cargo test --locked -j 4 --workspace 2>&1 | grep -E "^test result|FAILED|^error" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
all green
```

```bash
cargo fmt --all -- --check && cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
```

Expected:

```text
(fmt: no output)
Finished `dev` profile [unoptimized + debuginfo] target(s)
```

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime/src/proxy.rs \
  crates/gateway-telemetry/src/lib.rs \
  crates/gateway-telemetry/src/logs.rs \
  crates/gateway-telemetry/src/observation.rs
git commit -m "feat(telemetry): original_path, effective_path and effective_host in the access log (E1b)"
```

---

### Task 4: Request side: filters computed at step 8, applied to the upstream request, version routing and the Lua input

Spec §5.5 (request headers), §5.6, §6, §7 steps 8, 10 and 11, §9.2. `rewrite.rs` computes the effective request once, after the body-size check and before the policy step; `upstream_request_filter` applies it after `sanitize_forwarding_headers` and before the Lua mutations (header operations, then `set_uri`, then `Host`); the downstream request is never touched, so logging, `is_stream_request` and the retry see the original. Plugins see the effective path and the modified headers. End-to-end tests cover every row of spec §6 through the shipped example.

**Files:**
- Create: `crates/gateway-runtime/src/rewrite.rs`, `tests/integration/test_route_filters.py`, `tests/integration/test_version_routing.py`
- Modify: `crates/gateway-runtime/src/lib.rs`, `crates/gateway-runtime/src/plugin_step.rs`, `crates/gateway-runtime/src/proxy.rs`, `tests/integration/test_lua.py`, `tests/integration/upstreams.py`

**Interfaces:**
- Consumes: Tasks 1–3: `CompiledFilters`, `effective`, `Operations`, `select_route_match`, `RewriteObservation`; E1a's `RequestCtx`, `sanitize_forwarding_headers`, `plugin_step`.
- Produces:
  - `rewrite.rs` (crate-private): `Rewrite { effective: Effective }`, `compute(route, match_index, session) -> Option<Rewrite>`, `plugin_view(...)`, `apply(route, rewrite, request) -> Result<()>`.
  - `RequestCtx.rewrite: Option<Rewrite>`; `plugin_step::run(..., rewrite: Option<&Rewrite>)`; access log `original_path`, `effective_path`, `effective_host` for routes with `url_rewrite`.
  - E2E: `test_route_filters.py` (request side), `test_version_routing.py`, `test_lua.py::test_plugins_see_the_effective_path_and_the_modified_headers`; the H2 test upstream reports its `:authority` in the `x-upstream-authority` response header (decision 16).

- [ ] **Step 1: Write the failing tests**

Patch for `crates/gateway-runtime/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/lib.rs b/crates/gateway-runtime/src/lib.rs
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -18,6 +18,7 @@ mod policy_step;
 mod proxy;
 mod reload;
 mod restart;
+mod rewrite;
 mod server;
 mod snapshot;
 mod telemetry;
```

Create `crates/gateway-runtime/src/rewrite.rs`:

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
    use serde_json::{Value, json};

    fn versioning() -> Value {
        serde_json::from_str(include_str!(
            "../../../examples/standalone/gateway-versioning.json"
        ))
        .unwrap()
    }

    fn compile(doc: &Value) -> CompiledConfig {
        compile_config(
            parse_config(doc.to_string().as_bytes()).unwrap(),
            &CompileContext::standalone(),
        )
        .unwrap()
    }

    fn route<'a>(config: &'a CompiledConfig, id: &str) -> (&'a CompiledRoute, usize) {
        let route = config.routes.iter().find(|r| r.id == id).unwrap();
        (route, 0)
    }

    fn request(target: &str, headers: &[(&str, &str)]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", target.as_bytes(), None).unwrap();
        for (name, value) in headers {
            request.append_header(name.to_string(), *value).unwrap();
        }
        request
    }

    fn values(request: &RequestHeader, name: &str) -> Vec<String> {
        request
            .headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap().to_string())
            .collect()
    }

    #[test]
    fn a_route_without_request_filters_has_no_rewrite() {
        let config = compile(&versioning());
        let (default, index) = route(&config, "orders-default");
        assert!(compute(default, index, &request("/orders/7", &[])).is_none());

        let mut doc = versioning();
        doc["spec"]["routes"][3]["filters"] = json!([
            { "type": "response_header_modifier", "set": [{ "name": "cache-control", "value": "private" }] }
        ]);
        let config = compile(&doc);
        let (default, index) = route(&config, "orders-default");
        assert!(compute(default, index, &request("/orders/7", &[])).is_none());
    }

    #[test]
    fn a_prefix_rewrite_replaces_the_target_and_keeps_the_query() {
        let config = compile(&versioning());
        let (v1, index) = route(&config, "orders-v1");
        let original = request("/v1/orders/7?x=1", &[("host", "api.example.com")]);
        let rewrite = compute(v1, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(v1, Some(&rewrite), &mut upstream).unwrap();
        assert_eq!(upstream.uri.to_string(), "/orders/7?x=1");
        assert_eq!(values(&upstream, "host"), ["api.example.com"]);
        // The downstream request is a separate value and stays as received.
        assert_eq!(original.uri.to_string(), "/v1/orders/7?x=1");
    }

    #[test]
    fn the_header_modifier_runs_and_the_path_is_left_alone() {
        let config = compile(&versioning());
        let (v2, index) = route(&config, "orders-v2-header");
        let original = request(
            "/orders/7",
            &[("api-version", "2"), ("api-version", "3"), ("x-keep", "1")],
        );
        let rewrite = compute(v2, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(v2, Some(&rewrite), &mut upstream).unwrap();
        assert!(values(&upstream, "api-version").is_empty());
        assert_eq!(values(&upstream, "x-keep"), ["1"]);
        assert_eq!(upstream.uri.to_string(), "/orders/7");
    }

    #[test]
    fn set_replaces_every_line_add_appends_and_the_host_is_rewritten() {
        let mut doc = versioning();
        doc["spec"]["routes"][3]["filters"] = json!([
            { "type": "url_rewrite", "hostname": "Orders.Internal" },
            { "type": "request_header_modifier",
              "set": [{ "name": "x-set", "value": "new" }],
              "add": [{ "name": "x-add", "value": "two" }],
              "remove": ["x-remove"] },
            { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] },
        ]);
        let config = compile(&doc);
        let (default, index) = route(&config, "orders-default");
        let original = request(
            "/orders/7?debug=1&q=2",
            &[
                ("host", "api.example.com"),
                ("x-set", "a"),
                ("x-set", "b"),
                ("x-add", "one"),
                ("x-remove", "r"),
            ],
        );
        let rewrite = compute(default, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(default, Some(&rewrite), &mut upstream).unwrap();
        assert_eq!(values(&upstream, "x-set"), ["new"]);
        assert_eq!(values(&upstream, "x-add"), ["one", "two"]);
        assert!(values(&upstream, "x-remove").is_empty());
        assert_eq!(values(&upstream, "host"), ["orders.internal"]);
        assert_eq!(upstream.uri.to_string(), "/orders/7?q=2&format=json");
        assert_eq!(rewrite.effective.host.as_deref(), Some("orders.internal"));
    }

    #[test]
    fn plugins_see_the_effective_path_and_the_modified_headers() {
        let config = compile(&versioning());
        let (v2, index) = route(&config, "orders-v2-header");
        let original = request("/orders/7?x=1", &[("api-version", "2"), ("x-keep", "1")]);
        let rewrite = compute(v2, index, &original).unwrap();
        let (path, headers) = plugin_view(v2, Some(&rewrite), &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("x-keep".to_string(), "1".to_string())]);

        let (v1, index) = route(&config, "orders-v1");
        let original = request("/v1/orders/7", &[("api-version", "2")]);
        let rewrite = compute(v1, index, &original).unwrap();
        let (path, headers) = plugin_view(v1, Some(&rewrite), &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("api-version".to_string(), "2".to_string())]);
    }

    #[test]
    fn without_filters_the_plugin_view_is_the_request_as_received() {
        let config = compile(&versioning());
        let (default, _) = route(&config, "orders-default");
        let original = request("/orders/7?x=1", &[("api-version", "9")]);
        let (path, headers) = plugin_view(default, None, &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("api-version".to_string(), "9".to_string())]);
    }
}
```

Patch for `tests/integration/test_lua.py` (apply with `git apply`):

```diff
diff --git a/tests/integration/test_lua.py b/tests/integration/test_lua.py
--- a/tests/integration/test_lua.py
+++ b/tests/integration/test_lua.py
@@ -103,6 +103,48 @@ def test_relative_plugin_root_is_resolved_against_the_config_file(start_gateway,
     assert ["x-tag", "relative"] in upstream_headers(r)
 
 
+# Echoes what the plugin sees into upstream headers (E1b spec section 7).
+SEEN = """return { before_upstream = function(ctx, config)
+  local version = ctx.headers['api-version']
+  return { request_header_mutations = {
+    { op = 'set', name = 'x-seen-path', values = { ctx.path } },
+    { op = 'set', name = 'x-seen-version', values = { version and version[1] or 'none' } },
+    { op = 'set', name = 'x-seen-auth', values = { ctx.headers['authorization'] and 'yes' or 'no' } },
+    { op = 'set', name = 'x-from-plugin', values = { 'p' } },
+  } } end }"""
+
+
+def test_plugins_see_the_effective_path_and_the_modified_headers(start_gateway, echo, port, tmp_path):
+    write_bundle(tmp_path / "bundles", "seen", SEEN)
+    config = with_plugin(make_config(port, [backend("echo", echo().address)]), "bundles", "seen")
+    # `x-from-plugin` is removed by the filter, which runs first: the plugin's own set still lands.
+    config["spec"]["routes"][0]["filters"] = [
+        {"type": "url_rewrite", "path": {"type": "replace_prefix_match", "value": "/internal"}},
+        {"type": "request_header_modifier", "set": [{"name": "api-version", "value": "2"}], "remove": ["x-from-plugin"]},
+    ]
+    gw = start_gateway(config)
+    r = httpx.get(f"{gw.url}/api/orders/7?q=1", headers={**HOST, "api-version": "1", "authorization": "Bearer t"})
+    assert r.status_code == 200
+    seen = {k: v for k, v in upstream_headers(r)}
+    # The effective path (no query) and the header as the filter set it.
+    assert seen["x-seen-path"] == "/internal/orders/7"
+    assert seen["x-seen-version"] == "2"
+    # Credentials stay hidden from the plugin and still reach the upstream.
+    assert seen["x-seen-auth"] == "no" and seen["authorization"] == "Bearer t"
+    # The plugin's mutations apply after the filter's operations.
+    assert seen["x-from-plugin"] == "p"
+    assert r.json()["path"] == "/internal/orders/7?q=1"
+
+    # Without filters the plugin sees the request as received.
+    del config["spec"]["routes"][0]["filters"]
+    gw.write_config(config)
+    status, body = gw.admin("POST", "/v1/reload")
+    assert status == 200 and body["generation"] == 2, body
+    plain = httpx.get(f"{gw.url}/api/orders/7?q=1", headers={**HOST, "api-version": "1"})
+    seen = {k: v for k, v in upstream_headers(plain)}
+    assert (seen["x-seen-path"], seen["x-seen-version"]) == ("/api/orders/7", "1")
+
+
 @pytest.mark.parametrize(
     "script",
     [
```

Create `tests/integration/test_route_filters.py`:

```python
"""Route `filters`: URL rewrite, query and request header modifiers
(E1b, spec sections 5 and 7, FR-29). The echo upstream reports the raw
request target and every header it received, and answers with a few headers
of its own (`x-upstream`, two `x-multi-resp` lines, `server`)."""

from __future__ import annotations

import copy

import httpx

from conftest import backend, make_config
from test_client_ip import log_line, send, upstream_values
from test_ip_access import reload_to
from test_policy import jwks, jwt_policy, signing_key, trust, wait_for  # noqa: F401

REWRITE_FIELDS = ("original_path", "effective_path", "effective_host", "original_path_truncated", "effective_path_truncated")


def prefix_rewrite(value: str, **extra) -> dict:
    return {"type": "url_rewrite", "path": {"type": "replace_prefix_match", "value": value}, **extra}


def filters_config(port: int, upstream: str, filters: list[dict], **kwargs) -> dict:
    """`make_config`'s `api` route (PathPrefix /api on api.localhost) with `filters`."""
    config = make_config(port, [backend("echo", upstream)], **kwargs)
    config["spec"]["routes"][0]["filters"] = filters
    return config


def test_prefix_and_full_path_rewrite(start_gateway, echo, port):
    up = echo().address
    gw = start_gateway(filters_config(port, up, [prefix_rewrite("/internal", hostname="Orders.Internal")]))
    r = send(gw, "/api/orders/7?x=1&x=2")
    assert r.status_code == 200
    # The query is untouched; the Host is the rewritten, lowercased hostname.
    assert r.json()["path"] == "/internal/orders/7?x=1&x=2"
    assert upstream_values(r, "host") == ["orders.internal"]
    line = log_line(gw, "/api/orders/7")
    assert line["path"] == "/api/orders/7"
    assert (line["original_path"], line["effective_path"]) == ("/api/orders/7", "/internal/orders/7")
    assert line["effective_host"] == "orders.internal"
    assert "original_path_truncated" not in line and "path_truncated" not in line

    # The bare prefix and a trailing slash.
    assert send(gw, "/api").json()["path"] == "/internal"
    assert send(gw, "/api/").json()["path"] == "/internal/"

    # A prefix that is not at a segment boundary does not match the route.
    assert send(gw, "/apix/1").status_code == 404

    # replace_full_path, and no hostname: the Host stays as received and no
    # effective_host is logged.
    full = [{"type": "url_rewrite", "path": {"type": "replace_full_path", "value": "/health"}}]
    reload_to(gw, filters_config(port, up, full), 2)
    r = send(gw, "/api/anything/at/all?y=1")
    assert r.json()["path"] == "/health?y=1"
    assert upstream_values(r, "host") == ["api.localhost"]
    line = log_line(gw, "/api/anything/at/all")
    assert (line["original_path"], line["effective_path"]) == ("/api/anything/at/all", "/health")
    assert "effective_host" not in line

    # A host-only rewrite keeps the path but still logs both paths.
    reload_to(gw, filters_config(port, up, [{"type": "url_rewrite", "hostname": "svc.internal"}]), 3)
    r = send(gw, "/api/keep?z=1")
    assert r.json()["path"] == "/api/keep?z=1"
    assert upstream_values(r, "host") == ["svc.internal"]
    line = log_line(gw, "/api/keep")
    assert (line["original_path"], line["effective_path"], line["effective_host"]) == ("/api/keep", "/api/keep", "svc.internal")


def test_host_rewrite_reaches_http2_upstreams(start_gateway, h2c_server, port):
    config = make_config(port, [backend("h2", h2c_server.address, protocol="HTTP2")])
    config["spec"]["routes"][0]["filters"] = [prefix_rewrite("/internal", hostname="orders.internal")]
    gw = start_gateway(config)
    r = send(gw, "/api/orders/7?x=1")
    assert r.status_code == 200
    # `:authority` is built from the rewritten Host, and the path is rewritten.
    assert r.headers["x-upstream-authority"] == "orders.internal"
    assert r.json()["path"] == "/internal/orders/7?x=1"


def test_encoded_path_bytes_are_kept_and_never_decoded(start_gateway, echo, port):
    gw = start_gateway(filters_config(port, echo().address, [prefix_rewrite("/in%2Fternal")]))
    r = send(gw, "/api/a%2Fb%3Fc%25/%7Euser;p=1?q=%2F")
    assert r.json()["path"] == "/in%2Fternal/a%2Fb%3Fc%25/%7Euser;p=1?q=%2F"
    # The rewrite never decodes: the matched prefix is raw too.
    assert send(gw, "/ap%69/x").status_code == 404
    line = log_line(gw, "/api/a%2Fb%3Fc%25/%7Euser;p=1")
    assert line["effective_path"] == "/in%2Fternal/a%2Fb%3Fc%25/%7Euser;p=1"


def test_query_modifier(start_gateway, echo, port):
    modifier = {
        "type": "request_query_modifier",
        "set": [{"name": "format", "value": "json"}],
        "add": [{"name": "trace", "value": "1"}],
        "remove": ["debug"],
    }
    up = echo().address
    gw = start_gateway(filters_config(port, up, [modifier]))
    assert send(gw, "/api/q?debug=1&keep=2&format=xml&debug=3").json()["path"] == "/api/q?keep=2&format=json&trace=1"
    assert send(gw, "/api/q").json()["path"] == "/api/q?format=json&trace=1"
    # An empty result drops the question mark.
    reload_to(gw, filters_config(port, up, [{"type": "request_query_modifier", "remove": ["debug"]}]), 2)
    assert send(gw, "/api/q?debug=1&debug=2").json()["path"] == "/api/q"
    # A query modifier alone is not a url_rewrite: no rewrite log fields.
    line = log_line(gw, "/api/q")
    assert not [name for name in REWRITE_FIELDS if name in line]


def test_duplicate_query_and_header_values_are_deterministic(start_gateway, echo, port):
    filters = [
        {"type": "request_query_modifier", "set": [{"name": "a", "value": "9"}], "remove": ["b"]},
        {
            "type": "request_header_modifier",
            "set": [{"name": "x-dup", "value": "only"}],
            "add": [{"name": "x-many", "value": "three"}],
            "remove": ["x-gone"],
        },
    ]
    gw = start_gateway(filters_config(port, echo().address, filters))
    r = send(gw, "/api/d?a=1&b=2&a=3&b=4&c=5", [
        ("x-dup", "1"), ("x-dup", "2"), ("x-many", "one"), ("x-many", "two"), ("x-gone", "1"), ("x-gone", "2"),
    ])
    assert r.json()["path"] == "/api/d?a=9&c=5"
    assert upstream_values(r, "x-dup") == ["only"]
    assert upstream_values(r, "x-many") == ["one", "two", "three"]
    assert upstream_values(r, "x-gone") == []


def test_request_header_modifier(start_gateway, echo, port):
    filters = [{
        "type": "request_header_modifier",
        "set": [{"name": "x-api-version", "value": "1"}],
        "add": [{"name": "x-tag", "value": "b"}],
        "remove": ["x-debug"],
    }]
    gw = start_gateway(filters_config(port, echo().address, filters))
    r = send(gw, "/api/h", [("x-api-version", "0"), ("x-tag", "a"), ("x-debug", "1"), ("x-other", "kept")])
    assert upstream_values(r, "x-api-version") == ["1"]
    assert upstream_values(r, "x-tag") == ["a", "b"]
    assert upstream_values(r, "x-debug") == []
    assert upstream_values(r, "x-other") == ["kept"]
    # The gateway's own headers come after the modifier and are not touched by it.
    assert upstream_values(r, "x-request-id") == [r.headers["x-request-id"]]
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    # No rewrite log fields without a url_rewrite.
    line = log_line(gw, "/api/h")
    assert not [name for name in REWRITE_FIELDS if name in line]


def test_protected_and_framing_headers_reach_upstream_unchanged(start_gateway, echo, port):
    filters = [
        {"type": "request_header_modifier", "set": [{"name": "x-api-version", "value": "1"}], "remove": ["x-debug"]},
        prefix_rewrite("/internal"),
    ]
    gw = start_gateway(filters_config(port, echo().address, filters))
    body = b"0123456789" * 10
    with httpx.Client(timeout=10) as c:
        r = c.post(
            f"{gw.url}/api/p?x=1",
            headers=[
                ("host", "api.localhost"), ("authorization", "Bearer abc"), ("cookie", "sid=1"),
                ("x-forwarded-for", "6.6.6.6"), ("x-request-id", "client-chosen"), ("x-debug", "1"),
            ],
            content=body,
        )
    assert r.status_code == 200
    seen = r.json()
    assert (seen["method"], seen["path"], seen["body_len"]) == ("POST", "/internal/p?x=1", len(body))
    assert upstream_values(r, "content-length") == [str(len(body))]
    assert upstream_values(r, "host") == ["api.localhost"]
    assert upstream_values(r, "authorization") == ["Bearer abc"]
    assert upstream_values(r, "cookie") == ["sid=1"]
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    assert upstream_values(r, "x-request-id") == [r.headers["x-request-id"]]
    assert r.headers["x-request-id"] != "client-chosen"
    assert upstream_values(r, "x-debug") == []


def test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth(start_gateway, echo, port, jwks, trust, signing_key):
    up = echo().address
    config = make_config(port, [backend("echo", up)])
    config["spec"]["policies"] = [jwt_policy(jwks.url)]
    secure = copy.deepcopy(config["spec"]["routes"][0])
    secure.update(id="secure", policy_ids=["jwt"], filters=[prefix_rewrite("/public")])
    secure["matches"][0]["path"]["value"] = "/secure"
    public = copy.deepcopy(config["spec"]["routes"][0])
    public.update(id="public", policy_ids=[])
    public["matches"][0]["path"]["value"] = "/public"
    config["spec"]["routes"] = [secure, public]
    gw = start_gateway(config, env=trust)

    # The rewrite lands on a public prefix, but the request is authorised by
    # the route that matched (/secure), not by the route its effective path
    # would select.
    assert send(gw, "/public/open").status_code == 200
    wait_for(lambda: send(gw, "/secure/orders", [("authorization", f"Bearer {signing_key.token('alice')}")]).status_code == 200)
    refused = send(gw, "/secure/orders/7")
    assert refused.status_code == 401
    assert refused.json()["code"] == "unauthorized"
    assert "x-upstream" not in refused.headers
    token = signing_key.token("alice")
    r = send(gw, "/secure/orders/7?x=1", [("authorization", f"Bearer {token}")])
    assert r.status_code == 200
    assert r.json()["path"] == "/public/orders/7?x=1"
    assert upstream_values(r, "authorization") == [f"Bearer {token}"]
    lines = gw.access_log(until=lambda es: {200, 401} <= {e["status"] for e in es if e["path"] == "/secure/orders/7"})
    by_status = {e["status"]: e for e in lines if e["path"] == "/secure/orders/7"}
    accepted, denied = by_status[200], by_status[401]
    expected = [("route_id", "secure"), ("jwt_policy", "jwt"), ("path", "/secure/orders/7"),
                ("original_path", "/secure/orders/7"), ("effective_path", "/public/orders/7")]
    assert [(k, accepted[k]) for k, _ in expected] == expected
    # The rejected request logs the original path, the route and the 401; both
    # paths are logged because the route has a url_rewrite.
    assert (denied["route_id"], denied["policy"], denied["jwt_policy"]) == ("secure", "auth_rejected", None)
    assert (denied["original_path"], denied["effective_path"]) == ("/secure/orders/7", "/public/orders/7")


def test_routes_without_filters_are_unchanged(start_gateway, echo, port):
    config = make_config(port, [backend("echo", echo().address)])
    config["spec"]["routes"][0]["filters"] = []  # an empty list is accepted and does nothing
    gw = start_gateway(config)
    r = send(gw, "/api/plain/%2F?x=1&x=2", [("x-a", "1"), ("x-a", "2")])
    assert r.json()["path"] == "/api/plain/%2F?x=1&x=2"
    assert upstream_values(r, "x-a") == ["1", "2"]
    assert upstream_values(r, "host") == ["api.localhost"]
    line = log_line(gw, "/api/plain/%2F")
    assert not [name for name in REWRITE_FIELDS if name in line]

```

Create `tests/integration/test_version_routing.py`:

```python
"""API version routing with the shipped example (E1b, spec section 6): the
path-prefix versions rewrite to unversioned upstream paths, the header version
wins over the path default, and a rewrite never re-routes."""

from __future__ import annotations

import json

import httpx
import pytest

from conftest import METRICS_ADDRESS, REPO, admin_socket_path
from test_client_ip import log_line

HOST = "api.example.com"


def versioning_config(port: int, v1, v2) -> dict:
    """examples/standalone/gateway-versioning.json on a free port, with the
    two echo upstreams as `orders-v1` and `orders-v2` and no JWT policy (its
    issuer is a placeholder)."""
    config = json.loads((REPO / "examples" / "standalone" / "gateway-versioning.json").read_text())
    spec = config["spec"]
    spec["listeners"][0]["address"] = f"127.0.0.1:{port}"
    spec["admin"]["socket_path"] = admin_socket_path()
    spec["telemetry"]["metrics_address"] = METRICS_ADDRESS
    for backend, upstream in zip(spec["backends"], (v1, v2)):
        backend["endpoints"][0]["address"] = upstream.address
    spec["policies"] = []
    for route in spec["routes"]:
        route["policy_ids"] = []
    return config


@pytest.fixture
def versioned(start_gateway, echo, port):
    gw = start_gateway(versioning_config(port, echo("orders-v1"), echo("orders-v2")))
    return gw


def call(gw, path: str, headers: list[tuple[str, str]] | None = None, method: str = "GET") -> httpx.Response:
    with httpx.Client(timeout=10) as c:
        return c.request(method, f"{gw.url}{path}", headers=[("host", HOST), *(headers or [])])


def received(r: httpx.Response) -> tuple[str, str, list[str]]:
    body = r.json()
    return body["upstream"], body["path"], [v for k, v in body["headers"] if k == "api-version"]


def test_version_in_the_path_is_rewritten_to_the_unversioned_upstream_path(versioned):
    assert received(call(versioned, "/v1/orders/7")) == ("orders-v1", "/orders/7", [])
    assert received(call(versioned, "/v2/orders/7?x=1")) == ("orders-v2", "/orders/7?x=1", [])
    assert received(call(versioned, "/v1/orders")) == ("orders-v1", "/orders", [])
    post = call(versioned, "/v2/orders", method="POST")
    assert post.status_code == 200 and received(post)[:2] == ("orders-v2", "/orders")
    line = log_line(versioned, "/v2/orders/7")
    assert (line["route_id"], line["backend_id"]) == ("orders-v2", "orders-v2")
    assert (line["original_path"], line["effective_path"]) == ("/v2/orders/7", "/orders/7")


def test_version_in_a_header_wins_over_the_path_default(versioned):
    # `orders-v2-header` and `orders-default` match the same prefix; the one
    # with a header predicate wins, and it strips the selector.
    assert received(call(versioned, "/orders/7", [("api-version", "2")])) == ("orders-v2", "/orders/7", [])
    line = log_line(versioned, "/orders/7")
    assert line["route_id"] == "orders-v2-header"
    # neither route rewrites the path
    assert "original_path" not in line and "effective_path" not in line


def test_no_version_and_unknown_versions_use_the_default_route(versioned):
    assert received(call(versioned, "/orders/7")) == ("orders-v1", "/orders/7", [])
    # No route asks for 3: the default route serves it and the header is not removed.
    assert received(call(versioned, "/orders/8", [("api-version", "3")])) == ("orders-v1", "/orders/8", ["3"])
    assert log_line(versioned, "/orders/8")["route_id"] == "orders-default"


def test_repeated_selector_lines_match_when_any_value_is_equal_and_all_are_removed(versioned):
    r = call(versioned, "/orders/9", [("api-version", "1"), ("api-version", "2")])
    assert received(r) == ("orders-v2", "/orders/9", [])
    assert log_line(versioned, "/orders/9")["route_id"] == "orders-v2-header"


def test_an_encoded_slash_never_becomes_a_path_separator(versioned):
    r = call(versioned, "/v1%2Forders/7")
    assert r.status_code == 404
    assert r.json()["code"] == "no_route"
    assert call(versioned, "/v1%2forders/7").status_code == 404


def test_the_rewritten_path_is_not_routed_again(versioned):
    # `/v1/orders/x` is rewritten to `/orders/x`, which `orders-default` would
    # also match: the request stays with `orders-v1` and its backend.
    r = call(versioned, "/v1/orders/x", [("api-version", "2")])
    assert received(r)[0] == "orders-v1"
    # The header was not stripped: `orders-v1` has no header modifier.
    assert received(r)[2] == ["2"]
    line = log_line(versioned, "/v1/orders/x")
    assert (line["route_id"], line["backend_id"]) == ("orders-v1", "orders-v1")
```

Patch for `tests/integration/upstreams.py` (apply with `git apply`):

```diff
diff --git a/tests/integration/upstreams.py b/tests/integration/upstreams.py
--- a/tests/integration/upstreams.py
+++ b/tests/integration/upstreams.py
@@ -629,9 +629,15 @@ class H2cServer:
 
     def _respond(self, h2conn, stream_id: int, headers: dict) -> None:
         body = json.dumps({"upstream": self.name, "protocol": "h2", "path": headers.get(":path")}).encode()
+        # The authority is a header, not a body field, so `test_h2c_upstream` still sees the same JSON.
         h2conn.send_headers(
             stream_id,
-            [(":status", "200"), ("content-type", "application/json"), ("content-length", str(len(body)))],
+            [
+                (":status", "200"),
+                ("content-type", "application/json"),
+                ("content-length", str(len(body))),
+                ("x-upstream-authority", headers.get(":authority") or ""),
+            ],
         )
         h2conn.send_data(stream_id, body, end_stream=True)
 
```

- [ ] **Step 2: Run them and watch them fail**

```bash
cargo test --locked -j 4 -p gateway-runtime --lib
```

Expected:

```text
error[E0425]: cannot find type `CompiledRoute` in this scope
error[E0425]: cannot find type `RequestHeader` in this scope
error[E0425]: cannot find function `apply` in this scope
error[E0433]: cannot find type `RequestHeader` in this scope
error[E0425]: cannot find function `compute` in this scope
error[E0425]: cannot find function `plugin_view` in this scope
error: could not compile `gateway-runtime` (lib test) due to 17 previous errors; 1 warning emitted
```

```bash
cargo build --release --locked -j 4 -p gatewayd
```

Expected:

```text
Finished `release` profile [optimized] target(s)
```

```bash
$PY -m pytest -q -p no:cacheprovider tests/integration/test_route_filters.py tests/integration/test_version_routing.py tests/integration/test_lua.py
```

Expected:

```text
FAILED tests/integration/test_route_filters.py::test_prefix_and_full_path_rewrite
FAILED tests/integration/test_route_filters.py::test_host_rewrite_reaches_http2_upstreams
FAILED tests/integration/test_route_filters.py::test_encoded_path_bytes_are_kept_and_never_decoded
FAILED tests/integration/test_route_filters.py::test_query_modifier - Asserti...
FAILED tests/integration/test_route_filters.py::test_duplicate_query_and_header_values_are_deterministic
FAILED tests/integration/test_route_filters.py::test_request_header_modifier
FAILED tests/integration/test_route_filters.py::test_protected_and_framing_headers_reach_upstream_unchanged
FAILED tests/integration/test_route_filters.py::test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth
12 failed, 17 passed
```

- [ ] **Step 3: Implement**

Patch for `crates/gateway-runtime/src/plugin_step.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/plugin_step.rs b/crates/gateway-runtime/src/plugin_step.rs
--- a/crates/gateway-runtime/src/plugin_step.rs
+++ b/crates/gateway-runtime/src/plugin_step.rs
@@ -14,6 +14,8 @@ use gateway_lua::{
 };
 use pingora::http::RequestHeader;
 
+use crate::rewrite::{self, Rewrite};
+
 /// A bundle or plugin config is not acceptable (exit 1).
 pub const PLUGIN_INVALID: &str = "PLUGIN_INVALID";
 /// A bundle file or the plugin root cannot be read, or the executor cannot
@@ -205,21 +207,24 @@ pub(crate) async fn run(
     route: &CompiledRoute,
     request: &RequestHeader,
     request_id: &str,
+    rewrite: Option<&Rewrite>,
 ) -> Result<Vec<HeaderMutation>, (u16, &'static str)> {
     if route.plugin_ids.is_empty() {
         return Ok(Vec::new());
     }
     let failed = (500, "plugin_failed");
     let set = plugins.ok_or(failed)?;
+    // The effective path and the headers after the route's request header
+    // modifier (E1b); the request as received when the route has no filters.
+    let (path, headers) = rewrite::plugin_view(route, rewrite, request);
     let input = PluginInput::new(
         request.method.as_str(),
-        request.uri.path(),
+        &path,
         &route.id,
         request_id,
-        request
-            .headers
+        headers
             .iter()
-            .filter_map(|(name, value)| Some((name.as_str(), value.to_str().ok()?))),
+            .map(|(name, value)| (name.as_str(), value.as_str())),
     );
     let mut mutations = Vec::new();
     for id in &route.plugin_ids {
```

Patch for `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -8,11 +8,12 @@ use async_trait::async_trait;
 use bytes::Bytes;
 use gateway_config::{
     BackendProtocol, PreflightDecision, RequestMeta, has_dot_segment, select_preflight,
-    select_route, single_origin,
+    select_route_match, single_origin,
 };
 use gateway_policy::{Identity, Rejection};
 use gateway_telemetry::{
-    CorsOutcome, Observation, PluginOutcome, PolicyOutcome, StreamGuard, access_line,
+    CorsOutcome, Observation, PluginOutcome, PolicyOutcome, RewriteObservation, StreamGuard,
+    access_line,
 };
 use pingora::http::{RequestHeader, ResponseHeader};
 use pingora::protocols::{ALPN, Digest};
@@ -31,6 +32,7 @@ use crate::lifecycle::Lifecycle;
 use crate::limits::{InFlight, InFlightPermit, request_head_bytes};
 use crate::plugin_step;
 use crate::policy_step;
+use crate::rewrite::{self, Rewrite};
 use crate::snapshot::{Snapshot, SnapshotStore};
 
 /// Pingora adapter for one listener. Every request pins one snapshot in
@@ -87,6 +89,10 @@ pub struct RequestCtx {
     body_bytes: u64,
     /// The request opens a long-lived stream (see `is_stream_request`).
     stream: bool,
+    /// The request as the upstream will see it (E1b); `None` when the
+    /// route's filters leave the request alone. Computed once, in
+    /// `request_filter`.
+    rewrite: Option<Rewrite>,
     /// Validated header mutations from the route's plugins.
     header_mutations: Vec<gateway_lua::HeaderMutation>,
     /// Set by the policy step when the route's JWT policy accepted the token.
@@ -142,6 +148,7 @@ impl RequestCtx {
             body_limit,
             body_bytes: 0,
             stream: false,
+            rewrite: None,
             header_mutations: Vec::new(),
             identity: None,
             policy_outcome: None,
@@ -217,11 +224,11 @@ impl ProxyHttp for GatewayProxy {
         // 3. Route match; a CORS preflight is routed with its
         // Access-Control-Request-Method (§3.4).
         let preflight = select_preflight(snapshot.config(), &meta);
-        let route = match &preflight {
-            Some(preflight) => Some(preflight.route),
-            None => select_route(snapshot.config(), &meta),
+        let selected = match &preflight {
+            Some(preflight) => Some((preflight.route, 0)),
+            None => select_route_match(snapshot.config(), &meta),
         };
-        let Some(route) = route else {
+        let Some((route, match_index)) = selected else {
             return respond(session, ctx, 404, "no_route").await;
         };
         ctx.route_index = snapshot
@@ -307,6 +314,10 @@ impl ProxyHttp for GatewayProxy {
             return respond(session, ctx, 413, "body_too_large").await;
         }
 
+        // 8. Route filters: the effective request, computed once from the
+        // original one (§5.6). Nothing below changes the downstream request.
+        ctx.rewrite = rewrite::compute(route, match_index, session.req_header());
+
         // 9. JWT, then rate limits; the `client_ip` key is the resolved client.
         ctx.policy_outcome = (!route.policy_ids.is_empty()).then_some(PolicyOutcome::Allowed);
         match policy_step::enforce(&snapshot, route, session.req_header(), client) {
@@ -325,6 +336,7 @@ impl ProxyHttp for GatewayProxy {
             route,
             session.req_header(),
             &ctx.request_id,
+            ctx.rewrite.as_ref(),
         )
         .await;
         if !route.plugin_ids.is_empty() {
@@ -454,6 +466,13 @@ impl ProxyHttp for GatewayProxy {
             None => peer_ip(session).map(|ip| ip.to_string()),
         };
         sanitize_forwarding_headers(upstream_request, forwarded_for.as_deref())?;
+        // Route filters (§5.6): request header modifier, then URL and host
+        // rewrite; Lua mutations come after, so a plugin can re-set a
+        // header the filter removed.
+        if let Some(index) = ctx.route_index {
+            let route = &ctx.snapshot.config().routes[index];
+            rewrite::apply(route, ctx.rewrite.as_ref(), upstream_request)?;
+        }
         plugin_step::apply(upstream_request, &ctx.header_mutations)?;
         upstream_request.insert_header("x-request-id", ctx.request_id.as_str())
     }
@@ -594,6 +613,9 @@ impl ProxyHttp for GatewayProxy {
         let error = ctx.error.or_else(|| e.map(|e| classify(e).1));
         let config = ctx.snapshot.config();
         let route_id = ctx.route_index.map(|i| config.routes[i].id.as_str());
+        let route_filters = ctx
+            .route_index
+            .and_then(|i| config.routes[i].filters.as_ref());
         let peer = peer_ip(session);
         let client = ctx.client.as_ref();
         let request = session.req_header();
@@ -632,7 +654,19 @@ impl ProxyHttp for GatewayProxy {
             policy: ctx.policy_outcome,
             plugin: ctx.plugin_outcome,
             retried: ctx.retried,
-            rewrite: None,
+            rewrite: route_filters.is_some_and(|f| f.rewrite.is_some()).then(|| {
+                RewriteObservation {
+                    original_path: request.uri.path(),
+                    effective_path: ctx
+                        .rewrite
+                        .as_ref()
+                        .map_or(request.uri.path(), |r| r.effective.path.as_str()),
+                    effective_host: ctx
+                        .rewrite
+                        .as_ref()
+                        .and_then(|r| r.effective.host.as_deref()),
+                }
+            }),
         };
         self.telemetry.observe(&obs);
         if let Some(line) = access_line(events::level().into(), &obs) {
```

Create `crates/gateway-runtime/src/rewrite.rs`:

```rust
//! Route filters on the request path (E1 spec §5.5 and §5.6): the request
//! as the upstream will see it is computed once, in `request_filter`, from
//! the original request, and applied in `upstream_request_filter`. The
//! downstream request is never changed, so the access log, stream detection
//! and the ADR-019 retry (which rebuilds the upstream request per try) all
//! see the original.

use gateway_config::{CompiledRoute, Effective, Operations};
use pingora::http::RequestHeader;
use pingora::{Error, ErrorType, Result};

/// The path, query and host the upstream is sent. Only built for a route
/// whose filters can change the request.
#[derive(Debug, Clone)]
pub(crate) struct Rewrite {
    pub(crate) effective: Effective,
}

/// The effective request of `request` on `route`, which `match_index` of its
/// `matches` selected; `None` when the route's filters leave the request
/// alone (no `filters`, or response header changes only).
pub(crate) fn compute(
    route: &CompiledRoute,
    match_index: usize,
    request: &RequestHeader,
) -> Option<Rewrite> {
    let filters = route.filters.as_ref()?;
    if filters.rewrite.is_none() && filters.query.is_none() && filters.request_headers.is_none() {
        return None;
    }
    let effective = filters.effective(
        &route.matches[match_index].path,
        request.uri.path(),
        request.uri.query(),
    );
    Some(Rewrite { effective })
}

/// What a Lua plugin is shown: the effective path (without the query) and
/// the request headers after the request header modifier. Without a rewrite
/// this is the request exactly as received. Credential headers are removed
/// later, by `PluginInput`.
pub(crate) fn plugin_view(
    route: &CompiledRoute,
    rewrite: Option<&Rewrite>,
    request: &RequestHeader,
) -> (String, Vec<(String, String)>) {
    let mut headers: Vec<(String, String)> = request
        .headers
        .iter()
        .filter_map(|(name, value)| {
            Some((name.as_str().to_string(), value.to_str().ok()?.to_string()))
        })
        .collect();
    let Some(rewrite) = rewrite else {
        return (request.uri.path().to_string(), headers);
    };
    if let Some(operations) = request_header_operations(route) {
        operations.apply_to_headers(&mut headers);
    }
    (rewrite.effective.path.clone(), headers)
}

fn request_header_operations(route: &CompiledRoute) -> Option<&Operations> {
    route.filters.as_ref()?.request_headers.as_ref()
}

/// Applies the route's request header modifier, then the URL and host
/// rewrite, to the request sent upstream. A filter cannot fail at runtime:
/// every value was validated at check time, so an error here is a bug and
/// ends the request with a 500, never a request the upstream misreads.
pub(crate) fn apply(
    route: &CompiledRoute,
    rewrite: Option<&Rewrite>,
    upstream: &mut RequestHeader,
) -> Result<()> {
    let Some(rewrite) = rewrite else {
        return Ok(());
    };
    if let Some(operations) = request_header_operations(route) {
        for name in &operations.remove {
            upstream.remove_header(name.as_str());
        }
        for (name, value) in &operations.set {
            upstream.insert_header(name.clone(), value.as_str())?;
        }
        for (name, value) in &operations.add {
            upstream.append_header(name.clone(), value.as_str())?;
        }
    }
    let target = rewrite.effective.target();
    let unchanged = upstream
        .uri
        .path_and_query()
        .is_some_and(|current| current.as_str() == target);
    if !unchanged {
        let mut parts = upstream.uri.clone().into_parts();
        parts.path_and_query = Some(target.parse().map_err(|e| {
            Error::because(ErrorType::InternalError, "effective target is invalid", e)
        })?);
        let uri = TryFrom::try_from(parts).map_err(|e| {
            Error::because(ErrorType::InternalError, "effective target is invalid", e)
        })?;
        upstream.set_uri(uri);
    }
    if let Some(host) = &rewrite.effective.host {
        // Pingora builds the upstream URI authority (h1 and h2 alike) from
        // `Host` after this callback.
        upstream.insert_header("host", host.as_str())?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
    use serde_json::{Value, json};

    fn versioning() -> Value {
        serde_json::from_str(include_str!(
            "../../../examples/standalone/gateway-versioning.json"
        ))
        .unwrap()
    }

    fn compile(doc: &Value) -> CompiledConfig {
        compile_config(
            parse_config(doc.to_string().as_bytes()).unwrap(),
            &CompileContext::standalone(),
        )
        .unwrap()
    }

    fn route<'a>(config: &'a CompiledConfig, id: &str) -> (&'a CompiledRoute, usize) {
        let route = config.routes.iter().find(|r| r.id == id).unwrap();
        (route, 0)
    }

    fn request(target: &str, headers: &[(&str, &str)]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", target.as_bytes(), None).unwrap();
        for (name, value) in headers {
            request.append_header(name.to_string(), *value).unwrap();
        }
        request
    }

    fn values(request: &RequestHeader, name: &str) -> Vec<String> {
        request
            .headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap().to_string())
            .collect()
    }

    #[test]
    fn a_route_without_request_filters_has_no_rewrite() {
        let config = compile(&versioning());
        let (default, index) = route(&config, "orders-default");
        assert!(compute(default, index, &request("/orders/7", &[])).is_none());

        let mut doc = versioning();
        doc["spec"]["routes"][3]["filters"] = json!([
            { "type": "response_header_modifier", "set": [{ "name": "cache-control", "value": "private" }] }
        ]);
        let config = compile(&doc);
        let (default, index) = route(&config, "orders-default");
        assert!(compute(default, index, &request("/orders/7", &[])).is_none());
    }

    #[test]
    fn a_prefix_rewrite_replaces_the_target_and_keeps_the_query() {
        let config = compile(&versioning());
        let (v1, index) = route(&config, "orders-v1");
        let original = request("/v1/orders/7?x=1", &[("host", "api.example.com")]);
        let rewrite = compute(v1, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(v1, Some(&rewrite), &mut upstream).unwrap();
        assert_eq!(upstream.uri.to_string(), "/orders/7?x=1");
        assert_eq!(values(&upstream, "host"), ["api.example.com"]);
        // The downstream request is a separate value and stays as received.
        assert_eq!(original.uri.to_string(), "/v1/orders/7?x=1");
    }

    #[test]
    fn the_header_modifier_runs_and_the_path_is_left_alone() {
        let config = compile(&versioning());
        let (v2, index) = route(&config, "orders-v2-header");
        let original = request(
            "/orders/7",
            &[("api-version", "2"), ("api-version", "3"), ("x-keep", "1")],
        );
        let rewrite = compute(v2, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(v2, Some(&rewrite), &mut upstream).unwrap();
        assert!(values(&upstream, "api-version").is_empty());
        assert_eq!(values(&upstream, "x-keep"), ["1"]);
        assert_eq!(upstream.uri.to_string(), "/orders/7");
    }

    #[test]
    fn set_replaces_every_line_add_appends_and_the_host_is_rewritten() {
        let mut doc = versioning();
        doc["spec"]["routes"][3]["filters"] = json!([
            { "type": "url_rewrite", "hostname": "Orders.Internal" },
            { "type": "request_header_modifier",
              "set": [{ "name": "x-set", "value": "new" }],
              "add": [{ "name": "x-add", "value": "two" }],
              "remove": ["x-remove"] },
            { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] },
        ]);
        let config = compile(&doc);
        let (default, index) = route(&config, "orders-default");
        let original = request(
            "/orders/7?debug=1&q=2",
            &[
                ("host", "api.example.com"),
                ("x-set", "a"),
                ("x-set", "b"),
                ("x-add", "one"),
                ("x-remove", "r"),
            ],
        );
        let rewrite = compute(default, index, &original).unwrap();
        let mut upstream = original.clone();
        apply(default, Some(&rewrite), &mut upstream).unwrap();
        assert_eq!(values(&upstream, "x-set"), ["new"]);
        assert_eq!(values(&upstream, "x-add"), ["one", "two"]);
        assert!(values(&upstream, "x-remove").is_empty());
        assert_eq!(values(&upstream, "host"), ["orders.internal"]);
        assert_eq!(upstream.uri.to_string(), "/orders/7?q=2&format=json");
        assert_eq!(rewrite.effective.host.as_deref(), Some("orders.internal"));
    }

    #[test]
    fn plugins_see_the_effective_path_and_the_modified_headers() {
        let config = compile(&versioning());
        let (v2, index) = route(&config, "orders-v2-header");
        let original = request("/orders/7?x=1", &[("api-version", "2"), ("x-keep", "1")]);
        let rewrite = compute(v2, index, &original).unwrap();
        let (path, headers) = plugin_view(v2, Some(&rewrite), &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("x-keep".to_string(), "1".to_string())]);

        let (v1, index) = route(&config, "orders-v1");
        let original = request("/v1/orders/7", &[("api-version", "2")]);
        let rewrite = compute(v1, index, &original).unwrap();
        let (path, headers) = plugin_view(v1, Some(&rewrite), &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("api-version".to_string(), "2".to_string())]);
    }

    #[test]
    fn without_filters_the_plugin_view_is_the_request_as_received() {
        let config = compile(&versioning());
        let (default, _) = route(&config, "orders-default");
        let original = request("/orders/7?x=1", &[("api-version", "9")]);
        let (path, headers) = plugin_view(default, None, &original);
        assert_eq!(path, "/orders/7");
        assert_eq!(headers, [("api-version".to_string(), "9".to_string())]);
    }
}
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
cargo test --locked -j 4 -p gateway-runtime --lib
```

Expected:

```text
test result: ok. 158 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

```bash
cargo build --release --locked -j 4 -p gatewayd
```

Expected:

```text
Finished `release` profile [optimized] target(s)
```

```bash
$PY -m pytest -q -p no:cacheprovider tests/integration/test_route_filters.py tests/integration/test_version_routing.py tests/integration/test_lua.py
```

Expected:

```text
29 passed
```

Whole suite and lint:

```bash
cargo test --locked -j 4 --workspace 2>&1 | grep -E "^test result|FAILED|^error" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
all green
```

```bash
cargo fmt --all -- --check && cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
```

Expected:

```text
(fmt: no output)
Finished `dev` profile [unoptimized + debuginfo] target(s)
```

```bash
$PY -m pytest -q -p no:cacheprovider tests/integration
```

Expected:

```text
225 passed
```

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime/src/lib.rs \
  crates/gateway-runtime/src/plugin_step.rs \
  crates/gateway-runtime/src/proxy.rs \
  crates/gateway-runtime/src/rewrite.rs \
  tests/integration/test_lua.py \
  tests/integration/test_route_filters.py \
  tests/integration/test_version_routing.py \
  tests/integration/upstreams.py
git commit -m "feat(runtime): request filters, URL and host rewrite, version routing and Lua input (E1b)"
```

---

### Task 5: Response side: the response header modifier at step 12, and the `Vary` merge that keeps unreadable lines

Spec §5.5 (response headers), §7 step 12. `apply_response` runs in `upstream_response_filter` on the final upstream head only (status 101 or 200 and above), before CORS. It also folds the E1a deferred Minor T6 M2: `cors::merge_vary` kept only readable `Vary` lines, so an upstream `Vary` line with non-visible-ASCII bytes would have been lost; it is now kept and `Origin` is appended as a separate line.

**Files:**
- Modify: `crates/gateway-runtime/src/cors.rs`, `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/src/rewrite.rs`, `tests/integration/test_route_filters.py`

**Interfaces:**
- Consumes: Task 4's `rewrite.rs`, `RequestCtx.rewrite`; Task 1's `CompiledFilters.response_headers`; E1a's `cors::merge_vary`.
- Produces:
  - `rewrite::apply_response(route, response) -> Result<()>` (remove, then set by `insert_header`, then add by `append_header`).
  - `cors::merge_vary` keeps every non-visible-ASCII `Vary` line and adds `Origin` as its own line.
  - E2E: `test_response_header_modifier` (including a 413 that is not modified), `test_response_modifier_and_cors_share_vary`, `test_response_modifier_keeps_sse_and_chunked_streaming`.

- [ ] **Step 1: Write the failing tests**

Patch for `crates/gateway-runtime/src/cors.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/cors.rs b/crates/gateway-runtime/src/cors.rs
--- a/crates/gateway-runtime/src/cors.rs
+++ b/crates/gateway-runtime/src/cors.rs
@@ -185,6 +185,32 @@ mod tests {
         assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
     }
 
+    #[test]
+    fn an_unreadable_vary_line_is_kept_and_ours_is_added_beside_it() {
+        let mut r = response(200, &[("vary", "accept")]);
+        r.append_header("vary", &b"x-\xffbad"[..]).unwrap();
+        merge_vary(&mut r, "Origin").unwrap();
+        let lines: Vec<Vec<u8>> = r
+            .headers
+            .get_all("vary")
+            .iter()
+            .map(|v| v.as_bytes().to_vec())
+            .collect();
+        assert_eq!(
+            lines,
+            [
+                b"accept".to_vec(),
+                b"x-\xffbad".to_vec(),
+                b"Origin".to_vec()
+            ]
+        );
+        // Already named on a readable line: nothing is added.
+        let mut r = response(200, &[("vary", "origin")]);
+        r.append_header("vary", &b"\xff"[..]).unwrap();
+        merge_vary(&mut r, "Origin").unwrap();
+        assert_eq!(r.headers.get_all("vary").iter().count(), 2);
+    }
+
     #[test]
     fn actual_responses_lose_upstream_cors_headers() {
         let policy = cors(true, &["x-request-id"]);
```

Patch for `crates/gateway-runtime/src/rewrite.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/rewrite.rs b/crates/gateway-runtime/src/rewrite.rs
--- a/crates/gateway-runtime/src/rewrite.rs
+++ b/crates/gateway-runtime/src/rewrite.rs
@@ -260,4 +260,87 @@ mod tests {
         assert_eq!(path, "/orders/7");
         assert_eq!(headers, [("api-version".to_string(), "9".to_string())]);
     }
+
+    fn response(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
+        let mut response = ResponseHeader::build(status, None).unwrap();
+        for (name, value) in headers {
+            response.append_header(name.to_string(), *value).unwrap();
+        }
+        response
+    }
+
+    fn response_values(response: &ResponseHeader, name: &str) -> Vec<String> {
+        response
+            .headers
+            .get_all(name)
+            .iter()
+            .map(|v| v.to_str().unwrap().to_string())
+            .collect()
+    }
+
+    fn with_response_filter() -> CompiledConfig {
+        let mut doc = versioning();
+        doc["spec"]["routes"][3]["filters"] = json!([
+            { "type": "response_header_modifier",
+              "set": [{ "name": "cache-control", "value": "private" }],
+              "add": [{ "name": "vary", "value": "accept" }],
+              "remove": ["server", "x-multi"] }
+        ]);
+        compile(&doc)
+    }
+
+    #[test]
+    fn the_response_modifier_changes_final_heads_only() {
+        let config = with_response_filter();
+        let (default, _) = route(&config, "orders-default");
+        let upstream = [
+            ("cache-control", "no-cache"),
+            ("cache-control", "max-age=1"),
+            ("vary", "origin"),
+            ("server", "py"),
+            ("x-multi", "1"),
+            ("x-multi", "2"),
+            ("x-keep", "k"),
+        ];
+        for status in [200, 204, 404, 502, 101] {
+            let mut head = response(status, &upstream);
+            apply_response(default, &mut head).unwrap();
+            assert_eq!(
+                response_values(&head, "cache-control"),
+                ["private"],
+                "{status}"
+            );
+            assert_eq!(
+                response_values(&head, "vary"),
+                ["origin", "accept"],
+                "{status}"
+            );
+            assert!(response_values(&head, "server").is_empty(), "{status}");
+            assert!(response_values(&head, "x-multi").is_empty(), "{status}");
+            assert_eq!(response_values(&head, "x-keep"), ["k"], "{status}");
+        }
+        for status in [100, 102, 103] {
+            let mut head = response(status, &upstream);
+            apply_response(default, &mut head).unwrap();
+            assert_eq!(
+                response_values(&head, "cache-control"),
+                ["no-cache", "max-age=1"],
+                "{status}"
+            );
+            assert_eq!(response_values(&head, "server"), ["py"], "{status}");
+        }
+    }
+
+    #[test]
+    fn a_route_without_a_response_modifier_leaves_the_head_alone() {
+        let config = compile(&versioning());
+        let (default, _) = route(&config, "orders-default");
+        let mut head = response(200, &[("server", "py")]);
+        apply_response(default, &mut head).unwrap();
+        assert_eq!(response_values(&head, "server"), ["py"]);
+        // Only the response modifier counts: a request-side filter does nothing here.
+        let (v2, _) = route(&config, "orders-v2-header");
+        apply_response(v2, &mut head).unwrap();
+        assert_eq!(response_values(&head, "server"), ["py"]);
+    }
 }
```

Patch for `tests/integration/test_route_filters.py` (apply with `git apply`):

```diff
diff --git a/tests/integration/test_route_filters.py b/tests/integration/test_route_filters.py
--- a/tests/integration/test_route_filters.py
+++ b/tests/integration/test_route_filters.py
@@ -1,4 +1,4 @@
-"""Route `filters`: URL rewrite, query and request header modifiers
+"""Route `filters`: URL rewrite, query, request and response header modifiers
 (E1b, spec sections 5 and 7, FR-29). The echo upstream reports the raw
 request target and every header it received, and answers with a few headers
 of its own (`x-upstream`, two `x-multi-resp` lines, `server`)."""
@@ -6,11 +6,13 @@ of its own (`x-upstream`, two `x-multi-resp` lines, `server`)."""
 from __future__ import annotations
 
 import copy
+import time
 
 import httpx
 
-from conftest import backend, make_config
+from conftest import STREAM_TIMEOUTS, backend, make_config
 from test_client_ip import log_line, send, upstream_values
+from test_cors import APP, WEB
 from test_ip_access import reload_to
 from test_policy import jwks, jwt_policy, signing_key, trust, wait_for  # noqa: F401
 
@@ -229,3 +231,78 @@ def test_routes_without_filters_are_unchanged(start_gateway, echo, port):
     line = log_line(gw, "/api/plain/%2F")
     assert not [name for name in REWRITE_FIELDS if name in line]
 
+
+def test_response_header_modifier(start_gateway, echo, port):
+    filters = [{
+        "type": "response_header_modifier",
+        "set": [{"name": "x-upstream", "value": "edge"}, {"name": "cache-control", "value": "private"}],
+        "add": [{"name": "x-multi-resp", "value": "three"}],
+        "remove": ["server"],
+    }]
+    config = filters_config(port, echo().address, filters, limits={"max_body_bytes": 1024})
+    gw = start_gateway(config)
+    r = send(gw, "/api/r")
+    assert r.status_code == 200 and r.json()["path"] == "/api/r"
+    assert r.headers.get_list("x-upstream") == ["edge"]
+    assert r.headers.get_list("x-multi-resp") == ["one", "two", "three"]
+    assert r.headers.get_list("cache-control") == ["private"]
+    assert "server" not in r.headers
+    assert r.headers["content-type"] == "application/json"
+    # The gateway's own answers are not the upstream's: no response modifier applies.
+    with httpx.Client(timeout=10) as c:
+        refused = c.post(f"{gw.url}/api/big", headers={"host": "api.localhost"}, content=b"x" * 2048)
+    assert refused.status_code == 413
+    assert refused.headers["cache-control"] == "no-store"
+    assert "x-multi-resp" not in refused.headers
+    assert send(gw, "/nowhere").status_code == 404
+    # No rewrite log fields: a response modifier is not a url_rewrite.
+    assert not [name for name in REWRITE_FIELDS if name in log_line(gw, "/api/r")]
+
+
+def test_response_modifier_and_cors_share_vary(start_gateway, echo, port):
+    config = filters_config(port, echo().address, [{
+        "type": "response_header_modifier",
+        "add": [{"name": "vary", "value": "accept"}],
+        "set": [{"name": "x-edge", "value": "1"}],
+    }])
+    config["spec"]["policies"] = [WEB]
+    config["spec"]["routes"][0]["policy_ids"] = ["web"]
+    gw = start_gateway(config)
+    r = send(gw, "/api/v", [("origin", APP)])
+    assert r.status_code == 200
+    # The modifier ran first; the CORS step then merged `Origin` into its line.
+    assert r.headers.get_list("vary") == ["accept, Origin"]
+    assert r.headers["access-control-allow-origin"] == APP
+    assert r.headers["x-edge"] == "1"
+
+
+def test_response_modifier_keeps_sse_and_chunked_streaming(start_gateway, echo, port):
+    filters = [{"type": "response_header_modifier", "set": [{"name": "x-edge", "value": "yes"}], "remove": ["cache-control"]}]
+    gw = start_gateway(filters_config(port, echo().address, filters, timeouts=STREAM_TIMEOUTS))
+    received = b""
+    first_at = None
+    started = time.monotonic()
+    with httpx.Client(timeout=10) as c, c.stream(
+        "GET", f"{gw.url}/api/events", headers={"host": "api.localhost", "accept": "text/event-stream"}
+    ) as r:
+        assert r.status_code == 200
+        assert r.headers["x-edge"] == "yes" and "cache-control" not in r.headers
+        assert r.headers["transfer-encoding"] == "chunked"
+        for chunk in r.iter_raw():
+            received += chunk
+            if first_at is None and b"data: one" in received:
+                first_at = time.monotonic() - started
+    # The first event reaches the client before the upstream's first 1.2 s pause ends.
+    assert first_at is not None and first_at < 1.0, first_at
+    assert received == b"data: one\n\ndata: two\n\ndata: three\n\n"
+
+    drip = []
+    started = time.monotonic()
+    with httpx.Client(timeout=10) as c, c.stream(
+        "GET", f"{gw.url}/api/drip?chunks=3&gap_ms=500", headers={"host": "api.localhost"}
+    ) as r:
+        assert r.headers["x-edge"] == "yes"
+        for chunk in r.iter_raw():
+            drip.append((time.monotonic() - started, chunk))
+    assert b"".join(c for _, c in drip) == b"chunk-0\nchunk-1\nchunk-2\n"
+    assert drip[0][0] < 0.4 and drip[-1][0] >= 0.9, drip
```

- [ ] **Step 2: Run them and watch them fail**

```bash
cargo test --locked -j 4 -p gateway-runtime --lib
```

Expected:

```text
error[E0425]: cannot find type `ResponseHeader` in this scope
error[E0433]: cannot find type `ResponseHeader` in this scope
error[E0425]: cannot find function `apply_response` in this scope
error: could not compile `gateway-runtime` (lib test) due to 7 previous errors
```

```bash
cargo build --release --locked -j 4 -p gatewayd
```

Expected:

```text
Finished `release` profile [optimized] target(s)
```

```bash
$PY -m pytest -q -p no:cacheprovider tests/integration/test_route_filters.py tests/integration/test_cors.py
```

Expected:

```text
FAILED tests/integration/test_route_filters.py::test_response_header_modifier
FAILED tests/integration/test_route_filters.py::test_response_modifier_and_cors_share_vary
FAILED tests/integration/test_route_filters.py::test_response_modifier_keeps_sse_and_chunked_streaming
3 failed, 19 passed
```

- [ ] **Step 3: Implement**

Patch for `crates/gateway-runtime/src/cors.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/cors.rs b/crates/gateway-runtime/src/cors.rs
--- a/crates/gateway-runtime/src/cors.rs
+++ b/crates/gateway-runtime/src/cors.rs
@@ -97,8 +97,15 @@ fn strip_access_control(response: &mut ResponseHeader) {
 
 /// Merges the comma-separated `names` into `Vary`: each one missing
 /// (compared case-insensitively) is appended to the existing value, which
-/// is never replaced; `Vary: *` is left alone.
+/// is never replaced; `Vary: *` is left alone. A `Vary` line the gateway
+/// cannot read (bytes outside visible ASCII) is kept as the upstream sent
+/// it, and the missing names go in a line of their own.
 pub(crate) fn merge_vary(response: &mut ResponseHeader, names: &str) -> Result<()> {
+    let unreadable = response
+        .headers
+        .get_all("vary")
+        .iter()
+        .any(|v| v.to_str().is_err());
     let existing: Vec<String> = response
         .headers
         .get_all("vary")
@@ -119,6 +126,11 @@ pub(crate) fn merge_vary(response: &mut ResponseHeader, names: &str) -> Result<(
     if missing.is_empty() {
         return Ok(());
     }
+    if unreadable {
+        return response
+            .append_header("vary", missing.join(", "))
+            .map(|_| ());
+    }
     let merged = existing
         .iter()
         .map(String::as_str)
```

Patch for `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -495,6 +495,12 @@ impl ProxyHttp for GatewayProxy {
         {
             health::report(&*self.telemetry, &state, &transition);
         }
+        // Route filters (§5.5): the response header modifier, before the
+        // CORS step in `response_filter` so it cannot undo it (it may not
+        // name `access-control-*`).
+        if let Some(index) = ctx.route_index {
+            rewrite::apply_response(&ctx.snapshot.config().routes[index], upstream_response)?;
+        }
         Ok(())
     }
 
```

Patch for `crates/gateway-runtime/src/rewrite.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/rewrite.rs b/crates/gateway-runtime/src/rewrite.rs
--- a/crates/gateway-runtime/src/rewrite.rs
+++ b/crates/gateway-runtime/src/rewrite.rs
@@ -6,7 +6,7 @@
 //! see the original.
 
 use gateway_config::{CompiledRoute, Effective, Operations};
-use pingora::http::RequestHeader;
+use pingora::http::{RequestHeader, ResponseHeader};
 use pingora::{Error, ErrorType, Result};
 
 /// The path, query and host the upstream is sent. Only built for a route
@@ -111,6 +111,36 @@ pub(crate) fn apply(
     Ok(())
 }
 
+/// Applies the route's response header modifier to the upstream's final
+/// response head (status 101 or at least 200): `remove` and `set` delete
+/// every line of the name, `set` then adds one and `add` appends one.
+/// Interim 1xx heads are left alone, and so is everything the gateway
+/// generates itself (this runs only on a head the upstream sent). The body
+/// is never touched.
+pub(crate) fn apply_response(route: &CompiledRoute, response: &mut ResponseHeader) -> Result<()> {
+    let Some(operations) = route
+        .filters
+        .as_ref()
+        .and_then(|filters| filters.response_headers.as_ref())
+    else {
+        return Ok(());
+    };
+    let status = response.status.as_u16();
+    if status != 101 && status < 200 {
+        return Ok(());
+    }
+    for name in &operations.remove {
+        response.remove_header(name.as_str());
+    }
+    for (name, value) in &operations.set {
+        response.insert_header(name.clone(), value.as_str())?;
+    }
+    for (name, value) in &operations.add {
+        response.append_header(name.clone(), value.as_str())?;
+    }
+    Ok(())
+}
+
 #[cfg(test)]
 mod tests {
     use super::*;
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
cargo test --locked -j 4 -p gateway-runtime --lib
```

Expected:

```text
test result: ok. 161 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

```bash
cargo build --release --locked -j 4 -p gatewayd
```

Expected:

```text
Finished `release` profile [optimized] target(s)
```

```bash
$PY -m pytest -q -p no:cacheprovider tests/integration/test_route_filters.py tests/integration/test_cors.py tests/integration/test_proxy.py
```

Expected:

```text
51 passed
```

Whole suite and lint:

```bash
cargo test --locked -j 4 --workspace 2>&1 | grep -E "^test result|FAILED|^error" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
all green
```

```bash
cargo fmt --all -- --check && cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
```

Expected:

```text
(fmt: no output)
Finished `dev` profile [unoptimized + debuginfo] target(s)
```

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime/src/cors.rs \
  crates/gateway-runtime/src/proxy.rs \
  crates/gateway-runtime/src/rewrite.rs \
  tests/integration/test_route_filters.py
git commit -m "feat(runtime): response header modifier and Vary merge that keeps unreadable lines (E1b)"
```

---

### Task 6: `gatewayd`: the `route_filters` capability and the explain rewrite block

Spec §8.3 (E1b part), §10.2 Explain, §11.4. `CAPABILITIES` gains `route_filters` (17 names). `explain` selects with `select_route_match`, so a preflight and an ordinary request both report the right match, and adds `rewrite` (`original_target`, `effective_target`, `effective_host`, `request_headers`, `response_headers`) for a route with filters; the key is absent for a CORS preflight (the gateway answers it) and for a route without filters. Text output adds `rewrite: A -> B` and `rewrite host: H`.

**Files:**
- Modify: `apps/gatewayd/src/explain.rs`, `apps/gatewayd/src/serve.rs`, `apps/gatewayd/tests/admin_cli.rs`, `apps/gatewayd/tests/config_cli.rs`, `apps/gatewayd/tests/managed_cli.rs`, `tests/integration/test_admin.py`

**Interfaces:**
- Consumes: Task 2's `select_route_match`, `Effective`; E1a's `CAPABILITIES`, explain preflight decision.
- Produces:
  - `CAPABILITIES: [&str; 17]` ending `…, "client_ip", "ip_access", "cors", "route_filters"`.
  - Explain JSON `rewrite: {original_target, effective_target, effective_host: string|null, request_headers: {set:[{name,value}], add, remove}|null, response_headers: same|null}`.

- [ ] **Step 1: Write the failing tests**

Patch for `apps/gatewayd/tests/admin_cli.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/tests/admin_cli.rs b/apps/gatewayd/tests/admin_cli.rs
--- a/apps/gatewayd/tests/admin_cli.rs
+++ b/apps/gatewayd/tests/admin_cli.rs
@@ -161,7 +161,7 @@ fn reload_and_status_report_generations_and_exit_codes() {
         .iter()
         .filter_map(Value::as_str)
         .collect();
-    for name in ["client_ip", "ip_access", "cors"] {
+    for name in ["client_ip", "ip_access", "cors", "route_filters"] {
         assert!(capabilities.contains(&name), "{name} in {capabilities:?}");
     }
     assert_eq!(body["last_reload"]["result"], "invalid");
```

Patch for `apps/gatewayd/tests/config_cli.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/tests/config_cli.rs b/apps/gatewayd/tests/config_cli.rs
--- a/apps/gatewayd/tests/config_cli.rs
+++ b/apps/gatewayd/tests/config_cli.rs
@@ -246,6 +246,124 @@ fn check_accepts_the_versioning_example() {
     assert_eq!(stdout_json(&out)["name"], "standalone-versioning");
 }
 
+fn explain_versioning(path: &str, headers: &[&str], output: &str) -> Output {
+    let config = example("gateway-versioning.json");
+    let mut args = vec![
+        "explain",
+        "--config",
+        &config,
+        "--host",
+        "api.example.com",
+        "--method",
+        "GET",
+        "--path",
+        path,
+        "--output",
+        output,
+    ];
+    for header in headers {
+        args.extend(["--header", header]);
+    }
+    gatewayd(&args)
+}
+
+#[test]
+fn explain_shows_the_rewrite_of_a_route_with_filters() {
+    let out = explain_versioning("/v1/orders/7?x=1", &[], "json");
+    assert_eq!(out.status.code(), Some(0));
+    let body = stdout_json(&out);
+    assert_eq!(body["route_id"], "orders-v1");
+    assert_eq!(
+        body["rewrite"],
+        json!({
+            "original_target": "/v1/orders/7?x=1",
+            "effective_target": "/orders/7?x=1",
+            "effective_host": null,
+            "request_headers": null,
+            "response_headers": null,
+        })
+    );
+
+    // The header route rewrites no path but removes the selector.
+    let out = explain_versioning("/orders/7", &["api-version: 2"], "json");
+    let body = stdout_json(&out);
+    assert_eq!(body["route_id"], "orders-v2-header");
+    assert_eq!(body["rewrite"]["effective_target"], "/orders/7");
+    assert_eq!(
+        body["rewrite"]["request_headers"],
+        json!({ "set": [], "add": [], "remove": ["api-version"] })
+    );
+
+    // A route without filters has no block, and neither has a missing route.
+    let body = stdout_json(&explain_versioning("/orders/7", &[], "json"));
+    assert_eq!(body["route_id"], "orders-default");
+    assert!(body.get("rewrite").is_none());
+    let body = stdout_json(&explain_versioning("/nowhere", &[], "json"));
+    assert_eq!(body["matched"], false);
+    assert!(body.get("rewrite").is_none());
+
+    let out = explain_versioning("/v2/orders/7?x=1", &[], "text");
+    let text = String::from_utf8_lossy(&out.stdout);
+    assert!(
+        text.contains("rewrite: /v2/orders/7?x=1 -> /orders/7?x=1"),
+        "{text}"
+    );
+}
+
+#[test]
+fn explain_reports_host_query_and_response_header_changes() {
+    let mut doc: Value =
+        serde_json::from_str(&std::fs::read_to_string(example("gateway-versioning.json")).unwrap())
+            .unwrap();
+    doc["spec"]["routes"][3]["filters"] = json!([
+        { "type": "url_rewrite", "hostname": "Orders.Internal" },
+        { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] },
+        { "type": "response_header_modifier", "add": [{ "name": "vary", "value": "accept" }], "remove": ["server"] },
+    ]);
+    let config = temp_file("explain-host.json", doc.to_string().as_bytes());
+    let out = gatewayd(&[
+        "explain",
+        "--config",
+        config.to_str().unwrap(),
+        "--host",
+        "api.example.com",
+        "--method",
+        "GET",
+        "--path",
+        "/orders/7?debug=1&x=2",
+        "--output",
+        "json",
+    ]);
+    assert_eq!(out.status.code(), Some(0));
+    assert_eq!(
+        stdout_json(&out)["rewrite"],
+        json!({
+            "original_target": "/orders/7?debug=1&x=2",
+            "effective_target": "/orders/7?x=2&format=json",
+            "effective_host": "orders.internal",
+            "request_headers": null,
+            "response_headers": {
+                "set": [],
+                "add": [{ "name": "vary", "value": "accept" }],
+                "remove": ["server"]
+            },
+        })
+    );
+}
+
+#[test]
+fn explain_a_preflight_has_no_rewrite() {
+    let body = explain_edge(
+        "OPTIONS",
+        &[
+            "Origin: https://app.example.com",
+            "Access-Control-Request-Method: GET",
+        ],
+    );
+    assert!(body.get("cors_preflight").is_some());
+    assert!(body.get("rewrite").is_none());
+}
+
 fn explain_edge(method: &str, headers: &[&str]) -> Value {
     let config = example("gateway-edge.json");
     let mut args = vec![
```

Patch for `apps/gatewayd/tests/managed_cli.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/tests/managed_cli.rs b/apps/gatewayd/tests/managed_cli.rs
--- a/apps/gatewayd/tests/managed_cli.rs
+++ b/apps/gatewayd/tests/managed_cli.rs
@@ -360,7 +360,7 @@ fn before_the_first_snapshot_the_node_waits_sends_ready_and_stops_on_sigterm() {
     assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
     assert_eq!(status["managed"]["node_id"], "edge-1");
     assert_eq!(status["managed"]["identity"]["serial"], "7");
-    assert_eq!(status["capabilities"].as_array().unwrap().len(), 16);
+    assert_eq!(status["capabilities"].as_array().unwrap().len(), 17);
     let (code, body) = request(&node.socket(), "POST", "/v1/reload").unwrap();
     assert_eq!((code, body["code"].as_str()), (409, Some("MANAGED_MODE")));
     let deadline = Instant::now() + Duration::from_secs(10);
```

Patch for `tests/integration/test_admin.py` (apply with `git apply`):

```diff
diff --git a/tests/integration/test_admin.py b/tests/integration/test_admin.py
--- a/tests/integration/test_admin.py
+++ b/tests/integration/test_admin.py
@@ -43,7 +43,7 @@ def test_health_status_and_socket_mode(start_gateway, echo, port):
     assert len(body["config_sha256"]) == 64
     assert body["retained_generations"] == [] and body["last_reload"] is None
     assert {"reload", "metrics", "log_level", "total_deadline"} <= set(body["capabilities"])
-    assert {"client_ip", "ip_access", "cors"} <= set(body["capabilities"])
+    assert {"client_ip", "ip_access", "cors", "route_filters"} <= set(body["capabilities"])
     assert gw.admin("GET", "/nope")[0] == 404
     status, problem = gw.admin("GET", "/v1/reload")
     assert status == 405 and problem["code"] == "method_not_allowed"
```

- [ ] **Step 2: Run them and watch them fail**

```bash
cargo test --locked -j 4 -p gatewayd
```

Expected:

```text
test reload_and_status_report_generations_and_exit_codes ... FAILED
failures:
test result: FAILED. 6 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 7.73s
error: test failed, to rerun pass `-p gatewayd --test admin_cli`
```

- [ ] **Step 3: Implement**

Patch for `apps/gatewayd/src/explain.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/explain.rs b/apps/gatewayd/src/explain.rs
--- a/apps/gatewayd/src/explain.rs
+++ b/apps/gatewayd/src/explain.rs
@@ -1,4 +1,7 @@
-use gateway_config::{PreflightDecision, Problem, RequestMeta, select_preflight, select_route};
+use gateway_config::{
+    CompiledRoute, Operations, PreflightDecision, Problem, RequestMeta, select_preflight,
+    select_route_match,
+};
 use serde_json::{Value, json};
 
 use crate::cli::{ExplainArgs, Output};
@@ -33,9 +36,16 @@ pub fn run(args: &ExplainArgs) -> u8 {
     // A CORS preflight is routed with its Access-Control-Request-Method,
     // exactly as at runtime (E1 spec §3.4); anything else as given.
     let preflight = select_preflight(&config, &request);
-    let route = match &preflight {
-        Some(preflight) => Some(preflight.route),
-        None => select_route(&config, &request),
+    let selected = match &preflight {
+        Some(preflight) => Some((preflight.route, 0)),
+        None => select_route_match(&config, &request),
+    };
+    let route = selected.map(|(route, _)| route);
+    // What the route's filters do to the request (E1b); a preflight is
+    // answered by the gateway and never forwarded, so it has none.
+    let rewrite = match (&preflight, selected) {
+        (None, Some((route, index))) => rewrite_block(route, index, &request),
+        _ => None,
     };
     let cors_preflight = preflight.as_ref().map(|p| match &p.decision {
         PreflightDecision::Allowed { .. } => json!({
@@ -66,6 +76,9 @@ pub fn run(args: &ExplainArgs) -> u8 {
                 if let Some(cors_preflight) = cors_preflight {
                     body["cors_preflight"] = cors_preflight;
                 }
+                if let Some(rewrite) = &rewrite {
+                    body["rewrite"] = rewrite.json();
+                }
                 body
             }
             None => json!({
@@ -102,6 +115,15 @@ pub fn run(args: &ExplainArgs) -> u8 {
                         ),
                     }
                 }
+                if let Some(rewrite) = &rewrite {
+                    println!(
+                        "rewrite: {} -> {}",
+                        rewrite.original_target, rewrite.effective_target
+                    );
+                    if let Some(host) = &rewrite.effective_host {
+                        println!("rewrite host: {host}");
+                    }
+                }
                 println!("static routing only: policies and plugins were not evaluated");
             }
             None => println!(
@@ -113,6 +135,65 @@ pub fn run(args: &ExplainArgs) -> u8 {
     exit::OK
 }
 
+/// The `rewrite` block of the explain output (E1 spec §10.2): targets
+/// include the query, so the query modifier is visible.
+struct Rewrite {
+    original_target: String,
+    effective_target: String,
+    effective_host: Option<String>,
+    request_headers: Option<Value>,
+    response_headers: Option<Value>,
+}
+
+impl Rewrite {
+    fn json(&self) -> Value {
+        json!({
+            "original_target": self.original_target,
+            "effective_target": self.effective_target,
+            "effective_host": self.effective_host,
+            "request_headers": self.request_headers,
+            "response_headers": self.response_headers,
+        })
+    }
+}
+
+fn rewrite_block(
+    route: &CompiledRoute,
+    match_index: usize,
+    request: &RequestMeta,
+) -> Option<Rewrite> {
+    let filters = route.filters.as_ref()?;
+    let effective = filters.effective(
+        &route.matches[match_index].path,
+        request.path(),
+        request.query(),
+    );
+    let original_target = match request.query() {
+        Some(query) => format!("{}?{query}", request.path()),
+        None => request.path().to_string(),
+    };
+    Some(Rewrite {
+        original_target,
+        effective_target: effective.target(),
+        effective_host: effective.host,
+        request_headers: filters.request_headers.as_ref().map(operations_json),
+        response_headers: filters.response_headers.as_ref().map(operations_json),
+    })
+}
+
+fn operations_json(operations: &Operations) -> Value {
+    let pairs = |list: &[(String, String)]| -> Vec<Value> {
+        list.iter()
+            .map(|(name, value)| json!({ "name": name, "value": value }))
+            .collect()
+    };
+    json!({
+        "set": pairs(&operations.set),
+        "add": pairs(&operations.add),
+        "remove": operations.remove,
+    })
+}
+
 fn build_request(args: &ExplainArgs) -> Result<RequestMeta, Problem> {
     let mut request = RequestMeta::new(&args.host, &args.method, &args.path)
         .map_err(|e| Problem::new(INVALID_REQUEST, "", e.to_string()))?;
```

Patch for `apps/gatewayd/src/serve.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/serve.rs b/apps/gatewayd/src/serve.rs
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -31,7 +31,7 @@ const HEALTH_UNAVAILABLE: &str = "HEALTH_UNAVAILABLE";
 
 /// Capabilities `/v1/status` lists as enforced (and a managed node sends in
 /// `Hello`).
-pub(crate) const CAPABILITIES: [&str; 16] = [
+pub(crate) const CAPABILITIES: [&str; 17] = [
     "routing",
     "https_listeners",
     "upstream_tls",
@@ -48,6 +48,7 @@ pub(crate) const CAPABILITIES: [&str; 16] = [
     "client_ip",
     "ip_access",
     "cors",
+    "route_filters",
 ];
 
 /// Access log queue length; entries beyond it are dropped and counted.
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
cargo test --locked -j 4 -p gatewayd
```

Expected:

```text
test result: ok. 49 passed; 0 failed; 8 ignored; 0 measured; 0 filtered out
test result: ok. 7 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 18 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 8 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 15 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

```bash
cargo build --release --locked -j 4 -p gatewayd
```

Expected:

```text
Finished `release` profile [optimized] target(s)
```

```bash
$PY -m pytest -q -p no:cacheprovider tests/integration/test_admin.py
```

Expected:

```text
7 passed
```

Whole suite and lint:

```bash
cargo test --locked -j 4 --workspace 2>&1 | grep -E "^test result|FAILED|^error" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
all green
```

```bash
cargo fmt --all -- --check && cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
```

Expected:

```text
(fmt: no output)
Finished `dev` profile [unoptimized + debuginfo] target(s)
```

- [ ] **Step 5: Commit**

```bash
git add apps/gatewayd/src/explain.rs \
  apps/gatewayd/src/serve.rs \
  apps/gatewayd/tests/admin_cli.rs \
  apps/gatewayd/tests/config_cli.rs \
  apps/gatewayd/tests/managed_cli.rs \
  tests/integration/test_admin.py
git commit -m "feat(gatewayd): route_filters capability and the explain rewrite block (E1b)"
```

---

### Task 7: Control plane: require `route_filters` from nodes whose documents use `filters`

Spec §8.3 table (the `route_filters` row) and the merge note of §8.3. C2 is merged on `main`, so this branch carries the Python side: `capabilities.py` gains the name and the rule (any `/spec/routes/*` object whose `filters` is a list, even an empty one, because an older node rejects the key itself); the fake node and the distributor tests follow, and C2's "16 in total" sentences become "17".

**Files:**
- Modify: `docs/OPERATIONS.md`, `docs/design/plans/2026-12-14-distribution-c2.md`, `docs/design/specs/2026-12-14-distribution-c2-design.md`, `python/control-plane/src/gateway_control/distributor/capabilities.py`, `python/control-plane/tests/fake_node.py`, `python/control-plane/tests/test_distributor.py`, `python/control-plane/tests/test_outbox_consumer.py`

**Interfaces:**
- Consumes: C2's `distributor/capabilities.py` (`NAMES`, `required_capabilities`), `tests/fake_node.py`, `test_distributor.py`, `test_outbox_consumer.py`; Task 6's capability name.
- Produces:
  - `capabilities.NAMES` ends `…, "client_ip", "ip_access", "cors", "route_filters"`; `required_capabilities(document)` returns `route_filters` when a route has a list-valued `filters`.
  - `docs/OPERATIONS.md`, the C2 spec and the C2 plan say 17 names.

- [ ] **Step 1: Write the failing tests**

Patch for `python/control-plane/tests/fake_node.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/fake_node.py b/python/control-plane/tests/fake_node.py
--- a/python/control-plane/tests/fake_node.py
+++ b/python/control-plane/tests/fake_node.py
@@ -21,7 +21,7 @@ PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"
 GATEWAYD_CAPABILITIES = (
     "routing", "https_listeners", "upstream_tls", "streams", "jwt", "local_rate_limit",
     "lua_plugins", "reload", "metrics", "log_level", "total_deadline", "upstream_health", "managed",
-    "client_ip", "ip_access", "cors",
+    "client_ip", "ip_access", "cors", "route_filters",
 )
 
 
```

Patch for `python/control-plane/tests/test_distributor.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_distributor.py b/python/control-plane/tests/test_distributor.py
--- a/python/control-plane/tests/test_distributor.py
+++ b/python/control-plane/tests/test_distributor.py
@@ -304,6 +304,7 @@ EDGE_DOCUMENTS = {
     "client_ip": {"listeners": [{"id": "l", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]}}]},
     "ip_access": {"policies": [{"id": "p", "kind": "ip_access", "allow": ["10.0.0.0/8"]}]},
     "cors": {"policies": [{"id": "p", "kind": "cors", "allow_origins": ["*"], "allow_methods": ["GET"]}]},
+    "route_filters": {"routes": [{"id": "r", "filters": [{"type": "url_rewrite", "hostname": "orders.internal"}]}]},
 }
 
 
```

Patch for `python/control-plane/tests/test_outbox_consumer.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_outbox_consumer.py b/python/control-plane/tests/test_outbox_consumer.py
--- a/python/control-plane/tests/test_outbox_consumer.py
+++ b/python/control-plane/tests/test_outbox_consumer.py
@@ -53,6 +53,7 @@ def test_required_capabilities_follow_the_document() -> None:
             "listeners": [{"protocol": "HTTPS", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]}}],
             "backends": [{"tls": {"enabled": True}}, {"health": {"passive": {"consecutive_failures": 5}}}],
             "policies": [{"kind": "jwt"}, {"kind": "local_rate_limit"}, {"kind": "ip_access"}, {"kind": "cors"}],
+            "routes": [{"id": "r", "filters": []}],
             "plugins": [{"id": "p"}],
         }
     }
@@ -81,6 +82,20 @@ def test_edge_fields_require_their_capabilities() -> None:
         assert capabilities.required_capabilities({"spec": {"listeners": listeners}}) == ["routing", "managed"], listeners
 
 
+def test_route_filters_require_their_capability() -> None:
+    """E1b: a node without `route_filters` rejects the `filters` key as unknown, so it is shown incompatible."""
+    one = {"spec": {"routes": [{"id": "a"}, {"id": "b", "filters": [{"type": "url_rewrite", "hostname": "x.internal"}]}]}}
+    assert capabilities.required_capabilities(one) == ["routing", "managed", "route_filters"]
+    # An empty list is still a key an old node would refuse.
+    empty = {"spec": {"routes": [{"id": "a", "filters": []}]}}
+    assert capabilities.required_capabilities(empty) == ["routing", "managed", "route_filters"]
+    # Every E1 capability together, in the order of `NAMES`.
+    every = {"spec": {"policies": [{"kind": "cors"}], "routes": [{"filters": []}]}}
+    assert capabilities.required_capabilities(every) == ["routing", "managed", "cors", "route_filters"]
+    for routes in ([{"id": "a"}], [{"id": "a", "filters": None}], [{"id": "a", "filters": "on"}], [{"filters": {}}], ["x"], "x"):
+        assert capabilities.required_capabilities({"spec": {"routes": routes}}) == ["routing", "managed"], routes
+
+
 # --- the consumer --------------------------------------------------------------------------------
 
 
@@ -280,6 +295,7 @@ def test_required_capabilities_never_fail_on_odd_shapes() -> None:
         {"spec": {"backends": [{"health": []}, {"health": True}]}},
         {"spec": {"plugins": []}},
         {"spec": {"listeners": [{"client_ip": []}, {"client_ip": 1}], "policies": [{"kind": "Cors"}, {"kind": None}]}},
+        {"spec": {"routes": [{"filters": None}, {"filters": 1}, 3, {"filters": "x"}]}},
     ):
         assert capabilities.required_capabilities(document) == ["routing", "managed"], document
 
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH PYTHONPATH=src $PY -m pytest -q -p no:cacheprovider tests/test_outbox_consumer.py -k 'required_capabilities or route_filters or edge_fields or health_block or odd')
```

Expected:

```text
FAILED tests/test_outbox_consumer.py::test_route_filters_require_their_capability
1 failed, 4 passed, 21 deselected
```

- [ ] **Step 3: Implement**

Patch for `docs/OPERATIONS.md` (apply with `git apply`):

```diff
diff --git a/docs/OPERATIONS.md b/docs/OPERATIONS.md
--- a/docs/OPERATIONS.md
+++ b/docs/OPERATIONS.md
@@ -329,7 +329,7 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
   If the restarted client cannot get a runtime, it logs `managed_client_failed` with `reason: "runtime"` and stays disconnected. A panic while a later snapshot is applied, on the `managed-apply` thread, logs `managed_apply_panic`, and that snapshot is NACKed `INTERNAL`.
 - **Status and metrics.**
   - `/v1/status` adds `managed`, which is `null` in standalone mode. Its fields are `node_id`, `deployment_set_id`, `state`, `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active`, `last_apply` and `identity{serial, not_after_ms, loaded_at_ms}`.
-  - The capability list includes `managed` and `upstream_health` (16 names, with `client_ip`, `ip_access` and `cors` from E1a). The distributor requires `upstream_health` from a node only when a backend of the document has `health`, `client_ip` only when a listener has `client_ip`, and `ip_access` or `cors` only when a policy of that kind exists; a node without the name is shown as incompatible and is sent nothing.
+  - The capability list includes `managed` and `upstream_health` (17 names, with `client_ip`, `ip_access` and `cors` from E1a and `route_filters` from E1b). The distributor requires `upstream_health` from a node only when a backend of the document has `health`, `client_ip` only when a listener has `client_ip`, `ip_access` or `cors` only when a policy of that kind exists, and `route_filters` only when a route has a `filters` list (even an empty one); a node without the name is shown as incompatible and is sent nothing.
   - Metrics: `gatewayd_managed_connected`, `gatewayd_managed_epoch`, `gatewayd_managed_generation`, `gatewayd_managed_apply_total{result="ack|nack"}` and `gatewayd_managed_reconnects_total`.
 - **Logs.** Besides the standalone lines, a managed node writes these events:
   - `managed_started` (`node_id`, `endpoint`, `metrics_address`);
```

Patch for `docs/design/plans/2026-12-14-distribution-c2.md` (apply with `git apply`):

```diff
diff --git a/docs/design/plans/2026-12-14-distribution-c2.md b/docs/design/plans/2026-12-14-distribution-c2.md
--- a/docs/design/plans/2026-12-14-distribution-c2.md
+++ b/docs/design/plans/2026-12-14-distribution-c2.md
@@ -32,7 +32,7 @@ Every task's requirements include this section. Values are exact.
 - Before the first snapshot: `READY=1` once the admin socket is up; no listener bound; `GET /health/ready` 503 `{"ready":false,"reasons":["no_snapshot"]}`; `/v1/status` `generation: 0`, `config_sha256: null`, `managed.state: "waiting_for_snapshot"`; `POST /v1/reload` 409 `MANAGED_MODE`; SIGTERM/SIGINT closes the stream and exits 0 within 1 s. A bad first snapshot is NACKed and the node keeps waiting. ACK of the first snapshot only once every listener accepts (35 s, else exit 3 `LISTENER_UNAVAILABLE`, no ACK).
 - Later snapshots: `Reloader::apply_bytes(Trigger::Managed, bytes)` on the `managed-apply` thread. Outcomes: `Applied` → ACK; `Invalid(problems)` → those problems; `RestartRequired(problems)` → `RESTART_REQUIRED` (always NACKed in managed mode; no policy overrides it); `Timeout` → `PREPARE_TIMEOUT`; `Busy` → `RELOAD_BUSY`; `ShuttingDown` → `SHUTTING_DOWN`; `Internal` → `INTERNAL`.
 - The bootstrap owns `spec.admin.socket_path` and `spec.telemetry.metrics_address`; different snapshot values log one `managed_field_ignored` `warn` per pointer and per apply.
-- Readiness reasons: closed set `no_snapshot`, `listeners_not_accepting`, `shutting_down`. Capability list gains `managed` (16 in total, with E3's `upstream_health` and E1a's `client_ip`, `ip_access` and `cors`). Metrics: gauges `managed_connected`, `managed_epoch`, `managed_generation`; counters `managed_apply_total{result="ack|nack"}`, `managed_reconnects_total`.
+- Readiness reasons: closed set `no_snapshot`, `listeners_not_accepting`, `shutting_down`. Capability list gains `managed` (17 in total, with E3's `upstream_health`, E1a's `client_ip`, `ip_access` and `cors`, and E1b's `route_filters`). Metrics: gauges `managed_connected`, `managed_epoch`, `managed_generation`; counters `managed_apply_total{result="ack|nack"}`, `managed_reconnects_total`.
 
 **gRPC client (spec §4, §5, §10)**
 - Connector: TCP + OpenSSL, 10 s total for TCP plus TLS, certificate chain and key checked with `check_private_key`, `ca_file` the only trust store, peer and host-name verification against `server_name`, ALPN `h2` required, minimum TLS 1.2, own current-thread runtime on thread `managed-client`. Message caps: decode 8 MiB, encode 256 KiB.
```

Patch for `docs/design/specs/2026-12-14-distribution-c2-design.md` (apply with `git apply`):

```diff
diff --git a/docs/design/specs/2026-12-14-distribution-c2-design.md b/docs/design/specs/2026-12-14-distribution-c2-design.md
--- a/docs/design/specs/2026-12-14-distribution-c2-design.md
+++ b/docs/design/specs/2026-12-14-distribution-c2-design.md
@@ -89,7 +89,7 @@ A change to any listener id, address, protocol, `http2` or TLS certificate/key p
 
 **Readiness.** Reasons form a closed set: `no_snapshot`, `listeners_not_accepting`, `shutting_down`. After the first active snapshot, losing the control plane does not change readiness in C2.
 
-**`/v1/status`** adds `managed`: `node_id`, `deployment_set_id`, `state` (`waiting_for_snapshot` | `active`), `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active{source_id, epoch, generation, snapshot_id, payload_sha256 (hex)}` or `null`, `last_apply{at_ms, snapshot_id, status, errors[]}`, and `identity` (§3.2). The capability list gains `managed`, for 16 in total (with E3's `upstream_health` and E1a's `client_ip`, `ip_access` and `cors`). `gatewayd reload --socket` in managed mode exits 1 with `MANAGED_MODE`.
+**`/v1/status`** adds `managed`: `node_id`, `deployment_set_id`, `state` (`waiting_for_snapshot` | `active`), `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active{source_id, epoch, generation, snapshot_id, payload_sha256 (hex)}` or `null`, `last_apply{at_ms, snapshot_id, status, errors[]}`, and `identity` (§3.2). The capability list gains `managed`, for 17 in total (with E3's `upstream_health`, E1a's `client_ip`, `ip_access` and `cors`, and E1b's `route_filters`). `gatewayd reload --socket` in managed mode exits 1 with `MANAGED_MODE`.
 
 **Metrics.** Gauges `managed_connected` (0/1), `managed_epoch` and `managed_generation`; counters `managed_apply_total{result="ack|nack"}` and `managed_reconnects_total`.
 
```

Patch for `python/control-plane/src/gateway_control/distributor/capabilities.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/capabilities.py b/python/control-plane/src/gateway_control/distributor/capabilities.py
--- a/python/control-plane/src/gateway_control/distributor/capabilities.py
+++ b/python/control-plane/src/gateway_control/distributor/capabilities.py
@@ -8,7 +8,7 @@ from typing import Any
 
 ALWAYS = ("routing", "managed")
 # Every name this module can require; each must be one gatewayd lists (checked end to end).
-NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health", "client_ip", "ip_access", "cors")
+NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health", "client_ip", "ip_access", "cors", "route_filters")
 
 
 def _objects(value: Any) -> list[dict[str, Any]]:
@@ -42,4 +42,7 @@ def required_capabilities(document: Any) -> list[str]:
         required.append("ip_access")
     if "cors" in kinds:
         required.append("cors")
+    # E1b: a node without route filters rejects the `filters` key as unknown, even an empty list.
+    if any(isinstance(route.get("filters"), list) for route in _objects(spec.get("routes"))):
+        required.append("route_filters")
     return required
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH PYTHONPATH=src $PY -m pytest -q -p no:cacheprovider tests/test_outbox_consumer.py -k 'required_capabilities or route_filters or edge_fields or health_block or odd')
```

Expected:

```text
5 passed, 21 deselected
```

```bash
(cd python/control-plane && PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH PYTHONPATH=src $PY -m pytest -q -p no:cacheprovider tests/test_distributor.py tests/test_outbox_consumer.py -k 'edge_capability or required or mixed_fleet')
```

Expected:

```text
11 passed, 89 deselected
```

```bash
PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH PYTHONPATH=python/control-plane/src $PY -m pytest -q -p no:cacheprovider tests/integration/test_distribution.py -k capab
```

Expected:

```text
1 passed, 10 deselected
```

Whole suite and lint:

```bash
(cd python/control-plane && PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH PYTHONPATH=src $PY -m pytest -q -p no:cacheprovider)
```

Expected:

```text
706 passed
```

- [ ] **Step 5: Commit**

```bash
git add docs/OPERATIONS.md \
  docs/design/plans/2026-12-14-distribution-c2.md \
  docs/design/specs/2026-12-14-distribution-c2-design.md \
  python/control-plane/src/gateway_control/distributor/capabilities.py \
  python/control-plane/tests/fake_node.py \
  python/control-plane/tests/test_distributor.py \
  python/control-plane/tests/test_outbox_consumer.py
git commit -m "feat(control-plane): require route_filters from nodes whose documents use filters (E1b)"
```

---

### Task 8: Console: the filters form model, the rewrite preview and the shared vectors

Spec §10.2 (`filtersForm.ts`, `rewritePreview()`, the console checks). Pure TypeScript with no React: `filtersToForm` and `filtersFromForm` (order and unknown fields preserved, header names lowercased, no `filters` key when nothing is set), `effectiveTarget`/`rewritePreview` (run against `url-rewrite-v1.json`), `filterIssues` and `fieldForFilterPointer` (a Rust or schema pointer to a table row). The protected names are read from the schema's `not.enum`, so the console cannot drift from the gateway.

**Files:**
- Create: `apps/web-console/src/pages/routes/filtersForm.test.ts`, `apps/web-console/src/pages/routes/filtersForm.ts`

**Interfaces:**
- Consumes: Task 1's generated types and schema `$defs`; Task 2's `url-rewrite-v1.json`.
- Produces:
  - `MAX_CHANGES = 16`, `PROTECTED_REQUEST_HEADERS`, `PROTECTED_RESPONSE_HEADERS`, `ChangeRow { op, name, value }`, `FiltersForm`, `blankFiltersForm()`, `filtersToForm(filters)`, `filtersFromForm(form, original) -> RouteFilter[] | undefined`.
  - `effectiveTarget(match, mode, value, target)`, `rewritePreview(form, match) -> string | null`, `filterIssues(form) -> FilterIssue[]`, `fieldForFilterPointer(routePointer, pointer, filters) -> FilterField | null`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/routes/filtersForm.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import vectors from '../../../../../contracts/config/test-vectors/url-rewrite-v1.json';
import type { RouteFilter } from '../../contract/native-config';
import {
  MAX_CHANGES,
  PROTECTED_REQUEST_HEADERS,
  PROTECTED_RESPONSE_HEADERS,
  blankFiltersForm,
  effectiveTarget,
  filterIssues,
  filtersFromForm,
  filtersToForm,
  fieldForFilterPointer,
  rewritePreview,
  type FiltersForm,
} from './filtersForm';

const base = (): FiltersForm => blankFiltersForm();

describe('rewrite vectors shared with gateway-config', () => {
  it('has the path cases and the version the Rust tests read', () => {
    expect(vectors.version).toBe(1);
    expect(vectors.path_cases.length).toBeGreaterThanOrEqual(12);
  });

  it.each(vectors.path_cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
    const mode = c.rewrite.type === 'replace_prefix_match' ? 'prefix' : 'full';
    expect(effectiveTarget(c.match as { type: 'Exact' | 'PathPrefix'; value: string }, mode, c.rewrite.value, c.request)).toBe(c.effective);
  });

  it('keeps the target when the path is kept', () => {
    expect(effectiveTarget({ type: 'PathPrefix', value: '/v1' }, 'keep', '', '/v1/a?x=1')).toBe('/v1/a?x=1');
  });
});

describe('rewritePreview', () => {
  it('uses the match value plus /example as the request', () => {
    const form = { ...base(), rewrite: true, pathMode: 'prefix' as const, pathValue: '/orders' };
    expect(rewritePreview(form, { type: 'PathPrefix', value: '/v1/orders' })).toBe('GET /v1/orders/example → /orders/example');
    expect(rewritePreview(form, { type: 'PathPrefix', value: '/' })).toBe('GET /example → /orders/example');
    expect(rewritePreview({ ...form, pathMode: 'full', pathValue: '/health' }, { type: 'Exact', value: '/old' })).toBe(
      'GET /old → /health',
    );
  });

  it('has nothing to show without a path rewrite', () => {
    expect(rewritePreview(base(), { type: 'PathPrefix', value: '/v1' })).toBeNull();
    expect(rewritePreview({ ...base(), rewrite: true, pathMode: 'keep' }, { type: 'PathPrefix', value: '/v1' })).toBeNull();
  });
});

describe('filtersToForm and filtersFromForm', () => {
  const filters: RouteFilter[] = [
    { type: 'url_rewrite', hostname: 'orders.internal', path: { type: 'replace_prefix_match', value: '/orders' } },
    { type: 'request_header_modifier', set: [{ name: 'x-a', value: '1' }], add: [{ name: 'x-b', value: '2' }], remove: ['x-c'] },
    { type: 'response_header_modifier', remove: ['server'] },
    { type: 'request_query_modifier', set: [{ name: 'Format', value: 'json' }] },
  ];

  it('is blank without filters and writes no filters key back', () => {
    const form = filtersToForm(undefined);
    expect(form).toEqual(base());
    expect(filtersFromForm(form, undefined)).toBeUndefined();
    expect(filtersFromForm(filtersToForm([]), [])).toBeUndefined();
  });

  it('round-trips every shape', () => {
    const form = filtersToForm(filters);
    expect(form.rewrite).toBe(true);
    expect(form.pathMode).toBe('prefix');
    expect(form.requestHeaders.map((r) => [r.op, r.name, r.value])).toEqual([
      ['set', 'x-a', '1'],
      ['add', 'x-b', '2'],
      ['remove', 'x-c', ''],
    ]);
    expect(filtersFromForm(form, filters)).toEqual(filters);
  });

  it('lowercases header names but never query names, and drops values of removals', () => {
    const form = filtersToForm(undefined);
    form.requestHeaders = [
      { op: 'set', name: ' X-Api-Version ', value: '1' },
      { op: 'remove', name: 'X-Debug', value: 'ignored' },
    ];
    form.query = [{ op: 'add', name: 'Trace', value: 'a%20b' }];
    expect(filtersFromForm(form, undefined)).toEqual([
      { type: 'request_header_modifier', set: [{ name: 'x-api-version', value: '1' }], remove: ['x-debug'] },
      { type: 'request_query_modifier', add: [{ name: 'Trace', value: 'a%20b' }] },
    ]);
  });

  it('removes a filter whose editor is emptied and keeps the order and extras of the others', () => {
    const original: RouteFilter[] = [
      { type: 'response_header_modifier', remove: ['server'] },
      { type: 'url_rewrite', hostname: 'a.internal', colour: 'red' } as never,
    ];
    const form = filtersToForm(original);
    form.responseHeaders = [];
    form.hostname = 'b.internal';
    expect(filtersFromForm(form, original)).toEqual([{ type: 'url_rewrite', hostname: 'b.internal', colour: 'red' }]);
    form.rewrite = false;
    expect(filtersFromForm(form, original)).toBeUndefined();
  });

  it('writes a hostname-only or a path-only rewrite', () => {
    const form = filtersToForm(undefined);
    form.rewrite = true;
    form.hostname = ' Orders.Internal ';
    expect(filtersFromForm(form, undefined)).toEqual([{ type: 'url_rewrite', hostname: 'Orders.Internal' }]);
    form.hostname = '';
    form.pathMode = 'full';
    form.pathValue = '/health';
    expect(filtersFromForm(form, undefined)).toEqual([
      { type: 'url_rewrite', path: { type: 'replace_full_path', value: '/health' } },
    ]);
    form.pathMode = 'keep';
    expect(filtersFromForm(form, undefined)).toBeUndefined();
  });
});

describe('filterIssues', () => {
  it('shares the protected lists with the schema and the Rust lists', () => {
    expect(PROTECTED_REQUEST_HEADERS).toHaveLength(16);
    expect(PROTECTED_RESPONSE_HEADERS).toHaveLength(9);
    expect(PROTECTED_REQUEST_HEADERS).toContain('authorization');
    expect(PROTECTED_RESPONSE_HEADERS).not.toContain('authorization');
    expect(MAX_CHANGES).toBe(16);
  });

  it('flags protected names, repeated names and CR or LF, per table and row', () => {
    const form = base();
    form.requestHeaders = [
      { op: 'set', name: 'Authorization', value: 'x' },
      { op: 'set', name: 'x-forwarded-for', value: 'x' },
      { op: 'add', name: 'x-a', value: 'a\r\nx-evil: 1' },
      { op: 'remove', name: 'X-A', value: '' },
    ];
    form.responseHeaders = [
      { op: 'set', name: 'access-control-allow-origin', value: '*' },
      { op: 'set', name: 'authorization', value: 'fine here' },
    ];
    form.query = [
      { op: 'set', name: 'a', value: '1' },
      { op: 'remove', name: 'a', value: '' },
    ];
    expect(filterIssues(form)).toEqual([
      { table: 'requestHeaders', row: 0, message: 'This header is managed by the gateway and cannot be changed here.' },
      { table: 'requestHeaders', row: 1, message: 'This header is managed by the gateway and cannot be changed here.' },
      { table: 'requestHeaders', row: 2, message: 'A value cannot contain a line break.' },
      { table: 'requestHeaders', row: 3, message: 'Each name may appear once in this table.' },
      { table: 'responseHeaders', row: 0, message: 'This header is managed by the gateway and cannot be changed here.' },
      { table: 'query', row: 1, message: 'Each name may appear once in this table.' },
    ]);
    expect(filterIssues(base())).toEqual([]);
  });
});

describe('fieldForFilterPointer', () => {
  const original: RouteFilter[] = [
    { type: 'response_header_modifier', set: [{ name: 'a', value: '1' }], remove: ['b'] },
    { type: 'url_rewrite', hostname: 'a.internal', path: { type: 'replace_full_path', value: '/x' } },
    { type: 'request_query_modifier', add: [{ name: 'q', value: '1' }] },
  ];
  const route = '/spec/routes/0';

  it('maps a pointer to the rewrite field or the table row', () => {
    const at = (rest: string) => fieldForFilterPointer(route, `${route}/filters${rest}`, original);
    expect(at('/1/hostname')).toEqual({ field: 'hostname' });
    expect(at('/1/path/value')).toEqual({ field: 'pathValue' });
    expect(at('/1/path/type')).toEqual({ field: 'pathMode' });
    expect(at('/1')).toEqual({ field: 'rewrite' });
    expect(at('/0/set/0/name')).toEqual({ table: 'responseHeaders', row: 0 });
    expect(at('/0/remove/0')).toEqual({ table: 'responseHeaders', row: 1 });
    expect(at('/2/add/0/value')).toEqual({ table: 'query', row: 0 });
    expect(at('/0')).toEqual({ table: 'responseHeaders' });
    expect(at('')).toEqual({ field: 'form' });
    expect(fieldForFilterPointer(route, `${route}/id`, original)).toBeNull();
  });
});
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/pages/routes/filtersForm.test.ts)
```

Expected:

```text
FAIL src/pages/routes/filtersForm.test.ts
Test Files  1 failed (1)
Tests  no tests
```

- [ ] **Step 3: Implement**

Create `apps/web-console/src/pages/routes/filtersForm.ts`:

```ts
import schema from '../../../../../contracts/config/native-v1alpha1.schema.json';
import type { RouteFilter, RouteMatch } from '../../contract/native-config';

/** At most this many changes per table (the schema's and the Rust compiler's `maxItems`). */
export const MAX_CHANGES = 16;

/** The names the gateway owns, read from the shared schema so the console cannot drift from it. */
export const PROTECTED_REQUEST_HEADERS: readonly string[] = schema.$defs.requestHeaderName.not.enum;
export const PROTECTED_RESPONSE_HEADERS: readonly string[] = schema.$defs.responseHeaderName.not.enum;
const MANAGED = 'This header is managed by the gateway and cannot be changed here.';

export type Operation = 'set' | 'add' | 'remove';
export type PathMode = 'keep' | 'prefix' | 'full';
export type TableName = 'requestHeaders' | 'responseHeaders' | 'query';

/** One line of a changes table: the value of a `remove` is ignored. */
export interface ChangeRow {
  op: Operation;
  name: string;
  value: string;
}

/** Form state of a route's `filters`: one rewrite and three tables of changes. */
export interface FiltersForm {
  rewrite: boolean;
  pathMode: PathMode;
  pathValue: string;
  hostname: string;
  requestHeaders: ChangeRow[];
  responseHeaders: ChangeRow[];
  query: ChangeRow[];
}

type PathMatch = Pick<RouteMatch['path'], 'type' | 'value'>;
type Change = { name: string; value: string };
type Modifier = { type: RouteFilter['type']; set?: Change[]; add?: Change[]; remove?: string[] };

export function blankFiltersForm(): FiltersForm {
  return {
    rewrite: false,
    pathMode: 'keep',
    pathValue: '',
    hostname: '',
    requestHeaders: [],
    responseHeaders: [],
    query: [],
  };
}

function rowsOf(filter: Modifier | undefined): ChangeRow[] {
  return [
    ...(filter?.set ?? []).map((c) => ({ op: 'set' as const, name: c.name, value: c.value })),
    ...(filter?.add ?? []).map((c) => ({ op: 'add' as const, name: c.name, value: c.value })),
    ...(filter?.remove ?? []).map((name) => ({ op: 'remove' as const, name, value: '' })),
  ];
}

export function filtersToForm(filters: RouteFilter[] | undefined): FiltersForm {
  const form = blankFiltersForm();
  for (const filter of filters ?? []) {
    if (filter.type === 'url_rewrite') {
      form.rewrite = true;
      form.hostname = filter.hostname ?? '';
      if (filter.path) {
        form.pathMode = filter.path.type === 'replace_prefix_match' ? 'prefix' : 'full';
        form.pathValue = filter.path.value;
      }
    } else if (filter.type === 'request_header_modifier') {
      form.requestHeaders = rowsOf(filter);
    } else if (filter.type === 'response_header_modifier') {
      form.responseHeaders = rowsOf(filter);
    } else {
      form.query = rowsOf(filter);
    }
  }
  return form;
}

function modifierFrom(rows: ChangeRow[], lowercase: boolean, original: RouteFilter | undefined, type: RouteFilter['type']) {
  if (rows.length === 0) return null;
  const name = (row: ChangeRow) => (lowercase ? row.name.trim().toLowerCase() : row.name.trim());
  const pairs = (op: Operation) => rows.filter((r) => r.op === op).map((r) => ({ name: name(r), value: r.value }));
  const filter: Modifier = { ...(original as Modifier | undefined), type };
  delete filter.set;
  delete filter.add;
  delete filter.remove;
  if (pairs('set').length) filter.set = pairs('set');
  if (pairs('add').length) filter.add = pairs('add');
  const remove = rows.filter((r) => r.op === 'remove').map(name);
  if (remove.length) filter.remove = remove;
  return filter as RouteFilter;
}

/**
 * The route's `filters` for the form, or `undefined` when there is none: a route without a filter
 * has no `filters` key. Filters keep their original order and any field the console does not edit;
 * a type that was added comes after them in a fixed order; header names are lowercased and trimmed,
 * query names are kept as typed (they are case-sensitive).
 */
export function filtersFromForm(form: FiltersForm, original: RouteFilter[] | undefined): RouteFilter[] | undefined {
  const originalOf = (type: RouteFilter['type']) => original?.find((f) => f.type === type);
  let rewrite: RouteFilter | null = null;
  const hostname = form.hostname.trim();
  const hasPath = form.rewrite && form.pathMode !== 'keep';
  if (form.rewrite && (hostname !== '' || hasPath)) {
    const next: Record<string, unknown> = { ...(originalOf('url_rewrite') as object | undefined), type: 'url_rewrite' };
    delete next.hostname;
    delete next.path;
    if (hostname !== '') next.hostname = hostname;
    if (hasPath) {
      next.path = { type: form.pathMode === 'prefix' ? 'replace_prefix_match' : 'replace_full_path', value: form.pathValue };
    }
    rewrite = next as unknown as RouteFilter;
  }
  const built: Record<RouteFilter['type'], RouteFilter | null> = {
    url_rewrite: rewrite,
    request_header_modifier: modifierFrom(form.requestHeaders, true, originalOf('request_header_modifier'), 'request_header_modifier'),
    response_header_modifier: modifierFrom(form.responseHeaders, true, originalOf('response_header_modifier'), 'response_header_modifier'),
    request_query_modifier: modifierFrom(form.query, false, originalOf('request_query_modifier'), 'request_query_modifier'),
  };
  const order: RouteFilter['type'][] = [
    'url_rewrite',
    'request_header_modifier',
    'response_header_modifier',
    'request_query_modifier',
  ];
  const kept = (original ?? []).map((f) => built[f.type]).filter((f): f is RouteFilter => f !== null);
  const added = order.filter((t) => !originalOf(t)).map((t) => built[t]).filter((f): f is RouteFilter => f !== null);
  const filters = [...kept, ...added];
  return filters.length === 0 ? undefined : filters;
}

/**
 * What a path rewrite does to a request target (spec 5.3), the TypeScript twin of
 * `CompiledFilters::effective`; `contracts/config/test-vectors/url-rewrite-v1.json` runs against both.
 * The query is never changed here.
 */
export function effectiveTarget(match: PathMatch, mode: PathMode, value: string, target: string): string {
  if (mode === 'keep') return target;
  const cut = target.indexOf('?');
  const path = cut === -1 ? target : target.slice(0, cut);
  const query = cut === -1 ? '' : target.slice(cut);
  if (mode === 'full') return value + query;
  const trimmed = match.value.replace(/\/+$/, '');
  const prefix = trimmed === '' ? '/' : trimmed;
  const rest = prefix === '/' ? (path === '/' ? '' : path) : path.slice(prefix.length);
  const head = value.replace(/\/+$/, '');
  return `${head + rest === '' ? '/' : head + rest}${query}`;
}

/** The example line under the rewrite inputs, or `null` when the path is kept. */
export function rewritePreview(form: FiltersForm, match: PathMatch): string | null {
  if (!form.rewrite || form.pathMode === 'keep') return null;
  const trimmed = match.value.replace(/\/+$/, '');
  const example = match.type === 'Exact' ? match.value : `${trimmed}/example`;
  return `GET ${example} → ${effectiveTarget(match, form.pathMode, form.pathValue, example)}`;
}

export interface FilterIssue {
  table: TableName;
  row: number;
  message: string;
}

const TABLES: TableName[] = ['requestHeaders', 'responseHeaders', 'query'];

/** Immediate, non-blocking checks: protected names, a name used twice in one table, line breaks. */
export function filterIssues(form: FiltersForm): FilterIssue[] {
  const issues: FilterIssue[] = [];
  for (const table of TABLES) {
    const seen = new Set<string>();
    form[table].forEach((row, index) => {
      const query = table === 'query';
      const name = query ? row.name.trim() : row.name.trim().toLowerCase();
      const protectedNames = table === 'requestHeaders' ? PROTECTED_REQUEST_HEADERS : PROTECTED_RESPONSE_HEADERS;
      if (!query) {
        const owned =
          protectedNames.includes(name) ||
          (table === 'requestHeaders' && name.startsWith('x-forwarded-')) ||
          (table === 'responseHeaders' && name.startsWith('access-control-'));
        if (owned) issues.push({ table, row: index, message: MANAGED });
      }
      if (/[\r\n]/.test(row.name) || (row.op !== 'remove' && /[\r\n]/.test(row.value))) {
        issues.push({ table, row: index, message: 'A value cannot contain a line break.' });
      }
      if (name !== '') {
        if (seen.has(name)) issues.push({ table, row: index, message: 'Each name may appear once in this table.' });
        seen.add(name);
      }
    });
  }
  return issues;
}

export type FilterField =
  | { field: 'form' | 'rewrite' | 'hostname' | 'pathMode' | 'pathValue' }
  | { table: TableName; row?: number };

const TABLE_OF: Partial<Record<RouteFilter['type'], TableName>> = {
  request_header_modifier: 'requestHeaders',
  response_header_modifier: 'responseHeaders',
  request_query_modifier: 'query',
};

/**
 * Maps a pointer below a route's `filters` to the rewrite field or table row that edits it, or
 * `null` when it is not under `filters`. `filters` is the array the pointer was computed on, so
 * the filter at index k is the one the issue is about.
 */
export function fieldForFilterPointer(
  routePointer: string,
  pointer: string,
  filters: RouteFilter[] | undefined,
): FilterField | null {
  const base = `${routePointer}/filters`;
  if (pointer !== base && !pointer.startsWith(`${base}/`)) return null;
  const parts = pointer.slice(base.length).split('/').slice(1);
  const filter = parts[0] === undefined ? undefined : filters?.[Number(parts[0])];
  if (!filter) return { field: 'form' };
  const [, section, index] = parts;
  if (filter.type === 'url_rewrite') {
    if (section === 'hostname') return { field: 'hostname' };
    if (section === 'path') return { field: parts[2] === 'type' ? 'pathMode' : 'pathValue' };
    return { field: 'rewrite' };
  }
  const table = TABLE_OF[filter.type]!;
  if (section !== 'set' && section !== 'add' && section !== 'remove') return { table };
  const modifier = filter as Modifier;
  const offset =
    section === 'set' ? 0 : section === 'add' ? (modifier.set?.length ?? 0) : (modifier.set?.length ?? 0) + (modifier.add?.length ?? 0);
  return index === undefined ? { table } : { table, row: offset + Number(index) };
}
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/pages/routes/filtersForm.test.ts)
```

Expected:

```text
Test Files  1 passed (1)
Tests  25 passed (25)
```

Whole suite and lint:

```bash
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm vitest run)
```

Expected:

```text
$ node scripts/gen-types.mjs --check
$ tsc -p tsconfig.json
$ eslint .
Contract types are up to date.
Test Files  56 passed (56)
Tests  734 passed (734)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/pages/routes/filtersForm.test.ts \
  apps/web-console/src/pages/routes/filtersForm.ts
git commit -m "feat(console): filters form model, rewrite preview and shared url-rewrite vectors (E1b)"
```

---

### Task 9: Console: route editor step 5 "Filters" and the inspector's Filters fact

Spec §10.2 (route editor step 5, route inspector). `RouteForm` gains `filters: FiltersForm`; `fromForm` sets or deletes the `filters` key (never `filters: []`); a new `FiltersFieldset` renders the rewrite inputs with the live preview and the three change tables (16-row cap, protected names, `Exact` disables the prefix rewrite); `RouteInspector` lists the active filters. Folded E1a Minors: none here.

**Files:**
- Create: `apps/web-console/src/pages/routes/FiltersFieldset.module.css`, `apps/web-console/src/pages/routes/FiltersFieldset.tsx`
- Modify: `apps/web-console/src/i18n/strings.ts`, `apps/web-console/src/pages/routes/RouteEditorPage.test.tsx`, `apps/web-console/src/pages/routes/RouteEditorPage.tsx`, `apps/web-console/src/pages/routes/RouteInspector.tsx`, `apps/web-console/src/pages/routes/RoutesPage.test.tsx`, `apps/web-console/src/pages/routes/routeForm.test.ts`, `apps/web-console/src/pages/routes/routeForm.ts`

**Interfaces:**
- Consumes: Task 8's `filtersForm.ts`; E1a's `listText.ts`, `FieldIssues`, `forms.module.css`, `policyKindLabel`.
- Produces:
  - `RouteForm.filters`; `FiltersFieldset({form, onChange, match, anyExact, placed})` and `PlacedIssue { target: FilterField; issue: SchemaIssue }`; `strings.routeFilters`, `strings.routes.filter*`; step 5 in `RouteEditorPage`; a `Filters` step in `RouteInspector`.

- [ ] **Step 1: Write the failing tests**

Patch for `apps/web-console/src/pages/routes/RouteEditorPage.test.tsx` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/routes/RouteEditorPage.test.tsx b/apps/web-console/src/pages/routes/RouteEditorPage.test.tsx
--- a/apps/web-console/src/pages/routes/RouteEditorPage.test.tsx
+++ b/apps/web-console/src/pages/routes/RouteEditorPage.test.tsx
@@ -6,11 +6,11 @@ import { renderApp } from '../../test/renderApp';
 const formStatus = () => within(document.querySelector('form')!).getByRole('status');
 
 describe('route editor', () => {
-  it('creates a route through the four steps and shows it in the inspector', async () => {
+  it('creates a route through the five steps and shows it in the inspector', async () => {
     const { user, router } = renderApp('/routes/new');
     await screen.findByRole('heading', { level: 1, name: 'New route' });
     const steps = Array.from(document.querySelectorAll('form > fieldset > legend')).map((l) => l.textContent);
-    expect(steps).toEqual(['1Identity', '2Match', '3Upstream', '4Policy']);
+    expect(steps).toEqual(['1Identity', '2Match', '3Upstream', '4Policy', '5Filters']);
 
     await user.type(screen.getByLabelText('Route ID'), 'orders');
     await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
@@ -132,4 +132,59 @@ describe('route editor', () => {
     await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
     expect(router.state.location.pathname).toBe('/routes/echo-route');
   });
+  describe('step 5, filters', () => {
+    const filtersStep = async () => (await screen.findByRole('group', { name: /Filters$/ })) as HTMLElement;
+
+    it('starts empty and saves a route without a filters key', async () => {
+      const { user } = renderApp('/routes/echo-route/edit');
+      const step = await filtersStep();
+      expect(within(step).getByText('No changes. Headers are forwarded as received.')).toBeInTheDocument();
+      expect(within(step).getByText('No changes. Response headers are returned as the upstream sent them.')).toBeInTheDocument();
+      expect(within(step).getByText('No changes. The query is forwarded as received.')).toBeInTheDocument();
+      await user.click(screen.getByRole('button', { name: 'Save to draft' }));
+      const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
+      expect(within(inspector).queryByText('Filters')).not.toBeInTheDocument();
+    });
+
+    it('shows a live preview of the prefix rewrite and saves it', async () => {
+      const { user } = renderApp('/routes/echo-route/edit');
+      const step = await filtersStep();
+      await user.click(within(step).getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
+      await user.selectOptions(within(step).getByLabelText('Path'), 'prefix');
+      await user.type(within(step).getByLabelText('With'), '/orders');
+      expect(within(step).getByText('GET /api/example → /orders/example')).toBeInTheDocument();
+      await user.click(screen.getByRole('button', { name: 'Save to draft' }));
+      const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
+      expect(within(inspector).getByText('Filters')).toBeInTheDocument();
+      expect(within(inspector).getByText('Rewrites /api → /orders')).toBeInTheDocument();
+    });
+
+    it('turns the prefix rewrite off when a match is Exact', async () => {
+      const { user } = renderApp('/routes/echo-route/edit');
+      await user.selectOptions(await screen.findByLabelText('Path match type'), 'Exact');
+      const step = await filtersStep();
+      await user.click(within(step).getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
+      expect(within(step).getByRole('option', { name: 'Replace matched prefix' })).toBeDisabled();
+      expect(within(step).getByText('Available only when every match of this route is PathPrefix.')).toBeInTheDocument();
+    });
+
+    it('adds and removes rows, refuses protected names and stops at 16 changes', async () => {
+      const { user } = renderApp('/routes/echo-route/edit');
+      const step = await filtersStep();
+      const table = within(within(step).getByRole('group', { name: 'Request headers' }));
+      await user.click(table.getByRole('button', { name: 'Add change' }));
+      await user.type(table.getByLabelText('Request headers change 1 name'), 'Host');
+      expect(table.getByText('This header is managed by the gateway and cannot be changed here.')).toBeInTheDocument();
+      await user.clear(table.getByLabelText('Request headers change 1 name'));
+      await user.type(table.getByLabelText('Request headers change 1 name'), 'X-Api-Version');
+      await user.selectOptions(table.getByLabelText('Request headers change 1 operation'), 'remove');
+      expect(table.getByLabelText('Request headers change 1 value')).toBeDisabled();
+      await user.click(table.getByRole('button', { name: 'Remove request headers change 1' }));
+      expect(table.queryByLabelText('Request headers change 1 name')).not.toBeInTheDocument();
+
+      for (let i = 0; i < 16; i += 1) await user.click(table.getByRole('button', { name: 'Add change' }));
+      expect(table.getByRole('button', { name: 'Add change' })).toBeDisabled();
+      expect(table.getByText('At most 16 changes.')).toBeInTheDocument();
+    });
+  });
 });
```

Patch for `apps/web-console/src/pages/routes/RoutesPage.test.tsx` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/routes/RoutesPage.test.tsx b/apps/web-console/src/pages/routes/RoutesPage.test.tsx
--- a/apps/web-console/src/pages/routes/RoutesPage.test.tsx
+++ b/apps/web-console/src/pages/routes/RoutesPage.test.tsx
@@ -27,6 +27,17 @@ describe('API Routes', () => {
     expect(within(inspector).getByText(/127\.0\.0\.1:9000/)).toBeInTheDocument();
   });
 
+  it('lists the filters of a route in the inspector only when it has some', async () => {
+    const { user } = renderApp('/routes/echo-route/edit');
+    expect(screen.queryByText('Filters', { selector: 'span' })).not.toBeInTheDocument();
+    await user.click(await screen.findByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
+    await user.type(screen.getByLabelText('Upstream host'), 'orders.internal');
+    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
+    const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
+    expect(within(inspector).getByText('Filters')).toBeInTheDocument();
+    expect(within(inspector).getByText('Rewrites the upstream host to orders.internal')).toBeInTheDocument();
+  });
+
   it('asks before deleting a route and shows the empty state afterwards', async () => {
     const { user } = renderApp('/routes/echo-route');
     await user.click(await screen.findByRole('button', { name: 'Delete route' }));
```

Patch for `apps/web-console/src/pages/routes/routeForm.test.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/routes/routeForm.test.ts b/apps/web-console/src/pages/routes/routeForm.test.ts
--- a/apps/web-console/src/pages/routes/routeForm.test.ts
+++ b/apps/web-console/src/pages/routes/routeForm.test.ts
@@ -2,6 +2,7 @@ import { describe, expect, it } from 'vitest';
 import type { Route } from '../../contract/native-config';
 import { loadExampleConfig } from '../../draft/example';
 import { checkSchema } from '../../schema/schemaCheck';
+import { blankFiltersForm } from './filtersForm';
 import { draftWithRoute, fieldForPointer, fromForm, isWholeNumber, newRoute, toForm, type RouteForm } from './routeForm';
 
 const config = loadExampleConfig();
@@ -64,4 +65,30 @@ describe('routeForm', () => {
       echo.action.backend_refs[0]!.weight,
     );
   });
+  it('never writes a filters key for a route without filters, and drops it when the last change is removed', () => {
+    expect('filters' in fromForm(toForm(echo), echo)).toBe(false);
+    const withFilters: Route = {
+      ...echo,
+      filters: [{ type: 'url_rewrite', hostname: 'orders.internal' }],
+    };
+    const form = toForm(withFilters);
+    expect(form.filters.hostname).toBe('orders.internal');
+    expect(fromForm(form, withFilters)).toEqual(withFilters);
+    const cleared = fromForm({ ...form, filters: blankFiltersForm() }, withFilters);
+    expect('filters' in cleared).toBe(false);
+  });
+
+  it('writes the filters the form describes', () => {
+    const form: RouteForm = {
+      ...toForm(echo),
+      filters: { ...blankFiltersForm(), rewrite: true, pathMode: 'prefix', pathValue: '/orders' },
+    };
+    expect(fromForm(form, echo).filters).toEqual([
+      { type: 'url_rewrite', path: { type: 'replace_prefix_match', value: '/orders' } },
+    ]);
+  });
+
+  it('maps a pointer under filters to the filters field', () => {
+    expect(fieldForPointer('/spec/routes/0', '/spec/routes/0/filters/1/set/0/name')).toBe('filters');
+  });
 });
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/pages/routes)
```

Expected:

```text
FAIL src/pages/routes/RouteEditorPage.test.tsx
FAIL src/pages/routes/RoutesPage.test.tsx
FAIL src/pages/routes/routeForm.test.ts
Test Files  3 failed | 2 passed (5)
Tests  9 failed | 53 passed (62)
```

- [ ] **Step 3: Implement**

Patch for `apps/web-console/src/i18n/strings.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/i18n/strings.ts b/apps/web-console/src/i18n/strings.ts
--- a/apps/web-console/src/i18n/strings.ts
+++ b/apps/web-console/src/i18n/strings.ts
@@ -152,6 +152,42 @@ export const strings = {
     deleteConfirmTitle: (id: string) => `Delete route ${id}?`,
     deleteConfirmBody: 'The route is removed from the draft. Nothing changes on any gateway.',
     issuesHeading: 'Schema issues for this route',
+    filters: 'Filters',
+    filterRewritesPrefix: (from: string, to: string) => `Rewrites ${from} → ${to}`,
+    filterRewritesPath: (to: string) => `Rewrites the path to ${to}`,
+    filterRewritesHost: (host: string) => `Rewrites the upstream host to ${host}`,
+    filterRequestHeaders: 'Changes request headers',
+    filterResponseHeaders: 'Changes response headers',
+    filterQuery: 'Changes the query',
+  },
+
+  routeFilters: {
+    rewriteToggle: 'Rewrite the URL sent upstream',
+    pathMode: 'Path',
+    keepPath: 'Keep path',
+    replacePrefix: 'Replace matched prefix',
+    replaceFull: 'Replace full path',
+    prefixNeedsPrefixMatches: 'Available only when every match of this route is PathPrefix.',
+    pathValue: 'With',
+    hostname: 'Upstream host',
+    hostnameHelp: 'Replaces the Host header and the upstream authority. Leave empty to keep the request host.',
+    previewLabel: 'Example',
+    requestHeaders: 'Request headers',
+    responseHeaders: 'Response headers',
+    query: 'Query parameters',
+    emptyRequestHeaders: 'No changes. Headers are forwarded as received.',
+    emptyResponseHeaders: 'No changes. Response headers are returned as the upstream sent them.',
+    emptyQuery: 'No changes. The query is forwarded as received.',
+    addChange: 'Add change',
+    atMost: (count: number) => `At most ${count} changes.`,
+    operation: 'operation',
+    name: 'name',
+    value: 'value',
+    set: 'Set',
+    add: 'Add',
+    remove: 'Remove',
+    removeRow: (table: string, n: number) => `Remove ${table.toLowerCase()} change ${n}`,
+    rowLabel: (table: string, n: number, what: string) => `${table} change ${n} ${what}`,
   },
 
   form: {
@@ -166,6 +202,7 @@ export const strings = {
     match: 'Match',
     upstream: 'Upstream',
     policy: 'Policy',
+    filters: 'Filters',
     id: 'Route ID',
     idHelp: 'Lowercase letters, digits and hyphens; starts with a letter.',
     listener: 'Listener',
```

Create `apps/web-console/src/pages/routes/FiltersFieldset.module.css`:

```css
.group {
  display: grid;
  gap: var(--space-3);
  min-width: 0;
}
.groupTitle {
  font-weight: 500;
  font-size: 14px;
}
.rows {
  display: grid;
  gap: var(--space-2);
  margin: 0;
  padding: 0;
  list-style: none;
}
.row {
  display: grid;
  gap: var(--space-2);
  grid-template-columns: minmax(96px, 120px) minmax(0, 1fr) minmax(0, 1.4fr) auto;
  align-items: start;
}
.cell {
  display: grid;
  gap: var(--space-1);
  min-width: 0;
}
.preview {
  margin: 0;
  color: var(--color-muted);
  font-size: 13px;
}
.empty {
  margin: 0;
  color: var(--color-muted);
  font-size: 13px;
}
.footer {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
}
@media (max-width: 640px) {
  .row {
    grid-template-columns: minmax(0, 1fr);
  }
}
```

Create `apps/web-console/src/pages/routes/FiltersFieldset.tsx`:

```tsx
import { strings } from '../../i18n/strings';
import type { SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import {
  MAX_CHANGES,
  filterIssues,
  rewritePreview,
  type ChangeRow,
  type FilterField,
  type FiltersForm,
  type Operation,
  type TableName,
} from './filtersForm';
import styles from './FiltersFieldset.module.css';

const t = strings.routeFilters;

/** A schema issue and the filter field it belongs to (computed by the editor from the candidate). */
export interface PlacedIssue {
  target: FilterField;
  issue: SchemaIssue;
}

interface Props {
  form: FiltersForm;
  onChange: (next: FiltersForm) => void;
  /** The route's first match: the preview and the prefix rewrite are relative to it. */
  match: { type: 'Exact' | 'PathPrefix'; value: string };
  /** True when any match of the route is Exact: a prefix rewrite is not allowed then. */
  anyExact: boolean;
  placed: PlacedIssue[];
}

const TABLES: Array<{ table: TableName; title: string; empty: string }> = [
  { table: 'requestHeaders', title: t.requestHeaders, empty: t.emptyRequestHeaders },
  { table: 'responseHeaders', title: t.responseHeaders, empty: t.emptyResponseHeaders },
  { table: 'query', title: t.query, empty: t.emptyQuery },
];

/** The console check and the schema check often say the same thing; show it once. */
const uniqueByMessage = (issues: SchemaIssue[]) =>
  issues.filter((issue, i) => issues.findIndex((other) => other.message === issue.message) === i);

const sameTarget = (a: FilterField, b: FilterField) => JSON.stringify(a) === JSON.stringify(b);

export function FiltersFieldset({ form, onChange, match, anyExact, placed }: Props) {
  const preview = rewritePreview(form, match);
  const immediate = filterIssues(form);
  const fieldIssues = (target: FilterField): SchemaIssue[] =>
    placed.filter((p) => sameTarget(p.target, target)).map((p) => p.issue);
  const setRows = (table: TableName, rows: ChangeRow[]) => onChange({ ...form, [table]: rows });
  const hostnameIssues = fieldIssues({ field: 'hostname' });
  const pathIssues = [...fieldIssues({ field: 'pathValue' }), ...fieldIssues({ field: 'pathMode' })];

  return (
    <>
      <div className={styles.group}>
        <label className={f.checkbox}>
          <input
            type="checkbox"
            checked={form.rewrite}
            onChange={(e) => onChange({ ...form, rewrite: e.target.checked })}
          />
          {t.rewriteToggle}
        </label>
        {form.rewrite && (
          <>
            <div className={f.row}>
              <div className={f.field}>
                <label className={f.label} htmlFor="filter-path-mode">
                  {t.pathMode}
                </label>
                <select
                  id="filter-path-mode"
                  className={f.select}
                  value={form.pathMode}
                  aria-describedby={anyExact ? 'filter-path-mode-help' : undefined}
                  onChange={(e) => onChange({ ...form, pathMode: e.target.value as FiltersForm['pathMode'] })}
                >
                  <option value="keep">{t.keepPath}</option>
                  <option value="prefix" disabled={anyExact}>
                    {t.replacePrefix}
                  </option>
                  <option value="full">{t.replaceFull}</option>
                </select>
                {anyExact && (
                  <span id="filter-path-mode-help" className={f.help}>
                    {t.prefixNeedsPrefixMatches}
                  </span>
                )}
              </div>
              <div className={f.field}>
                <label className={f.label} htmlFor="filter-path-value">
                  {t.pathValue}
                </label>
                <input
                  id="filter-path-value"
                  className={`${f.input} mono`}
                  value={form.pathValue}
                  disabled={form.pathMode === 'keep'}
                  aria-invalid={pathIssues.length > 0}
                  aria-describedby={pathIssues.length > 0 ? 'filter-path-issues' : undefined}
                  onChange={(e) => onChange({ ...form, pathValue: e.target.value })}
                />
                <FieldIssues id="filter-path-issues" issues={pathIssues} />
              </div>
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="filter-hostname">
                {t.hostname}
              </label>
              <input
                id="filter-hostname"
                className={`${f.input} mono`}
                value={form.hostname}
                aria-invalid={hostnameIssues.length > 0}
                aria-describedby={['filter-hostname-help', hostnameIssues.length > 0 ? 'filter-hostname-issues' : '']
                  .filter(Boolean)
                  .join(' ')}
                onChange={(e) => onChange({ ...form, hostname: e.target.value })}
              />
              <span id="filter-hostname-help" className={f.help}>
                {t.hostnameHelp}
              </span>
              <FieldIssues id="filter-hostname-issues" issues={hostnameIssues} />
            </div>
            {fieldIssues({ field: 'rewrite' }).length > 0 && (
              <FieldIssues id="filter-rewrite-issues" issues={fieldIssues({ field: 'rewrite' })} />
            )}
            {preview && (
              <p className={styles.preview} aria-live="polite">
                <span className="mono">{preview}</span>
              </p>
            )}
          </>
        )}
      </div>

      {TABLES.map(({ table, title, empty }) => {
        const rows = form[table];
        const own = immediate.filter((i) => i.table === table);
        const tableIssues = fieldIssues({ table });
        const headingId = `filter-${table}`;
        return (
          <div key={table} className={styles.group} role="group" aria-labelledby={headingId}>
            <span id={headingId} className={styles.groupTitle}>
              {title}
            </span>
            {rows.length === 0 ? (
              <p className={styles.empty}>{empty}</p>
            ) : (
              <ul className={styles.rows}>
                {rows.map((row, index) => {
                  const rowIssues = uniqueByMessage([
                    ...own
                      .filter((i) => i.row === index)
                      .map((i) => ({ code: 'console.filter', pointer: '', message: i.message })),
                    ...fieldIssues({ table, row: index }),
                  ]);
                  const label = (what: string) => t.rowLabel(title, index + 1, what);
                  const update = (patch: Partial<ChangeRow>) =>
                    setRows(table, rows.map((r, i) => (i === index ? { ...r, ...patch } : r)));
                  return (
                    <li key={index} className={styles.row}>
                      <select
                        className={f.select}
                        aria-label={label(t.operation)}
                        value={row.op}
                        onChange={(e) => update({ op: e.target.value as Operation })}
                      >
                        <option value="set">{t.set}</option>
                        <option value="add">{t.add}</option>
                        <option value="remove">{t.remove}</option>
                      </select>
                      <div className={styles.cell}>
                        <input
                          className={`${f.input} mono`}
                          aria-label={label(t.name)}
                          aria-invalid={rowIssues.length > 0}
                          aria-describedby={rowIssues.length > 0 ? `${headingId}-${index}-issues` : undefined}
                          value={row.name}
                          spellCheck={false}
                          autoCapitalize="off"
                          onChange={(e) => update({ name: e.target.value })}
                        />
                        <FieldIssues id={`${headingId}-${index}-issues`} issues={rowIssues} />
                      </div>
                      <input
                        className={`${f.input} mono`}
                        aria-label={label(t.value)}
                        value={row.op === 'remove' ? '' : row.value}
                        disabled={row.op === 'remove'}
                        onChange={(e) => update({ value: e.target.value })}
                      />
                      <Button
                        variant="quiet"
                        aria-label={t.removeRow(title, index + 1)}
                        onPress={() => setRows(table, rows.filter((_, i) => i !== index))}
                      >
                        {t.remove}
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )}
            <FieldIssues id={`${headingId}-issues`} issues={tableIssues} />
            <div className={styles.footer}>
              <Button
                variant="secondary"
                isDisabled={rows.length >= MAX_CHANGES}
                onPress={() => setRows(table, [...rows, { op: 'set', name: '', value: '' }])}
              >
                {t.addChange}
              </Button>
              {rows.length >= MAX_CHANGES && <span className={f.help}>{t.atMost(MAX_CHANGES)}</span>}
            </div>
          </div>
        );
      })}
    </>
  );
}
```

Patch for `apps/web-console/src/pages/routes/RouteEditorPage.tsx` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/routes/RouteEditorPage.tsx b/apps/web-console/src/pages/routes/RouteEditorPage.tsx
--- a/apps/web-console/src/pages/routes/RouteEditorPage.tsx
+++ b/apps/web-console/src/pages/routes/RouteEditorPage.tsx
@@ -13,6 +13,8 @@ import { PageHeader } from '../../ui/PageHeader';
 import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
 import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
 import { policyKindLabel } from '../policies/policyKind';
+import { FiltersFieldset, type PlacedIssue } from './FiltersFieldset';
+import { fieldForFilterPointer } from './filtersForm';
 import {
   ALL_METHODS,
   draftWithRoute,
@@ -103,6 +105,14 @@ function RouteEditor() {
     return [...own, ...schema];
   };
   const visible = (field: keyof RouteForm) => submitted || !isNew || touched.has(field);
+  const placedFilterIssues: PlacedIssue[] = visible('filters')
+    ? issues.flatMap((issue) => {
+        const target = fieldForFilterPointer(routePointer, issue.pointer, candidate.filters);
+        return target ? [{ target, issue }] : [];
+      })
+    : [];
+  const anyExact = candidate.matches.some((m) => m.path.type === 'Exact');
+  const firstPath = candidate.matches[0]?.path ?? { type: 'PathPrefix' as const, value: '/' };
   const fieldIssues = (field: keyof RouteForm): SchemaIssue[] => (visible(field) ? allFieldIssues(field) : []);
   const describedBy = (field: keyof RouteForm, help?: string) =>
     [help, fieldIssues(field).length > 0 ? `${field}-issues` : undefined].filter(Boolean).join(' ') || undefined;
@@ -335,6 +345,20 @@ function RouteEditor() {
           )}
         </fieldset>
 
+        <fieldset className={f.fieldset}>
+          <legend className={f.legend}>
+            <span className={f.step}>5</span>
+            {t.filters}
+          </legend>
+          <FiltersFieldset
+            form={form.filters}
+            onChange={(next) => update('filters', next)}
+            match={firstPath}
+            anyExact={anyExact}
+            placed={placedFilterIssues}
+          />
+        </fieldset>
+
         <div className={f.formActions}>
           <Button variant="secondary" onPress={() => navigate(isNew ? '/routes' : routePath(original.id))}>
             {t.cancel}
```

Patch for `apps/web-console/src/pages/routes/RouteInspector.tsx` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/routes/RouteInspector.tsx b/apps/web-console/src/pages/routes/RouteInspector.tsx
--- a/apps/web-console/src/pages/routes/RouteInspector.tsx
+++ b/apps/web-console/src/pages/routes/RouteInspector.tsx
@@ -28,6 +28,25 @@ function Step({ label, children }: { label: string; children: ReactNode }) {
   );
 }
 
+/** One short line per active filter; a prefix rewrite names the prefixes it swaps. */
+function filterFacts(route: Route): string[] {
+  const s = strings.routes;
+  return (route.filters ?? []).flatMap((filter) => {
+    if (filter.type === 'request_header_modifier') return [s.filterRequestHeaders];
+    if (filter.type === 'response_header_modifier') return [s.filterResponseHeaders];
+    if (filter.type === 'request_query_modifier') return [s.filterQuery];
+    const facts: string[] = [];
+    const path = filter.path;
+    if (path?.type === 'replace_prefix_match') {
+      facts.push(s.filterRewritesPrefix(route.matches[0]?.path.value ?? '/', path.value));
+    } else if (path) {
+      facts.push(s.filterRewritesPath(path.value));
+    }
+    if (filter.hostname) facts.push(s.filterRewritesHost(filter.hostname));
+    return facts;
+  });
+}
+
 export function RouteInspector({ route }: { route: Route | undefined }) {
   const { draft, issues, dispatch } = useDraft();
   const rustIssues = useRustIssues();
@@ -99,6 +118,13 @@ export function RouteInspector({ route }: { route: Route | undefined }) {
             })
           )}
         </Step>
+        {route.filters && route.filters.length > 0 && (
+          <Step label={strings.routes.filters}>
+            {filterFacts(route).map((fact) => (
+              <span key={fact}>{fact}</span>
+            ))}
+          </Step>
+        )}
         <Step label={strings.routes.upstream}>
           {route.action.backend_refs.map((ref) => {
             const backend = draft.spec.backends.find((b) => b.id === ref.backend_id);
```

Patch for `apps/web-console/src/pages/routes/routeForm.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/routes/routeForm.ts b/apps/web-console/src/pages/routes/routeForm.ts
--- a/apps/web-console/src/pages/routes/routeForm.ts
+++ b/apps/web-console/src/pages/routes/routeForm.ts
@@ -1,4 +1,5 @@
 import type { GatewayConfig, Route, RouteMatch } from '../../contract/native-config';
+import { filtersFromForm, filtersToForm, type FiltersForm } from './filtersForm';
 
 export type Method = RouteMatch['methods'][number];
 export const ALL_METHODS: Method[] = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'CONNECT', 'TRACE'];
@@ -14,6 +15,7 @@ export interface RouteForm {
   backendId: string;
   weight: string;
   policyIds: string[];
+  filters: FiltersForm;
 }
 
 export function newRoute(config: GatewayConfig): Route {
@@ -41,6 +43,7 @@ export function toForm(route: Route): RouteForm {
     backendId: ref?.backend_id ?? '',
     weight: String(ref?.weight ?? 1),
     policyIds: [...route.policy_ids],
+    filters: filtersToForm(route.filters),
   };
 }
 
@@ -64,7 +67,8 @@ export function fromForm(form: RouteForm, original: Route): Route {
     path: { type: form.pathType, value: form.pathValue },
     methods: ALL_METHODS.filter((m) => form.methods.includes(m)),
   };
-  return {
+  const filters = filtersFromForm(form.filters, original.filters);
+  const next: Route = {
     ...original,
     id: form.id.trim(),
     listener_id: form.listenerId,
@@ -79,6 +83,10 @@ export function fromForm(form: RouteForm, original: Route): Route {
     },
     policy_ids: form.policyIds,
   };
+  // A route without a filter has no `filters` key: it is never written as an empty array.
+  if (filters) next.filters = filters;
+  else delete next.filters;
+  return next;
 }
 
 /** The draft as it would look with `route` saved; used to run the schema check before saving. */
@@ -101,5 +109,6 @@ export function fieldForPointer(routePointer: string, pointer: string): keyof Ro
   if (rest.startsWith('/action/backend_refs/0/weight')) return 'weight';
   if (rest.startsWith('/action/backend_refs/0')) return 'backendId';
   if (rest.startsWith('/policy_ids')) return 'policyIds';
+  if (rest.startsWith('/filters')) return 'filters';
   return 'form';
 }
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/pages/routes)
```

Expected:

```text
Test Files  5 passed (5)
Tests  62 passed (62)
```

Whole suite and lint:

```bash
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm vitest run)
```

Expected:

```text
$ node scripts/gen-types.mjs --check
$ tsc -p tsconfig.json
$ eslint .
Contract types are up to date.
Test Files  56 passed (56)
Tests  742 passed (742)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/i18n/strings.ts \
  apps/web-console/src/pages/routes/FiltersFieldset.module.css \
  apps/web-console/src/pages/routes/FiltersFieldset.tsx \
  apps/web-console/src/pages/routes/RouteEditorPage.test.tsx \
  apps/web-console/src/pages/routes/RouteEditorPage.tsx \
  apps/web-console/src/pages/routes/RouteInspector.tsx \
  apps/web-console/src/pages/routes/RoutesPage.test.tsx \
  apps/web-console/src/pages/routes/routeForm.test.ts \
  apps/web-console/src/pages/routes/routeForm.ts
git commit -m "feat(console): route editor step 5 filters and the inspector filters fact (E1b)"
```

---

### Task 10: Console: the explain rewrite block, the E1a explain copy Minors, and the Playwright specs

Spec §10.2 Explain, §11.5. `ExplainMatch.rewrite`, the "Upstream target / Upstream host / Request header changes / Response header changes" rows, and two folded E1a Minors (T7 M1 and T9 #7): the allowed-preflight copy now reads "Allowed by the CORS policy: 204" and `cors_preflight` is a discriminated type, so the unreachable `reason ?? 'origin_not_allowed'` fallback is gone. Playwright: an E1b scenario in `console.spec.ts` (all five widths, with the axe scan) and one in `local-console.spec.ts` against the real `gatewayd`.

**Files:**
- Modify: `apps/web-console/src/api/types.ts`, `apps/web-console/src/i18n/strings.ts`, `apps/web-console/src/pages/explain/ExplainPage.test.tsx`, `apps/web-console/src/pages/explain/ExplainPage.tsx`, `apps/web-console/tests/e2e-local/local-console.spec.ts`, `apps/web-console/tests/e2e/console.spec.ts`

**Interfaces:**
- Consumes: Task 6's explain JSON; Tasks 8–9's editor.
- Produces:
  - `ExplainOperations`, `ExplainMatch.rewrite?`, `ExplainMatch.cors_preflight` as a union on `status`; `strings.explain.{upstreamTarget, upstreamHost, requestHeaderChanges, responseHeaderChanges, unchanged, noChanges}`; Playwright tests `E1b: add a prefix rewrite and header and query changes to a route, then export them` and `E1b: explain shows the rewrite of a route with filters, and the Rust check accepts them`.

- [ ] **Step 1: Write the failing tests**

Patch for `apps/web-console/src/pages/explain/ExplainPage.test.tsx` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/explain/ExplainPage.test.tsx b/apps/web-console/src/pages/explain/ExplainPage.test.tsx
--- a/apps/web-console/src/pages/explain/ExplainPage.test.tsx
+++ b/apps/web-console/src/pages/explain/ExplainPage.test.tsx
@@ -135,13 +135,49 @@ describe('Explain page', () => {
     await user.click(screen.getByRole('button', { name: 'Explain request' }));
     const result = await screen.findByRole('region', { name: 'Result' });
     expect(within(result).getByText('CORS preflight')).toBeInTheDocument();
-    expect(within(result).getByText('Answered by the gateway: 204')).toBeInTheDocument();
+    expect(within(result).getByText('Allowed by the CORS policy: 204')).toBeInTheDocument();
     await user.click(screen.getByRole('button', { name: 'Explain request' }));
     // A new answer replaces the result region.
     const refused = await screen.findByRole('region', { name: 'Result' });
     expect(await within(refused).findByText('Refused: 403, origin not allowed')).toBeInTheDocument();
   });
 
+  it('shows the rewrite and the header changes when the route has filters', async () => {
+    const api = fakeApi();
+    api.explain.mockResolvedValueOnce({
+      version: 1,
+      valid: true,
+      matched: true,
+      evaluation_scope: 'static-routing-only',
+      listener_id: 'http',
+      route_id: 'echo-route',
+      action: { type: 'forward', backend_refs: [{ backend_id: 'echo', weight: 1 }] },
+      policy_ids: [],
+      plugin_ids: [],
+      rewrite: {
+        original_target: '/v1/orders?id=7',
+        effective_target: '/orders?id=7&via=gw',
+        effective_host: 'orders.internal',
+        request_headers: { set: [{ name: 'x-api-version', value: '1' }], add: [], remove: ['x-debug'] },
+        response_headers: { set: [], add: [{ name: 'cache-control', value: 'no-store' }], remove: [] },
+      },
+    } satisfies ExplainMatch);
+    const { user } = renderApp('/explain', api);
+    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
+    const result = await screen.findByRole('region', { name: 'Result' });
+    expect(within(result).getByText('/v1/orders?id=7 → /orders?id=7&via=gw')).toBeInTheDocument();
+    expect(within(result).getByText('orders.internal')).toBeInTheDocument();
+    expect(within(result).getByText('set x-api-version: 1; remove x-debug')).toBeInTheDocument();
+    expect(within(result).getByText('add cache-control: no-store')).toBeInTheDocument();
+  });
+
+  it('has no rewrite rows for a route without filters', async () => {
+    const { user } = renderApp('/explain', fakeApi());
+    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
+    const result = await screen.findByRole('region', { name: 'Result' });
+    expect(within(result).queryByText('Upstream target')).toBeNull();
+  });
+
   it('has no CORS preflight row for an ordinary request', async () => {
     const { user } = renderApp('/explain', fakeApi());
     await user.click(await screen.findByRole('button', { name: 'Explain request' }));
```

Patch for `apps/web-console/tests/e2e-local/local-console.spec.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/tests/e2e-local/local-console.spec.ts b/apps/web-console/tests/e2e-local/local-console.spec.ts
--- a/apps/web-console/tests/e2e-local/local-console.spec.ts
+++ b/apps/web-console/tests/e2e-local/local-console.spec.ts
@@ -189,3 +189,24 @@ test('a session that ends mid-edit keeps the edit and saves it after signing in
   expect(saved.draft.spec.routes[0].hostnames).toEqual(['kept.localhost']);
   await expect(page.getByText('kept.localhost').first()).toBeVisible();
 });
+
+test('E1b: explain shows the rewrite of a route with filters, and the Rust check accepts them', async ({ page }) => {
+  await signedIn(page);
+  await page.goto('/routes/echo-route/edit');
+  const step = page.getByRole('group', { name: /Filters$/ });
+  await step.getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }).check();
+  await step.getByLabel('Path', { exact: true }).selectOption('prefix');
+  await step.getByLabel('With', { exact: true }).fill('/orders');
+  await step.getByLabel('Upstream host', { exact: true }).fill('orders.internal');
+  await page.getByRole('button', { name: 'Save to draft' }).click();
+  await page.getByRole('button', { name: 'Validate' }).click();
+  await expect(validationStatus(page)).toContainText('No errors');
+
+  await page.getByRole('button', { name: 'Explain', exact: true }).click();
+  await page.getByLabel('Path', { exact: true }).fill('/api/items?id=7');
+  await page.getByRole('button', { name: 'Explain request' }).click();
+  const result = page.getByRole('region', { name: 'Result' });
+  await expect(result).toContainText('/api/items?id=7 → /orders/items?id=7');
+  await expect(result).toContainText('orders.internal');
+  await expectNoAxeViolations(page);
+});
```

Patch for `apps/web-console/tests/e2e/console.spec.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/tests/e2e/console.spec.ts b/apps/web-console/tests/e2e/console.spec.ts
--- a/apps/web-console/tests/e2e/console.spec.ts
+++ b/apps/web-console/tests/e2e/console.spec.ts
@@ -475,6 +475,48 @@ test('E1a: create a CORS policy, bind it to a route and trust a proxy on a liste
   });
 });
 
+interface ExportedFilters {
+  spec: { routes: Array<{ id: string; filters?: unknown[] }> };
+}
+
+test('E1b: add a prefix rewrite and header and query changes to a route, then export them', async ({ page }) => {
+  await page.goto('/routes/echo-route/edit');
+  await expect(page.getByRole('heading', { level: 1, name: 'Edit route echo-route' })).toBeVisible();
+  const step = page.getByRole('group', { name: /Filters$/ });
+  await expect(step.getByText('No changes. Headers are forwarded as received.')).toBeVisible();
+
+  await step.getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }).check();
+  await step.getByLabel('Path', { exact: true }).selectOption('prefix');
+  await step.getByLabel('With', { exact: true }).fill('/orders');
+  await expect(step.getByText('GET /api/example → /orders/example')).toBeVisible();
+
+  const request = step.getByRole('group', { name: 'Request headers' });
+  await request.getByRole('button', { name: 'Add change' }).click();
+  await request.getByLabel('Request headers change 1 name').fill('Host');
+  await expect(request.getByText('This header is managed by the gateway and cannot be changed here.')).toBeVisible();
+  await request.getByLabel('Request headers change 1 name').fill('X-Api-Version');
+  await request.getByLabel('Request headers change 1 value').fill('2');
+
+  const query = step.getByRole('group', { name: 'Query parameters' });
+  await query.getByRole('button', { name: 'Add change' }).click();
+  await query.getByLabel('Query parameters change 1 name').fill('via');
+  await query.getByLabel('Query parameters change 1 value').fill('gateway');
+  await expectNoAxeViolations(page);
+  await page.getByRole('button', { name: 'Save to draft' }).click();
+  await expect(page.getByRole('complementary', { name: 'echo-route' }).getByText('Rewrites /api → /orders')).toBeVisible();
+
+  const [download] = await Promise.all([
+    page.waitForEvent('download'),
+    page.getByRole('button', { name: 'Export JSON' }).click(),
+  ]);
+  const draft = JSON.parse(readFileSync(await download.path(), 'utf8')) as ExportedFilters;
+  expect(draft.spec.routes.find((r) => r.id === 'echo-route')!.filters).toEqual([
+    { type: 'url_rewrite', path: { type: 'replace_prefix_match', value: '/orders' } },
+    { type: 'request_header_modifier', set: [{ name: 'x-api-version', value: '2' }] },
+    { type: 'request_query_modifier', set: [{ name: 'via', value: 'gateway' }] },
+  ]);
+});
+
 // ---- Gateways menu group -------------------------------------------------------------------------------------
 
 const SAMPLE_PATHS = [
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/pages/explain)
```

Expected:

```text
FAIL src/pages/explain/ExplainPage.test.tsx
Test Files  1 failed (1)
Tests  2 failed | 10 passed (12)
```

- [ ] **Step 3: Implement**

Patch for `apps/web-console/src/api/types.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/api/types.ts b/apps/web-console/src/api/types.ts
--- a/apps/web-console/src/api/types.ts
+++ b/apps/web-console/src/api/types.ts
@@ -59,6 +59,13 @@ export interface ExplainRequest {
   listener?: string;
 }
 
+/** The header changes of a route, as gatewayd resolved them (names are lowercase). */
+export interface ExplainOperations {
+  set: ExplainHeader[];
+  add: ExplainHeader[];
+  remove: string[];
+}
+
 /** POST /api/console/explain on a valid draft: gatewayd's static routing answer. */
 export interface ExplainMatch {
   version: number;
@@ -74,10 +81,23 @@ export interface ExplainMatch {
    * Present when the request is a CORS preflight for a route that binds a `cors` policy (E1a): the
    * route was selected with Access-Control-Request-Method, and the gateway answers it locally.
    */
-  cors_preflight?: {
-    policy_id: string;
-    status: 204 | 403;
-    reason: null | 'origin_not_allowed' | 'method_not_allowed' | 'headers_not_allowed';
+  cors_preflight?:
+    | { policy_id: string; status: 204; reason: null }
+    | {
+        policy_id: string;
+        status: 403;
+        reason: 'origin_not_allowed' | 'method_not_allowed' | 'headers_not_allowed';
+      };
+  /**
+   * Present when the route has `filters` (E1b) and the request is not a CORS preflight: what the
+   * upstream would receive. Targets include the query; `effective_host` is null when the Host is kept.
+   */
+  rewrite?: {
+    original_target: string;
+    effective_target: string;
+    effective_host: string | null;
+    request_headers: ExplainOperations | null;
+    response_headers: ExplainOperations | null;
   };
 }
 
```

Patch for `apps/web-console/src/i18n/strings.ts` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/i18n/strings.ts b/apps/web-console/src/i18n/strings.ts
--- a/apps/web-console/src/i18n/strings.ts
+++ b/apps/web-console/src/i18n/strings.ts
@@ -508,8 +508,14 @@ export const strings = {
     stale: 'The draft changed after this result. Explain the request again to see the current answer.',
     invalidHeader: (line: string) => `"${line}" is not in the form Name: Value.`,
     corsPreflight: 'CORS preflight',
-    preflightAllowed: 'Answered by the gateway: 204',
+    preflightAllowed: 'Allowed by the CORS policy: 204',
     preflightDenied: (reason: string) => `Refused: 403, ${reason.replace(/_/g, ' ')}`,
+    upstreamTarget: 'Upstream target',
+    upstreamHost: 'Upstream host',
+    requestHeaderChanges: 'Request header changes',
+    responseHeaderChanges: 'Response header changes',
+    unchanged: (target: string) => `${target} (unchanged)`,
+    noChanges: 'None',
     requiresLocal: 'Explain needs the local console (U2). Start zaaf-console to use it.',
   },
 
```

Patch for `apps/web-console/src/pages/explain/ExplainPage.tsx` (apply with `git apply`):

```diff
diff --git a/apps/web-console/src/pages/explain/ExplainPage.tsx b/apps/web-console/src/pages/explain/ExplainPage.tsx
--- a/apps/web-console/src/pages/explain/ExplainPage.tsx
+++ b/apps/web-console/src/pages/explain/ExplainPage.tsx
@@ -2,7 +2,7 @@ import { CircleCheck } from 'lucide-react';
 import { useId, useRef, useState, type FormEvent } from 'react';
 import { Link } from 'react-router';
 import { ApiError, endsSession } from '../../api/client';
-import type { ExplainHeader, ExplainRequest, ExplainResponse } from '../../api/types';
+import type { ExplainHeader, ExplainOperations, ExplainRequest, ExplainResponse } from '../../api/types';
 import { useDraft } from '../../draft/DraftProvider';
 import { strings } from '../../i18n/strings';
 import { useLocalSync } from '../../local/LocalSync';
@@ -188,6 +188,16 @@ export function ExplainPage() {
   );
 }
 
+/** `set a: 1; add b: 2; remove c`, set first, then add, then remove. */
+function describeOperations(operations: ExplainOperations): string {
+  const parts = [
+    ...operations.set.map((h) => `set ${h.name}: ${h.value}`),
+    ...operations.add.map((h) => `add ${h.name}: ${h.value}`),
+    ...operations.remove.map((name) => `remove ${name}`),
+  ];
+  return parts.length === 0 ? t.noChanges : parts.join('; ');
+}
+
 function ExplainResult({ id, result }: { id: string; result: ExplainResponse }) {
   return (
     <section className={styles.result} aria-labelledby={id}>
@@ -230,8 +240,36 @@ function ExplainResult({ id, result }: { id: string; result: ExplainResponse })
                 <dd>
                   {result.cors_preflight.status === 204
                     ? t.preflightAllowed
-                    : t.preflightDenied(result.cors_preflight.reason ?? 'origin_not_allowed')}
+                    : t.preflightDenied(result.cors_preflight.reason)}
+                </dd>
+              </>
+            )}
+            {result.rewrite && (
+              <>
+                <dt>{t.upstreamTarget}</dt>
+                <dd className="mono">
+                  {result.rewrite.original_target === result.rewrite.effective_target
+                    ? t.unchanged(result.rewrite.original_target)
+                    : `${result.rewrite.original_target} → ${result.rewrite.effective_target}`}
                 </dd>
+                {result.rewrite.effective_host !== null && (
+                  <>
+                    <dt>{t.upstreamHost}</dt>
+                    <dd className="mono">{result.rewrite.effective_host}</dd>
+                  </>
+                )}
+                {result.rewrite.request_headers && (
+                  <>
+                    <dt>{t.requestHeaderChanges}</dt>
+                    <dd className="mono">{describeOperations(result.rewrite.request_headers)}</dd>
+                  </>
+                )}
+                {result.rewrite.response_headers && (
+                  <>
+                    <dt>{t.responseHeaderChanges}</dt>
+                    <dd className="mono">{describeOperations(result.rewrite.response_headers)}</dd>
+                  </>
+                )}
               </>
             )}
             <dt>{t.upstreams}</dt>
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/pages/explain)
```

Expected:

```text
Test Files  1 passed (1)
Tests  12 passed (12)
```

```bash
(cd apps/web-console && pnpm exec playwright test --project=desktop-1440 -g E1b)
```

Expected:

```text
1 passed
```

```bash
(cd apps/web-console && ZAAF_CONSOLE_PYTHON="$LPY" PYTHONPATH="$(git rev-parse --show-toplevel)/python/local-console/src" pnpm exec playwright test --config playwright.local.config.ts)
```

Expected:

```text
9 passed
```

Whole suite and lint:

```bash
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm vitest run)
```

Expected:

```text
$ node scripts/gen-types.mjs --check
$ tsc -p tsconfig.json
$ eslint .
Contract types are up to date.
Test Files  56 passed (56)
Tests  744 passed (744)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/api/types.ts \
  apps/web-console/src/i18n/strings.ts \
  apps/web-console/src/pages/explain/ExplainPage.test.tsx \
  apps/web-console/src/pages/explain/ExplainPage.tsx \
  apps/web-console/tests/e2e-local/local-console.spec.ts \
  apps/web-console/tests/e2e/console.spec.ts
git commit -m "feat(console): explain shows the rewrite block; E1a explain copy minors (E1b)"
```

---

### Task 11: Local console tests: explain passes `rewrite` through, filters apply to a real `gatewayd`, no restart, Rust pointers

Spec §8.1, §10.3, §11.6. `zaaf-console` validates, explains and applies through `gatewayd`, so it accepts `filters` without a Python change; these are characterisation tests that pass on the first run, because Tasks 1–6 already implement what they exercise. A failure here is a defect in an earlier task.

**Files:**
- Modify: `python/local-console/tests/test_api_console.py`, `python/local-console/tests/test_apply_real_gateway.py`, `python/local-console/tests/test_gatewayd.py`, `python/local-console/tests/test_restart_check.py`

**Interfaces:**
- Consumes: Tasks 1–6 through `gatewayd check`, `explain` and the admin socket.
- Produces:
  - `test_explain_passes_the_rewrite_block_through`, `test_route_filters_need_no_restart`, `test_check_reports_a_protected_filter_header_at_its_pointer`, `test_apply_route_filters_against_real_gatewayd`.

- [ ] **Step 1: Write the tests**

Patch for `python/local-console/tests/test_api_console.py` (apply with `git apply`):

```diff
diff --git a/python/local-console/tests/test_api_console.py b/python/local-console/tests/test_api_console.py
--- a/python/local-console/tests/test_api_console.py
+++ b/python/local-console/tests/test_api_console.py
@@ -199,6 +199,39 @@ def test_explain_passes_the_cors_preflight_through(client) -> None:
     assert "cors_preflight" not in plain
 
 
+FILTERS = [
+    {"type": "url_rewrite", "hostname": "orders.internal", "path": {"type": "replace_prefix_match", "value": "/orders"}},
+    {"type": "request_header_modifier", "set": [{"name": "x-api-version", "value": "1"}], "remove": ["x-debug"]},
+    {"type": "response_header_modifier", "add": [{"name": "cache-control", "value": "no-store"}]},
+    {"type": "request_query_modifier", "set": [{"name": "via", "value": "gateway"}]},
+]
+
+
+def test_explain_passes_the_rewrite_block_through(client) -> None:
+    document = copy.deepcopy(EXAMPLE)
+    document["spec"]["routes"][0]["filters"] = FILTERS
+    put_draft(client, document, 1)
+    response = client.post(
+        "/api/console/explain",
+        json={"host": "api.localhost", "method": "GET", "path": "/api/items?id=7"},
+        headers=CSRF,
+    )
+    assert response.status_code == 200
+    assert response.json()["rewrite"] == {
+        "original_target": "/api/items?id=7",
+        "effective_target": "/orders/items?id=7&via=gateway",
+        "effective_host": "orders.internal",
+        "request_headers": {"set": [{"name": "x-api-version", "value": "1"}], "add": [], "remove": ["x-debug"]},
+        "response_headers": {"set": [], "add": [{"name": "cache-control", "value": "no-store"}], "remove": []},
+    }
+    # A route without filters has no rewrite block.
+    put_draft(client, EXAMPLE, 2)
+    plain = client.post(
+        "/api/console/explain", json={"host": "api.localhost", "method": "GET", "path": "/api/orders"}, headers=CSRF
+    ).json()
+    assert "rewrite" not in plain
+
+
 def test_explain_on_an_invalid_draft_returns_the_validation_errors(client) -> None:
     put_draft(client, broken_example(), 1)
     body = client.post(
```

Patch for `python/local-console/tests/test_apply_real_gateway.py` (apply with `git apply`):

```diff
diff --git a/python/local-console/tests/test_apply_real_gateway.py b/python/local-console/tests/test_apply_real_gateway.py
--- a/python/local-console/tests/test_apply_real_gateway.py
+++ b/python/local-console/tests/test_apply_real_gateway.py
@@ -465,6 +465,27 @@ def test_apply_edge_policies_against_real_gatewayd(console, real_gateway: Gatewa
     assert "access-control-allow-origin: https://app.example.com" in head
 
 
+def _filters(document: dict) -> None:
+    """E1b: a bounded rewrite and header and query changes on the example route."""
+    document["spec"]["routes"][0]["filters"] = [
+        {"type": "url_rewrite", "path": {"type": "replace_prefix_match", "value": "/orders"}},
+        {"type": "request_header_modifier", "set": [{"name": "x-api-version", "value": "1"}]},
+        {"type": "request_query_modifier", "set": [{"name": "via", "value": "gateway"}]},
+    ]
+
+
+def test_apply_route_filters_against_real_gatewayd(console, real_gateway: Gateway) -> None:
+    client, live = console
+    before = real_gateway.status()
+    assert "route_filters" in before["capabilities"]
+    result = _apply(client, _filters).json()
+    assert result["state"] == "active" and result["file_reverted"] is False
+    after = real_gateway.status()
+    assert after["generation"] == before["generation"] + 1
+    assert after["config_sha256"] == result["sha256"]
+    assert json.loads(live.read_bytes())["spec"]["routes"][0]["filters"][0]["type"] == "url_rewrite"
+
+
 def test_prepare_rejection_restores_the_file(console, real_gateway: Gateway, tmp_path: Path) -> None:
     client, live = console
     before = live.read_bytes()
```

Patch for `python/local-console/tests/test_gatewayd.py` (apply with `git apply`):

```diff
diff --git a/python/local-console/tests/test_gatewayd.py b/python/local-console/tests/test_gatewayd.py
--- a/python/local-console/tests/test_gatewayd.py
+++ b/python/local-console/tests/test_gatewayd.py
@@ -43,6 +43,17 @@ def test_check_reports_rust_errors_with_pointers(gatewayd_bin: Path, example: di
     ][0].items()
 
 
+def test_check_reports_a_protected_filter_header_at_its_pointer(gatewayd_bin: Path, example: dict) -> None:
+    """E1b: the Rust pointer into `filters` is what the console shows on the table row."""
+    example["spec"]["routes"][0]["filters"] = [
+        {"type": "request_header_modifier", "set": [{"name": "host", "value": "evil.example"}]}
+    ]
+    result = run(GatewaydRunner(gatewayd_bin).check(example))
+    assert result.exit_code == 1
+    assert result.payload["errors"][0]["pointer"] == "/spec/routes/0/filters/0/set/0/name"
+    assert "managed by the gateway" in result.payload["errors"][0]["message"]
+
+
 def test_explain_matches_the_example_route(gatewayd_bin: Path, example: dict) -> None:
     result = run(GatewaydRunner(gatewayd_bin).explain(example, ECHO_REQUEST))
     assert result.exit_code == 0
```

Patch for `python/local-console/tests/test_restart_check.py` (apply with `git apply`):

```diff
diff --git a/python/local-console/tests/test_restart_check.py b/python/local-console/tests/test_restart_check.py
--- a/python/local-console/tests/test_restart_check.py
+++ b/python/local-console/tests/test_restart_check.py
@@ -105,3 +105,11 @@ def test_client_ip_changes_need_no_restart() -> None:
     assert pointers(changed(lambda s: s["listeners"][0].update(client_ip=trusted))) == []
     with_client_ip = changed(lambda s: s["listeners"][0].update(client_ip=trusted))
     assert [p["pointer"] for p in restart_required(with_client_ip, BASE)] == []
+
+
+def test_route_filters_need_no_restart() -> None:
+    """E1b: route `filters` are compiled into the snapshot and read per request (hot)."""
+    filters = [{"type": "url_rewrite", "hostname": "orders.internal"}]
+    candidate = changed(lambda s: s["routes"].append({"id": "x", "filters": filters}))
+    assert pointers(candidate) == []
+    assert [p["pointer"] for p in restart_required(candidate, BASE)] == []
```

- [ ] **Step 2: Run them (they pass at once) and the whole local-console suite**

```bash
(cd python/local-console && PYTHONPATH=src ZAAF_GATEWAYD="$PWD/../../target/release/gatewayd" $LPY -m pytest -q -p no:cacheprovider)
```

Expected:

```text
723 passed
```

- [ ] **Step 3: Commit**

```bash
git add python/local-console/tests/test_api_console.py \
  python/local-console/tests/test_apply_real_gateway.py \
  python/local-console/tests/test_gatewayd.py \
  python/local-console/tests/test_restart_check.py
git commit -m "test(local-console): explain rewrite, filters apply, restart check and Rust pointer for filters (E1b)"
```

---

### Task 12: Docs and evidence, then the full verification of the finished branch

Spec §12 (E1b delivery), §14. README, `docs/OPERATIONS.md` (a new "Route filters and version routing" section, the access-log rows, the Lua input wording, Known limitations), the v0.2.0 notes, the example notes, `IMPLEMENTATION_PLAN.md` E1 boxes 1 and 3 and the `ACCEPTANCE_MATRIX.md` FR-29 row with their evidence. Then every check of §14 runs on the finished branch.

**Files:**
- Modify: `README.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/OPERATIONS.md`, `docs/releases/v0.2.0.md`, `examples/standalone/README.md`

**Interfaces:**
- Consumes: Everything above.
- Produces:
  - The documentation commit; a branch ready for review and merge.

- [ ] **Step 1: Update the documentation and the evidence**

Patch for `README.md` (apply with `git apply`):

```diff
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -57,7 +57,7 @@ with bounded Lua plugins, atomic hot reload, a web console and optional Python m
 <td width="33%" valign="top">
 
 **⊘ Policies**<br>
-<sub>JWT (RS256) against the policy's JWKS, failing closed with 503 once the keys are stale. Per-node token-bucket rate limits by client IP or JWT subject, answering 429 with <code>Retry-After</code>. IP allow and deny lists, and CORS with preflights answered by the gateway.</sub>
+<sub>JWT (RS256) against the policy's JWKS, failing closed with 503 once the keys are stale. Per-node token-bucket rate limits by client IP or JWT subject, answering 429 with <code>Retry-After</code>. IP allow and deny lists, and CORS with preflights answered by the gateway. Route filters rewrite the upstream path and host and edit request headers, response headers and the query; with version routing they send `/v1` and `/v2` to different upstreams.</sub>
 
 </td>
 </tr>
@@ -186,6 +186,7 @@ The repository started from the **v0.4 documentation baseline** in `docs/`. The
 | Local console U2, U3a, U3b and U3c (`python/local-console`) | Implemented: `zaaf-console` serves the console on 127.0.0.1 with an `admin` sign-in (default `admin123`, must be changed at first sign-in), keeps one versioned draft of a `--config` file, and validates and explains it with the real `gatewayd check`/`explain` (static only). U3 (local mode, needs gatewayd V6a or newer, which `main` has): with `--admin-socket`, Apply, Rollback, Adopt live file, runtime status and an audit log are implemented in the backend (U3a) and tested against the real gatewayd, and the web console has the Review & apply, History, Gateways and Activity pages, with re-authentication and no success shown before the gateway confirms it (U3b); both are tested end to end against a real gatewayd (`ZAAF_E2E_APPLY=1 pnpm test:e2e:apply`). The V8 installer option for `/etc/gateway/managed/` is a follow-up. Live traffic (U3c): when the `telemetry.metrics_address` of the configuration gatewayd runs is a loopback IP with a fixed port, the console reads gatewayd's `/metrics` every 5 s while someone looks and shows req/s, p95, 4xx and 5xx share per route and per upstream, plus upstream failures (no answer from the upstream) apart from 5xx, as charts with data tables on the Overview and route detail and as numbers on the Traffic map. Rates come from real scrapes only: gaps stay gaps, and otherwise it says why there are no numbers. See [python/local-console/README.md](python/local-console/README.md). |
 | Control plane C1 (`python/control-plane`, `gateway-control`): Bearer tokens from any OIDC identity provider (RS256, ES256) with four roles (`viewer` < `editor` < `publisher` < `admin`), one draft per deployment set, validation with the real `gatewayd check`, publish to immutable revisions, an audit log and a transactional outbox in PostgreSQL 17. C1 sends nothing to any node and never changes a gateway. See [python/control-plane/README.md](python/control-plane/README.md) | Implemented (C1, merged after v0.1.0) |
 | Upstream health: optional `backends[].health` with active probes (TCP or TLS connect, or HTTP `GET` with an `expected_status` range; healthy and unhealthy thresholds; one `upstream-health` thread, at most 64 probes at once) and passive outlier detection (consecutive real-traffic failures, ejection doubling up to `max_ejection_ms` with ±10 % jitter, a half-open budget), and `max_ejected_percent`. A route skips a backend with no usable endpoint and answers 503 `no_healthy_upstream` only when every backend is down. No retry is added. See [Upstream health](docs/OPERATIONS.md#upstream-health) | Implemented (E3) |
+| Route filters and version routing: route `filters` (`url_rewrite` of the upstream path by prefix or full path and of the upstream host; request and response header modifiers; request query modifier; at most 16 operations per modifier, protected names refused), computed once and applied to the upstream request, the matched route's policies always running on the original request; access log `original_path`, `effective_path` and `effective_host`; `gatewayd explain` shows the rewrite. See [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing) and `examples/standalone/gateway-versioning.json` | Implemented (E1b) |
 | Client IP, IP access and CORS: listener `client_ip` (`trusted_proxies`, `X-Forwarded-For` or `Forwarded`, `max_hops`; a malformed or too long chain falls back to the peer and is counted); policy `ip_access` (IPv4 and IPv6 CIDR `allow` and `deny`, deny wins, 403 `ip_denied`); policy `cors` (exact origins or `*`, preflights answered 204 or 403 `cors_preflight_denied` by the gateway and never forwarded, CORS headers and `Vary: Origin` on every response of the route, gateway errors included). Access log `client_ip` is the resolved client, `peer_ip` the TCP peer. See [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors) | Implemented (E1a) |
 | Distribution and node enrollment (C2): `gatewayd serve --managed` receives published revisions from the control plane over one mTLS gRPC stream and answers ACK or NACK, with operator-issued node certificates, a node registry, epoch fencing and a nodes view in the Admin API. See [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [python/control-plane/README.md](python/control-plane/README.md#distributor-c2) | [Implemented (C2)](docs/OPERATIONS.md#managed-mode-c2) |
 
@@ -197,9 +198,9 @@ The repository started from the **v0.4 documentation baseline** in `docs/`. The
 | Console | U1 example mode · U2 local console · U3 apply, rollback and live traffic | Released in **v0.1.0** (source only; the tarballs hold the gateway) |
 | Control plane | C1 drafts, validate, publish, audit, outbox | **On `main`** since PR #18 |
 | Upstream health | E3 active and passive health checks, ejection, circuit breaker | Implemented (E3): see [Upstream health](docs/OPERATIONS.md#upstream-health) |
-| Edge policies | E1a client IP, IP access and CORS · E1b route filters and version routing | E1a implemented: see [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors); E1b planned |
+| Edge policies | E1a client IP, IP access and CORS · E1b route filters and version routing | Implemented: see [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors) (E1a) and [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing) (E1b) |
 | Distribution | C2 mTLS snapshot distribution and node enrollment | Implemented (C2): see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) |
-| Next | C3 rollout, rollback, secrets and offline restart · E1b route filters and version routing | Planned in [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) |
+| Next | C3 rollout, rollback, secrets and offline restart | Planned in [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) |
 
 ## Build
 
@@ -243,6 +244,7 @@ The operator reference for `serve` is in **[docs/OPERATIONS.md](docs/OPERATIONS.
 - [Upstream retries](docs/OPERATIONS.md#upstream-retries): the one stale-connection retry and everything that is never retried.
 - [Upstream health](docs/OPERATIONS.md#upstream-health): the `health` block, active probes, passive ejection, selection, reload behaviour, events and status.
 - [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors): trusted proxies, the resolved client, `ip_access` lists and CORS preflights.
+- [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing): the four filters, protected headers, rewrite semantics and version routing by path or header.
 - [Reload and admin socket](docs/OPERATIONS.md#reload-and-admin-socket): triggers, the pipeline, restart-only changes, generations, state carried over, drain, shutdown and the admin API.
 - [Managed mode (C2)](docs/OPERATIONS.md#managed-mode-c2): `serve --managed`, the bootstrap, node identity and rotation, readiness, ACK and NACK codes, fencing, reconnects and status.
 - [Known limitations](docs/OPERATIONS.md#known-limitations): the full list.
@@ -255,6 +257,7 @@ The main limits of v0.1.0; the full list with the reasons is in [Known limitatio
 - Rate limits are per node, not a cluster quota: N gateway nodes allow up to N times the configured rate.
 - `/metrics` has no authentication: keep `metrics_address` on loopback or behind a network boundary.
 - The access log records `client_ip` and `peer_ip`, which are personal data, and paths as sent (without the query): set log retention and access accordingly.
+- Route filters cannot set credentials, framing or forwarding headers, and nothing is routed again after a rewrite; upstream credential injection belongs to E2.
 - CORS is not authentication: an allowed preflight grants nothing, and the actual request still runs the route's JWT and rate limits. Preflights are not rate-limited.
 - `timeouts.total_ms` is best effort on Pingora 0.9.1, and WebSocket works over HTTP/1.1 `Upgrade` only (no WebSocket over HTTP/2).
 - Certificate rotation, listener changes, `admin.socket_path` and `telemetry.metrics_address` need a restart, and a reload does not follow a swapped symlink (such as a Kubernetes ConfigMap volume).
```

Patch for `docs/ACCEPTANCE_MATRIX.md` (apply with `git apply`):

```diff
diff --git a/docs/ACCEPTANCE_MATRIX.md b/docs/ACCEPTANCE_MATRIX.md
--- a/docs/ACCEPTANCE_MATRIX.md
+++ b/docs/ACCEPTANCE_MATRIX.md
@@ -34,7 +34,7 @@ Status: parser/compiler/matcher offline dan CLI F0/V1 telah diimplementasikan; e
 | FR-26 | U1 | Screenshot browser dengan font DT Flow aktual/fallback; token/komponen ungu konsisten dan responsive; PNG konsep tidak dihitung |
 | FR-27 | V2, V3, V7, C1, U2 | GET/POST/PUT/PATCH/DELETE/HEAD/OPTIONS, upstream status preservation, no content HEAD/204/304; gateway code/request ID, auth challenge, Problem Details admin dan gRPC trailer/status |
 | FR-28 | E1 | Preflight allowed/denied, credentials+origin, Vary, expose/max-age, error response CORS, auth request aktual tetap berjalan. **Bukti E1a:** unit `crates/gateway-config/src/cors.rs`, `crates/gateway-runtime/src/cors.rs`; E2E `tests/integration/test_cors.py` (preflight 204 tidak diteruskan, preflight ditolak 403 tanpa header CORS, origin dengan credentials, `Vary: Origin` termasuk error, expose/max-age, CORS pada 401/403/413/429/502/503, preflight tidak mengotorisasi request aktual); console `PolicyEditorPage.test.tsx` |
-| FR-29 | E1 | Path/query/header/version tests, original/effective auth resource, CRLF/protected mutation, duplicate/encoded values dan response streaming |
+| FR-29 | E1 | Path/query/header/version tests, original/effective auth resource, CRLF/protected mutation, duplicate/encoded values dan response streaming. **Bukti E1b:** unit `crates/gateway-config/tests/{effective,compile,parse,path,protected}.rs` dan `crates/gateway-runtime/src/rewrite.rs`; E2E `tests/integration/test_route_filters.py` (`test_prefix_and_full_path_rewrite`, `test_query_modifier`, `test_request_header_modifier`, `test_response_header_modifier`, `test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth`, `test_protected_and_framing_headers_reach_upstream_unchanged`, `test_duplicate_query_and_header_values_are_deterministic`, `test_encoded_path_bytes_are_kept_and_never_decoded`, `test_response_modifier_keeps_sse_and_chunked_streaming`, `test_routes_without_filters_are_unchanged`) dan `tests/integration/test_version_routing.py`; console `filtersForm.test.ts`, `RouteEditorPage.test.tsx`, `ExplainPage.test.tsx` |
 | FR-30 | V2, V3, V7 | Oversize target/header/body streamed, byte cap tanpa unbounded buffer, 413/414/431 atau safe termination sesudah committed |
 | FR-31 | E2 | Header key creation sekali tampil, verifier protected, tenant scope/expiry/rotate/revoke, propagation/freshness dan canary redaction |
 | FR-32 | V4, C1, E2 | JWT V4, opaque introspection active/inactive/outage/cache bound; admin OIDC terpisah, ID/refresh token bukan API credential |
```

Patch for `docs/IMPLEMENTATION_PLAN.md` (apply with `git apply`):

```diff
diff --git a/docs/IMPLEMENTATION_PLAN.md b/docs/IMPLEMENTATION_PLAN.md
--- a/docs/IMPLEMENTATION_PLAN.md
+++ b/docs/IMPLEMENTATION_PLAN.md
@@ -336,9 +336,9 @@ Semua task berikut **planned**, terpisah dari scope M1. Capability flags membuat
 
 **Target:** M1.1. **Depends:** V2/V3/V4/V6/V7. **Files target:** config model/schema/IR, native policy/runtime adapters, integration CORS/transform/IP tests dan form UI bila tersedia.
 
-- [ ] Definisikan typed rules/order: route match→bounded rewrite→auth resource context→policy→upstream; simpan original/effective metadata untuk diagnosis aman. Ambiguous auth/rewrite configuration ditolak.
+- [x] Definisikan typed rules/order: route match→bounded rewrite→auth resource context→policy→upstream; simpan original/effective metadata untuk diagnosis aman. Ambiguous auth/rewrite configuration ditolak. **Bukti E1b:** unit `crates/gateway-config/tests/{parse,compile,effective,routing,path,protected}.rs` (model `filters`, satu `url_rewrite` per rute, `replace_prefix_match` hanya dengan PathPrefix, nama header terlindungi ditolak), `crates/gateway-runtime/src/rewrite.rs`, `crates/gateway-telemetry/src/logs.rs` (`original_path`, `effective_path`, `effective_host`); E2E `tests/integration/test_route_filters.py::test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth`; CLI `apps/gatewayd/tests/config_cli.rs` (`explain_shows_the_rewrite_of_a_route_with_filters`). Urutan: rewrite dihitung sebelum JWT dan rate limit tetapi tidak ada routing ulang, sehingga policy yang berjalan selalu milik rute yang cocok (spec E1 §5.6, §7).
 - [x] Uji credentialed CORS tanpa wildcard, Vary Origin, allowed/disallowed preflight dan CORS pada reject responses; tidak menganggap preflight auth bypass untuk request aktual. **Bukti E1a:** unit `crates/gateway-config/src/cors.rs`, `crates/gateway-runtime/src/cors.rs`, `crates/gateway-config/tests/{parse,compile,routing}.rs`; E2E `tests/integration/test_cors.py`; CLI `apps/gatewayd/tests/config_cli.rs` (`explain_answers_a_cors_preflight_like_the_runtime`). Urutan: `ip_access` dan preflight CORS dijalankan sesudah route match dan sebelum auth; keduanya tidak mengubah path, jadi konteks auth tidak berubah (spec E1 §7).
-- [ ] Uji version header/path selection, duplicate header/query, encoding, protected-header/CRLF, response header limits dan backward compatibility.
+- [x] Uji version header/path selection, duplicate header/query, encoding, protected-header/CRLF, response header limits dan backward compatibility. **Bukti E1b:** E2E `tests/integration/test_version_routing.py` (setiap baris spec E1 §6), `tests/integration/test_route_filters.py` (`test_duplicate_query_and_header_values_are_deterministic`, `test_encoded_path_bytes_are_kept_and_never_decoded`, `test_protected_and_framing_headers_reach_upstream_unchanged`, `test_response_header_modifier`, `test_response_modifier_keeps_sse_and_chunked_streaming`, `test_routes_without_filters_are_unchanged`); unit `crates/gateway-config/tests/parse.rs` (16 operasi) dan `crates/gateway-config/tests/compile.rs` (16 KiB) dan vektor bersama `contracts/config/test-vectors/url-rewrite-v1.json`; `test_proxy.py`, `test_policy.py` dan `test_upstream_retry.py` tidak berubah.
 - [x] Uji IPv4/IPv6, deny precedence dan spoofed forwarding chain; hanya trusted peers boleh memengaruhi client IP. **Bukti E1a:** unit `crates/gateway-config/src/cidr.rs`, `crates/gateway-runtime/src/client_ip.rs`; E2E `tests/integration/test_client_ip.py`, `tests/integration/test_ip_access.py`, kasus reload di `tests/integration/test_reload.py`.
 
 ### E2 — API credential lifecycle dan identity integrations
```

Patch for `docs/OPERATIONS.md` (apply with `git apply`):

````diff
diff --git a/docs/OPERATIONS.md b/docs/OPERATIONS.md
--- a/docs/OPERATIONS.md
+++ b/docs/OPERATIONS.md
@@ -92,6 +92,8 @@ Schema 1 may gain optional fields (such as `path_truncated` and `retried`) witho
 | `jwt_policy` | Id of the JWT policy that validated the token (see the [status table](../README.md#status)); never the subject. |
 | `policy` | Outcome of the route's policies: `allowed`, `auth_rejected`, `rate_limited`, `unavailable` or `ip_denied`; null without policies, and null for an answered CORS preflight. |
 | `cors` | Present only on a route with a `cors` policy when the request sent `Origin`: `preflight` (answered 204), `preflight_denied` (403), `allowed` (actual request, CORS headers sent) or `origin_not_allowed` (actual request, no CORS headers). |
+| `original_path`, `effective_path` | Present, both, only on a route with a `url_rewrite` filter: the raw path as the client sent it and the path sent upstream, without the query. `path` stays the original path. A cut at 512 bytes is marked by `original_path_truncated` or `effective_path_truncated` (`true`). |
+| `effective_host` | Present only when `url_rewrite.hostname` is set: the host sent upstream. |
 | `plugin` | Outcome of the route's plugins: `applied`, `failed` or `overloaded`; null without plugins. |
 | `deadline_exceeded` | True when the total deadline ended the request. |
 | `path_truncated` | Present, and true, only when `path` was cut. |
@@ -243,6 +245,39 @@ Without `client_ip` on a listener, the client is the TCP peer, and any `X-Forwar
 - **Actual requests:** on every response of the route, upstream or gateway error (401, 403, 413, 429, 5xx), upstream `Access-Control-*` headers are removed, the configured ones are set when the request's single `Origin` is allowed, and `Origin` is added to `Vary`. Responses sent before a route is chosen (503 `overloaded`, 431, 400, 404 `no_route`) have no CORS headers.
 - CORS is not access control and does not protect against CSRF: a request from a disallowed origin still reaches the upstream, without CORS headers, and the browser hides the response. Use JWT or `ip_access` to refuse requests.
 
+## Route filters and version routing
+
+A route may carry up to four `filters`, one of each `type`. They change the request sent upstream and the response sent back; they never change which route or backend was chosen, which policies run, or the request the client sent.
+
+```json
+"filters": [
+  { "type": "url_rewrite", "hostname": "orders.internal", "path": { "type": "replace_prefix_match", "value": "/orders" } },
+  { "type": "request_header_modifier", "set": [{ "name": "x-api-version", "value": "1" }], "remove": ["x-debug"] },
+  { "type": "response_header_modifier", "set": [{ "name": "cache-control", "value": "private" }], "remove": ["server"] },
+  { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] }
+]
+```
+
+- **`url_rewrite`** needs `hostname`, `path` or both. `hostname` (the route-hostname rules, no port) becomes the `Host` header of an HTTP/1.1 upstream and the `:authority` of an HTTP/2 upstream; it never changes backend selection, TLS server name or the verified name. `path.type` is `replace_full_path` (the effective path is `value`) or `replace_prefix_match` (the matched prefix is replaced by `value`; allowed only when every match of the route is `PathPrefix`). `value` is 1 to 1024 characters, starts with `/`, is visible ASCII without `?`, `#`, `\`, `<`, `>` or a backtick, uses `%` only before two hex digits and has no dot segment. The query is not changed by `url_rewrite`.
+- **Prefix rewrite:** with the matching prefix `/v1` and `value` `/orders`, `/v1/items/7` becomes `/orders/items/7`, `/v1` becomes `/orders`; a root prefix `/` with `value` `/api` turns `/orders` into `/api/orders` and `/` into `/api`; `value` `/` with the prefix `/v1` turns `/v1/items` into `/items` and `/v1` into `/`. A trailing `/` of the prefix and of `value` is ignored. The path is never percent-decoded, before or after the rewrite: `/v1/a%2Fb` becomes `/orders/a%2Fb`. The same table runs in the Rust tests and in the console preview (`contracts/config/test-vectors/url-rewrite-v1.json`).
+- **Header modifiers** (`set`, `add`, `remove`; 1 to 16 operations per modifier): `remove` deletes every line of the name, `set` deletes every line and adds one, `add` appends one line. A name may appear in only one operation of a modifier, so the order of the operations never matters. Names are lowercase HTTP header names of at most 128 bytes; values are at most 4096 bytes of visible ASCII, space and tab, without leading or trailing whitespace. Names and values of one modifier total at most 16 KiB.
+- **Request header modifier** runs on the upstream request after the gateway's forwarding-header cleanup and before Lua plugins' mutations, so a plugin can still set a header the filter removed. It cannot name `host` (use `url_rewrite.hostname`), the framing and hop-by-hop headers (`content-length`, `transfer-encoding`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `upgrade`, `expect`), `forwarded`, `x-real-ip`, `x-request-id`, any `x-forwarded-*`, or the credentials `authorization`, `proxy-authorization` and `cookie`: JWT reads `authorization` after filters, so a filter that removed or set it would break or satisfy the route's own check. Upstream credential injection is not a filter.
+- **Response header modifier** runs on the final upstream response head (status 101 or 200 and above) and never on interim 1xx heads, on responses the gateway generates (401, 413, 429, 502, and so on) or on trailers. It cannot name the framing and hop-by-hop headers, `x-request-id` or any `access-control-*` header (owned by `cors`); `vary`, `set-cookie`, `cache-control` and `server` can be changed. The body is not touched or buffered: server-sent events, chunked and gRPC streams are unchanged. When the route also has a `cors` policy, the response modifier runs first and CORS merges `Origin` into whatever `Vary` it left.
+- **Query modifier**: the raw query is split on `&`; names are compared as sent and case-sensitive, in their encoded form (`a%62` is not `ab`). `remove` drops every pair of the name; `set` replaces the first pair and drops the others, or appends `name=value`; `add` appends. An empty pair (`&&`) is kept as received. When no pair remains the `?` is dropped. Names are 1 to 128 and values 0 to 1024 visible ASCII characters, written percent-encoded as they should reach the upstream; a name cannot contain `& = # " < >` and a value cannot contain `& # " < >`.
+- **Order.** The route is matched on the request as received. The filters are computed after the route's body-size check and before JWT and rate limits, and applied when the upstream request is built. There is no second routing after a rewrite: the policies that run are exactly those of the route that matched, and `jwt` sees the original `authorization`. Retries rebuild the same upstream request, so the logged and metered request is always the original one.
+- **Lua plugins** see the effective path (after `url_rewrite`, without the query) and the request headers after the request header modifier; credential headers stay hidden and the forwarding headers are shown as the client sent them. A route without `filters` shows plugins exactly what it showed before.
+- `route_filters` is a node capability (see [Managed mode (C2)](#managed-mode-c2)). `filters` are hot: a reload applies them to new requests. `gatewayd explain` prints a `rewrite` block (`original_target`, `effective_target`, `effective_host`, `request_headers`, `response_headers`) for a route with filters; a CORS preflight is answered by the gateway and has none.
+- The access log of such a request has `original_path`, `effective_path` and, with a hostname, `effective_host` (see [Access log](#access-log)). E1b adds no metric: use `requests_total{route}`.
+
+### Version routing
+
+Version routing is ordinary route matching plus a rewrite. The order is `Exact` before `PathPrefix`, then the longer path, then more header and query predicates, then configuration order. `examples/standalone/gateway-versioning.json` has both patterns:
+
+- **Version in the path** (`orders-v1` on `/v1/orders`, `orders-v2` on `/v2/orders`): each route has its own backend and policies and a `replace_prefix_match` to `/orders`, so the upstreams expose unversioned paths. `GET /v2/orders/7?x=1` reaches `orders-v2` as `GET /orders/7?x=1`.
+- **Version in a header with a path default** (`orders-v2-header` on `/orders` with `api-version: 2`, `orders-default` on `/orders`): the header route wins on equal path length because it has one more predicate, and it removes `api-version` before forwarding. A request with no header, or with a version no route asks for (`api-version: 3`), takes the default route. When a request repeats the header, a route matches if any value is equal (and the modifier removes every line).
+
+Authorization follows the route that matched, and a request for `/v1%2Forders/7` matches none of them (404 `no_route`): paths are never decoded.
+
 ## Reload and admin socket
 
 `serve` applies a new configuration without restarting and without dropping connections.
@@ -374,6 +409,7 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
 - JWKS keys: only RSA public keys with a `kid` are used, with an odd public exponent of at least 65537, an odd modulus of 2048 to 8192 bits, `use` absent or `sig`, `alg` absent or `RS256`, and `key_ops` (if present) containing `verify`. A key carrying any private member (`d`, `p`, `q`, `dp`, `dq`, `qi`, `oth`) is ignored, as are other key types and a `kid` listed twice with different keys. A document needs at most 64 keys and at least one usable key, or the fetch counts as failed.
 - JWKS freshness: the first fetch happens at startup; the next one is due at `min(refresh_seconds, 3/4 of max_stale_seconds)` (whole seconds, at least 1 s) after the last success, so it is under way before the keys go stale. A failed fetch is retried after `min(refresh_seconds, 5 s)` and the last good keys stay usable until `max_stale_seconds` after they were fetched, then the route fails closed with 503. A token with an unknown `kid` is refused at once (401) and triggers at most one early refetch per 10 s; the request never waits for it. Revocation is limited to this: a key removed from the JWKS stays trusted until the next successful fetch.
 - Rate limits are per node, not a cluster quota: N gateway nodes allow up to N times the configured rate. Each policy has its own buckets, and `jwt_subject` buckets are per policy and subject, so equal `sub` values from different issuers never share a bucket. The JWT policy runs before rate limits, so refused tokens never spend a bucket, and a `jwt_subject` limit needs a JWT policy on the same route (`MISSING_DEPENDENCY`). When a route lists several rate limits they are checked in the order listed and each spends its token before the next is checked, so a request refused by a later limit has still spent the tokens of the earlier ones (fail closed). About 100 000 keys are tracked per policy: the bound is per shard (16 shards of 6 250 keys, by key hash), so a new key can be answered 429 while its shard is full even though the policy tracks fewer than 100 000 keys in total. `client_ip` keys are the full resolved client address (see [Client IP](#client-ip)) (an IPv6 address is not grouped by /64, so one client can use many keys). When a shard is full, only buckets that have refilled completely are evicted, and a new key that finds no room is answered 429 with a `Retry-After` for the earliest time room can appear, rather than let through.
+- Route `filters` (E1b): a rewrite is computed on the raw path and never decodes it, and nothing is routed again afterwards, so a rewrite into another route's prefix still runs the matched route's policies. The response header modifier sees only the final upstream head; a gateway error, an interim 1xx head and trailers keep their headers. A filter cannot set a credential, framing or forwarding header, so upstream credential injection is not available (planned with E2). Console and gateway enforce one list of protected names.
 - Path hygiene models one level of percent-decoding: `%2e` forms and `;`/`%3b` parameter forms of dot segments are rejected with 400, but double-encoded forms such as `%252e` and backslashes are forwarded raw.
 - Lua plugins are trusted administrator code (ADR-003). Each call runs in a fresh environment without `pcall`/`xpcall`, coroutines, `io`, `os`, `package`, `debug`, `require`, `load`, `print`, `collectgarbage`, `getmetatable`/`setmetatable` (string methods still work), `string.dump`, `string.pack`, `string.packsize` or `string.unpack`. It runs under the bundle manifest's `limits` (at most 10 ms, 100 000 VM instructions and 8 MiB). The instruction count and the deadline are checked every 100 instructions.
 - Lua library calls are bounded before they run, and check the deadline themselves:
@@ -384,7 +420,7 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
   - A refused call ends the invocation as a budget failure, 500 `plugin_failed`.
 - Two residual overshoots remain, both in code only the trusted plugin can write. A single VM instruction cannot be interrupted: comparing multi-MiB strings that are mostly NUL bytes (which only the plugin's own code can build) keeps a worker busy for 0.6 to 1.75 s per call on a fast machine (Apple M4, release build), longer on a slower one. And the iterator returned by `string.gmatch` is not checked per call, so passing it as a `gsub` replacement runs without a deadline check for at most one `gsub` (about 3 ms measured in a release build). The base and `math` functions, which can also be used as `gsub` replacements or `table.sort` comparators, check the deadline on every call.
 - The client is still answered within `queue_timeout_ms` + the invocation's `max_execution_ms` (at most 10 ms) + 100 ms: 500 if the call started, 503 if it was still queued. Requests waiting for a plugin hold an in-flight slot, so keep `max_in_flight` well above `threads + queue_capacity`, or a saturated executor can starve routes without plugins. When a Lua executor is dropped (on the janitor thread, when the last generation holding it is dropped, since generations can share one) or a new one is discarded by a reload that did not publish it, the gateway waits at most `queue_timeout_ms` + the longest `max_execution_ms` + 1 s for its threads, then detaches any that are still busy and logs `lua_worker_detached` (`warn`, with the thread name) through the access-log queue, so a stderr nobody reads cannot block that thread. Executors still held when the process exits are not joined.
-- Plugins see the method, the path without its query, the route and request ids, and every request header except `authorization`, `proxy-authorization` and `cookie`; headers whose value is not visible ASCII are not shown. They can only set, append or remove non-protected request headers (not `host`, framing or hop-by-hop headers, credentials, `forwarded`, `x-forwarded-*`, `x-real-ip` or `x-request-id`), with visible-ASCII values. A route's plugins run in `plugin_ids` order after routing and the route's policies, so a request refused by a policy (401, 429 or 503) never runs a plugin, and each plugin sees the original request. A failing plugin answers 500 `plugin_failed` and the upstream is not called; a full executor queue, or a call that waited longer than `queue_timeout_ms`, answers 503 `plugin_overloaded`.
+- Plugins see the method, the path without its query (the effective path after a route's `url_rewrite`, see [Route filters and version routing](#route-filters-and-version-routing)), the route and request ids, and every request header (as changed by the route's request header modifier) except `authorization`, `proxy-authorization` and `cookie`; headers whose value is not visible ASCII are not shown. They can only set, append or remove non-protected request headers (not `host`, framing or hop-by-hop headers, credentials, `forwarded`, `x-forwarded-*`, `x-real-ip` or `x-request-id`), with visible-ASCII values. A route's plugins run in `plugin_ids` order after routing and the route's policies, so a request refused by a policy (401, 429 or 503) never runs a plugin, and each plugin sees the original request. A failing plugin answers 500 `plugin_failed` and the upstream is not called; a full executor queue, or a call that waited longer than `queue_timeout_ms`, answers 503 `plugin_overloaded`.
 - Each executor thread keeps one Lua state per loaded bundle, so Lua memory is bounded by `threads × bundles × max_memory_bytes`.
 - Upstream health is per node. N gateway nodes send N times the probe load, and may briefly disagree about an endpoint. Probes of an endpoint behind a load balancer test the balancer, not an instance.
 - A new or reset endpoint starts healthy (optimistic start), so a dead one gets traffic until detection trips: with active probes only, for about `unhealthy_threshold × (1.1 × interval_ms + timeout_ms)`, longer while probe slots are saturated (`skipped`); with passive detection, for `consecutive_failures` failed requests.
````

Patch for `docs/releases/v0.2.0.md` (apply with `git apply`):

```diff
diff --git a/docs/releases/v0.2.0.md b/docs/releases/v0.2.0.md
--- a/docs/releases/v0.2.0.md
+++ b/docs/releases/v0.2.0.md
@@ -16,3 +16,14 @@ Draft notes, completed when v0.2.0 is tagged.
 - Web console: IP access and CORS policy editors and a Listeners page with a client-IP editor.
 
 See [Client IP, IP access and CORS](../OPERATIONS.md#client-ip-ip-access-and-cors).
+
+## E1b: route filters and version routing
+
+- Route `filters` (at most four, one of each type): `url_rewrite` (upstream path by prefix or full path, upstream host), `request_header_modifier`, `response_header_modifier` and `request_query_modifier`, with at most 16 operations per modifier. Credential, framing and forwarding headers cannot be named, and nothing is routed again after a rewrite, so the matched route's policies always run.
+- Access log: `original_path`, `effective_path` (and their `_truncated` marks) on routes with `url_rewrite`, and `effective_host` when it sets a hostname. Existing fields keep their meaning.
+- `/v1/status` capability `route_filters` (17 names in all); the control plane sends a document with `filters` only to nodes that have it. `gatewayd explain` reports a `rewrite` block.
+- Lua plugins on a route with filters see the effective path and the request headers after the request header modifier. Routes without `filters` are unchanged.
+- Web console: step 5 "Filters" in the route editor with a live rewrite preview, a Filters fact in the route inspector, and the rewrite block in Explain. Explain's CORS preflight row now reads "Allowed by the CORS policy: 204".
+- `examples/standalone/gateway-versioning.json`: version in the path and version in a header.
+
+See [Route filters and version routing](../OPERATIONS.md#route-filters-and-version-routing).
```

Patch for `examples/standalone/README.md` (apply with `git apply`):

```diff
diff --git a/examples/standalone/README.md b/examples/standalone/README.md
--- a/examples/standalone/README.md
+++ b/examples/standalone/README.md
@@ -62,3 +62,11 @@ Endpoint yang tidak menjawab `/healthz` dengan status 200–399 dianggap tidak s
 - rate limit `ip-limit` memakai IP client hasil resolusi.
 
 Coba `gatewayd explain --config examples/standalone/gateway-edge.json --host api.localhost --method OPTIONS --path /api/orders --header "Origin: https://app.example.com" --header "Access-Control-Request-Method: DELETE" --output json`: hasilnya memuat `cors_preflight` dengan `status` 204. Lihat bagian "Client IP, IP access and CORS" di [OPERATIONS](../../docs/OPERATIONS.md).
+
+## gateway-versioning.json — filter route dan routing versi (E1b)
+
+`gateway-versioning.json` memakai host `api.example.com` dan policy JWT `orders-jwt`:
+- `orders-v1` dan `orders-v2` memilih versi dari path (`/v1/orders`, `/v2/orders`); masing-masing punya backend dan policy sendiri, dan `url_rewrite` (`replace_prefix_match`) mengubah path ke `/orders`, sehingga upstream tidak melihat versi;
+- `orders-v2-header` memilih `/orders` dengan header `api-version: 2` (satu predikat lebih banyak, jadi menang atas rute default pada path yang sama) dan menghapus header itu sebelum diteruskan (`request_header_modifier`); `orders-default` menerima `/orders` tanpa header atau dengan versi yang tidak dikenal.
+
+Rewrite tidak pernah memicu pencocokan rute kedua: policy yang berjalan selalu milik rute yang cocok. Coba `gatewayd explain --config examples/standalone/gateway-versioning.json --host api.example.com --method GET --path '/v2/orders/7?x=1' --output json`: blok `rewrite` memuat `original_target` `/v2/orders/7?x=1` dan `effective_target` `/orders/7?x=1`. Lihat bagian "Route filters and version routing" di [OPERATIONS](../../docs/OPERATIONS.md).
```

- [ ] **Step 2: Run every check on the finished branch**

Rust, with the release binary the E2E and the local suites use:

```bash
cargo fmt --all -- --check && cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
```

Expected:

```text
(fmt: no output)
Finished `dev` profile [unoptimized + debuginfo] target(s)
```

```bash
cargo test --locked -j 4 --workspace 2>&1 | grep -E "^test result|FAILED|^error" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
all green
```

```bash
cargo build --release --locked -j 4 -p gatewayd
```

Expected:

```text
Finished `release` profile [optimized] target(s)
```

Gateway end to end (the three files named in spec §14 must be unchanged):

```bash
$PY -m pytest -q -p no:cacheprovider tests/integration
```

Expected:

```text
228 passed
```

```bash
git diff --stat 2b80e4f -- tests/integration/test_upstream_retry.py tests/integration/test_proxy.py tests/integration/test_policy.py
```

Expected:

```text
(no output)
```

Console and Python suites:

```bash
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm vitest run)
```

Expected:

```text
$ node scripts/gen-types.mjs --check
$ tsc -p tsconfig.json
$ eslint .
Contract types are up to date.
Test Files  56 passed (56)
Tests  744 passed (744)
```

```bash
(cd apps/web-console && pnpm build)
```

Expected:

```text
✓ built
```

```bash
(cd python/local-console && PYTHONPATH=src ZAAF_GATEWAYD="$PWD/../../target/release/gatewayd" $LPY -m pytest -q -p no:cacheprovider)
```

Expected:

```text
723 passed
```

```bash
(cd python/control-plane && PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH PYTHONPATH=src $PY -m pytest -q -p no:cacheprovider)
```

Expected:

```text
706 passed
```

```bash
(cd apps/web-console && pnpm exec playwright test --project=desktop-1440 -g E1b)
```

Expected:

```text
1 passed
```

```bash
./target/release/gatewayd check --config examples/standalone/gateway-versioning.json
```

Expected:

```text
configuration `standalone-versioning` is valid (static check): 1 listener(s), 4 route(s), 2 backend(s), 1 policy(ies), 0 plugin(s)
```

`pnpm test:e2e` (every width) and `pnpm test:e2e:local` also run in CI; the commands above run the E1b scenarios on one width.

Two existing tests are timing-sensitive and can fail once on a loaded machine: `tests/integration/test_upstream_health.py::test_a_fully_ejected_backend_with_hanging_probes_does_not_starve_a_healthy_route` (a p99 latency bound) and `apps/web-console/src/local/RuntimeUi.test.tsx` "greys a stale badge and says the status is unavailable when polling fails" (fake timers). Run the file alone before calling either a failure; both passed alone on the planning machine and the full runs recorded above passed.

- [ ] **Step 3: Commit**

```bash
git add README.md \
  docs/ACCEPTANCE_MATRIX.md \
  docs/IMPLEMENTATION_PLAN.md \
  docs/OPERATIONS.md \
  docs/releases/v0.2.0.md \
  examples/standalone/README.md
git commit -m "docs: route filters and version routing, plan boxes and FR-29 evidence (E1b)"
```


## Self-review against the spec

**Spec coverage** (E1b sections → task):

- **§5.1 Shape and bounds.** Task 1: model and hand-written dispatcher (`tests/parse.rs`: unknown `type`, unknown key, nested pointers), skipped when empty (`tests/parse.rs`, serialisation), schema `$defs` and `filters` on the route, `check_filters` (4 filters, 1–16 operations, name and value lengths, query rules), `compile_filters` (the 16 KiB caps).
- **§5.2 Validation table.** Task 1: every row has a `tests/parse.rs` or `tests/compile.rs` case at its pointer and message (`must contain at most 16 operations`, `must be a lowercase HTTP header name`, `is managed by the gateway and cannot be modified`, `must set at least one operation`, `must set hostname, path or both`, `each filter type may appear once per route`, `a name may appear in only one operation of a modifier`, the header value message, the path message of decision 2, the hostname messages, the `replace_prefix_match` message, `header changes are too large in total`).
- **§5.3 Path rewrite semantics.** Task 2: `effective`, `select_route_match`, `tests/effective.rs` (every row of the spec table plus a "no dot segment in the effective path" test over the vectors), `url-rewrite-v1.json`; Task 4 E2E `test_prefix_and_full_path_rewrite`, `test_encoded_path_bytes_are_kept_and_never_decoded`; Task 8 runs the same vectors in TypeScript.
- **§5.4 Protected headers.** Task 1 (`protected.rs`, `tests/protected.rs`: the schema names exactly the two lists), Task 4 (`test_protected_and_framing_headers_reach_upstream_unchanged`), Task 8 (console checks read the schema list).
- **§5.5 Header and query semantics.** Task 2 (`apply_to_headers`, `apply_to_query` tests), Task 4 (`test_request_header_modifier`, `test_query_modifier`, `test_duplicate_query_and_header_values_are_deterministic`), Task 5 (response side, streaming).
- **§5.6 Application.** Task 4: computed once at step 8, applied in `upstream_request_filter`, the downstream request untouched (the log shows the original path), the retry rebuilds the same request.
- **§6 Version routing.** Task 1 ships `examples/standalone/gateway-versioning.json`; Task 4 `test_version_routing.py` covers every row of the §6 table (`test_version_in_the_path_is_rewritten_to_the_unversioned_upstream_path`, `test_version_in_a_header_wins_over_the_path_default`, `test_no_version_and_unknown_versions_use_the_default_route`, `test_repeated_selector_lines_match_when_any_value_is_equal_and_all_are_removed`, `test_an_encoded_slash_never_becomes_a_path_separator`, `test_the_rewritten_path_is_not_routed_again`) and `test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth`.
- **§7 Request order.** Task 4 (steps 8, 10, 11) and Task 5 (step 12); the Lua input is `test_plugins_see_the_effective_path_and_the_modified_headers`; routes without filters give plugins the old input (`test_routes_without_filters_are_unchanged`).
- **§8.1 Hot reload.** Task 11 (`test_route_filters_need_no_restart`) and the `restart.rs` module is untouched. **§8.2 Compatibility.** The three files named in §14 are unchanged (Task 12 Step 2); the schema version is unchanged. **§8.3 Capabilities.** Tasks 6 and 7 and the "C2 and capability names" section.
- **§9.2 Access log.** Task 3 (fields, truncation marks, absence rules), Task 4 (values, E2E), Task 12 (OPERATIONS rows). **§9.1:** E1b adds no metric.
- **§10.2 Console.** Task 1 (contract, titles, `describe()` messages), Task 8 (model, preview, checks), Task 9 (step 5, inspector), Task 10 (explain, Playwright). **§10.3 Local console.** Task 11.
- **§11 Testing.** §11.1 FR-29 rows: Tasks 2, 4, 5, 8, 9 (test names as in the rows, with decision 13 for the header modifiers). §11.2 unit: Tasks 1–5. §11.3: Tasks 4–5 (`test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` unchanged). §11.4: Task 6. §11.5: Tasks 8–10. §11.6: Tasks 7 and 11.
- **§12 Delivery.** The file map and the 12 tasks; docs, plan boxes 1 and 3 and the FR-29 row: Task 12.
- **§14 Definition of done.** Task 12 Step 2 runs every check; README and OPERATIONS state what is enforced and add no `NOT_ENFORCED` claim.

**Deferred E1a Minors.** Folded: T6 M2 (Task 5), T7 M1 and T9 #7 (Task 10). Left (accepted in the E1a reviews and not E1b's): T6 M1 (non-UTF-8 `Origin` and `Access-Control-Request-Method` counting), the denied-preflight keep-alive wording, the `select_preflight` clone and the other accepted notes of the E1a final review.

**Placeholder scan.** No step says "TBD", "add appropriate error handling", "similar to Task N" or "write tests for the above". Every code step shows its code (a new file whole, a changed file as a `git apply` diff); a file whose tests live in its own `#[cfg(test)]` module is first created or patched with the tests only, then completed in Step 3. Every run step gives the command and the output it printed when the plan was replayed.

**Type consistency.** Checked across tasks:
- `CompiledFilters { rewrite, request_headers, response_headers, query }` and `Operations { set, add, remove }` (Task 1) as read by `effective`, `apply_to_*` (Task 2), `rewrite.rs` (Tasks 4, 5) and `explain.rs` (Task 6).
- `Effective { path, query, host }` and `target()` (Task 2) as used by `compute` (Task 4), `RewriteObservation` (Task 3) and explain (Task 6).
- `select_route_match` returning the index into `route.matches` (Task 2), used by the runtime (Task 4) and `explain` (Task 6) to pick the selecting `PathRule`.
- `PROTECTED_RESPONSE_HEADERS` (Task 1) equals the schema's `responseHeaderName.not.enum` (checked by `tests/protected.rs`) and the console's `PROTECTED_RESPONSE_HEADERS` (Task 8).
- Explain `rewrite.{original_target, effective_target, effective_host, request_headers, response_headers}` (Task 6) equals `ExplainMatch.rewrite` (Task 10) and the local-console pass-through test (Task 11).
- Capability name `route_filters` (Task 6) in Task 7's rule, `fake_node.py` and Task 11's apply test.
- Generated TS names `RouteFilter`, `RequestHeaderModifier`, … (Task 1) in Tasks 8–9.
