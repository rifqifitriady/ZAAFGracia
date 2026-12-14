# ZAAF Gracia — Core gateway through V2 and web console U1

Date: 2026-12-12. Status: approved design, awaiting written-spec review.
Scope: two parallel sub-projects, each with its own implementation plan.

- **A. Core gateway:** tasks F0 + V1 + V2 from `docs/IMPLEMENTATION_PLAN.md`, rewritten from scratch.
- **B. Web console:** task U1 from `docs/IMPLEMENTATION_PLAN.md` and `docs/ui/WEB_CONSOLE_DESIGN.md`.

Everything else in the PRD (V3–V8, M2–M4, U2–U4, E*, R*) is out of scope for this spec.

## 1. Decisions taken

| Decision | Choice |
|---|---|
| Starting point | Import v0.4 documents, schema, proto and examples only. The earlier prototype code is not reused; its F0/F1/V1 evidence does not apply to this repository. |
| Core stack | As ADR-001/002/003: Rust 1.99.1, Pingora 0.9.1 with OpenSSL, mlua 0.12.3/Lua 5.4 (Lua is not used until V5). |
| Console stack | React + TypeScript + Vite, CSS variables + CSS Modules, React Aria Components, React Router. |
| Repository | Monorepo following `docs/PROJECT_STRUCTURE.md`: Cargo workspace at the root, pnpm app in `apps/web-console`, shared `contracts/`. |
| License | GPL-3.0 (repository LICENSE). This supersedes the PRD §9 recommendation of Apache-2.0; PRD text is updated in the same change set as this spec. Dependencies used here (Pingora Apache-2.0, mlua MIT, React MIT) are GPL-3.0 compatible. |

## 2. Shared contract

`contracts/config/native-v1alpha1.schema.json` (`apiVersion: gateway.example.org/v1alpha1`, `kind: GatewayConfig`) is the single contract between A and B.

- A parses and compiles it in Rust and is the authoritative semantic validator.
- B generates TypeScript types from it and runs a structure-only schema check with Ajv.
- Both report problems as `{code, pointer, message}` where `pointer` is an RFC 6901 JSON pointer, so U2 can later map Rust errors onto the same console fields.
- A schema change must update the Rust model, the generated TS types and tests in the same commit.

## 3. Sub-project A — core gateway (F0 + V1 + V2)

### 3.1 Units

| Unit | Responsibility | Depends on |
|---|---|---|
| `crates/gateway-config` | `parse_config(&[u8]) -> Result<NativeConfig, ConfigError>` (strict: unknown fields and duplicate object keys rejected, 4 MiB cap at the CLI); `compile_config(NativeConfig, &CompileContext) -> Result<CompiledConfig, ConfigError>` (unique IDs, references resolve, listener/route consistency, route index); `select_route(&CompiledConfig, &RequestMeta) -> Option<&CompiledRoute>` (pure). No Pingora, no I/O. | serde, serde_json, serde_path_to_error |
| `crates/gateway-runtime` | `Snapshot` (Arc of `CompiledConfig` + per-backend round-robin cursor), `SnapshotStore` (ArcSwap, single publish path, monotonic generation), `GatewayProxy` implementing Pingora `ProxyHttp`, runtime capability check. | gateway-config, pingora, arc-swap |
| `apps/gatewayd` | CLI `check`, `explain`, `serve`, `--version`, `--help`; process lifecycle; exit codes. | gateway-config, gateway-runtime, clap |

`gateway-policy`, `gateway-lua` and `gateway-telemetry` are created by V4, V5 and V7, not now.

### 3.2 Routing semantics (V1)

- Host: lowercased, port stripped, exact hostname match; every route lists at least one hostname (schema `minItems: 1`), so there is no catch-all host in v1alpha1.
- Path: `Exact` is byte-equal on the raw (not re-decoded) path; `PathPrefix /api` matches `/api` and `/api/...` but not `/apix`. A trailing slash in a PathPrefix value is ignored (`/api/` behaves as `/api`); prefix `/` matches every path.
- Methods, `headers` (case-insensitive name, exact value) and `query_params` (raw percent-encoded form, as in TECHNICAL_DESIGN §4) must all match.
- Tie-break, deterministic: Exact before PathPrefix, then longer path, then more header/query predicates, then config order.
- `explain` prints the selected route and action without contacting upstreams, IdPs or plugins.

### 3.3 CLI contract

| Command | Behaviour |
|---|---|
| `gatewayd check --config FILE [--output json]` | Structural + semantic validation; never opens sockets. |
| `gatewayd explain --config FILE --host H --method M --path P [--header 'N: V']... [--listener ID] [--output json]` | Static route selection. |
| `gatewayd serve --config FILE` | Validate, runtime capability check, bind listeners, proxy. |

Exit codes: 0 success; 1 config/validation (including `CAPABILITY_UNAVAILABLE`); 2 CLI arguments; 3 I/O, permission or runtime unavailable. JSON errors: `code`, `pointer`, `message`; secret values are never echoed.

### 3.4 Capability honesty rule

`check` validates the whole schema (JWT, rate limit, Lua plugins, TLS). `serve` refuses to start with `CAPABILITY_UNAVAILABLE` (exit 1), naming each pointer, when the config uses anything V2 does not implement:

- any route with non-empty `policy_ids` or `plugin_ids`;
- listener `protocol: HTTPS` or backend `tls.enabled: true` (V3);
- backend `protocol: HTTP2` unless upstream h2c is proven in V2 tests (see 3.6).

A gateway must never look like it enforces a policy it does not run. `examples/standalone/gateway-minimal.json` (no policies, no plugins) is added as the servable example.

Fields present in the config but not yet served are reported once at startup as warnings, not silently ignored: `admin.socket_path` (V6), `telemetry.metrics_address` (V7), and `timeouts.total_ms` (`NOT_ENFORCED`: Pingora 0.9.1 has no per-request deadline).

### 3.5 Request path (V2)

1. `new_ctx`: load the current `Arc<Snapshot>` once; generate a request ID.
2. `request_filter`: enforce `limits.max_in_flight` (503 `overloaded`); build `RequestMeta`; `select_route`; no match → 404 `{"code":"no_route","request_id":…}`.
3. `upstream_peer`: pick the endpoint by round-robin within the route's backend (weights honoured) from the same snapshot; apply `timeouts.connect_ms`, `upstream_header_ms`, `idle_ms`. Pingora applies `upstream_header_ms` to every upstream read, so it also bounds gaps between body chunks; V3 revisits this for SSE/WebSocket.
4. Request body: streamed, never fully buffered; `limits.max_body_bytes` enforced by counting bytes (413 before the response is committed). `max_header_bytes` is enforced by the gateway (431), because Pingora's own header limit is a fixed 1 MiB.
5. `fail_to_proxy`: connect refused / reset / invalid upstream response → 502 `upstream_unavailable`/`upstream_invalid`; timeout → 504 `upstream_timeout`. Valid upstream statuses, including upstream 404/500, pass through unchanged. Gateway-generated error bodies carry `code` and `request_id` and never upstream details.
6. `logging`: one JSON line per request to stderr: request_id, route_id, status, error code, durations. No query string, credentials, cookies or bodies.
7. Retries are off. (Amended before v0.1.0 with one exception: a `GET`, `HEAD` or `OPTIONS` that declares no body is retried once when the reused pooled connection it went out on was closed before any byte of a response arrived. Every other failure is still not retried. See README "Upstream retries" and ADR-019.) Client-supplied `X-Forwarded-For`/`Forwarded` are not trusted (no trusted-proxy config exists yet).

### 3.6 Protocols in V2

- Downstream HTTP/1.1; HTTP/2 cleartext (h2c) when `listener.http2: true`.
- Upstream HTTP/1.1. Upstream HTTP/2 without TLS (h2c) is supported by Pingora 0.9.1 (verified while planning), so `serve` accepts `HTTP2` backends; if `test_h2c_upstream` fails on a CI platform, `serve` refuses them instead.
- Preserve multi-value headers, body bytes and query string; HEAD/204/304 send no content.
- TLS, gRPC, WebSocket and SSE are V3.

### 3.7 Lifecycle

SIGTERM triggers Pingora graceful shutdown: 55 s grace plus 5 s final shutdown, within the 60-second limit (Pingora always waits the full grace period). SIGINT stops immediately. Full drain behaviour and reload are V6. No blocking file I/O on the request path.

### 3.8 Testing and CI for A

- Rust unit tests: parse (unknown field, duplicate key, bad types), compile (duplicate ID, missing backend/policy, listener mismatch), routing (segment boundary, method mismatch, tie-break, host with port, headers, query).
- CLI tests: `--version`, `--help`, unknown command → 2, invalid config → 1 with pointer, missing file → 3, `CAPABILITY_UNAVAILABLE` for `examples/standalone/gateway.json` under `serve`.
- E2E `tests/integration/test_proxy.py` (pytest) against the release binary and a local echo upstream: 200 with body/headers/query intact, multi-value headers, 404 no_route, 502 on upstream reset, 504 on timeout, round-robin across two endpoints, upstream connection reuse, 413 on oversized body, h2c downstream.
- `.github/workflows/rust.yml`: fmt check, clippy `-D warnings`, `cargo test --locked`, E2E, on Ubuntu 24.04 amd64 and arm64.

## 4. Sub-project B — web console U1

### 4.1 Structure

`apps/web-console/` with Vite, React, TypeScript strict, React Router, React Aria Components, lucide icons (always with a text label).

- `src/styles/tokens.css`: the 17 palette tokens, spacing (4/8/12/16/24/32), radii (cards 20–24 px, controls 10–12 px, pills for badges/filters) exactly as `docs/ui/DESIGN_SYSTEM.md`.
- Font: `@font-face` with `src: local("DT Flow ...")` for weights 400/500/600/700 only, fallback `system-ui, sans-serif`. No font binaries in the repository.
- Types generated from the native schema (`json-schema-to-typescript`) into `src/contract/`; generation runs in `pnpm build` and CI fails on drift.
- All UI strings in one English catalogue so an Indonesian catalogue can be added later.

### 4.2 State

`DraftProvider` with a reducer over `{ base, draft, version, dirty }`, loaded from `examples/standalone/gateway.json` at build time.

- Routes, Upstreams and Policies are views over the one draft document; no per-entity stores.
- Referential integrity: deleting a backend or policy still referenced by a route is blocked with the list of referencing routes; renaming an ID updates references.
- Schema check (Ajv, same schema) runs on change, labelled "Schema check — structure only", with errors mapped to fields by JSON pointer and announced via `aria-live`.
- Draft lives in memory; "Reset to example" and "Export JSON" (to run `gatewayd check` locally). No admin tokens or secrets in browser storage.

### 4.3 Views

| Area | Content |
|---|---|
| Overview | Counts of listeners, routes, upstreams, policies, plugins; banner "No gateway is connected. Configuration changes are not live."; no traffic metrics. |
| API Routes | Table with search and method filter; inspector at 2:1 with request-path diagram (listener → match → policies → upstream); editor in order Identity → Match → Upstream → Policy with field errors and unsaved-changes guard. |
| Upstreams | Backend list; editor for endpoints, weights, load balancing; "used by" routes. |
| Policies | JWT and local rate limit (rate r, burst B, labelled "per node"); "used by" routes. |
| Planned | Plugins, Gateways, Configuration, Activity, Settings, and the collapsible group **Reverse Proxy & Ingress Controller** with its 12 children from `docs/ui/REVERSE_PROXY_INGRESS_MENU.md`. Each shows a "Planned" badge, what the page will do and its prerequisite tasks; no actions. |

Header: workspace context "Example workspace · source: file · not connected". **Validate**, **Explain** and **Apply** are visible but disabled with a written reason ("Requires local console (U2)" / "Requires runtime apply (U3)"). The browser never imitates Rust validation or route matching.

### 4.4 Responsive and accessibility

- ≥1200 px: sidebar 224–240 px + workspace, main/inspector 2:1.
- 768–1199 px: collapsible sidebar, inspector below.
- <768 px: navigation drawer with focus management, routes as cards, one-column forms.
- WCAG 2.2 AA target: visible focus, labels on every control, status never by colour alone, `prefers-reduced-motion` honoured, transitions 120–180 ms.

### 4.5 Testing and CI for B

- Vitest + Testing Library: reducer (integrity, versioning, dirty state, rename), schema-check mapping, key components.
- Playwright at 1440/1024/768/390 px: navigation by keyboard, editor flow, disabled-action reasons, axe-core with no violations, real browser screenshots saved as CI artifacts, and a check that DT Flow is the computed font when installed (fallback asserted readable when not).
- `.github/workflows/web.yml`: `pnpm install --frozen-lockfile`, typecheck, lint, Vitest, Playwright (Chromium).

## 5. Out of scope and known risks

- Out of scope: TLS, JWT, rate limiting, Lua execution, reload/admin socket, metrics, packaging, Python components, U2 adapter, apply.
- Pingora 0.9.1 lacks HTTP/1 response trailers (known from the v0.4 docs); not needed until V3.
- Upstream h2c support is unverified; handled by the rule in 3.4.
- DT Flow cannot be redistributed yet; the console must remain usable with the fallback font.

## 6. Definition of done

A: all tests in 3.8 pass locally and on both Linux architectures in CI; `serve` proxies `gateway-minimal.json` end to end.
B: all tests in 4.5 pass in CI; screenshots at four widths are produced from the real app.
Both: README status table updated to say exactly what is implemented.
