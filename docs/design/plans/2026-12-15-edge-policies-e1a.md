# E1a: client IP, IP access and CORS — Implementation Plan

**Goal:** A listener may trust named proxies to report the client address (`client_ip`), a route may admit or refuse clients by address (`ip_access`, 403 `ip_denied`), and a route may answer CORS preflights locally and put CORS headers on every response it sends (`cors`), with console editors, metrics, access-log fields and tests. This is E1a of spec `docs/design/specs/2026-12-15-edge-policies-e1-design.md` §12; E1b (route `filters`, version routing) is a separate plan.

**Architecture:**
- **Config.** `gateway-config` gains the listener `client_ip` model, the `ip_access` and `cors` policy kinds, a pure `cidr.rs` (parse, merge, `contains`), a pure `cors.rs` (origin grammar, compiled policy, preflight decision, preflight route selection shared by the runtime and `gatewayd explain`) and `protected.rs` (the protected request-header list, moved from `gateway-lua` for E1b). `compile_config` resolves defaults and attaches `ip_access` and `cors` to each `CompiledRoute`.
- **Policy state.** `gateway-policy` gets a stateless `PolicyState::Native` for the two new kinds: `evaluate` skips them and a reload never reports a reset for them.
- **Runtime.** `gateway-runtime` gets `client_ip.rs` (pure resolution from the peer and the configured header) and `cors.rs` (response headers and `Vary`). `proxy.rs` runs the spec §7 order: client IP → admission → route match (a preflight is routed with its `Access-Control-Request-Method`) → CORS decision → `ip_access` → preflight answer → limits → JWT and rate limit (keyed by the resolved client) → plugins → upstream; CORS headers go on every final response, gateway errors included. The upstream gets one `x-forwarded-for` with the resolved chain.
- **Observability.** `gateway-telemetry` gains `peer_ip`, `client_ip_fallback`, `cors` and `policy: "ip_denied"` in the access log (schema stays 1) and three metric families on the shared series budget.
- **Surfaces.** `gatewayd` lists three new capabilities and `explain` reports a preflight decision; the web console gets the two policy editors and a Listeners page with a client-IP editor; the local console needs no logic change.

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1 (OpenSSL), `http` header maps, serde. Python 3 pytest E2E with `httpx` (venv `/tmp/scratch/venv-e2e`). Web console: React 19, Vite, Vitest, Playwright, Ajv 8.20, `json-schema-to-typescript` through `pnpm gen:types`. Local console: FastAPI `zaaf-console` with pytest.

**Base:** `main` at `0159220`, branch `feat/edge-e1a` (worktree `.worktrees/feat-edge-e1a`), which also carries the spec commit `8e36ca0` and the §8.4 resolution commit `07332c1`. Spec: `docs/design/specs/2026-12-15-edge-policies-e1-design.md`.

## Global Constraints

- **Toolchain:** Rust `1.99.1`, `pingora = "=0.9.1"` (OpenSSL), `Cargo.lock` committed, every command uses `--locked`. No new package enters `Cargo.lock`. The only lock change is `gateway-config` in `gateway-lua`'s dependency list (Task 2).
- **macOS build environment** (every `cargo` command): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake`.
- **Scope:** E1a = listener `client_ip`, policy kinds `ip_access` and `cors`, their console editors and tests. Route `filters`, version routing, body transforms (E12), PROXY protocol (R1), redirects (FR-71) and WAF (E12) are out.
- **Contract:** `gateway.example.org/v1alpha1` unchanged; every addition is optional. `$defs/listener` gains the optional `client_ip` object (`additionalProperties: false`). `$defs/policy` gains a third `oneOf` branch for `ip_access` (with an `anyOf` requiring a non-empty `allow` or `deny`) and a fourth for `cors`. A new `$defs/cidr` string (`minLength` 2, `maxLength` 49, pattern `^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$`) is shared by every address list. Defaults are applied by `compile_config` and written as `default` annotations (annotation only).
- **`client_ip` fields:** `trusted_proxies` array of `cidr`, 1–1000 items, required; `header` enum `x_forwarded_for` | `forwarded`, default `x_forwarded_for`; `max_hops` integer 1–10, default 1.
- **`ip_access` fields:** `allow` array of `cidr`, 0–1000 items, default `[]` (empty: everyone not denied); `deny` array of `cidr`, 0–1000 items, default `[]` (always wins over `allow`). Cap: 1000 entries per list.
- **`cidr`:** an IPv4 or IPv6 address, optionally with `/prefix` (IPv4 0–32, IPv6 0–128). A bare address means `/32` or `/128`. No zone id (`%eth0`), no brackets, no port. Duplicate and overlapping entries are allowed and merged; the same range in `allow` and `deny` is allowed (deny wins).
- **`cors` fields:** `allow_origins` 1–100 items, each 1–300 chars, required (exact origins, or the single entry `"*"`); `allow_methods` array of `Method`, 1–9, unique, required; `allow_headers` 0–64 header names, unique, default `[]`, no wildcard; `expose_headers` 0–64, unique, default `[]`, no wildcard; `allow_credentials` boolean, default `false`; `max_age_seconds` integer 0–86400, absent means no `Access-Control-Max-Age`.
- **Header names** in every E1 field are lowercase RFC 9110 tokens, 1–128 bytes, pattern ``^[a-z0-9!#$%&'*+.^_`|~-]{1,128}$``.
- **Origins:** `scheme "://" host [":" port]`, scheme `http` or `https`, host a DNS name (route-hostname rules, punycode for IDNs, no wildcard), an IPv4 literal or a bracketed IPv6 literal, port 1–65535; no path (not even `/`), query, fragment or user info. Normalised: scheme and host lowercased, `:80` for http and `:443` for https removed. `null` is not an origin. A request with more than one `Origin` value, `null`, or anything that does not parse matches nothing; `"*"` matches every parseable origin.
- **Validation messages** (never echo values):
  - `SCHEMA_VIOLATION`: `must contain at least 1 item(s)` / `must contain at most 1000 item(s)` (new `Checker::max_items`); `must set allow, deny or both` at the policy; `must be between 1 and 10` at `/max_hops`; `must be an IPv4 or IPv6 address or CIDR range` (pattern or length); `must be a lowercase HTTP header name`; `items must be unique`.
  - `INVALID_VALUE`: `must be an IPv4 or IPv6 address or CIDR range` (does not parse, prefix too long); `address bits beyond the prefix length must be zero`; `write IPv4-mapped addresses as IPv4`; `trusting every address would let any client choose its IP; list the proxies' ranges` (`/0` in `trusted_proxies`); `must be an origin such as https://app.example.com (scheme, host, optional port, no path), or *` at `/allow_origins/{j}`; `* must be the only origin`; `credentials cannot be allowed for the * origin; list the origins` at `/allow_credentials`.
  - `CONFLICTING_POLICIES` at `/spec/routes/{r}/policy_ids`: `a route can bind at most one CORS policy`.
- **Client IP resolution** (spec §2.5): every address, the peer included, is normalised with `to_canonical()` before any comparison, log or header, also without `client_ip` (owner, §8.4 item 2). Untrusted peers' `X-Forwarded-For` and `Forwarded` are ignored and removed. Walk right to left, at most `max_hops` entries; entries left of the stopping point are never parsed. `Forwarded` is tokenised one line at a time, lines right to left; a line left of the stopping point is never tokenised (owner decision B, spec §8.4 item 9). Fallback `malformed` or `too_many_hops`: client = peer, counted and logged, no event line. A fallback client is refused by every `ip_access` policy, deny-only included (owner decision A, spec §8.4 item 9). The upstream always gets one `x-forwarded-for`: `client, chain…, peer` when a chain was resolved from a trusted peer, else `peer`; never `Forwarded`.
- **`ip_access`** (spec §2.6): after route match, for each bound policy in `policy_ids` order; refused if in `deny`, or `allow` non-empty and the client not in it; a fallback client and no client IP (non-IP socket) are refused by every policy, deny-only included; several policies intersect. Refusal: 403 `{code: "ip_denied", request_id}`, `cache-control: no-store`, CORS headers per §3.4, `policy: "ip_denied"` in the log. Never an identity.
- **CORS** (spec §3.4): a preflight is `OPTIONS` + `Origin` + an `Access-Control-Request-Method` naming one of the nine methods; the route is selected with ACRM as the method. If that route binds `cors`, the gateway answers after `ip_access`: allowed → **204** with `Access-Control-Allow-Origin` (normalised configured origin or `*`), `-Allow-Methods`, `-Allow-Headers` (only when non-empty), `-Allow-Credentials: true` (only with credentials), `-Max-Age` (only when set), `Vary: Origin, Access-Control-Request-Method, Access-Control-Request-Headers`, `x-request-id`, no body, no `content-length`; otherwise **403** `cors_preflight_denied` with no `Access-Control-*` and the same `Vary`. Never forwarded; no JWT, rate limit or Lua; no token spent; the connection is kept alive only when the preflight declared no body. Otherwise the request is an ordinary `OPTIONS`.
- **Actual requests on a `cors` route:** on every final response (status ≥ 200), upstream or gateway-generated, upstream `access-control-*` headers are removed; with an allowed origin `Access-Control-Allow-Origin`, `Access-Control-Allow-Credentials: true` (with credentials) and `Access-Control-Expose-Headers` (when non-empty) are set; `Origin` is merged into `Vary` (appended unless already listed case-insensitively or `Vary: *`; never replacing it), with or without an `Origin`. Responses before route match (503 `overloaded`, 431, 400 `bad_request`, 404 `no_route`) have no CORS headers. Routes without `cors` are unchanged.
- **Error codes:** 403 `ip_denied`; 403 `cors_preflight_denied`; 204 for an allowed preflight (error null). No new config code.
- **Metrics:** `gatewayd_ip_denied_total{route}`, `gatewayd_cors_preflights_total{route,result}` (`allowed` | `denied`), `gatewayd_client_ip_fallbacks_total{listener,reason}` (`malformed` | `too_many_hops`); shared `slot` budget with `_other` overflow; route families pruned by `retain_routes`.
- **Access log (schema 1):** `client_ip` = the resolved client (equals `peer_ip` unless the listener has `client_ip` and the peer is trusted); `peer_ip` always (null for non-IP sockets); `client_ip_fallback` only on fallback; `policy` gains `ip_denied`; `cors` only on a route with `cors` when the request had `Origin` (`preflight`, `preflight_denied`, `allowed`, `origin_not_allowed`). Owner decision (§8.4 item 1): schema stays 1, and `docs/OPERATIONS.md` documents the exception.
- **Capabilities:** `/v1/status` gains `client_ip`, `ip_access`, `cors` (15 names on `main`, 16 with C2's `managed`); `unavailable_capabilities` stays empty.
- **Hot reload:** every new field is hot; `restart_required` does not change; no carry-over, no `state_reset`.
- **Release notes** (owner, §8.4 item 2): the IPv4-mapped normalisation is a behaviour change called out in `docs/releases/v0.2.0.md`.
- **Test hygiene:** E2E upstreams bind port 0 and `metrics_address` is `127.0.0.1:0`; poll instead of fixed sleeps. `tests/integration/test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass **unchanged**, including `test_client_forwarding_headers_are_replaced_not_trusted`.
- Each commit adds only the files its task names; never `git add -A`. Do not push.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/`.

## Pingora 0.9.1 facts this plan relies on

Paths are relative to `~/.cargo/registry/src/index.crates.io-*/`. They answer the spec's §13 "verify before coding" items that E1a needs (the URI and `:authority` rewrite items belong to E1b).

- **A locally written 204 has no body on HTTP/1.1.** `HttpSession::init_body_writer` sets a zero content length for `204`, `304` and `HEAD` (`pingora-core-0.9.1/src/protocols/http/v1/server.rs:928-938`), so `write_response_header(.., true)` writes no `content-length` and no body. Verified end to end on HTTP/1.1 keep-alive and h2c in Task 6 (`test_a_preflight_keeps_an_http1_connection_alive_unless_it_declared_a_body`, `test_a_preflight_over_h2c_is_answered_and_the_connection_stays_usable`).
- **An early response reuses the connection only after draining the request body.** When `request_filter` returns `Ok(true)`, Pingora logs and calls `downstream_session.finish()` (`pingora-proxy-0.9.1/src/lib.rs:1189-1205`); `reuse` drains the request body when keep-alive is on (`v1/server.rs:1450-1472`). The preflight therefore sets `keepalive(None)` when the request declares a body, so the gateway never reads an unbounded body for a preflight.
- **Gateway responses bypass `response_filter`.** `Session::write_response_header` writes directly; `respond_with` adds `x-request-id` itself, so it must add the CORS headers itself too.
- **Header maps.** `pingora::http::HMap` is `http::HeaderMap` (`pingora-http-0.9.1/src/lib.rs:39`); `get_all` yields the lines of one name in order, which is the RFC 9110 field-combination order `client_ip.rs` needs.
- **Dual-stack peers.** On a `[::]` listener Pingora 0.9.1 sets `IPV6_V6ONLY` only when asked, so IPv4 clients arrive as `::ffff:a.b.c.d` from `Session::client_addr()`. Verified on macOS loopback; Task 4's `test_dual_stack_listener_normalises_ipv4_mapped_peers` pins the normalised result.

## Plan decisions beyond the spec text

Reviewers should check these against the spec rather than treat them as defects:

1. **`"*"` is refused in header lists by an explicit check.** `*` matches the header-name token pattern, so the pattern alone would accept it although §3.1 says "no wildcard". `structure.rs` reports `SCHEMA_VIOLATION` `* is not supported; list the header names` at the entry, and the schema adds `not: {const: "*"}` to each header-list item.
2. **`CidrSet::parse` returns every bad entry** (`Result<CidrSet, Vec<(usize, &'static str)>>`) instead of the spec's single `(index, message)`, so a list with several bad entries reports each one at its own pointer in one `check`.
3. **A preflight needs exactly one `Access-Control-Request-Method` value.** Two values (or none, or a name that is not one of the nine methods) make the request an ordinary `OPTIONS`.
4. **An origin with a trailing dot (`https://app.example.com.`) is refused** at check time and matches nothing at runtime; IPv6 hosts are written in compressed form inside brackets.
5. **`select_preflight` lives in `gateway-config`** (pure), so the runtime and `gatewayd explain` select the preflight route the same way.
6. **A preflight refused by `ip_access`** gets 403 `ip_denied` with no `Access-Control-*` header but with the preflight `Vary`, and its log line has no `cors` field (it was never answered by the CORS step). `gatewayd_cors_preflights_total` does not count it.
7. **`policy` in the access log keeps its V4 meaning.** It is set to `allowed` just before JWT and rate limits run, as before E1a; an `ip_access` refusal sets `ip_denied`. An answered preflight or a 413 before the policy step logs `policy: null`.
8. **Task 1 carries the `PolicyState::Native` variant** because adding two `Policy` variants breaks the exhaustive matches in `gateway-policy`; every commit must build. Task 2 is the `protected.rs` move alone, because it changes `Cargo.lock` and is the E1b prerequisite a reviewer should see separately.
9. **Task 4 adds `test_client_ip.py` but deselects its two `ip_access` tests** (`-k "not allow_list"`); Task 5 runs them. They are Task 5's failing tests.
10. **Release notes:** there is no `CHANGELOG`; release notes live in `docs/releases/v<version>.md`. Task 12 creates `docs/releases/v0.2.0.md` with a "Behaviour changes" section.
11. **The console list helpers** (`listEntries`, `entryLine`) live in `apps/web-console/src/ui/listText.ts` so E1b's filter editor can reuse them, and `policyKindLabel`/`isPolicyKind`/`POLICY_KINDS` in `src/pages/policies/policyKind.ts`.
12. **`schemaCheck.ts` `POLICY_BRANCH`** accepts both `#/oneOf/N/...` and `#/$defs/policy/oneOf/N/...`: once the policy branches use `$ref` to `$defs/cidr` and `$defs/headerName`, Ajv reports policy errors relative to the referenced `$defs/policy`.

## C2 and capability names

`feat/distribution-c2` (unmerged) adds `managed` to `CAPABILITIES` (13 names) and `python/control-plane/src/gateway_control/distributor/capabilities.py`, which derives `Snapshot.required_capabilities` from the document. Whichever branch merges second carries the change (spec §8.3):

- **E1a merges after C2.** Rebase `feat/edge-e1a` on `main`. In `apps/gatewayd/src/serve.rs` keep C2's `managed` and append E1a's names: `const CAPABILITIES: [&str; 16]` ending `"managed", "client_ip", "ip_access", "cors"` (keep C2's position of `managed`; only the three E1a names are appended). In `capabilities.py` append `"client_ip", "ip_access", "cors"` to `NAMES` in that order and add the rules: `client_ip` when any `/spec/listeners/*/client_ip` is a dict; `ip_access` when any `/spec/policies/*/kind` is `"ip_access"`; `cors` when any `/spec/policies/*/kind` is `"cors"` (same tolerant style, never raising). `test_outbox_consumer.py` asserts `required_capabilities(full) == list(NAMES)`, so its "full" document must gain a listener `client_ip` and one policy of each new kind. Add the three names to `tests/fake_node.py` `GATEWAYD_CAPABILITIES`, add derivation cases and a mixed case with a fake node lacking `cors` to `python/control-plane/tests/test_distributor.py` (spec §11.6), and change "13" to "16" in `docs/OPERATIONS.md` (C2's managed-mode section), the C2 spec and the C2 plan.
- **C2 merges after E1a.** C2's rebase keeps E1a's three names in `CAPABILITIES` (16 with `managed`) and adds the three rules above to `capabilities.py`, `NAMES`, `fake_node.py` and its tests, with its "13" becoming "16".

## File map

| File | Responsibility | Task |
|---|---|---|
| `contracts/config/native-v1alpha1.schema.json` | `$defs/cidr`, `$defs/headerName`, listener `client_ip`, policy branches `ip_access` and `cors` | 1 |
| `crates/gateway-config/src/{model,structure,compile,request,lib}.rs` | Models, structure checks (`max_items`, `unique`, `cidr_list`, `header_name`), compiled forms, `RequestMeta::with_method` | 1 |
| `crates/gateway-config/src/cidr.rs` (new) | `Cidr`, `CidrSet` | 1 |
| `crates/gateway-config/src/cors.rs` (new) | Origin grammar, `CompiledCors`, preflight decision, `select_preflight` | 1 |
| `crates/gateway-config/tests/{parse,compile,routing}.rs` | Every §2.2 and §3.3 row, preflight selection | 1 |
| `crates/gateway-policy/src/policy_set.rs`, `tests/policy_set.rs` | `PolicyState::Native` | 1 |
| `examples/standalone/gateway-edge.json` (new), `crates/gateway-runtime/tests/runtime.rs` | Example, servable | 1 |
| `apps/web-console/scripts/gen-types.mjs`, `src/contract/native-config.ts`, `src/schema/schemaCheck{,.test}.ts`, policy pages (compile fixes) | Regenerated contract | 1 |
| `crates/gateway-config/src/protected.rs` (new), `crates/gateway-lua/{Cargo.toml,src/output.rs}`, `Cargo.lock` | Shared protected request-header list | 2 |
| `crates/gateway-telemetry/src/{observation,logs,metrics,lib}.rs`, `crates/gateway-runtime/src/proxy.rs` (log fields) | Log fields, `CorsOutcome`, `PolicyOutcome::IpDenied`, metric families | 3 |
| `crates/gateway-runtime/src/client_ip.rs` (new), `proxy.rs`, `restart.rs`, `lib.rs`, `tests/integration/test_client_ip.py` (new) | Resolution, forwarding header, policy key, log | 4 |
| `crates/gateway-runtime/src/proxy.rs`, `tests/integration/test_ip_access.py` (new) | `ip_access` step | 5 |
| `crates/gateway-runtime/src/cors.rs` (new), `proxy.rs`, `lib.rs`, `tests/integration/test_cors.py` (new) | Preflight, actual-response and error-response CORS | 6 |
| `apps/gatewayd/src/{serve,explain}.rs`, `apps/gatewayd/tests/{config_cli,admin_cli}.rs` | Capabilities, explain `cors_preflight` | 7 |
| `apps/web-console/src/...` policies, `ui/listText.ts`, `i18n/strings.ts` | Policy editors, `policyKindLabel` | 8 |
| `apps/web-console/src/pages/listeners/*`, `nav.ts`, `paths.ts`, `draft/reducer.ts`, routes, explain, Playwright specs | Listeners page and editor, route note, explain row | 9 |
| `python/local-console/tests/{test_restart_check,test_api_console,test_apply_real_gateway}.py` | Local console accepts the fields | 10 |
| `tests/integration/{test_reload,test_telemetry,test_admin}.py` | Reload, telemetry, status | 11 |
| `README.md`, `docs/OPERATIONS.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/releases/v0.2.0.md` (new), `examples/standalone/README.md` | Docs and evidence | 12 |

## Common commands

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
PY=/tmp/scratch/venv-e2e/bin/python

cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_client_ip.py tests/integration/test_ip_access.py tests/integration/test_cors.py -q
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm test)
```

E2E tests use `target/release/gatewayd` (or `GATEWAYD_BIN`), so rebuild it before an E2E run. Every task ends with `cargo fmt --all -- --check` and `cargo clippy --locked --workspace --all-targets -- -D warnings` clean, before its commit.

---

### Task 1: Configuration contract (schema, model, checks, CIDR sets, CORS policy, compile, policy state, console types)

**Files:**
- Modify: `contracts/config/native-v1alpha1.schema.json` (scripted edit, Step 3)
- Modify: `crates/gateway-config/src/model.rs` (`Listener::client_ip`, `ClientIp`, `ForwardedHeader`, `Method::from_name`, `ALL_METHODS`, `Policy::IpAccess`, `Policy::Cors`, `IpAccessPolicy`, `CorsPolicy`)
- Modify: `crates/gateway-config/src/structure.rs` (listener and policy checks; `Checker::{max_items, unique, cidr_list, header_name}`)
- Create: `crates/gateway-config/src/cidr.rs`
- Create: `crates/gateway-config/src/cors.rs`
- Modify: `crates/gateway-config/src/compile.rs` (`CompiledListener::client_ip`, `CompiledClientIp`, `CompiledIpAccess`, `CompiledRoute::{ip_access, cors}`, policies compiled before routes, one-CORS conflict)
- Modify: `crates/gateway-config/src/request.rs` (`RequestMeta::with_method`)
- Modify: `crates/gateway-config/src/lib.rs` (modules and exports)
- Modify: `crates/gateway-config/tests/parse.rs`, `crates/gateway-config/tests/compile.rs`, `crates/gateway-config/tests/routing.rs`
- Modify: `crates/gateway-policy/src/policy_set.rs` (`PolicyState::Native`), `crates/gateway-policy/tests/policy_set.rs`
- Create: `examples/standalone/gateway-edge.json`
- Modify: `crates/gateway-runtime/tests/runtime.rs` (`every_example_is_servable` list)
- Console contract files (`apps/web-console/scripts/gen-types.mjs`, `src/contract/native-config.ts`, `src/schema/schemaCheck{,.test}.ts`, `src/pages/policies/{policyForm.ts,PolicyEditorPage.tsx,PoliciesPage.tsx}`): see the console steps C1–C7 below.

**Interfaces:**
- Consumes: nothing new.
- Produces (later tasks rely on these exact names):
  - Model: `Listener::client_ip: Option<ClientIp>`; `ClientIp { trusted_proxies: Vec<String>, header: Option<ForwardedHeader>, max_hops: Option<u64> }`; `ForwardedHeader::{XForwardedFor, Forwarded}` (serde `x_forwarded_for`, `forwarded`); `Method::from_name(&str) -> Option<Method>`; `ALL_METHODS: [Method; 9]`; `Policy::IpAccess(IpAccessPolicy)`, `Policy::Cors(CorsPolicy)`; `IpAccessPolicy { id, allow: Vec<String>, deny: Vec<String> }`; `CorsPolicy { id, allow_origins: Vec<String>, allow_methods: Vec<Method>, allow_headers: Vec<String>, expose_headers: Vec<String>, allow_credentials: bool, max_age_seconds: Option<u64> }`.
  - `cidr.rs`: `Cidr::parse(&str) -> Result<Cidr, &'static str>`, `CidrSet::parse(&[String]) -> Result<CidrSet, Vec<(usize, &'static str)>>`, `CidrSet::{is_empty, contains(IpAddr) -> bool}` (`contains` maps with `to_canonical()` first); constants `NOT_A_RANGE`, `HOST_BITS`, `MAPPED`.
  - `compile.rs`: `CompiledListener::client_ip: Option<CompiledClientIp>`; `CompiledClientIp { trusted: CidrSet, header: ForwardedHeader, max_hops: u8 }` (defaults applied); `CompiledIpAccess { id, allow: CidrSet, deny: CidrSet }` with `admits(&self, client: Option<IpAddr>, fallback: bool) -> bool`; `CompiledRoute::ip_access: Vec<Arc<CompiledIpAccess>>` (in `policy_ids` order); `CompiledRoute::cors: Option<Arc<CompiledCors>>`.
  - `cors.rs`: `AllowedOrigins::{Any, List(HashSet<String>)}`; `CompiledCors { policy_id, origins, methods, allow_methods: String, allow_headers: Vec<String>, allow_headers_value: Option<String>, expose_headers_value: Option<String>, credentials: bool, max_age: Option<u64> }` with `allow_origin(&self, Option<&str>) -> Option<String>` and `preflight(&self, Option<&str>, Method, &[String]) -> PreflightDecision`; `PreflightDecision::{Allowed { allow_origin: String }, Denied(PreflightDenial)}`; `PreflightDenial::{OriginNotAllowed, MethodNotAllowed, HeadersNotAllowed}` with `as_str()` (`origin_not_allowed`, `method_not_allowed`, `headers_not_allowed`); `Preflight<'a> { route: &'a CompiledRoute, cors: &'a CompiledCors, decision: PreflightDecision }`; `select_preflight(&CompiledConfig, &RequestMeta) -> Option<Preflight<'_>>`; `single_origin(impl Iterator<Item = &str>) -> Option<&str>`; `request_header_names(values) -> Vec<String>`; `normalise_origin(&str) -> Option<String>`.
  - `RequestMeta::with_method(self, &str) -> RequestMeta`.
  - `gateway-policy`: `PolicyState::Native` (built for `ip_access` and `cors`; skipped by `evaluate`; never a `StateReset`).
  - Example `examples/standalone/gateway-edge.json` (name `standalone-edge`).

- [ ] **Step 1: Write the failing tests**

Apply to `crates/gateway-config/tests/parse.rs`:

```diff
diff --git a/crates/gateway-config/tests/parse.rs b/crates/gateway-config/tests/parse.rs
index 299eaf2..af7c04d 100644
--- a/crates/gateway-config/tests/parse.rs
+++ b/crates/gateway-config/tests/parse.rs
@@ -16,6 +16,7 @@ fn all_shipped_examples_parse() {
         "gateway-jwt.json",
         "gateway-lua.json",
         "gateway-health.json",
+        "gateway-edge.json",
     ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
@@ -113,11 +114,15 @@ fn rejects_wrong_api_version() {
 #[test]
 fn rejects_unknown_policy_kind() {
     let mut doc = common::minimal();
-    doc["spec"]["policies"] = json!([{ "id": "p", "kind": "cors" }]);
+    doc["spec"]["policies"] = json!([{ "id": "p", "kind": "waf" }]);
     let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
     assert_eq!(code, codes::INVALID_VALUE);
     assert_eq!(pointer, "/spec/policies/0/kind");
-    assert!(!message.contains("cors"), "{message}");
+    assert!(!message.contains("waf"), "{message}");
+    assert!(
+        message.contains("ip_access") && message.contains("cors"),
+        "{message}"
+    );
 }
 
 fn jwt_example() -> serde_json::Value {
@@ -515,3 +520,307 @@ fn probe_path_and_host_must_match_their_patterns() {
         .unwrap_or_else(|e| panic!("{path}: {e}"));
     }
 }
+
+// --- E1a: listener client_ip, ip_access and cors -----------------------------
+
+const RANGE_MESSAGE: &str = "must be an IPv4 or IPv6 address or CIDR range";
+
+fn with_client_ip(client_ip: Value) -> Value {
+    let mut doc = common::minimal();
+    doc["spec"]["listeners"][0]["client_ip"] = client_ip;
+    doc
+}
+
+fn with_policy(policy: Value) -> Value {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([policy]);
+    doc
+}
+
+fn problems(doc: &Value) -> Vec<(String, String, String)> {
+    parse_config(&common::bytes(doc))
+        .unwrap_err()
+        .problems
+        .into_iter()
+        .map(|p| (p.code.to_string(), p.pointer, p.message))
+        .collect()
+}
+
+fn violation(pointer: &str, message: &str) -> (String, String, String) {
+    (
+        codes::SCHEMA_VIOLATION.to_string(),
+        pointer.to_string(),
+        message.to_string(),
+    )
+}
+
+#[test]
+fn client_ip_is_optional_and_accepts_its_fields() {
+    let config = parse_config(&common::bytes(&common::minimal())).unwrap();
+    assert_eq!(config.spec.listeners[0].client_ip, None);
+    for client_ip in [
+        json!({ "trusted_proxies": ["10.0.0.0/8"] }),
+        json!({ "trusted_proxies": ["10.0.0.1", "2001:db8::/32"], "header": "forwarded", "max_hops": 10 }),
+        json!({ "trusted_proxies": ["::1"], "header": "x_forwarded_for", "max_hops": 1 }),
+    ] {
+        parse_config(&common::bytes(&with_client_ip(client_ip.clone())))
+            .unwrap_or_else(|e| panic!("{client_ip}: {e}"));
+    }
+}
+
+#[test]
+fn client_ip_bounds_are_schema_violations() {
+    let p = "/spec/listeners/0/client_ip";
+    let many: Vec<String> = (0..1001)
+        .map(|i| format!("10.0.{}.{}", i / 256, i % 256))
+        .collect();
+    let cases = [
+        (
+            json!({ "trusted_proxies": [] }),
+            violation(
+                &format!("{p}/trusted_proxies"),
+                "must contain at least 1 item(s)",
+            ),
+        ),
+        (
+            json!({ "trusted_proxies": many }),
+            violation(
+                &format!("{p}/trusted_proxies"),
+                "must contain at most 1000 item(s)",
+            ),
+        ),
+        (
+            json!({ "trusted_proxies": ["10.0.0.0/8"], "max_hops": 0 }),
+            violation(&format!("{p}/max_hops"), "must be between 1 and 10"),
+        ),
+        (
+            json!({ "trusted_proxies": ["10.0.0.0/8"], "max_hops": 11 }),
+            violation(&format!("{p}/max_hops"), "must be between 1 and 10"),
+        ),
+    ];
+    for (client_ip, expected) in cases {
+        assert_eq!(problems(&with_client_ip(client_ip)), [expected]);
+    }
+}
+
+#[test]
+fn client_ip_unknown_fields_and_bad_enums_point_at_the_field() {
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_client_ip(
+            json!({ "trusted_proxies": ["10.0.0.0/8"], "trust": true }),
+        )))
+        .unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::UNKNOWN_FIELD, "/spec/listeners/0/client_ip/trust")
+    );
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_client_ip(
+            json!({ "trusted_proxies": ["10.0.0.0/8"], "header": "x-real-ip" }),
+        )))
+        .unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::INVALID_VALUE, "/spec/listeners/0/client_ip/header")
+    );
+}
+
+#[test]
+fn address_entries_must_have_the_cidr_shape() {
+    let long = format!("{}/8", "1".repeat(48));
+    for bad in [
+        "",
+        "1",
+        "fe80::1%eth0",
+        "[::1]",
+        "10.0.0.0/8 ",
+        "10.0.0.0/1234",
+        "host.example",
+        long.as_str(),
+    ] {
+        let doc = with_client_ip(json!({ "trusted_proxies": ["10.0.0.0/8", bad] }));
+        assert_eq!(
+            problems(&doc),
+            [violation(
+                "/spec/listeners/0/client_ip/trusted_proxies/1",
+                RANGE_MESSAGE
+            )],
+            "{bad:?}"
+        );
+    }
+}
+
+#[test]
+fn ip_access_needs_allow_or_deny_and_caps_each_list() {
+    let p = "/spec/policies/0";
+    assert_eq!(
+        problems(&with_policy(json!({ "id": "a", "kind": "ip_access" }))),
+        [violation(p, "must set allow, deny or both")]
+    );
+    assert_eq!(
+        problems(&with_policy(
+            json!({ "id": "a", "kind": "ip_access", "allow": [], "deny": [] })
+        )),
+        [violation(p, "must set allow, deny or both")]
+    );
+    let many: Vec<String> = (0..1001)
+        .map(|i| format!("10.0.{}.{}", i / 256, i % 256))
+        .collect();
+    assert_eq!(
+        problems(&with_policy(
+            json!({ "id": "a", "kind": "ip_access", "deny": many })
+        )),
+        [violation(
+            &format!("{p}/deny"),
+            "must contain at most 1000 item(s)"
+        )]
+    );
+    assert_eq!(
+        problems(&with_policy(
+            json!({ "id": "a", "kind": "ip_access", "allow": ["10.0.0.0/8", "nope"] })
+        )),
+        [violation(&format!("{p}/allow/1"), RANGE_MESSAGE)]
+    );
+    for ok in [
+        json!({ "allow": ["10.0.0.0/8"] }),
+        json!({ "deny": ["::1"] }),
+    ] {
+        let mut policy = json!({ "id": "a", "kind": "ip_access" });
+        policy
+            .as_object_mut()
+            .unwrap()
+            .extend(ok.as_object().unwrap().clone());
+        let config = parse_config(&common::bytes(&with_policy(policy))).unwrap();
+        assert!(matches!(config.spec.policies[0], Policy::IpAccess(_)));
+    }
+}
+
+fn cors_policy() -> Value {
+    json!({
+        "id": "web", "kind": "cors",
+        "allow_origins": ["https://app.example.com"],
+        "allow_methods": ["GET", "POST"],
+        "allow_headers": ["authorization"],
+        "expose_headers": ["x-request-id"],
+        "allow_credentials": true,
+        "max_age_seconds": 600
+    })
+}
+
+#[test]
+fn cors_parses_with_and_without_its_optional_fields() {
+    let config = parse_config(&common::bytes(&with_policy(cors_policy()))).unwrap();
+    assert!(matches!(config.spec.policies[0], Policy::Cors(_)));
+    let minimal =
+        json!({ "id": "web", "kind": "cors", "allow_origins": ["*"], "allow_methods": ["GET"] });
+    let config = parse_config(&common::bytes(&with_policy(minimal))).unwrap();
+    let Policy::Cors(cors) = &config.spec.policies[0] else {
+        panic!()
+    };
+    assert!(cors.allow_headers.is_empty() && cors.expose_headers.is_empty());
+    assert!(!cors.allow_credentials);
+    assert_eq!(cors.max_age_seconds, None);
+}
+
+#[test]
+fn cors_bounds_are_schema_violations() {
+    let p = "/spec/policies/0";
+    let set = |field: &str, value: Value| {
+        let mut policy = cors_policy();
+        policy[field] = value;
+        problems(&with_policy(policy))
+    };
+    let origins: Vec<String> = (0..101).map(|i| format!("https://o{i}.example")).collect();
+    let names: Vec<String> = (0..65).map(|i| format!("x-h{i}")).collect();
+    assert_eq!(
+        set("allow_origins", json!([])),
+        [violation(
+            &format!("{p}/allow_origins"),
+            "must contain at least 1 item(s)"
+        )]
+    );
+    assert_eq!(
+        set("allow_origins", json!(origins)),
+        [violation(
+            &format!("{p}/allow_origins"),
+            "must contain at most 100 item(s)"
+        )]
+    );
+    assert_eq!(
+        set("allow_origins", json!([""])),
+        [violation(
+            &format!("{p}/allow_origins/0"),
+            "length must be between 1 and 300"
+        )]
+    );
+    assert_eq!(
+        set("allow_methods", json!([])),
+        [violation(
+            &format!("{p}/allow_methods"),
+            "must contain at least 1 item(s)"
+        )]
+    );
+    assert_eq!(
+        set("allow_methods", json!(["GET", "GET"])),
+        [violation(
+            &format!("{p}/allow_methods/1"),
+            "items must be unique"
+        )]
+    );
+    assert_eq!(
+        set("allow_headers", json!(names)),
+        [violation(
+            &format!("{p}/allow_headers"),
+            "must contain at most 64 item(s)"
+        )]
+    );
+    assert_eq!(
+        set("allow_headers", json!(["Authorization"])),
+        [violation(
+            &format!("{p}/allow_headers/0"),
+            "must be a lowercase HTTP header name"
+        )]
+    );
+    assert_eq!(
+        set("expose_headers", json!(["*"])),
+        [violation(
+            &format!("{p}/expose_headers/0"),
+            "* is not supported; list the header names"
+        )]
+    );
+    assert_eq!(
+        set("allow_headers", json!(["*"])),
+        [violation(
+            &format!("{p}/allow_headers/0"),
+            "* is not supported; list the header names"
+        )]
+    );
+    assert_eq!(
+        set("expose_headers", json!(["x-a", "x-a"])),
+        [violation(
+            &format!("{p}/expose_headers/1"),
+            "items must be unique"
+        )]
+    );
+    assert_eq!(
+        set("max_age_seconds", json!(86_401)),
+        [violation(
+            &format!("{p}/max_age_seconds"),
+            "must be between 0 and 86400"
+        )]
+    );
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_policy({
+            let mut policy = cors_policy();
+            policy["allow_methods"] = json!(["get"]);
+            policy
+        })))
+        .unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::INVALID_VALUE, "/spec/policies/0/allow_methods/0")
+    );
+}
```

Apply to `crates/gateway-config/tests/compile.rs`:

```diff
diff --git a/crates/gateway-config/tests/compile.rs b/crates/gateway-config/tests/compile.rs
index 4ce003e..0255cdb 100644
--- a/crates/gateway-config/tests/compile.rs
+++ b/crates/gateway-config/tests/compile.rs
@@ -1,6 +1,9 @@
 mod common;
 
-use gateway_config::{CompileContext, ConfigError, PathRule, codes, compile_config, parse_config};
+use gateway_config::{
+    AllowedOrigins, CompileContext, ConfigError, ForwardedHeader, PathRule, codes, compile_config,
+    parse_config,
+};
 use serde_json::{Value, json};
 
 fn compile(doc: &Value) -> Result<gateway_config::CompiledConfig, ConfigError> {
@@ -32,7 +35,12 @@ fn compiles_minimal_config() {
 
 #[test]
 fn compiles_every_shipped_example() {
-    for name in ["gateway.json", "gateway-jwt.json", "gateway-lua.json"] {
+    for name in [
+        "gateway.json",
+        "gateway-jwt.json",
+        "gateway-lua.json",
+        "gateway-edge.json",
+    ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
             env!("CARGO_MANIFEST_DIR")
@@ -650,3 +658,235 @@ fn health_cross_field_errors() {
     })))
     .unwrap();
 }
+
+// --- E1a: listener client_ip, ip_access and cors -----------------------------
+
+fn compile_problems(doc: &Value) -> Vec<(&'static str, String, String)> {
+    compile(doc)
+        .unwrap_err()
+        .problems
+        .into_iter()
+        .map(|p| (p.code, p.pointer, p.message))
+        .collect()
+}
+
+fn invalid(pointer: &str, message: &str) -> (&'static str, String, String) {
+    (
+        codes::INVALID_VALUE,
+        pointer.to_string(),
+        message.to_string(),
+    )
+}
+
+#[test]
+fn client_ip_defaults_are_resolved() {
+    let mut doc = common::minimal();
+    doc["spec"]["listeners"][0]["client_ip"] = json!({ "trusted_proxies": ["10.0.0.0/8"] });
+    let compiled = compile(&doc).unwrap();
+    let client_ip = compiled.listeners[0].client_ip.as_ref().unwrap();
+    assert_eq!(client_ip.header, ForwardedHeader::XForwardedFor);
+    assert_eq!(client_ip.max_hops, 1);
+    assert!(client_ip.trusted.contains("10.9.8.7".parse().unwrap()));
+    assert!(
+        compile(&common::minimal()).unwrap().listeners[0]
+            .client_ip
+            .is_none()
+    );
+}
+
+#[test]
+fn address_entries_are_checked_after_parsing() {
+    let mut doc = common::minimal();
+    doc["spec"]["listeners"][0]["client_ip"] = json!({
+        "trusted_proxies": ["10.0.0.1/8", "::ffff:10.0.0.1", "10.0.0.0/33", "0.0.0.0/0", "::/0", "999.0.0.1", "10.0.0.1:80"]
+    });
+    let p = "/spec/listeners/0/client_ip/trusted_proxies";
+    let trust_all =
+        "trusting every address would let any client choose its IP; list the proxies' ranges";
+    assert_eq!(
+        compile_problems(&doc),
+        [
+            invalid(&format!("{p}/3"), trust_all),
+            invalid(&format!("{p}/4"), trust_all),
+            invalid(
+                &format!("{p}/0"),
+                "address bits beyond the prefix length must be zero"
+            ),
+            invalid(&format!("{p}/1"), "write IPv4-mapped addresses as IPv4"),
+            invalid(
+                &format!("{p}/2"),
+                "must be an IPv4 or IPv6 address or CIDR range"
+            ),
+            invalid(
+                &format!("{p}/5"),
+                "must be an IPv4 or IPv6 address or CIDR range"
+            ),
+            invalid(
+                &format!("{p}/6"),
+                "must be an IPv4 or IPv6 address or CIDR range"
+            ),
+        ]
+    );
+}
+
+fn ip_access(id: &str, allow: &[&str], deny: &[&str]) -> Value {
+    json!({ "id": id, "kind": "ip_access", "allow": allow, "deny": deny })
+}
+
+#[test]
+fn ip_access_compiles_in_policy_order_and_allows_zero_ranges_and_overlaps() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([
+        ip_access(
+            "office",
+            &["203.0.113.0/24", "203.0.113.0/25"],
+            &["203.0.113.66"]
+        ),
+        ip_access("block", &[], &["0.0.0.0/0", "::/0"]),
+    ]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["block", "office"]);
+    let compiled = compile(&doc).unwrap();
+    let ids: Vec<&str> = compiled.routes[0]
+        .ip_access
+        .iter()
+        .map(|p| p.id.as_str())
+        .collect();
+    assert_eq!(ids, ["block", "office"]);
+    let office = &compiled.routes[0].ip_access[1];
+    assert!(office.allow.contains("203.0.113.200".parse().unwrap()));
+    assert!(office.deny.contains("203.0.113.66".parse().unwrap()));
+    assert!(compiled.routes[0].cors.is_none());
+
+    doc["spec"]["policies"][0]["allow"] = json!(["203.0.113.1/24", "::ffff:1.2.3.4"]);
+    assert_eq!(
+        compile_problems(&doc),
+        [
+            invalid(
+                "/spec/policies/0/allow/0",
+                "address bits beyond the prefix length must be zero"
+            ),
+            invalid(
+                "/spec/policies/0/allow/1",
+                "write IPv4-mapped addresses as IPv4"
+            ),
+        ]
+    );
+}
+
+#[test]
+fn ip_access_admits_by_deny_then_allow() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([
+        ip_access("office", &["203.0.113.0/24"], &["203.0.113.66"]),
+        ip_access("open", &[], &["198.51.100.0/24"]),
+    ]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["office", "open"]);
+    let compiled = compile(&doc).unwrap();
+    let [office, open] = [
+        &compiled.routes[0].ip_access[0],
+        &compiled.routes[0].ip_access[1],
+    ];
+    let ip = |s: &str| Some(s.parse().unwrap());
+    assert!(office.admits(ip("203.0.113.7"), false));
+    assert!(office.admits(ip("::ffff:203.0.113.7"), false));
+    assert!(!office.admits(ip("203.0.113.66"), false), "deny wins");
+    assert!(!office.admits(ip("198.51.100.1"), false));
+    assert!(
+        !office.admits(ip("203.0.113.7"), true),
+        "a fallback client never matches allow"
+    );
+    assert!(!office.admits(None, false), "no client IP is refused");
+    assert!(
+        open.admits(ip("192.0.2.1"), false),
+        "empty allow admits everyone not denied"
+    );
+    assert!(
+        open.admits(ip("192.0.2.1"), true),
+        "a fallback client is still checked against deny only"
+    );
+    assert!(!open.admits(ip("198.51.100.9"), true));
+    assert!(!open.admits(None, false));
+}
+
+fn cors_policy(id: &str, origins: &[&str], credentials: bool) -> Value {
+    json!({
+        "id": id, "kind": "cors", "allow_origins": origins, "allow_methods": ["GET", "POST"],
+        "allow_headers": ["content-type"], "allow_credentials": credentials
+    })
+}
+
+#[test]
+fn cors_compiles_onto_the_route_with_normalised_origins() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([cors_policy(
+        "web",
+        &["HTTPS://App.Example.com:443", "http://localhost:5173"],
+        true
+    )]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["web"]);
+    let compiled = compile(&doc).unwrap();
+    let cors = compiled.routes[0].cors.as_ref().unwrap();
+    assert_eq!(cors.policy_id, "web");
+    let AllowedOrigins::List(list) = &cors.origins else {
+        panic!("{:?}", cors.origins)
+    };
+    let mut origins: Vec<&str> = list.iter().map(String::as_str).collect();
+    origins.sort();
+    assert_eq!(
+        origins,
+        ["http://localhost:5173", "https://app.example.com"]
+    );
+    assert_eq!(cors.allow_methods, "GET, POST");
+    assert!(cors.credentials);
+}
+
+#[test]
+fn cors_origin_and_wildcard_errors() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([
+        cors_policy("a", &["https://a.example/", "null"], false),
+        cors_policy("b", &["https://b.example", "*"], false),
+        cors_policy("c", &["*"], true),
+    ]);
+    let origin = "must be an origin such as https://app.example.com (scheme, host, optional port, no path), or *";
+    assert_eq!(
+        compile_problems(&doc),
+        [
+            invalid("/spec/policies/0/allow_origins/0", origin),
+            invalid("/spec/policies/0/allow_origins/1", origin),
+            invalid(
+                "/spec/policies/1/allow_origins/1",
+                "* must be the only origin"
+            ),
+            invalid(
+                "/spec/policies/2/allow_credentials",
+                "credentials cannot be allowed for the * origin; list the origins"
+            ),
+        ]
+    );
+}
+
+#[test]
+fn a_route_binds_at_most_one_cors_policy() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([
+        cors_policy("a", &["https://a.example"], false),
+        cors_policy("b", &["*"], false)
+    ]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["a", "b"]);
+    assert_eq!(
+        compile_problems(&doc),
+        [(
+            codes::CONFLICTING_POLICIES,
+            "/spec/routes/0/policy_ids".to_string(),
+            "a route can bind at most one CORS policy".to_string()
+        )]
+    );
+    // One CORS policy beside other kinds is fine.
+    doc["spec"]["policies"] = json!([
+        cors_policy("a", &["https://a.example"], false),
+        ip_access("ip", &["10.0.0.0/8"], &[])
+    ]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["ip", "a"]);
+    compile(&doc).unwrap();
+}
```

Apply to `crates/gateway-config/tests/routing.rs`:

```diff
diff --git a/crates/gateway-config/tests/routing.rs b/crates/gateway-config/tests/routing.rs
index 8cfe1e4..1ec0b8f 100644
--- a/crates/gateway-config/tests/routing.rs
+++ b/crates/gateway-config/tests/routing.rs
@@ -1,8 +1,8 @@
 mod common;
 
 use gateway_config::{
-    CompileContext, CompiledConfig, RequestMeta, RequestMetaError, compile_config, parse_config,
-    select_route,
+    CompileContext, CompiledConfig, PreflightDecision, PreflightDenial, RequestMeta,
+    RequestMetaError, compile_config, parse_config, select_preflight, select_route,
 };
 use serde_json::{Value, json};
 
@@ -238,3 +238,106 @@ fn global_order_is_filtered_by_listener_and_host() {
         Some("other-exact")
     );
 }
+
+// --- E1a: CORS preflight route selection --------------------------------------
+
+/// Two routes on `/api`: `reads` (GET, with CORS) and `writes` (POST, no CORS).
+fn cors_config() -> CompiledConfig {
+    let mut doc = common::minimal();
+    let mut reads = route("reads", "PathPrefix", "/api");
+    reads["policy_ids"] = json!(["web"]);
+    let mut writes = route("writes", "PathPrefix", "/api");
+    writes["matches"][0]["methods"] = json!(["POST", "OPTIONS"]);
+    doc["spec"]["routes"] = json!([reads, writes]);
+    doc["spec"]["policies"] = json!([{
+        "id": "web", "kind": "cors", "allow_origins": ["https://app.example.com"],
+        "allow_methods": ["GET"], "allow_headers": ["x-api-version"]
+    }]);
+    compile(&doc)
+}
+
+fn options(headers: &[(&str, &str)]) -> RequestMeta {
+    headers.iter().fold(
+        RequestMeta::new("api.localhost", "OPTIONS", "/api/orders").unwrap(),
+        |meta, (name, value)| meta.with_header(name, value),
+    )
+}
+
+#[test]
+fn a_preflight_is_routed_with_its_requested_method() {
+    let config = cors_config();
+    let preflight = select_preflight(
+        &config,
+        &options(&[
+            ("Origin", "https://app.example.com"),
+            ("Access-Control-Request-Method", "GET"),
+            ("Access-Control-Request-Headers", "X-Api-Version"),
+        ]),
+    )
+    .unwrap();
+    assert_eq!(preflight.route.id, "reads");
+    assert_eq!(preflight.cors.policy_id, "web");
+    assert_eq!(
+        preflight.decision,
+        PreflightDecision::Allowed {
+            allow_origin: "https://app.example.com".into()
+        }
+    );
+    let denied = select_preflight(
+        &config,
+        &options(&[
+            ("Origin", "https://evil.example"),
+            ("Access-Control-Request-Method", "GET"),
+        ]),
+    )
+    .unwrap();
+    assert_eq!(
+        denied.decision,
+        PreflightDecision::Denied(PreflightDenial::OriginNotAllowed)
+    );
+    let two_origins = select_preflight(
+        &config,
+        &options(&[
+            ("Origin", "https://app.example.com"),
+            ("Origin", "https://app.example.com"),
+            ("Access-Control-Request-Method", "GET"),
+        ]),
+    )
+    .unwrap();
+    assert_eq!(
+        two_origins.decision,
+        PreflightDecision::Denied(PreflightDenial::OriginNotAllowed)
+    );
+}
+
+#[test]
+fn anything_else_is_an_ordinary_options_request() {
+    let config = cors_config();
+    let acrm = ("Access-Control-Request-Method", "GET");
+    let origin = ("Origin", "https://app.example.com");
+    // No Origin, no or a repeated or unknown ACRM.
+    assert!(select_preflight(&config, &options(&[acrm])).is_none());
+    assert!(select_preflight(&config, &options(&[origin])).is_none());
+    assert!(select_preflight(&config, &options(&[origin, acrm, acrm])).is_none());
+    assert!(
+        select_preflight(
+            &config,
+            &options(&[origin, ("Access-Control-Request-Method", "get")])
+        )
+        .is_none()
+    );
+    // The requested method's route binds no CORS policy: ordinary OPTIONS,
+    // which here selects `writes` (it lists OPTIONS).
+    let post = options(&[origin, ("Access-Control-Request-Method", "POST")]);
+    assert!(select_preflight(&config, &post).is_none());
+    assert_eq!(selected(&config, &post), Some("writes"));
+    // Not OPTIONS.
+    let get = get("api.localhost", "/api/x").with_header("origin", "https://app.example.com");
+    assert!(
+        select_preflight(
+            &config,
+            &get.with_header("access-control-request-method", "GET")
+        )
+        .is_none()
+    );
+}
```

Apply to `crates/gateway-policy/tests/policy_set.rs`:

```diff
diff --git a/crates/gateway-policy/tests/policy_set.rs b/crates/gateway-policy/tests/policy_set.rs
index e6abacd..b8d881d 100644
--- a/crates/gateway-policy/tests/policy_set.rs
+++ b/crates/gateway-policy/tests/policy_set.rs
@@ -407,3 +407,54 @@ fn new_and_removed_policies_report_no_reset() {
     assert_eq!(next.fingerprint("old"), None);
     assert!(next.fingerprint("new").is_some());
 }
+
+fn ip_access(id: &str, deny: &str) -> Policy {
+    Policy::IpAccess(gateway_config::IpAccessPolicy {
+        id: id.into(),
+        allow: vec![],
+        deny: vec![deny.into()],
+    })
+}
+
+fn cors(id: &str, origin: &str) -> Policy {
+    Policy::Cors(gateway_config::CorsPolicy {
+        id: id.into(),
+        allow_origins: vec![origin.into()],
+        allow_methods: vec![gateway_config::Method::GET],
+        allow_headers: vec![],
+        expose_headers: vec![],
+        allow_credentials: false,
+        max_age_seconds: None,
+    })
+}
+
+#[test]
+fn ip_access_and_cors_are_known_but_skipped_by_evaluate() {
+    let t0 = Instant::now();
+    let set = PolicySet::new(&[
+        ip_access("ip", "10.0.0.0/8"),
+        cors("web", "https://a.example"),
+    ]);
+    // Bound ids are known, so they do not fail closed, and nothing is decided
+    // here: the runtime's own steps evaluate both kinds.
+    assert_eq!(eval(&set, &["ip", "web"], &[], now(t0)), Ok(None));
+    assert!(set.fingerprint("ip").is_some() && set.fingerprint("web").is_some());
+    assert!(set.jwks_sources().is_empty());
+}
+
+#[test]
+fn stateless_policies_never_report_a_state_reset() {
+    let old = PolicySet::new(&[
+        ip_access("ip", "10.0.0.0/8"),
+        cors("web", "https://a.example"),
+    ]);
+    let (new, resets) = PolicySet::carry_over(
+        &[
+            ip_access("ip", "192.0.2.0/24"),
+            cors("web", "https://b.example"),
+        ],
+        Some(&old),
+    );
+    assert!(resets.is_empty(), "{resets:?}");
+    assert_ne!(new.fingerprint("ip"), old.fingerprint("ip"));
+}
```

Apply to `crates/gateway-runtime/tests/runtime.rs`:

```diff
diff --git a/crates/gateway-runtime/tests/runtime.rs b/crates/gateway-runtime/tests/runtime.rs
index 96f3f8a..ee36dbf 100644
--- a/crates/gateway-runtime/tests/runtime.rs
+++ b/crates/gateway-runtime/tests/runtime.rs
@@ -35,6 +35,7 @@ fn every_example_is_servable() {
         "gateway-jwt.json",
         "gateway-lua.json",
         "gateway-health.json",
+        "gateway-edge.json",
     ] {
         let unavailable = unavailable_capabilities(&compile(&example(name)));
         assert!(
```

Create `crates/gateway-config/src/cidr.rs` and `crates/gateway-config/src/cors.rs` with only their module doc and test module for now (Step 4 replaces both files with the full code):

`crates/gateway-config/src/cidr.rs` (tests only):

```rust
//! IPv4 and IPv6 address ranges for `client_ip.trusted_proxies` and the
//! `ip_access` lists (E1 spec §2.3). A list compiles to sorted, merged,
//! inclusive ranges per family, so a lookup is one binary search.

#[cfg(test)]
mod tests {
    use super::*;

    fn set(entries: &[&str]) -> CidrSet {
        CidrSet::parse(&entries.iter().map(|s| s.to_string()).collect::<Vec<_>>()).unwrap()
    }

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    #[test]
    fn bare_addresses_and_prefixes_parse() {
        assert_eq!(
            Cidr::parse("10.0.0.1"),
            Ok(Cidr::V4 {
                start: 0x0a00_0001,
                end: 0x0a00_0001,
                prefix: 32
            })
        );
        assert_eq!(
            Cidr::parse("10.0.0.0/8"),
            Ok(Cidr::V4 {
                start: 0x0a00_0000,
                end: 0x0aff_ffff,
                prefix: 8
            })
        );
        assert_eq!(Cidr::parse("0.0.0.0/0").unwrap().prefix(), 0);
        assert_eq!(Cidr::parse("::/0").unwrap().prefix(), 0);
        assert_eq!(Cidr::parse("2001:db8::/32").unwrap().prefix(), 32);
        assert_eq!(Cidr::parse("2001:db8::1").unwrap().prefix(), 128);
    }

    #[test]
    fn bad_entries_have_their_message() {
        for raw in [
            "10.0.0.0/33",
            "::/129",
            "10.0.0/8",
            "010.0.0.1",
            "1.2.3.4/",
            "1.2.3.4/0x8",
            "1.2.3.4/0008",
            "fe80::1%1",
            "[::1]",
            "1.2.3.4:80",
            "",
            "::g",
        ] {
            assert_eq!(Cidr::parse(raw), Err(NOT_A_RANGE), "{raw}");
        }
        for raw in ["10.0.0.1/8", "2001:db8::1/32", "0.0.0.1/0"] {
            assert_eq!(Cidr::parse(raw), Err(HOST_BITS), "{raw}");
        }
        for raw in ["::ffff:10.0.0.1", "::ffff:10.0.0.0/104", "::ffff:0:0/96"] {
            assert_eq!(Cidr::parse(raw), Err(MAPPED), "{raw}");
        }
    }

    #[test]
    fn every_bad_entry_is_reported_in_order() {
        let entries: Vec<String> = ["10.0.0.0/8", "x", "10.0.0.1/8"].map(String::from).to_vec();
        assert_eq!(
            CidrSet::parse(&entries),
            Err(vec![(1, NOT_A_RANGE), (2, HOST_BITS)])
        );
    }

    #[test]
    fn contains_checks_the_boundaries() {
        let s = set(&["10.0.0.0/8", "192.168.1.7", "2001:db8::/32"]);
        for yes in [
            "10.0.0.0",
            "10.255.255.255",
            "192.168.1.7",
            "2001:db8::",
            "2001:db8:ffff:ffff:ffff:ffff:ffff:ffff",
        ] {
            assert!(s.contains(ip(yes)), "{yes}");
        }
        for no in [
            "9.255.255.255",
            "11.0.0.0",
            "192.168.1.6",
            "192.168.1.8",
            "2001:db7:ffff::",
            "2001:db9::",
        ] {
            assert!(!s.contains(ip(no)), "{no}");
        }
    }

    #[test]
    fn mapped_addresses_are_looked_up_as_ipv4() {
        let s = set(&["10.0.0.0/8"]);
        assert!(s.contains(ip("::ffff:10.1.2.3")));
        assert!(!s.contains(ip("::ffff:11.1.2.3")));
    }

    #[test]
    fn the_families_never_cover_each_other() {
        let any4 = set(&["0.0.0.0/0"]);
        assert!(any4.contains(ip("203.0.113.9")));
        assert!(!any4.contains(ip("2001:db8::1")));
        let any6 = set(&["::/0"]);
        assert!(any6.contains(ip("2001:db8::1")));
        assert!(!any6.contains(ip("203.0.113.9")));
        // A mapped address is IPv4, so `::/0` does not contain it either.
        assert!(!any6.contains(ip("::ffff:203.0.113.9")));
    }

    #[test]
    fn overlapping_adjacent_and_duplicate_entries_merge() {
        let s = set(&[
            "10.0.0.0/9",
            "10.128.0.0/9",
            "10.0.0.0/8",
            "10.1.0.0/16",
            "255.255.255.255",
        ]);
        assert_eq!(s.v4, vec![(0x0a00_0000, 0x0aff_ffff), (u32::MAX, u32::MAX)]);
        let s = set(&["::/1", "8000::/1"]);
        assert_eq!(s.v6, vec![(0, u128::MAX)]);
        assert!(set(&[]).is_empty());
    }
}
```

`crates/gateway-config/src/cors.rs` (tests only):

```rust
//! `kind: cors` (E1 spec §3): origin grammar and normalisation, the
//! compiled policy, the preflight decision and preflight route selection.
//! Pure: the runtime and `gatewayd explain` share it.

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn origins_are_normalised() {
        for (raw, normal) in [
            ("https://app.example.com", "https://app.example.com"),
            ("HTTPS://App.Example.COM", "https://app.example.com"),
            ("https://app.example.com:443", "https://app.example.com"),
            ("http://localhost:80", "http://localhost"),
            ("http://localhost:5173", "http://localhost:5173"),
            ("https://app.example.com:80", "https://app.example.com:80"),
            ("http://192.0.2.7:8080", "http://192.0.2.7:8080"),
            ("http://[2001:DB8:0:0::1]:8080", "http://[2001:db8::1]:8080"),
            (
                "https://xn--bcher-kva.example",
                "https://xn--bcher-kva.example",
            ),
        ] {
            assert_eq!(normalise_origin(raw).as_deref(), Some(normal), "{raw}");
        }
    }

    #[test]
    fn non_origins_are_refused() {
        for raw in [
            "null",
            "*",
            "",
            "app.example.com",
            "ftp://app.example.com",
            "https://",
            "https://app.example.com/",
            "https://app.example.com/x",
            "https://app.example.com?x",
            "https://app.example.com#x",
            "https://user@app.example.com",
            "https://app.example.com.",
            "https://*.example.com",
            "https://app.example.com:0",
            "https://app.example.com:65536",
            "https://app.example.com:",
            "https://app.example.com:8a",
            "https://bücher.example",
            "https://app example.com",
            "http://[::1",
            "http://[fe80::1%25eth0]",
            "http://999.1.1.1",
            "http://127.1",
            "http://0x7f.1",
            "https://-app.example.com",
            "https://app.example.com:443:1",
        ] {
            assert_eq!(normalise_origin(raw), None, "{raw}");
        }
    }

    fn cors(origins: &[&str], credentials: bool) -> (CompiledCors, Vec<Problem>) {
        let policy = CorsPolicy {
            id: "web".into(),
            allow_origins: origins.iter().map(|o| o.to_string()).collect(),
            allow_methods: vec![Method::GET, Method::POST],
            allow_headers: vec!["authorization".into(), "content-type".into()],
            expose_headers: vec!["x-request-id".into()],
            allow_credentials: credentials,
            max_age_seconds: Some(600),
        };
        let mut problems = Vec::new();
        let compiled = compile_cors(&policy, "/spec/policies/0", &mut problems);
        (compiled, problems)
    }

    #[test]
    fn header_values_are_preformatted() {
        let (c, problems) = cors(&["https://app.example.com"], true);
        assert!(problems.is_empty());
        assert_eq!(c.allow_methods, "GET, POST");
        assert_eq!(
            c.allow_headers_value.as_deref(),
            Some("authorization, content-type")
        );
        assert_eq!(c.expose_headers_value.as_deref(), Some("x-request-id"));
        assert_eq!(c.max_age, Some(600));
    }

    #[test]
    fn the_configured_origin_is_echoed_never_the_request_spelling() {
        let (c, _) = cors(&["https://APP.example.com:443"], true);
        assert_eq!(
            c.allow_origin(Some("https://app.EXAMPLE.com")).as_deref(),
            Some("https://app.example.com")
        );
        assert_eq!(c.allow_origin(Some("https://evil.example.com")), None);
        assert_eq!(c.allow_origin(Some("null")), None);
        assert_eq!(c.allow_origin(None), None);
        let (any, _) = cors(&["*"], false);
        assert_eq!(
            any.allow_origin(Some("https://x.example")).as_deref(),
            Some("*")
        );
        assert_eq!(any.allow_origin(Some("null")), None);
    }

    #[test]
    fn preflight_checks_origin_then_method_then_headers() {
        let (c, _) = cors(&["https://app.example.com"], false);
        let origin = Some("https://app.example.com");
        let names = |s: &[&str]| s.iter().map(|n| n.to_string()).collect::<Vec<_>>();
        assert_eq!(
            c.preflight(origin, Method::POST, &names(&["content-type"])),
            PreflightDecision::Allowed {
                allow_origin: "https://app.example.com".into()
            }
        );
        assert_eq!(
            c.preflight(Some("https://other.example"), Method::DELETE, &[]),
            PreflightDecision::Denied(PreflightDenial::OriginNotAllowed)
        );
        assert_eq!(
            c.preflight(origin, Method::DELETE, &[]),
            PreflightDecision::Denied(PreflightDenial::MethodNotAllowed)
        );
        assert_eq!(
            c.preflight(origin, Method::GET, &names(&["x-debug"])),
            PreflightDecision::Denied(PreflightDenial::HeadersNotAllowed)
        );
    }

    #[test]
    fn request_header_lists_are_split_trimmed_and_lowercased() {
        assert_eq!(
            request_header_names(["Content-Type , ,X-Api-Version", "\tauthorization"]),
            ["content-type", "x-api-version", "authorization"]
        );
        assert!(request_header_names([""]).is_empty());
    }

    #[test]
    fn origin_problems_point_at_the_entry_or_the_credentials_flag() {
        let (_, problems) = cors(&["https://a.example", "https://a.example/x", "*"], true);
        let got: Vec<_> = problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str(), p.message.as_str()))
            .collect();
        assert_eq!(
            got,
            [
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_origins/1",
                    ORIGIN_MESSAGE
                ),
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_origins/2",
                    "* must be the only origin"
                ),
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_credentials",
                    "credentials cannot be allowed for the * origin; list the origins"
                ),
            ]
        );
    }

    #[test]
    fn a_single_origin_is_required() {
        assert_eq!(single_origin(["a"].into_iter()), Some("a"));
        assert_eq!(single_origin(["a", "b"].into_iter()), None);
        assert_eq!(single_origin([].into_iter()), None);
    }
}
```

Create `examples/standalone/gateway-edge.json` (the tests above parse, compile and serve it):

```json
{
  "apiVersion": "gateway.example.org/v1alpha1",
  "kind": "GatewayConfig",
  "metadata": {
    "name": "standalone-edge"
  },
  "spec": {
    "listeners": [
      {
        "id": "http",
        "address": "127.0.0.1:8080",
        "protocol": "HTTP",
        "http2": false,
        "client_ip": {
          "trusted_proxies": [
            "10.0.0.0/8",
            "2001:db8:10::/48"
          ],
          "header": "x_forwarded_for",
          "max_hops": 2
        }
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
        "id": "echo",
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
      }
    ],
    "routes": [
      {
        "id": "echo-route",
        "listener_id": "http",
        "hostnames": [
          "api.localhost"
        ],
        "matches": [
          {
            "path": {
              "type": "PathPrefix",
              "value": "/api"
            },
            "methods": [
              "GET",
              "POST",
              "DELETE"
            ]
          }
        ],
        "action": {
          "type": "forward",
          "backend_refs": [
            {
              "backend_id": "echo",
              "weight": 1
            }
          ]
        },
        "policy_ids": [
          "office-only",
          "web-app",
          "ip-limit"
        ],
        "plugin_ids": []
      }
    ],
    "policies": [
      {
        "id": "office-only",
        "kind": "ip_access",
        "allow": [
          "127.0.0.0/8",
          "::1",
          "203.0.113.0/24",
          "2001:db8:ff::/48"
        ],
        "deny": [
          "203.0.113.66"
        ]
      },
      {
        "id": "web-app",
        "kind": "cors",
        "allow_origins": [
          "https://app.example.com",
          "http://localhost:5173"
        ],
        "allow_methods": [
          "GET",
          "POST",
          "DELETE"
        ],
        "allow_headers": [
          "authorization",
          "content-type",
          "x-api-version"
        ],
        "expose_headers": [
          "x-request-id"
        ],
        "allow_credentials": true,
        "max_age_seconds": 600
      },
      {
        "id": "ip-limit",
        "kind": "local_rate_limit",
        "rate_per_second": 100,
        "burst": 200,
        "key": "client_ip"
      }
    ],
    "plugins": []
  }
}
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-config -p gateway-policy
```
Expected: compilation fails (for example `error[E0599]: no variant or associated item named `IpAccess` found for enum `Policy``, unresolved `CidrSet`, `select_preflight`, `with_method`).

- [ ] **Step 3: Edit the schema**

The schema file is written as `json.dumps(document, indent=2, ensure_ascii=False)` plus a newline, so the edit is scripted. Run from the repository root:

```bash
python3 - <<'PYEOF'
"""E1a schema additions: $defs cidr and headerName, listener client_ip,
policy kinds ip_access and cors. Run from the repository root."""
import json

PATH = "contracts/config/native-v1alpha1.schema.json"
ID = {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,62}$"}
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"]

with open(PATH, encoding="utf-8") as f:
    d = json.load(f)
defs = d["$defs"]
assert "cidr" not in defs and "client_ip" not in defs["listener"]["properties"]

defs["cidr"] = {
    "type": "string",
    "minLength": 2,
    "maxLength": 49,
    "pattern": "^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$",
}
defs["headerName"] = {
    "type": "string",
    "pattern": "^[a-z0-9!#$%&'*+.^_`|~-]{1,128}$",
}
cidr_list = lambda lo: {"type": "array", "items": {"$ref": "#/$defs/cidr"}, "minItems": lo, "maxItems": 1000}
header_list = {
    "type": "array",
    "items": {"allOf": [{"$ref": "#/$defs/headerName"}, {"not": {"const": "*"}}]},
    "maxItems": 64,
    "uniqueItems": True,
    "default": [],
}

defs["listener"]["properties"]["client_ip"] = {
    "type": "object",
    "properties": {
        "trusted_proxies": cidr_list(1),
        "header": {"enum": ["x_forwarded_for", "forwarded"], "default": "x_forwarded_for"},
        "max_hops": {"type": "integer", "minimum": 1, "maximum": 10, "default": 1},
    },
    "required": ["trusted_proxies"],
    "additionalProperties": False,
}

ip_access = {
    "type": "object",
    "properties": {
        "id": dict(ID),
        "kind": {"const": "ip_access"},
        "allow": {**cidr_list(0), "default": []},
        "deny": {**cidr_list(0), "default": []},
    },
    "required": ["id", "kind"],
    "additionalProperties": False,
    "anyOf": [
        {"required": ["allow"], "properties": {"allow": {"type": "array", "minItems": 1}}},
        {"required": ["deny"], "properties": {"deny": {"type": "array", "minItems": 1}}},
    ],
}
cors = {
    "type": "object",
    "properties": {
        "id": dict(ID),
        "kind": {"const": "cors"},
        "allow_origins": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 300},
            "minItems": 1,
            "maxItems": 100,
        },
        "allow_methods": {
            "type": "array",
            "items": {"enum": METHODS},
            "minItems": 1,
            "uniqueItems": True,
        },
        "allow_headers": dict(header_list),
        "expose_headers": dict(header_list),
        "allow_credentials": {"type": "boolean", "default": False},
        "max_age_seconds": {"type": "integer", "minimum": 0, "maximum": 86400},
    },
    "required": ["id", "kind", "allow_origins", "allow_methods"],
    "additionalProperties": False,
}
defs["policy"]["oneOf"] += [ip_access, cors]

with open(PATH, "w", encoding="utf-8") as f:
    f.write(json.dumps(d, indent=2, ensure_ascii=False) + "\n")
PYEOF
```
Expected: no output; `git diff --stat contracts/` shows `1 file changed, 191 insertions(+)`.

- [ ] **Step 4: Implement**

Replace `crates/gateway-config/src/cidr.rs` with the full module:

```rust
//! IPv4 and IPv6 address ranges for `client_ip.trusted_proxies` and the
//! `ip_access` lists (E1 spec §2.3). A list compiles to sorted, merged,
//! inclusive ranges per family, so a lookup is one binary search.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

/// Message for an entry that is not an address or range.
pub const NOT_A_RANGE: &str = "must be an IPv4 or IPv6 address or CIDR range";
/// Message for an entry with bits set beyond its prefix length.
pub const HOST_BITS: &str = "address bits beyond the prefix length must be zero";
/// Message for an IPv4-mapped IPv6 entry.
pub const MAPPED: &str = "write IPv4-mapped addresses as IPv4";

/// One parsed entry: an inclusive range of one family plus its prefix length.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Cidr {
    V4 { start: u32, end: u32, prefix: u8 },
    V6 { start: u128, end: u128, prefix: u8 },
}

impl Cidr {
    /// Parses `address` or `address/prefix`. A bare address is `/32` or
    /// `/128`. Refuses IPv4-mapped IPv6 entries and set host bits.
    pub fn parse(raw: &str) -> Result<Cidr, &'static str> {
        let (address, prefix) = match raw.split_once('/') {
            Some((address, prefix)) => (address, Some(prefix)),
            None => (raw, None),
        };
        let prefix = match prefix {
            None => None,
            Some(p) if !p.is_empty() && p.len() <= 3 && p.bytes().all(|b| b.is_ascii_digit()) => {
                Some(p.parse::<u8>().map_err(|_| NOT_A_RANGE)?)
            }
            Some(_) => return Err(NOT_A_RANGE),
        };
        if address.contains(':') {
            let ip: Ipv6Addr = address.parse().map_err(|_| NOT_A_RANGE)?;
            let prefix = prefix.unwrap_or(128);
            if prefix > 128 {
                return Err(NOT_A_RANGE);
            }
            if ip.to_ipv4_mapped().is_some() {
                return Err(MAPPED);
            }
            let bits = u128::from(ip);
            let host = if prefix == 128 {
                0
            } else {
                u128::MAX >> prefix
            };
            if bits & host != 0 {
                return Err(HOST_BITS);
            }
            Ok(Cidr::V6 {
                start: bits,
                end: bits | host,
                prefix,
            })
        } else {
            let ip: Ipv4Addr = address.parse().map_err(|_| NOT_A_RANGE)?;
            let prefix = prefix.unwrap_or(32);
            if prefix > 32 {
                return Err(NOT_A_RANGE);
            }
            let bits = u32::from(ip);
            let host = if prefix == 32 { 0 } else { u32::MAX >> prefix };
            if bits & host != 0 {
                return Err(HOST_BITS);
            }
            Ok(Cidr::V4 {
                start: bits,
                end: bits | host,
                prefix,
            })
        }
    }

    pub fn prefix(&self) -> u8 {
        match self {
            Cidr::V4 { prefix, .. } | Cidr::V6 { prefix, .. } => *prefix,
        }
    }
}

/// A compiled address list. `0.0.0.0/0` contains no IPv6 address and
/// `::/0` no IPv4 address.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CidrSet {
    v4: Vec<(u32, u32)>,
    v6: Vec<(u128, u128)>,
}

impl CidrSet {
    /// Compiles every entry. On failure, returns every bad entry's index
    /// and message, in list order.
    pub fn parse(entries: &[String]) -> Result<CidrSet, Vec<(usize, &'static str)>> {
        let mut v4 = Vec::new();
        let mut v6 = Vec::new();
        let mut errors = Vec::new();
        for (index, entry) in entries.iter().enumerate() {
            match Cidr::parse(entry) {
                Ok(Cidr::V4 { start, end, .. }) => v4.push((start, end)),
                Ok(Cidr::V6 { start, end, .. }) => v6.push((start, end)),
                Err(message) => errors.push((index, message)),
            }
        }
        if !errors.is_empty() {
            return Err(errors);
        }
        Ok(CidrSet {
            v4: merge(v4, |end, next| end == u32::MAX || next <= end + 1),
            v6: merge(v6, |end, next| end == u128::MAX || next <= end + 1),
        })
    }

    pub fn is_empty(&self) -> bool {
        self.v4.is_empty() && self.v6.is_empty()
    }

    /// Whether `ip` is in the set. An IPv4-mapped IPv6 address is looked up
    /// as IPv4 (`IpAddr::to_canonical`).
    pub fn contains(&self, ip: IpAddr) -> bool {
        match ip.to_canonical() {
            IpAddr::V4(ip) => find(&self.v4, u32::from(ip)),
            IpAddr::V6(ip) => find(&self.v6, u128::from(ip)),
        }
    }
}

/// Sorts and merges overlapping or adjacent inclusive ranges. `touches(end,
/// next)` says whether a range starting at `next` continues one ending at
/// `end`.
fn merge<T: Ord + Copy>(mut ranges: Vec<(T, T)>, touches: impl Fn(T, T) -> bool) -> Vec<(T, T)> {
    ranges.sort_unstable();
    let mut merged: Vec<(T, T)> = Vec::with_capacity(ranges.len());
    for (start, end) in ranges {
        match merged.last_mut() {
            Some(last) if touches(last.1, start) => last.1 = last.1.max(end),
            _ => merged.push((start, end)),
        }
    }
    merged
}

fn find<T: Ord + Copy>(ranges: &[(T, T)], x: T) -> bool {
    let after = ranges.partition_point(|(start, _)| *start <= x);
    after > 0 && x <= ranges[after - 1].1
}

#[cfg(test)]
mod tests {
    use super::*;

    fn set(entries: &[&str]) -> CidrSet {
        CidrSet::parse(&entries.iter().map(|s| s.to_string()).collect::<Vec<_>>()).unwrap()
    }

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    #[test]
    fn bare_addresses_and_prefixes_parse() {
        assert_eq!(
            Cidr::parse("10.0.0.1"),
            Ok(Cidr::V4 {
                start: 0x0a00_0001,
                end: 0x0a00_0001,
                prefix: 32
            })
        );
        assert_eq!(
            Cidr::parse("10.0.0.0/8"),
            Ok(Cidr::V4 {
                start: 0x0a00_0000,
                end: 0x0aff_ffff,
                prefix: 8
            })
        );
        assert_eq!(Cidr::parse("0.0.0.0/0").unwrap().prefix(), 0);
        assert_eq!(Cidr::parse("::/0").unwrap().prefix(), 0);
        assert_eq!(Cidr::parse("2001:db8::/32").unwrap().prefix(), 32);
        assert_eq!(Cidr::parse("2001:db8::1").unwrap().prefix(), 128);
    }

    #[test]
    fn bad_entries_have_their_message() {
        for raw in [
            "10.0.0.0/33",
            "::/129",
            "10.0.0/8",
            "010.0.0.1",
            "1.2.3.4/",
            "1.2.3.4/0x8",
            "1.2.3.4/0008",
            "fe80::1%1",
            "[::1]",
            "1.2.3.4:80",
            "",
            "::g",
        ] {
            assert_eq!(Cidr::parse(raw), Err(NOT_A_RANGE), "{raw}");
        }
        for raw in ["10.0.0.1/8", "2001:db8::1/32", "0.0.0.1/0"] {
            assert_eq!(Cidr::parse(raw), Err(HOST_BITS), "{raw}");
        }
        for raw in ["::ffff:10.0.0.1", "::ffff:10.0.0.0/104", "::ffff:0:0/96"] {
            assert_eq!(Cidr::parse(raw), Err(MAPPED), "{raw}");
        }
    }

    #[test]
    fn every_bad_entry_is_reported_in_order() {
        let entries: Vec<String> = ["10.0.0.0/8", "x", "10.0.0.1/8"].map(String::from).to_vec();
        assert_eq!(
            CidrSet::parse(&entries),
            Err(vec![(1, NOT_A_RANGE), (2, HOST_BITS)])
        );
    }

    #[test]
    fn contains_checks_the_boundaries() {
        let s = set(&["10.0.0.0/8", "192.168.1.7", "2001:db8::/32"]);
        for yes in [
            "10.0.0.0",
            "10.255.255.255",
            "192.168.1.7",
            "2001:db8::",
            "2001:db8:ffff:ffff:ffff:ffff:ffff:ffff",
        ] {
            assert!(s.contains(ip(yes)), "{yes}");
        }
        for no in [
            "9.255.255.255",
            "11.0.0.0",
            "192.168.1.6",
            "192.168.1.8",
            "2001:db7:ffff::",
            "2001:db9::",
        ] {
            assert!(!s.contains(ip(no)), "{no}");
        }
    }

    #[test]
    fn mapped_addresses_are_looked_up_as_ipv4() {
        let s = set(&["10.0.0.0/8"]);
        assert!(s.contains(ip("::ffff:10.1.2.3")));
        assert!(!s.contains(ip("::ffff:11.1.2.3")));
    }

    #[test]
    fn the_families_never_cover_each_other() {
        let any4 = set(&["0.0.0.0/0"]);
        assert!(any4.contains(ip("203.0.113.9")));
        assert!(!any4.contains(ip("2001:db8::1")));
        let any6 = set(&["::/0"]);
        assert!(any6.contains(ip("2001:db8::1")));
        assert!(!any6.contains(ip("203.0.113.9")));
        // A mapped address is IPv4, so `::/0` does not contain it either.
        assert!(!any6.contains(ip("::ffff:203.0.113.9")));
    }

    #[test]
    fn overlapping_adjacent_and_duplicate_entries_merge() {
        let s = set(&[
            "10.0.0.0/9",
            "10.128.0.0/9",
            "10.0.0.0/8",
            "10.1.0.0/16",
            "255.255.255.255",
        ]);
        assert_eq!(s.v4, vec![(0x0a00_0000, 0x0aff_ffff), (u32::MAX, u32::MAX)]);
        let s = set(&["::/1", "8000::/1"]);
        assert_eq!(s.v6, vec![(0, u128::MAX)]);
        assert!(set(&[]).is_empty());
    }
}
```

Replace `crates/gateway-config/src/cors.rs` with the full module:

```rust
//! `kind: cors` (E1 spec §3): origin grammar and normalisation, the
//! compiled policy, the preflight decision and preflight route selection.
//! Pure: the runtime and `gatewayd explain` share it.

use std::collections::HashSet;
use std::net::{Ipv4Addr, Ipv6Addr};

use crate::compile::{CompiledConfig, CompiledRoute, normalise_route_hostname};
use crate::error::{Problem, codes};
use crate::model::{CorsPolicy, Method};
use crate::request::RequestMeta;
use crate::route::select_route;

/// The configured origins: `*`, or a set of normalised origins.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AllowedOrigins {
    Any,
    List(HashSet<String>),
}

/// A `cors` policy ready for requests: origins normalised, header values
/// preformatted.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledCors {
    pub policy_id: String,
    pub origins: AllowedOrigins,
    pub methods: Vec<Method>,
    /// `Access-Control-Allow-Methods`: `allow_methods` joined with `", "`.
    pub allow_methods: String,
    /// `allow_headers`, lowercase.
    pub allow_headers: Vec<String>,
    /// `Access-Control-Allow-Headers`; `None` when `allow_headers` is empty.
    pub allow_headers_value: Option<String>,
    /// `Access-Control-Expose-Headers`; `None` when `expose_headers` is empty.
    pub expose_headers_value: Option<String>,
    pub credentials: bool,
    /// `Access-Control-Max-Age`; `None` when `max_age_seconds` is absent.
    pub max_age: Option<u64>,
}

/// Why a preflight was refused (the `reason` of `gatewayd explain`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PreflightDenial {
    OriginNotAllowed,
    MethodNotAllowed,
    HeadersNotAllowed,
}

impl PreflightDenial {
    pub fn as_str(self) -> &'static str {
        match self {
            PreflightDenial::OriginNotAllowed => "origin_not_allowed",
            PreflightDenial::MethodNotAllowed => "method_not_allowed",
            PreflightDenial::HeadersNotAllowed => "headers_not_allowed",
        }
    }
}

/// The answer to a preflight.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PreflightDecision {
    /// 204; `allow_origin` is the `Access-Control-Allow-Origin` value.
    Allowed { allow_origin: String },
    /// 403 `cors_preflight_denied`.
    Denied(PreflightDenial),
}

/// A CORS preflight for a route that binds a `cors` policy.
#[derive(Debug, Clone)]
pub struct Preflight<'a> {
    /// The route selected with `Access-Control-Request-Method` as the method.
    pub route: &'a CompiledRoute,
    pub cors: &'a CompiledCors,
    pub decision: PreflightDecision,
}

pub const ORIGIN_MESSAGE: &str = "must be an origin such as https://app.example.com (scheme, host, optional port, no path), or *";

/// Compiles a `cors` policy at `/spec/policies/{index}`. Lengths, counts,
/// methods and header names were checked by `parse_config`.
pub(crate) fn compile_cors(
    policy: &CorsPolicy,
    pointer: &str,
    problems: &mut Vec<Problem>,
) -> CompiledCors {
    let any = policy.allow_origins.iter().any(|o| o == "*");
    let mut origins = HashSet::new();
    for (j, origin) in policy.allow_origins.iter().enumerate() {
        let at = format!("{pointer}/allow_origins/{j}");
        if origin == "*" {
            if policy.allow_origins.len() > 1 {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    at,
                    "* must be the only origin",
                ));
            }
            continue;
        }
        match normalise_origin(origin) {
            Some(origin) => {
                origins.insert(origin);
            }
            None => problems.push(Problem::new(codes::INVALID_VALUE, at, ORIGIN_MESSAGE)),
        }
    }
    if any && policy.allow_credentials {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{pointer}/allow_credentials"),
            "credentials cannot be allowed for the * origin; list the origins",
        ));
    }
    let join = |names: &[String]| (!names.is_empty()).then(|| names.join(", "));
    CompiledCors {
        policy_id: policy.id.clone(),
        origins: if any {
            AllowedOrigins::Any
        } else {
            AllowedOrigins::List(origins)
        },
        methods: policy.allow_methods.clone(),
        allow_methods: policy
            .allow_methods
            .iter()
            .map(|m| m.as_str())
            .collect::<Vec<_>>()
            .join(", "),
        allow_headers: policy.allow_headers.clone(),
        allow_headers_value: join(&policy.allow_headers),
        expose_headers_value: join(&policy.expose_headers),
        credentials: policy.allow_credentials,
        max_age: policy.max_age_seconds,
    }
}

impl CompiledCors {
    /// `Access-Control-Allow-Origin` for a request whose single `Origin`
    /// value is `origin`: the normalised configured origin, or `*`. `None`
    /// when the origin is absent, does not parse or is not allowed.
    pub fn allow_origin(&self, origin: Option<&str>) -> Option<String> {
        let origin = normalise_origin(origin?)?;
        match &self.origins {
            AllowedOrigins::Any => Some("*".to_string()),
            AllowedOrigins::List(list) => list.contains(&origin).then_some(origin),
        }
    }

    /// The preflight decision. `request_headers` are the names listed in
    /// `Access-Control-Request-Headers` (see `request_header_names`). The
    /// configured lists are answered, never the requested ones reflected.
    pub fn preflight(
        &self,
        origin: Option<&str>,
        method: Method,
        request_headers: &[String],
    ) -> PreflightDecision {
        let Some(allow_origin) = self.allow_origin(origin) else {
            return PreflightDecision::Denied(PreflightDenial::OriginNotAllowed);
        };
        if !self.methods.contains(&method) {
            return PreflightDecision::Denied(PreflightDenial::MethodNotAllowed);
        }
        if !request_headers
            .iter()
            .all(|name| self.allow_headers.contains(name))
        {
            return PreflightDecision::Denied(PreflightDenial::HeadersNotAllowed);
        }
        PreflightDecision::Allowed { allow_origin }
    }
}

/// The names of every `Access-Control-Request-Headers` value:
/// comma-separated, trimmed, lowercased, empty items ignored.
pub fn request_header_names<'a>(values: impl IntoIterator<Item = &'a str>) -> Vec<String> {
    values
        .into_iter()
        .flat_map(|v| v.split(','))
        .map(|name| name.trim_matches([' ', '\t']).to_ascii_lowercase())
        .filter(|name| !name.is_empty())
        .collect()
}

/// The request's `Origin` when it has exactly one value; `None` for none
/// or several (several match nothing).
pub fn single_origin<'a>(mut values: impl Iterator<Item = &'a str>) -> Option<&'a str> {
    let first = values.next()?;
    values.next().is_none().then_some(first)
}

/// Selects the route of a CORS preflight. `request` is a preflight when its
/// method is `OPTIONS`, it has an `Origin` header and exactly one
/// `Access-Control-Request-Method` naming one of the nine methods. The
/// route is selected as if the request used that method; `None` when the
/// request is not a preflight, no route matches, or the route binds no
/// `cors` policy: the request is then an ordinary `OPTIONS` request.
pub fn select_preflight<'a>(
    config: &'a CompiledConfig,
    request: &RequestMeta,
) -> Option<Preflight<'a>> {
    if request.method() != "OPTIONS" {
        return None;
    }
    let values = |name: &'static str| {
        request
            .headers()
            .iter()
            .filter(move |(n, _)| n == name)
            .map(|(_, v)| v.as_str())
    };
    values("origin").next()?;
    let method = Method::from_name(single_origin(values("access-control-request-method"))?)?;
    let route = select_route(config, &request.clone().with_method(method.as_str()))?;
    let cors = route.cors.as_deref()?;
    let headers = request_header_names(values("access-control-request-headers"));
    let decision = cors.preflight(single_origin(values("origin")), method, &headers);
    Some(Preflight {
        route,
        cors,
        decision,
    })
}

/// `scheme "://" host [":" port]`, normalised: scheme and host lowercased,
/// IPv6 literals in RFC 5952 form, the scheme's default port removed.
/// `None` for anything else, including `null`, a path (even `/`), a query,
/// a fragment, user info, a trailing dot and non-ASCII text.
pub fn normalise_origin(raw: &str) -> Option<String> {
    let (scheme, rest) = raw.split_once("://")?;
    let scheme = scheme.to_ascii_lowercase();
    let default_port = match scheme.as_str() {
        "http" => 80,
        "https" => 443,
        _ => return None,
    };
    if rest.is_empty()
        || !rest.bytes().all(|b| b.is_ascii_graphic())
        || rest.contains(['/', '?', '#', '@', '\\'])
    {
        return None;
    }
    let (host, port) = if let Some(after) = rest.strip_prefix('[') {
        let (inside, tail) = after.split_once(']')?;
        let ip: Ipv6Addr = inside.parse().ok()?;
        (format!("[{ip}]"), port_suffix(tail)?)
    } else {
        let (name, tail) = match rest.find(':') {
            Some(i) => rest.split_at(i),
            None => (rest, ""),
        };
        if name.ends_with('.') {
            return None;
        }
        let name = normalise_route_hostname(name).ok()?;
        // A numeric last label makes the host an IPv4 address (WHATWG URL):
        // only the dotted-quad form is accepted.
        let last = name.rsplit('.').next().unwrap_or_default();
        let decimal = last.bytes().all(|b| b.is_ascii_digit());
        let hex = last
            .strip_prefix("0x")
            .is_some_and(|digits| digits.bytes().all(|b| b.is_ascii_hexdigit()));
        if (decimal || hex) && name.parse::<Ipv4Addr>().is_err() {
            return None;
        }
        (name, port_suffix(tail)?)
    };
    Some(match port {
        Some(port) if port != default_port => format!("{scheme}://{host}:{port}"),
        _ => format!("{scheme}://{host}"),
    })
}

/// `""` is no port; `":1"` to `":65535"` a port; anything else `None`.
fn port_suffix(tail: &str) -> Option<Option<u16>> {
    if tail.is_empty() {
        return Some(None);
    }
    let digits = tail.strip_prefix(':')?;
    if digits.is_empty() || digits.len() > 5 || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let port: u32 = digits.parse().ok()?;
    (1..=65_535).contains(&port).then_some(Some(port as u16))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn origins_are_normalised() {
        for (raw, normal) in [
            ("https://app.example.com", "https://app.example.com"),
            ("HTTPS://App.Example.COM", "https://app.example.com"),
            ("https://app.example.com:443", "https://app.example.com"),
            ("http://localhost:80", "http://localhost"),
            ("http://localhost:5173", "http://localhost:5173"),
            ("https://app.example.com:80", "https://app.example.com:80"),
            ("http://192.0.2.7:8080", "http://192.0.2.7:8080"),
            ("http://[2001:DB8:0:0::1]:8080", "http://[2001:db8::1]:8080"),
            (
                "https://xn--bcher-kva.example",
                "https://xn--bcher-kva.example",
            ),
        ] {
            assert_eq!(normalise_origin(raw).as_deref(), Some(normal), "{raw}");
        }
    }

    #[test]
    fn non_origins_are_refused() {
        for raw in [
            "null",
            "*",
            "",
            "app.example.com",
            "ftp://app.example.com",
            "https://",
            "https://app.example.com/",
            "https://app.example.com/x",
            "https://app.example.com?x",
            "https://app.example.com#x",
            "https://user@app.example.com",
            "https://app.example.com.",
            "https://*.example.com",
            "https://app.example.com:0",
            "https://app.example.com:65536",
            "https://app.example.com:",
            "https://app.example.com:8a",
            "https://bücher.example",
            "https://app example.com",
            "http://[::1",
            "http://[fe80::1%25eth0]",
            "http://999.1.1.1",
            "http://127.1",
            "http://0x7f.1",
            "https://-app.example.com",
            "https://app.example.com:443:1",
        ] {
            assert_eq!(normalise_origin(raw), None, "{raw}");
        }
    }

    fn cors(origins: &[&str], credentials: bool) -> (CompiledCors, Vec<Problem>) {
        let policy = CorsPolicy {
            id: "web".into(),
            allow_origins: origins.iter().map(|o| o.to_string()).collect(),
            allow_methods: vec![Method::GET, Method::POST],
            allow_headers: vec!["authorization".into(), "content-type".into()],
            expose_headers: vec!["x-request-id".into()],
            allow_credentials: credentials,
            max_age_seconds: Some(600),
        };
        let mut problems = Vec::new();
        let compiled = compile_cors(&policy, "/spec/policies/0", &mut problems);
        (compiled, problems)
    }

    #[test]
    fn header_values_are_preformatted() {
        let (c, problems) = cors(&["https://app.example.com"], true);
        assert!(problems.is_empty());
        assert_eq!(c.allow_methods, "GET, POST");
        assert_eq!(
            c.allow_headers_value.as_deref(),
            Some("authorization, content-type")
        );
        assert_eq!(c.expose_headers_value.as_deref(), Some("x-request-id"));
        assert_eq!(c.max_age, Some(600));
    }

    #[test]
    fn the_configured_origin_is_echoed_never_the_request_spelling() {
        let (c, _) = cors(&["https://APP.example.com:443"], true);
        assert_eq!(
            c.allow_origin(Some("https://app.EXAMPLE.com")).as_deref(),
            Some("https://app.example.com")
        );
        assert_eq!(c.allow_origin(Some("https://evil.example.com")), None);
        assert_eq!(c.allow_origin(Some("null")), None);
        assert_eq!(c.allow_origin(None), None);
        let (any, _) = cors(&["*"], false);
        assert_eq!(
            any.allow_origin(Some("https://x.example")).as_deref(),
            Some("*")
        );
        assert_eq!(any.allow_origin(Some("null")), None);
    }

    #[test]
    fn preflight_checks_origin_then_method_then_headers() {
        let (c, _) = cors(&["https://app.example.com"], false);
        let origin = Some("https://app.example.com");
        let names = |s: &[&str]| s.iter().map(|n| n.to_string()).collect::<Vec<_>>();
        assert_eq!(
            c.preflight(origin, Method::POST, &names(&["content-type"])),
            PreflightDecision::Allowed {
                allow_origin: "https://app.example.com".into()
            }
        );
        assert_eq!(
            c.preflight(Some("https://other.example"), Method::DELETE, &[]),
            PreflightDecision::Denied(PreflightDenial::OriginNotAllowed)
        );
        assert_eq!(
            c.preflight(origin, Method::DELETE, &[]),
            PreflightDecision::Denied(PreflightDenial::MethodNotAllowed)
        );
        assert_eq!(
            c.preflight(origin, Method::GET, &names(&["x-debug"])),
            PreflightDecision::Denied(PreflightDenial::HeadersNotAllowed)
        );
    }

    #[test]
    fn request_header_lists_are_split_trimmed_and_lowercased() {
        assert_eq!(
            request_header_names(["Content-Type , ,X-Api-Version", "\tauthorization"]),
            ["content-type", "x-api-version", "authorization"]
        );
        assert!(request_header_names([""]).is_empty());
    }

    #[test]
    fn origin_problems_point_at_the_entry_or_the_credentials_flag() {
        let (_, problems) = cors(&["https://a.example", "https://a.example/x", "*"], true);
        let got: Vec<_> = problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str(), p.message.as_str()))
            .collect();
        assert_eq!(
            got,
            [
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_origins/1",
                    ORIGIN_MESSAGE
                ),
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_origins/2",
                    "* must be the only origin"
                ),
                (
                    codes::INVALID_VALUE,
                    "/spec/policies/0/allow_credentials",
                    "credentials cannot be allowed for the * origin; list the origins"
                ),
            ]
        );
    }

    #[test]
    fn a_single_origin_is_required() {
        assert_eq!(single_origin(["a"].into_iter()), Some("a"));
        assert_eq!(single_origin(["a", "b"].into_iter()), None);
        assert_eq!(single_origin([].into_iter()), None);
    }
}
```

Apply to `crates/gateway-config/src/model.rs`:

```diff
diff --git a/crates/gateway-config/src/model.rs b/crates/gateway-config/src/model.rs
index 5b1312b..4fba35d 100644
--- a/crates/gateway-config/src/model.rs
+++ b/crates/gateway-config/src/model.rs
@@ -61,6 +61,32 @@ pub struct Listener {
     pub http2: bool,
     #[serde(default, skip_serializing_if = "Option::is_none")]
     pub tls: Option<ListenerTls>,
+    /// Trusted proxies whose forwarding header names the client (E1a).
+    /// Absent: the TCP peer is the client.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub client_ip: Option<ClientIp>,
+}
+
+/// `listeners[].client_ip`. `compile_config` resolves the defaults
+/// (`CompiledClientIp`).
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct ClientIp {
+    pub trusted_proxies: Vec<String>,
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub header: Option<ForwardedHeader>,
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_hops: Option<u64>,
+}
+
+/// Which request header carries the forwarding chain.
+#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize, Serialize)]
+#[serde(rename_all = "snake_case")]
+pub enum ForwardedHeader {
+    /// `X-Forwarded-For`, comma-separated addresses.
+    XForwardedFor,
+    /// RFC 7239 `Forwarded`, the `for=` parameter of each element.
+    Forwarded,
 }
 
 #[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
@@ -302,8 +328,26 @@ impl Method {
             Method::TRACE => "TRACE",
         }
     }
+
+    /// The method named exactly `name` (methods are case-sensitive).
+    pub fn from_name(name: &str) -> Option<Method> {
+        ALL_METHODS.into_iter().find(|m| m.as_str() == name)
+    }
 }
 
+/// Every `Method`, in schema order.
+pub const ALL_METHODS: [Method; 9] = [
+    Method::GET,
+    Method::HEAD,
+    Method::POST,
+    Method::PUT,
+    Method::PATCH,
+    Method::DELETE,
+    Method::OPTIONS,
+    Method::CONNECT,
+    Method::TRACE,
+];
+
 #[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
 #[serde(deny_unknown_fields)]
 pub struct NameValue {
@@ -339,6 +383,10 @@ pub enum Policy {
     LocalRateLimit(LocalRateLimit),
     #[serde(rename = "jwt")]
     Jwt(JwtPolicy),
+    #[serde(rename = "ip_access")]
+    IpAccess(IpAccessPolicy),
+    #[serde(rename = "cors")]
+    Cors(CorsPolicy),
 }
 
 /// Reads `kind` first, then deserializes the matching struct on its own so the
@@ -349,7 +397,7 @@ impl<'de> Deserialize<'de> for Policy {
         use serde::de::Error;
         use serde_json::Value;
 
-        const KINDS: &[&str] = &["local_rate_limit", "jwt"];
+        const KINDS: &[&str] = &["local_rate_limit", "jwt", "ip_access", "cors"];
 
         let Value::Object(mut object) = Value::deserialize(deserializer)? else {
             return Err(D::Error::custom("invalid value, expected a policy object"));
@@ -368,6 +416,8 @@ impl<'de> Deserialize<'de> for Policy {
         match kind.as_str() {
             "local_rate_limit" => from_value(value).map(Policy::LocalRateLimit),
             "jwt" => from_value(value).map(Policy::Jwt),
+            "ip_access" => from_value(value).map(Policy::IpAccess),
+            "cors" => from_value(value).map(Policy::Cors),
             other => Err(nested(
                 "/kind",
                 &D::Error::unknown_variant(other, KINDS).to_string(),
@@ -390,6 +440,8 @@ impl Policy {
         match self {
             Policy::LocalRateLimit(p) => &p.id,
             Policy::Jwt(p) => &p.id,
+            Policy::IpAccess(p) => &p.id,
+            Policy::Cors(p) => &p.id,
         }
     }
 }
@@ -428,6 +480,41 @@ pub enum JwtAlgorithm {
     RS256,
 }
 
+/// `kind: ip_access` (E1a). `structure.rs` requires a non-empty `allow`,
+/// `deny` or both.
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct IpAccessPolicy {
+    pub id: String,
+    /// Empty: everyone not denied.
+    #[serde(default)]
+    pub allow: Vec<String>,
+    /// Always wins over `allow`.
+    #[serde(default)]
+    pub deny: Vec<String>,
+}
+
+/// `kind: cors` (E1a).
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct CorsPolicy {
+    pub id: String,
+    /// Exact origins, or the single entry `*`.
+    pub allow_origins: Vec<String>,
+    pub allow_methods: Vec<Method>,
+    /// Lowercase header names a preflight may request.
+    #[serde(default)]
+    pub allow_headers: Vec<String>,
+    /// Lowercase header names sent as `Access-Control-Expose-Headers`.
+    #[serde(default)]
+    pub expose_headers: Vec<String>,
+    #[serde(default)]
+    pub allow_credentials: bool,
+    /// Absent: no `Access-Control-Max-Age` header.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_age_seconds: Option<u64>,
+}
+
 #[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
 #[serde(deny_unknown_fields)]
 pub struct Plugin {
```

Apply to `crates/gateway-config/src/structure.rs`:

```diff
diff --git a/crates/gateway-config/src/structure.rs b/crates/gateway-config/src/structure.rs
index 648f611..d6abd99 100644
--- a/crates/gateway-config/src/structure.rs
+++ b/crates/gateway-config/src/structure.rs
@@ -35,6 +35,9 @@ pub(crate) fn check(config: &NativeConfig) -> Vec<Problem> {
                 512,
             );
         }
+        if let Some(client_ip) = &l.client_ip {
+            check_client_ip(&mut c, &format!("{p}/client_ip"), client_ip);
+        }
     }
 
     c.length("/spec/admin/socket_path", &spec.admin.socket_path, 1, 512);
@@ -215,6 +218,14 @@ pub(crate) fn check(config: &NativeConfig) -> Vec<Problem> {
                     30,
                 );
             }
+            Policy::IpAccess(a) => {
+                if a.allow.is_empty() && a.deny.is_empty() {
+                    c.problem(&p, "must set allow, deny or both");
+                }
+                c.cidr_list(&format!("{p}/allow"), &a.allow, 0);
+                c.cidr_list(&format!("{p}/deny"), &a.deny, 0);
+            }
+            Policy::Cors(cors) => check_cors(&mut c, &p, cors),
         }
     }
 
@@ -321,6 +332,81 @@ fn check_health(c: &mut Checker, p: &str, health: &BackendHealth) {
     );
 }
 
+/// `listeners[].client_ip` (E1a).
+fn check_client_ip(c: &mut Checker, p: &str, client_ip: &ClientIp) {
+    c.cidr_list(
+        &format!("{p}/trusted_proxies"),
+        &client_ip.trusted_proxies,
+        1,
+    );
+    c.opt_range(&format!("{p}/max_hops"), client_ip.max_hops, 1, 10);
+}
+
+/// `kind: cors` (E1a). Origin grammar and the `*` rules live in `compile.rs`.
+fn check_cors(c: &mut Checker, p: &str, cors: &CorsPolicy) {
+    let origins = format!("{p}/allow_origins");
+    c.min_items(&origins, cors.allow_origins.len(), 1);
+    c.max_items(&origins, cors.allow_origins.len(), 100);
+    for (j, origin) in cors.allow_origins.iter().enumerate() {
+        c.length(&format!("{origins}/{j}"), origin, 1, 300);
+    }
+    let methods = format!("{p}/allow_methods");
+    c.min_items(&methods, cors.allow_methods.len(), 1);
+    c.unique(&methods, &cors.allow_methods);
+    for field in ["allow_headers", "expose_headers"] {
+        let names = if field == "allow_headers" {
+            &cors.allow_headers
+        } else {
+            &cors.expose_headers
+        };
+        let pointer = format!("{p}/{field}");
+        c.max_items(&pointer, names.len(), 64);
+        for (j, name) in names.iter().enumerate() {
+            if name == "*" {
+                // A token, but a CORS wildcard reads wider than it acts
+                // (spec §3.1).
+                c.problem(
+                    &format!("{pointer}/{j}"),
+                    "* is not supported; list the header names",
+                );
+            } else {
+                c.header_name(&format!("{pointer}/{j}"), name);
+            }
+        }
+        c.unique(&pointer, names);
+    }
+    c.opt_range(
+        &format!("{p}/max_age_seconds"),
+        cors.max_age_seconds,
+        0,
+        86_400,
+    );
+}
+
+/// `$defs/cidr`: `^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$`, 2 to 49 characters.
+fn cidr_shape_ok(value: &str) -> bool {
+    let (address, prefix) = match value.split_once('/') {
+        Some((address, prefix)) => (address, Some(prefix)),
+        None => (value, None),
+    };
+    (2..=49).contains(&value.len())
+        && !address.is_empty()
+        && address
+            .bytes()
+            .all(|b| b.is_ascii_hexdigit() || b == b':' || b == b'.')
+        && prefix
+            .is_none_or(|p| (1..=3).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_digit()))
+}
+
+/// The E1 header-name rule: a lowercase RFC 9110 token of 1 to 128 bytes,
+/// `^[a-z0-9!#$%&'*+.^_`|~-]{1,128}$`.
+pub(crate) fn header_name_ok(name: &str) -> bool {
+    (1..=128).contains(&name.len())
+        && name.bytes().all(|b| {
+            b.is_ascii_lowercase() || b.is_ascii_digit() || b"!#$%&'*+.^_`|~-".contains(&b)
+        })
+}
+
 /// `^/[!-"$-~]{0,255}$` without the length: `/`, then visible ASCII other
 /// than `#`.
 fn probe_path_ok(path: &str) -> bool {
@@ -398,4 +484,37 @@ impl Checker {
             self.problem(pointer, &format!("must contain at least {min} item(s)"));
         }
     }
+
+    fn max_items(&mut self, pointer: &str, len: usize, max: usize) {
+        if len > max {
+            self.problem(pointer, &format!("must contain at most {max} item(s)"));
+        }
+    }
+
+    /// Each repeated item is reported at its own index.
+    fn unique<T: Eq + std::hash::Hash>(&mut self, pointer: &str, items: &[T]) {
+        let mut seen = HashSet::new();
+        for (k, item) in items.iter().enumerate() {
+            if !seen.insert(item) {
+                self.problem(&format!("{pointer}/{k}"), "items must be unique");
+            }
+        }
+    }
+
+    /// An address list: `min` to 1000 entries, each a `$defs/cidr` string.
+    fn cidr_list(&mut self, pointer: &str, entries: &[String], min: usize) {
+        self.min_items(pointer, entries.len(), min);
+        self.max_items(pointer, entries.len(), 1000);
+        for (j, entry) in entries.iter().enumerate() {
+            if !cidr_shape_ok(entry) {
+                self.problem(&format!("{pointer}/{j}"), crate::cidr::NOT_A_RANGE);
+            }
+        }
+    }
+
+    fn header_name(&mut self, pointer: &str, name: &str) {
+        if !header_name_ok(name) {
+            self.problem(pointer, "must be a lowercase HTTP header name");
+        }
+    }
 }
```

Apply to `crates/gateway-config/src/request.rs`:

```diff
diff --git a/crates/gateway-config/src/request.rs b/crates/gateway-config/src/request.rs
index 5b7dbde..3ba1e5b 100644
--- a/crates/gateway-config/src/request.rs
+++ b/crates/gateway-config/src/request.rs
@@ -66,6 +66,13 @@ impl RequestMeta {
         self
     }
 
+    /// The same request with another method (a CORS preflight is routed
+    /// with its `Access-Control-Request-Method`).
+    pub fn with_method(mut self, method: &str) -> Self {
+        self.method = method.to_string();
+        self
+    }
+
     /// Adds one header value. Repeated names are kept as separate values.
     pub fn with_header(mut self, name: &str, value: &str) -> Self {
         self.headers
```

Apply to `crates/gateway-config/src/compile.rs`:

```diff
diff --git a/crates/gateway-config/src/compile.rs b/crates/gateway-config/src/compile.rs
index 9fef136..07cedc3 100644
--- a/crates/gateway-config/src/compile.rs
+++ b/crates/gateway-config/src/compile.rs
@@ -2,8 +2,11 @@
 //! predicates, and precomputes the deterministic route precedence order.
 
 use std::collections::{HashMap, HashSet};
-use std::net::{Ipv6Addr, SocketAddr};
+use std::net::{IpAddr, Ipv6Addr, SocketAddr};
+use std::sync::Arc;
 
+use crate::cidr::{Cidr, CidrSet};
+use crate::cors::{CompiledCors, compile_cors};
 use crate::error::{ConfigError, Problem, codes};
 use crate::model::*;
 
@@ -42,6 +45,42 @@ pub struct CompiledListener {
     pub http2: bool,
     /// Certificate and key file paths; `Some` exactly when `protocol` is HTTPS.
     pub tls: Option<ListenerTls>,
+    /// `client_ip` with its defaults resolved (E1a); `None`: the TCP peer
+    /// is the client.
+    pub client_ip: Option<CompiledClientIp>,
+}
+
+/// Resolved `listeners[].client_ip` (E1a).
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct CompiledClientIp {
+    pub trusted: CidrSet,
+    pub header: ForwardedHeader,
+    /// 1 to 10.
+    pub max_hops: u8,
+}
+
+/// A compiled `ip_access` policy (E1a).
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct CompiledIpAccess {
+    pub id: String,
+    pub allow: CidrSet,
+    pub deny: CidrSet,
+}
+
+impl CompiledIpAccess {
+    /// Whether the policy admits `client` (spec §2.6). `fallback` marks a
+    /// client that is the trusted peer itself because its forwarding chain
+    /// could not be used: it never matches `allow`, but `deny` still
+    /// applies. A request without a client IP (non-IP socket) is refused.
+    pub fn admits(&self, client: Option<IpAddr>, fallback: bool) -> bool {
+        let Some(client) = client else {
+            return false;
+        };
+        if self.deny.contains(client) {
+            return false;
+        }
+        self.allow.is_empty() || (!fallback && self.allow.contains(client))
+    }
 }
 
 #[derive(Debug, Clone)]
@@ -132,6 +171,10 @@ pub struct CompiledRoute {
     pub plugin_ids: Vec<String>,
     pub total_timeout_ms: Option<u64>,
     pub max_body_bytes: Option<u64>,
+    /// The `ip_access` policies the route binds, in `policy_ids` order.
+    pub ip_access: Vec<Arc<CompiledIpAccess>>,
+    /// The route's `cors` policy (at most one).
+    pub cors: Option<Arc<CompiledCors>>,
 }
 
 #[derive(Debug, Clone, PartialEq, Eq)]
@@ -229,6 +272,13 @@ pub fn compile_config(
                         ListenerProtocol::Https => l.tls.clone(),
                         ListenerProtocol::Http => None,
                     },
+                    client_ip: l.client_ip.as_ref().map(|c| {
+                        compile_client_ip(
+                            c,
+                            &format!("/spec/listeners/{i}/client_ip"),
+                            &mut problems,
+                        )
+                    }),
                 });
             }
             Err(_) => problems.push(Problem::new(
@@ -288,6 +338,28 @@ pub fn compile_config(
         });
     }
 
+    // `ip_access` and `cors` policies compile once and are shared by the
+    // routes that bind them.
+    let mut ip_policies: HashMap<&str, Arc<CompiledIpAccess>> = HashMap::new();
+    let mut cors_policies: HashMap<&str, Arc<CompiledCors>> = HashMap::new();
+    for (i, policy) in spec.policies.iter().enumerate() {
+        let p = format!("/spec/policies/{i}");
+        match policy {
+            Policy::IpAccess(a) => {
+                let compiled = CompiledIpAccess {
+                    id: a.id.clone(),
+                    allow: cidr_set(&a.allow, &format!("{p}/allow"), &mut problems),
+                    deny: cidr_set(&a.deny, &format!("{p}/deny"), &mut problems),
+                };
+                ip_policies.insert(&a.id, Arc::new(compiled));
+            }
+            Policy::Cors(c) => {
+                cors_policies.insert(&c.id, Arc::new(compile_cors(c, &p, &mut problems)));
+            }
+            Policy::LocalRateLimit(_) | Policy::Jwt(_) => {}
+        }
+    }
+
     let mut routes = Vec::new();
     for (i, r) in spec.routes.iter().enumerate() {
         let p = format!("/spec/routes/{i}");
@@ -358,6 +430,10 @@ pub fn compile_config(
             plugin_ids: r.plugin_ids.clone(),
             total_timeout_ms: r.total_timeout_ms,
             max_body_bytes: r.max_body_bytes,
+            ip_access: dedup_ids(&r.policy_ids)
+                .filter_map(|id| ip_policies.get(id).cloned())
+                .collect(),
+            cors: dedup_ids(&r.policy_ids).find_map(|id| cors_policies.get(id).cloned()),
         });
     }
 
@@ -419,6 +495,56 @@ pub fn compile_config(
     })
 }
 
+/// `ids` without repeats, first occurrence first (a repeat is reported as
+/// `DUPLICATE_REFERENCE`).
+fn dedup_ids(ids: &[String]) -> impl Iterator<Item = &str> {
+    let mut seen = HashSet::new();
+    ids.iter()
+        .map(String::as_str)
+        .filter(move |id| seen.insert(*id))
+}
+
+/// Compiles an address list; every bad entry is an `INVALID_VALUE` at
+/// `{pointer}/{index}`. Entries failing the `$defs/cidr` shape were already
+/// refused by `parse_config`.
+fn cidr_set(entries: &[String], pointer: &str, problems: &mut Vec<Problem>) -> CidrSet {
+    CidrSet::parse(entries).unwrap_or_else(|errors| {
+        for (j, message) in errors {
+            problems.push(Problem::new(
+                codes::INVALID_VALUE,
+                format!("{pointer}/{j}"),
+                message,
+            ));
+        }
+        CidrSet::default()
+    })
+}
+
+/// Resolves `client_ip` defaults (spec §2.1) and refuses a `/0` trusted
+/// range (spec §2.2).
+fn compile_client_ip(
+    client_ip: &ClientIp,
+    pointer: &str,
+    problems: &mut Vec<Problem>,
+) -> CompiledClientIp {
+    let list = format!("{pointer}/trusted_proxies");
+    for (j, entry) in client_ip.trusted_proxies.iter().enumerate() {
+        if Cidr::parse(entry).is_ok_and(|cidr| cidr.prefix() == 0) {
+            problems.push(Problem::new(
+                codes::INVALID_VALUE,
+                format!("{list}/{j}"),
+                "trusting every address would let any client choose its IP; list the proxies' ranges",
+            ));
+        }
+    }
+    CompiledClientIp {
+        trusted: cidr_set(&client_ip.trusted_proxies, &list, problems),
+        header: client_ip.header.unwrap_or(ForwardedHeader::XForwardedFor),
+        // 1 to 10, checked by `parse_config`.
+        max_hops: client_ip.max_hops.unwrap_or(1) as u8,
+    }
+}
+
 fn unique_ids<'a>(
     ids: impl Iterator<Item = &'a str>,
     collection: &str,
@@ -577,6 +703,17 @@ fn check_policy_binding(
             "a route can bind at most one JWT policy",
         ));
     }
+    let cors_count = bound
+        .iter()
+        .filter(|(_, p)| matches!(p, Policy::Cors(_)))
+        .count();
+    if cors_count > 1 {
+        problems.push(Problem::new(
+            codes::CONFLICTING_POLICIES,
+            pointer.clone(),
+            "a route can bind at most one CORS policy",
+        ));
+    }
     for (j, policy) in &bound {
         if let Policy::LocalRateLimit(limit) = policy
             && limit.key == RateLimitKey::JwtSubject
@@ -715,7 +852,7 @@ fn is_tchar(b: u8) -> bool {
     b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b)
 }
 
-fn normalise_route_hostname(raw: &str) -> Result<String, &'static str> {
+pub(crate) fn normalise_route_hostname(raw: &str) -> Result<String, &'static str> {
     let host = raw.to_ascii_lowercase();
     if host.contains('*') {
         return Err("wildcard hostnames are not supported");
```

Apply to `crates/gateway-config/src/lib.rs`:

```diff
diff --git a/crates/gateway-config/src/lib.rs b/crates/gateway-config/src/lib.rs
index 770932e..96ea0f9 100644
--- a/crates/gateway-config/src/lib.rs
+++ b/crates/gateway-config/src/lib.rs
@@ -2,7 +2,9 @@
 //! compilation and pure route selection. No network, filesystem or proxy
 //! dependencies live in this crate.
 
+mod cidr;
 mod compile;
+mod cors;
 mod duplicate;
 mod error;
 mod model;
@@ -11,10 +13,16 @@ mod request;
 mod route;
 mod structure;
 
+pub use cidr::{Cidr, CidrSet};
 pub use compile::{
     CompileContext, CompiledActiveHealth, CompiledBackend, CompiledBackendRef, CompiledBackendTls,
-    CompiledConfig, CompiledEndpoint, CompiledHealth, CompiledListener, CompiledMatch,
-    CompiledPassiveHealth, CompiledRoute, JwksUrl, PathRule, compile_config, parse_jwks_url,
+    CompiledClientIp, CompiledConfig, CompiledEndpoint, CompiledHealth, CompiledIpAccess,
+    CompiledListener, CompiledMatch, CompiledPassiveHealth, CompiledRoute, JwksUrl, PathRule,
+    compile_config, parse_jwks_url,
+};
+pub use cors::{
+    AllowedOrigins, CompiledCors, Preflight, PreflightDecision, PreflightDenial, normalise_origin,
+    request_header_names, select_preflight, single_origin,
 };
 pub use error::{ConfigError, Problem, codes};
 pub use model::*;
```

Apply to `crates/gateway-policy/src/policy_set.rs`:

```diff
diff --git a/crates/gateway-policy/src/policy_set.rs b/crates/gateway-policy/src/policy_set.rs
index 9e7f290..4ca47e3 100644
--- a/crates/gateway-policy/src/policy_set.rs
+++ b/crates/gateway-policy/src/policy_set.rs
@@ -44,6 +44,10 @@ enum PolicyState {
         key: RateLimitKey,
         limiter: RateLimiter,
     },
+    /// `ip_access` and `cors` (E1a): stateless and evaluated by the
+    /// runtime's own steps, so `evaluate` skips them. Present so a bound
+    /// policy id is known (an unknown id fails closed).
+    Native,
 }
 
 /// Facts about one request that policies may read.
@@ -51,7 +55,9 @@ enum PolicyState {
 pub struct RequestFacts<'a> {
     /// Every `Authorization` header value, in order.
     pub authorization: &'a [&'a str],
-    /// The downstream peer's IP; `None` only for non-IP sockets.
+    /// The resolved client IP (E1a): the TCP peer, or the client a trusted
+    /// proxy reported through the listener's `client_ip` header. `None`
+    /// only for non-IP sockets.
     pub client_ip: Option<IpAddr>,
 }
 
@@ -121,6 +127,7 @@ fn build_state(policy: &Policy) -> Option<PolicyState> {
             key: limit.key,
             limiter: RateLimiter::new(limit.rate_per_second, limit.burst),
         },
+        Policy::IpAccess(_) | Policy::Cors(_) => PolicyState::Native,
     })
 }
 
@@ -156,13 +163,18 @@ impl PolicySet {
                     );
                     continue;
                 }
-                resets.push(StateReset {
-                    kind: match policy {
-                        Policy::Jwt(_) => "jwks",
-                        Policy::LocalRateLimit(_) => "rate_limit",
-                    },
-                    policy_id: id.clone(),
-                });
+                // A stateless policy has nothing to reset.
+                let kind = match policy {
+                    Policy::Jwt(_) => Some("jwks"),
+                    Policy::LocalRateLimit(_) => Some("rate_limit"),
+                    Policy::IpAccess(_) | Policy::Cors(_) => None,
+                };
+                if let Some(kind) = kind {
+                    resets.push(StateReset {
+                        kind,
+                        policy_id: id.clone(),
+                    });
+                }
             }
             if let Some(state) = build_state(policy) {
                 by_id.insert(
@@ -183,7 +195,7 @@ impl PolicySet {
             .values()
             .filter_map(|prepared| match prepared.state.as_ref() {
                 PolicyState::Jwt { source, .. } => Some(source.clone()),
-                PolicyState::RateLimit { .. } => None,
+                PolicyState::RateLimit { .. } | PolicyState::Native => None,
             })
             .collect()
     }
```

- [ ] **Step 5: Run the tests to verify they pass**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-config -p gateway-policy
cargo test --locked -p gateway-runtime --test runtime
```
Expected: every `test result: ok`, 0 failed. The new tests pass: `client_ip_is_optional_and_accepts_its_fields`, `client_ip_bounds_are_schema_violations`, `client_ip_unknown_fields_and_bad_enums_point_at_the_field`, `address_entries_must_have_the_cidr_shape`, `ip_access_needs_allow_or_deny_and_caps_each_list`, `cors_parses_with_and_without_its_optional_fields`, `cors_bounds_are_schema_violations`, `client_ip_defaults_are_resolved`, `address_entries_are_checked_after_parsing`, `ip_access_compiles_in_policy_order_and_allows_zero_ranges_and_overlaps`, `ip_access_admits_by_deny_then_allow`, `cors_compiles_onto_the_route_with_normalised_origins`, `cors_origin_and_wildcard_errors`, `a_route_binds_at_most_one_cors_policy`, `a_preflight_is_routed_with_its_requested_method`, `anything_else_is_an_ordinary_options_request`, `ip_access_and_cors_are_known_but_skipped_by_evaluate`, `stateless_policies_never_report_a_state_reset`.

- [ ] **Step 6: Format and lint**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: no output from `fmt --check`; clippy ends with `Finished` and no warning.

**Console contract steps (C1–C7)**


These steps run inside Task 1, after its schema step has edited `contracts/config/native-v1alpha1.schema.json` (listener `client_ip`, policy branches `oneOf[2]` ip_access and `oneOf[3]` cors, `$defs/cidr`, `$defs/headerName`). They keep `pnpm check:types`, `pnpm typecheck` and `pnpm test` green at the end of Task 1. They run here, after the Rust steps and before the commit.

**Files:**

- Modify: `apps/web-console/scripts/gen-types.mjs`
- Modify (generated): `apps/web-console/src/contract/native-config.ts`
- Modify: `apps/web-console/src/schema/schemaCheck.ts`
- Modify: `apps/web-console/src/schema/schemaCheck.test.ts`
- Modify: `apps/web-console/src/pages/policies/policyForm.ts`
- Modify: `apps/web-console/src/pages/policies/PolicyEditorPage.tsx`
- Modify: `apps/web-console/src/pages/policies/PoliciesPage.tsx`

**Interfaces:**
- Consumes: the Task 1 schema (`$defs.listener.properties.client_ip`, `$defs.policy.oneOf[2]` with its `anyOf` of `allow`/`deny`, `$defs.policy.oneOf[3]`, `$defs.cidr`, `$defs.headerName`).
- Produces, in `src/contract/native-config.ts` (generated):
  - `Listener.client_ip?: ClientIp`;
  - `interface ClientIp { trusted_proxies: Cidr[]; header?: 'x_forwarded_for' | 'forwarded'; max_hops?: number }`;
  - `type Cidr = string`, `type HeaderName = string`;
  - `interface IpAccessPolicy { id: string; kind: 'ip_access'; allow?: Cidr[]; deny?: Cidr[] }`;
  - `interface CorsPolicy { id: string; kind: 'cors'; allow_origins: string[]; allow_methods: ('GET' | 'HEAD' | 'POST' | 'PUT' | 'PATCH' | 'DELETE' | 'OPTIONS' | 'CONNECT' | 'TRACE')[]; allow_headers?: HeaderName[]; expose_headers?: HeaderName[]; allow_credentials?: boolean; max_age_seconds?: number }`;
  - `type Policy = LocalRateLimitPolicy | JwtPolicy | IpAccessPolicy | CorsPolicy`.
- Produces, in `src/schema/schemaCheck.ts`: `POLICY_BRANCH` accepts both `#/oneOf/N/...` and `#/$defs/policy/oneOf/N/...` (Task 8 reuses this form).
- Temporary, filled in by Task 8: `NUMERIC_FIELDS.ip_access = []`, `NUMERIC_FIELDS.cors = []`, `FIELDS.ip_access = []`, `FIELDS.cors = []`, and `PoliciesPage` `Facts` returning `null` for the new kinds.

- [ ] **Step C1: Install the console dependencies (once per worktree)**

Run: `cd apps/web-console && pnpm install --frozen-lockfile`
Expected: `Done`; no lockfile change (`git status --short pnpm-lock.yaml` prints nothing).

- [ ] **Step C2: Write the failing contract test**

In `apps/web-console/src/schema/schemaCheck.test.ts`, replace:

```ts
});

describe('issuesUnder', () => {
  it('selects issues for one resource without matching sibling prefixes', () => {
```

with:

```ts
});

describe('checkSchema: E1a contract', () => {
  it('accepts listener client_ip and the ip_access and cors policy kinds', () => {
    const config = loadExampleConfig();
    config.spec.listeners[0]!.client_ip = {
      trusted_proxies: ['10.0.0.0/8', '2001:db8:10::/48'],
      header: 'forwarded',
      max_hops: 2,
    };
    config.spec.policies.push(
      { id: 'office-only', kind: 'ip_access', allow: ['203.0.113.0/24'], deny: ['203.0.113.66'] },
      { id: 'deny-only', kind: 'ip_access', deny: ['::1'] },
      {
        id: 'web-app',
        kind: 'cors',
        allow_origins: ['https://app.example.com'],
        allow_methods: ['GET', 'POST'],
        allow_headers: ['authorization', 'content-type'],
        expose_headers: ['x-request-id'],
        allow_credentials: true,
        max_age_seconds: 600,
      },
    );
    expect(checkSchema(config)).toEqual([]);
  });

  it('rejects an address that is not CIDR-shaped and an empty ip_access policy', () => {
    const config = loadExampleConfig();
    config.spec.listeners[0]!.client_ip = { trusted_proxies: ['10.0.0.0/8 '] };
    config.spec.policies.push({ id: 'nobody', kind: 'ip_access' });
    const found = checkSchema(config).map((issue) => `${issue.code} ${issue.pointer}`);
    expect(found).toContain('schema.pattern /spec/listeners/0/client_ip/trusted_proxies/0');
    expect(found).toContain('schema.anyOf /spec/policies/1');
  });
});

describe('issuesUnder', () => {
  it('selects issues for one resource without matching sibling prefixes', () => {
```


- [ ] **Step C3: Run it and the type check to see them fail**

Run: `cd apps/web-console && pnpm vitest run src/schema/schemaCheck.test.ts; pnpm check:types`
Expected: `Tests  1 failed | 10 passed (11)`. The failing test is the existing `checkSchema > only reports errors from the policy branch that matches its kind` (`AssertionError: expected [ …(17) ] to deeply equal [ { code: 'schema.minimum', …(2) } ]`): with `$defs/policy` now referring to `$defs/cidr` and `$defs/headerName`, Ajv compiles the policy schema as its own function and reports paths as `#/oneOf/N/...`, which the old `POLICY_BRANCH` regex does not match, so no error is filtered out. The two new E1a tests already pass, because the schema was edited earlier in Task 1. `check:types` exits 1 with `src/contract/native-config.ts is stale. Run `pnpm gen:types` and commit the result.`

- [ ] **Step C4: Name the new generated types and regenerate**

In `apps/web-console/scripts/gen-types.mjs` (1 of 2), replace:

```js
defs.policy.oneOf[0].title = 'LocalRateLimitPolicy';
defs.policy.oneOf[1].title = 'JwtPolicy';
defs.backend.properties.endpoints.items.title = 'Endpoint';
defs.backend.properties.tls.title = 'BackendTls';
```

with:

```js
defs.policy.oneOf[0].title = 'LocalRateLimitPolicy';
defs.policy.oneOf[1].title = 'JwtPolicy';
defs.policy.oneOf[2].title = 'IpAccessPolicy';
defs.policy.oneOf[3].title = 'CorsPolicy';
// "allow, deny or both" is an anyOf, like health's below: enforced by Ajv and Rust,
// left out of the generated type so IpAccessPolicy stays a plain interface.
delete defs.policy.oneOf[2].anyOf;
defs.backend.properties.endpoints.items.title = 'Endpoint';
defs.backend.properties.tls.title = 'BackendTls';
```

In `apps/web-console/scripts/gen-types.mjs` (2 of 2), replace:

```js
delete defs.backend.properties.health.anyOf;
defs.listener.properties.tls.title = 'ListenerTls';
defs.route.properties.matches.items.title = 'RouteMatch';
defs.route.properties.matches.items.properties.path.title = 'PathMatch';
```

with:

```js
delete defs.backend.properties.health.anyOf;
defs.listener.properties.tls.title = 'ListenerTls';
defs.listener.properties.client_ip.title = 'ClientIp';
defs.route.properties.matches.items.title = 'RouteMatch';
defs.route.properties.matches.items.properties.path.title = 'PathMatch';
```


Run: `cd apps/web-console && pnpm gen:types`
Expected: `Wrote …/src/contract/native-config.ts`. Do not hand-edit the file. The result must be exactly these changes:

In `apps/web-console/src/contract/native-config.ts` (1 of 4), replace:

```ts
  http2: boolean;
  tls?: ListenerTls;
};
export type BackendTls = {
  enabled: boolean;
```

with:

```ts
  http2: boolean;
  tls?: ListenerTls;
  client_ip?: ClientIp;
};
/**
 * This interface was referenced by `GatewayConfig`'s JSON-Schema
 * via the `definition` "cidr".
 */
export type Cidr = string;
export type BackendTls = {
  enabled: boolean;
```

In `apps/web-console/src/contract/native-config.ts` (2 of 4), replace:

```ts
 * via the `definition` "policy".
 */
export type Policy = LocalRateLimitPolicy | JwtPolicy;

export interface GatewayConfig {
```

with:

```ts
 * via the `definition` "policy".
 */
export type Policy = LocalRateLimitPolicy | JwtPolicy | IpAccessPolicy | CorsPolicy;
/**
 * This interface was referenced by `GatewayConfig`'s JSON-Schema
 * via the `definition` "headerName".
 */
export type HeaderName = string;

export interface GatewayConfig {
```

In `apps/web-console/src/contract/native-config.ts` (3 of 4), replace:

```ts
  certificate_file: string;
  private_key_file: string;
}
/**
```

with:

```ts
  certificate_file: string;
  private_key_file: string;
}
export interface ClientIp {
  /**
   * @maxItems 1000
   */
  trusted_proxies: Cidr[];
  header?: 'x_forwarded_for' | 'forwarded';
  max_hops?: number;
}
/**
```

In `apps/web-console/src/contract/native-config.ts` (4 of 4), replace:

```ts
  clock_skew_seconds: number;
}
/**
 * This interface was referenced by `GatewayConfig`'s JSON-Schema
```

with:

```ts
  clock_skew_seconds: number;
}
export interface IpAccessPolicy {
  id: string;
  kind: 'ip_access';
  /**
   * @maxItems 1000
   */
  allow?: Cidr[];
  /**
   * @maxItems 1000
   */
  deny?: Cidr[];
}
export interface CorsPolicy {
  id: string;
  kind: 'cors';
  /**
   * @maxItems 100
   */
  allow_origins: string[];
  allow_methods: (
    'GET' | 'HEAD' | 'POST' | 'PUT' | 'PATCH' | 'DELETE' | 'OPTIONS' | 'CONNECT' | 'TRACE'
  )[];
  /**
   * @maxItems 64
   */
  allow_headers?: HeaderName[];
  /**
   * @maxItems 64
   */
  expose_headers?: HeaderName[];
  allow_credentials?: boolean;
  max_age_seconds?: number;
}
/**
 * This interface was referenced by `GatewayConfig`'s JSON-Schema
```


- [ ] **Step C5: Accept both policy branch path forms**

In `apps/web-console/src/schema/schemaCheck.ts`, replace:

```ts
const validate = ajv.compile(schema);

const POLICY_BRANCH = /^#\/\$defs\/policy\/oneOf\/(\d+)\//;
const POLICY_KINDS = ['local_rate_limit', 'jwt'] as const;

```

with:

```ts
const validate = ajv.compile(schema);

// `$defs/policy` refers to `$defs/cidr` and `$defs/headerName` (E1a), so Ajv compiles it as its own
// function and reports its paths from that schema's root (`#/oneOf/N/...`); `#/$defs/policy/oneOf/N/...`
// is the form of an inlined policy schema.
const POLICY_BRANCH = /^#(?:\/\$defs\/policy)?\/oneOf\/(\d+)\//;
const POLICY_KINDS = ['local_rate_limit', 'jwt'] as const;

```


- [ ] **Step C6: Keep the policy pages compiling with the two new kinds**

`Policy` now has four kinds, so the records keyed by kind and the JWT facts need the new kinds. Task 8 replaces these placeholders with the real forms.

In `apps/web-console/src/pages/policies/policyForm.ts` (1 of 2), replace:

```ts
import type { JwtPolicy, LocalRateLimitPolicy, Policy } from '../../contract/native-config';
import { isWholeNumber } from '../routes/routeForm';

```

with:

```ts
import type { CorsPolicy, IpAccessPolicy, JwtPolicy, LocalRateLimitPolicy, Policy } from '../../contract/native-config';
import { isWholeNumber } from '../routes/routeForm';

```

In `apps/web-console/src/pages/policies/policyForm.ts` (2 of 2), replace:

```ts
  local_rate_limit: ['rate_per_second', 'burst'] as const satisfies (keyof LocalRateLimitPolicy)[],
  jwt: ['refresh_seconds', 'max_stale_seconds', 'clock_skew_seconds'] as const satisfies (keyof JwtPolicy)[],
};

```

with:

```ts
  local_rate_limit: ['rate_per_second', 'burst'] as const satisfies (keyof LocalRateLimitPolicy)[],
  jwt: ['refresh_seconds', 'max_stale_seconds', 'clock_skew_seconds'] as const satisfies (keyof JwtPolicy)[],
  ip_access: [] as const satisfies (keyof IpAccessPolicy)[],
  cors: [] as const satisfies (keyof CorsPolicy)[],
};

```


In `apps/web-console/src/pages/policies/PolicyEditorPage.tsx`, replace:

```tsx
    { name: 'clock_skew_seconds', label: t.skew, type: 'number' },
  ],
};

```

with:

```tsx
    { name: 'clock_skew_seconds', label: t.skew, type: 'number' },
  ],
  // Forms for the E1a kinds follow with their editor; until then they have no fields here.
  ip_access: [],
  cors: [],
};

```


In `apps/web-console/src/pages/policies/PoliciesPage.tsx`, replace:

```tsx
    );
  }
  return (
    <>
```

with:

```tsx
    );
  }
  if (policy.kind !== 'jwt') return null;
  return (
    <>
```


- [ ] **Step C7: Run the console checks**

Run: `cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm test`
Expected: `Contract types are up to date.`; `tsc` and `eslint` print nothing; Vitest `Test Files  38 passed (38)` and `Tests  526 passed (526)`, including `checkSchema: E1a contract > accepts listener client_ip and the ip_access and cors policy kinds` and `rejects an address that is not CIDR-shaped and an empty ip_access policy`.

- [ ] **Step 7: Commit**

```bash
git add contracts/config/native-v1alpha1.schema.json \
  crates/gateway-config/src/model.rs \
  crates/gateway-config/src/structure.rs \
  crates/gateway-config/src/cidr.rs \
  crates/gateway-config/src/cors.rs \
  crates/gateway-config/src/compile.rs \
  crates/gateway-config/src/request.rs \
  crates/gateway-config/src/lib.rs \
  crates/gateway-config/tests/parse.rs \
  crates/gateway-config/tests/compile.rs \
  crates/gateway-config/tests/routing.rs \
  crates/gateway-policy/src/policy_set.rs \
  crates/gateway-policy/tests/policy_set.rs \
  examples/standalone/gateway-edge.json \
  crates/gateway-runtime/tests/runtime.rs \
  apps/web-console/scripts/gen-types.mjs \
  apps/web-console/src/contract/native-config.ts \
  apps/web-console/src/schema/schemaCheck.ts \
  apps/web-console/src/schema/schemaCheck.test.ts \
  apps/web-console/src/pages/policies/policyForm.ts \
  apps/web-console/src/pages/policies/PolicyEditorPage.tsx \
  apps/web-console/src/pages/policies/PoliciesPage.tsx
git commit -m "feat(config): listener client_ip and the ip_access and cors policy kinds

Schema, model, structure checks, CIDR sets, the CORS origin grammar and
preflight selection, compiled forms and a stateless policy state for the
two kinds. Regenerated the console contract types; the policy branch
filter accepts the paths of a referenced $defs/policy."
```


### Task 2: One protected request-header list for plugins and filters (E1b prerequisite)

**Files:**
- Create: `crates/gateway-config/src/protected.rs`
- Modify: `crates/gateway-config/src/lib.rs`
- Modify: `crates/gateway-lua/Cargo.toml` (depends on `gateway-config`)
- Modify: `crates/gateway-lua/src/output.rs` (re-export instead of its own list)
- Modify: `Cargo.lock` (only `"gateway-config"` added to `gateway-lua`'s dependencies)

**Interfaces:**
- Consumes: nothing new.
- Produces: `gateway_config::PROTECTED_REQUEST_HEADERS: [&str; 16]` and `gateway_config::is_protected_request_header(&str) -> bool` (case-insensitive; also every `x-forwarded-*`). `gateway_lua::is_protected` stays, as `pub use gateway_config::is_protected_request_header as is_protected;`, so plugins (V5) and E1b filters share one list (spec §5.4).

- [ ] **Step 1: Write the failing test**

`crates/gateway-config/src/protected.rs` (tests only, Step 3 replaces the file):

```rust
//! Request headers that configuration-driven changes may never touch:
//! framing, routing, identity, credentials and gateway-owned headers. Lua
//! plugins (V5) refuse them today through `gateway_lua::is_protected`, a
//! re-export of `is_protected_request_header`; E1b route filters use the
//! same list, so the two can never disagree.

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_list_and_every_x_forwarded_header_are_protected_in_any_case() {
        for name in PROTECTED_REQUEST_HEADERS {
            assert!(is_protected_request_header(name), "{name}");
            assert!(
                is_protected_request_header(&name.to_ascii_uppercase()),
                "{name}"
            );
        }
        assert!(is_protected_request_header("X-Forwarded-Anything"));
        assert!(!is_protected_request_header("x-forwarded"));
        assert!(!is_protected_request_header("x-api-version"));
    }
}
```

Apply to `crates/gateway-config/src/lib.rs`:

```diff
diff --git a/crates/gateway-config/src/lib.rs b/crates/gateway-config/src/lib.rs
index 96ea0f9..5187323 100644
--- a/crates/gateway-config/src/lib.rs
+++ b/crates/gateway-config/src/lib.rs
@@ -9,6 +9,7 @@ mod duplicate;
 mod error;
 mod model;
 mod parse;
+mod protected;
 mod request;
 mod route;
 mod structure;
@@ -27,5 +28,6 @@ pub use cors::{
 pub use error::{ConfigError, Problem, codes};
 pub use model::*;
 pub use parse::parse_config;
+pub use protected::{PROTECTED_REQUEST_HEADERS, is_protected_request_header};
 pub use request::{RequestMeta, RequestMetaError};
 pub use route::select_route;
```

- [ ] **Step 2: Run the test to verify it fails**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-config protected
```
Expected: compilation fails with `cannot find value `PROTECTED_REQUEST_HEADERS` in this scope`.

- [ ] **Step 3: Implement**

Replace `crates/gateway-config/src/protected.rs` with:

```rust
//! Request headers that configuration-driven changes may never touch:
//! framing, routing, identity, credentials and gateway-owned headers. Lua
//! plugins (V5) refuse them today through `gateway_lua::is_protected`, a
//! re-export of `is_protected_request_header`; E1b route filters use the
//! same list, so the two can never disagree.

/// Every `x-forwarded-*` header is protected too (see
/// `is_protected_request_header`).
pub const PROTECTED_REQUEST_HEADERS: [&str; 16] = [
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
    "expect",
    "authorization",
    "proxy-authorization",
    "cookie",
    "forwarded",
    "x-real-ip",
    "x-request-id",
];

/// True for a request header no plugin or filter may set, add or remove.
/// Case-insensitive.
pub fn is_protected_request_header(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    PROTECTED_REQUEST_HEADERS.contains(&name.as_str()) || name.starts_with("x-forwarded-")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_list_and_every_x_forwarded_header_are_protected_in_any_case() {
        for name in PROTECTED_REQUEST_HEADERS {
            assert!(is_protected_request_header(name), "{name}");
            assert!(
                is_protected_request_header(&name.to_ascii_uppercase()),
                "{name}"
            );
        }
        assert!(is_protected_request_header("X-Forwarded-Anything"));
        assert!(!is_protected_request_header("x-forwarded"));
        assert!(!is_protected_request_header("x-api-version"));
    }
}
```

Apply to `crates/gateway-lua/Cargo.toml`:

```diff
diff --git a/crates/gateway-lua/Cargo.toml b/crates/gateway-lua/Cargo.toml
index 2a4789a..90c9f83 100644
--- a/crates/gateway-lua/Cargo.toml
+++ b/crates/gateway-lua/Cargo.toml
@@ -8,6 +8,7 @@ license.workspace = true
 publish.workspace = true
 
 [dependencies]
+gateway-config.workspace = true
 mlua.workspace = true
 serde.workspace = true
 serde_json.workspace = true
```

Apply to `crates/gateway-lua/src/output.rs`:

```diff
diff --git a/crates/gateway-lua/src/output.rs b/crates/gateway-lua/src/output.rs
index d61d42e..3774dce 100644
--- a/crates/gateway-lua/src/output.rs
+++ b/crates/gateway-lua/src/output.rs
@@ -7,27 +7,10 @@ pub const MAX_VALUE_BYTES: usize = 4096;
 /// Total bytes of names and values across one plugin's mutations.
 pub const MAX_MUTATION_BYTES: usize = 16 * 1024;
 
-/// Headers a plugin may never set, append or remove: framing, routing,
-/// identity, credentials and gateway-owned headers. Every `x-forwarded-*`
-/// header is protected too (see `is_protected`).
-const PROTECTED: [&str; 16] = [
-    "host",
-    "content-length",
-    "transfer-encoding",
-    "connection",
-    "keep-alive",
-    "proxy-connection",
-    "te",
-    "trailer",
-    "upgrade",
-    "expect",
-    "authorization",
-    "proxy-authorization",
-    "cookie",
-    "forwarded",
-    "x-real-ip",
-    "x-request-id",
-];
+/// True for headers a plugin may not touch: the shared list of
+/// `gateway_config::PROTECTED_REQUEST_HEADERS` plus every `x-forwarded-*`
+/// header. E1b route filters refuse the same names.
+pub use gateway_config::is_protected_request_header as is_protected;
 
 #[derive(Debug, Clone, Copy, PartialEq, Eq)]
 pub enum MutationOp {
@@ -61,12 +44,6 @@ pub struct RawMutation {
 #[derive(Debug, Clone, Copy, PartialEq, Eq)]
 pub struct OutputError(pub &'static str);
 
-/// True for headers a plugin may not touch.
-pub fn is_protected(name: &str) -> bool {
-    let name = name.to_ascii_lowercase();
-    PROTECTED.contains(&name.as_str()) || name.starts_with("x-forwarded-")
-}
-
 /// Turns raw mutations into validated ones, refusing the whole output on the
 /// first problem.
 pub fn validate(raw: Vec<RawMutation>) -> Result<Vec<HeaderMutation>, OutputError> {
```

Refresh the lock file without touching the network and check that the only change is the new dependency edge:

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo metadata --format-version 1 --offline >/dev/null
git diff Cargo.lock
```
Expected diff:

```diff
diff --git a/Cargo.lock b/Cargo.lock
index e5470da..06a2bbf 100644
--- a/Cargo.lock
+++ b/Cargo.lock
@@ -634,6 +634,7 @@ dependencies = [
 name = "gateway-lua"
 version = "0.1.0"
 dependencies = [
+ "gateway-config",
  "mlua",
  "serde",
  "serde_json",
```

- [ ] **Step 4: Run the tests to verify they pass**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-config protected
cargo test --locked -p gateway-lua
```
Expected: `the_list_and_every_x_forwarded_header_are_protected_in_any_case` passes; every `gateway-lua` test (including `tests/mutations.rs`, which refuses each protected name) passes unchanged.

- [ ] **Step 5: Format and lint**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: no output from `fmt --check`; clippy ends with `Finished` and no warning.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-config/src/protected.rs \
  crates/gateway-config/src/lib.rs \
  crates/gateway-lua/Cargo.toml \
  crates/gateway-lua/src/output.rs \
  Cargo.lock
git commit -m "refactor(config): one protected request-header list for plugins and filters

gateway-lua re-exports gateway_config::is_protected_request_header, so the
E1b route filters and Lua plugins can never disagree."
```


### Task 3: Telemetry: access-log fields and the three metric families

**Files:**
- Modify: `crates/gateway-telemetry/src/observation.rs` (`peer_ip`, `client_ip_fallback`, `cors`, `CorsOutcome`, `PolicyOutcome::IpDenied`)
- Modify: `crates/gateway-telemetry/src/lib.rs` (export `CorsOutcome`)
- Modify: `crates/gateway-telemetry/src/logs.rs` (fields and test)
- Modify: `crates/gateway-telemetry/src/metrics.rs` (families, `BUILT_IN`, `retain_routes`, render, test)
- Modify: `crates/gateway-runtime/src/proxy.rs` (`logging` fills the new fields; Tasks 4 and 6 replace the placeholders)

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `Observation { .., client_ip /* resolved client */, peer_ip: Option<IpAddr>, client_ip_fallback: Option<&'static str>, cors: Option<CorsOutcome>, .. }`.
  - `gateway_telemetry::CorsOutcome::{Preflight, PreflightDenied, Allowed, OriginNotAllowed}` with `as_str()` = `preflight`, `preflight_denied`, `allowed`, `origin_not_allowed`.
  - `PolicyOutcome::IpDenied` (`as_str()` = `ip_denied`).
  - Access log: `peer_ip` always; `client_ip_fallback` and `cors` only when set; schema stays 1.
  - Metrics: `gatewayd_ip_denied_total{route}` (from `policy == IpDenied`), `gatewayd_cors_preflights_total{route,result}` (`cors == Preflight` → `allowed`, `PreflightDenied` → `denied`), `gatewayd_client_ip_fallbacks_total{listener,reason}` (from `client_ip_fallback`), rendered after `rate_limited_total`; `BUILT_IN` has 21 names; `retain_routes` prunes the two route families.

- [ ] **Step 1: Write the failing tests**

Apply to `crates/gateway-telemetry/src/logs.rs`:

```diff
diff --git a/crates/gateway-telemetry/src/logs.rs b/crates/gateway-telemetry/src/logs.rs
index 640a549..879be32 100644
--- a/crates/gateway-telemetry/src/logs.rs
+++ b/crates/gateway-telemetry/src/logs.rs
@@ -149,6 +156,29 @@ mod tests {
         assert_eq!(line["schema"], 1);
     }
 
+    #[test]
+    fn client_ip_fields_and_cors_are_written_only_when_due() {
+        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
+        assert_eq!(plain["peer_ip"], Value::Null);
+        assert!(plain.get("client_ip_fallback").is_none());
+        assert!(plain.get("cors").is_none());
+        let resolved = Observation {
+            client_ip: Some("203.0.113.7".parse().unwrap()),
+            peer_ip: Some("10.0.0.5".parse().unwrap()),
+            client_ip_fallback: Some("too_many_hops"),
+            cors: Some(crate::observation::CorsOutcome::PreflightDenied),
+            policy: Some(crate::observation::PolicyOutcome::IpDenied),
+            ..obs(Some(403), Some("ip_denied"))
+        };
+        let line = access_line(LogLevel::Info, &resolved).unwrap();
+        assert_eq!(line["schema"], 1);
+        assert_eq!(line["client_ip"], "203.0.113.7");
+        assert_eq!(line["peer_ip"], "10.0.0.5");
+        assert_eq!(line["client_ip_fallback"], "too_many_hops");
+        assert_eq!(line["cors"], "preflight_denied");
+        assert_eq!(line["policy"], "ip_denied");
+    }
+
     #[test]
     fn debug_adds_diagnostics() {
         let line = access_line(LogLevel::Debug, &obs(Some(200), None)).unwrap();
```

Apply to `crates/gateway-telemetry/src/metrics.rs`:

```diff
diff --git a/crates/gateway-telemetry/src/metrics.rs b/crates/gateway-telemetry/src/metrics.rs
index 7898f41..e84d7f5 100644
--- a/crates/gateway-telemetry/src/metrics.rs
+++ b/crates/gateway-telemetry/src/metrics.rs
@@ -1162,6 +1248,57 @@ mod tests {
         ));
     }
 
+    #[test]
+    fn edge_outcomes_have_their_own_families() {
+        let m = Metrics::new("t");
+        m.observe(&Observation {
+            policy: Some(PolicyOutcome::IpDenied),
+            error: Some("ip_denied"),
+            ..obs(Some("api"), 403)
+        });
+        m.observe(&Observation {
+            cors: Some(CorsOutcome::Preflight),
+            ..obs(Some("api"), 204)
+        });
+        m.observe(&Observation {
+            cors: Some(CorsOutcome::PreflightDenied),
+            error: Some("cors_preflight_denied"),
+            ..obs(Some("api"), 403)
+        });
+        // An actual request's CORS result is not a preflight.
+        m.observe(&Observation {
+            cors: Some(CorsOutcome::Allowed),
+            ..obs(Some("api"), 200)
+        });
+        m.observe(&Observation {
+            listener_id: "public",
+            client_ip_fallback: Some("malformed"),
+            ..obs(Some("api"), 200)
+        });
+        let text = m.render();
+        assert!(text.contains("gatewayd_ip_denied_total{route=\"api\"} 1\n"));
+        assert!(
+            text.contains("gatewayd_cors_preflights_total{route=\"api\",result=\"allowed\"} 1\n")
+        );
+        assert!(
+            text.contains("gatewayd_cors_preflights_total{route=\"api\",result=\"denied\"} 1\n")
+        );
+        assert_eq!(text.matches("gatewayd_cors_preflights_total{").count(), 2);
+        assert!(text.contains(
+            "gatewayd_client_ip_fallbacks_total{listener=\"public\",reason=\"malformed\"} 1\n"
+        ));
+        assert!(text.contains(
+            "gatewayd_requests_total{route=\"api\",status_class=\"4xx\",error=\"ip_denied\"} 1"
+        ));
+        // Route families are pruned with the route; listener ids change only
+        // with a restart, so their family is kept.
+        m.retain_routes(&|_| false);
+        let text = m.render();
+        assert!(!text.contains("gatewayd_ip_denied_total{"));
+        assert!(!text.contains("gatewayd_cors_preflights_total{"));
+        assert!(text.contains("gatewayd_client_ip_fallbacks_total{listener=\"public\""));
+    }
+
     #[test]
     fn upstream_responses_are_counted_by_backend_and_class() {
         let m = Metrics::new("t");
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-telemetry
```
Expected: compilation fails (`struct `Observation` has no field named `peer_ip``, unresolved `CorsOutcome`, no variant `IpDenied`).

- [ ] **Step 3: Implement**

Apply to `crates/gateway-telemetry/src/observation.rs`:

```diff
diff --git a/crates/gateway-telemetry/src/observation.rs b/crates/gateway-telemetry/src/observation.rs
index a73fc98..5eea793 100644
--- a/crates/gateway-telemetry/src/observation.rs
+++ b/crates/gateway-telemetry/src/observation.rs
@@ -11,7 +11,18 @@ pub struct Observation<'a> {
     /// `http/1.0`, `http/1.1` or `h2`.
     pub protocol: &'static str,
     pub tls: bool,
+    /// The resolved client (E1a): the TCP peer, or the client a trusted
+    /// proxy reported when the listener configures `client_ip`. Canonical
+    /// (IPv4-mapped addresses written as IPv4).
     pub client_ip: Option<IpAddr>,
+    /// The TCP peer, canonical; `None` for non-IP sockets.
+    pub peer_ip: Option<IpAddr>,
+    /// Why the forwarded chain was not used (`malformed`, `too_many_hops`);
+    /// `client_ip` is then the peer.
+    pub client_ip_fallback: Option<&'static str>,
+    /// CORS result on a route with a `cors` policy, for a request that sent
+    /// an `Origin`.
+    pub cors: Option<CorsOutcome>,
     pub method: &'a str,
     /// The request path without the query (`Uri::path`).
     pub path: &'a str,
@@ -53,6 +64,8 @@ pub enum PolicyOutcome {
         reason: &'static str,
     },
     RateLimited,
+    /// An `ip_access` policy refused the client (403 `ip_denied`).
+    IpDenied,
     /// The policy could not decide (for example JWKS unavailable).
     Unavailable,
 }
@@ -63,6 +76,7 @@ impl PolicyOutcome {
             PolicyOutcome::Allowed => "allowed",
             PolicyOutcome::AuthRejected { .. } => "auth_rejected",
             PolicyOutcome::RateLimited => "rate_limited",
+            PolicyOutcome::IpDenied => "ip_denied",
             PolicyOutcome::Unavailable => "unavailable",
         }
     }
@@ -88,3 +102,27 @@ impl PluginOutcome {
         }
     }
 }
+
+/// CORS result of one request on a route that binds a `cors` policy (E1a).
+#[derive(Debug, Clone, Copy, PartialEq, Eq)]
+pub enum CorsOutcome {
+    /// Preflight answered 204.
+    Preflight,
+    /// Preflight answered 403 `cors_preflight_denied`.
+    PreflightDenied,
+    /// Actual request whose origin is allowed: CORS headers were sent.
+    Allowed,
+    /// Actual request whose origin is not allowed: no CORS headers.
+    OriginNotAllowed,
+}
+
+impl CorsOutcome {
+    pub fn as_str(self) -> &'static str {
+        match self {
+            CorsOutcome::Preflight => "preflight",
+            CorsOutcome::PreflightDenied => "preflight_denied",
+            CorsOutcome::Allowed => "allowed",
+            CorsOutcome::OriginNotAllowed => "origin_not_allowed",
+        }
+    }
+}
```

Apply to `crates/gateway-telemetry/src/lib.rs`:

```diff
diff --git a/crates/gateway-telemetry/src/lib.rs b/crates/gateway-telemetry/src/lib.rs
index 9aef49a..9a76c1c 100644
--- a/crates/gateway-telemetry/src/lib.rs
+++ b/crates/gateway-telemetry/src/lib.rs
@@ -13,6 +13,6 @@ mod server;
 
 pub use logs::{LogLevel, access_line, should_log};
 pub use metrics::{MAX_SERIES, Metrics, OTHER, StreamGuard, UNMATCHED};
-pub use observation::{Observation, PluginOutcome, PolicyOutcome};
+pub use observation::{CorsOutcome, Observation, PluginOutcome, PolicyOutcome};
 pub use redaction::{MAX_LOGGED_PATH_BYTES, log_path};
 pub use server::{METRICS_THREAD, MetricsServer};
```

Apply to `crates/gateway-telemetry/src/logs.rs`:

```diff
diff --git a/crates/gateway-telemetry/src/logs.rs b/crates/gateway-telemetry/src/logs.rs
index 640a549..879be32 100644
--- a/crates/gateway-telemetry/src/logs.rs
+++ b/crates/gateway-telemetry/src/logs.rs
@@ -46,6 +46,7 @@ pub fn access_line(level: LogLevel, obs: &Observation<'_>) -> Option<Value> {
         "protocol": obs.protocol,
         "tls": obs.tls,
         "client_ip": obs.client_ip.map(|ip| ip.to_string()),
+        "peer_ip": obs.peer_ip.map(|ip| ip.to_string()),
         "method": obs.method,
         "path": path,
         "route_id": obs.route_id,
@@ -71,6 +72,12 @@ pub fn access_line(level: LogLevel, obs: &Observation<'_>) -> Option<Value> {
     if obs.retried {
         map.insert("retried".into(), Value::Bool(true));
     }
+    if let Some(reason) = obs.client_ip_fallback {
+        map.insert("client_ip_fallback".into(), Value::from(reason));
+    }
+    if let Some(cors) = obs.cors {
+        map.insert("cors".into(), Value::from(cors.as_str()));
+    }
     if level == LogLevel::Debug {
         map.insert("stream".into(), Value::Bool(obs.stream));
     }
```

Apply to `crates/gateway-telemetry/src/metrics.rs`:

```diff
diff --git a/crates/gateway-telemetry/src/metrics.rs b/crates/gateway-telemetry/src/metrics.rs
index 7898f41..e84d7f5 100644
--- a/crates/gateway-telemetry/src/metrics.rs
+++ b/crates/gateway-telemetry/src/metrics.rs
@@ -9,7 +9,7 @@ use std::sync::atomic::{AtomicI64, Ordering};
 use std::sync::{Arc, Mutex};
 use std::time::Duration;
 
-use crate::observation::{Observation, PluginOutcome, PolicyOutcome};
+use crate::observation::{CorsOutcome, Observation, PluginOutcome, PolicyOutcome};
 use crate::redaction::label_value;
 
 /// Most labelled series kept across all families, a hard bound. New label
@@ -118,6 +118,9 @@ struct Inner {
     retained_generations: Option<u64>,
     auth_rejections: BTreeMap<(String, &'static str), u64>,
     rate_limited: BTreeMap<String, u64>,
+    ip_denied: BTreeMap<String, u64>,
+    cors_preflights: BTreeMap<(String, &'static str), u64>,
+    client_ip_fallbacks: BTreeMap<(String, &'static str), u64>,
     plugin_failures: BTreeMap<(String, &'static str), u64>,
     upstream_ejections: BTreeMap<(String, &'static str), u64>,
     upstream_probes: BTreeMap<(String, &'static str), u64>,
@@ -152,7 +155,7 @@ impl HealthBackends {
 }
 
 /// Family names `render` writes itself (without `PREFIX`).
-const BUILT_IN: [&str; 18] = [
+const BUILT_IN: [&str; 21] = [
     "build_info",
     "requests_total",
     "request_duration_seconds",
@@ -170,6 +173,9 @@ const BUILT_IN: [&str; 18] = [
     "retained_generations",
     "auth_rejections_total",
     "rate_limited_total",
+    "ip_denied_total",
+    "cors_preflights_total",
+    "client_ip_fallbacks_total",
     "plugin_failures_total",
 ];
 
@@ -267,6 +273,14 @@ impl Metrics {
         let backend = backend.map(|(b, time)| (b.to_string(), time));
         let class = status_class(obs.status);
         let error = obs.error.unwrap_or("none");
+        let preflight = match obs.cors {
+            Some(CorsOutcome::Preflight) => Some("allowed"),
+            Some(CorsOutcome::PreflightDenied) => Some("denied"),
+            _ => None,
+        };
+        let fallback = obs
+            .client_ip_fallback
+            .map(|reason| (obs.listener_id.to_string(), reason));
         let other = || OTHER.to_string();
         let mut inner = self.lock();
         let Inner {
@@ -280,6 +294,9 @@ impl Metrics {
             overload,
             auth_rejections,
             rate_limited,
+            ip_denied,
+            cors_preflights,
+            client_ip_fallbacks,
             plugin_failures,
             ..
         } = &mut *inner;
@@ -340,11 +357,34 @@ impl Metrics {
             Some(PolicyOutcome::RateLimited) => {
                 slot(rate_limited, route.clone(), other, series, || 0)
             }
+            Some(PolicyOutcome::IpDenied) => slot(ip_denied, route.clone(), other, series, || 0),
             _ => None,
         };
         if let Some(count) = count {
             *count += 1;
         }
+        if let Some(result) = preflight
+            && let Some(count) = slot(
+                cors_preflights,
+                (route.clone(), result),
+                || (other(), result),
+                series,
+                || 0,
+            )
+        {
+            *count += 1;
+        }
+        if let Some((listener, reason)) = fallback
+            && let Some(count) = slot(
+                client_ip_fallbacks,
+                (listener, reason),
+                || (other(), reason),
+                series,
+                || 0,
+            )
+        {
+            *count += 1;
+        }
         let failure = match obs.plugin {
             Some(PluginOutcome::Failed { code }) => Some(code),
             Some(PluginOutcome::Overloaded) => Some("plugin_overloaded"),
@@ -392,16 +432,22 @@ impl Metrics {
             + inner.request_duration.len()
             + inner.auth_rejections.len()
             + inner.rate_limited.len()
+            + inner.ip_denied.len()
+            + inner.cors_preflights.len()
             + inner.plugin_failures.len();
         inner.requests.retain(|(r, _, _), _| kept(r));
         inner.request_duration.retain(|r, _| kept(r));
         inner.auth_rejections.retain(|(r, _), _| kept(r));
         inner.rate_limited.retain(|r, _| kept(r));
+        inner.ip_denied.retain(|r, _| kept(r));
+        inner.cors_preflights.retain(|(r, _), _| kept(r));
         inner.plugin_failures.retain(|(r, _), _| kept(r));
         let after = inner.requests.len()
             + inner.request_duration.len()
             + inner.auth_rejections.len()
             + inner.rate_limited.len()
+            + inner.ip_denied.len()
+            + inner.cors_preflights.len()
             + inner.plugin_failures.len();
         inner.series -= before - after;
     }
@@ -797,6 +843,46 @@ impl Metrics {
                 .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
                 .collect::<Vec<_>>(),
         );
+        labelled_counters(
+            &mut out,
+            "ip_denied_total",
+            "Requests refused by an ip_access policy, by route.",
+            &inner
+                .ip_denied
+                .iter()
+                .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
+                .collect::<Vec<_>>(),
+        );
+        labelled_counters(
+            &mut out,
+            "cors_preflights_total",
+            "CORS preflights answered by the gateway, by route and result.",
+            &inner
+                .cors_preflights
+                .iter()
+                .map(|((r, result), v)| {
+                    (
+                        format!("route=\"{}\",result=\"{result}\"", label_value(r)),
+                        *v,
+                    )
+                })
+                .collect::<Vec<_>>(),
+        );
+        labelled_counters(
+            &mut out,
+            "client_ip_fallbacks_total",
+            "Requests whose forwarded client chain was not used, by listener and reason.",
+            &inner
+                .client_ip_fallbacks
+                .iter()
+                .map(|((l, reason), v)| {
+                    (
+                        format!("listener=\"{}\",reason=\"{reason}\"", label_value(l)),
+                        *v,
+                    )
+                })
+                .collect::<Vec<_>>(),
+        );
         labelled_counters(
             &mut out,
             "plugin_failures_total",
```

Apply to `crates/gateway-runtime/src/proxy.rs`:

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index 5514ab9..f43e6fa 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -523,6 +523,13 @@ impl ProxyHttp for GatewayProxy {
                 .client_addr()
                 .and_then(|a| a.as_inet())
                 .map(|a| a.ip()),
+            // Until the client is resolved (Task 4), the peer is the client.
+            peer_ip: session
+                .client_addr()
+                .and_then(|a| a.as_inet())
+                .map(|a| a.ip()),
+            client_ip_fallback: None,
+            cors: None,
             method: request.method.as_str(),
             path: request.uri.path(),
             route_id,
```

- [ ] **Step 4: Run the tests to verify they pass**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-telemetry
cargo test --locked -p gateway-runtime --lib
```
Expected: every `test result: ok`, 0 failed; the new tests pass: `client_ip_fields_and_cors_are_written_only_when_due`, `edge_outcomes_have_their_own_families`.

- [ ] **Step 5: Format and lint**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: no output from `fmt --check`; clippy ends with `Finished` and no warning.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-telemetry/src/observation.rs \
  crates/gateway-telemetry/src/lib.rs \
  crates/gateway-telemetry/src/logs.rs \
  crates/gateway-telemetry/src/metrics.rs \
  crates/gateway-runtime/src/proxy.rs
git commit -m "feat(telemetry): peer_ip, client_ip_fallback and cors log fields; edge metric families

ip_denied_total, cors_preflights_total and client_ip_fallbacks_total share
the series budget. The access log stays schema 1."
```


### Task 4: Client IP resolution, the forwarded chain and the resolved rate-limit key

**Files:**
- Create: `crates/gateway-runtime/src/client_ip.rs`
- Modify: `crates/gateway-runtime/src/lib.rs` (`mod client_ip;`)
- Modify: `crates/gateway-runtime/src/proxy.rs` (step 1 of `request_filter`, `RequestCtx::client`, `peer_ip`, `sanitize_forwarding_headers(request, Option<&str>)` and its tests, policy step and log use the resolved client)
- Modify: `crates/gateway-runtime/src/restart.rs` (test: a `client_ip` change is hot)
- Create: `tests/integration/test_client_ip.py`

**Interfaces:**
- Consumes: Task 1 `CompiledListener::client_ip`, `CompiledClientIp`, `ForwardedHeader`, `CidrSet`; Task 3 `Observation::{peer_ip, client_ip_fallback}`.
- Produces:
  - `client_ip::resolve(peer: Option<IpAddr>, config: Option<&CompiledClientIp>, headers: &pingora::http::HMap) -> Resolved`.
  - `Resolved { client: Option<IpAddr>, chain: Vec<IpAddr>, fallback: Option<Fallback>, peer: Option<IpAddr> }` with `forwarded_for(&self) -> Option<String>` (`client, chain…, peer`, or the peer; `chain` holds the client and the trusted entries to its right).
  - `Fallback::{Malformed, TooManyHops}` with `as_str()` = `malformed`, `too_many_hops`.
  - `RequestCtx::client: Option<Resolved>`, set first in `request_filter` from the pinned snapshot's listener; `proxy::peer_ip(&Session) -> Option<IpAddr>` (canonical).
  - `sanitize_forwarding_headers(request: &mut RequestHeader, forwarded_for: Option<&str>) -> Result<()>`.
  - The `client_ip` rate-limit key and `RequestFacts.client_ip` are the resolved client.
  - E2E helpers in `tests/integration/test_client_ip.py`: `TRUSTED`, `edge_config`, `ip_access`, `send`, `log_line`, `sample`, `scrape_until` (Tasks 5 and 6 import them).

- [ ] **Step 1: Write the failing tests**

`crates/gateway-runtime/src/client_ip.rs` (tests only; Step 3 replaces the file):

```rust
//! Client IP resolution (E1 spec §2.5): the TCP peer, or the client a
//! trusted proxy reported in `X-Forwarded-For` or `Forwarded`. Pure: no
//! socket, unit-tested from header maps.

#[cfg(test)]
mod tests {
    use super::{Fallback, Resolved, resolve};
    use gateway_config::{CidrSet, CompiledClientIp, ForwardedHeader};
    use pingora::http::RequestHeader;
    use std::net::IpAddr;

    fn config(header: ForwardedHeader, max_hops: u8) -> CompiledClientIp {
        CompiledClientIp {
            trusted: CidrSet::parse(&["10.0.0.0/8".to_string()]).unwrap(),
            header,
            max_hops,
        }
    }

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    fn run(peer: &str, name: &str, lines: &[&str], max_hops: u8) -> Resolved {
        let header = if name == "forwarded" {
            ForwardedHeader::Forwarded
        } else {
            ForwardedHeader::XForwardedFor
        };
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        for line in lines {
            request.append_header(name.to_string(), *line).unwrap();
        }
        resolve(
            Some(ip(peer)),
            Some(&config(header, max_hops)),
            &request.headers,
        )
    }

    fn xff(peer: &str, value: Option<&str>) -> Resolved {
        run(peer, "x-forwarded-for", value.as_slice(), 2)
    }

    /// Peer, incoming header, client, upstream `x-forwarded-for`, fallback.
    type Row = (
        &'static str,
        Option<&'static str>,
        &'static str,
        &'static str,
        Option<Fallback>,
    );

    /// Every row of the spec §2.5 table.
    #[test]
    fn spec_table() {
        let rows: [Row; 8] = [
            (
                "198.51.100.9",
                Some("1.2.3.4"),
                "198.51.100.9",
                "198.51.100.9",
                None,
            ),
            ("10.0.0.5", None, "10.0.0.5", "10.0.0.5", None),
            (
                "10.0.0.5",
                Some("6.6.6.6, 203.0.113.7"),
                "203.0.113.7",
                "203.0.113.7, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("garbage, 203.0.113.7, 10.0.0.9"),
                "203.0.113.7",
                "203.0.113.7, 10.0.0.9, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("10.1.1.1"),
                "10.1.1.1",
                "10.1.1.1, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("203.0.113.7, 10.0.0.8, 10.0.0.9"),
                "10.0.0.5",
                "10.0.0.5",
                Some(Fallback::TooManyHops),
            ),
            (
                "10.0.0.5",
                Some("203.0.113.7, unknown"),
                "10.0.0.5",
                "10.0.0.5",
                Some(Fallback::Malformed),
            ),
            (
                "::ffff:10.0.0.5",
                Some("[2001:db8::7]:4711"),
                "2001:db8::7",
                "2001:db8::7, 10.0.0.5",
                None,
            ),
        ];
        for (peer, header, client, upstream, fallback) in rows {
            let r = xff(peer, header);
            assert_eq!(r.client, Some(ip(client)), "{peer} {header:?}");
            assert_eq!(
                r.forwarded_for().as_deref(),
                Some(upstream),
                "{peer} {header:?}"
            );
            assert_eq!(r.fallback, fallback, "{peer} {header:?}");
        }
    }

    #[test]
    fn without_client_ip_the_canonical_peer_is_the_client() {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request.append_header("x-forwarded-for", "1.2.3.4").unwrap();
        let r = resolve(Some(ip("::ffff:192.0.2.1")), None, &request.headers);
        assert_eq!(r.client, Some(ip("192.0.2.1")));
        assert_eq!(r.peer, Some(ip("192.0.2.1")));
        assert_eq!(r.forwarded_for().as_deref(), Some("192.0.2.1"));
        let none = resolve(None, None, &request.headers);
        assert_eq!((none.client, none.forwarded_for()), (None, None));
    }

    #[test]
    fn xff_entry_forms() {
        for (value, client) in [
            ("  203.0.113.7  ", "203.0.113.7"),
            ("203.0.113.7:8080", "203.0.113.7"),
            ("2001:db8::7", "2001:db8::7"),
            ("[2001:db8::7]", "2001:db8::7"),
            ("::ffff:203.0.113.7", "203.0.113.7"),
        ] {
            assert_eq!(
                xff("10.0.0.5", Some(value)).client,
                Some(ip(client)),
                "{value}"
            );
        }
        for value in [
            "203.0.113.7,",
            "203.0.113.7:0x50",
            "203.0.113.7:99999",
            "[2001:db8::7",
            "2001:db8::7%eth0",
            "_hidden",
            "203.0.113.7 extra",
        ] {
            assert_eq!(
                xff("10.0.0.5", Some(value)).fallback,
                Some(Fallback::Malformed),
                "{value}"
            );
        }
    }

    #[test]
    fn several_lines_are_one_list_and_empty_values_are_no_header() {
        let r = run(
            "10.0.0.5",
            "x-forwarded-for",
            &["6.6.6.6", "203.0.113.7, 10.0.0.9"],
            2,
        );
        assert_eq!(r.client, Some(ip("203.0.113.7")));
        assert_eq!(r.chain, [ip("203.0.113.7"), ip("10.0.0.9")]);
        let empty = run("10.0.0.5", "x-forwarded-for", &["", " "], 2);
        assert_eq!((empty.client, empty.fallback), (Some(ip("10.0.0.5")), None));
    }

    #[test]
    fn ten_hops_resolve_and_a_huge_garbage_prefix_is_never_parsed() {
        let hops: Vec<String> = (1..=9).map(|i| format!("10.0.0.{i}")).collect();
        let value = format!("203.0.113.7, {}", hops.join(", "));
        let r = run("10.0.0.100", "x-forwarded-for", &[&value], 10);
        assert_eq!(r.client, Some(ip("203.0.113.7")));
        assert_eq!(r.chain.len(), 10);
        let garbage = format!("{}, 203.0.113.7", "x".repeat(60_000));
        let r = run("10.0.0.5", "x-forwarded-for", &[&garbage], 1);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
    }

    #[test]
    fn forwarded_mode() {
        let fwd = |lines: &[&str]| run("10.0.0.5", "forwarded", lines, 2);
        let r = fwd(&["for=6.6.6.6, For=\"[2001:db8::7]:4711\";proto=https"]);
        assert_eq!(r.client, Some(ip("2001:db8::7")));
        let r = fwd(&["for=203.0.113.7;by=10.0.0.5", "for=\"10.0.0.9:80\""]);
        assert_eq!(r.chain, [ip("203.0.113.7"), ip("10.0.0.9")]);
        // A comma inside a quoted-string is not an element boundary.
        let r = fwd(&["for=203.0.113.7;host=\"a,b\""]);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
        for value in [
            "for=unknown",
            "for=_hidden",
            "by=10.0.0.1",
            "for=203.0.113.7;for=203.0.113.8",
            "for=2001:db8::7",
            "for=\"203.0.113.7",
            "for=1.2.3.4, for=\"unterminated",
        ] {
            assert_eq!(fwd(&[value]).fallback, Some(Fallback::Malformed), "{value}");
        }
        // X-Forwarded-For is ignored in Forwarded mode.
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request
            .append_header("x-forwarded-for", "203.0.113.7")
            .unwrap();
        let r = resolve(
            Some(ip("10.0.0.5")),
            Some(&config(ForwardedHeader::Forwarded, 2)),
            &request.headers,
        );
        assert_eq!(r.client, Some(ip("10.0.0.5")));
    }
}
```

Apply to `crates/gateway-runtime/src/lib.rs`:

```diff
diff --git a/crates/gateway-runtime/src/lib.rs b/crates/gateway-runtime/src/lib.rs
index e5e2dc5..51dd28a 100644
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -3,6 +3,7 @@
 
 mod access_log;
 mod capability;
+mod client_ip;
 mod deadline;
 mod events;
 mod generation;
```

Apply to `crates/gateway-runtime/src/proxy.rs`:

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index f43e6fa..c3dd7c7 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -1405,7 +1435,7 @@ mod tests {
             request.append_header(name, value).unwrap();
         }
         request.append_header("x-forwarded-for", "7.7.7.7").unwrap();
-        sanitize_forwarding_headers(&mut request, Some("10.1.2.3".parse().unwrap())).unwrap();
+        sanitize_forwarding_headers(&mut request, Some("10.1.2.3")).unwrap();
         let xff: Vec<_> = request.headers.get_all("x-forwarded-for").iter().collect();
         assert_eq!(xff, ["10.1.2.3"]);
         for name in [
@@ -1427,6 +1457,19 @@ mod tests {
         assert!(request.headers.get("x-forwarded-for").is_none());
     }
 
+    #[test]
+    fn forwarding_headers_carry_a_resolved_chain() {
+        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
+        request
+            .append_header("x-forwarded-for", "6.6.6.6, 203.0.113.7")
+            .unwrap();
+        request.append_header("forwarded", "for=6.6.6.6").unwrap();
+        sanitize_forwarding_headers(&mut request, Some("203.0.113.7, 10.0.0.5")).unwrap();
+        let xff: Vec<_> = request.headers.get_all("x-forwarded-for").iter().collect();
+        assert_eq!(xff, ["203.0.113.7, 10.0.0.5"]);
+        assert!(request.headers.get("forwarded").is_none());
+    }
+
     #[test]
     fn no_healthy_upstream_is_503() {
         let e = Error::explain(
```

Apply to `crates/gateway-runtime/src/restart.rs`:

```diff
diff --git a/crates/gateway-runtime/src/restart.rs b/crates/gateway-runtime/src/restart.rs
index 7b8db2f..50555a9 100644
--- a/crates/gateway-runtime/src/restart.rs
+++ b/crates/gateway-runtime/src/restart.rs
@@ -110,6 +110,16 @@ mod tests {
         assert!(restart_required(&active, &compile(&changed)).is_empty());
     }
 
+    #[test]
+    fn a_listener_client_ip_change_is_hot() {
+        let active = compile(&doc());
+        let mut changed = doc();
+        changed["spec"]["listeners"][0]["client_ip"] =
+            json!({ "trusted_proxies": ["10.0.0.0/8"], "max_hops": 2 });
+        assert!(restart_required(&active, &compile(&changed)).is_empty());
+        assert!(restart_required(&compile(&changed), &active).is_empty());
+    }
+
     #[test]
     fn listener_admin_and_metrics_changes_need_a_restart() {
         let active = compile(&doc());
```

Create `tests/integration/test_client_ip.py`. Its helpers (`TRUSTED`, `edge_config`, `ip_access`, `send`, `log_line`, `sample`, `scrape_until`) are imported by `test_ip_access.py` (Task 5) and `test_cors.py` (Task 6).

```python
"""Listener `client_ip`: the client a trusted proxy reports, fallbacks, and
spoofing (E1a, spec sections 2.5 and 11.1, FR-34).

On loopback the test client is the TCP peer 127.0.0.1. A listener that trusts
127.0.0.0/8 makes the test client a trusted proxy whose X-Forwarded-For (or
Forwarded) simulates remote clients; one that trusts only 192.0.2.0/24 makes
it an untrusted peer."""

from __future__ import annotations

import socket
import time

import httpx
import pytest

from conftest import backend, make_config

HOST = {"host": "api.localhost"}
TRUSTED = {"trusted_proxies": ["127.0.0.0/8"], "max_hops": 2}
UNTRUSTED = {"trusted_proxies": ["192.0.2.0/24"]}


def edge_config(port: int, upstream: str, *, client_ip: dict | None = None,
                policies: list[dict] | None = None, bound: list[str] | None = None) -> dict:
    """`make_config` with the listener's `client_ip` and the route's policies."""
    config = make_config(port, [backend("echo", upstream)])
    if client_ip is not None:
        config["spec"]["listeners"][0]["client_ip"] = client_ip
    config["spec"]["policies"] = policies or []
    config["spec"]["routes"][0]["policy_ids"] = bound or []
    return config


def ip_access(policy_id: str, allow: list[str] | None = None, deny: list[str] | None = None) -> dict:
    policy: dict = {"id": policy_id, "kind": "ip_access"}
    if allow is not None:
        policy["allow"] = allow
    if deny is not None:
        policy["deny"] = deny
    return policy


def send(gw, path: str, headers: list[tuple[str, str]] | None = None) -> httpx.Response:
    """GET `path` with repeated header lines kept in order."""
    with httpx.Client(timeout=10) as c:
        return c.get(f"{gw.url}{path}", headers=[("host", "api.localhost"), *(headers or [])])


def upstream_values(response: httpx.Response, name: str) -> list[str]:
    """Every value of header `name` the echo upstream received."""
    return [v for k, v in response.json()["headers"] if k == name]


def log_line(gw, path: str) -> dict:
    """The access-log line of the request for `path`."""
    lines = gw.access_log(until=lambda entries: any(e["path"] == path for e in entries))
    return next(e for e in lines if e["path"] == path)


def sample(text: str, series: str) -> float | None:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def scrape_until(gw, done, timeout: float = 20.0) -> str:
    deadline = time.monotonic() + timeout
    while True:
        text = gw.metrics()
        if done(text) or time.monotonic() >= deadline:
            return text
        time.sleep(0.05)


def test_trusted_chain_resolves_client(start_gateway, echo, port):
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED))
    r = send(gw, "/api/one", [
        ("x-forwarded-for", "garbage, 203.0.113.7"),
        ("x-forwarded-for", "127.0.0.9"),
        ("forwarded", "for=6.6.6.6"),
        ("x-real-ip", "6.6.6.6"),
    ])
    assert r.status_code == 200
    # The client, the trusted hop to its right, then the peer; entries left of
    # the client are dropped and never parsed.
    assert upstream_values(r, "x-forwarded-for") == ["203.0.113.7, 127.0.0.9, 127.0.0.1"]
    assert upstream_values(r, "forwarded") == []
    assert upstream_values(r, "x-real-ip") == []
    line = log_line(gw, "/api/one")
    assert (line["client_ip"], line["peer_ip"]) == ("203.0.113.7", "127.0.0.1")
    assert "client_ip_fallback" not in line

    # No header from a trusted peer: the peer is the client, no fallback.
    r = send(gw, "/api/two")
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    line = log_line(gw, "/api/two")
    assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
    assert "client_ip_fallback" not in line


def test_forwarded_header_mode(start_gateway, echo, port):
    gw = start_gateway(edge_config(port, echo().address, client_ip={**TRUSTED, "header": "forwarded"}))
    r = send(gw, "/api/fwd", [
        ("forwarded", 'for=6.6.6.6, For="[2001:db8::7]:4711";proto=https'),
        ("x-forwarded-for", "198.51.100.1"),
    ])
    assert r.status_code == 200
    # X-Forwarded-For is ignored in this mode; the upstream never gets Forwarded.
    assert upstream_values(r, "x-forwarded-for") == ["2001:db8::7, 127.0.0.1"]
    assert upstream_values(r, "forwarded") == []
    line = log_line(gw, "/api/fwd")
    assert (line["client_ip"], line["peer_ip"]) == ("2001:db8::7", "127.0.0.1")


def test_too_many_hops_and_malformed_fall_back_and_are_counted(start_gateway, echo, port):
    gw = start_gateway(edge_config(port, echo().address, client_ip={**TRUSTED, "max_hops": 1}))
    hops = send(gw, "/api/hops", [("x-forwarded-for", "203.0.113.7, 127.0.0.9")])
    malformed = send(gw, "/api/bad", [("x-forwarded-for", "203.0.113.7, unknown")])
    for r in (hops, malformed):
        assert r.status_code == 200
        assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    for path, reason in (("/api/hops", "too_many_hops"), ("/api/bad", "malformed")):
        line = log_line(gw, path)
        assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
        assert line["client_ip_fallback"] == reason
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="malformed"}') == 1)
    assert sample(text, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="too_many_hops"}') == 1
    assert sample(text, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="malformed"}') == 1


def test_untrusted_peer_cannot_spoof_xff_into_an_allow_list(start_gateway, echo, port):
    policies = [ip_access("office", allow=["203.0.113.0/24"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=UNTRUSTED, policies=policies, bound=["office"]))
    r = send(gw, "/api/spoof", [("x-forwarded-for", "203.0.113.7"), ("forwarded", "for=203.0.113.7")])
    assert r.status_code == 403
    assert r.json()["code"] == "ip_denied"
    line = log_line(gw, "/api/spoof")
    assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
    assert line["policy"] == "ip_denied" and line["backend_id"] is None

    # The same request from a trusted proxy is admitted: the allow list works.
    gw.write_config(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["office"]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    assert send(gw, "/api/spoof", [("x-forwarded-for", "203.0.113.7")]).status_code == 200


def test_forced_fallback_is_denied_by_allow_lists(start_gateway, echo, port):
    # The trusted proxy's own address is in the allow list, yet a fallback
    # client (the proxy itself) never matches it.
    policies = [ip_access("office", allow=["127.0.0.0/8", "203.0.113.0/24"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["office"]))
    assert send(gw, "/api/ok", [("x-forwarded-for", "203.0.113.7")]).status_code == 200
    for value in ("unknown", "203.0.113.7, _hidden", "203.0.113.7, 127.0.0.8, 127.0.0.9"):
        r = send(gw, "/api/forced", [("x-forwarded-for", value)])
        assert r.status_code == 403, value
        assert r.json()["code"] == "ip_denied", value
    # A deny-only policy still checks a fallback client against deny.
    deny_only = [ip_access("block", deny=["127.0.0.1"])]
    gw.write_config(edge_config(port, echo().address, client_ip=TRUSTED, policies=deny_only, bound=["block"]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    assert send(gw, "/api/forced", [("x-forwarded-for", "unknown")]).status_code == 403
    assert send(gw, "/api/ok", [("x-forwarded-for", "203.0.113.7")]).status_code == 200


def test_spoofed_xff_does_not_change_rate_limit_key_or_identity(start_gateway, echo, port):
    limit = {"id": "ip", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 2, "key": "client_ip"}
    gw = start_gateway(edge_config(port, echo().address, client_ip=UNTRUSTED, policies=[limit], bound=["ip"]))
    # Untrusted peer: every request is keyed by the peer, whatever it claims.
    statuses = []
    for i in range(20):
        statuses.append(send(gw, f"/api/u{i}", [("x-forwarded-for", f"203.0.113.{i + 1}")]).status_code)
        if statuses[-1] == 429:
            break
    assert statuses[-1] == 429, statuses
    line = log_line(gw, "/api/u0")
    assert line["client_ip"] == "127.0.0.1"
    assert line["jwt_policy"] is None  # an IP is never an identity

    # Trusted proxy: each resolved client has its own bucket.
    gw.write_config(edge_config(port, echo().address, client_ip=TRUSTED, policies=[limit], bound=["ip"]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    statuses = []
    for i in range(20):
        statuses.append(send(gw, f"/api/a{i}", [("x-forwarded-for", "203.0.113.7")]).status_code)
        if statuses[-1] == 429:
            break
    assert statuses[-1] == 429, statuses
    assert send(gw, "/api/b", [("x-forwarded-for", "203.0.113.8")]).status_code == 200


def test_dual_stack_listener_normalises_ipv4_mapped_peers(start_gateway, echo, port):
    """On a `[::]` listener the OS reports an IPv4 client as ::ffff:a.b.c.d;
    the gateway logs, keys and forwards it as a.b.c.d (spec section 8.2)."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::", 0))
    except OSError:
        pytest.skip("no IPv6 on this host")
    config = edge_config(port, echo().address)
    config["spec"]["listeners"][0]["address"] = f"[::]:{port}"
    gw = start_gateway(config)
    r = send(gw, "/api/mapped")
    assert upstream_values(r, "x-forwarded-for") == ["127.0.0.1"]
    line = log_line(gw, "/api/mapped")
    assert (line["client_ip"], line["peer_ip"]) == ("127.0.0.1", "127.0.0.1")
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-runtime --lib
```
Expected: compilation fails (`cannot find function `resolve``, mismatched types for `sanitize_forwarding_headers`).

- [ ] **Step 3: Implement**

Replace `crates/gateway-runtime/src/client_ip.rs` with:

```rust
//! Client IP resolution (E1 spec §2.5): the TCP peer, or the client a
//! trusted proxy reported in `X-Forwarded-For` or `Forwarded`. Pure: no
//! socket, unit-tested from header maps.

use std::net::{IpAddr, Ipv6Addr};

use gateway_config::{CompiledClientIp, ForwardedHeader};
use pingora::http::HMap;

/// Why the forwarded chain was not used; the client is then the peer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Fallback {
    /// An examined entry did not parse.
    Malformed,
    /// `max_hops` entries were examined, all trusted, and more remain.
    TooManyHops,
}

impl Fallback {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Fallback::Malformed => "malformed",
            Fallback::TooManyHops => "too_many_hops",
        }
    }
}

/// The resolved client of one request. Every address is canonical
/// (`IpAddr::to_canonical`: IPv4-mapped IPv6 written as IPv4).
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Resolved {
    /// The client; `None` only for non-IP sockets.
    pub client: Option<IpAddr>,
    /// The client and the trusted proxies to its right, left to right, as
    /// read from the header; empty when the client is the peer.
    pub chain: Vec<IpAddr>,
    pub fallback: Option<Fallback>,
    /// The TCP peer.
    pub peer: Option<IpAddr>,
}

impl Resolved {
    fn peer_only(peer: Option<IpAddr>, fallback: Option<Fallback>) -> Self {
        Resolved {
            client: peer,
            chain: Vec::new(),
            fallback,
            peer,
        }
    }

    /// The `x-forwarded-for` value sent upstream: `client, chain…, peer`
    /// when a chain was resolved, else the peer; `None` without a peer IP.
    pub(crate) fn forwarded_for(&self) -> Option<String> {
        let peer = self.peer?;
        let mut out = String::new();
        for ip in self.chain.iter().chain(std::iter::once(&peer)) {
            if !out.is_empty() {
                out.push_str(", ");
            }
            out.push_str(&ip.to_string());
        }
        Some(out)
    }
}

/// Resolves the client of a request from `peer` and, when the listener
/// configures `client_ip` and the peer is trusted, the configured header.
pub(crate) fn resolve(
    peer: Option<IpAddr>,
    config: Option<&CompiledClientIp>,
    headers: &HMap,
) -> Resolved {
    let peer = peer.map(|ip| ip.to_canonical());
    let (Some(peer_ip), Some(config)) = (peer, config) else {
        return Resolved::peer_only(peer, None);
    };
    if !config.trusted.contains(peer_ip) {
        return Resolved::peer_only(peer, None);
    }
    let entries = match config.header {
        ForwardedHeader::XForwardedFor => xff_entries(headers),
        ForwardedHeader::Forwarded => match forwarded_elements(headers) {
            Some(elements) => elements,
            None => return Resolved::peer_only(peer, Some(Fallback::Malformed)),
        },
    };
    // No header, or only empty values: the peer is the client.
    if entries.iter().all(|e| e.iter().all(|b| is_ows(*b))) {
        return Resolved::peer_only(peer, None);
    }
    let parse = match config.header {
        ForwardedHeader::XForwardedFor => parse_xff_entry,
        ForwardedHeader::Forwarded => parse_forwarded_element,
    };
    let mut chain = Vec::new();
    for (examined, entry) in entries.iter().rev().enumerate() {
        if examined == usize::from(config.max_hops) {
            return Resolved::peer_only(peer, Some(Fallback::TooManyHops));
        }
        let Some(ip) = parse(entry) else {
            return Resolved::peer_only(peer, Some(Fallback::Malformed));
        };
        let ip = ip.to_canonical();
        chain.push(ip);
        if !config.trusted.contains(ip) {
            break;
        }
    }
    // The last pushed entry is the first untrusted one, or the leftmost
    // entry when every entry was trusted.
    chain.reverse();
    Resolved {
        client: chain.first().copied(),
        chain,
        fallback: None,
        peer,
    }
}

fn is_ows(b: u8) -> bool {
    b == b' ' || b == b'\t'
}

fn trim_ows(mut s: &[u8]) -> &[u8] {
    while let [first, rest @ ..] = s
        && is_ows(*first)
    {
        s = rest;
    }
    while let [rest @ .., last] = s
        && is_ows(*last)
    {
        s = rest;
    }
    s
}

/// Every `X-Forwarded-For` line joined with `,` in order (RFC 9110 field
/// combination), split into entries. Nothing is parsed here.
fn xff_entries(headers: &HMap) -> Vec<&[u8]> {
    headers
        .get_all("x-forwarded-for")
        .iter()
        .flat_map(|v| v.as_bytes().split(|b| *b == b','))
        .collect()
}

/// An `X-Forwarded-For` entry: an IPv4 or IPv6 literal, `[IPv6]`,
/// `IPv4:port` or `[IPv6]:port`, with optional whitespace around it.
fn parse_xff_entry(entry: &[u8]) -> Option<IpAddr> {
    parse_node(std::str::from_utf8(trim_ows(entry)).ok()?, true)
}

/// A node: `IPv4`, `IPv4:port`, `[IPv6]` or `[IPv6]:port`; with
/// `bare_v6`, an unbracketed IPv6 literal too. The port is dropped.
fn parse_node(node: &str, bare_v6: bool) -> Option<IpAddr> {
    if let Some(rest) = node.strip_prefix('[') {
        let (v6, after) = rest.split_once(']')?;
        if !(after.is_empty() || after.strip_prefix(':').is_some_and(port_ok)) {
            return None;
        }
        return v6.parse::<Ipv6Addr>().ok().map(IpAddr::V6);
    }
    if let Ok(ip) = node.parse::<IpAddr>() {
        return (bare_v6 || ip.is_ipv4()).then_some(ip);
    }
    let (v4, port) = node.split_once(':')?;
    port_ok(port).then_some(())?;
    v4.parse::<std::net::Ipv4Addr>().ok().map(IpAddr::V4)
}

fn port_ok(port: &str) -> bool {
    (1..=5).contains(&port.len())
        && port.bytes().all(|b| b.is_ascii_digit())
        && port.parse::<u16>().is_ok()
}

/// Every `Forwarded` line's elements, in order. The whole value is
/// tokenised to find the element boundaries (a `,` inside a quoted-string
/// is not one); `None` when a quoted-string is unterminated.
fn forwarded_elements(headers: &HMap) -> Option<Vec<&[u8]>> {
    let mut elements = Vec::new();
    for value in headers.get_all("forwarded").iter() {
        let bytes = value.as_bytes();
        let mut start = 0;
        let mut quoted = false;
        let mut escaped = false;
        for (i, b) in bytes.iter().enumerate() {
            if quoted {
                if escaped {
                    escaped = false;
                } else if *b == b'\\' {
                    escaped = true;
                } else if *b == b'"' {
                    quoted = false;
                }
            } else if *b == b'"' {
                quoted = true;
            } else if *b == b',' {
                elements.push(&bytes[start..i]);
                start = i + 1;
            }
        }
        if quoted {
            return None;
        }
        elements.push(&bytes[start..]);
    }
    Some(elements)
}

/// The node of a `Forwarded` element's single `for` parameter (name
/// case-insensitive, value a token or a quoted-string): an IPv4 literal or
/// `[IPv6]`, with an optional port. `unknown`, obfuscated identifiers, a
/// missing or repeated `for` and anything else are `None`.
fn parse_forwarded_element(element: &[u8]) -> Option<IpAddr> {
    let element = std::str::from_utf8(element).ok()?;
    let mut node = None;
    for pair in split_pairs(element)? {
        let pair = pair.trim_matches([' ', '\t']);
        if pair.is_empty() {
            continue;
        }
        let (name, value) = pair.split_once('=')?;
        if !name.eq_ignore_ascii_case("for") {
            continue;
        }
        if node.is_some() {
            return None;
        }
        node = Some(unquote(value)?);
    }
    parse_node(&node?, false)
}

/// Splits an element at `;` outside quoted-strings.
fn split_pairs(element: &str) -> Option<Vec<&str>> {
    let mut pairs = Vec::new();
    let mut start = 0;
    let mut quoted = false;
    let mut escaped = false;
    for (i, c) in element.char_indices() {
        if quoted {
            if escaped {
                escaped = false;
            } else if c == '\\' {
                escaped = true;
            } else if c == '"' {
                quoted = false;
            }
        } else if c == '"' {
            quoted = true;
        } else if c == ';' {
            pairs.push(&element[start..i]);
            start = i + 1;
        }
    }
    pairs.push(&element[start..]);
    Some(pairs)
}

/// A token (visible ASCII, no quote) or a quoted-string, unescaped.
fn unquote(value: &str) -> Option<String> {
    let Some(inner) = value.strip_prefix('"') else {
        let token_ok = !value.is_empty()
            && value
                .bytes()
                .all(|b| b.is_ascii_graphic() && !b"\"(),/:;<=>?@[\\]{}".contains(&b));
        return token_ok.then(|| value.to_string());
    };
    let inner = inner.strip_suffix('"')?;
    let mut out = String::with_capacity(inner.len());
    let mut chars = inner.chars();
    while let Some(c) = chars.next() {
        let c = if c == '\\' { chars.next()? } else { c };
        if !(c == '\t' || c == ' ' || c.is_ascii_graphic()) {
            return None;
        }
        out.push(c);
    }
    Some(out)
}

#[cfg(test)]
mod tests {
    use super::{Fallback, Resolved, resolve};
    use gateway_config::{CidrSet, CompiledClientIp, ForwardedHeader};
    use pingora::http::RequestHeader;
    use std::net::IpAddr;

    fn config(header: ForwardedHeader, max_hops: u8) -> CompiledClientIp {
        CompiledClientIp {
            trusted: CidrSet::parse(&["10.0.0.0/8".to_string()]).unwrap(),
            header,
            max_hops,
        }
    }

    fn ip(s: &str) -> IpAddr {
        s.parse().unwrap()
    }

    fn run(peer: &str, name: &str, lines: &[&str], max_hops: u8) -> Resolved {
        let header = if name == "forwarded" {
            ForwardedHeader::Forwarded
        } else {
            ForwardedHeader::XForwardedFor
        };
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        for line in lines {
            request.append_header(name.to_string(), *line).unwrap();
        }
        resolve(
            Some(ip(peer)),
            Some(&config(header, max_hops)),
            &request.headers,
        )
    }

    fn xff(peer: &str, value: Option<&str>) -> Resolved {
        run(peer, "x-forwarded-for", value.as_slice(), 2)
    }

    /// Peer, incoming header, client, upstream `x-forwarded-for`, fallback.
    type Row = (
        &'static str,
        Option<&'static str>,
        &'static str,
        &'static str,
        Option<Fallback>,
    );

    /// Every row of the spec §2.5 table.
    #[test]
    fn spec_table() {
        let rows: [Row; 8] = [
            (
                "198.51.100.9",
                Some("1.2.3.4"),
                "198.51.100.9",
                "198.51.100.9",
                None,
            ),
            ("10.0.0.5", None, "10.0.0.5", "10.0.0.5", None),
            (
                "10.0.0.5",
                Some("6.6.6.6, 203.0.113.7"),
                "203.0.113.7",
                "203.0.113.7, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("garbage, 203.0.113.7, 10.0.0.9"),
                "203.0.113.7",
                "203.0.113.7, 10.0.0.9, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("10.1.1.1"),
                "10.1.1.1",
                "10.1.1.1, 10.0.0.5",
                None,
            ),
            (
                "10.0.0.5",
                Some("203.0.113.7, 10.0.0.8, 10.0.0.9"),
                "10.0.0.5",
                "10.0.0.5",
                Some(Fallback::TooManyHops),
            ),
            (
                "10.0.0.5",
                Some("203.0.113.7, unknown"),
                "10.0.0.5",
                "10.0.0.5",
                Some(Fallback::Malformed),
            ),
            (
                "::ffff:10.0.0.5",
                Some("[2001:db8::7]:4711"),
                "2001:db8::7",
                "2001:db8::7, 10.0.0.5",
                None,
            ),
        ];
        for (peer, header, client, upstream, fallback) in rows {
            let r = xff(peer, header);
            assert_eq!(r.client, Some(ip(client)), "{peer} {header:?}");
            assert_eq!(
                r.forwarded_for().as_deref(),
                Some(upstream),
                "{peer} {header:?}"
            );
            assert_eq!(r.fallback, fallback, "{peer} {header:?}");
        }
    }

    #[test]
    fn without_client_ip_the_canonical_peer_is_the_client() {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request.append_header("x-forwarded-for", "1.2.3.4").unwrap();
        let r = resolve(Some(ip("::ffff:192.0.2.1")), None, &request.headers);
        assert_eq!(r.client, Some(ip("192.0.2.1")));
        assert_eq!(r.peer, Some(ip("192.0.2.1")));
        assert_eq!(r.forwarded_for().as_deref(), Some("192.0.2.1"));
        let none = resolve(None, None, &request.headers);
        assert_eq!((none.client, none.forwarded_for()), (None, None));
    }

    #[test]
    fn xff_entry_forms() {
        for (value, client) in [
            ("  203.0.113.7  ", "203.0.113.7"),
            ("203.0.113.7:8080", "203.0.113.7"),
            ("2001:db8::7", "2001:db8::7"),
            ("[2001:db8::7]", "2001:db8::7"),
            ("::ffff:203.0.113.7", "203.0.113.7"),
        ] {
            assert_eq!(
                xff("10.0.0.5", Some(value)).client,
                Some(ip(client)),
                "{value}"
            );
        }
        for value in [
            "203.0.113.7,",
            "203.0.113.7:0x50",
            "203.0.113.7:99999",
            "[2001:db8::7",
            "2001:db8::7%eth0",
            "_hidden",
            "203.0.113.7 extra",
        ] {
            assert_eq!(
                xff("10.0.0.5", Some(value)).fallback,
                Some(Fallback::Malformed),
                "{value}"
            );
        }
    }

    #[test]
    fn several_lines_are_one_list_and_empty_values_are_no_header() {
        let r = run(
            "10.0.0.5",
            "x-forwarded-for",
            &["6.6.6.6", "203.0.113.7, 10.0.0.9"],
            2,
        );
        assert_eq!(r.client, Some(ip("203.0.113.7")));
        assert_eq!(r.chain, [ip("203.0.113.7"), ip("10.0.0.9")]);
        let empty = run("10.0.0.5", "x-forwarded-for", &["", " "], 2);
        assert_eq!((empty.client, empty.fallback), (Some(ip("10.0.0.5")), None));
    }

    #[test]
    fn ten_hops_resolve_and_a_huge_garbage_prefix_is_never_parsed() {
        let hops: Vec<String> = (1..=9).map(|i| format!("10.0.0.{i}")).collect();
        let value = format!("203.0.113.7, {}", hops.join(", "));
        let r = run("10.0.0.100", "x-forwarded-for", &[&value], 10);
        assert_eq!(r.client, Some(ip("203.0.113.7")));
        assert_eq!(r.chain.len(), 10);
        let garbage = format!("{}, 203.0.113.7", "x".repeat(60_000));
        let r = run("10.0.0.5", "x-forwarded-for", &[&garbage], 1);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
    }

    #[test]
    fn forwarded_mode() {
        let fwd = |lines: &[&str]| run("10.0.0.5", "forwarded", lines, 2);
        let r = fwd(&["for=6.6.6.6, For=\"[2001:db8::7]:4711\";proto=https"]);
        assert_eq!(r.client, Some(ip("2001:db8::7")));
        let r = fwd(&["for=203.0.113.7;by=10.0.0.5", "for=\"10.0.0.9:80\""]);
        assert_eq!(r.chain, [ip("203.0.113.7"), ip("10.0.0.9")]);
        // A comma inside a quoted-string is not an element boundary.
        let r = fwd(&["for=203.0.113.7;host=\"a,b\""]);
        assert_eq!((r.client, r.fallback), (Some(ip("203.0.113.7")), None));
        for value in [
            "for=unknown",
            "for=_hidden",
            "by=10.0.0.1",
            "for=203.0.113.7;for=203.0.113.8",
            "for=2001:db8::7",
            "for=\"203.0.113.7",
            "for=1.2.3.4, for=\"unterminated",
        ] {
            assert_eq!(fwd(&[value]).fallback, Some(Fallback::Malformed), "{value}");
        }
        // X-Forwarded-For is ignored in Forwarded mode.
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request
            .append_header("x-forwarded-for", "203.0.113.7")
            .unwrap();
        let r = resolve(
            Some(ip("10.0.0.5")),
            Some(&config(ForwardedHeader::Forwarded, 2)),
            &request.headers,
        );
        assert_eq!(r.client, Some(ip("10.0.0.5")));
    }
}
```

Apply to `crates/gateway-runtime/src/proxy.rs`:

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index f43e6fa..c3dd7c7 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -17,6 +17,7 @@ use pingora::{Error, ErrorSource, ErrorType, Result, RetryType};
 use serde_json::json;
 
 use crate::access_log::AccessLog;
+use crate::client_ip::{self, Resolved};
 use crate::deadline::{DEADLINE_EXCEEDED, Deadline};
 use crate::events::{self, Telemetry};
 use crate::health::{self, Cause, HealthTicket, NO_HEALTHY_UPSTREAM, PassiveOutcome};
@@ -64,6 +65,8 @@ pub struct RequestCtx {
     snapshot: Arc<Snapshot>,
     request_id: String,
     started: Instant,
+    /// The resolved client (E1a); set first in `request_filter`.
+    client: Option<Resolved>,
     route_index: Option<usize>,
     backend_id: Option<String>,
     upstream: Option<SocketAddr>,
@@ -118,6 +121,7 @@ impl RequestCtx {
             snapshot,
             request_id: next_request_id(),
             started: Instant::now(),
+            client: None,
             route_index: None,
             backend_id: None,
             upstream: None,
@@ -160,6 +164,23 @@ impl ProxyHttp for GatewayProxy {
     }
 
     async fn request_filter(&self, session: &mut Session, ctx: &mut RequestCtx) -> Result<bool> {
+        // 1. Client IP (E1 spec §2.5), read from the pinned snapshot's
+        // listener so a reload applies to new requests only.
+        let snapshot = Arc::clone(&ctx.snapshot);
+        let listener = snapshot
+            .config()
+            .listeners
+            .iter()
+            .find(|l| l.id == self.listener_id);
+        let resolved = client_ip::resolve(
+            peer_ip(session),
+            listener.and_then(|l| l.client_ip.as_ref()),
+            &session.req_header().headers,
+        );
+        let client = resolved.client;
+        ctx.client = Some(resolved);
+
+        // 2. Admission, header size, dot segments.
         let Some(permit) = admit(&ctx.snapshot, &self.in_flight) else {
             return respond(session, ctx, 503, "overloaded").await;
         };
@@ -179,7 +200,7 @@ impl ProxyHttp for GatewayProxy {
         let Some(meta) = request_meta(session.req_header(), &self.listener_id) else {
             return respond(session, ctx, 400, "bad_request").await;
         };
-        let snapshot = Arc::clone(&ctx.snapshot);
+        // 3. Route match.
         let Some(route) = select_route(snapshot.config(), &meta) else {
             return respond(session, ctx, 404, "no_route").await;
         };
@@ -188,6 +209,8 @@ impl ProxyHttp for GatewayProxy {
             .routes
             .iter()
             .position(|r| std::ptr::eq(r, route));
+
+        // 7. Stream and deadline setup, declared body limit.
         if let Some(route_limit) = route.max_body_bytes {
             ctx.body_limit = ctx.body_limit.min(route_limit);
         }
@@ -219,12 +242,9 @@ impl ProxyHttp for GatewayProxy {
             return respond(session, ctx, 413, "body_too_large").await;
         }
 
-        let client_ip = session
-            .client_addr()
-            .and_then(|a| a.as_inet())
-            .map(|a| a.ip());
+        // 9. JWT, then rate limits; the `client_ip` key is the resolved client.
         ctx.policy_outcome = (!route.policy_ids.is_empty()).then_some(PolicyOutcome::Allowed);
-        match policy_step::enforce(&snapshot, route, session.req_header(), client_ip) {
+        match policy_step::enforce(&snapshot, route, session.req_header(), client) {
             Ok(identity) => ctx.identity = identity,
             Err(rejection) => {
                 ctx.policy_outcome = Some(policy_outcome(&rejection));
@@ -364,11 +384,11 @@ impl ProxyHttp for GatewayProxy {
         upstream_request: &mut RequestHeader,
         ctx: &mut RequestCtx,
     ) -> Result<()> {
-        let peer_ip = session
-            .client_addr()
-            .and_then(|a| a.as_inet())
-            .map(|a| a.ip());
-        sanitize_forwarding_headers(upstream_request, peer_ip)?;
+        let forwarded_for = match &ctx.client {
+            Some(resolved) => resolved.forwarded_for(),
+            None => peer_ip(session).map(|ip| ip.to_string()),
+        };
+        sanitize_forwarding_headers(upstream_request, forwarded_for.as_deref())?;
         plugin_step::apply(upstream_request, &ctx.header_mutations)?;
         upstream_request.insert_header("x-request-id", ctx.request_id.as_str())
     }
@@ -506,6 +526,8 @@ impl ProxyHttp for GatewayProxy {
         let error = ctx.error.or_else(|| e.map(|e| classify(e).1));
         let config = ctx.snapshot.config();
         let route_id = ctx.route_index.map(|i| config.routes[i].id.as_str());
+        let peer = peer_ip(session);
+        let client = ctx.client.as_ref();
         let request = session.req_header();
         let obs = Observation {
             request_id: &ctx.request_id,
@@ -519,16 +541,9 @@ impl ProxyHttp for GatewayProxy {
                 "http/1.1"
             },
             tls: session.digest().is_some_and(|d| d.ssl_digest.is_some()),
-            client_ip: session
-                .client_addr()
-                .and_then(|a| a.as_inet())
-                .map(|a| a.ip()),
-            // Until the client is resolved (Task 4), the peer is the client.
-            peer_ip: session
-                .client_addr()
-                .and_then(|a| a.as_inet())
-                .map(|a| a.ip()),
-            client_ip_fallback: None,
+            client_ip: client.map_or(peer, |c| c.client),
+            peer_ip: peer,
+            client_ip_fallback: client.and_then(|c| c.fallback).map(|f| f.as_str()),
             cors: None,
             method: request.method.as_str(),
             path: request.uri.path(),
@@ -567,6 +582,15 @@ fn policy_outcome(rejection: &Rejection) -> PolicyOutcome {
     }
 }
 
+/// The downstream TCP peer, canonical (IPv4-mapped IPv6 written as IPv4,
+/// E1 spec §2.5); `None` for non-IP sockets.
+fn peer_ip(session: &Session) -> Option<IpAddr> {
+    session
+        .client_addr()
+        .and_then(|a| a.as_inet())
+        .map(|a| a.ip().to_canonical())
+}
+
 /// What `error_while_proxy` knows about a failed try.
 #[derive(Debug, Clone, Copy)]
 struct RetryFacts {
@@ -835,14 +859,20 @@ pub fn classify(e: &Error) -> (u16, &'static str) {
     }
 }
 
-/// Client-supplied forwarding headers are never trusted: they are removed and
-/// `x-forwarded-for` is set to the downstream peer's IP (omitted when unknown).
-fn sanitize_forwarding_headers(request: &mut RequestHeader, peer_ip: Option<IpAddr>) -> Result<()> {
+/// Every forwarding header the client sent is removed, and one
+/// `x-forwarded-for` is set to `forwarded_for` (omitted when `None`, i.e.
+/// the peer is unknown): `client, chain…, peer` when the client was
+/// resolved through a trusted proxy (`client_ip::Resolved::forwarded_for`),
+/// else the peer. Headers from untrusted peers never reach the upstream.
+fn sanitize_forwarding_headers(
+    request: &mut RequestHeader,
+    forwarded_for: Option<&str>,
+) -> Result<()> {
     for name in FORWARDING_HEADERS {
         request.remove_header(name);
     }
-    match peer_ip {
-        Some(ip) => request.insert_header("x-forwarded-for", ip.to_string()),
+    match forwarded_for {
+        Some(value) => request.insert_header("x-forwarded-for", value.to_string()),
         None => Ok(()),
     }
 }
```

- [ ] **Step 4: Run the tests to verify they pass**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-runtime --lib
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_client_ip.py -q -k "not allow_list"
$PY -m pytest tests/integration/test_proxy.py tests/integration/test_policy.py -q
```
Expected: the unit tests pass, including `forwarding_headers_carry_a_resolved_chain`, `a_listener_client_ip_change_is_hot`. E2E: `5 passed, 2 deselected` (the two `allow_list` tests need Task 5); `test_proxy.py` and `test_policy.py` pass unchanged.

- [ ] **Step 5: Format and lint**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: no output from `fmt --check`; clippy ends with `Finished` and no warning.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-runtime/src/client_ip.rs \
  crates/gateway-runtime/src/lib.rs \
  crates/gateway-runtime/src/proxy.rs \
  crates/gateway-runtime/src/restart.rs \
  tests/integration/test_client_ip.py
git commit -m "feat(runtime): resolve the client IP through trusted proxies

Listener client_ip walks X-Forwarded-For or Forwarded right to left; the
upstream gets one x-forwarded-for with the resolved chain; the rate-limit
key and the access log use the resolved client. Peers are always
normalised (IPv4-mapped written as IPv4)."
```


### Task 5: The `ip_access` step (403 `ip_denied`)

**Files:**
- Modify: `crates/gateway-runtime/src/proxy.rs` (`request_filter` step 5)
- Create: `tests/integration/test_ip_access.py`

**Interfaces:**
- Consumes: Task 1 `CompiledRoute::ip_access`, `CompiledIpAccess::admits`; Task 3 `PolicyOutcome::IpDenied`; Task 4 `Resolved::{client, fallback}` and the E2E helpers of `test_client_ip.py`.
- Produces: 403 `{code: "ip_denied", request_id}` with `cache-control: no-store` after route match, before limits, JWT, rate limits and plugins; `policy: "ip_denied"` in the log; `gatewayd_ip_denied_total{route}`.

- [ ] **Step 1: Write the failing tests**

`tests/integration/test_client_ip.py` already holds this task's two `allow_list` tests, deselected in Task 4: `test_untrusted_peer_cannot_spoof_xff_into_an_allow_list` and `test_forced_fallback_is_denied_by_allow_lists`. Do not change them. Since the Task 4 fix wave (owner decisions A and B, spec §8.4 item 9), `test_forced_fallback_is_denied_by_allow_lists` expects 403 `ip_denied` for a forced fallback under an allow list, and under a deny-only policy that does not list the proxy, in both header modes.

Create `tests/integration/test_ip_access.py`:

```python
"""Policy `ip_access`: IPv4 and IPv6, deny precedence, empty allow, and
several policies as an intersection (E1a, spec sections 2.6 and 11.1, FR-34)."""

from __future__ import annotations

import socket

import httpx
import pytest

from test_client_ip import TRUSTED, edge_config, ip_access, log_line, sample, scrape_until, send


def reload_to(gw, config: dict, generation: int) -> None:
    gw.write_config(config)
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == generation, body


def assert_ip_denied(r: httpx.Response) -> None:
    """The 403 `ip_denied` answer: JSON body, no-store, matching request id."""
    assert r.status_code == 403
    assert r.json() == {"code": "ip_denied", "request_id": r.headers["x-request-id"]}
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-type"] == "application/json"


def ipv6_loopback() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
    except OSError:
        return False
    return True


def test_ipv4_allow_and_deny(start_gateway, echo, port):
    upstream = echo().address
    allowed = edge_config(port, upstream, policies=[ip_access("lan", allow=["127.0.0.0/8"])], bound=["lan"])
    gw = start_gateway(allowed)
    r = send(gw, "/api/in")
    assert r.status_code == 200
    line = log_line(gw, "/api/in")
    assert line["policy"] == "allowed" and line["client_ip"] == "127.0.0.1"

    reload_to(gw, edge_config(port, upstream, policies=[ip_access("lan", allow=["192.0.2.0/24"])], bound=["lan"]), 2)
    r = send(gw, "/api/out")
    assert_ip_denied(r)
    line = log_line(gw, "/api/out")
    assert (line["status"], line["error"], line["policy"]) == (403, "ip_denied", "ip_denied")
    # Refused before any upstream was chosen.
    assert line["backend_id"] is None and line["upstream"] is None
    assert line["jwt_policy"] is None
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_ip_denied_total{route="api"}') == 1)
    assert sample(text, 'gatewayd_ip_denied_total{route="api"}') == 1
    assert sample(text, 'gatewayd_requests_total{route="api",status_class="4xx",error="ip_denied"}') == 1

    reload_to(gw, edge_config(port, upstream, policies=[ip_access("lan", deny=["127.0.0.1/32"])], bound=["lan"]), 3)
    assert_ip_denied(send(gw, "/api/denied"))


@pytest.mark.skipif(not ipv6_loopback(), reason="no IPv6 loopback on this host")
def test_ipv6_listener(start_gateway, echo, port):
    config = edge_config(port, echo().address, policies=[ip_access("v6", allow=["::1"])], bound=["v6"])
    config["spec"]["listeners"][0]["address"] = f"[::1]:{port}"
    gw = start_gateway(config)
    url = f"http://[::1]:{port}"
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{url}/api/v6", headers={"host": "api.localhost"})
    assert r.status_code == 200
    assert [v for k, v in r.json()["headers"] if k == "x-forwarded-for"] == ["::1"]
    line = log_line(gw, "/api/v6")
    assert (line["client_ip"], line["peer_ip"]) == ("::1", "::1")

    # 0.0.0.0/0 holds no IPv6 address: an IPv4-only allow list refuses ::1.
    v4_only = edge_config(port, echo().address, policies=[ip_access("v6", allow=["0.0.0.0/0"])], bound=["v6"])
    v4_only["spec"]["listeners"][0]["address"] = f"[::1]:{port}"
    reload_to(gw, v4_only, 2)
    with httpx.Client(timeout=10) as c:
        assert_ip_denied(c.get(f"{url}/api/v6", headers={"host": "api.localhost"}))


def test_deny_wins_over_allow(start_gateway, echo, port):
    policies = [ip_access("lan", allow=["127.0.0.0/8"], deny=["127.0.0.1"])]
    gw = start_gateway(edge_config(port, echo().address, policies=policies, bound=["lan"]))
    assert_ip_denied(send(gw, "/api/x"))

    # Through a trusted proxy: the same range in allow and deny, deny wins.
    policies = [ip_access("office", allow=["203.0.113.0/24"], deny=["203.0.113.66"])]
    reload_to(gw, edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["office"]), 2)
    assert send(gw, "/api/x", [("x-forwarded-for", "203.0.113.65")]).status_code == 200
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "203.0.113.66")]))


def test_empty_allow_admits_everyone_not_denied(start_gateway, echo, port):
    policies = [ip_access("block", deny=["192.0.2.0/24", "2001:db8::/32"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["block"]))
    assert send(gw, "/api/x").status_code == 200
    assert send(gw, "/api/x", [("x-forwarded-for", "203.0.113.7")]).status_code == 200
    assert send(gw, "/api/x", [("x-forwarded-for", "[2001:db9::1]:80")]).status_code == 200
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "192.0.2.5")]))
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "2001:db8::5")]))
    # An IPv4-mapped client is compared as IPv4.
    assert_ip_denied(send(gw, "/api/x", [("x-forwarded-for", "::ffff:192.0.2.5")]))
    # A forced fallback (malformed or too_many_hops) is refused by a
    # deny-only policy too, although the proxy 127.0.0.1 is not denied.
    for value in ("unknown", "192.0.2.5, _hidden", "192.0.2.5, 127.0.0.8, 127.0.0.9"):
        assert_ip_denied(send(gw, "/api/fallback", [("x-forwarded-for", value)]))
    line = log_line(gw, "/api/fallback")
    assert (line["client_ip"], line["client_ip_fallback"], line["policy"]) == ("127.0.0.1", "malformed", "ip_denied")


def test_two_policies_are_an_intersection(start_gateway, echo, port):
    policies = [ip_access("wide", allow=["203.0.113.0/24"]), ip_access("narrow", allow=["203.0.113.0/25"])]
    gw = start_gateway(edge_config(port, echo().address, client_ip=TRUSTED, policies=policies, bound=["wide", "narrow"]))
    assert send(gw, "/api/in", [("x-forwarded-for", "203.0.113.7")]).status_code == 200
    assert_ip_denied(send(gw, "/api/out", [("x-forwarded-for", "203.0.113.200")]))
    assert_ip_denied(send(gw, "/api/out", [("x-forwarded-for", "198.51.100.1")]))
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_ip_access.py tests/integration/test_client_ip.py -q
```
Expected: failures such as `assert 200 == 403` in `test_ipv4_allow_and_deny`, `test_deny_wins_over_allow`, `test_empty_allow_admits_everyone_not_denied`, `test_two_policies_are_an_intersection`, `test_untrusted_peer_cannot_spoof_xff_into_an_allow_list` and `test_forced_fallback_is_denied_by_allow_lists` (the policies parse and compile since Task 1 but nothing enforces them yet).

- [ ] **Step 3: Implement**

Apply to `crates/gateway-runtime/src/proxy.rs`:

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index c3dd7c7..486e737 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -178,6 +178,7 @@ impl ProxyHttp for GatewayProxy {
             &session.req_header().headers,
         );
         let client = resolved.client;
+        let fallback = resolved.fallback.is_some();
         ctx.client = Some(resolved);
 
         // 2. Admission, header size, dot segments.
@@ -210,6 +211,12 @@ impl ProxyHttp for GatewayProxy {
             .iter()
             .position(|r| std::ptr::eq(r, route));
 
+        // 5. ip_access: every bound policy must admit the client (§2.6).
+        if !route.ip_access.iter().all(|p| p.admits(client, fallback)) {
+            ctx.policy_outcome = Some(PolicyOutcome::IpDenied);
+            return respond(session, ctx, 403, "ip_denied").await;
+        }
+
         // 7. Stream and deadline setup, declared body limit.
         if let Some(route_limit) = route.max_body_bytes {
             ctx.body_limit = ctx.body_limit.min(route_limit);
```

- [ ] **Step 4: Run the tests to verify they pass**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-runtime --lib
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_ip_access.py tests/integration/test_client_ip.py -q
$PY -m pytest tests/integration/test_proxy.py tests/integration/test_policy.py -q
```
Expected: `12 passed` for the two edge files (`test_ipv6_listener` is skipped only on a host without IPv6 loopback); `test_proxy.py` and `test_policy.py` pass unchanged.

- [ ] **Step 5: Format and lint**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: no output from `fmt --check`; clippy ends with `Finished` and no warning.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-runtime/src/proxy.rs \
  tests/integration/test_ip_access.py
git commit -m "feat(runtime): enforce ip_access policies with 403 ip_denied

Deny wins, an empty allow list admits everyone not denied, several
policies intersect, and a fallback client is refused by every policy,
deny-only included."
```


### Task 6: CORS in the request path: local preflights, actual responses and gateway errors

**Files:**
- Create: `crates/gateway-runtime/src/cors.rs`
- Modify: `crates/gateway-runtime/src/lib.rs` (`mod cors;`)
- Modify: `crates/gateway-runtime/src/proxy.rs` (preflight route selection, steps 4 and 6, `RequestCtx::{cors, cors_outcome}`, `respond_with` and `response_filter` apply CORS, `respond_preflight`, `declares_body`)
- Create: `tests/integration/test_cors.py`

**Interfaces:**
- Consumes: Task 1 `select_preflight`, `Preflight`, `PreflightDecision`, `single_origin`, `CompiledCors::allow_origin`, `CompiledRoute::cors`; Task 3 `CorsOutcome`; Task 5 step order.
- Produces:
  - `cors::PREFLIGHT_VARY` = `"Origin, Access-Control-Request-Method, Access-Control-Request-Headers"`.
  - `cors::CorsState::{Actual { cors: Arc<CompiledCors>, allow_origin: Option<String> }, Preflight}` with `apply(&self, &mut ResponseHeader) -> Result<()>` (final responses only).
  - `cors::{apply_actual, preflight_headers, merge_vary}`.
  - `RequestCtx::cors: Option<CorsState>`, `RequestCtx::cors_outcome: Option<CorsOutcome>`; every gateway error after route match carries the route's CORS headers (E1b's response header modifier runs before this step).
  - Access log `cors`, metric `gatewayd_cors_preflights_total`.

- [ ] **Step 1: Write the failing tests**

`crates/gateway-runtime/src/cors.rs` (tests only; Step 3 replaces the file):

```rust
//! CORS response headers (E1 spec §3.4): the preflight answer, the headers
//! of actual responses (upstream and gateway-generated) and `Vary` merging.

#[cfg(test)]
mod tests {
    use super::{CorsState, PREFLIGHT_VARY, apply_actual, merge_vary, preflight_headers};
    use gateway_config::{AllowedOrigins, CompiledCors, Method};
    use pingora::http::ResponseHeader;
    use std::sync::Arc;

    fn cors(credentials: bool, expose: &[&str]) -> Arc<CompiledCors> {
        let expose: Vec<String> = expose.iter().map(|s| s.to_string()).collect();
        Arc::new(CompiledCors {
            policy_id: "c".into(),
            origins: AllowedOrigins::List(["https://app.example.com".to_string()].into()),
            methods: vec![Method::GET, Method::POST],
            allow_methods: "GET, POST".into(),
            allow_headers: vec!["authorization".into(), "content-type".into()],
            allow_headers_value: Some("authorization, content-type".into()),
            expose_headers_value: (!expose.is_empty()).then(|| expose.join(", ")),
            credentials,
            max_age: Some(600),
        })
    }

    fn response(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
        let mut r = ResponseHeader::build(status, None).unwrap();
        for (name, value) in headers {
            r.append_header(name.to_string(), *value).unwrap();
        }
        r
    }

    fn get<'a>(r: &'a ResponseHeader, name: &str) -> Vec<&'a str> {
        r.headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap())
            .collect()
    }

    #[test]
    fn vary_is_merged_never_replaced() {
        for (existing, expected) in [
            (vec![], "Origin"),
            (vec!["Accept-Encoding"], "Accept-Encoding, Origin"),
            (vec!["accept-encoding", "origin"], "accept-encoding, origin"),
            (vec!["Accept, ORIGIN"], "Accept, ORIGIN"),
            (vec!["*"], "*"),
        ] {
            let headers: Vec<(&str, &str)> = existing.iter().map(|v| ("vary", *v)).collect();
            let mut r = response(200, &headers);
            merge_vary(&mut r, "Origin").unwrap();
            assert_eq!(get(&r, "vary").join(", "), expected, "{existing:?}");
        }
        let mut r = response(403, &[("vary", "Origin")]);
        merge_vary(&mut r, PREFLIGHT_VARY).unwrap();
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
    }

    #[test]
    fn actual_responses_lose_upstream_cors_headers() {
        let policy = cors(true, &["x-request-id"]);
        let mut r = response(
            200,
            &[
                ("access-control-allow-origin", "*"),
                ("access-control-allow-headers", "x-evil"),
                ("content-type", "text/plain"),
            ],
        );
        apply_actual(&mut r, &policy, Some("https://app.example.com")).unwrap();
        assert_eq!(
            get(&r, "access-control-allow-origin"),
            ["https://app.example.com"]
        );
        assert_eq!(get(&r, "access-control-allow-credentials"), ["true"]);
        assert_eq!(get(&r, "access-control-expose-headers"), ["x-request-id"]);
        assert!(get(&r, "access-control-allow-headers").is_empty());
        assert_eq!(get(&r, "vary"), ["Origin"]);
        assert_eq!(get(&r, "content-type"), ["text/plain"]);

        // A disallowed or absent origin: stripped, no CORS header, Vary kept.
        let mut r = response(200, &[("access-control-allow-origin", "*")]);
        apply_actual(&mut r, &cors(false, &[]), None).unwrap();
        assert!(get(&r, "access-control-allow-origin").is_empty());
        assert_eq!(get(&r, "vary"), ["Origin"]);
    }

    #[test]
    fn interim_responses_are_left_alone() {
        let state = CorsState::Actual {
            cors: cors(false, &[]),
            allow_origin: Some("https://app.example.com".into()),
        };
        let mut r = response(101, &[]);
        state.apply(&mut r).unwrap();
        assert!(r.headers.is_empty());
        let mut r = response(403, &[]);
        CorsState::Preflight.apply(&mut r).unwrap();
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
        assert!(get(&r, "access-control-allow-origin").is_empty());
    }

    #[test]
    fn preflight_headers_send_the_configured_lists() {
        let mut r = response(204, &[]);
        preflight_headers(&mut r, &cors(true, &[]), "https://app.example.com").unwrap();
        assert_eq!(
            get(&r, "access-control-allow-origin"),
            ["https://app.example.com"]
        );
        assert_eq!(get(&r, "access-control-allow-methods"), ["GET, POST"]);
        assert_eq!(
            get(&r, "access-control-allow-headers"),
            ["authorization, content-type"]
        );
        assert_eq!(get(&r, "access-control-allow-credentials"), ["true"]);
        assert_eq!(get(&r, "access-control-max-age"), ["600"]);
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
        assert!(get(&r, "content-length").is_empty());
    }
}
```

Apply to `crates/gateway-runtime/src/lib.rs`:

```diff
diff --git a/crates/gateway-runtime/src/lib.rs b/crates/gateway-runtime/src/lib.rs
index 51dd28a..2f48f19 100644
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -4,6 +4,7 @@
 mod access_log;
 mod capability;
 mod client_ip;
+mod cors;
 mod deadline;
 mod events;
 mod generation;
```

Apply to `crates/gateway-runtime/src/proxy.rs`:

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index 486e737..1eadd8c 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -1039,10 +1136,10 @@ fn next_request_id() -> String {
 #[cfg(test)]
 mod tests {
     use super::{
-        H1_HEAD_READ_CONTEXT, RequestCtx, RetryFacts, admit, classify, failure_outcome,
-        has_dot_segment, head_outcome, is_stream_request, no_response_head_bytes, passive_failure,
-        replayable_request, sanitize_forwarding_headers, stale_reuse_retry, stale_signal,
-        tls_sni_is_valid, upload_unfinished,
+        H1_HEAD_READ_CONTEXT, RequestCtx, RetryFacts, admit, classify, declares_body,
+        failure_outcome, has_dot_segment, head_outcome, is_stream_request, no_response_head_bytes,
+        passive_failure, replayable_request, sanitize_forwarding_headers, stale_reuse_retry,
+        stale_signal, tls_sni_is_valid, upload_unfinished,
     };
     use crate::health::{Cause, PassiveOutcome};
     use crate::limits::InFlight;
@@ -1477,6 +1574,15 @@ mod tests {
         assert!(request.headers.get("forwarded").is_none());
     }
 
+    #[test]
+    fn a_preflight_declares_a_body_by_length_or_transfer_encoding() {
+        assert!(!declares_body(&request(&[])));
+        assert!(!declares_body(&request(&[("content-length", "0")])));
+        assert!(!declares_body(&request(&[("content-length", "00")])));
+        assert!(declares_body(&request(&[("content-length", "5")])));
+        assert!(declares_body(&request(&[("transfer-encoding", "chunked")])));
+    }
+
     #[test]
     fn no_healthy_upstream_is_503() {
         let e = Error::explain(
```

Create `tests/integration/test_cors.py`. Besides the FR-28 tests of spec section 11.1 it settles two items of the spec's section 13 "verify before coding" list: a locally written 204 keeps an HTTP/1.1 keep-alive connection usable (and closes it when the preflight declared a body), and it works on an HTTP/2 (h2c) downstream with a second stream on the same connection. It also checks that an ordinary `OPTIONS` request is forwarded exactly as before E1.

```python
"""Policy `cors`: preflights answered by the gateway, CORS headers on actual
responses and gateway errors, `Vary` (E1a, spec sections 3.4 and 11.1, FR-28)."""

from __future__ import annotations

import socket

import h2.config
import h2.connection
import h2.events
import httpx

from conftest import backend, make_config
from test_client_ip import log_line, sample, scrape_until
from test_policy import jwks, jwt_policy, limit_policy, signing_key, trust, wait_for  # noqa: F401
from upstreams import free_port

APP = "https://app.example.com"
WEB = {
    "id": "web",
    "kind": "cors",
    "allow_origins": [APP, "http://localhost:5173"],
    "allow_methods": ["GET", "POST", "PUT"],
    "allow_headers": ["authorization", "content-type", "x-api-version"],
    "expose_headers": ["x-request-id"],
    "allow_credentials": True,
    "max_age_seconds": 600,
}
PREFLIGHT_VARY = "Origin, Access-Control-Request-Method, Access-Control-Request-Headers"
METHODS = ["GET", "HEAD", "POST", "PUT"]


def route(route_id: str, prefix: str, backend_id: str, policy_ids: list[str], methods: list[str] | None = None) -> dict:
    return {
        "id": route_id,
        "listener_id": "http",
        "hostnames": ["api.localhost"],
        "matches": [{"path": {"type": "PathPrefix", "value": prefix}, "methods": methods or METHODS}],
        "action": {"type": "forward", "backend_refs": [{"backend_id": backend_id, "weight": 1}]},
        "policy_ids": policy_ids,
        "plugin_ids": [],
    }


def cors_config(port: int, upstream: str, *, policies: list[dict] | None = None,
                routes: list[dict] | None = None, backends: list[dict] | None = None, **kwargs) -> dict:
    """One `cors` route `api` on /api (policy WEB), unless `routes` replaces it."""
    config = make_config(port, [backend("echo", upstream), *(backends or [])], **kwargs)
    config["spec"]["policies"] = policies or [WEB]
    config["spec"]["routes"] = routes or [route("api", "/api", "echo", ["web"])]
    return config


def request(gw, method: str, path: str, headers: list[tuple[str, str]] | None = None, **kwargs) -> httpx.Response:
    with httpx.Client(timeout=10) as c:
        return c.request(method, f"{gw.url}{path}", headers=[("host", "api.localhost"), *(headers or [])], **kwargs)


def preflight(gw, path: str, origin: str = APP, method: str = "PUT", request_headers: str | None = None) -> httpx.Response:
    headers = [("origin", origin), ("access-control-request-method", method)]
    if request_headers is not None:
        headers.append(("access-control-request-headers", request_headers))
    return request(gw, "OPTIONS", path, headers)


def cors_headers(r: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in r.headers.items() if k.startswith("access-control-")}


def assert_actual_cors(r: httpx.Response, origin: str = APP) -> None:
    """The headers of an actual response to an allowed origin."""
    assert cors_headers(r) == {
        "access-control-allow-origin": origin,
        "access-control-allow-credentials": "true",
        "access-control-expose-headers": "x-request-id",
    }, dict(r.headers)
    assert r.headers.get_list("vary") == ["Origin"]


def test_preflight_allowed_is_204_and_never_forwarded(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    r = preflight(gw, "/api/pre", request_headers="Content-Type, X-API-Version,,")
    assert r.status_code == 204
    assert r.content == b""
    assert "content-length" not in r.headers
    assert cors_headers(r) == {
        "access-control-allow-origin": APP,
        "access-control-allow-methods": "GET, POST, PUT",
        "access-control-allow-headers": "authorization, content-type, x-api-version",
        "access-control-allow-credentials": "true",
        "access-control-max-age": "600",
    }
    assert r.headers["vary"] == PREFLIGHT_VARY
    assert r.headers["x-request-id"]
    # Origins are compared normalised; the configured origin is answered.
    assert preflight(gw, "/api/pre", origin="HTTPS://App.Example.com:443", method="GET").headers[
        "access-control-allow-origin"] == APP
    line = log_line(gw, "/api/pre")
    assert (line["status"], line["route_id"], line["cors"]) == (204, "api", "preflight")
    # Never forwarded: no backend chosen, no upstream answer.
    assert line["backend_id"] is None and line["upstream"] is None and line["upstream_status"] is None
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_cors_preflights_total{route="api",result="allowed"}') == 2)
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="allowed"}') == 2
    assert 'gatewayd_upstream_responses_total{backend="echo"' not in text


def test_preflight_denied_origin_method_header_is_403_without_cors_headers(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    denied = [
        preflight(gw, "/api/d1", origin="https://evil.example"),
        preflight(gw, "/api/d2", origin="null"),
        preflight(gw, "/api/d3", method="HEAD"),  # a route method the policy does not allow
        preflight(gw, "/api/d4", request_headers="content-type, x-other"),
    ]
    for r in denied:
        assert r.status_code == 403
        assert r.json() == {"code": "cors_preflight_denied", "request_id": r.headers["x-request-id"]}
        assert cors_headers(r) == {}
        assert r.headers["vary"] == PREFLIGHT_VARY
        assert r.headers["cache-control"] == "no-store"
    for path in ("/api/d1", "/api/d2", "/api/d3", "/api/d4"):
        line = log_line(gw, path)
        assert (line["status"], line["error"], line["cors"]) == (403, "cors_preflight_denied", "preflight_denied")
        assert line["backend_id"] is None
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 4)
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 4


def test_credentialed_cors_echoes_the_configured_origin(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    r = request(gw, "GET", "/api/c1", [("origin", "http://LOCALHOST:5173")])
    assert r.status_code == 200
    assert_actual_cors(r, origin="http://localhost:5173")
    assert log_line(gw, "/api/c1")["cors"] == "allowed"
    # A disallowed origin still reaches the upstream, without CORS headers.
    r = request(gw, "GET", "/api/c2", [("origin", "https://evil.example")])
    assert r.status_code == 200 and r.json()["path"] == "/api/c2"
    assert cors_headers(r) == {}
    assert r.headers.get_list("vary") == ["Origin"]
    assert log_line(gw, "/api/c2")["cors"] == "origin_not_allowed"
    # Two Origin values match nothing.
    r = request(gw, "GET", "/api/c3", [("origin", APP), ("origin", APP)])
    assert cors_headers(r) == {}


def test_vary_origin_on_every_response_including_no_origin_and_errors(start_gateway, echo, port):
    config = cors_config(port, echo().address, limits={"max_body_bytes": 1024})
    config["spec"]["routes"].append(route("plain", "/plain", "echo", []))
    gw = start_gateway(config)
    no_origin = request(gw, "GET", "/api/v1")
    assert no_origin.status_code == 200
    assert no_origin.headers.get_list("vary") == ["Origin"]
    assert cors_headers(no_origin) == {}
    assert "cors" not in log_line(gw, "/api/v1")
    error = request(gw, "POST", "/api/v2", [("origin", APP)], content=b"x" * 2048)
    assert error.status_code == 413
    assert_actual_cors(error)
    # No route, so no policy: no CORS header and no Vary.
    unrouted = request(gw, "GET", "/nope", [("origin", APP)])
    assert unrouted.status_code == 404
    assert cors_headers(unrouted) == {} and "vary" not in unrouted.headers
    # A route without cors is untouched.
    plain = request(gw, "GET", "/plain/x", [("origin", APP)])
    assert plain.status_code == 200
    assert cors_headers(plain) == {} and "vary" not in plain.headers


def test_expose_headers_and_max_age(start_gateway, echo, port):
    up = echo().address
    gw = start_gateway(cors_config(port, up))
    r = request(gw, "GET", "/api/e", [("origin", APP)])
    assert r.headers["access-control-expose-headers"] == "x-request-id"
    assert preflight(gw, "/api/e").headers["access-control-max-age"] == "600"
    # Without expose_headers and max_age_seconds neither header is sent.
    bare = {**WEB}
    del bare["expose_headers"], bare["max_age_seconds"], bare["allow_headers"]
    gw.write_config(cors_config(port, up, policies=[bare]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2, body
    r = request(gw, "GET", "/api/e", [("origin", APP)])
    assert "access-control-expose-headers" not in r.headers
    p = preflight(gw, "/api/e")
    assert p.status_code == 204
    assert "access-control-max-age" not in p.headers
    assert "access-control-allow-headers" not in p.headers


def test_gateway_errors_carry_cors_headers(start_gateway, echo, port, jwks, trust, signing_key):
    refused = f"127.0.0.1:{free_port()}"
    sick = backend("sick", f"127.0.0.1:{free_port()}")
    sick["health"] = {"active": {"interval_ms": 1000, "timeout_ms": 500, "unhealthy_threshold": 1}}
    policies = [
        WEB,
        jwt_policy(jwks.url),
        {"id": "block", "kind": "ip_access", "deny": ["127.0.0.0/8"]},
        limit_policy("one", "client_ip", 1, 1),
    ]
    routes = [
        route("auth", "/auth", "echo", ["jwt", "web"]),
        route("deny", "/deny", "echo", ["block", "web"]),
        route("limit", "/limit", "echo", ["one", "web"]),
        route("down", "/down", "refused", ["web"]),
        route("sick", "/sick", "sick", ["web"]),
    ]
    config = cors_config(port, echo().address, policies=policies, routes=routes,
                         backends=[backend("refused", refused), sick], limits={"max_body_bytes": 1024})
    gw = start_gateway(config, env=trust)
    origin = [("origin", APP)]
    token = signing_key.token("alice")
    wait_for(lambda: request(gw, "GET", "/auth/x", [("authorization", f"Bearer {token}")]).status_code == 200)
    sick_answer = wait_for(lambda: (r := request(gw, "GET", "/sick/x", origin)).status_code == 503 and r)

    limit_statuses = [request(gw, "GET", "/limit/x", origin) for _ in range(5)]
    answers = {
        (401, "unauthorized"): request(gw, "GET", "/auth/x", origin),
        (403, "ip_denied"): request(gw, "GET", "/deny/x", origin),
        (413, "body_too_large"): request(gw, "POST", "/auth/x", origin, content=b"x" * 2048),
        (429, "rate_limited"): next(r for r in limit_statuses if r.status_code == 429),
        (502, "upstream_unavailable"): request(gw, "GET", "/down/x", origin),
        (503, "no_healthy_upstream"): sick_answer,
    }
    for (status, code), r in answers.items():
        assert (r.status_code, r.json()["code"]) == (status, code)
        assert_actual_cors(r)
        assert r.headers["cache-control"] == "no-store"
    # A preflight refused by ip_access carries no Access-Control-* header:
    # only the allowed 204 does.
    refused = preflight(gw, "/deny/x", method="GET")
    assert (refused.status_code, refused.json()["code"]) == (403, "ip_denied")
    assert cors_headers(refused) == {}
    assert refused.headers["vary"] == PREFLIGHT_VARY


def test_preflight_does_not_authorise_the_actual_request(start_gateway, echo, port, jwks, trust, signing_key):
    policies = [WEB, jwt_policy(jwks.url), limit_policy("pair", "jwt_subject", 1, 2)]
    routes = [route("api", "/api", "echo", ["jwt", "pair", "web"])]
    gw = start_gateway(cors_config(port, echo().address, policies=policies, routes=routes), env=trust)
    warm = signing_key.token("warmup")
    wait_for(lambda: request(gw, "GET", "/api/w", [("authorization", f"Bearer {warm}")]).status_code == 200)

    for _ in range(20):
        r = preflight(gw, "/api/p", method="GET", request_headers="authorization")
        assert r.status_code == 204
    # The preflight granted nothing: no token is still 401, with CORS headers.
    r = request(gw, "GET", "/api/p", [("origin", APP)])
    assert r.status_code == 401
    assert_actual_cors(r)
    # And it spent no rate-limit token: alice's burst of 2 is intact.
    alice = [("origin", APP), ("authorization", f"Bearer {signing_key.token('alice')}")]
    assert [request(gw, "GET", "/api/p", alice).status_code for _ in range(2)] == [200, 200]


def _read_head(sock: socket.socket, buffer: bytes) -> tuple[bytes, bytes]:
    """Reads one response head; returns (head, the bytes after it)."""
    while b"\r\n\r\n" not in buffer:
        data = sock.recv(65536)
        assert data, f"connection closed after {buffer!r}"
        buffer += data
    head, _, rest = buffer.partition(b"\r\n\r\n")
    return head, rest


def test_a_preflight_keeps_an_http1_connection_alive_unless_it_declared_a_body(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address))
    options = (b"OPTIONS /api/k HTTP/1.1\r\nhost: api.localhost\r\norigin: https://app.example.com\r\n"
               b"access-control-request-method: GET\r\n")
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(options + b"\r\n")
        head, rest = _read_head(s, b"")
        assert head.startswith(b"HTTP/1.1 204"), head
        s.sendall(b"GET /api/k HTTP/1.1\r\nhost: api.localhost\r\n\r\n")
        head, rest = _read_head(s, rest)
        assert head.startswith(b"HTTP/1.1 200"), head
    # With a declared body the gateway answers and closes the connection.
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(options + b"content-length: 5\r\n\r\nhello")
        head, rest = _read_head(s, b"")
        assert head.startswith(b"HTTP/1.1 204"), head
        while (data := s.recv(65536)):
            rest += data
        assert rest == b""


def test_a_preflight_over_h2c_is_answered_and_the_connection_stays_usable(start_gateway, echo, port):
    gw = start_gateway(cors_config(port, echo().address, http2=True))
    conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
    conn.initiate_connection()
    base = [(":scheme", "http"), (":authority", "api.localhost"), (":path", "/api/h2")]
    answers: dict[int, dict] = {}
    with socket.create_connection(("127.0.0.1", gw.port), timeout=10) as s:
        s.sendall(conn.data_to_send())
        for stream_id, headers in (
            (1, [(":method", "OPTIONS"), *base, ("origin", APP), ("access-control-request-method", "PUT")]),
            (3, [(":method", "GET"), *base, ("origin", APP)]),
        ):
            conn.send_headers(stream_id, headers, end_stream=True)
            s.sendall(conn.data_to_send())
            while stream_id not in answers or not answers[stream_id].get("ended"):
                data = s.recv(65536)
                assert data, "connection closed"
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        answers.setdefault(event.stream_id, {})["headers"] = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        answers.setdefault(event.stream_id, {})["ended"] = True
                s.sendall(conn.data_to_send())
    pre, actual = answers[1]["headers"], answers[3]["headers"]
    assert pre[":status"] == "204"
    assert pre["access-control-allow-origin"] == APP and pre["vary"] == PREFLIGHT_VARY
    assert actual[":status"] == "200"
    assert actual["access-control-allow-origin"] == APP


def test_options_without_a_cors_preflight_route_is_forwarded_as_before(start_gateway, echo, port):
    routes = [
        route("plain", "/plain", "echo", [], methods=["GET", "OPTIONS"]),
        route("api", "/api", "echo", ["web"], methods=["GET", "OPTIONS"]),
    ]
    gw = start_gateway(cors_config(port, echo().address, routes=routes))
    # A route without cors: the upstream answers its own preflights.
    r = preflight(gw, "/plain/x", method="GET")
    assert r.status_code == 200 and r.json()["method"] == "OPTIONS"
    assert cors_headers(r) == {}
    # A cors route whose matches do not include the requested method: no
    # preflight route, so the OPTIONS request is an ordinary one, forwarded,
    # and gets the actual-response CORS headers.
    r = preflight(gw, "/api/x", method="PUT")
    assert r.status_code == 200 and r.json()["method"] == "OPTIONS"
    assert_actual_cors(r)
    # OPTIONS without Access-Control-Request-Method is not a preflight either.
    r = request(gw, "OPTIONS", "/api/y", [("origin", APP)])
    assert r.status_code == 200 and r.json()["method"] == "OPTIONS"
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-runtime --lib
```
Expected: compilation fails (`cannot find function `merge_vary``, `cannot find function `declares_body``).

- [ ] **Step 3: Implement**

Replace `crates/gateway-runtime/src/cors.rs` with:

```rust
//! CORS response headers (E1 spec §3.4): the preflight answer, the headers
//! of actual responses (upstream and gateway-generated) and `Vary` merging.

use std::sync::Arc;

use gateway_config::CompiledCors;
use pingora::Result;
use pingora::http::ResponseHeader;

/// `Vary` of every preflight answer, allowed or refused.
pub(crate) const PREFLIGHT_VARY: &str =
    "Origin, Access-Control-Request-Method, Access-Control-Request-Headers";

/// The CORS state of a request whose route binds a `cors` policy.
#[derive(Debug, Clone)]
pub(crate) enum CorsState {
    /// An actual request. `allow_origin` is the `Access-Control-Allow-Origin`
    /// value when the request's origin is allowed.
    Actual {
        cors: Arc<CompiledCors>,
        allow_origin: Option<String>,
    },
    /// A preflight: any answer other than the allowed 204 carries no
    /// `Access-Control-*` header, only `PREFLIGHT_VARY`.
    Preflight,
}

impl CorsState {
    /// Applies the CORS headers to a final response (status ≥ 200) that the
    /// gateway sends for this request; interim responses are left alone.
    pub(crate) fn apply(&self, response: &mut ResponseHeader) -> Result<()> {
        if response.status.as_u16() < 200 {
            return Ok(());
        }
        match self {
            CorsState::Actual { cors, allow_origin } => {
                apply_actual(response, cors, allow_origin.as_deref())
            }
            CorsState::Preflight => merge_vary(response, PREFLIGHT_VARY),
        }
    }
}

/// Removes every `access-control-*` header, sets the allowed-origin headers
/// when `allow_origin` is set, and merges `Origin` into `Vary`.
pub(crate) fn apply_actual(
    response: &mut ResponseHeader,
    cors: &CompiledCors,
    allow_origin: Option<&str>,
) -> Result<()> {
    strip_access_control(response);
    if let Some(origin) = allow_origin {
        response.insert_header("access-control-allow-origin", origin)?;
        if cors.credentials {
            response.insert_header("access-control-allow-credentials", "true")?;
        }
        if let Some(expose) = &cors.expose_headers_value {
            response.insert_header("access-control-expose-headers", expose.as_str())?;
        }
    }
    merge_vary(response, "Origin")
}

/// The headers of an allowed preflight's 204. The configured lists are
/// sent, never the requested ones reflected.
pub(crate) fn preflight_headers(
    response: &mut ResponseHeader,
    cors: &CompiledCors,
    allow_origin: &str,
) -> Result<()> {
    response.insert_header("access-control-allow-origin", allow_origin)?;
    response.insert_header("access-control-allow-methods", cors.allow_methods.as_str())?;
    if let Some(headers) = &cors.allow_headers_value {
        response.insert_header("access-control-allow-headers", headers.as_str())?;
    }
    if cors.credentials {
        response.insert_header("access-control-allow-credentials", "true")?;
    }
    if let Some(max_age) = cors.max_age {
        response.insert_header("access-control-max-age", max_age.to_string())?;
    }
    response.insert_header("vary", PREFLIGHT_VARY)
}

fn strip_access_control(response: &mut ResponseHeader) {
    let names: Vec<String> = response
        .headers
        .keys()
        .map(|n| n.as_str())
        .filter(|n| n.starts_with("access-control-"))
        .map(str::to_string)
        .collect();
    for name in names {
        response.remove_header(&name);
    }
}

/// Merges the comma-separated `names` into `Vary`: each one missing
/// (compared case-insensitively) is appended to the existing value, which
/// is never replaced; `Vary: *` is left alone.
pub(crate) fn merge_vary(response: &mut ResponseHeader, names: &str) -> Result<()> {
    let existing: Vec<String> = response
        .headers
        .get_all("vary")
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(','))
        .map(|item| item.trim().to_string())
        .filter(|item| !item.is_empty())
        .collect();
    if existing.iter().any(|item| item == "*") {
        return Ok(());
    }
    let missing: Vec<&str> = names
        .split(',')
        .map(str::trim)
        .filter(|name| !existing.iter().any(|e| e.eq_ignore_ascii_case(name)))
        .collect();
    if missing.is_empty() {
        return Ok(());
    }
    let merged = existing
        .iter()
        .map(String::as_str)
        .chain(missing)
        .collect::<Vec<_>>()
        .join(", ");
    response.insert_header("vary", merged)
}

#[cfg(test)]
mod tests {
    use super::{CorsState, PREFLIGHT_VARY, apply_actual, merge_vary, preflight_headers};
    use gateway_config::{AllowedOrigins, CompiledCors, Method};
    use pingora::http::ResponseHeader;
    use std::sync::Arc;

    fn cors(credentials: bool, expose: &[&str]) -> Arc<CompiledCors> {
        let expose: Vec<String> = expose.iter().map(|s| s.to_string()).collect();
        Arc::new(CompiledCors {
            policy_id: "c".into(),
            origins: AllowedOrigins::List(["https://app.example.com".to_string()].into()),
            methods: vec![Method::GET, Method::POST],
            allow_methods: "GET, POST".into(),
            allow_headers: vec!["authorization".into(), "content-type".into()],
            allow_headers_value: Some("authorization, content-type".into()),
            expose_headers_value: (!expose.is_empty()).then(|| expose.join(", ")),
            credentials,
            max_age: Some(600),
        })
    }

    fn response(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
        let mut r = ResponseHeader::build(status, None).unwrap();
        for (name, value) in headers {
            r.append_header(name.to_string(), *value).unwrap();
        }
        r
    }

    fn get<'a>(r: &'a ResponseHeader, name: &str) -> Vec<&'a str> {
        r.headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap())
            .collect()
    }

    #[test]
    fn vary_is_merged_never_replaced() {
        for (existing, expected) in [
            (vec![], "Origin"),
            (vec!["Accept-Encoding"], "Accept-Encoding, Origin"),
            (vec!["accept-encoding", "origin"], "accept-encoding, origin"),
            (vec!["Accept, ORIGIN"], "Accept, ORIGIN"),
            (vec!["*"], "*"),
        ] {
            let headers: Vec<(&str, &str)> = existing.iter().map(|v| ("vary", *v)).collect();
            let mut r = response(200, &headers);
            merge_vary(&mut r, "Origin").unwrap();
            assert_eq!(get(&r, "vary").join(", "), expected, "{existing:?}");
        }
        let mut r = response(403, &[("vary", "Origin")]);
        merge_vary(&mut r, PREFLIGHT_VARY).unwrap();
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
    }

    #[test]
    fn actual_responses_lose_upstream_cors_headers() {
        let policy = cors(true, &["x-request-id"]);
        let mut r = response(
            200,
            &[
                ("access-control-allow-origin", "*"),
                ("access-control-allow-headers", "x-evil"),
                ("content-type", "text/plain"),
            ],
        );
        apply_actual(&mut r, &policy, Some("https://app.example.com")).unwrap();
        assert_eq!(
            get(&r, "access-control-allow-origin"),
            ["https://app.example.com"]
        );
        assert_eq!(get(&r, "access-control-allow-credentials"), ["true"]);
        assert_eq!(get(&r, "access-control-expose-headers"), ["x-request-id"]);
        assert!(get(&r, "access-control-allow-headers").is_empty());
        assert_eq!(get(&r, "vary"), ["Origin"]);
        assert_eq!(get(&r, "content-type"), ["text/plain"]);

        // A disallowed or absent origin: stripped, no CORS header, Vary kept.
        let mut r = response(200, &[("access-control-allow-origin", "*")]);
        apply_actual(&mut r, &cors(false, &[]), None).unwrap();
        assert!(get(&r, "access-control-allow-origin").is_empty());
        assert_eq!(get(&r, "vary"), ["Origin"]);
    }

    #[test]
    fn interim_responses_are_left_alone() {
        let state = CorsState::Actual {
            cors: cors(false, &[]),
            allow_origin: Some("https://app.example.com".into()),
        };
        let mut r = response(101, &[]);
        state.apply(&mut r).unwrap();
        assert!(r.headers.is_empty());
        let mut r = response(403, &[]);
        CorsState::Preflight.apply(&mut r).unwrap();
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
        assert!(get(&r, "access-control-allow-origin").is_empty());
    }

    #[test]
    fn preflight_headers_send_the_configured_lists() {
        let mut r = response(204, &[]);
        preflight_headers(&mut r, &cors(true, &[]), "https://app.example.com").unwrap();
        assert_eq!(
            get(&r, "access-control-allow-origin"),
            ["https://app.example.com"]
        );
        assert_eq!(get(&r, "access-control-allow-methods"), ["GET, POST"]);
        assert_eq!(
            get(&r, "access-control-allow-headers"),
            ["authorization, content-type"]
        );
        assert_eq!(get(&r, "access-control-allow-credentials"), ["true"]);
        assert_eq!(get(&r, "access-control-max-age"), ["600"]);
        assert_eq!(get(&r, "vary"), [PREFLIGHT_VARY]);
        assert!(get(&r, "content-length").is_empty());
    }
}
```

Apply to `crates/gateway-runtime/src/proxy.rs`:

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index 486e737..1eadd8c 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -6,9 +6,13 @@ use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
 
 use async_trait::async_trait;
 use bytes::Bytes;
-use gateway_config::{BackendProtocol, RequestMeta, select_route};
+use gateway_config::{
+    BackendProtocol, PreflightDecision, RequestMeta, select_preflight, select_route, single_origin,
+};
 use gateway_policy::{Identity, Rejection};
-use gateway_telemetry::{Observation, PluginOutcome, PolicyOutcome, StreamGuard, access_line};
+use gateway_telemetry::{
+    CorsOutcome, Observation, PluginOutcome, PolicyOutcome, StreamGuard, access_line,
+};
 use pingora::http::{RequestHeader, ResponseHeader};
 use pingora::protocols::{ALPN, Digest};
 use pingora::proxy::{FailToProxy, ProxyHttp, Session};
@@ -18,6 +22,7 @@ use serde_json::json;
 
 use crate::access_log::AccessLog;
 use crate::client_ip::{self, Resolved};
+use crate::cors::{self, CorsState};
 use crate::deadline::{DEADLINE_EXCEEDED, Deadline};
 use crate::events::{self, Telemetry};
 use crate::health::{self, Cause, HealthTicket, NO_HEALTHY_UPSTREAM, PassiveOutcome};
@@ -68,6 +73,11 @@ pub struct RequestCtx {
     /// The resolved client (E1a); set first in `request_filter`.
     client: Option<Resolved>,
     route_index: Option<usize>,
+    /// CORS headers owed by every final response; `None` when the route
+    /// binds no `cors` policy or no route matched yet.
+    cors: Option<CorsState>,
+    /// The `cors` access-log field.
+    cors_outcome: Option<CorsOutcome>,
     backend_id: Option<String>,
     upstream: Option<SocketAddr>,
     /// Gateway error code for the access log; `None` when the upstream answered.
@@ -123,6 +133,8 @@ impl RequestCtx {
             started: Instant::now(),
             client: None,
             route_index: None,
+            cors: None,
+            cors_outcome: None,
             backend_id: None,
             upstream: None,
             error: None,
@@ -201,8 +213,14 @@ impl ProxyHttp for GatewayProxy {
         let Some(meta) = request_meta(session.req_header(), &self.listener_id) else {
             return respond(session, ctx, 400, "bad_request").await;
         };
-        // 3. Route match.
-        let Some(route) = select_route(snapshot.config(), &meta) else {
+        // 3. Route match; a CORS preflight is routed with its
+        // Access-Control-Request-Method (§3.4).
+        let preflight = select_preflight(snapshot.config(), &meta);
+        let route = match &preflight {
+            Some(preflight) => Some(preflight.route),
+            None => select_route(snapshot.config(), &meta),
+        };
+        let Some(route) = route else {
             return respond(session, ctx, 404, "no_route").await;
         };
         ctx.route_index = snapshot
@@ -211,12 +229,51 @@ impl ProxyHttp for GatewayProxy {
             .iter()
             .position(|r| std::ptr::eq(r, route));
 
+        // 4. The CORS decision of an actual request (pure; no response yet).
+        if preflight.is_some() {
+            ctx.cors = Some(CorsState::Preflight);
+        } else if let Some(policy) = &route.cors {
+            let origin = single_origin(
+                session
+                    .req_header()
+                    .headers
+                    .get_all("origin")
+                    .iter()
+                    .filter_map(|v| v.to_str().ok()),
+            );
+            let has_origin = session.req_header().headers.contains_key("origin");
+            let allow_origin = policy.allow_origin(origin);
+            ctx.cors_outcome = has_origin.then_some(if allow_origin.is_some() {
+                CorsOutcome::Allowed
+            } else {
+                CorsOutcome::OriginNotAllowed
+            });
+            ctx.cors = Some(CorsState::Actual {
+                cors: Arc::clone(policy),
+                allow_origin,
+            });
+        }
+
         // 5. ip_access: every bound policy must admit the client (§2.6).
         if !route.ip_access.iter().all(|p| p.admits(client, fallback)) {
             ctx.policy_outcome = Some(PolicyOutcome::IpDenied);
             return respond(session, ctx, 403, "ip_denied").await;
         }
 
+        // 6. The preflight answer: never forwarded, nothing else runs.
+        if let Some(preflight) = preflight {
+            return match preflight.decision {
+                PreflightDecision::Allowed { allow_origin } => {
+                    ctx.cors_outcome = Some(CorsOutcome::Preflight);
+                    respond_preflight(session, ctx, preflight.cors, &allow_origin).await
+                }
+                PreflightDecision::Denied(_) => {
+                    ctx.cors_outcome = Some(CorsOutcome::PreflightDenied);
+                    respond(session, ctx, 403, "cors_preflight_denied").await
+                }
+            };
+        }
+
         // 7. Stream and deadline setup, declared body limit.
         if let Some(route_limit) = route.max_body_bytes {
             ctx.body_limit = ctx.body_limit.min(route_limit);
@@ -429,6 +486,9 @@ impl ProxyHttp for GatewayProxy {
     ) -> Result<()> {
         // Last moment a deadline can still become a 504 for the client.
         ctx.deadline.check()?;
+        if let Some(state) = &ctx.cors {
+            state.apply(response)?;
+        }
         response.insert_header("x-request-id", ctx.request_id.as_str())
     }
 
@@ -551,7 +611,7 @@ impl ProxyHttp for GatewayProxy {
             client_ip: client.map_or(peer, |c| c.client),
             peer_ip: peer,
             client_ip_fallback: client.and_then(|c| c.fallback).map(|f| f.as_str()),
-            cors: None,
+            cors: ctx.cors_outcome,
             method: request.method.as_str(),
             path: request.uri.path(),
             route_id,
@@ -953,6 +1013,11 @@ async fn respond_with(
     for (name, value) in headers {
         response.insert_header(*name, value.as_str())?;
     }
+    // Every gateway error after route match carries the route's CORS
+    // headers (E1 spec §3.4).
+    if let Some(state) = &ctx.cors {
+        state.apply(&mut response)?;
+    }
     // The request body may be unread; never reuse the connection.
     session.set_keepalive(None);
     session
@@ -964,6 +1029,38 @@ async fn respond_with(
     Ok(true)
 }
 
+/// Answers an allowed CORS preflight: 204 with the configured CORS headers,
+/// no body and no `content-length` (RFC 9110 §8.6). The connection is kept
+/// alive only when the preflight declared no body.
+async fn respond_preflight(
+    session: &mut Session,
+    ctx: &mut RequestCtx,
+    policy: &gateway_config::CompiledCors,
+    allow_origin: &str,
+) -> Result<bool> {
+    let mut response = ResponseHeader::build(204, Some(7))?;
+    cors::preflight_headers(&mut response, policy, allow_origin)?;
+    response.insert_header("x-request-id", ctx.request_id.as_str())?;
+    if declares_body(session.req_header()) {
+        session.set_keepalive(None);
+    }
+    session
+        .write_response_header(Box::new(response), true)
+        .await?;
+    Ok(true)
+}
+
+/// True when the request declares a body: any `transfer-encoding`, or a
+/// `content-length` other than 0.
+fn declares_body(request: &RequestHeader) -> bool {
+    let headers = &request.headers;
+    headers.contains_key("transfer-encoding")
+        || headers
+            .get_all("content-length")
+            .iter()
+            .any(|v| v.as_bytes().iter().any(|b| *b != b'0'))
+}
+
 /// True when the request asks for a long-lived stream: a WebSocket upgrade
 /// (`Upgrade: websocket`), a gRPC call (`content-type: application/grpc*`)
 /// or an SSE subscription (`Accept: text/event-stream`). Decided from the
```

- [ ] **Step 4: Run the tests to verify they pass**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gateway-runtime --lib
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_cors.py tests/integration/test_ip_access.py tests/integration/test_client_ip.py -q
$PY -m pytest tests/integration/test_proxy.py tests/integration/test_policy.py tests/integration/test_upstream_retry.py -q
```
Expected: the unit tests pass, including `a_preflight_declares_a_body_by_length_or_transfer_encoding`. E2E: `22 passed` for the three edge files; `test_proxy.py`, `test_policy.py` and `test_upstream_retry.py` pass unchanged.

- [ ] **Step 5: Format and lint**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: no output from `fmt --check`; clippy ends with `Finished` and no warning.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-runtime/src/cors.rs \
  crates/gateway-runtime/src/lib.rs \
  crates/gateway-runtime/src/proxy.rs \
  tests/integration/test_cors.py
git commit -m "feat(runtime): answer CORS preflights locally and add CORS headers to every response

A preflight is routed with its Access-Control-Request-Method and answered
204 or 403 cors_preflight_denied after ip_access, never forwarded. Actual
responses, gateway errors included, lose upstream Access-Control-* headers,
get the configured ones for an allowed origin and merge Origin into Vary."
```


### Task 7: `gatewayd`: capabilities and the explain preflight decision

**Files:**
- Modify: `apps/gatewayd/src/serve.rs` (`CAPABILITIES`, 15 names)
- Modify: `apps/gatewayd/src/explain.rs` (`cors_preflight`)
- Modify: `apps/gatewayd/tests/config_cli.rs`, `apps/gatewayd/tests/admin_cli.rs`

**Interfaces:**
- Consumes: Task 1 `select_preflight`, `PreflightDecision`, `PreflightDenial::as_str`, `examples/standalone/gateway-edge.json`.
- Produces:
  - `/v1/status` `capabilities` ends with `"client_ip", "ip_access", "cors"` (see "C2 and capability names" for the merge with `managed`).
  - `gatewayd explain --output json`: for a preflight whose ACRM-selected route binds `cors`, the object gains `"cors_preflight": {"policy_id": string, "status": 204 | 403, "reason": null | "origin_not_allowed" | "method_not_allowed" | "headers_not_allowed"}`; otherwise the key is absent. `evaluation_scope` stays `static-routing-only`. Text output adds `CORS preflight answered by the gateway: 204 (policy `…`)` or `CORS preflight refused: 403, origin not allowed (policy `…`)`.

- [ ] **Step 1: Write the failing tests**

Apply to `apps/gatewayd/tests/config_cli.rs`:

```diff
diff --git a/apps/gatewayd/tests/config_cli.rs b/apps/gatewayd/tests/config_cli.rs
index 281c406..06a228e 100644
--- a/apps/gatewayd/tests/config_cli.rs
+++ b/apps/gatewayd/tests/config_cli.rs
@@ -210,6 +210,105 @@ fn explain_text_states_scope() {
     );
 }
 
+#[test]
+fn check_accepts_the_edge_example() {
+    let out = gatewayd(&[
+        "check",
+        "--config",
+        &example("gateway-edge.json"),
+        "--output",
+        "json",
+    ]);
+    assert_eq!(
+        out.status.code(),
+        Some(0),
+        "{}",
+        String::from_utf8_lossy(&out.stdout)
+    );
+    assert_eq!(stdout_json(&out)["name"], "standalone-edge");
+}
+
+fn explain_edge(method: &str, headers: &[&str]) -> Value {
+    let config = example("gateway-edge.json");
+    let mut args = vec![
+        "explain",
+        "--config",
+        &config,
+        "--host",
+        "api.localhost",
+        "--method",
+        method,
+        "--path",
+        "/api/orders",
+        "--output",
+        "json",
+    ];
+    for header in headers {
+        args.extend(["--header", header]);
+    }
+    let out = gatewayd(&args);
+    assert_eq!(out.status.code(), Some(0));
+    stdout_json(&out)
+}
+
+#[test]
+fn explain_answers_a_cors_preflight_like_the_runtime() {
+    let allowed = explain_edge(
+        "OPTIONS",
+        &[
+            "Origin: https://app.example.com",
+            "Access-Control-Request-Method: DELETE",
+            "Access-Control-Request-Headers: Content-Type, Authorization",
+        ],
+    );
+    assert_eq!(allowed["route_id"], "echo-route");
+    assert_eq!(
+        allowed["cors_preflight"],
+        json!({ "policy_id": "web-app", "status": 204, "reason": null })
+    );
+    assert_eq!(allowed["evaluation_scope"], "static-routing-only");
+    for (headers, reason) in [
+        (
+            [
+                "Origin: https://evil.example",
+                "Access-Control-Request-Method: GET",
+            ],
+            "origin_not_allowed",
+        ),
+        (
+            [
+                "Origin: https://app.example.com",
+                "Access-Control-Request-Headers: x-other",
+            ],
+            "headers_not_allowed",
+        ),
+    ] {
+        let mut all = headers.to_vec();
+        if !all
+            .iter()
+            .any(|h| h.starts_with("Access-Control-Request-Method"))
+        {
+            all.push("Access-Control-Request-Method: POST");
+        }
+        let denied = explain_edge("OPTIONS", &all);
+        assert_eq!(denied["cors_preflight"]["status"], 403, "{headers:?}");
+        assert_eq!(denied["cors_preflight"]["reason"], reason, "{headers:?}");
+    }
+    // ACRM routes the preflight: PATCH matches no route, so the request is
+    // an ordinary OPTIONS request, which matches none either.
+    let unrouted = explain_edge(
+        "OPTIONS",
+        &[
+            "Origin: https://app.example.com",
+            "Access-Control-Request-Method: PATCH",
+        ],
+    );
+    assert_eq!(unrouted["matched"], false);
+    assert!(unrouted.get("cors_preflight").is_none());
+    // Not a preflight: no key.
+    assert!(explain_edge("GET", &[]).get("cors_preflight").is_none());
+}
+
 #[test]
 fn explain_rejects_bad_request_description() {
     let config = example("gateway.json");
```

Apply to `apps/gatewayd/tests/admin_cli.rs`:

```diff
diff --git a/apps/gatewayd/tests/admin_cli.rs b/apps/gatewayd/tests/admin_cli.rs
index 3c3e485..ee224c5 100644
--- a/apps/gatewayd/tests/admin_cli.rs
+++ b/apps/gatewayd/tests/admin_cli.rs
@@ -155,6 +155,15 @@ fn reload_and_status_report_generations_and_exit_codes() {
     let status = run(&["status", "--socket", socket, "--output", "json"]);
     let body: Value = serde_json::from_slice(&status.stdout).unwrap();
     assert_eq!(body["generation"], 2);
+    let capabilities: Vec<&str> = body["capabilities"]
+        .as_array()
+        .unwrap()
+        .iter()
+        .filter_map(Value::as_str)
+        .collect();
+    for name in ["client_ip", "ip_access", "cors"] {
+        assert!(capabilities.contains(&name), "{name} in {capabilities:?}");
+    }
     assert_eq!(body["last_reload"]["result"], "invalid");
 }
 
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gatewayd --test config_cli --test admin_cli
```
Expected: `explain_answers_a_cors_preflight_like_the_runtime` fails (`cors_preflight` is null) and `reload_and_status_report_generations_and_exit_codes` fails with `client_ip in [...]`.

- [ ] **Step 3: Implement**

Apply to `apps/gatewayd/src/serve.rs`:

```diff
diff --git a/apps/gatewayd/src/serve.rs b/apps/gatewayd/src/serve.rs
index 9572df4..7fa852b 100644
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -27,7 +27,7 @@ const SIGNAL_UNAVAILABLE: &str = "SIGNAL_UNAVAILABLE";
 const HEALTH_UNAVAILABLE: &str = "HEALTH_UNAVAILABLE";
 
 /// Capabilities `/v1/status` lists as enforced.
-const CAPABILITIES: [&str; 12] = [
+const CAPABILITIES: [&str; 15] = [
     "routing",
     "https_listeners",
     "upstream_tls",
@@ -40,6 +40,9 @@ const CAPABILITIES: [&str; 12] = [
     "log_level",
     "total_deadline",
     "upstream_health",
+    "client_ip",
+    "ip_access",
+    "cors",
 ];
 
 /// Access log queue length; entries beyond it are dropped and counted.
```

Apply to `apps/gatewayd/src/explain.rs`:

```diff
diff --git a/apps/gatewayd/src/explain.rs b/apps/gatewayd/src/explain.rs
index c15f270..f1a5196 100644
--- a/apps/gatewayd/src/explain.rs
+++ b/apps/gatewayd/src/explain.rs
@@ -1,4 +1,4 @@
-use gateway_config::{Problem, RequestMeta, select_route};
+use gateway_config::{PreflightDecision, Problem, RequestMeta, select_preflight, select_route};
 use serde_json::{Value, json};
 
 use crate::cli::{ExplainArgs, Output};
@@ -30,10 +30,25 @@ pub fn run(args: &ExplainArgs) -> u8 {
         return exit::USAGE;
     }
 
-    let route = select_route(&config, &request);
+    // A CORS preflight is routed with its Access-Control-Request-Method,
+    // exactly as at runtime (E1 spec §3.4); anything else as given.
+    let preflight = select_preflight(&config, &request);
+    let route = match &preflight {
+        Some(preflight) => Some(preflight.route),
+        None => select_route(&config, &request),
+    };
+    let cors_preflight = preflight.as_ref().map(|p| match &p.decision {
+        PreflightDecision::Allowed { .. } => json!({
+            "policy_id": p.cors.policy_id, "status": 204, "reason": Value::Null,
+        }),
+        PreflightDecision::Denied(denial) => json!({
+            "policy_id": p.cors.policy_id, "status": 403, "reason": denial.as_str(),
+        }),
+    });
     match args.output {
         Output::Json => output::json(&match route {
-            Some(route) => json!({
+            Some(route) => {
+                let mut body = json!({
                 "matched": true,
                 "evaluation_scope": "static-routing-only",
                 "listener_id": route.listener_id,
@@ -47,7 +62,12 @@ pub fn run(args: &ExplainArgs) -> u8 {
                 },
                 "policy_ids": route.policy_ids,
                 "plugin_ids": route.plugin_ids,
-            }),
+                });
+                if let Some(cors_preflight) = cors_preflight {
+                    body["cors_preflight"] = cors_preflight;
+                }
+                body
+            }
             None => json!({
                 "matched": false,
                 "evaluation_scope": "static-routing-only",
@@ -69,6 +89,19 @@ pub fn run(args: &ExplainArgs) -> u8 {
                     route.listener_id,
                     targets.join(", ")
                 );
+                if let Some(p) = &preflight {
+                    match &p.decision {
+                        PreflightDecision::Allowed { .. } => println!(
+                            "CORS preflight answered by the gateway: 204 (policy `{}`)",
+                            p.cors.policy_id
+                        ),
+                        PreflightDecision::Denied(denial) => println!(
+                            "CORS preflight refused: 403, {} (policy `{}`)",
+                            denial.as_str().replace('_', " "),
+                            p.cors.policy_id
+                        ),
+                    }
+                }
                 println!("static routing only: policies and plugins were not evaluated");
             }
             None => println!(
```

- [ ] **Step 4: Run the tests to verify they pass**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo test --locked -p gatewayd
```
Expected: every `test result: ok`, 0 failed; the new tests `check_accepts_the_edge_example`, `explain_answers_a_cors_preflight_like_the_runtime` pass.

- [ ] **Step 5: Format and lint**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: no output from `fmt --check`; clippy ends with `Finished` and no warning.

- [ ] **Step 6: Commit**

```bash
git add apps/gatewayd/src/serve.rs \
  apps/gatewayd/src/explain.rs \
  apps/gatewayd/tests/config_cli.rs \
  apps/gatewayd/tests/admin_cli.rs
git commit -m "feat(gatewayd): client_ip, ip_access and cors capabilities; explain shows the preflight decision"
```


### Task 8: Console contract use and the IP access and CORS policy editors

**Files:**
- Modify: `apps/web-console/src/i18n/strings.ts`
- Create: `apps/web-console/src/ui/listText.ts`
- Create: `apps/web-console/src/pages/policies/policyKind.ts`
- Modify: `apps/web-console/src/pages/policies/policyForm.ts`
- Modify: `apps/web-console/src/schema/schemaCheck.ts`
- Modify: `apps/web-console/src/paths.ts`
- Modify: `apps/web-console/src/pages/policies/PolicyEditorPage.tsx`
- Modify: `apps/web-console/src/pages/policies/PoliciesPage.tsx`
- Modify: `apps/web-console/src/pages/routes/RouteEditorPage.tsx`
- Modify: `apps/web-console/src/pages/routes/RouteInspector.tsx`
- Modify: `apps/web-console/src/shell/FindInDraft.tsx`
- Create: `apps/web-console/src/ui/listText.test.ts`
- Modify: `apps/web-console/src/pages/policies/policyForm.test.ts`
- Modify: `apps/web-console/src/schema/schemaCheck.test.ts`
- Create: `apps/web-console/src/pages/policies/PolicyEditorPage.test.tsx`
- Modify: `apps/web-console/src/pages/policies/PoliciesPage.test.tsx`

**Interfaces:**
- Consumes: Task 1 types `Policy`, `IpAccessPolicy`, `CorsPolicy`; Task 1's `POLICY_BRANCH` path form; the existing `ALL_METHODS` and `isWholeNumber` from `src/pages/routes/routeForm.ts`, `checkSchema`/`issuesUnder`/`unchangedIssues` from `src/schema/schemaCheck.ts`, `useRustIssues`, `FieldIssues`, `UnsavedChangesGuard`.
- Produces:
  - `src/pages/policies/policyKind.ts`: `type PolicyKind = Policy['kind']`; `const POLICY_KINDS: readonly PolicyKind[] = ['local_rate_limit', 'jwt', 'ip_access', 'cors']`; `isPolicyKind(value: unknown): value is PolicyKind`; `policyKindLabel(kind: PolicyKind): string` (`'Local rate limit'`, `'JWT'`, `'IP access'`, `'CORS'`).
  - `src/ui/listText.ts` (shared with E1b): `listEntries(text: string): string[]` (one trimmed entry per non-blank line); `entryLine(text: string, index: number): number` (1-based line of the index-th entry).
  - `src/pages/policies/policyForm.ts`: `blankPolicy(kind: PolicyKind): Policy` (ip_access: `{ id: '', kind: 'ip_access', allow: [], deny: [] }`; cors: `{ id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] }`); `NUMERIC_FIELDS` with `cors: ['max_age_seconds']`; `LIST_FIELDS: Set<string>`; `type PolicyForm = Record<string, string>`; `toForm(policy: Policy): PolicyForm` (lists one entry per line, methods comma-joined, booleans `'true'`/`'false'`); `invalidNumberFields(form: PolicyForm, kind: PolicyKind): string[]`; `fromForm(form: PolicyForm, original: Policy): Policy` (header lists lowercased, empty optional lists and an empty `max_age_seconds` omitted, methods in `ALL_METHODS` order).
  - `src/schema/schemaCheck.ts`: `POLICY_KINDS` covers the four branches; new messages and codes: CIDR entries (`allow`, `deny`, `trusted_proxies`) → `Must be an IPv4 or IPv6 address or CIDR range, such as 10.0.0.0/8 or 2001:db8::/32.`; header-name entries → `Must be a lowercase HTTP header name.` and, for `*`, `* is not supported. List the header names.`; `maxItems` → code `schema.max_items`, `Remove items: at most N.`; the ip_access `anyOf` → code `schema.anyOf`, `Add at least one range to Allow or Deny.`, reported once at `/spec/policies/N`.
  - `src/paths.ts`: `newPolicyPath(kind: 'local_rate_limit' | 'jwt' | 'ip_access' | 'cors')`.
  - Console issue code `console.wildcard_credentials` (shown under Origins at once, never blocking; the Rust check refuses the document on validate).
  - Element ids used by Playwright: `policy-<field>` for each input, `policy-<field>-issues`, `policy-<field>-help`, `policy-issues` for policy-level issues.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/ui/listText.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { entryLine, listEntries } from './listText';

describe('listText', () => {
  it('maps a list entry to the line it is on', () => {
    const text = 'a\n\n  \n b \nc';
    expect(listEntries(text)).toEqual(['a', 'b', 'c']);
    expect([0, 1, 2].map((i) => entryLine(text, i))).toEqual([1, 4, 5]);
  });

  it('reads an empty or blank text as no entries', () => {
    expect(listEntries('')).toEqual([]);
    expect(listEntries(' \n\t\n')).toEqual([]);
  });
});
```


Replace the whole of `apps/web-console/src/pages/policies/policyForm.test.ts` with:

```ts
import { describe, expect, it } from 'vitest';
import type { CorsPolicy } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { checkSchema } from '../../schema/schemaCheck';
import { blankPolicy, fromForm, invalidNumberFields, toForm } from './policyForm';

describe('policyForm', () => {
  it('round-trips the example rate limit', () => {
    const policy = loadExampleConfig().spec.policies[0]!;
    expect(fromForm(toForm(policy), policy)).toEqual(policy);
  });

  it('round-trips a blank JWT policy', () => {
    const policy = blankPolicy('jwt');
    expect(fromForm(toForm(policy), policy)).toEqual(policy);
  });

  it('never coerces a number that is not a whole decimal integer', () => {
    const policy = loadExampleConfig().spec.policies[0]!;
    for (const bad of ['lots', '1.5', '2abc', '', ' ', '-1', '+1', '1e3', '0x10']) {
      const edited = fromForm({ ...toForm(policy), burst: bad }, policy);
      // The saved value stays a number (the original); the editor reports and blocks instead.
      expect(edited).toEqual(policy);
      expect(invalidNumberFields({ ...toForm(policy), burst: bad }, policy.kind)).toEqual(['burst']);
    }
  });

  it('reports invalid integer fields in form order', () => {
    const policy = blankPolicy('jwt');
    const form = { ...toForm(policy), clock_skew_seconds: '3.5', refresh_seconds: 'x' };
    expect(invalidNumberFields(form, 'jwt')).toEqual(['refresh_seconds', 'clock_skew_seconds']);
    expect(invalidNumberFields(toForm(policy), 'jwt')).toEqual([]);
  });

  it('blank JWT policy fails only on the fields the user must fill in', () => {
    const config = loadExampleConfig();
    config.spec.policies = [{ ...blankPolicy('jwt'), id: 'auth' }];
    config.spec.routes[0]!.policy_ids = [];
    const pointers = checkSchema(config).map((i) => i.pointer);
    expect(pointers).toEqual(['/spec/policies/0/issuer', '/spec/policies/0/audience']);
  });

  it('a non-https JWKS URL is a schema issue on jwks_url', () => {
    const config = loadExampleConfig();
    config.spec.policies = [
      { ...blankPolicy('jwt'), id: 'auth', issuer: 'i', audience: 'a', jwks_url: 'http://idp.example.org/jwks' } as never,
    ];
    config.spec.routes[0]!.policy_ids = [];
    expect(checkSchema(config).map((i) => i.pointer)).toEqual(['/spec/policies/0/jwks_url']);
  });

  it('starts IP access and CORS policies blank, and CORS with GET', () => {
    expect(blankPolicy('ip_access')).toEqual({ id: '', kind: 'ip_access', allow: [], deny: [] });
    expect(blankPolicy('cors')).toEqual({ id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] });
  });

  it('edits lists one entry per line, methods comma-joined and booleans as text', () => {
    const cors = {
      id: 'web',
      kind: 'cors' as const,
      allow_origins: ['https://a.example', 'http://localhost:5173'],
      allow_methods: ['GET' as const, 'POST' as const],
      allow_headers: ['content-type'],
      allow_credentials: true,
      max_age_seconds: 600,
    };
    const form = toForm(cors);
    expect(form).toMatchObject({
      allow_origins: 'https://a.example\nhttp://localhost:5173',
      allow_methods: 'GET,POST',
      allow_headers: 'content-type',
      allow_credentials: 'true',
      max_age_seconds: '600',
    });
    expect(fromForm(form, cors)).toEqual(cors);
  });

  it('trims entries, drops blank lines, lowercases header names and keeps method order', () => {
    const original = blankPolicy('cors');
    const saved = fromForm(
      {
        ...toForm(original),
        id: ' web ',
        allow_origins: '  https://a.example \n\n https://b.example',
        allow_methods: 'POST,GET',
        allow_headers: 'Content-Type\nX-Api-Version',
        allow_credentials: 'false',
      },
      original,
    );
    expect(saved).toEqual({
      id: 'web',
      kind: 'cors',
      allow_origins: ['https://a.example', 'https://b.example'],
      allow_methods: ['GET', 'POST'],
      allow_headers: ['content-type', 'x-api-version'],
      allow_credentials: false,
    });
  });

  it('omits optional lists and an empty max age, keeps the required origins list', () => {
    const ip = blankPolicy('ip_access');
    expect(fromForm({ ...toForm(ip), id: 'office', deny: '203.0.113.66' }, ip)).toEqual({
      id: 'office',
      kind: 'ip_access',
      deny: ['203.0.113.66'],
    });
    const cors: CorsPolicy = {
      id: '',
      kind: 'cors',
      allow_origins: [],
      allow_methods: ['GET'],
      expose_headers: ['x-request-id'],
      max_age_seconds: 600,
    };
    const form = { ...toForm(cors), max_age_seconds: '', expose_headers: '\n' };
    expect(invalidNumberFields(form, 'cors')).toEqual([]);
    expect(fromForm(form, cors)).toEqual({ id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] });
    expect(invalidNumberFields({ ...form, max_age_seconds: '1.5' }, 'cors')).toEqual(['max_age_seconds']);
  });
});
```


In `apps/web-console/src/schema/schemaCheck.test.ts`, replace:

```ts
});

describe('issuesUnder', () => {
  it('selects issues for one resource without matching sibling prefixes', () => {
```

with:

```ts
});

describe('checkSchema: E1a messages', () => {
  it('reports only the branch of each of the four policy kinds', () => {
    const config = loadExampleConfig();
    config.spec.policies.push(
      { id: 'office', kind: 'ip_access', allow: ['10.0.0.0/8'], colour: 'red' } as never,
      { id: 'web', kind: 'cors', allow_origins: ['https://a.example'], allow_methods: [] },
    );
    expect(checkSchema(config)).toEqual([
      { code: 'schema.unknown_field', pointer: '/spec/policies/1/colour', message: 'Unknown field "colour".' },
      { code: 'schema.min_items', pointer: '/spec/policies/2/allow_methods', message: 'Add at least 1 item.' },
    ]);
  });

  it('explains address, header-name and list-size problems', () => {
    const config = loadExampleConfig();
    config.spec.listeners[0]!.client_ip = {
      trusted_proxies: Array.from({ length: 1001 }, (_, i) => `10.0.${Math.floor(i / 256)}.${i % 256}`),
    };
    config.spec.policies.push(
      { id: 'office', kind: 'ip_access', deny: ['10.0.0.0/8', 'office'] },
      {
        id: 'web',
        kind: 'cors',
        allow_origins: ['https://a.example'],
        allow_methods: ['GET'],
        allow_headers: ['Content-Type', '*'],
      },
    );
    expect(checkSchema(config)).toEqual([
      {
        code: 'schema.max_items',
        pointer: '/spec/listeners/0/client_ip/trusted_proxies',
        message: 'Remove items: at most 1000.',
      },
      {
        code: 'schema.pattern',
        pointer: '/spec/policies/1/deny/1',
        message: 'Must be an IPv4 or IPv6 address or CIDR range, such as 10.0.0.0/8 or 2001:db8::/32.',
      },
      {
        code: 'schema.pattern',
        pointer: '/spec/policies/2/allow_headers/0',
        message: 'Must be a lowercase HTTP header name.',
      },
      {
        code: 'schema.not',
        pointer: '/spec/policies/2/allow_headers/1',
        message: '* is not supported. List the header names.',
      },
    ]);
  });

  it('reports an ip_access policy without ranges once, on the policy', () => {
    const config = loadExampleConfig();
    config.spec.policies.push({ id: 'nobody', kind: 'ip_access', allow: [], deny: [] });
    expect(checkSchema(config)).toEqual([
      { code: 'schema.anyOf', pointer: '/spec/policies/1', message: 'Add at least one range to Allow or Deny.' },
    ]);
  });
});

describe('issuesUnder', () => {
  it('selects issues for one resource without matching sibling prefixes', () => {
```


Create `apps/web-console/src/pages/policies/PolicyEditorPage.test.tsx`:

```tsx
import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

/** The facts (dt/dd pairs) of one policy card on the policies page. */
function facts(policyId: string): Record<string, string> {
  const card = screen.getByRole('heading', { name: policyId }).closest('li')!;
  return Object.fromEntries(
    Array.from(card.querySelectorAll('dl > div')).map((row) => [
      row.querySelector('dt')!.textContent,
      row.querySelector('dd')!.textContent,
    ]),
  );
}

describe('IP access editor', () => {
  it('creates a policy from one range per line', async () => {
    const { user, router } = renderApp('/policies/new/ip_access');
    await screen.findByRole('heading', { level: 1, name: 'New IP access' });
    await user.type(screen.getByLabelText('Policy ID'), 'office');
    const allow = screen.getByLabelText('Allow');
    expect(allow).toHaveAccessibleDescription(
      'One address or range per line. Leave empty to allow everyone who is not denied.',
    );
    expect(screen.getByLabelText('Deny')).toHaveAccessibleDescription('Deny always wins over Allow.');
    await user.type(allow, '203.0.113.0/24{Enter}{Enter}2001:db8:ff::/48');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'office' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/policies');
    expect(facts('office')).toMatchObject({ Allow: '2 ranges', Deny: 'None' });
  });

  it('shows an entry issue under the list with the line it is on', async () => {
    const { user, router } = renderApp('/policies/new/ip_access');
    await user.type(await screen.findByLabelText('Policy ID'), 'office');
    await user.type(screen.getByLabelText('Allow'), '10.0.0.0/8{Enter}192.0.2.0/24');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { name: 'office' });
    await act(() => router.navigate('/policies/office/edit'));
    const allow = await screen.findByLabelText('Allow');
    expect(allow).toHaveAttribute('aria-invalid', 'false');
    // The blank third line is not an entry: the bad entry is the third one, on line 4.
    await user.type(allow, '{Enter}{Enter}not-an-ip');
    expect(allow).toHaveAttribute('aria-invalid', 'true');
    expect(allow).toHaveAccessibleDescription(
      /Line 4: Must be an IPv4 or IPv6 address or CIDR range, such as 10\.0\.0\.0\/8 or 2001:db8::\/32\./,
    );
  });

  it('asks for at least one range in Allow or Deny', async () => {
    const { user, router } = renderApp('/policies/new/ip_access');
    await user.type(await screen.findByLabelText('Policy ID'), 'nobody');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { name: 'nobody' });
    expect(facts('nobody')).toMatchObject({ Allow: 'Everyone not denied', Deny: 'None' });
    await act(() => router.navigate('/policies/nobody/edit'));
    expect(await screen.findByText('Add at least one range to Allow or Deny.')).toBeInTheDocument();
  });
});

describe('CORS editor', () => {
  it('flags a wildcard origin with credentials at once, without blocking', async () => {
    const { user } = renderApp('/policies/new/cors');
    expect(
      await screen.findByText(
        "Preflight requests are answered by the gateway; the actual request still needs this route's authentication.",
      ),
    ).toBeInTheDocument();
    const origins = screen.getByLabelText('Origins');
    await user.type(origins, '*');
    const credentials = screen.getByLabelText('Allow credentials');
    expect(credentials).toHaveAccessibleDescription(
      'Lets browsers send cookies and Authorization. Not possible with *.',
    );
    await user.click(credentials);
    expect(origins).toHaveAccessibleDescription(
      /A wildcard origin cannot be used with credentials\. List the origins instead\./,
    );
    await user.click(credentials);
    expect(origins).not.toHaveAccessibleDescription(/wildcard origin/);
  });

  it('creates a policy with methods, lowercased headers and a max age', async () => {
    const { user, router } = renderApp('/policies/new/cors');
    await user.type(await screen.findByLabelText('Policy ID'), 'web');
    expect(screen.getByRole('checkbox', { name: 'GET' })).toBeChecked();
    await user.click(screen.getByRole('checkbox', { name: 'POST' }));
    await user.type(screen.getByLabelText('Origins'), 'https://app.example.com{Enter}http://localhost:5173');
    await user.type(screen.getByLabelText('Allowed request headers'), 'Content-Type{Enter}Authorization');
    await user.type(screen.getByLabelText('Preflight cache (seconds)'), '600');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'web' })).toBeInTheDocument();
    expect(facts('web')).toMatchObject({
      Origins: 'https://app.example.com, http://localhost:5173',
      Methods: 'GET, POST',
      Credentials: 'No',
    });
    expect(screen.getByRole('status')).toHaveTextContent('No structural issues');
    await act(() => router.navigate('/policies/web/edit'));
    expect(await screen.findByLabelText('Allowed request headers')).toHaveValue('content-type\nauthorization');
    expect(screen.getByLabelText('Preflight cache (seconds)')).toHaveValue('600');
  });

  it('blocks a max age that is not a whole number', async () => {
    const { user, router } = renderApp('/policies/new/cors');
    await user.type(await screen.findByLabelText('Policy ID'), 'web');
    const maxAge = screen.getByLabelText('Preflight cache (seconds)');
    await user.type(maxAge, '1.5');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/policies/new/cors');
    expect(maxAge).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Preflight cache (seconds) must be a whole number');
  });
});
```


In `apps/web-console/src/pages/policies/PoliciesPage.test.tsx`, replace:

```tsx
  });

  it('says so when no policy matches, without an empty list', async () => {
    const { user } = renderWithDraft(<PoliciesPage />, loadExampleConfig());
```

with:

```tsx
  });

  it('counts, filters and describes IP access and CORS policies', async () => {
    const draft = loadExampleConfig();
    draft.spec.policies.push(
      { id: 'office', kind: 'ip_access', allow: ['203.0.113.0/24', '2001:db8:ff::/48'], deny: ['203.0.113.66'] },
      { id: 'blocklist', kind: 'ip_access', deny: ['198.51.100.0/24'] },
      {
        id: 'web',
        kind: 'cors',
        allow_origins: ['https://a.example', 'https://b.example', 'https://c.example', 'https://d.example'],
        allow_methods: ['GET', 'POST'],
        allow_credentials: true,
      },
      { id: 'public', kind: 'cors', allow_origins: ['*'], allow_methods: ['GET'] },
    );
    const { user } = renderWithDraft(<PoliciesPage />, draft);
    expect(screen.getByRole('radio', { name: 'All 5' })).toBeChecked();
    await user.click(screen.getByRole('radio', { name: 'IP access 2' }));
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['office', 'blocklist']);
    const office = screen.getByRole('heading', { name: 'office' }).closest('li')!;
    expect(within(office).getByText('2 ranges')).toBeInTheDocument();
    expect(within(office).getByText('1 range')).toBeInTheDocument();
    expect(within(office).getByText('IP access')).toBeInTheDocument();
    const blocklist = screen.getByRole('heading', { name: 'blocklist' }).closest('li')!;
    expect(within(blocklist).getByText('Everyone not denied')).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'CORS 2' }));
    const web = screen.getByRole('heading', { name: 'web' }).closest('li')!;
    expect(within(web).getByText('https://a.example, https://b.example, https://c.example +1 more')).toBeInTheDocument();
    expect(within(web).getByText('GET, POST')).toBeInTheDocument();
    expect(within(web).getByText('Yes')).toBeInTheDocument();
    const open = screen.getByRole('heading', { name: 'public' }).closest('li')!;
    expect(within(open).getByText('Any origin (*)')).toBeInTheDocument();
    expect(within(open).getByText('No')).toBeInTheDocument();
  });

  it('links to the four new-policy editors', () => {
    renderWithDraft(<PoliciesPage />, loadExampleConfig());
    expect(screen.getByRole('link', { name: 'New IP access' })).toHaveAttribute('href', '/policies/new/ip_access');
    expect(screen.getByRole('link', { name: 'New CORS policy' })).toHaveAttribute('href', '/policies/new/cors');
  });

  it('says so when no policy matches, without an empty list', async () => {
    const { user } = renderWithDraft(<PoliciesPage />, loadExampleConfig());
```


- [ ] **Step 2: Run them to see them fail**

Run: `cd apps/web-console && pnpm vitest run src/ui/listText.test.ts src/pages/policies/policyForm.test.ts src/schema/schemaCheck.test.ts src/pages/policies/PolicyEditorPage.test.tsx src/pages/policies/PoliciesPage.test.tsx`
Expected: `Test Files  5 failed (5)`, `Tests  15 failed | 37 passed (52)`. `src/ui/listText.test.ts` fails to load (`./listText` does not exist). Failing tests: `policyForm > starts IP access and CORS policies blank, and CORS with GET`, `edits lists one entry per line, methods comma-joined and booleans as text`, `trims entries, drops blank lines, lowercases header names and keeps method order`, `omits optional lists and an empty max age, keeps the required origins list`; `checkSchema: E1a messages > reports only the branch of each of the four policy kinds`, `explains address, header-name and list-size problems`, `reports an ip_access policy without ranges once, on the policy`; `IP access editor > creates a policy from one range per line`, `shows an entry issue under the list with the line it is on`, `asks for at least one range in Allow or Deny`; `CORS editor > flags a wildcard origin with credentials at once, without blocking`, `creates a policy with methods, lowercased headers and a max age`, `blocks a max age that is not a whole number`; `Policies filter > counts, filters and describes IP access and CORS policies`, `links to the four new-policy editors`. The editor tests time out after 10 s waiting for fields that do not exist yet.

- [ ] **Step 3: Add the strings**

In `apps/web-console/src/i18n/strings.ts` (1 of 2), replace:

```ts
    newRateLimit: 'New rate limit',
    newJwt: 'New JWT policy',
    empty: 'No policies in this draft.',
    filterLabel: 'Show policies',
    filterAll: 'All',
    filterRateLimit: 'Rate limit',
    filterJwt: 'JWT',
    noneMatch: 'No policies match this filter.',
    kindRateLimit: 'Local rate limit',
    kindJwt: 'JWT (RS256)',
    rate: 'Rate (requests/second)',
    burst: 'Burst (tokens)',
```

with:

```ts
    newRateLimit: 'New rate limit',
    newJwt: 'New JWT policy',
    newIpAccess: 'New IP access',
    newCors: 'New CORS policy',
    empty: 'No policies in this draft.',
    filterLabel: 'Show policies',
    filterAll: 'All',
    filterRateLimit: 'Rate limit',
    filterJwt: 'JWT',
    filterIpAccess: 'IP access',
    filterCors: 'CORS',
    noneMatch: 'No policies match this filter.',
    kindRateLimit: 'Local rate limit',
    kindJwt: 'JWT (RS256)',
    kindIpAccess: 'IP access',
    kindCors: 'CORS',
    rate: 'Rate (requests/second)',
    burst: 'Burst (tokens)',
```

In `apps/web-console/src/i18n/strings.ts` (2 of 2), replace:

```ts
    maxStale: 'Maximum key age (seconds)',
    skew: 'Clock skew (seconds)',
    usedBy: 'Used by',
    unused: 'Not used by any route',
```

with:

```ts
    maxStale: 'Maximum key age (seconds)',
    skew: 'Clock skew (seconds)',
    allow: 'Allow',
    allowHelp: 'One address or range per line. Leave empty to allow everyone who is not denied.',
    deny: 'Deny',
    denyHelp: 'Deny always wins over Allow.',
    ranges: (count: number) => `${count} range${count === 1 ? '' : 's'}`,
    everyoneNotDenied: 'Everyone not denied',
    none: 'None',
    origins: 'Origins',
    originsHelp: 'Exact origins such as https://app.example.com, one per line, or * alone.',
    anyOrigin: 'Any origin (*)',
    moreOrigins: (count: number) => `+${count} more`,
    methods: 'Methods',
    allowHeaders: 'Allowed request headers',
    allowHeadersHelp: 'Header names a browser may send, one per line, such as content-type.',
    exposeHeaders: 'Exposed response headers',
    exposeHeadersHelp: 'Response headers scripts may read, one per line, such as x-request-id.',
    credentials: 'Credentials',
    credentialsLabel: 'Allow credentials',
    credentialsHelp: 'Lets browsers send cookies and Authorization. Not possible with *.',
    yes: 'Yes',
    no: 'No',
    maxAge: 'Preflight cache (seconds)',
    maxAgeHelp: 'Optional, 0 to 86400. Leave empty to use the browser default.',
    wildcardCredentials: 'A wildcard origin cannot be used with credentials. List the origins instead.',
    corsNote: "Preflight requests are answered by the gateway; the actual request still needs this route's authentication.",
    lineIssue: (line: number, message: string) => `Line ${line}: ${message}`,
    usedBy: 'Used by',
    unused: 'Not used by any route',
```


- [ ] **Step 4: Add the shared list helpers and the policy kind module**

Create `apps/web-console/src/ui/listText.ts`:

```ts
/**
 * List fields edited as text, one entry per line (address ranges, origins, header names). Shared by
 * the policy and listener editors.
 */

/** The entries of a list field: one per line, trimmed, blank lines dropped. */
export function listEntries(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line !== '');
}

/** The 1-based line of `text` holding entry `index` of `listEntries(text)`. */
export function entryLine(text: string, index: number): number {
  let seen = -1;
  const lines = text.split('\n');
  for (let line = 0; line < lines.length; line++) {
    if (lines[line]!.trim() !== '') seen += 1;
    if (seen === index) return line + 1;
  }
  return index + 1;
}
```


Create `apps/web-console/src/pages/policies/policyKind.ts`:

```ts
import type { Policy } from '../../contract/native-config';
import { strings } from '../../i18n/strings';

export type PolicyKind = Policy['kind'];

/** Every policy kind, in the order of the schema's `$defs/policy/oneOf` branches. */
export const POLICY_KINDS: readonly PolicyKind[] = ['local_rate_limit', 'jwt', 'ip_access', 'cors'];

export function isPolicyKind(value: unknown): value is PolicyKind {
  return POLICY_KINDS.includes(value as PolicyKind);
}

/** The display name of a policy kind, shared by every page that names one. */
export function policyKindLabel(kind: PolicyKind): string {
  switch (kind) {
    case 'local_rate_limit':
      return strings.policies.kindRateLimit;
    case 'jwt':
      return strings.policies.kindJwt;
    case 'ip_access':
      return strings.policies.kindIpAccess;
    case 'cors':
      return strings.policies.kindCors;
  }
}
```


- [ ] **Step 5: Encode the new policy fields in the form**

Replace the whole of `apps/web-console/src/pages/policies/policyForm.ts` with:

```ts
import type { CorsPolicy, IpAccessPolicy, JwtPolicy, LocalRateLimitPolicy, Policy } from '../../contract/native-config';
import { listEntries } from '../../ui/listText';
import { ALL_METHODS, isWholeNumber } from '../routes/routeForm';
import type { PolicyKind } from './policyKind';

export function blankPolicy(kind: PolicyKind): Policy {
  switch (kind) {
    case 'jwt':
      return {
        id: '',
        kind: 'jwt',
        algorithm: 'RS256',
        issuer: '',
        audience: '',
        jwks_url: 'https://',
        refresh_seconds: 300,
        max_stale_seconds: 900,
        clock_skew_seconds: 30,
      };
    case 'local_rate_limit':
      return { id: '', kind: 'local_rate_limit', rate_per_second: 100, burst: 200, key: 'client_ip' };
    case 'ip_access':
      return { id: '', kind: 'ip_access', allow: [], deny: [] };
    case 'cors':
      return { id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] };
  }
}

/** Integer policy fields, in form order. They are edited as text and checked with `isWholeNumber`. */
export const NUMERIC_FIELDS = {
  local_rate_limit: ['rate_per_second', 'burst'] as const satisfies (keyof LocalRateLimitPolicy)[],
  jwt: ['refresh_seconds', 'max_stale_seconds', 'clock_skew_seconds'] as const satisfies (keyof JwtPolicy)[],
  ip_access: [] as const satisfies (keyof IpAccessPolicy)[],
  cors: ['max_age_seconds'] as const satisfies (keyof CorsPolicy)[],
};

/** Integer fields that may be left empty: empty text means the key is absent. */
const OPTIONAL_NUMBERS = new Set<string>(['max_age_seconds']);
/** Array fields edited as text, one entry per line. */
export const LIST_FIELDS = new Set<string>(['allow', 'deny', 'allow_origins', 'allow_headers', 'expose_headers']);
/** List fields left out of the policy when they end up empty (`allow_origins` is required). */
const OPTIONAL_LISTS = new Set<string>(['allow', 'deny', 'allow_headers', 'expose_headers']);
/** Header-name lists: names are lowercased on save. */
const HEADER_LISTS = new Set<string>(['allow_headers', 'expose_headers']);
/** Method lists, edited as a comma-joined set of checked methods. */
const METHOD_FIELDS = new Set<string>(['allow_methods']);
/** Booleans, edited as "true" or "false". */
const BOOLEAN_FIELDS = new Set<string>(['allow_credentials']);

/**
 * Every value as text: lists newline-joined, `allow_methods` comma-joined, booleans "true"/"false".
 * An absent optional field has no key (an empty input).
 */
export type PolicyForm = Record<string, string>;

export function toForm(policy: Policy): PolicyForm {
  return Object.fromEntries(
    Object.entries(policy).map(([k, v]) => [k, Array.isArray(v) ? v.join(METHOD_FIELDS.has(k) ? ',' : '\n') : String(v)]),
  );
}

/** Integer fields whose text is not a whole decimal integer, in form order. These block saving. */
export function invalidNumberFields(form: PolicyForm, kind: PolicyKind): string[] {
  return (NUMERIC_FIELDS[kind] as readonly string[]).filter((name) => {
    const text = form[name] ?? '';
    return !isWholeNumber(text) && !(OPTIONAL_NUMBERS.has(name) && text.trim() === '');
  });
}

/**
 * Applies the form to the original policy. An integer field that is not a whole number is never
 * coerced: the original number is kept here, and the editor reports the field error and blocks
 * saving (see `invalidNumberFields`), so the draft never holds a number the user did not type.
 * Lists are trimmed with blank lines dropped, header names lowercased, and an optional list or
 * number left empty is removed from the policy.
 */
export function fromForm(form: PolicyForm, original: Policy): Policy {
  const numeric = new Set<string>(NUMERIC_FIELDS[original.kind]);
  const result: Record<string, unknown> = { ...original };
  for (const [k, v] of Object.entries(form)) {
    if (numeric.has(k)) {
      if (OPTIONAL_NUMBERS.has(k) && v.trim() === '') delete result[k];
      else if (isWholeNumber(v)) result[k] = Number(v);
    } else if (LIST_FIELDS.has(k)) {
      const entries = listEntries(v).map((entry) => (HEADER_LISTS.has(k) ? entry.toLowerCase() : entry));
      if (entries.length === 0 && OPTIONAL_LISTS.has(k)) delete result[k];
      else result[k] = entries;
    } else if (METHOD_FIELDS.has(k)) {
      const checked = v.split(',');
      result[k] = ALL_METHODS.filter((method) => checked.includes(method));
    } else if (BOOLEAN_FIELDS.has(k)) {
      result[k] = v === 'true';
    } else {
      result[k] = k === 'id' ? v.trim() : v;
    }
  }
  return result as unknown as Policy;
}
```


- [ ] **Step 6: Filter four branches and add the E1a messages to the schema check**

In `apps/web-console/src/schema/schemaCheck.ts` (1 of 4), replace:

```ts
// is the form of an inlined policy schema.
const POLICY_BRANCH = /^#(?:\/\$defs\/policy)?\/oneOf\/(\d+)\//;
const POLICY_KINDS = ['local_rate_limit', 'jwt'] as const;

/** The value at an RFC 6901 pointer, or undefined when the path does not exist. */
```

with:

```ts
// is the form of an inlined policy schema.
const POLICY_BRANCH = /^#(?:\/\$defs\/policy)?\/oneOf\/(\d+)\//;
const POLICY_KINDS = ['local_rate_limit', 'jwt', 'ip_access', 'cors'] as const;
/** The `ip_access` branch's "allow, deny or both" anyOf: its clauses are reported once, as the anyOf. */
const IP_ACCESS_ANY_OF = /^#(?:\/\$defs\/policy)?\/oneOf\/2\/anyOf(\/|$)/;
/** Address list entries (`$defs/cidr`) and header-name list entries (`$defs/headerName`). */
const CIDR_ENTRY = /\/(allow|deny|trusted_proxies)\/\d+$/;
const HEADER_ENTRY = /\/(allow_headers|expose_headers)\/\d+$/;

/** The value at an RFC 6901 pointer, or undefined when the path does not exist. */
```

In `apps/web-console/src/schema/schemaCheck.ts` (2 of 4), replace:

```ts
function describe(error: ErrorObject): SchemaIssue {
  const { keyword, params, instancePath } = error;
  switch (keyword) {
    case 'required': {
```

with:

```ts
function describe(error: ErrorObject): SchemaIssue {
  const { keyword, params, instancePath } = error;
  if (CIDR_ENTRY.test(instancePath) && ['pattern', 'minLength', 'maxLength'].includes(keyword)) {
    return {
      code: `schema.${keyword}`,
      pointer: instancePath,
      message: 'Must be an IPv4 or IPv6 address or CIDR range, such as 10.0.0.0/8 or 2001:db8::/32.',
    };
  }
  if (HEADER_ENTRY.test(instancePath) && (keyword === 'pattern' || keyword === 'not')) {
    return {
      code: `schema.${keyword}`,
      pointer: instancePath,
      message: keyword === 'not' ? '* is not supported. List the header names.' : 'Must be a lowercase HTTP header name.',
    };
  }
  switch (keyword) {
    case 'required': {
```

In `apps/web-console/src/schema/schemaCheck.ts` (3 of 4), replace:

```ts
      };
    }
    case 'pattern':
      return {
```

with:

```ts
      };
    }
    case 'maxItems': {
      const limit = (params as { limit: number }).limit;
      return { code: 'schema.max_items', pointer: instancePath, message: `Remove items: at most ${limit}.` };
    }
    case 'anyOf':
      return IP_ACCESS_ANY_OF.test(error.schemaPath)
        ? { code: 'schema.anyOf', pointer: instancePath, message: 'Add at least one range to Allow or Deny.' }
        : { code: 'schema.anyOf', pointer: instancePath, message: `Value ${error.message ?? 'is invalid'}.` };
    case 'pattern':
      return {
```

In `apps/web-console/src/schema/schemaCheck.ts` (4 of 4), replace:

```ts
  for (const error of validate.errors ?? []) {
    if (error.keyword === 'oneOf' || error.keyword === 'if' || !relevant(error, document)) continue;
    const issue = describe(error);
    const key = `${issue.pointer}|${issue.code}`;
```

with:

```ts
  for (const error of validate.errors ?? []) {
    if (error.keyword === 'oneOf' || error.keyword === 'if' || !relevant(error, document)) continue;
    if (error.keyword !== 'anyOf' && IP_ACCESS_ANY_OF.test(error.schemaPath)) continue;
    const issue = describe(error);
    const key = `${issue.pointer}|${issue.code}`;
```


- [ ] **Step 7: Accept the new kinds in the new-policy path**

In `apps/web-console/src/paths.ts`, replace:

```ts
export const upstreamEditPath = (id: string) => `/upstreams/${segment(id)}/edit`;
export const policyEditPath = (id: string) => `/policies/${segment(id)}/edit`;
export const newPolicyPath = (kind: 'local_rate_limit' | 'jwt') => `/policies/new/${kind}`;

/**
```

with:

```ts
export const upstreamEditPath = (id: string) => `/upstreams/${segment(id)}/edit`;
export const policyEditPath = (id: string) => `/policies/${segment(id)}/edit`;
export const newPolicyPath = (kind: 'local_rate_limit' | 'jwt' | 'ip_access' | 'cors') => `/policies/new/${kind}`;

/**
```


- [ ] **Step 8: Add the IP access and CORS forms to the policy editor**

Replace the whole of `apps/web-console/src/pages/policies/PolicyEditorPage.tsx` with:

```tsx
import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import type { GatewayConfig, Policy } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { useRustIssues } from '../../local/LocalSync';
import { idInUse } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { isReservedId } from '../../paths';
import { checkSchema, issuesUnder, unchangedIssues, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
import { ALL_METHODS } from '../routes/routeForm';
import { entryLine, listEntries } from '../../ui/listText';
import { blankPolicy, fromForm, invalidNumberFields, NUMERIC_FIELDS, toForm, type PolicyForm } from './policyForm';
import { isPolicyKind, policyKindLabel } from './policyKind';

const t = strings.policies;

interface FieldSpec {
  name: string;
  label: string;
  /**
   * `list`: a textarea, one entry per line. `methods`: a checkbox group over the nine methods.
   * `checkbox`: one boolean.
   */
  type: 'text' | 'number' | 'select' | 'list' | 'methods' | 'checkbox';
  options?: { value: string; label: string }[];
  help?: string;
}

const FIELDS: Record<Policy['kind'], FieldSpec[]> = {
  local_rate_limit: [
    { name: 'rate_per_second', label: t.rate, type: 'number' },
    { name: 'burst', label: t.burst, type: 'number' },
    {
      name: 'key',
      label: t.key,
      type: 'select',
      options: [
        { value: 'client_ip', label: t.keyClientIp },
        { value: 'jwt_subject', label: t.keyJwtSubject },
      ],
    },
  ],
  jwt: [
    { name: 'issuer', label: t.issuer, type: 'text' },
    { name: 'audience', label: t.audience, type: 'text' },
    { name: 'jwks_url', label: t.jwksUrl, type: 'text' },
    { name: 'refresh_seconds', label: t.refresh, type: 'number' },
    { name: 'max_stale_seconds', label: t.maxStale, type: 'number' },
    { name: 'clock_skew_seconds', label: t.skew, type: 'number' },
  ],
  ip_access: [
    { name: 'allow', label: t.allow, type: 'list', help: t.allowHelp },
    { name: 'deny', label: t.deny, type: 'list', help: t.denyHelp },
  ],
  cors: [
    { name: 'allow_origins', label: t.origins, type: 'list', help: t.originsHelp },
    { name: 'allow_methods', label: t.methods, type: 'methods' },
    { name: 'allow_headers', label: t.allowHeaders, type: 'list', help: t.allowHeadersHelp },
    { name: 'expose_headers', label: t.exposeHeaders, type: 'list', help: t.exposeHeadersHelp },
    { name: 'allow_credentials', label: t.credentialsLabel, type: 'checkbox', help: t.credentialsHelp },
    { name: 'max_age_seconds', label: t.maxAge, type: 'number', help: t.maxAgeHelp },
  ],
};

function withPolicy(config: GatewayConfig, previousId: string | null, policy: Policy): GatewayConfig {
  const policies =
    previousId === null
      ? [...config.spec.policies, policy]
      : config.spec.policies.map((p) => (p.id === previousId ? policy : p));
  return { ...config, spec: { ...config.spec, policies } };
}

function toggleMethod(text: string, method: string): string {
  const checked = text.split(',').filter((m) => m !== '');
  const next = checked.includes(method) ? checked.filter((m) => m !== method) : [...checked, method];
  return ALL_METHODS.filter((m) => next.includes(m)).join(',');
}

/** Keyed by policy (and kind, for new ones) so going straight from one editor URL to another remounts the form. */
export function PolicyEditorPage() {
  const { policyId, kind } = useParams();
  return <PolicyEditor key={policyId === undefined ? `new:${kind}` : `edit:${policyId}`} />;
}

function PolicyEditor() {
  const { policyId, kind } = useParams();
  const { draft, dispatch } = useDraft();
  const rustIssues = useRustIssues();
  const navigate = useNavigate();
  const isNew = policyId === undefined;
  const original = useMemo(
    () =>
      isNew
        ? isPolicyKind(kind)
          ? blankPolicy(kind)
          : undefined
        : draft.spec.policies.find((p) => p.id === policyId),
    // The original is captured once per policy; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [policyId, kind],
  );
  const [form, setForm] = useState<PolicyForm | null>(() => (original ? toForm(original) : null));
  const [submitted, setSubmitted] = useState(false);
  const fieldRefs = useRef<Record<string, HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement | null>>({});
  const blockedSubmit = useBlockedSubmit();
  // Navigate only after the guard has re-rendered with saving complete, so it does not block.
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to="/policies" replace />;

  const previousId = isNew ? null : original.id;
  const candidate = fromForm(form, original);
  const candidateDraft = withPolicy(draft, previousId, candidate);
  const pointer = `/spec/policies/${candidateDraft.spec.policies.indexOf(candidate)}`;
  const show = submitted || !isNew;
  const issues = show
    ? issuesUnder([...checkSchema(candidateDraft), ...unchangedIssues(rustIssues, draft, candidateDraft)], pointer)
    : [];
  const at = (name: string): SchemaIssue[] => issues.filter((i) => i.pointer === `${pointer}/${name}`);
  // Issues on list entries (`…/allow/3`) are shown under the textarea with the line they are on.
  const atEntries = (name: string): SchemaIssue[] =>
    issues.flatMap((issue) => {
      const rest = issue.pointer.slice(`${pointer}/${name}/`.length);
      if (!issue.pointer.startsWith(`${pointer}/${name}/`) || !/^\d+$/.test(rest)) return [];
      return [{ ...issue, message: t.lineIssue(entryLine(form[name] ?? '', Number(rest)), issue.message) }];
    });
  const policyIssues = issues.filter((i) => i.pointer === pointer);
  const duplicate = candidate.id !== '' && idInUse(draft, 'policy', candidate.id, previousId);
  const reserved = isReservedId(candidate.id);
  // The draft was reset while this editor was open, so saving would silently do nothing.
  const gone = previousId !== null && !draft.spec.policies.some((p) => p.id === previousId);
  const idIssues: SchemaIssue[] = [
    ...(gone ? [{ code: 'console.gone', pointer: `${pointer}/id`, message: t.goneFromDraft }] : []),
    ...(reserved ? [{ code: 'console.reserved_id', pointer: `${pointer}/id`, message: t.reservedId }] : []),
    ...(duplicate ? [{ code: 'console.duplicate_id', pointer: `${pointer}/id`, message: t.duplicateId }] : []),
    ...(submitted && candidate.id === ''
      ? [{ code: 'console.id_required', pointer: `${pointer}/id`, message: t.idRequired }]
      : []),
    ...at('id'),
  ];
  // Shown at once and never blocking, like schema issues; the Rust check refuses it on validate.
  const wildcardCredentials =
    original.kind === 'cors' &&
    listEntries(form.allow_origins ?? '').includes('*') &&
    form.allow_credentials === 'true';
  // A number that is not a whole decimal integer cannot be stored in the draft, so it is reported
  // (as soon as it is typed) and blocks saving. The console message replaces the schema message.
  const invalidNumbers = new Set(invalidNumberFields(form, original.kind));
  const fieldIssues = (field: FieldSpec): SchemaIssue[] => {
    if (invalidNumbers.has(field.name)) {
      return [{ code: 'console.invalid_number', pointer: `${pointer}/${field.name}`, message: t.numberInvalid(field.label) }];
    }
    if (field.type !== 'list') return at(field.name);
    const consoleIssues =
      field.name === 'allow_origins' && wildcardCredentials
        ? [{ code: 'console.wildcard_credentials', pointer: `${pointer}/allow_origins`, message: t.wildcardCredentials }]
        : [];
    return [...consoleIssues, ...at(field.name), ...atEntries(field.name)];
  };
  const dirty = JSON.stringify(form) !== JSON.stringify(toForm(original));
  const kindLabel = policyKindLabel(original.kind);
  const fields: FieldSpec[] = FIELDS[original.kind];

  const edit = (name: string, value: string) => {
    setForm({ ...form, [name]: value });
    blockedSubmit.clear();
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    // Only referential integrity and unrepresentable numbers block saving; schema issues are allowed.
    if (candidate.id === '' || duplicate || reserved || gone) {
      const reason = gone
        ? t.goneFromDraft
        : reserved
          ? t.reservedId
          : candidate.id === ''
            ? t.idRequired
            : t.duplicateId;
      blockedSubmit.block(fieldRefs.current.id ?? null, reason);
      return;
    }
    const firstBad = (NUMERIC_FIELDS[original.kind] as readonly string[]).find((name) => invalidNumbers.has(name));
    if (firstBad !== undefined) {
      const label = fields.find((field) => field.name === firstBad)?.label ?? firstBad;
      blockedSubmit.block(fieldRefs.current[firstBad] ?? null, t.numberInvalid(label));
      return;
    }
    dispatch({ type: 'upsertPolicy', previousId, policy: candidate });
    setSavedTo('/policies');
  };

  const renderField = (field: FieldSpec) => {
    const issuesForField = field.name === 'id' ? idIssues : fieldIssues(field);
    const inputId = `policy-${field.name}`;
    const helpId = field.help ? `${inputId}-help` : undefined;
    const issuesId = issuesForField.length > 0 ? `${inputId}-issues` : undefined;
    const describedBy = [helpId, issuesId].filter(Boolean).join(' ') || undefined;
    const ref = (element: HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement | null) => {
      fieldRefs.current[field.name] = element;
    };
    const help = field.help && (
      <span id={helpId} className={f.help}>
        {field.help}
      </span>
    );
    if (field.type === 'methods') {
      const checked = (form[field.name] ?? '').split(',');
      return (
        <div key={field.name} className={f.field}>
          <fieldset className={f.checkboxes} aria-describedby={describedBy}>
            <legend className={f.label}>{field.label}</legend>
            {ALL_METHODS.map((method) => (
              <label key={method} className={f.checkbox}>
                <input
                  type="checkbox"
                  checked={checked.includes(method)}
                  onChange={() => edit(field.name, toggleMethod(form[field.name] ?? '', method))}
                />
                {method}
              </label>
            ))}
          </fieldset>
          <FieldIssues id={`${inputId}-issues`} issues={issuesForField} />
        </div>
      );
    }
    if (field.type === 'checkbox') {
      return (
        <div key={field.name} className={f.field}>
          <label className={f.checkbox}>
            <input
              id={inputId}
              ref={ref}
              type="checkbox"
              checked={form[field.name] === 'true'}
              aria-invalid={issuesForField.length > 0}
              aria-describedby={describedBy}
              onChange={(e) => edit(field.name, String(e.target.checked))}
            />
            {field.label}
          </label>
          {help}
          <FieldIssues id={`${inputId}-issues`} issues={issuesForField} />
        </div>
      );
    }
    const common = {
      id: inputId,
      value: form[field.name] ?? '',
      'aria-invalid': issuesForField.length > 0,
      'aria-describedby': describedBy,
    };
    return (
      <div key={field.name} className={f.field}>
        <label className={f.label} htmlFor={inputId}>
          {field.label}
        </label>
        {field.type === 'select' ? (
          <select {...common} ref={ref} className={f.select} onChange={(e) => edit(field.name, e.target.value)}>
            {field.options?.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        ) : field.type === 'list' ? (
          <textarea
            {...common}
            ref={ref}
            className={`${f.textarea} mono`}
            rows={4}
            spellCheck={false}
            onChange={(e) => edit(field.name, e.target.value)}
          />
        ) : (
          <input
            {...common}
            ref={ref}
            className={f.input}
            inputMode={field.type === 'number' ? 'numeric' : undefined}
            onChange={(e) => edit(field.name, e.target.value)}
          />
        )}
        {help}
        <FieldIssues id={`${inputId}-issues`} issues={issuesForField} />
      </div>
    );
  };

  return (
    <>
      <PageHeader title={isNew ? t.createTitle(kindLabel) : t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        {blockedSubmit.status}
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{kindLabel}</legend>
          {original.kind === 'local_rate_limit' && <p className={f.help}>{t.perNodeNote}</p>}
          {original.kind === 'cors' && <p className={f.help}>{t.corsNote}</p>}
          <FieldIssues id="policy-issues" issues={policyIssues} />
          <div className={f.row}>
            {renderField({ name: 'id', label: t.id, type: 'text' })}
            {fields.map(renderField)}
          </div>
        </fieldset>
        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate('/policies')}>
            {t.cancel}
          </Button>
          <Button variant="primary" type="submit">
            {t.save}
          </Button>
        </div>
      </form>
      <UnsavedChangesGuard when={dirty && savedTo === null} />
    </>
  );
}
```


- [ ] **Step 9: Show, filter and create the new kinds on the Policies page**

Replace the whole of `apps/web-console/src/pages/policies/PoliciesPage.tsx` with:

```tsx
import { Gauge, Globe, KeyRound, Pencil, Plus, ShieldBan, Trash2, type LucideIcon } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import type { Policy } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { referencingRoutes } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { newPolicyPath, policyEditPath } from '../../paths';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';
import { Segmented } from '../../ui/Segmented';
import { policyKindLabel, type PolicyKind } from './policyKind';

const t = strings.policies;

type Filter = 'all' | PolicyKind;

const ICONS: Record<PolicyKind, LucideIcon> = {
  local_rate_limit: Gauge,
  jwt: KeyRound,
  ip_access: ShieldBan,
  cors: Globe,
};

/** At most three origins, then "+N more". */
function originSummary(origins: string[]): string {
  if (origins.length === 1 && origins[0] === '*') return t.anyOrigin;
  const shown = origins.slice(0, 3).join(', ');
  return origins.length > 3 ? `${shown} ${t.moreOrigins(origins.length - 3)}` : shown;
}

function Facts({ policy }: { policy: Policy }) {
  switch (policy.kind) {
    case 'local_rate_limit':
      return (
        <>
          <div>
            <dt>{t.rate}</dt>
            <dd>{policy.rate_per_second}</dd>
          </div>
          <div>
            <dt>{t.burst}</dt>
            <dd>{policy.burst}</dd>
          </div>
          <div>
            <dt>{t.key}</dt>
            <dd>{policy.key === 'client_ip' ? t.keyClientIp : t.keyJwtSubject}</dd>
          </div>
        </>
      );
    case 'jwt':
      return (
        <>
          <div>
            <dt>{t.issuer}</dt>
            <dd>{policy.issuer}</dd>
          </div>
          <div>
            <dt>{t.audience}</dt>
            <dd>{policy.audience}</dd>
          </div>
          <div>
            <dt>{t.jwksUrl}</dt>
            <dd className="mono">{policy.jwks_url}</dd>
          </div>
        </>
      );
    case 'ip_access': {
      const allow = policy.allow ?? [];
      const deny = policy.deny ?? [];
      return (
        <>
          <div>
            <dt>{t.allow}</dt>
            <dd>{allow.length === 0 ? t.everyoneNotDenied : t.ranges(allow.length)}</dd>
          </div>
          <div>
            <dt>{t.deny}</dt>
            <dd>{deny.length === 0 ? t.none : t.ranges(deny.length)}</dd>
          </div>
        </>
      );
    }
    case 'cors':
      return (
        <>
          <div>
            <dt>{t.origins}</dt>
            <dd className="mono">{originSummary(policy.allow_origins)}</dd>
          </div>
          <div>
            <dt>{t.methods}</dt>
            <dd>{policy.allow_methods.join(', ')}</dd>
          </div>
          <div>
            <dt>{t.credentials}</dt>
            <dd>{policy.allow_credentials ? t.yes : t.no}</dd>
          </div>
        </>
      );
  }
}

export function PoliciesPage() {
  const { draft, dispatch } = useDraft();
  const [blocked, setBlocked] = useState<{ id: string; routes: string[] } | null>(null);
  const [filter, setFilter] = useState<Filter>('all');

  const onDelete = (id: string) => {
    const routes = referencingRoutes(draft, 'policy', id);
    if (routes.length > 0) {
      setBlocked({ id, routes });
      return;
    }
    setBlocked(null);
    dispatch({ type: 'deletePolicy', id });
  };

  const policies = draft.spec.policies;
  const count = (kind: PolicyKind) => policies.filter((p) => p.kind === kind).length;
  const shown = filter === 'all' ? policies : policies.filter((p) => p.kind === filter);
  const secondary = `${buttonStyles.button} ${buttonStyles.secondary}`;

  return (
    <>
      <PageHeader
        title={t.title}
        actions={
          <>
            <Link to={newPolicyPath('local_rate_limit')} className={`${buttonStyles.button} ${buttonStyles.primary}`}>
              <Plus aria-hidden="true" />
              {t.newRateLimit}
            </Link>
            <Link to={newPolicyPath('jwt')} className={secondary}>
              <Plus aria-hidden="true" />
              {t.newJwt}
            </Link>
            <Link to={newPolicyPath('ip_access')} className={secondary}>
              <Plus aria-hidden="true" />
              {t.newIpAccess}
            </Link>
            <Link to={newPolicyPath('cors')} className={secondary}>
              <Plus aria-hidden="true" />
              {t.newCors}
            </Link>
          </>
        }
      />
      {policies.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <>
          <div className={r.toolbar}>
            <Segmented
              label={t.filterLabel}
              value={filter}
              onChange={setFilter}
              options={[
                { value: 'all', label: t.filterAll, count: policies.length },
                { value: 'local_rate_limit', label: t.filterRateLimit, count: count('local_rate_limit') },
                { value: 'jwt', label: t.filterJwt, count: count('jwt') },
                { value: 'ip_access', label: t.filterIpAccess, count: count('ip_access') },
                { value: 'cors', label: t.filterCors, count: count('cors') },
              ]}
            />
          </div>
          {shown.length === 0 ? (
            <p className={r.empty}>{t.noneMatch}</p>
          ) : (
            <ul className={r.list}>
              {shown.map((policy) => {
                const usedBy = referencingRoutes(draft, 'policy', policy.id);
                const Icon = ICONS[policy.kind];
                return (
                  <li key={policy.id} className={r.item}>
                    <div className={r.ticket}>
                      <div className={r.identity}>
                        <span className={r.tile} aria-hidden="true">
                          <Icon />
                        </span>
                        <div className={r.titleBlock}>
                          <h2 className={r.itemTitle}>{policy.id}</h2>
                          <div className={r.chips}>
                            <Badge tone="primary">{policyKindLabel(policy.kind)}</Badge>
                            {policy.kind === 'local_rate_limit' && <Badge tone="neutral">{strings.status.perNode}</Badge>}
                          </div>
                        </div>
                      </div>
                      <dl className={r.facts}>
                        <Facts policy={policy} />
                        <div>
                          <dt>{t.usedBy}</dt>
                          <dd>{usedBy.length === 0 ? t.unused : usedBy.join(', ')}</dd>
                        </div>
                      </dl>
                      <div className={r.actions}>
                        <Link
                          to={policyEditPath(policy.id)}
                          className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                          aria-label={`${t.edit} ${policy.id}`}
                        >
                          <Pencil aria-hidden="true" />
                          {t.edit}
                        </Link>
                        <Button variant="danger" aria-label={`${t.delete} ${policy.id}`} onPress={() => onDelete(policy.id)}>
                          <Trash2 aria-hidden="true" />
                          {t.delete}
                        </Button>
                      </div>
                    </div>
                    {policy.kind === 'local_rate_limit' && <p className={r.note}>{t.perNodeNote}</p>}
                    {blocked?.id === policy.id && (
                      <p className={r.blocked} role="alert">
                        {t.deleteBlocked(blocked.routes)}
                      </p>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
    </>
  );
}
```


- [ ] **Step 10: Use `policyKindLabel` wherever a policy kind is named**

In `apps/web-console/src/pages/routes/RouteEditorPage.tsx` (1 of 2), replace:

```tsx
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
import {
  ALL_METHODS,
```

with:

```tsx
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
import { policyKindLabel } from '../policies/policyKind';
import {
  ALL_METHODS,
```

In `apps/web-console/src/pages/routes/RouteEditorPage.tsx` (2 of 2), replace:

```tsx
                    onChange={() => update('policyIds', toggle(form.policyIds, policy.id))}
                  />
                  {policy.id} ({policy.kind === 'jwt' ? strings.policies.kindJwt : strings.policies.kindRateLimit})
                </label>
              ))}
```

with:

```tsx
                    onChange={() => update('policyIds', toggle(form.policyIds, policy.id))}
                  />
                  {policy.id} ({policyKindLabel(policy.kind)})
                </label>
              ))}
```


In `apps/web-console/src/pages/routes/RouteInspector.tsx` (1 of 2), replace:

```tsx
import buttonStyles from '../../ui/Button.module.css';
import { ConfirmDialog } from '../../ui/ConfirmDialog';
import { matchSummary, routeIndex, routeMethods } from './routeView';
import styles from './RouteInspector.module.css';
```

with:

```tsx
import buttonStyles from '../../ui/Button.module.css';
import { ConfirmDialog } from '../../ui/ConfirmDialog';
import { policyKindLabel } from '../policies/policyKind';
import { matchSummary, routeIndex, routeMethods } from './routeView';
import styles from './RouteInspector.module.css';
```

In `apps/web-console/src/pages/routes/RouteInspector.tsx` (2 of 2), replace:

```tsx
                    <span className={styles.meta}>
                      {' '}
                      · {policy.kind === 'jwt' ? strings.policies.kindJwt : strings.policies.kindRateLimit}
                    </span>
                  )}
```

with:

```tsx
                    <span className={styles.meta}>
                      {' '}
                      · {policyKindLabel(policy.kind)}
                    </span>
                  )}
```


In `apps/web-console/src/shell/FindInDraft.tsx` (1 of 2), replace:

```tsx
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { policyEditPath, routePath, upstreamEditPath } from '../paths';
import styles from './FindInDraft.module.css';
```

with:

```tsx
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { policyKindLabel } from '../pages/policies/policyKind';
import { policyEditPath, routePath, upstreamEditPath } from '../paths';
import styles from './FindInDraft.module.css';
```

In `apps/web-console/src/shell/FindInDraft.tsx` (2 of 2), replace:

```tsx
        kind: 'policy' as const,
        id: p.id,
        detail: p.kind === 'jwt' ? strings.policies.kindJwt : strings.policies.kindRateLimit,
        href: policyEditPath(p.id),
      })),
```

with:

```tsx
        kind: 'policy' as const,
        id: p.id,
        detail: policyKindLabel(p.kind),
        href: policyEditPath(p.id),
      })),
```


- [ ] **Step 11: Run the tests to see them pass**

Run: `cd apps/web-console && pnpm vitest run src/ui/listText.test.ts src/pages/policies/policyForm.test.ts src/schema/schemaCheck.test.ts src/pages/policies/PolicyEditorPage.test.tsx src/pages/policies/PoliciesPage.test.tsx`
Expected: `Test Files  5 passed (5)`, `Tests  52 passed (52)`.

- [ ] **Step 12: Run the console checks**

Run: `cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm test`
Expected: `Contract types are up to date.`; `tsc` and `eslint` print nothing; Vitest `Test Files  40 passed (40)` and `Tests  543 passed (543)`.

- [ ] **Step 13: Commit**

```bash
git add apps/web-console/src/i18n/strings.ts \
  apps/web-console/src/ui/listText.ts \
  apps/web-console/src/pages/policies/policyKind.ts \
  apps/web-console/src/pages/policies/policyForm.ts \
  apps/web-console/src/schema/schemaCheck.ts \
  apps/web-console/src/paths.ts \
  apps/web-console/src/pages/policies/PolicyEditorPage.tsx \
  apps/web-console/src/pages/policies/PoliciesPage.tsx \
  apps/web-console/src/pages/routes/RouteEditorPage.tsx \
  apps/web-console/src/pages/routes/RouteInspector.tsx \
  apps/web-console/src/shell/FindInDraft.tsx \
  apps/web-console/src/ui/listText.test.ts \
  apps/web-console/src/pages/policies/policyForm.test.ts \
  apps/web-console/src/schema/schemaCheck.test.ts \
  apps/web-console/src/pages/policies/PolicyEditorPage.test.tsx \
  apps/web-console/src/pages/policies/PoliciesPage.test.tsx
git commit -m "Edit IP access and CORS policies in the console

Policy editor forms for ip_access (allow and deny, one range per line)
and cors (origins, methods, lowercased header lists, credentials, max
age), with line-numbered entry issues and an immediate wildcard-with-
credentials warning. The Policies page counts, filters and describes
the new kinds; policyKindLabel names a kind everywhere. The schema
check filters four branches and explains CIDR, header-name, list-size
and empty ip_access problems. listText holds the shared list helpers."
```


### Task 9: Console listeners and client IP, route editor note, explain preflight, Playwright

**Files:**
- Modify: `apps/web-console/src/i18n/strings.ts`
- Modify: `apps/web-console/src/paths.ts`
- Modify: `apps/web-console/src/shell/nav.ts`
- Modify: `apps/web-console/src/draft/reducer.ts`
- Create: `apps/web-console/src/pages/listeners/listenerForm.ts`
- Create: `apps/web-console/src/pages/listeners/ListenersPage.tsx`
- Create: `apps/web-console/src/pages/listeners/ListenerEditorPage.tsx`
- Modify: `apps/web-console/src/routes.tsx`
- Modify: `apps/web-console/src/pages/routes/RouteEditorPage.tsx`
- Modify: `apps/web-console/src/api/types.ts`
- Modify: `apps/web-console/src/pages/explain/ExplainPage.tsx`
- Modify: `apps/web-console/src/draft/reducer.test.ts`
- Create: `apps/web-console/src/pages/listeners/listenerForm.test.ts`
- Create: `apps/web-console/src/pages/listeners/ListenersPage.test.tsx`
- Create: `apps/web-console/src/pages/listeners/ListenerEditorPage.test.tsx`
- Modify: `apps/web-console/src/shell/AppShell.test.tsx`
- Modify: `apps/web-console/src/pages/idSafety.test.tsx`
- Modify: `apps/web-console/src/pages/routes/RouteEditorPage.test.tsx`
- Modify: `apps/web-console/src/pages/explain/ExplainPage.test.tsx`
- Modify: `apps/web-console/tests/e2e/console.spec.ts`
- Modify: `apps/web-console/tests/e2e-local/local-console.spec.ts`

**Interfaces:**
- Consumes: Task 1 types `Listener`, `ClientIp`; Task 8 `listEntries`/`entryLine` (`src/ui/listText.ts`), `policyKindLabel`, the CIDR message of `checkSchema`; Task 7 gatewayd explain JSON: `match.cors_preflight` is `{ policy_id: string, status: 204 | 403, reason: null | 'origin_not_allowed' | 'method_not_allowed' | 'headers_not_allowed' }`, present only for a CORS preflight on a route with a `cors` policy; the local console (Task 10) passes it through unchanged.
- Produces:
  - `src/paths.ts`: `listenersPath = '/reverse-proxy/entrypoints'`; `listenerEditPath(id: string) => '/reverse-proxy/entrypoints/<encoded id>/edit'`.
  - `src/draft/reducer.ts`: action `{ type: 'setListenerClientIp'; listenerId: string; clientIp: ClientIp | null }` (null removes `client_ip`; an unknown listener leaves the state unchanged).
  - `src/pages/listeners/listenerForm.ts`: `type ForwardedHeader = NonNullable<ClientIp['header']>`; `interface ListenerForm { trust: boolean; trustedProxies: string; header: ForwardedHeader; maxHops: string }`; `toForm(listener: Listener): ListenerForm`; `fromForm(form: ListenerForm, original: Listener): ClientIp | null` (writes `header` and `max_hops` only when not the default or already written); `clientIpSummary(listener: Listener): string`.
  - `src/pages/listeners/ListenersPage.tsx` (`ListenersPage`) and `ListenerEditorPage.tsx` (`ListenerEditorPage`), lazy routes `reverse-proxy/entrypoints` and `reverse-proxy/entrypoints/:listenerId/edit`; the nav entry `EntryPoints & Listeners` is no longer planned (13 planned pages, 12 group children).
  - `src/api/types.ts`: `ExplainMatch.cors_preflight?: { policy_id: string; status: 204 | 403; reason: null | 'origin_not_allowed' | 'method_not_allowed' | 'headers_not_allowed' }`.
  - Element ids used by Playwright: `listener-trusted-proxies` (+ `-help`, `-issues`), `listener-header`, `listener-max-hops` (+ `-help`, `-issues`).

- [ ] **Step 1: Write the failing tests**

In `apps/web-console/src/draft/reducer.test.ts`, replace:

```ts
});

describe('idInUse', () => {
  it('ignores the resource being edited', () => {
```

with:

```ts
});

describe('setListenerClientIp', () => {
  const clientIp = { trusted_proxies: ['10.0.0.0/8'], max_hops: 2 };

  it('sets a copy of client_ip on one listener and removes it with null', () => {
    const set = draftReducer(fresh(), { type: 'setListenerClientIp', listenerId: 'http', clientIp });
    expect(set.draft.spec.listeners[0]!.client_ip).toEqual(clientIp);
    expect(set.draft.spec.listeners[0]!.client_ip).not.toBe(clientIp);
    expect(set.dirty).toBe(true);
    const removed = draftReducer(set, { type: 'setListenerClientIp', listenerId: 'http', clientIp: null });
    expect('client_ip' in removed.draft.spec.listeners[0]!).toBe(false);
    expect(removed.dirty).toBe(false);
  });

  it('ignores a listener that is not in the draft', () => {
    const state = fresh();
    expect(draftReducer(state, { type: 'setListenerClientIp', listenerId: 'nope', clientIp })).toBe(state);
  });
});

describe('idInUse', () => {
  it('ignores the resource being edited', () => {
```


Create `apps/web-console/src/pages/listeners/listenerForm.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import type { Listener } from '../../contract/native-config';
import { clientIpSummary, fromForm, toForm } from './listenerForm';

const plain: Listener = { id: 'http', address: '127.0.0.1:8080', protocol: 'HTTP', http2: false };
const trusted: Listener = { ...plain, client_ip: { trusted_proxies: ['10.0.0.0/8', '2001:db8:10::/48'] } };

describe('listenerForm', () => {
  it('starts untrusted with the defaults when the listener has no client_ip', () => {
    expect(toForm(plain)).toEqual({ trust: false, trustedProxies: '', header: 'x_forwarded_for', maxHops: '1' });
    expect(fromForm(toForm(plain), plain)).toBeNull();
  });

  it('saves an untouched listener unchanged, without writing defaults', () => {
    expect(fromForm(toForm(trusted), trusted)).toEqual(trusted.client_ip);
    const explicit: Listener = {
      ...plain,
      client_ip: { trusted_proxies: ['10.0.0.0/8'], header: 'x_forwarded_for', max_hops: 1 },
    };
    expect(fromForm(toForm(explicit), explicit)).toEqual(explicit.client_ip);
  });

  it('writes one range per line, the header and the hop count', () => {
    const form = { trust: true, trustedProxies: ' 10.0.0.0/8\n\n192.0.2.0/24 ', header: 'forwarded' as const, maxHops: '3' };
    expect(fromForm(form, plain)).toEqual({
      trusted_proxies: ['10.0.0.0/8', '192.0.2.0/24'],
      header: 'forwarded',
      max_hops: 3,
    });
  });

  it('keeps the previous hop count when the text is not a whole number', () => {
    const before: Listener = { ...plain, client_ip: { trusted_proxies: ['10.0.0.0/8'], max_hops: 2 } };
    expect(fromForm({ ...toForm(before), maxHops: '2.5' }, before)?.max_hops).toBe(2);
  });

  it('summarises the client IP source', () => {
    expect(clientIpSummary(plain)).toBe('Connection address');
    expect(clientIpSummary(trusted)).toBe('From X-Forwarded-For via 2 trusted ranges, up to 1 hop');
    expect(
      clientIpSummary({ ...plain, client_ip: { trusted_proxies: ['10.0.0.0/8'], header: 'forwarded', max_hops: 2 } }),
    ).toBe('From Forwarded via 1 trusted range, up to 2 hops');
  });
});
```


Create `apps/web-console/src/pages/listeners/ListenersPage.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { strings } from '../../i18n/strings';
import { renderApp } from '../../test/renderApp';
import { renderWithDraft } from '../../test/renderWithDraft';
import { ListenersPage } from './ListenersPage';

describe('Listeners page', () => {
  it('is a real page in the Reverse Proxy group, no longer planned', async () => {
    const { user } = renderApp('/');
    const nav = await screen.findByRole('navigation', { name: strings.nav.main });
    await user.click(within(nav).getByRole('button', { name: 'Reverse Proxy & Ingress Controller' }));
    await user.click(within(nav).getByRole('link', { name: /^EntryPoints & Listeners/ }));
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: 'http' })).toBeInTheDocument();
  });

  it('shows one card per listener with its bind settings and client IP source', () => {
    const draft = loadExampleConfig();
    draft.spec.listeners.push({
      id: 'public',
      address: '0.0.0.0:8443',
      protocol: 'HTTPS',
      http2: true,
      tls: { certificate_file: '/etc/gateway/cert.pem', private_key_file: '/etc/gateway/key.pem' },
      client_ip: { trusted_proxies: ['10.0.0.0/8', '2001:db8:10::/48'], header: 'forwarded', max_hops: 2 },
    });
    renderWithDraft(<ListenersPage />, draft);
    const http = screen.getByRole('heading', { name: 'http' }).closest('li')!;
    expect(within(http).getByText('127.0.0.1:8080')).toBeInTheDocument();
    expect(within(http).getByText('Connection address')).toBeInTheDocument();
    const pub = screen.getByRole('heading', { name: 'public' }).closest('li')!;
    expect(within(pub).getByText('HTTPS')).toBeInTheDocument();
    expect(within(pub).getByText('Certificate and key files set')).toBeInTheDocument();
    expect(within(pub).getByText('From Forwarded via 2 trusted ranges, up to 2 hops')).toBeInTheDocument();
    expect(within(pub).getByRole('link', { name: 'Edit public' })).toHaveAttribute(
      'href',
      '/reverse-proxy/entrypoints/public/edit',
    );
  });

  it('says so when the draft has no listeners', () => {
    const draft = loadExampleConfig();
    draft.spec.listeners = [];
    renderWithDraft(<ListenersPage />, draft);
    expect(screen.getByText('No listeners in this draft.')).toBeInTheDocument();
    expect(screen.queryByRole('list')).toBeNull();
  });
});
```


Create `apps/web-console/src/pages/listeners/ListenerEditorPage.test.tsx`:

```tsx
import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

const clientIpFact = () =>
  within(screen.getByRole('heading', { name: 'http' }).closest('li')!)
    .getByText('Client IP')
    .closest('div')!
    .querySelector('dd')!.textContent;

describe('listener editor', () => {
  it('shows the bind settings read-only with the restart note', async () => {
    renderApp('/reverse-proxy/entrypoints/http/edit');
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit listener http' })).toBeInTheDocument();
    expect(
      screen.getByText('Address, protocol, HTTP/2 and TLS need a restart; change them in the configuration file.'),
    ).toBeInTheDocument();
    expect(screen.getByText('127.0.0.1:8080')).toBeInTheDocument();
    expect(screen.queryByLabelText('Trusted proxies')).toBeNull();
  });

  it('writes client_ip when trust is turned on and removes it when turned off', async () => {
    const { user, router } = renderApp('/reverse-proxy/entrypoints/http/edit');
    await user.click(await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' }));
    const proxies = screen.getByLabelText('Trusted proxies');
    // An empty list is reported at once, as in every editor's edit mode.
    expect(proxies).toHaveAccessibleDescription(
      'Only connections from these ranges may report the client address. Forwarding headers from anyone else are removed. Add at least 1 item.',
    );
    await user.type(proxies, '10.0.0.0/8{Enter}2001:db8:10::/48');
    expect(proxies).toHaveAttribute('aria-invalid', 'false');
    await user.selectOptions(screen.getByLabelText('Header'), 'forwarded');
    const hops = screen.getByLabelText('Maximum hops');
    expect(hops).toHaveValue('1');
    await user.clear(hops);
    await user.type(hops, '2');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints');
    expect(clientIpFact()).toBe('From Forwarded via 2 trusted ranges, up to 2 hops');

    await act(() => router.navigate('/reverse-proxy/entrypoints/http/edit'));
    const trust = await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' });
    expect(trust).toBeChecked();
    expect(screen.getByLabelText('Trusted proxies')).toHaveValue('10.0.0.0/8\n2001:db8:10::/48');
    await user.click(trust);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' });
    expect(clientIpFact()).toBe('Connection address');
  });

  it('shows a bad range with its line and allows saving; a bad hop count blocks saving', async () => {
    const { user, router } = renderApp('/reverse-proxy/entrypoints/http/edit');
    await user.click(await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' }));
    const proxies = screen.getByLabelText('Trusted proxies');
    await user.type(proxies, '10.0.0.0/8{Enter}{Enter}proxy.internal');
    expect(proxies).toHaveAccessibleDescription(/Line 3: Must be an IPv4 or IPv6 address or CIDR range/);
    const hops = screen.getByLabelText('Maximum hops');
    await user.clear(hops);
    await user.type(hops, 'two');
    expect(hops).toHaveAccessibleDescription(/Maximum hops must be a whole number such as 2\./);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints/http/edit');
    expect(hops).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Maximum hops must be a whole number such as 2.');
    await user.clear(hops);
    await user.type(hops, '11');
    expect(hops).toHaveAccessibleDescription(/Value must be <= 10\./);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
  });

  it('returns to the list for a listener that is not in the draft', async () => {
    const { router } = renderApp('/reverse-proxy/entrypoints/nope/edit');
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints');
  });
});
```


In `apps/web-console/src/shell/AppShell.test.tsx`, replace:

```tsx
  });

  it('has twelve Reverse Proxy children and fourteen planned pages', () => {
    const group = navigation.find((e) => 'children' in e);
    expect(group && 'children' in group ? group.children.length : 0).toBe(12);
    expect(plannedItems().length).toBe(14);
  });

```

with:

```tsx
  });

  it('has twelve Reverse Proxy children and thirteen planned pages', () => {
    const group = navigation.find((e) => 'children' in e);
    expect(group && 'children' in group ? group.children.length : 0).toBe(12);
    // EntryPoints & Listeners became a real page in E1a.
    expect(plannedItems().length).toBe(13);
    expect(plannedItems().map((item) => item.path)).not.toContain('/reverse-proxy/entrypoints');
  });

```


In `apps/web-console/src/pages/idSafety.test.tsx` (1 of 2), replace:

```tsx
import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../test/renderApp';

```

with:

```tsx
import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { draftResponse, fakeApi } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';

```

In `apps/web-console/src/pages/idSafety.test.tsx` (2 of 2), replace:

```tsx
});

describe('Reset while an editor is open', () => {
  const editorsWithItem = [
```

with:

```tsx
});

describe('listener URLs', () => {
  it('opens the editor of a listener whose ID contains a slash, and saves it', async () => {
    const api = fakeApi();
    const odd = draftResponse(1);
    odd.draft.spec.listeners[0]!.id = 'edge/1';
    odd.draft.spec.routes[0]!.listener_id = 'edge/1';
    api.getDraft.mockResolvedValue(odd);
    const { user, router } = renderApp('/reverse-proxy/entrypoints', api);
    await user.click(await screen.findByRole('link', { name: 'Edit edge/1' }));
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints/edge%2F1/edit');
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit listener edge/1' })).toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: 'Trust forwarding headers from these proxies' }));
    await user.type(screen.getByLabelText('Trusted proxies'), '10.0.0.0/8');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByText('From X-Forwarded-For via 1 trusted range, up to 1 hop')).toBeInTheDocument();
  });

  it('blocks saving a listener that a reset removed instead of navigating', async () => {
    const api = fakeApi();
    const renamed = draftResponse(1);
    renamed.draft.spec.listeners[0]!.id = 'edge';
    renamed.draft.spec.routes[0]!.listener_id = 'edge';
    api.getDraft.mockResolvedValue(renamed);
    const { user, router } = renderApp('/reverse-proxy/entrypoints/edge/edit', api);
    const trust = await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' });
    await user.click(screen.getByRole('button', { name: 'Reset to base file' }));
    await user.click(await screen.findByRole('button', { name: 'Reset draft' }));
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints/edge/edit');
    expect(trust).toHaveFocus();
    expect(formStatus()).toHaveTextContent(/^Not saved: This listener is no longer in the draft/);
  });
});

describe('Reset while an editor is open', () => {
  const editorsWithItem = [
```


In `apps/web-console/src/pages/routes/RouteEditorPage.test.tsx`, replace:

```tsx
    expect(await screen.findByRole('complementary', { name: 'orders' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/routes/orders');
  });

```

with:

```tsx
    expect(await screen.findByRole('complementary', { name: 'orders' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/routes/orders');
  });

  it('names every policy kind in step 4 and says IP access and CORS run before authentication', async () => {
    renderApp('/routes/echo-route/edit');
    const step = (await screen.findByText('Policies applied to this route')).closest('fieldset')!.parentElement!;
    expect(
      within(step).getByText('IP access and CORS run before authentication. A route can use one CORS policy.'),
    ).toBeInTheDocument();
    expect(within(step).getByRole('checkbox', { name: 'ip-limit (Local rate limit)' })).toBeChecked();
  });

```


In `apps/web-console/src/pages/explain/ExplainPage.test.tsx` (1 of 2), replace:

```tsx
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { draftResponse, fakeApi } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';
```

with:

```tsx
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import type { ExplainMatch } from '../../api/types';
import { draftResponse, fakeApi } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';
```

In `apps/web-console/src/pages/explain/ExplainPage.test.tsx` (2 of 2), replace:

```tsx
  });

  it('explains that the page needs the local console in example mode', async () => {
    renderApp('/explain');
```

with:

```tsx
  });

  it('shows the CORS preflight answer when gatewayd reports one', async () => {
    const api = fakeApi();
    const answer = (cors_preflight: NonNullable<ExplainMatch['cors_preflight']>): ExplainMatch => ({
      version: 1,
      valid: true,
      matched: true,
      evaluation_scope: 'static-routing-only',
      listener_id: 'http',
      route_id: 'echo-route',
      action: { type: 'forward', backend_refs: [{ backend_id: 'echo', weight: 1 }] },
      policy_ids: ['web-app'],
      plugin_ids: [],
      cors_preflight,
    });
    api.explain
      .mockResolvedValueOnce(answer({ policy_id: 'web-app', status: 204, reason: null }))
      .mockResolvedValueOnce(answer({ policy_id: 'web-app', status: 403, reason: 'origin_not_allowed' }));
    const { user } = renderApp('/explain', api);
    await user.selectOptions(await screen.findByLabelText('Method'), 'OPTIONS');
    await user.type(
      screen.getByLabelText('Headers'),
      'Origin: https://app.example.com{Enter}Access-Control-Request-Method: POST',
    );
    await user.click(screen.getByRole('button', { name: 'Explain request' }));
    const result = await screen.findByRole('region', { name: 'Result' });
    expect(within(result).getByText('CORS preflight')).toBeInTheDocument();
    expect(within(result).getByText('Answered by the gateway: 204')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Explain request' }));
    // A new answer replaces the result region.
    const refused = await screen.findByRole('region', { name: 'Result' });
    expect(await within(refused).findByText('Refused: 403, origin not allowed')).toBeInTheDocument();
  });

  it('has no CORS preflight row for an ordinary request', async () => {
    const { user } = renderApp('/explain', fakeApi());
    await user.click(await screen.findByRole('button', { name: 'Explain request' }));
    const result = await screen.findByRole('region', { name: 'Result' });
    expect(within(result).queryByText('CORS preflight')).toBeNull();
  });

  it('explains that the page needs the local console in example mode', async () => {
    renderApp('/explain');
```


- [ ] **Step 2: Run them to see them fail**

Run: `cd apps/web-console && pnpm vitest run src/draft/reducer.test.ts src/pages/listeners/listenerForm.test.ts src/pages/listeners/ListenersPage.test.tsx src/pages/listeners/ListenerEditorPage.test.tsx src/shell/AppShell.test.tsx src/pages/idSafety.test.tsx src/pages/routes/RouteEditorPage.test.tsx src/pages/explain/ExplainPage.test.tsx`
Expected: `Test Files  8 failed (8)`, `Tests  11 failed | 65 passed (76)`. `listenerForm.test.ts` and `ListenersPage.test.tsx` fail to load (the modules do not exist). Failing tests: `setListenerClientIp > sets a copy of client_ip on one listener and removes it with null`, `ignores a listener that is not in the draft`; `listener editor > shows the bind settings read-only with the restart note`, `writes client_ip when trust is turned on and removes it when turned off`, `shows a bad range with its line and allows saving; a bad hop count blocks saving`, `returns to the list for a listener that is not in the draft`; `app shell > has twelve Reverse Proxy children and thirteen planned pages`; `listener URLs > opens the editor of a listener whose ID contains a slash, and saves it`, `blocks saving a listener that a reset removed instead of navigating`; `route editor > names every policy kind in step 4 and says IP access and CORS run before authentication`; `Explain page > shows the CORS preflight answer when gatewayd reports one`.

- [ ] **Step 3: Add the strings**

In `apps/web-console/src/i18n/strings.ts` (1 of 3), replace:

```ts
    policies: 'Policies applied to this route',
    noPoliciesDefined: 'No policies are defined in this draft.',
    extraMatches: (count: number) =>
      `This route has ${count} matches. The editor changes the first one; the others are kept unchanged.`,
```

with:

```ts
    policies: 'Policies applied to this route',
    noPoliciesDefined: 'No policies are defined in this draft.',
    policyOrderNote: 'IP access and CORS run before authentication. A route can use one CORS policy.',
    extraMatches: (count: number) =>
      `This route has ${count} matches. The editor changes the first one; the others are kept unchanged.`,
```

In `apps/web-console/src/i18n/strings.ts` (2 of 3), replace:

```ts
    keepEditing: 'Keep editing',
    discard: 'Discard changes',
  },

```

with:

```ts
    keepEditing: 'Keep editing',
    discard: 'Discard changes',
  },

  listeners: {
    title: 'EntryPoints & Listeners',
    empty: 'No listeners in this draft.',
    address: 'Address',
    protocol: 'Protocol',
    http2: 'HTTP/2',
    tls: 'TLS',
    tlsFiles: 'Certificate and key files set',
    tlsNone: 'None',
    yes: 'Yes',
    no: 'No',
    clientIp: 'Client IP',
    connectionAddress: 'Connection address',
    headerName: (header: 'x_forwarded_for' | 'forwarded') =>
      header === 'forwarded' ? 'Forwarded' : 'X-Forwarded-For',
    clientIpSummary: (header: string, ranges: number, hops: number) =>
      `From ${header} via ${ranges} trusted range${ranges === 1 ? '' : 's'}, up to ${hops} hop${hops === 1 ? '' : 's'}`,
    edit: 'Edit',
    editTitle: (id: string) => `Edit listener ${id}`,
    bindSettings: 'Bind settings',
    restartNote: 'Address, protocol, HTTP/2 and TLS need a restart; change them in the configuration file.',
    trust: 'Trust forwarding headers from these proxies',
    trustedProxies: 'Trusted proxies',
    trustedProxiesHelp:
      'Only connections from these ranges may report the client address. Forwarding headers from anyone else are removed.',
    header: 'Header',
    maxHops: 'Maximum hops',
    maxHopsHelp: 'How many proxies, besides the one connecting, a request may pass.',
    maxHopsInvalid: 'Maximum hops must be a whole number such as 2.',
    lineIssue: (line: number, message: string) => `Line ${line}: ${message}`,
    goneFromDraft: 'This listener is no longer in the draft (the draft was reset).',
    save: 'Save to draft',
    cancel: 'Cancel',
  },

```

In `apps/web-console/src/i18n/strings.ts` (3 of 3), replace:

```ts
    stale: 'The draft changed after this result. Explain the request again to see the current answer.',
    invalidHeader: (line: string) => `"${line}" is not in the form Name: Value.`,
    requiresLocal: 'Explain needs the local console (U2). Start zaaf-console to use it.',
  },
```

with:

```ts
    stale: 'The draft changed after this result. Explain the request again to see the current answer.',
    invalidHeader: (line: string) => `"${line}" is not in the form Name: Value.`,
    corsPreflight: 'CORS preflight',
    preflightAllowed: 'Answered by the gateway: 204',
    preflightDenied: (reason: string) => `Refused: 403, ${reason.replace(/_/g, ' ')}`,
    requiresLocal: 'Explain needs the local console (U2). Start zaaf-console to use it.',
  },
```


- [ ] **Step 4: Add the listener paths and take the page out of the planned list**

In `apps/web-console/src/paths.ts`, replace:

```ts
export const upstreamsPath = '/upstreams';
export const policiesPath = '/policies';

export const routePath = (id: string) => `/routes/${segment(id)}`;
export const routeEditPath = (id: string) => `/routes/${segment(id)}/edit`;
export const upstreamEditPath = (id: string) => `/upstreams/${segment(id)}/edit`;
export const policyEditPath = (id: string) => `/policies/${segment(id)}/edit`;
export const newPolicyPath = (kind: 'local_rate_limit' | 'jwt' | 'ip_access' | 'cors') => `/policies/new/${kind}`;

```

with:

```ts
export const upstreamsPath = '/upstreams';
export const policiesPath = '/policies';
export const listenersPath = '/reverse-proxy/entrypoints';

export const routePath = (id: string) => `/routes/${segment(id)}`;
export const routeEditPath = (id: string) => `/routes/${segment(id)}/edit`;
export const upstreamEditPath = (id: string) => `/upstreams/${segment(id)}/edit`;
export const policyEditPath = (id: string) => `/policies/${segment(id)}/edit`;
export const listenerEditPath = (id: string) => `/reverse-proxy/entrypoints/${segment(id)}/edit`;
export const newPolicyPath = (kind: 'local_rate_limit' | 'jwt' | 'ip_access' | 'cors') => `/policies/new/${kind}`;

```


In `apps/web-console/src/shell/nav.ts`, replace:

```ts
        },
      },
      {
        label: 'EntryPoints & Listeners',
        path: rp('entrypoints'),
        planned: {
          description: 'Bind address, protocol, trusted proxies, limits and TLS defaults, showing which changes need a restart.',
          prerequisites: 'R1, R4; FR-59.',
        },
      },
      {
        label: 'HTTP Routers',
```

with:

```ts
        },
      },
      // E1a: listeners and their client IP settings. Bind settings stay read-only (restart).
      { label: 'EntryPoints & Listeners', path: rp('entrypoints') },
      {
        label: 'HTTP Routers',
```


- [ ] **Step 5: Add the reducer action**

In `apps/web-console/src/draft/reducer.ts` (1 of 3), replace:

```ts
import type { Backend, GatewayConfig, Policy, Route } from '../contract/native-config';
import { idInUse, referencingRoutes } from './references';

```

with:

```ts
import type { Backend, ClientIp, GatewayConfig, Policy, Route } from '../contract/native-config';
import { idInUse, referencingRoutes } from './references';

```

In `apps/web-console/src/draft/reducer.ts` (2 of 3), replace:

```ts
  | { type: 'upsertPolicy'; previousId: string | null; policy: Policy }
  | { type: 'deletePolicy'; id: string }
  | { type: 'reset' }
  /** Replace the whole draft, e.g. with the server copy after a save conflict. */
```

with:

```ts
  | { type: 'upsertPolicy'; previousId: string | null; policy: Policy }
  | { type: 'deletePolicy'; id: string }
  /** Sets a listener's `client_ip`, or removes the key with `null`. Bind settings are never edited. */
  | { type: 'setListenerClientIp'; listenerId: string; clientIp: ClientIp | null }
  | { type: 'reset' }
  /** Replace the whole draft, e.g. with the server copy after a save conflict. */
```

In `apps/web-console/src/draft/reducer.ts` (3 of 3), replace:

```ts
    }

    case 'deletePolicy': {
      if (!draft.spec.policies.some((p) => p.id === action.id)) return state;
```

with:

```ts
    }

    case 'setListenerClientIp': {
      const { listenerId, clientIp } = action;
      if (!draft.spec.listeners.some((l) => l.id === listenerId)) return state;
      const listeners = draft.spec.listeners.map((listener) => {
        if (listener.id !== listenerId) return listener;
        const next = { ...listener };
        if (clientIp === null) delete next.client_ip;
        else next.client_ip = structuredClone(clientIp);
        return next;
      });
      return commit(state, { ...draft, spec: { ...draft.spec, listeners } });
    }

    case 'deletePolicy': {
      if (!draft.spec.policies.some((p) => p.id === action.id)) return state;
```


- [ ] **Step 6: Add the listener form, list page and editor**

Create `apps/web-console/src/pages/listeners/listenerForm.ts`:

```ts
import type { ClientIp, Listener } from '../../contract/native-config';
import { strings } from '../../i18n/strings';
import { listEntries } from '../../ui/listText';
import { isWholeNumber } from '../routes/routeForm';

export type ForwardedHeader = NonNullable<ClientIp['header']>;

/** The listener editor's state: only `client_ip` is editable (bind settings need a restart). */
export interface ListenerForm {
  /** Off writes no `client_ip` key. */
  trust: boolean;
  /** One range per line. */
  trustedProxies: string;
  header: ForwardedHeader;
  maxHops: string;
}

export function toForm(listener: Listener): ListenerForm {
  const clientIp = listener.client_ip;
  return {
    trust: clientIp !== undefined,
    trustedProxies: (clientIp?.trusted_proxies ?? []).join('\n'),
    header: clientIp?.header ?? 'x_forwarded_for',
    maxHops: String(clientIp?.max_hops ?? 1),
  };
}

/**
 * The `client_ip` the form describes, or `null` when trust is off. `header` and `max_hops` are
 * written only when they differ from the default or were written before, so an untouched listener
 * saves unchanged. A maximum that is not a whole number is never coerced: the original (or the
 * default 1) is kept and the editor blocks saving.
 */
export function fromForm(form: ListenerForm, original: Listener): ClientIp | null {
  if (!form.trust) return null;
  const before = original.client_ip;
  const maxHops = isWholeNumber(form.maxHops) ? Number(form.maxHops) : (before?.max_hops ?? 1);
  return {
    trusted_proxies: listEntries(form.trustedProxies),
    ...(form.header !== 'x_forwarded_for' || before?.header !== undefined ? { header: form.header } : {}),
    ...(maxHops !== 1 || before?.max_hops !== undefined ? { max_hops: maxHops } : {}),
  };
}

/** The "Client IP" fact of a listener card. */
export function clientIpSummary(listener: Listener): string {
  const t = strings.listeners;
  const clientIp = listener.client_ip;
  if (!clientIp) return t.connectionAddress;
  return t.clientIpSummary(
    t.headerName(clientIp.header ?? 'x_forwarded_for'),
    clientIp.trusted_proxies.length,
    clientIp.max_hops ?? 1,
  );
}
```


Create `apps/web-console/src/pages/listeners/ListenersPage.tsx`:

```tsx
import { EthernetPort, Pencil } from 'lucide-react';
import { Link } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { listenerEditPath } from '../../paths';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';
import { clientIpSummary } from './listenerForm';

const t = strings.listeners;

export function ListenersPage() {
  const { draft } = useDraft();
  const listeners = draft.spec.listeners;
  return (
    <>
      <PageHeader title={t.title} />
      {listeners.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <ul className={r.list}>
          {listeners.map((listener) => (
            <li key={listener.id} className={r.item}>
              <div className={r.ticket}>
                <div className={r.identity}>
                  <span className={r.tile} aria-hidden="true">
                    <EthernetPort />
                  </span>
                  <div className={r.titleBlock}>
                    <h2 className={r.itemTitle}>{listener.id}</h2>
                  </div>
                </div>
                <dl className={r.facts}>
                  <div>
                    <dt>{t.address}</dt>
                    <dd className="mono">{listener.address}</dd>
                  </div>
                  <div>
                    <dt>{t.protocol}</dt>
                    <dd>{listener.protocol}</dd>
                  </div>
                  <div>
                    <dt>{t.http2}</dt>
                    <dd>{listener.http2 ? t.yes : t.no}</dd>
                  </div>
                  <div>
                    <dt>{t.tls}</dt>
                    <dd>{listener.tls ? t.tlsFiles : t.tlsNone}</dd>
                  </div>
                  <div>
                    <dt>{t.clientIp}</dt>
                    <dd>{clientIpSummary(listener)}</dd>
                  </div>
                </dl>
                <div className={r.actions}>
                  <Link
                    to={listenerEditPath(listener.id)}
                    className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                    aria-label={`${t.edit} ${listener.id}`}
                  >
                    <Pencil aria-hidden="true" />
                    {t.edit}
                  </Link>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
```


Create `apps/web-console/src/pages/listeners/ListenerEditorPage.tsx`:

```tsx
import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import type { ClientIp, GatewayConfig } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { useRustIssues } from '../../local/LocalSync';
import { listenersPath } from '../../paths';
import { checkSchema, issuesUnder, unchangedIssues, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { entryLine } from '../../ui/listText';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
import { isWholeNumber } from '../routes/routeForm';
import { fromForm, toForm, type ForwardedHeader, type ListenerForm } from './listenerForm';

const t = strings.listeners;

function withClientIp(config: GatewayConfig, listenerId: string, clientIp: ClientIp | null): GatewayConfig {
  const listeners = config.spec.listeners.map((listener) => {
    if (listener.id !== listenerId) return listener;
    const next = { ...listener };
    if (clientIp === null) delete next.client_ip;
    else next.client_ip = clientIp;
    return next;
  });
  return { ...config, spec: { ...config.spec, listeners } };
}

/** Keyed by listener so going straight from one edit URL to another remounts the form. */
export function ListenerEditorPage() {
  const { listenerId } = useParams();
  return <ListenerEditor key={listenerId} />;
}

function ListenerEditor() {
  const { listenerId } = useParams();
  const { draft, dispatch } = useDraft();
  const rustIssues = useRustIssues();
  const navigate = useNavigate();
  const original = useMemo(
    () => draft.spec.listeners.find((l) => l.id === listenerId),
    // The original is captured once per listener; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [listenerId],
  );
  const [form, setForm] = useState<ListenerForm | null>(() => (original ? toForm(original) : null));
  const trustRef = useRef<HTMLInputElement>(null);
  const maxHopsRef = useRef<HTMLInputElement>(null);
  const blockedSubmit = useBlockedSubmit();
  // Navigate only after the guard has re-rendered with saving complete, so it does not block.
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to={listenersPath} replace />;

  const clientIp = fromForm(form, original);
  const candidateDraft = withClientIp(draft, original.id, clientIp);
  const index = draft.spec.listeners.findIndex((l) => l.id === original.id);
  const pointer = `/spec/listeners/${index}/client_ip`;
  // Editing an existing listener: issues are shown at once, as in the other editors' edit mode.
  const issues =
    index === -1
      ? []
      : issuesUnder([...checkSchema(candidateDraft), ...unchangedIssues(rustIssues, draft, candidateDraft)], pointer);
  const at = (name: string): SchemaIssue[] => issues.filter((i) => i.pointer === `${pointer}/${name}`);
  const proxyIssues: SchemaIssue[] = [
    ...at('trusted_proxies'),
    ...issues.flatMap((issue) => {
      const rest = issue.pointer.slice(`${pointer}/trusted_proxies/`.length);
      if (!issue.pointer.startsWith(`${pointer}/trusted_proxies/`) || !/^\d+$/.test(rest)) return [];
      return [{ ...issue, message: t.lineIssue(entryLine(form.trustedProxies, Number(rest)), issue.message) }];
    }),
  ];
  const badMaxHops = form.trust && !isWholeNumber(form.maxHops);
  const maxHopsIssues: SchemaIssue[] = badMaxHops
    ? [{ code: 'console.invalid_number', pointer: `${pointer}/max_hops`, message: t.maxHopsInvalid }]
    : at('max_hops');
  // The draft was reset while this editor was open, so saving would silently do nothing.
  const gone = index === -1;
  const dirty = JSON.stringify(form) !== JSON.stringify(toForm(original));

  const edit = (next: ListenerForm) => {
    setForm(next);
    blockedSubmit.clear();
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (gone) {
      blockedSubmit.block(trustRef.current, t.goneFromDraft);
      return;
    }
    if (badMaxHops) {
      blockedSubmit.block(maxHopsRef.current, t.maxHopsInvalid);
      return;
    }
    dispatch({ type: 'setListenerClientIp', listenerId: original.id, clientIp });
    setSavedTo(listenersPath);
  };

  const describedBy = (help: string, issueList: SchemaIssue[], issuesId: string) =>
    [help, issueList.length > 0 ? issuesId : undefined].filter(Boolean).join(' ');

  return (
    <>
      <PageHeader title={t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        {blockedSubmit.status}
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.bindSettings}</legend>
          <p className={f.help}>{t.restartNote}</p>
          <dl className={f.row}>
            <div className={f.field}>
              <dt className={f.label}>{t.address}</dt>
              <dd className="mono">{original.address}</dd>
            </div>
            <div className={f.field}>
              <dt className={f.label}>{t.protocol}</dt>
              <dd>{original.protocol}</dd>
            </div>
            <div className={f.field}>
              <dt className={f.label}>{t.http2}</dt>
              <dd>{original.http2 ? t.yes : t.no}</dd>
            </div>
            <div className={f.field}>
              <dt className={f.label}>{t.tls}</dt>
              <dd>{original.tls ? t.tlsFiles : t.tlsNone}</dd>
            </div>
          </dl>
        </fieldset>
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.clientIp}</legend>
          <label className={f.checkbox}>
            <input
              ref={trustRef}
              type="checkbox"
              checked={form.trust}
              onChange={(e) => edit({ ...form, trust: e.target.checked })}
            />
            {t.trust}
          </label>
          {form.trust && (
            <>
              <div className={f.field}>
                <label className={f.label} htmlFor="listener-trusted-proxies">
                  {t.trustedProxies}
                </label>
                <textarea
                  id="listener-trusted-proxies"
                  className={`${f.textarea} mono`}
                  rows={4}
                  spellCheck={false}
                  value={form.trustedProxies}
                  aria-invalid={proxyIssues.length > 0}
                  aria-describedby={describedBy('listener-trusted-proxies-help', proxyIssues, 'listener-trusted-proxies-issues')}
                  onChange={(e) => edit({ ...form, trustedProxies: e.target.value })}
                />
                <span id="listener-trusted-proxies-help" className={f.help}>
                  {t.trustedProxiesHelp}
                </span>
                <FieldIssues id="listener-trusted-proxies-issues" issues={proxyIssues} />
              </div>
              <div className={f.row}>
                <div className={f.field}>
                  <label className={f.label} htmlFor="listener-header">
                    {t.header}
                  </label>
                  <select
                    id="listener-header"
                    className={f.select}
                    value={form.header}
                    onChange={(e) => edit({ ...form, header: e.target.value as ForwardedHeader })}
                  >
                    <option value="x_forwarded_for">{t.headerName('x_forwarded_for')}</option>
                    <option value="forwarded">{t.headerName('forwarded')}</option>
                  </select>
                </div>
                <div className={f.field}>
                  <label className={f.label} htmlFor="listener-max-hops">
                    {t.maxHops}
                  </label>
                  <input
                    id="listener-max-hops"
                    ref={maxHopsRef}
                    className={f.input}
                    inputMode="numeric"
                    value={form.maxHops}
                    aria-invalid={maxHopsIssues.length > 0}
                    aria-describedby={describedBy('listener-max-hops-help', maxHopsIssues, 'listener-max-hops-issues')}
                    onChange={(e) => edit({ ...form, maxHops: e.target.value })}
                  />
                  <span id="listener-max-hops-help" className={f.help}>
                    {t.maxHopsHelp}
                  </span>
                  <FieldIssues id="listener-max-hops-issues" issues={maxHopsIssues} />
                </div>
              </div>
            </>
          )}
        </fieldset>
        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate(listenersPath)}>
            {t.cancel}
          </Button>
          <Button variant="primary" type="submit">
            {t.save}
          </Button>
        </div>
      </form>
      <UnsavedChangesGuard when={dirty && savedTo === null} />
    </>
  );
}
```


- [ ] **Step 7: Route the listener pages**

In `apps/web-console/src/routes.tsx` (1 of 2), replace:

```tsx
const ExplainPage = lazy(() => import('./pages/explain/ExplainPage').then((m) => ({ default: m.ExplainPage })));
const GatewaysPage = lazy(() => import('./pages/gateways/GatewaysPage').then((m) => ({ default: m.GatewaysPage })));
const PolicyEditorPage = lazy(() =>
  import('./pages/policies/PolicyEditorPage').then((m) => ({ default: m.PolicyEditorPage })),
```

with:

```tsx
const ExplainPage = lazy(() => import('./pages/explain/ExplainPage').then((m) => ({ default: m.ExplainPage })));
const GatewaysPage = lazy(() => import('./pages/gateways/GatewaysPage').then((m) => ({ default: m.GatewaysPage })));
const ListenersPage = lazy(() => import('./pages/listeners/ListenersPage').then((m) => ({ default: m.ListenersPage })));
const ListenerEditorPage = lazy(() =>
  import('./pages/listeners/ListenerEditorPage').then((m) => ({ default: m.ListenerEditorPage })),
);
const PolicyEditorPage = lazy(() =>
  import('./pages/policies/PolicyEditorPage').then((m) => ({ default: m.PolicyEditorPage })),
```

In `apps/web-console/src/routes.tsx` (2 of 2), replace:

```tsx
      { path: 'policies/new/:kind', element: page(<PolicyEditorPage />) },
      { path: 'policies/:policyId/edit', element: page(<PolicyEditorPage />) },
      { path: 'explain', element: page(<ExplainPage />) },
      { path: 'gateways', element: page(<GatewaysPage />) },
```

with:

```tsx
      { path: 'policies/new/:kind', element: page(<PolicyEditorPage />) },
      { path: 'policies/:policyId/edit', element: page(<PolicyEditorPage />) },
      { path: 'reverse-proxy/entrypoints', element: page(<ListenersPage />) },
      { path: 'reverse-proxy/entrypoints/:listenerId/edit', element: page(<ListenerEditorPage />) },
      { path: 'explain', element: page(<ExplainPage />) },
      { path: 'gateways', element: page(<GatewaysPage />) },
```


- [ ] **Step 8: Add the policy order note to route editor Step 4**

In `apps/web-console/src/pages/routes/RouteEditorPage.tsx`, replace:

```tsx
            {t.policy}
          </legend>
          {draft.spec.policies.length === 0 ? (
            <p className={f.help}>{t.noPoliciesDefined}</p>
```

with:

```tsx
            {t.policy}
          </legend>
          <p className={f.help}>{t.policyOrderNote}</p>
          {draft.spec.policies.length === 0 ? (
            <p className={f.help}>{t.noPoliciesDefined}</p>
```


- [ ] **Step 9: Show the CORS preflight answer in Explain**

In `apps/web-console/src/api/types.ts`, replace:

```ts
  policy_ids?: string[];
  plugin_ids?: string[];
}

```

with:

```ts
  policy_ids?: string[];
  plugin_ids?: string[];
  /**
   * Present when the request is a CORS preflight for a route that binds a `cors` policy (E1a): the
   * route was selected with Access-Control-Request-Method, and the gateway answers it locally.
   */
  cors_preflight?: {
    policy_id: string;
    status: 204 | 403;
    reason: null | 'origin_not_allowed' | 'method_not_allowed' | 'headers_not_allowed';
  };
}

```


In `apps/web-console/src/pages/explain/ExplainPage.tsx`, replace:

```tsx
            <dt>{t.policies}</dt>
            <dd>{result.policy_ids && result.policy_ids.length > 0 ? result.policy_ids.join(', ') : t.noPolicies}</dd>
            <dt>{t.upstreams}</dt>
            <dd>
```

with:

```tsx
            <dt>{t.policies}</dt>
            <dd>{result.policy_ids && result.policy_ids.length > 0 ? result.policy_ids.join(', ') : t.noPolicies}</dd>
            {result.cors_preflight && (
              <>
                <dt>{t.corsPreflight}</dt>
                <dd>
                  {result.cors_preflight.status === 204
                    ? t.preflightAllowed
                    : t.preflightDenied(result.cors_preflight.reason ?? 'origin_not_allowed')}
                </dd>
              </>
            )}
            <dt>{t.upstreams}</dt>
            <dd>
```


- [ ] **Step 10: Run the tests to see them pass**

Run: `cd apps/web-console && pnpm vitest run src/draft/reducer.test.ts src/pages/listeners/listenerForm.test.ts src/pages/listeners/ListenersPage.test.tsx src/pages/listeners/ListenerEditorPage.test.tsx src/shell/AppShell.test.tsx src/pages/idSafety.test.tsx src/pages/routes/RouteEditorPage.test.tsx src/pages/explain/ExplainPage.test.tsx`
Expected: `Test Files  8 passed (8)`, `Tests  76 passed (76)`.

- [ ] **Step 11: Run the console checks and the build**

Run: `cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm test && pnpm build`
Expected: `Contract types are up to date.`; `tsc` and `eslint` print nothing; Vitest `Test Files  43 passed (43)` and `Tests  562 passed (562)`; `vite build` succeeds with the main chunk under the 800 kB warning limit (about 749 kB) and separate `ListenersPage` (about 2 kB) and `ListenerEditorPage` (about 5 kB) chunks.

- [ ] **Step 12: Add the Playwright scenarios**

`tests/e2e/console.spec.ts`: the axe, overflow and screenshot loop gains the CORS policy editor, the listeners page and the listener editor. A new test creates a CORS policy, binds it to `echo-route` and trusts a proxy on listener `http`, then checks the exported draft. The draft lives in memory, so the test moves through the app by its links and never reloads. `tests/e2e-local/local-console.spec.ts`: a new test, placed before the two-tab test, saves `*` with credentials, validates, and shows the Rust message on the credentials field; it then fixes the policy so later tests validate clean.

In `apps/web-console/tests/e2e/console.spec.ts` (1 of 2), replace:

```ts
  { name: 'upstreams', path: '/upstreams', heading: 'Upstreams' },
  { name: 'policies', path: '/policies', heading: 'Policies' },
  { name: 'planned-gateway-api', path: '/reverse-proxy/gateway-api', heading: 'Gateway API' },
  { name: 'traffic-map', path: '/traffic', heading: 'Traffic map' },
```

with:

```ts
  { name: 'upstreams', path: '/upstreams', heading: 'Upstreams' },
  { name: 'policies', path: '/policies', heading: 'Policies' },
  { name: 'policy-editor-cors', path: '/policies/new/cors', heading: 'New CORS' },
  { name: 'listeners', path: '/reverse-proxy/entrypoints', heading: 'EntryPoints & Listeners' },
  { name: 'listener-editor', path: '/reverse-proxy/entrypoints/http/edit', heading: 'Edit listener http' },
  { name: 'planned-gateway-api', path: '/reverse-proxy/gateway-api', heading: 'Gateway API' },
  { name: 'traffic-map', path: '/traffic', heading: 'Traffic map' },
```

In `apps/web-console/tests/e2e/console.spec.ts` (2 of 2), replace:

```ts
  expect(ring.width).toBe('3px');
});
```

with:

```ts
  expect(ring.width).toBe('3px');
});

interface ExportedEdge {
  spec: {
    listeners: Array<{ id: string; client_ip?: unknown }>;
    routes: Array<{ id: string; policy_ids: string[] }>;
    policies: Array<{ id: string; kind: string }>;
  };
}

// The draft lives in memory, so this test moves through the app by its links, never page.goto.
test('E1a: create a CORS policy, bind it to a route and trust a proxy on a listener', async ({ page }) => {
  await page.goto('/policies');
  await page.getByRole('link', { name: 'New CORS policy' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'New CORS' })).toBeVisible();
  await page.getByLabel('Policy ID', { exact: true }).fill('web-cors');
  await page.getByLabel('Origins', { exact: true }).fill('https://app.example.com\n*');
  await page.getByLabel('Allow credentials', { exact: true }).check();
  await expect(page.locator('#policy-allow_origins-issues')).toContainText(
    'A wildcard origin cannot be used with credentials. List the origins instead.',
  );
  await page.getByLabel('Origins', { exact: true }).fill('https://app.example.com');
  await page.getByRole('checkbox', { name: 'POST', exact: true }).check();
  await page.getByLabel('Allowed request headers', { exact: true }).fill('Content-Type');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Policies' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'web-cors' })).toBeVisible();

  let nav = await openNav(page);
  await nav.getByRole('link', { name: 'API Routes' }).click();
  await page.getByRole('link', { name: 'echo-route' }).locator('visible=true').click();
  await page.getByRole('link', { name: 'Edit route' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Edit route echo-route' })).toBeVisible();
  await expect(page.getByText('IP access and CORS run before authentication. A route can use one CORS policy.')).toBeVisible();
  await page.getByRole('checkbox', { name: 'web-cors (CORS)' }).check();
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'API Routes' })).toBeVisible();

  nav = await openNav(page);
  const group = nav.getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
  if ((await group.getAttribute('aria-expanded')) !== 'true') await group.click();
  await nav.getByRole('link', { name: 'EntryPoints & Listeners' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeVisible();
  await page.getByRole('link', { name: 'Edit http' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Edit listener http' })).toBeVisible();
  await page.getByLabel('Trust forwarding headers from these proxies', { exact: true }).check();
  await page.getByLabel('Trusted proxies', { exact: true }).fill('10.0.0.0/8\nnot-an-ip');
  await expect(page.locator('#listener-trusted-proxies-issues')).toContainText('Line 2: Must be an IPv4 or IPv6 address');
  await page.getByLabel('Trusted proxies', { exact: true }).fill('10.0.0.0/8');
  await page.getByLabel('Maximum hops', { exact: true }).fill('2');
  await expectNoAxeViolations(page);
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeVisible();
  await expect(page.getByText('From X-Forwarded-For via 1 trusted range, up to 2 hops')).toBeVisible();

  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export JSON' }).click(),
  ]);
  const draft = JSON.parse(readFileSync(await download.path(), 'utf8')) as ExportedEdge;
  expect(draft.spec.policies.find((p) => p.id === 'web-cors')).toEqual({
    id: 'web-cors',
    kind: 'cors',
    allow_origins: ['https://app.example.com'],
    allow_methods: ['GET', 'POST'],
    allow_headers: ['content-type'],
    allow_credentials: true,
  });
  expect(draft.spec.routes.find((r) => r.id === 'echo-route')!.policy_ids).toEqual(['ip-limit', 'web-cors']);
  expect(draft.spec.listeners.find((l) => l.id === 'http')!.client_ip).toEqual({
    trusted_proxies: ['10.0.0.0/8'],
    max_hops: 2,
  });
});
```


In `apps/web-console/tests/e2e-local/local-console.spec.ts`, replace:

```ts
});

test('two tabs editing the same draft get the conflict banner', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
```

with:

```ts
});

test('E1a: the Rust check refuses * with credentials and shows it on the field', async ({ page }) => {
  await signedIn(page);
  await page.goto('/policies/new/cors');
  await page.getByLabel('Policy ID', { exact: true }).fill('any-origin');
  await page.getByLabel('Origins', { exact: true }).fill('*');
  await page.getByLabel('Allow credentials', { exact: true }).check();
  // The console's own warning is shown at once but does not block saving; the Rust check decides.
  await expect(page.locator('#policy-allow_origins-issues')).toContainText('A wildcard origin cannot be used with credentials.');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Policies' })).toBeVisible();
  await page.getByRole('button', { name: 'Validate' }).click();
  await expect(validationStatus(page)).toContainText('1 error');
  await expect(page.getByRole('region', { name: 'Rust compiler — static validation results' })).toContainText(
    '/spec/policies/1/allow_credentials',
  );

  await page.goto('/policies/any-origin/edit');
  await expect(page.locator('#policy-allow_credentials-issues')).toContainText(
    'Rust compiler: credentials cannot be allowed for the * origin; list the origins',
  );
  await expectNoAxeViolations(page);

  await page.getByLabel('Allow credentials', { exact: true }).uncheck();
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await page.getByRole('button', { name: 'Validate' }).click();
  await expect(validationStatus(page)).toContainText('No errors');
});

test('two tabs editing the same draft get the conflict banner', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
```


Run: `cd apps/web-console && pnpm test:e2e`
Expected: `140 passed`, `5 skipped` (the existing tests that run only below or only above 1200 px), across the five widths; the new `E1a: create a CORS policy, bind it to a route and trust a proxy on a listener` passes at every width.

Run (needs the E1a `gatewayd` release build and the local-console venv, as for the other local E2E tests): `cargo build --locked --release -p gatewayd && cd apps/web-console && pnpm test:e2e:local`
Expected: every local test passes, including `E1a: the Rust check refuses * with credentials and shows it on the field`.

- [ ] **Step 13: Commit**

```bash
git add apps/web-console/src/i18n/strings.ts \
  apps/web-console/src/paths.ts \
  apps/web-console/src/shell/nav.ts \
  apps/web-console/src/draft/reducer.ts \
  apps/web-console/src/pages/listeners/listenerForm.ts \
  apps/web-console/src/pages/listeners/ListenersPage.tsx \
  apps/web-console/src/pages/listeners/ListenerEditorPage.tsx \
  apps/web-console/src/routes.tsx \
  apps/web-console/src/pages/routes/RouteEditorPage.tsx \
  apps/web-console/src/api/types.ts \
  apps/web-console/src/pages/explain/ExplainPage.tsx \
  apps/web-console/src/draft/reducer.test.ts \
  apps/web-console/src/pages/listeners/listenerForm.test.ts \
  apps/web-console/src/pages/listeners/ListenersPage.test.tsx \
  apps/web-console/src/pages/listeners/ListenerEditorPage.test.tsx \
  apps/web-console/src/shell/AppShell.test.tsx \
  apps/web-console/src/pages/idSafety.test.tsx \
  apps/web-console/src/pages/routes/RouteEditorPage.test.tsx \
  apps/web-console/src/pages/explain/ExplainPage.test.tsx \
  apps/web-console/tests/e2e/console.spec.ts \
  apps/web-console/tests/e2e-local/local-console.spec.ts
git commit -m "Edit listener client IP settings and show CORS preflights in the console

EntryPoints & Listeners lists each listener with read-only bind
settings and edits client_ip (trusted proxies, header, maximum hops)
through the setListenerClientIp action. Route editor step 4 says IP
access and CORS run before authentication; Explain shows the
gateway's preflight answer. Playwright covers the new pages and the
Rust wildcard-with-credentials error."
```


### Task 10: Local console tests

**Files:**
- Modify: `python/local-console/tests/test_restart_check.py` (append one test)
- Modify: `python/local-console/tests/test_api_console.py` (new helpers and one test, inserted before `test_explain_on_an_invalid_draft_returns_the_validation_errors`)
- Modify: `python/local-console/tests/test_apply_real_gateway.py` (one differential case in `test_restart_check_agrees_with_the_real_reload`, new `_edge` and `test_apply_edge_policies_against_real_gatewayd` before `test_prepare_rejection_restores_the_file`)

No file under `python/local-console/src` changes: `zaaf-console` validates with `gatewayd check`, explains with `gatewayd explain` (the payload passes through as `{**result.payload, version, valid}`) and applies through the admin socket, so it accepts the E1a fields once the paired `gatewayd` does (spec section 10.3). `restart_check.py` compares listener fields one by one and ignores `client_ip`, which is what the real reload does (spec section 8.1).

**Interfaces:**
- Consumes: Task 1 (`client_ip`, `ip_access`, `cors` in `gatewayd check`), Task 6 (preflight answered by the runtime), Task 7 (`/v1/status` capabilities `client_ip`, `ip_access`, `cors`; `gatewayd explain` JSON key `cors_preflight` = `{"policy_id", "status": 204|403, "reason": null|"origin_not_allowed"|"method_not_allowed"|"headers_not_allowed"}`).
- Produces: nothing new for later tasks.

- [ ] **Step 1: Write the tests**

Append to `python/local-console/tests/test_restart_check.py`:

```python
def test_client_ip_changes_need_no_restart() -> None:
    """E1a: `client_ip` is read per request from the pinned snapshot (hot)."""
    trusted = {"trusted_proxies": ["10.0.0.0/8"], "header": "forwarded", "max_hops": 3}
    assert pointers(changed(lambda s: s["listeners"][0].update(client_ip=trusted))) == []
    with_client_ip = changed(lambda s: s["listeners"][0].update(client_ip=trusted))
    assert [p["pointer"] for p in restart_required(with_client_ip, BASE)] == []
```

In `python/local-console/tests/test_api_console.py`, insert directly above `def test_explain_on_an_invalid_draft_returns_the_validation_errors(client) -> None:` (the module already imports `copy` and defines `EXAMPLE`, `CSRF` and `put_draft`):

```python
CORS = {
    "id": "web-app", "kind": "cors", "allow_origins": ["https://app.example.com"],
    "allow_methods": ["GET", "POST"], "allow_headers": ["content-type"],
}  # fmt: skip


def with_cors() -> dict:
    document = copy.deepcopy(EXAMPLE)
    document["spec"]["policies"].append(CORS)
    document["spec"]["routes"][0]["policy_ids"].append("web-app")
    return document


def explain_preflight(client, origin: str, request_headers: str) -> dict:
    headers = [
        {"name": "Origin", "value": origin},
        {"name": "Access-Control-Request-Method", "value": "POST"},
        {"name": "Access-Control-Request-Headers", "value": request_headers},
    ]
    response = client.post(
        "/api/console/explain",
        json={"host": "api.localhost", "method": "OPTIONS", "path": "/api/orders", "headers": headers},
        headers=CSRF,
    )
    assert response.status_code == 200
    return response.json()


def test_explain_passes_the_cors_preflight_through(client) -> None:
    put_draft(client, with_cors(), 1)
    allowed = explain_preflight(client, "https://app.example.com", "Content-Type")
    assert allowed["version"] == 2 and allowed["matched"] is True
    assert allowed["route_id"] == "echo-route"
    assert allowed["cors_preflight"] == {"policy_id": "web-app", "status": 204, "reason": None}
    denied = explain_preflight(client, "https://app.example.com", "x-other")
    assert denied["cors_preflight"] == {"policy_id": "web-app", "status": 403, "reason": "headers_not_allowed"}
    # Not a preflight: the key is absent.
    plain = client.post(
        "/api/console/explain", json={"host": "api.localhost", "method": "GET", "path": "/api/orders"}, headers=CSRF
    ).json()
    assert "cors_preflight" not in plain
```

In `python/local-console/tests/test_apply_real_gateway.py`, inside `test_restart_check_agrees_with_the_real_reload`, add one entry at the end of the `cases` dict, after `"all restart fields at once": everything,`:

```python
        "listener client_ip": lambda document: document["spec"]["listeners"][0].update(
            client_ip={"trusted_proxies": ["10.0.0.0/8"], "max_hops": 2}),
```

and, after the line `assert verdicts["nothing"] == verdicts["idle timeout"] == verdicts["route path"] == "hot"`, add:

```python
    assert verdicts["listener client_ip"] == "hot"
```

Then insert directly above `def test_prepare_rejection_restores_the_file(console, real_gateway: Gateway, tmp_path: Path) -> None:` (the module already imports `json` and `socket`):

```python
def _edge(document: dict) -> None:
    """E1a: listener `client_ip` and the `ip_access` and `cors` policies on the example route."""
    document["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["192.0.2.0/24"]}
    document["spec"]["policies"] += [
        {"id": "office-only", "kind": "ip_access", "allow": ["127.0.0.0/8", "::1"]},
        {"id": "web-app", "kind": "cors", "allow_origins": ["https://app.example.com"], "allow_methods": ["GET", "POST"]},
    ]
    document["spec"]["routes"][0]["policy_ids"] = ["office-only", "web-app", "ip-limit"]


def test_apply_edge_policies_against_real_gatewayd(console, real_gateway: Gateway) -> None:
    client, live = console
    before = real_gateway.status()
    assert {"client_ip", "ip_access", "cors"} <= set(before["capabilities"])
    result = _apply(client, _edge).json()
    assert result["state"] == "active" and result["file_reverted"] is False
    after = real_gateway.status()
    assert after["generation"] == before["generation"] + 1
    assert json.loads(live.read_bytes())["spec"]["listeners"][0]["client_ip"] == {"trusted_proxies": ["192.0.2.0/24"]}
    # The new generation answers a preflight itself (the example backend is not running).
    host, _, port = real_gateway.address.rpartition(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            b"OPTIONS /api/orders HTTP/1.1\r\nhost: api.localhost\r\norigin: https://app.example.com\r\n"
            b"access-control-request-method: POST\r\nconnection: close\r\n\r\n"
        )
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head = data.split(b"\r\n\r\n", 1)[0].decode().lower()
    assert head.startswith("http/1.1 204"), head
    assert "access-control-allow-origin: https://app.example.com" in head
```

- [ ] **Step 2: Build the paired gatewayd and set up the console environment**

Run:

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo build --release --locked -p gatewayd
cd python/local-console
python3 -m venv .venv
.venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .
```

Expected: the build finishes; both installs end without an error (the same commands as `.github/workflows/local-console.yml`).

- [ ] **Step 3: Run the new tests**

Run (from `python/local-console`):

```bash
.venv/bin/python -m pytest -q tests/test_restart_check.py tests/test_api_console.py tests/test_apply_real_gateway.py
```

Expected: `133 passed`, none skipped (`test_apply_real_gateway.py` skips only when `target/release/gatewayd` is missing). With a `gatewayd` built before Tasks 1-7, `test_explain_passes_the_cors_preflight_through` fails (the draft is invalid: `INVALID_VALUE` at `/spec/policies/1/kind`, so the answer has no `cors_preflight`) and `test_apply_edge_policies_against_real_gatewayd` fails on the missing capabilities: the console relays whatever its `gatewayd` decides.

- [ ] **Step 4: Run the whole local-console suite**

Run (from `python/local-console`):

```bash
.venv/bin/python -m pytest -q
```

Expected: `719 passed`.

- [ ] **Step 5: Commit**

```bash
git add python/local-console/tests/test_restart_check.py python/local-console/tests/test_api_console.py python/local-console/tests/test_apply_real_gateway.py
git commit -m "test(local-console): E1a client_ip, ip_access and cors through check, explain and apply"
```


### Task 11: E2E: reload, telemetry, status and the full suite

**Files:**
- Modify: `tests/integration/test_reload.py` (append one test)
- Modify: `tests/integration/test_telemetry.py` (two lines in `test_access_log_lines_have_schema_1_fields`, one appended test)
- Modify: `tests/integration/test_admin.py` (one line in `test_health_status_and_socket_mode`)

`test_proxy.py`, `test_policy.py` and `test_upstream_retry.py` are not edited: they must pass unchanged (spec sections 8.2 and 14), including `test_client_forwarding_headers_are_replaced_not_trusted`.

**Interfaces:**
- Consumes: Task 3 (`peer_ip`, `client_ip_fallback` and `cors` in the access log; the families `gatewayd_client_ip_fallbacks_total{listener,reason}`, `gatewayd_ip_denied_total{route}`, `gatewayd_cors_preflights_total{route,result}`), Task 4 (`client_ip` resolved per request from the pinned snapshot's listener), Task 5 (`gatewayd_ip_denied_total{route}`, `policy: "ip_denied"`), Task 6 (`gatewayd_cors_preflights_total{route,result}`, `cors` log field), Task 7 (capabilities), and the helpers `reload_ok`, `stderr_events` (`test_reload.py`) and `sample`, `scrape_until` (`test_telemetry.py`), which already exist.
- Produces: nothing new.

- [ ] **Step 1: Write the tests**

Append to `tests/integration/test_reload.py` (the module already imports `httpx`, `backend`, `make_config` and defines `reload_ok`, `stderr_events`):

```python
def test_a_reload_changes_trusted_proxies_for_the_next_request_without_a_restart(start_gateway, echo, port):
    upstream = echo().address
    untrusted = make_config(port, [backend("echo", upstream)])
    untrusted["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["192.0.2.0/24"]}
    gw = start_gateway(untrusted)
    pid = gw.proc.pid
    spoof = {"host": "api.localhost", "x-forwarded-for": "203.0.113.7"}

    def seen(path: str) -> list[str]:
        r = httpx.get(f"{gw.url}{path}", headers=spoof, timeout=10)
        return [v for k, v in r.json()["headers"] if k == "x-forwarded-for"]

    assert seen("/api/before") == ["127.0.0.1"]
    trusted = make_config(port, [backend("echo", upstream)])
    trusted["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["127.0.0.1/32"]}
    gw.write_config(trusted)
    reload_ok(gw, 2)
    assert seen("/api/after") == ["203.0.113.7, 127.0.0.1"]
    lines = gw.access_log(until=lambda e: any(l["path"] == "/api/after" for l in e))
    after = next(l for l in lines if l["path"] == "/api/after")
    assert (after["generation"], after["client_ip"], after["peer_ip"]) == (2, "203.0.113.7", "127.0.0.1")
    # Hot: same process, no restart_required problem, no state reset.
    assert gw.proc.pid == pid and gw.proc.poll() is None
    assert not stderr_events(gw, "state_reset")

    # Removing client_ip again makes the peer the client for the next request.
    gw.write_config(make_config(port, [backend("echo", upstream)]))
    reload_ok(gw, 3)
    assert seen("/api/removed") == ["127.0.0.1"]
```

In `tests/integration/test_telemetry.py`, `test_access_log_lines_have_schema_1_fields`, replace

```python
    assert line["client_ip"] == "127.0.0.1"
    assert line["bytes_in"] == len(body)
```

with

```python
    assert line["client_ip"] == "127.0.0.1"
    # E1a: the TCP peer is always logged; the E1 fields appear only when due.
    assert line["peer_ip"] == "127.0.0.1"
    assert "client_ip_fallback" not in line and "cors" not in line
    assert line["bytes_in"] == len(body)
```

and append to the same file (it already imports `httpx`, `backend`, `make_config` and defines `HOST`, `sample`, `scrape_until`):

```python
def test_edge_metric_families_and_log_fields(start_gateway, echo, port):
    config = make_config(port, [backend("echo", echo().address)])
    config["spec"]["listeners"][0]["client_ip"] = {"trusted_proxies": ["127.0.0.1/32"]}
    config["spec"]["policies"] = [
        {"id": "block", "kind": "ip_access", "deny": ["198.51.100.0/24"]},
        {"id": "web", "kind": "cors", "allow_origins": ["https://app.example.com"], "allow_methods": ["GET"]},
    ]
    config["spec"]["routes"][0]["policy_ids"] = ["block", "web"]
    # A fallback client is refused by every ip_access policy (spec 8.4 item 9),
    # so the malformed-header request goes to a route that binds none.
    open_route = copy.deepcopy(config["spec"]["routes"][0])
    open_route.update(id="open", policy_ids=[])
    open_route["matches"][0]["path"]["value"] = "/open"
    config["spec"]["routes"].append(open_route)
    gw = start_gateway(config)
    origin = "https://app.example.com"
    with httpx.Client(timeout=10) as c:
        url = f"{gw.url}/api/m"
        assert c.get(url, headers={**HOST, "x-forwarded-for": "198.51.100.7"}).status_code == 403
        assert c.get(f"{gw.url}/open", headers={**HOST, "x-forwarded-for": "unknown"}).status_code == 200
        assert c.options(url, headers={**HOST, "origin": origin, "access-control-request-method": "GET"}).status_code == 204
        assert c.options(url, headers={**HOST, "origin": origin, "access-control-request-method": "HEAD"}).status_code == 403
        assert c.get(url, headers={**HOST, "origin": origin}).status_code == 200
        assert c.get(url, headers={**HOST, "origin": "https://evil.example"}).status_code == 200
    text = scrape_until(gw, lambda t: sample(t, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 1)
    assert sample(text, 'gatewayd_ip_denied_total{route="api"}') == 1
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="allowed"}') == 1
    assert sample(text, 'gatewayd_cors_preflights_total{route="api",result="denied"}') == 1
    assert sample(text, 'gatewayd_client_ip_fallbacks_total{listener="http",reason="malformed"}') == 1
    assert sample(text, 'gatewayd_requests_total{route="api",status_class="4xx",error="cors_preflight_denied"}') == 1
    # IPs are never labels.
    assert "198.51.100.7" not in text and "127.0.0.1\"" not in text
    lines = gw.access_log(until=lambda e: len(e) >= 6)
    assert [l.get("cors") for l in lines] == [None, None, "preflight", "preflight_denied", "allowed", "origin_not_allowed"]
    assert lines[0]["policy"] == "ip_denied" and lines[0]["client_ip"] == "198.51.100.7"
    assert lines[1]["client_ip_fallback"] == "malformed" and lines[1]["client_ip"] == "127.0.0.1"
    assert all(l["peer_ip"] == "127.0.0.1" for l in lines)
```

In `tests/integration/test_admin.py`, `test_health_status_and_socket_mode`, after the line `assert {"reload", "metrics", "log_level", "total_deadline"} <= set(body["capabilities"])`, add:

```python
    assert {"client_ip", "ip_access", "cors"} <= set(body["capabilities"])
```

- [ ] **Step 2: Run the new cases**

Run:

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo build --release --locked -p gatewayd
$PY -m pytest -q tests/integration/test_admin.py::test_health_status_and_socket_mode \
  tests/integration/test_reload.py::test_a_reload_changes_trusted_proxies_for_the_next_request_without_a_restart \
  tests/integration/test_telemetry.py::test_access_log_lines_have_schema_1_fields \
  tests/integration/test_telemetry.py::test_edge_metric_families_and_log_fields
```

Expected: `4 passed`.

- [ ] **Step 3: Run the unchanged suites the spec names, then the whole E2E suite**

Run:

```bash
git diff --quiet main -- tests/integration/test_proxy.py tests/integration/test_policy.py tests/integration/test_upstream_retry.py && echo UNCHANGED
$PY -m pytest -q tests/integration/test_proxy.py tests/integration/test_policy.py tests/integration/test_upstream_retry.py
$PY -m pytest -q tests/integration
```

Expected: `UNCHANGED`; the three named files pass; the whole suite ends with `184 passed`.

- [ ] **Step 4: Workspace checks**

Run:

```bash
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
```

Expected: no formatting diff, no clippy warning, every test result `ok`.

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_reload.py tests/integration/test_telemetry.py tests/integration/test_admin.py
git commit -m "test(e2e): E1a reload, telemetry and status cases"
```


### Task 12: README, OPERATIONS, release notes, example notes, plan boxes and acceptance evidence; final verification

**Files:**
- Modify: `README.md`
- Modify: `docs/OPERATIONS.md`
- Create: `docs/releases/v0.2.0.md`
- Modify: `examples/standalone/README.md`
- Modify: `docs/IMPLEMENTATION_PLAN.md` (E1 boxes 2 and 4)
- Modify: `docs/ACCEPTANCE_MATRIX.md` (rows FR-28 and FR-34)

**Interfaces:**
- Consumes: everything above (names of fields, codes, metrics, capabilities and tests).
- Produces: documentation that states exactly what is enforced, with no new `NOT_ENFORCED` claim.

- [ ] **Step 1: README feature card, status table and roadmap**

In `README.md`, replace the Policies card text

```text
<sub>JWT (RS256) against the policy's JWKS, failing closed with 503 once the keys are stale. Per-node token-bucket rate limits by client IP or JWT subject, answering 429 with <code>Retry-After</code>.</sub>
```

with

```text
<sub>JWT (RS256) against the policy's JWKS, failing closed with 503 once the keys are stale. Per-node token-bucket rate limits by client IP or JWT subject, answering 429 with <code>Retry-After</code>. IP allow and deny lists, and CORS with preflights answered by the gateway.</sub>
```

Replace the Protection card's `rewritten <code>X-Forwarded-For</code>` with `rewritten <code>X-Forwarded-For</code> (trusted proxies per listener)`.

In the `| Gateway errors ...` row, replace

```text
404 `no_route`, 413,
```

with

```text
403 `ip_denied` and `cors_preflight_denied` (E1a), 404 `no_route`, 413,
```

Replace the request-hygiene row

```text
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms, also before a `;` or `%3b` parameter such as `..;`) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and `X-Forwarded-For` set to the peer IP | Implemented (V2, `;` forms V3) |
```

with

```text
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms, also before a `;` or `%3b` parameter such as `..;`) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and one `X-Forwarded-For` set: the peer IP, or the chain resolved through the listener's trusted proxies (`client_ip`, E1a) | Implemented (V2, `;` forms V3, trusted proxies E1a) |
```

In the `| Metrics: ...` row, replace `JWT/rate-limit/Lua outcomes` with `JWT/rate-limit/Lua outcomes, IP access refusals, CORS preflights, client-IP fallbacks`.

Insert this row directly after the `| Upstream health: ...` row:

```markdown
| Client IP, IP access and CORS: listener `client_ip` (`trusted_proxies`, `X-Forwarded-For` or `Forwarded`, `max_hops`; a malformed or too long chain falls back to the peer and is counted); policy `ip_access` (IPv4 and IPv6 CIDR `allow` and `deny`, deny wins, 403 `ip_denied`); policy `cors` (exact origins or `*`, preflights answered 204 or 403 `cors_preflight_denied` by the gateway and never forwarded, CORS headers and `Vary: Origin` on every response of the route, gateway errors included). Access log `client_ip` is the resolved client, `peer_ip` the TCP peer. See [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors) | Implemented (E1a) |
```

In the Roadmap table, insert after the `| Upstream health | ...` row:

```markdown
| Edge policies | E1a client IP, IP access and CORS · E1b route filters and version routing | E1a implemented: see [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors); E1b planned |
```

and in the `| Next | ...` row replace `· E1 CORS, transforms and IP policy` with `· E1b route filters and version routing`.

In the Limits list, replace

```text
- The access log records `client_ip`, which is personal data, and paths as sent (without the query): set log retention and access accordingly.
```

with

```text
- The access log records `client_ip` and `peer_ip`, which are personal data, and paths as sent (without the query): set log retention and access accordingly.
- CORS is not authentication: an allowed preflight grants nothing, and the actual request still runs the route's JWT and rate limits. Preflights are not rate-limited.
```

- [ ] **Step 2: OPERATIONS metrics and access log**

In `docs/OPERATIONS.md`, insert after the row that starts with ``| `gatewayd_rate_limited_total` |``:

```markdown
| `gatewayd_ip_denied_total` | counter | `route` | Requests refused by an `ip_access` policy (403 `ip_denied`). |
| `gatewayd_cors_preflights_total` | counter | `route`, `result` | CORS preflights answered by the gateway: `result` is `allowed` (204) or `denied` (403 `cors_preflight_denied`). An allowed preflight is also a 2xx in `requests_total`; a preflight refused earlier by `ip_access` is not counted here. |
| `gatewayd_client_ip_fallbacks_total` | counter | `listener`, `reason` | Requests from a trusted proxy whose forwarded chain was not used, so the client is the proxy itself: `reason` is `malformed` (an examined entry did not parse) or `too_many_hops` (`max_hops` entries were trusted and more remained). |
```

In the cardinality list, replace `Labels are configuration ids (route, backend, JWT policy) or closed enums` with `Labels are configuration ids (route, backend, JWT policy, listener) or closed enums`.

In the Access log section, replace the paragraph

```text
Schema 1 may gain optional fields (such as `path_truncated` and `retried`) without a schema change: a consumer must ignore fields it does not know and must not reject a line for having them. Removing or renaming a field, or changing a field's meaning or type, would raise the schema number.
```

with

```text
Schema 1 may gain optional fields (such as `path_truncated` and `retried`) without a schema change: a consumer must ignore fields it does not know and must not reject a line for having them. Removing or renaming a field, or changing a field's meaning or type, would raise the schema number. One exception was made in E1a, by owner decision: `client_ip` is the client resolved through the listener's trusted proxies when the listener configures `client_ip`; otherwise it equals `peer_ip`, the TCP peer, as before. A consumer that needs the TCP peer reads `peer_ip`. Since E1a, every address is written in canonical form: an IPv4 client of a dual-stack listener is `1.2.3.4`, not `::ffff:1.2.3.4`.
```

Replace the row

```text
| `client_ip` | Peer address. Personal data: see below. |
```

with

```markdown
| `client_ip` | The resolved client: the TCP peer, or the client a trusted proxy reported when the listener configures `client_ip` (see [Client IP, IP access and CORS](#client-ip-ip-access-and-cors)). Canonical form. Personal data: see below. |
| `peer_ip` | The TCP peer, canonical form; null for non-IP sockets. Personal data. |
| `client_ip_fallback` | Present only when a trusted proxy's chain was not used: `malformed` or `too_many_hops`. `client_ip` is then the proxy. |
```

Replace the row

```text
| `policy` | Outcome of the route's policies: `allowed`, `auth_rejected`, `rate_limited` or `unavailable`; null without policies. |
```

with

```markdown
| `policy` | Outcome of the route's policies: `allowed`, `auth_rejected`, `rate_limited`, `unavailable` or `ip_denied`; null without policies, and null for an answered CORS preflight. |
| `cors` | Present only on a route with a `cors` policy when the request sent `Origin`: `preflight` (answered 204), `preflight_denied` (403), `allowed` (actual request, CORS headers sent) or `origin_not_allowed` (actual request, no CORS headers). |
```

Replace the bullet

```text
- `client_ip` is personal data (PRD NFR-08). The gateway does not rotate, anonymise or expire logs: retention and access control for the log are the operator's job.
```

with

```text
- `client_ip` and `peer_ip` are personal data (PRD NFR-08). The gateway does not rotate, anonymise or expire logs: retention and access control for the log are the operator's job.
```

- [ ] **Step 3: The "Client IP, IP access and CORS" section**

Insert before `## Reload and admin socket`:

````markdown
## Client IP, IP access and CORS

### Client IP

Without `client_ip` on a listener, the client is the TCP peer, and any `X-Forwarded-For`, `Forwarded`, `X-Forwarded-Host`, `X-Forwarded-Proto` or `X-Real-IP` the client sent is removed before the request goes upstream. A listener behind a load balancer or CDN can trust it:

```json
"client_ip": { "trusted_proxies": ["10.0.0.0/8", "2001:db8:10::/48"], "header": "x_forwarded_for", "max_hops": 2 }
```

- `trusted_proxies` (1–1000 IPv4 or IPv6 addresses or CIDR ranges) lists the peers allowed to report the client. `/0` is refused: it would let any client choose its address. List only proxies that **append** to `X-Forwarded-For` (or `Forwarded`); a proxy that passes a client's header on unchanged lets that client choose its address.
- `header` is `x_forwarded_for` (default) or `forwarded` (RFC 7239 `for=` parameters). Each `Forwarded` line is read on its own, from the last line back.
- `max_hops` (1–10, default 1) is the largest number of header entries examined: the trusted proxies a request may pass besides the peer.
- Only when the peer is trusted is the header read. It is walked from the right; the first entry not in `trusted_proxies` is the client. Entries to its left are never parsed, and a `Forwarded` line wholly to its left is never read. If every examined entry is trusted and none remain, the leftmost is the client.
- A malformed examined entry, or `max_hops` trusted entries with more remaining, is a fallback: the client is the peer, `gatewayd_client_ip_fallbacks_total{listener,reason}` counts it and the access-log line has `client_ip_fallback`. No event line is written per request.
- The upstream always receives exactly one `X-Forwarded-For`: `client, proxies…, peer` when the chain was resolved, else the peer. It never receives `Forwarded`, `X-Forwarded-Host`, `X-Forwarded-Proto` or `X-Real-IP` (emitting them is planned with PROXY protocol, R1).
- The resolved client is the `client_ip` rate-limit key, the address `ip_access` checks and the access log's `client_ip`. Lua plugins still see the forwarding headers as the client sent them: a plugin must not trust them.
- Every address is normalised: an IPv4-mapped IPv6 address (`::ffff:1.2.3.4`, which a dual-stack `[::]` listener reports for IPv4 clients) is written and compared as `1.2.3.4`.
- `client_ip` is hot: a reload applies it to new requests.

### IP access

```json
{ "id": "office-only", "kind": "ip_access", "allow": ["203.0.113.0/24", "2001:db8:ff::/48"], "deny": ["203.0.113.66"] }
```

`allow` and `deny` hold up to 1000 IPv4 or IPv6 addresses or CIDR ranges each; at least one must be non-empty. A range must have its host bits zero (`10.0.0.0/8`, not `10.0.0.1/8`), IPv4-mapped entries must be written as IPv4, and zone ids, brackets and ports are refused. Bound to a route, the policy runs right after route match, before the request body limit, JWT, rate limits and plugins:

- `deny` always wins; an empty `allow` admits everyone not denied; a non-empty `allow` admits only its ranges.
- A fallback client (see above) is refused by every `ip_access` policy, deny-only included. An attacker who sends a malformed header through a trusted proxy is therefore refused, not checked as the proxy's address.
- A request without a client IP (a non-IP socket) is refused.
- Several `ip_access` policies on one route must all admit the request.
- A refusal is 403 `{"code":"ip_denied","request_id":…}` with `cache-control: no-store`, counted in `gatewayd_ip_denied_total` and logged with `policy: "ip_denied"`.
- An address is a network signal only, never an identity: it sets no subject or consumer.

### CORS

```json
{ "id": "web-app", "kind": "cors",
  "allow_origins": ["https://app.example.com", "http://localhost:5173"],
  "allow_methods": ["GET", "POST", "DELETE"],
  "allow_headers": ["authorization", "content-type", "x-api-version"],
  "expose_headers": ["x-request-id"],
  "allow_credentials": true,
  "max_age_seconds": 600 }
```

- Origins are `scheme://host[:port]` with `http` or `https`, no path (not even `/`), query, fragment or user info; they are compared exactly after lowercasing and removing the default port. `*` must be the only origin and cannot be combined with `allow_credentials`. `null` cannot be configured. Header names are lowercase; `*` is not supported in `allow_headers` or `expose_headers`.
- A route binds at most one `cors` policy (`CONFLICTING_POLICIES`).
- **Preflight:** an `OPTIONS` request with `Origin` and one `Access-Control-Request-Method` naming a method is routed as if it used that method. If that route has a `cors` policy, the gateway answers after `ip_access` and never forwards it: 204 with the configured `Access-Control-Allow-Origin`, `-Allow-Methods`, `-Allow-Headers`, `-Allow-Credentials` and `-Max-Age` when the origin, the method and every requested header are allowed, else 403 `cors_preflight_denied` without `Access-Control-*` headers. Both carry `Vary: Origin, Access-Control-Request-Method, Access-Control-Request-Headers`. No JWT, rate limit or plugin runs and no rate-limit token is spent. Otherwise the `OPTIONS` request is routed and forwarded as before, so an upstream that answers its own preflights keeps doing so on routes without `cors`.
- **Actual requests:** on every response of the route, upstream or gateway error (401, 403, 413, 429, 5xx), upstream `Access-Control-*` headers are removed, the configured ones are set when the request's single `Origin` is allowed, and `Origin` is added to `Vary`. Responses sent before a route is chosen (503 `overloaded`, 431, 400, 404 `no_route`) have no CORS headers.
- CORS is not access control and does not protect against CSRF: a request from a disallowed origin still reaches the upstream, without CORS headers, and the browser hides the response. Use JWT or `ip_access` to refuse requests.
````

- [ ] **Step 4: Known limitations and rate-limit keys**

In `## Known limitations`, replace

```text
- The access log records `client_ip`, which is personal data (NFR-08): set retention and access for gateway logs accordingly.
```

with

```text
- The access log records `client_ip` and `peer_ip`, which are personal data (NFR-08): set retention and access for gateway logs accordingly.
```

In the rate-limit bullet, replace `` `client_ip` keys are the full peer address `` with `` `client_ip` keys are the full resolved client address (see [Client IP](#client-ip)) ``.

Append these bullets to `## Known limitations`:

```markdown
- Client IP trust is per listener and header-based only: PROXY protocol and emitting `Forwarded`, `X-Forwarded-Proto` or `X-Forwarded-Host` upstream are not supported (planned with R1). A trusted proxy that does not append to the header lets the client choose its address. With `header: forwarded`, a proxy that appends to the client's own `Forwarded` line, rather than adding a line, lets the client force a fallback with an unbalanced quoted-string. The client is then the proxy's address, for the rate-limit key and the log; every `ip_access` policy refuses it.
- CORS preflights are answered locally without upstream I/O inside `max_in_flight`, but they are not rate-limited. Origins are exact: no wildcard or regular-expression origins.
- Lua plugins see the forwarding headers as the client sent them, not the resolved client IP.
```

- [ ] **Step 5: Release notes with the behaviour change**

Create `docs/releases/v0.2.0.md`:

```markdown
# ZAAF Gracia v0.2.0 (draft)

Draft notes, completed when v0.2.0 is tagged.

## Behaviour changes

- **IPv4-mapped addresses are normalised everywhere (E1a).** On a dual-stack listener (for example `[::]:8080`) an IPv4 client was reported as `::ffff:1.2.3.4`. It is now `1.2.3.4` in the access log (`client_ip`, and the new `peer_ip`), in the `client_ip` rate-limit key and in the `X-Forwarded-For` sent upstream, even for configurations that use no E1a field. Log queries and upstream allow lists that matched the `::ffff:` form must be updated.
- **`client_ip` in the access log (schema 1)** is the resolved client when a listener configures `client_ip`; otherwise it equals the new `peer_ip` field, as before.

## E1a: client IP, IP access and CORS

- Listener `client_ip`: trusted proxies report the client through `X-Forwarded-For` or `Forwarded`, walked right to left up to `max_hops`; fallbacks are counted in `gatewayd_client_ip_fallbacks_total`.
- Policy `ip_access`: IPv4 and IPv6 allow and deny lists, deny wins, 403 `ip_denied`, `gatewayd_ip_denied_total`.
- Policy `cors`: preflights answered by the gateway (204 or 403 `cors_preflight_denied`, `gatewayd_cors_preflights_total`), CORS headers and `Vary: Origin` on every response of the route, gateway errors included.
- `/v1/status` capabilities `client_ip`, `ip_access`, `cors`; `gatewayd explain` reports `cors_preflight`.
- Web console: IP access and CORS policy editors and a Listeners page with a client-IP editor.

See [Client IP, IP access and CORS](../OPERATIONS.md#client-ip-ip-access-and-cors).
```

- [ ] **Step 6: Example notes**

Append to `examples/standalone/README.md`:

```markdown
## gateway-edge.json — client IP, IP access dan CORS (E1a)

`gateway-edge.json` memperluas contoh minimal:
- listener `http` mempercayai proxy di `10.0.0.0/8` dan `2001:db8:10::/48` (`client_ip`, header `X-Forwarded-For`, paling banyak 2 hop); dari peer lain, header forwarding diabaikan dan dihapus;
- policy `office-only` (`ip_access`) mengizinkan `127.0.0.0/8`, `::1`, `203.0.113.0/24` dan `2001:db8:ff::/48`, dan menolak `203.0.113.66` (deny selalu menang) dengan 403 `ip_denied`;
- policy `web-app` (`cors`) mengizinkan origin `https://app.example.com` dan `http://localhost:5173` dengan credentials; preflight dijawab gateway sendiri (204 atau 403 `cors_preflight_denied`) dan tidak pernah diteruskan ke upstream;
- rate limit `ip-limit` memakai IP client hasil resolusi.

Coba `gatewayd explain --config examples/standalone/gateway-edge.json --host api.localhost --method OPTIONS --path /api/orders --header "Origin: https://app.example.com" --header "Access-Control-Request-Method: DELETE" --output json`: hasilnya memuat `cors_preflight` dengan `status` 204. Lihat bagian "Client IP, IP access and CORS" di [OPERATIONS](../../docs/OPERATIONS.md).
```

- [ ] **Step 7: Plan boxes and acceptance evidence**

In `docs/IMPLEMENTATION_PLAN.md`, section `### E1 — CORS, transformasi deklaratif, versi dan IP policy`, replace

```text
- [ ] Uji credentialed CORS tanpa wildcard, Vary Origin, allowed/disallowed preflight dan CORS pada reject responses; tidak menganggap preflight auth bypass untuk request aktual.
```

with

```text
- [x] Uji credentialed CORS tanpa wildcard, Vary Origin, allowed/disallowed preflight dan CORS pada reject responses; tidak menganggap preflight auth bypass untuk request aktual. **Bukti E1a:** unit `crates/gateway-config/src/cors.rs`, `crates/gateway-runtime/src/cors.rs`, `crates/gateway-config/tests/{parse,compile,routing}.rs`; E2E `tests/integration/test_cors.py`; CLI `apps/gatewayd/tests/config_cli.rs` (`explain_answers_a_cors_preflight_like_the_runtime`). Urutan: `ip_access` dan preflight CORS dijalankan sesudah route match dan sebelum auth; keduanya tidak membaca path, jadi konteks auth tidak berubah (spec E1 §7).
```

and replace

```text
- [ ] Uji IPv4/IPv6, deny precedence dan spoofed forwarding chain; hanya trusted peers boleh memengaruhi client IP.
```

with

```text
- [x] Uji IPv4/IPv6, deny precedence dan spoofed forwarding chain; hanya trusted peers boleh memengaruhi client IP. **Bukti E1a:** unit `crates/gateway-config/src/cidr.rs`, `crates/gateway-runtime/src/client_ip.rs`; E2E `tests/integration/test_client_ip.py`, `tests/integration/test_ip_access.py`, kasus reload di `tests/integration/test_reload.py`.
```

In `docs/ACCEPTANCE_MATRIX.md`, replace the FR-28 row with

```markdown
| FR-28 | E1 | Preflight allowed/denied, credentials+origin, Vary, expose/max-age, error response CORS, auth request aktual tetap berjalan. **Bukti E1a:** unit `crates/gateway-config/src/cors.rs`, `crates/gateway-runtime/src/cors.rs`; E2E `tests/integration/test_cors.py` (preflight 204 tidak diteruskan, preflight ditolak 403 tanpa header CORS, origin dengan credentials, `Vary: Origin` termasuk error, expose/max-age, CORS pada 401/403/413/429/502/503, preflight tidak mengotorisasi request aktual); console `PolicyEditorPage.test.tsx` |
```

and the FR-34 row with

```markdown
| FR-34 | E1 | IPv4/IPv6/CIDR, deny precedence dan trusted proxy chain; client spoof tidak memengaruhi authorization. **Bukti E1a:** unit `crates/gateway-config/src/cidr.rs`, `crates/gateway-runtime/src/client_ip.rs`; E2E `tests/integration/test_ip_access.py` (IPv4, IPv6, deny precedence, allow kosong, interseksi), `tests/integration/test_client_ip.py` (trusted chain, mode `Forwarded`, fallback dihitung, spoof dari peer tidak dipercaya, fallback paksa ditolak setiap policy `ip_access`, rate-limit key); console `ListenerEditorPage.test.tsx` |
```

- [ ] **Step 8: Final verification**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration -q
git diff --exit-code main -- tests/integration/test_upstream_retry.py tests/integration/test_proxy.py tests/integration/test_policy.py
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm test && pnpm build)
(cd python/local-console && ZAAF_GATEWAYD="$PWD/../../target/release/gatewayd" .venv/bin/python -m pytest -q)
./target/release/gatewayd check --config examples/standalone/gateway-edge.json
```

Expected: fmt and clippy clean; every Rust `test result: ok`; the E2E suite `184 passed` (IPv6 tests skip only on a host without IPv6 loopback); the `git diff --exit-code` prints nothing (the three files are unchanged); the console checks pass; the local-console suite `719 passed`; `check` prints the valid summary for `standalone-edge`. Run `pnpm test:e2e` too (Task 9) when Playwright browsers are installed.

- [ ] **Step 9: Commit**

```bash
git add README.md docs/OPERATIONS.md docs/releases/v0.2.0.md examples/standalone/README.md \
  docs/IMPLEMENTATION_PLAN.md docs/ACCEPTANCE_MATRIX.md
git commit -m "docs: client IP, IP access and CORS (E1a) with evidence and the v0.2.0 behaviour change"
```

## Self-review against the spec

**Spec coverage** (E1a sections → task):

- **§1 Decisions (E1a rows).** Client IP: Tasks 1 (config) and 4 (runtime). IP access: Tasks 1 and 5. CORS: Tasks 1 and 6. Request order: Tasks 4–6 (`request_filter` steps 1–7 and 13). Console: Tasks 1, 8, 9. Hot reload: Tasks 4 (`a_listener_client_ip_change_is_hot`), 10 and 11. Capabilities: Task 7 and "C2 and capability names". Access log: Tasks 3, 4, 6 and 12.
- **§2.1–2.4 Shapes, validation, compiled form, cap.** Task 1: every row of the §2.2 table has a parse or compile test; `CidrSet` in `cidr.rs`; `CompiledClientIp`, `CompiledIpAccess`. The cap is a Global Constraint and in the schema.
- **§2.5 Resolution.** Task 4: every row of the example table is `client_ip::tests::spec_table`; quoted `Forwarded`, several lines, `Forwarded` lines tokenised separately (owner decision B), ports, brackets, 10 hops, a 60 KB garbage prefix and a 1 MiB prefix of empty entries are unit-tested; `sanitize_forwarding_headers` with the chain; E2E `test_client_ip.py`.
- **§2.6 `ip_access` evaluation.** Task 1 (`admits`, order, intersection; a fallback refused by every policy since the Task 4 fix wave), Task 5 (runtime and E2E), `Native` state in Task 1.
- **§3.1–3.3 CORS config.** Task 1 (origin grammar and normalisation, `*` rules, header names, conflict).
- **§3.4 Runtime.** Task 6 (preflight detection and re-selection in `select_preflight`, 204/403, never forwarded, keep-alive rule, actual responses, gateway errors, `Vary` merge, routes without `cors` unchanged).
- **§4 Error codes.** Tasks 5 and 6; README in Task 12.
- **§7 Request order.** Tasks 4–6 implement steps 1–7, 9 (resolved key) and 13; steps 8, 11 (filters) and 12 belong to E1b.
- **§8.1 Hot reload.** Task 4 (`restart.rs` test), Task 10 (`restart_check.py` test), Task 11 (`test_reload.py`).
- **§8.2 Compatibility.** Task 4 E2E keeps `test_proxy.py` unchanged; Task 12 Step 8 checks the three files with `git diff --exit-code`; IPv4-mapped normalisation in Task 4 and release notes in Task 12.
- **§8.3 Capabilities and C2.** Task 7 and the "C2 and capability names" section.
- **§8.4 Conflicts.** Items 1 and 2 in Task 12 (OPERATIONS exception, release notes); item 4 in Task 12 Step 7 (the box text explains the order); item 5 in Task 4 (`sanitize_forwarding_headers` doc comment) and Task 12 (README request-hygiene row, OPERATIONS); item 7 in "C2 and capability names"; item 8 in Task 9 (Listeners page limited to client IP); items 3 and 6 are E1b.
- **§9 Observability.** Task 3 (fields, families, overflow, pruning), Tasks 4–6 (values), Task 11 (E2E), Task 12 (docs).
- **§10.1 Console.** Task 1 (contract, `gen-types` titles, regenerated types), Task 8 (policies page and editors, `policyKindLabel`, `describe()` messages), Task 9 (Listeners page and editor, route editor note, explain row, Playwright). §10.3 local console: Task 10.
- **§11 Testing (E1a rows).** §11.1 FR-28 and FR-34 rows: Tasks 4, 5, 6 (E2E names exactly as listed), 8, 9. §11.2 unit lists: Tasks 1–6. §11.3: Tasks 4–6 and 11. §11.4: Task 7. §11.5: Tasks 1, 8, 9. §11.6: Task 10 (the C2 test is in "C2 and capability names").
- **§12 Delivery and the E1b prerequisites.** Reordered `request_filter` and its `RequestCtx` fields (Tasks 4–6); the CORS response step (Task 6); the chain-aware `sanitize_forwarding_headers` (Task 4); `protected.rs` (Task 2); the lowercase header-name rule and `Checker::max_items` (Task 1); access-log and `Observation` extensions (Task 3); the explain JSON extension point (Task 7); the console list-field and line-issue helpers and `policyKindLabel` (Task 8).
- **§13 Risks.** Threat-model controls are tested in Tasks 1, 4, 5, 6; the documented ones are in Task 12. The "verify before coding" items for E1a are answered under "Pingora 0.9.1 facts".
- **§14 Definition of done.** Task 12 Step 8.

**Placeholder scan.** No step says "TBD", "add appropriate error handling", "similar to Task N" or "write tests for the above". Every code step shows its code (full files for new modules, exact diffs or replace blocks for changes). Every run step gives the command and the expected result.

**Type consistency.** Checked across tasks:
- `CompiledClientIp { trusted, header, max_hops }` and `ForwardedHeader` (Task 1), as read by `client_ip::resolve` (Task 4).
- `CompiledIpAccess::admits(Option<IpAddr>, bool)` (Task 1), called with `Resolved::client` and `fallback.is_some()` (Task 5).
- `select_preflight`, `Preflight { route, cors, decision }`, `PreflightDecision`, `PreflightDenial::as_str` (Task 1), used by `proxy.rs` (Task 6) and `explain.rs` (Task 7).
- `CompiledCors::{allow_origin, allow_methods, allow_headers_value, expose_headers_value, credentials, max_age}` (Task 1), used by `cors.rs` (Task 6).
- `Observation::{peer_ip, client_ip_fallback, cors}`, `CorsOutcome`, `PolicyOutcome::IpDenied` (Task 3), filled by Tasks 4–6.
- `Fallback::as_str` values `malformed`, `too_many_hops` (Task 4) equal the metric `reason` values and the log values (Task 3).
- `sanitize_forwarding_headers(&mut RequestHeader, Option<&str>)` (Task 4) with `Resolved::forwarded_for()`.
- Explain `cors_preflight` `{policy_id, status, reason}` (Task 7) equals `ExplainMatch.cors_preflight` (Task 9) and the local-console pass-through test (Task 10).
- Capability names `client_ip`, `ip_access`, `cors` (Task 7) in Tasks 10, 11 and the C2 note.
- Generated TS names `ClientIp`, `IpAccessPolicy`, `CorsPolicy` (Task 1) in Tasks 8 and 9.
