# ZAAF Gracia — Core gateway V4 (JWT + local rate limit) and V5 (Lua header plugins)

Date: 2026-12-13. Status: design approved by the owner.
Builds on: V3 on `main` (2a10169). Sources: `docs/IMPLEMENTATION_PLAN.md` V4/V5, `docs/TECHNICAL_DESIGN.md` §6 and §18, ADR-002/003/006/010, `contracts/config/native-v1alpha1.schema.json`, `contracts/config/lua-plugin-v1.schema.json`.
Scope: two sub-projects built in parallel, each with its own plan, worktree and PR. V6–V8, U3 and E/R tranches are out of scope.

## 1. Decisions

| Decision | Choice |
|---|---|
| Order | V4 and V5 in parallel; U2 finishing continues alongside. |
| Request pipeline | route → JWT → local rate limit → Lua `before_upstream` → upstream. Any rejection stops before an upstream is selected. |
| Contract | No schema change. `policies` (`jwt`, `local_rate_limit`), `plugins`, `plugin_root`, `lua_executor`, `route.policy_ids`, `route.plugin_ids` already exist. |
| Crypto/TLS | One TLS backend (OpenSSL, ADR-002). JWKS fetched over HTTPS with full verification through the OpenSSL stack; RS256 verification by a maintained library or OpenSSL primitives — no hand-written crypto. |
| Lua | Lua 5.4 via `mlua` 0.12.3 (`lua54`, `vendored`), header-only, trusted-administrator plugins (ADR-003). |

## 2. Shared integration contract

- `crates/gateway-runtime/src/proxy.rs` `request_filter` gains two ordered steps after routing: `policy` (V4) then `plugins` (V5). Each sub-project adds only its own step and keeps the other's position. The second PR to merge resolves the overlap.
- `capability.rs`: V4 stops refusing routes that bind policies; V5 stops refusing routes that bind plugins. Unknown policy/plugin ids still fail compile.
- Each sub-project adds its own `README.md` status row and limits; the README is resolved at merge.
- `gatewayd explain` keeps reporting `policy_ids`/`plugin_ids` without evaluating them (static).

## 3. V4 — `crates/gateway-policy`

### 3.1 JWT (RS256)

- Token from `Authorization: Bearer <token>` only. Missing/malformed → 401 `unauthorized` with `WWW-Authenticate: Bearer`.
- Accept only `alg: RS256` (rejects `none`, HS*, ES*, key confusion). `typ`, when present, must be `JWT` or `at+jwt`. `kid` is required and must exist in the JWKS (RSA keys, `use` absent or `sig`).
- Validate `iss` == policy `issuer`, `aud` contains policy `audience`, `exp` required, `nbf`/`iat` honoured, all with `clock_skew_seconds`. Issuer and key source come only from config, never from the token. Invalid signature/claims → 401; valid token that fails an authorization rule (none defined in V4) would be 403 — V4 has no such rule, so 403 is not produced yet.
- Header size and token length are bounded; no token or claim value is logged.
- The validated identity (subject, issuer, policy id) is attached to the request context for later steps.

### 3.2 JWKS

- Fetched from `jwks_url` (HTTPS only, schema-enforced) with certificate and hostname verification, bounded response size and timeout. Prefetched at `serve` startup in the background; requests before the first successful fetch get 503 `jwks_unavailable` (fail closed).
- Refresh every `refresh_seconds`; concurrent refreshes are coalesced (singleflight). On refresh failure the last good set is used until `max_stale_seconds` after its fetch, then requests fail closed with 503 `jwks_unavailable`. An unknown `kid` triggers at most one rate-limited early refresh.
- Revocation limit is documented: a revoked key stays trusted until the next successful refresh.

### 3.3 Local rate limit

- Token bucket per policy and key: capacity `burst`, refill `rate_per_second`, initial full, cost 1 per request, monotonic clock, atomic under concurrency.
- Key `client_ip` (peer IP) or `jwt_subject` (only after the route's JWT validated; a route binding `jwt_subject` without a JWT policy before it is a compile error).
- Empty bucket → 429 `rate_limited` with `Retry-After` (whole seconds, ≥1). Keyed state is bounded per policy with eviction of idle full buckets; never evicts a non-full bucket.
- Per node only; README states it is not a cluster quota (ADR-006).

### 3.4 Testing

Unit tests (`cargo test -p gateway-policy`): JWKS fixture (valid, wrong iss/aud, expired, nbf, unknown kid, alg none/HS256 key confusion, forged signature, wrong typ), freshness/stale with an injected clock, singleflight, token bucket burst/refill/bound B + r×t, concurrency. E2E `tests/integration/test_policy.py` with a local HTTPS JWKS server (test CA from `pki.py`): 401/429 paths, JWKS outage within and beyond `max_stale_seconds`, rate limit by client IP and by subject.

## 4. V5 — `crates/gateway-lua`

### 4.1 Bundles

- A bundle is `plugin_root/<bundle>/` with a manifest validated against `contracts/config/lua-plugin-v1.schema.json` and the script it names. `plugin_root` relative paths resolve against the config file's directory. Paths are canonicalised; symlinks or paths escaping the root are refused.
- Bundles load and compile at `serve` startup; errors → `PLUGIN_INVALID` (exit 1) or `PLUGIN_UNAVAILABLE` (exit 3) with pointers into `spec.plugins`. `check` validates shape only.
- The repo ships `plugins/lua/add-header/` matching `examples/standalone/gateway-lua.json`.

### 4.2 Executor

- Dedicated pool: `lua_executor.threads`, `queue_capacity`, `queue_timeout_ms` from config; fixed V5 defaults per invocation: 10 ms execution deadline, 100 000 VM instructions, 8 MiB Lua memory per state. One Lua state per thread per bundle; a fresh environment per invocation (no cross-request globals); only safe libraries (`string`, `table`, `math`, `utf8`); no `io`, `os`, `debug`, `package`, `require`, `load` of bytecode.
- The proxy awaits the result asynchronously; Pingora worker threads never run Lua.
- Queue full or queue timeout → 503 `plugin_overloaded`; script error, budget exceeded or invalid output → 500 `plugin_failed`. Routes without plugins are unaffected when the pool is saturated.

### 4.3 SDK v1 (header-only)

- Hook `before_upstream(input, config)`. Input: method, path (no query), route id, request id, and allow-listed request headers (never `authorization`, `cookie`, `proxy-authorization`), plus the plugin's `config` object.
- Output: `request_header_mutations` (set/append/remove). Rejected: protected headers (hop-by-hop, `host`, `content-length`, `transfer-encoding`, `authorization`, `cookie`, `x-forwarded-*`, `forwarded`), invalid names, CR/LF/NUL in values, oversize values or too many mutations.
- No network, filesystem or host calls.

### 4.4 Testing

Unit tests (`cargo test -p gateway-lua`): infinite loop, deep recursion, memory pressure, forbidden libraries, cross-invocation globals, queue saturation, protected/CRLF mutations, manifest and path escape. E2E `tests/integration/test_lua.py`: add-header reaches upstream, budget/overload status codes, saturated pool does not affect non-plugin routes.

## 5. Out of scope and risks

- Out of scope: other JWT algorithms, introspection, authorization rules/claims mapping (later), distributed quota (E8), response-header/body plugins (M2), hot reload (V6).
- Risk: `mlua` instruction hooks do not bound native library calls; mitigated by the safe-library allow-list and input size limits.
- Risk: merge overlap in `proxy.rs` between V4 and V5; mitigated by §2.

## 6. Definition of done

Per sub-project: unit and E2E tests pass locally and on Linux amd64/arm64 CI; README states exactly what is enforced and its limits; final whole-branch review clean.
