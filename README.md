<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme/banner-light.svg">
  <img alt="ZAAF Gracia, an open-source API gateway: route, secure and observe HTTP, gRPC and WebSocket traffic with a Rust data plane and a web console. Clients (web app, mobile, service) reach gatewayd (Rust, Pingora), which does route match, JWT and rate limit, and Lua plugins, then sends requests to the upstreams orders (2 endpoints), catalog (1 endpoint) and echo (1 endpoint). A request over the limit gets a 429. The banner also names hot reload" src="docs/assets/readme/banner-dark.svg" width="100%">
</picture>

<br>

<a href="https://github.com/rifqifitriady/ZAAFGracia/releases/tag/v0.2.0"><img alt="Release v0.2.0" src="https://img.shields.io/badge/release-v0.2.0-6941c6?style=flat-square"></a>
<a href="LICENSE"><img alt="License GPL-3.0" src="https://img.shields.io/badge/license-GPL--3.0-3b2190?style=flat-square"></a>
<img alt="Rust 1.99.1" src="https://img.shields.io/badge/Rust-1.99.1-201a32?style=flat-square&logo=rust&logoColor=white">
<img alt="Pingora 0.9.1" src="https://img.shields.io/badge/Pingora-0.9.1-5530aa?style=flat-square">
<img alt="Python 3.12 or newer" src="https://img.shields.io/badge/Python-3.12%2B-2754f5?style=flat-square&logo=python&logoColor=white">
<img alt="React 19" src="https://img.shields.io/badge/React-19-0b7a99?style=flat-square&logo=react&logoColor=white">
<img alt="Linux amd64 and arm64" src="https://img.shields.io/badge/runs%20on-Linux%20amd64%20%C2%B7%20arm64-17804f?style=flat-square&logo=linux&logoColor=white">

<a href="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/rust.yml"><img alt="Rust CI" src="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/rust.yml/badge.svg?branch=main"></a>
<a href="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/web.yml"><img alt="Web console CI" src="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/web.yml/badge.svg?branch=main"></a>
<a href="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/local-console.yml"><img alt="Local console CI" src="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/local-console.yml/badge.svg?branch=main"></a>
<a href="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/control-plane.yml"><img alt="Control plane CI" src="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/control-plane.yml/badge.svg?branch=main"></a>
<a href="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/package.yml"><img alt="Package CI" src="https://github.com/rifqifitriady/ZAAFGracia/actions/workflows/package.yml/badge.svg?branch=main"></a>

**An open-source API gateway for VM and Kubernetes:**<br>
a Rust data plane on Pingora that routes, secures and observes HTTP, gRPC, WebSocket and SSE traffic,<br>
with bounded Lua plugins, atomic hot reload, a web console and optional Python management components.<br>
<sub>Release v0.2.0 ships for Linux VMs (Ubuntu 24.04, amd64 and arm64).</sub>

[Features](#features) · [Screenshots](#screenshots) · [Quick start](#quick-start) · [Architecture](#architecture) · [Status](#status) · [Roadmap](#roadmap) · [Build](#build) · [Operations](docs/OPERATIONS.md) · [Limits](#limits) · [Layout](#layout)

</div>

<br>

<p align="center">
  <img alt="The console's traffic map: a Ctrl and scroll-wheel zoom into the routes, a drag that pans to the upstreams with their endpoint weights, then zoom out and reset" src="docs/assets/readme/console-traffic-map-zoom.gif" width="88%">
</p>
<p align="center"><sub>The traffic map in the web console, drawn from the draft configuration: clients, listener, gateway, routes and upstreams on a dotted canvas that zooms (50 to 250 %) and pans.</sub></p>

## Features

<table>
<tr>
<td width="33%" valign="top">

**⇄ Routing**<br>
<sub>Host, method, Exact or PathPrefix path, headers and query. Weighted round-robin over backends and their endpoints, with connection reuse. <code>gatewayd explain</code> shows which route a request selects, before anything is served.</sub>

</td>
<td width="33%" valign="top">

**⌁ Protocols & TLS**<br>
<sub>HTTP/1.1 and HTTP/2 (h2c, or h2 through ALPN on HTTPS) on both sides. gRPC (unary and streaming), WebSocket and SSE. Upstream TLS with SNI is always verified; it cannot be turned off.</sub>

</td>
<td width="33%" valign="top">

**⊘ Policies**<br>
<sub>JWT (RS256) against the policy's JWKS, failing closed with 503 once the keys are stale. Per-node token-bucket rate limits by client IP, JWT subject or consumer, answering 429 with <code>Retry-After</code>. IP allow and deny lists, and CORS with preflights answered by the gateway. Route filters rewrite the upstream path and host and edit request headers, response headers and the query; with version routing they send `/v1` and `/v2` to different upstreams.</sub>

</td>
</tr>
<tr>
<td valign="top">

**◈ Lua plugins**<br>
<sub>Lua 5.4 header plugins (<code>before_upstream</code>) on a bounded executor: every call has a time, instruction and memory budget, and a full or slow queue answers 503 <code>plugin_overloaded</code>.</sub>

</td>
<td valign="top">

**↻ Atomic hot reload**<br>
<sub>SIGHUP, <code>POST /v1/reload</code> or <code>systemctl reload</code>. A failed reload keeps the running configuration; unchanged rate-limit buckets, JWKS caches and the Lua executor carry over; old generations drain.</sub>

</td>
<td valign="top">

**◔ Observability**<br>
<sub>Prometheus <code>/metrics</code> with at most 1024 labelled series, a JSON access log (schema 1) that a slow reader never slows down, and an admin socket with health, status and reload.</sub>

</td>
</tr>
<tr>
<td valign="top">

**⊞ Protection**<br>
<sub>A process-wide in-flight cap, header and body caps, a total deadline, dot-segment path rejection, rewritten <code>X-Forwarded-For</code> (trusted proxies per listener) and one safe retry of a stale pooled connection.</sub>

</td>
<td valign="top">

**▣ Web console**<br>
<sub>A React console: an example mode in the browser alone, a local console that validates with the real <code>gatewayd check</code>, apply and rollback through the admin socket, and live traffic per route.</sub>

</td>
<td valign="top">

**⬡ Control plane**<br>
<sub><code>gateway-control</code>: OIDC sign-in with roles, drafts per deployment set, validation with <code>gatewayd check</code>, published revisions, an audit log and an outbox in PostgreSQL 17. Its distributor sends each revision to <code>gatewayd serve --managed</code> nodes over mTLS gRPC, canary nodes first, with rollback and an optional staleness limit. A node keeps a disk cache and restarts without the control plane.</sub>

</td>
</tr>
</table>

Packaging: Linux amd64 and arm64 tarballs with `install.sh`, a hardened systemd unit (`Type=notify`), CycloneDX SBOMs and SHA-256 checksums, plus a container recipe that CI builds and tests. Licensed under the GPL-3.0.

## Screenshots

<sub>The web console in example mode (<code>pnpm dev</code> alone), Chromium at 1440 × 900. The draft is the bundled example, <code>examples/standalone/gateway.json</code>, plus two routes and two upstreams added in the editor. Nothing is connected to a gateway, so no traffic numbers are shown.</sub>

<img alt="Traffic map: clients, the HTTP/1.1 listener on 127.0.0.1:8080, the ZAAF Gracia gateway, the routes echo-route, orders-api and catalog-api with their policies, and the upstreams echo, orders (two endpoints at 75 and 25 percent) and catalog, on a dotted canvas with zoom controls" src="docs/assets/readme/console-traffic-map.webp">
<p align="center"><sub>Traffic map: how a request travels from clients through the listener and the gateway to each route and the weighted endpoints of its upstream.</sub></p>

<img alt="Overview: KPI cards for one listener, three routes, three upstreams, one policy and no plugins, the draft changes against the example, and the workspace card" src="docs/assets/readme/console-overview.webp">
<p align="center"><sub>Overview: what the draft contains and what changed since the example.</sub></p>

<table>
<tr>
<td width="50%"><img alt="API Routes: three routes with hostnames, match, methods, upstream and policies, and the inspector for orders-api showing its request path from listener to match, policies and upstream" src="docs/assets/readme/console-routes.webp"><br><sub>API Routes: the request path of the selected route.</sub></td>
<td width="50%"><img alt="Route editor for orders-api: identity with route ID and listener, then match with hostnames, path match type PathPrefix, path /orders and the methods GET and POST" src="docs/assets/readme/console-route-editor.webp"><br><sub>Route editor: identity, match, upstream and policies.</sub></td>
</tr>
<tr>
<td width="50%"><img alt="Upstreams: echo, orders and catalog with their endpoints and weights, protocol, TLS, load balancing and the routes that use them" src="docs/assets/readme/console-upstreams.webp"><br><sub>Upstreams: endpoints, weights and which routes use them.</sub></td>
<td width="50%"><img alt="Policies: the ip-limit local rate limit at 100 requests per second with a burst of 200, keyed by client IP and used by echo-route" src="docs/assets/readme/console-policies.webp"><br><sub>Policies: a per-node rate limit and where it is bound.</sub></td>
</tr>
</table>

## Quick start

| | How |
|---|---|
| **VM (Ubuntu 24.04, amd64 or arm64)** | Download `zaaf-gracia-<version>-linux-<arch>.tar.gz` and `SHA256SUMS` from the [v0.2.0 release](https://github.com/rifqifitriady/ZAAFGracia/releases/tag/v0.2.0), verify, extract and run `sudo ./deploy/vm/install.sh`. See [Install on a VM](#install-on-a-vm) and [docs/runbooks/vm.md](docs/runbooks/vm.md). |
| **From source** | Rust 1.99.1 (pinned), a C toolchain, CMake, pkg-config and OpenSSL 3; see [Build](#build). |
| **Web console only** | `cd apps/web-console && pnpm install && pnpm dev`: example mode, no gateway needed. |
| **Local console** | `zaaf-console` serves the console on 127.0.0.1 with validate, explain, apply and live traffic: [python/local-console/README.md](python/local-console/README.md). |

```sh
cargo build --release --locked -p gatewayd

# Validate a configuration and see which route a request selects
target/release/gatewayd check --config examples/standalone/gateway.json --output json
target/release/gatewayd explain --config examples/standalone/gateway.json \
  --host api.localhost --method GET --path /api/orders --output json

# Proxy api.localhost/api on 127.0.0.1:8080 to 127.0.0.1:9000
target/release/gatewayd serve --config examples/standalone/gateway-minimal.json
```

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/readme/architecture-light.svg">
  <img alt="Architecture in three groups. Request path: Clients (HTTP/1.1 and HTTP/2, h2c and TLS with ALPN, gRPC, WebSocket, SSE) reach gatewayd (Rust, Pingora 0.9.1, one configuration generation per request), which runs Listener (HTTP or HTTPS, h2 via ALPN, h2c), Route match (host, method, path, headers, query), Policies (JWT RS256 with JWKS, local rate limit), Lua plugins (before_upstream, bounded executor) and Upstream (weighted round robin, TLS verified, stale-connection retry), with the gateway errors 400, 401, 404, 413, 429, 431, 500, 502, 503 and 504, each with an error code, before the Backends (HTTP1 or HTTP2, optional TLS, weighted endpoints, upstream health). Operate one node: Admin socket (/health/live, /health/ready, /v1/status, POST /v1/reload), Metrics (Prometheus text on telemetry.metrics_address), Access log (JSON lines on stderr, schema 1, bounded queue) and Reload (SIGHUP or admin, atomic, drains old generations). Manage: the Web console (React, example mode), the local console zaaf-console (FastAPI on 127.0.0.1, gatewayd check and explain, apply, rollback and audit through the admin socket, apply and live traffic), gateway-control (FastAPI, PostgreSQL 17, OIDC and RBAC, drafts, validation with gatewayd check, published revisions, audit log, transactional outbox) and Distribution (an mTLS gRPC stream to gatewayd serve --managed nodes, ACK or NACK per revision, epoch fencing)" src="docs/assets/readme/architecture-dark.svg" width="100%">
</picture>

- **Data plane.** `gatewayd` is one Rust process on Pingora 0.9.1 that reads one native JSON configuration (`contracts/config/native-v1alpha1.schema.json`). Every request runs on the configuration generation that was current when it started.
- **One node, managed locally.** `zaaf-console` keeps a versioned draft, validates and explains it with the real `gatewayd`, applies it through the admin socket and reads live traffic from the loopback `/metrics`.
- **Many nodes, managed centrally.** `gateway-control` stores drafts, validation results, revisions and the audit log in PostgreSQL. Its distributor sends the newest published revision to the registered nodes of a deployment set, canary nodes first and the others after the soak time, which run `gatewayd serve --managed` and answer ACK or NACK; see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md).

## Status

The repository started from the **v0.4 documentation baseline** in `docs/`. The documents describe F0/F1/V1 as "tested locally": that evidence belongs to an earlier prototype. This table is the source of truth for what the code here does.

| Capability | State |
|---|---|
| `gatewayd check`: strict parse, schema constraints, semantic compile, JSON pointer errors | Implemented |
| `gatewayd explain`: static route selection (host, method, Exact/PathPrefix, headers, query) | Implemented |
| `gatewayd serve`: HTTP/1.1 and h2c downstream, HTTP/1.1 and h2c upstream, weighted round-robin, connection reuse | Implemented |
| Gateway errors 400 `bad_request`, 403 `ip_denied` and `cors_preflight_denied` and `forbidden` (an `authorization` policy refused a valid identity), 404 `no_route`, 413, 431, 502 (`upstream_unavailable`, `upstream_invalid`, `upstream_tls`), 503 `overloaded`, `plugin_overloaded`, `plugin_timeout` and `plugin_unavailable` (plugins), `config_stale` (a managed node past its staleness limit, before any route is chosen) and `no_healthy_upstream`, 504, and the log-only `plugin_rejected` (the client sees the Python plugin's own 4xx); JSON access log on stderr (including `jwt_policy`: the id of the JWT policy that validated the request's token, otherwise null; null when the JWT policy refused the request (401, 503 `jwks_unavailable`), set once a token was accepted, so also on 403 `forbidden`, on 429 `rate_limited` and on plugin failures (500 `plugin_failed`, 503 `plugin_overloaded`, `plugin_timeout`, `plugin_unavailable`); never the subject) | Implemented |
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms, also before a `;` or `%3b` parameter such as `..;`) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and one `X-Forwarded-For` set: the peer IP, or the chain resolved through the listener's trusted proxies (`client_ip`) | Implemented |
| Upstream retries: off, with one exception: a `GET`, `HEAD` or `OPTIONS` that declares no body is sent once more, on a new try, when the reused pooled upstream connection it went out on was closed before any byte of a response arrived. See [Upstream retries](docs/OPERATIONS.md#upstream-retries) | Implemented (v0.1.0) |
| HTTPS listeners: certificate chain and key loaded and checked at startup (`TLS_UNAVAILABLE` exit 3, `TLS_INVALID` exit 1, before binding); ALPN `h2` + `http/1.1` when `http2` is true | Implemented |
| Upstream TLS: SNI = `server_name`, chain and hostname always verified, `ca_file` or the system trust store, ALPN from `backend.protocol`; failures are 502 `upstream_tls` | Implemented |
| gRPC (unary, client, server and bidi streaming; status, trailers, `grpc-timeout` and cancellation forwarded), WebSocket, SSE; `timeouts.stream_idle_ms` (default 300000) for streams. gRPC needs an `http2: true` listener (h2c, or h2 via ALPN on HTTPS) and an `HTTP2` backend. WebSocket is HTTP/1.1 `Upgrade: websocket` only: Pingora 0.9.1 forwards no other upgrade (no RFC 8441 WebSocket over HTTP/2) | Implemented |
| JWT (RS256): `Authorization: Bearer` (exactly one header, visible ASCII only, token at most 8192 bytes) validated against the policy's JWKS (`kid` lookup, `iss`, `aud`, `exp`/`nbf`/`iat` with `clock_skew_seconds`, `sub` required, non-empty, at most 256 bytes, no control characters); 401 `unauthorized` with `WWW-Authenticate`, 503 `jwks_unavailable` until the JWKS is fetched or once it is older than `max_stale_seconds` | Implemented |
| Local rate limit: per-node token bucket per `client_ip`, `jwt_subject` or `consumer` (`rate_per_second`, `burst`); 429 `rate_limited` with `Retry-After` | Implemented |
| Identity and authorization: a `jwt` policy with an `identity` block extracts scopes, roles, a tenant and named claims from a verified token; an `authorization` policy (`require` and `deny` over scopes, roles, tenants, consumers and claims) answers 403 `forbidden`, after authentication and before rate limits; `x-zaaf-auth*` request headers are always removed from the client request, and `identity.forward` sets them from the verified identity. Details in [docs/OPERATIONS.md](docs/OPERATIONS.md#identity-and-authorization-e2b1) | Implemented |
| API keys (managed nodes only): an `api_key` policy reads a key (`zgk1_...`) from a request header and checks it against a key set that the control plane keeps current on every node over the node stream; a key is shown once when created, only a keyed digest is stored, keys expire, rotate with an overlap and revoke, and a node that has lost the control plane follows the `credential_sets` posture of the document (`reject`, or `accept_last_known` for a bounded time). A valid key gives the identity `api_key:<consumer>`, which an `authorization` policy can use. Details in [docs/OPERATIONS.md](docs/OPERATIONS.md#api-keys-and-the-credential-channel-e2b2) | Implemented |
| Downstream client certificates: a listener's `client_auth` verifies client certificates during the handshake (trust bundle from `ca_file`, or `ca_ref` on a managed node; `optional` or `required`; chain depth; no session resumption) and a `client_cert` policy maps a verified certificate to a consumer by SAN URI, SAN DNS or public-key pin, with expiry, a revocation list and trust-bundle changes enforced on every request of a live connection; 401 `unauthorized` with `auth_reason`. Details in [docs/OPERATIONS.md](docs/OPERATIONS.md#downstream-client-certificates-e2d) | Implemented (static mappings, and registrations and revocations distributed by the control plane on managed nodes) |
| Token introspection (managed nodes only): an `introspection` policy accepts an opaque `Authorization: Bearer` token only when one HTTPS endpoint (RFC 7662) says it is active for the policy's `issuer` and `audience`, with a client secret taken from a secret reference. Answers are cached per token (at most 300 s, never past the token's own `exp`), calls for one token are shared, calls are bounded by `max_in_flight`, one deadline and a per-client-IP limit on cache misses, and an endpoint failure is 503 `introspection_unavailable`, never an allow. A `jwt` policy also takes `token_profile: rfc9068` and `required_claims`, so that ID and refresh tokens of the same issuer are refused. Details in [docs/OPERATIONS.md](docs/OPERATIONS.md#token-introspection-and-jwt-token-profiles-e2c) | Implemented |
| Lua header plugins (SDK `gateway.lua/v1`): bundles under `plugin_root` loaded and compiled at startup (`PLUGIN_UNAVAILABLE` exit 3, `PLUGIN_INVALID` exit 1, before binding); `before_upstream` set/append/remove of non-protected request headers on a bounded executor (`lua_executor`); 503 `plugin_overloaded`, 500 `plugin_failed` | Implemented |
| Python plugin servers: the gateway calls separate Python processes over a Unix socket (gRPC `gateway.plugin.v1`, `BEFORE_UPSTREAM`) with a persistent connection, per-server in-flight and queue limits, a per-call deadline, a circuit breaker, validated header mutations (owned headers only) and an optional bounded reject; fail-closed by default or fail-open per entry. Servers are verified at startup and reload (`PLUGIN_UNAVAILABLE` exit 3, `PLUGIN_INVALID` exit 1), `gatewayd check --probe-plugins` verifies them from the command line, and `/v1/status` and `/metrics` show their state. The plugin server and SDK ship in the release and install with `deploy/vm/install.sh --with-python-plugins` (hardened systemd unit, runbook: [Python plugins](docs/runbooks/python-plugins.md)); a managed node accepts plugin servers whose sockets lie inside `files.allowed_roots` (`PATH_NOT_ALLOWED` otherwise). See [Python plugins](docs/OPERATIONS.md) | Implemented (client, server and SDK, managed profile); Linux test results and the latency profile not yet recorded |
| Atomic reload (`POST /v1/reload`, `gatewayd reload`, SIGHUP), admin socket (`/health/live`, `/health/ready`, `/v1/status`), drain of retired generations | Implemented; unchanged rate-limit buckets, JWKS caches and the Lua executor are carried across reloads. See [Reload and admin socket](docs/OPERATIONS.md#reload-and-admin-socket) |
| Metrics: Prometheus text 0.0.4 on `telemetry.metrics_address` (`GET /metrics`, no auth; a non-loopback address logs `METRICS_EXPOSED`; bind failure exits 3 `METRICS_UNAVAILABLE`); requests, durations, internal `pre_upstream` stage, upstream time and responses, in-flight, overload, streams, generation, access-log drops, upstream retries, upstream health (ejections, probes, endpoint gauge), JWT/rate-limit/Lua outcomes, IP access refusals, CORS preflights, client-IP fallbacks, JWKS age, Lua queue depth; at most 1024 labelled series (`_other` beyond). See [Metrics](docs/OPERATIONS.md#metrics) | Implemented |
| Access log schema 1 (one JSON line per request on stderr, queue 4096, drops counted) filtered by `telemetry.log_level`. See [Access log](docs/OPERATIONS.md#access-log) | Implemented |
| Total request deadline (`timeouts.total_ms`, route `total_timeout_ms`): best effort, non-stream requests only. See [Total deadline](docs/OPERATIONS.md#total-deadline-and-resource-protection) | Implemented |
| Packaging: Linux amd64/arm64 tarballs, `install.sh`/`uninstall.sh`, hardened systemd unit (`Type=notify`), container recipe (built and tested in CI, not pushed), SBOM, SHA-256 checksums, provenance attestation when the repository is public, draft GitHub release | Implemented |
| Web console (`apps/web-console`) | Example mode when opened alone (`pnpm dev`): one in-memory draft of the example config with a structure-only schema check. Served by `zaaf-console` it is the local console, with `--admin-socket` it applies to a running gateway, and it shows live traffic from gatewayd's metrics. See [apps/web-console/README.md](apps/web-console/README.md). |
| Local console (`python/local-console`) | Implemented: `zaaf-console` serves the console on 127.0.0.1 with an `admin` sign-in (default `admin123`, must be changed at first sign-in), keeps one versioned draft of a `--config` file, and validates and explains it with the real `gatewayd check`/`explain` (static only). Local mode (needs a gatewayd with the admin socket, which `main` has): with `--admin-socket`, Apply, Rollback, Adopt live file, runtime status and an audit log are implemented in the backend and tested against the real gatewayd, and the web console has the Review & apply, History, Gateways and Activity pages, with re-authentication and no success shown before the gateway confirms it; both are tested end to end against a real gatewayd (`ZAAF_E2E_APPLY=1 pnpm test:e2e:apply`). The installer option for `/etc/gateway/managed/` is a follow-up. Live traffic: when the `telemetry.metrics_address` of the configuration gatewayd runs is a loopback IP with a fixed port, the console reads gatewayd's `/metrics` every 5 s while someone looks and shows req/s, p95, 4xx and 5xx share per route and per upstream, plus upstream failures (no answer from the upstream) apart from 5xx, as charts with data tables on the Overview and route detail and as numbers on the Traffic map. Rates come from real scrapes only: gaps stay gaps, and otherwise it says why there are no numbers. See [python/local-console/README.md](python/local-console/README.md). |
| Control plane (`python/control-plane`, `gateway-control`): Bearer tokens from any OIDC identity provider (RS256, ES256) with four roles (`viewer` < `editor` < `publisher` < `admin`), one draft per deployment set, validation with the real `gatewayd check`, publish to immutable revisions, an audit log and a transactional outbox in PostgreSQL 17. This part sends nothing to any node and never changes a gateway itself; the distributor below delivers the published revisions. See [python/control-plane/README.md](python/control-plane/README.md) | Implemented (v0.2.0) |
| Upstream health: optional `backends[].health` with active probes (TCP or TLS connect, or HTTP `GET` with an `expected_status` range; healthy and unhealthy thresholds; one `upstream-health` thread, at most 64 probes at once) and passive outlier detection (consecutive real-traffic failures, ejection doubling up to `max_ejection_ms` with ±10 % jitter, a half-open budget), and `max_ejected_percent`. A route skips a backend with no usable endpoint and answers 503 `no_healthy_upstream` only when every backend is down. No retry is added. See [Upstream health](docs/OPERATIONS.md#upstream-health) | Implemented |
| Route filters and version routing: route `filters` (`url_rewrite` of the upstream path by prefix or full path and of the upstream host; request and response header modifiers; request query modifier; at most 16 operations per modifier, protected names refused), computed once and applied to the upstream request, the matched route's policies always running on the original request; access log `original_path`, `effective_path` and `effective_host`; `gatewayd explain` shows the rewrite. See [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing) and `examples/standalone/gateway-versioning.json` | Implemented |
| Response cache: opt-in local cache of public `GET` and `HEAD` answers (`response_cache_store` and the `response_cache` policy), one strict byte and entry bound for the process, a closed list of request headers that may be present, no cache of anything that carries identity, coalescing of concurrent misses, revalidation with the stored validator, `POST /v1/cache/flush` of a route or the store on the admin socket, `cache` status, metrics and access-log fields, and a `cache` block in `gatewayd explain`. See [Response cache](docs/OPERATIONS.md#response-cache) and `examples/standalone/gateway-cache.json`. Partitions by principal or tenant are not built yet: the cache key has no partition | Implemented; tested in CI on Linux amd64 and arm64, including a cache soak; throughput and latency are not measured |
| Client IP, IP access and CORS: listener `client_ip` (`trusted_proxies`, `X-Forwarded-For` or `Forwarded`, `max_hops`; a malformed or too long chain falls back to the peer and is counted); policy `ip_access` (IPv4 and IPv6 CIDR `allow` and `deny`, deny wins, 403 `ip_denied`); policy `cors` (exact origins or `*`, preflights answered 204 or 403 `cors_preflight_denied` by the gateway and never forwarded, CORS headers and `Vary: Origin` on every response of the route, gateway errors included). Access log `client_ip` is the resolved client, `peer_ip` the TCP peer. See [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors) | Implemented |
| Distribution and node enrollment: `gatewayd serve --managed` receives published revisions from the control plane over one mTLS gRPC stream and answers ACK or NACK, with operator-issued node certificates, a node registry, epoch fencing and a nodes view in the Admin API. See [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [python/control-plane/README.md](python/control-plane/README.md#distributor-c2) | [Implemented](docs/OPERATIONS.md#managed-mode-c2) |
| Rollout and offline behavior: a publish reaches the canary nodes first and the other nodes after a soak (promoted automatically, halted by a NACK or by hand), rollback republishes old content as a new generation (admin), a set policy sets the soak and an optional staleness limit (503 `config_stale` and readiness `snapshot_stale` once a node has heard nothing for that long), and a node writes its last ACKed snapshot and fencing state to a private cache directory, restarts from it while the control plane is down, confines the paths a document names to `files.allowed_roots`, and serves a plain-HTTP readiness endpoint (`health.address`). See [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) | [Implemented](docs/runbooks/managed.md) |
| Secrets for managed nodes: write-only secrets per deployment set, stored encrypted in PostgreSQL under a key-encryption key file, pinned by each revision, sent to nodes in the snapshot over TLS 1.3 and kept in node memory only; listener `tls.certificate_ref` and `tls.private_key_ref` take a certificate and key from the bundle, and a new version replaces them without a restart; a revoked version is not sent. See [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) | Implemented |

## Roadmap

| Track | Milestones | State |
|---|---|---|
| Core gateway | check and explain · HTTP proxy · TLS and streaming · JWT and rate limit · Lua plugins · reload and admin socket · observability · packaging | Released in **v0.1.0** (tag `v0.1.0`), with the stale-connection retry (ADR-019) |
| Console | example mode · local console · apply, rollback and live traffic | Released in **v0.1.0** (source only; the tarballs hold the gateway) |
| Control plane | drafts, validate, publish, audit, outbox | Released in **v0.2.0** (source only) |
| Upstream health | active and passive health checks, ejection, circuit breaker | Released in **v0.2.0**: see [Upstream health](docs/OPERATIONS.md#upstream-health) |
| Edge policies | client IP, IP access and CORS · route filters and version routing | Released in **v0.2.0**: see [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors) and [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing) |
| Response cache | local response cache for public GET and HEAD | On `main` after v0.2.0: see [Response cache](docs/OPERATIONS.md#response-cache); throughput and latency are not measured; partitions by identity are not built yet |
| Distribution | mTLS snapshot distribution and node enrollment | Released in **v0.2.0**: see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) |
| Rollout and offline | canary rollout, rollback, control-plane outage, offline restart from the disk cache, staleness limit | Released in **v0.2.0**: see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) |
| Python plugins | plugin servers, SDK, packaging and the managed profile | Released in **v0.2.0**: see [Python plugins](docs/runbooks/python-plugins.md); the latency profile is not measured |
| Managed console | read-only views · edit, validate and publish · rollout operations and step-up | Released in **v0.2.0** (source only): see [python/managed-console/README.md](python/managed-console/README.md) |
| Secrets | write-only secrets for managed nodes and listener certificates from references | Released in **v0.2.0**: see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) |
| API keys | key sets, consumers and keys created through the Admin API and checked by managed nodes | Implemented: see [API keys and the credential channel](docs/OPERATIONS.md#api-keys-and-the-credential-channel-e2b2); propagation times are not measured |
| Token introspection | opaque tokens checked at an RFC 7662 endpoint, and JWT token profiles | Implemented: see [Token introspection and JWT token profiles](docs/OPERATIONS.md#token-introspection-and-jwt-token-profiles-e2c); outage and revocation bounds are in that section, latency is not measured |

## Build

Requires Rust 1.99.1 (pinned in `rust-toolchain.toml`), a C toolchain, CMake, pkg-config and OpenSSL 3 development files.

On Ubuntu 24.04: `sudo apt-get install build-essential cmake libssl-dev pkg-config python3-venv` (`python3-venv` is for the end-to-end tests).

On macOS with Homebrew:

```sh
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1
# Only if `cmake` is not on PATH:
export CMAKE=/path/to/cmake
```

```sh
cargo build --release --locked -p gatewayd
```

## Install on a VM

Release tarballs for Ubuntu 24.04 (amd64, arm64) are attached to each GitHub release with `SHA256SUMS` (SHA-256 checksums) and CycloneDX SBOMs, which are always published; a build-provenance attestation is added when the repository is public. To verify a download, put the tarball and `SHA256SUMS` in one directory and run `sha256sum --check --ignore-missing SHA256SUMS` (details in [docs/runbooks/vm.md](docs/runbooks/vm.md)). Extract one and run `sudo ./deploy/vm/install.sh`; see [docs/runbooks/vm.md](docs/runbooks/vm.md), [upgrade.md](docs/runbooks/upgrade.md) and [rollback.md](docs/runbooks/rollback.md). For local development without root use `examples/standalone/gateway-dev.json`. The unit is `Type=notify` (ready after the `ready` line), `systemctl reload` applies a config change without a restart, and `/etc/gateway/gateway.json` is never overwritten by an upgrade. The admin socket is `/run/gateway/admin.sock`; metrics are on `127.0.0.1:9090` and logs go to journald. A restart takes about 55 s because of the shutdown grace period. The container recipe is `deploy/Dockerfile.gatewayd` (no image is published; see the header of the file for the read-only run flags, the 75 s stop timeout, the admin socket and the metrics port).

## Use

```sh
target/release/gatewayd check --config examples/standalone/gateway.json --output json
target/release/gatewayd explain --config examples/standalone/gateway.json \
  --host api.localhost --method GET --path /api/orders --output json
target/release/gatewayd serve --config examples/standalone/gateway-minimal.json
```

`serve` proxies `api.localhost/api` on 127.0.0.1:8080 to 127.0.0.1:9000. `gateway.json` binds a rate-limit policy, which `serve` enforces; `gateway-jwt.json` binds a JWT policy too: a request with a Bearer token gets 503 `jwks_unavailable` because its `jwks_url` (`issuer.example.test`) cannot be fetched, and a request without one gets 401 first; `gateway-lua.json` binds a rate-limit policy and a Lua plugin, and `serve` runs both: the plugin adds `x-gateway` to requests the policy lets through. Exit codes: 0 success, 1 invalid configuration or unavailable capability, 2 invalid arguments, 3 I/O or runtime failure. SIGTERM is graceful: Pingora always waits the full 55 s grace period, then up to 5 s to stop, so shutdown takes 55 s even when idle (at most 60 s) (a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first). SIGINT stops immediately. SIGQUIT is treated like SIGTERM; listening sockets are never handed to an upgrade socket.

The operator reference for `serve` is in **[docs/OPERATIONS.md](docs/OPERATIONS.md)**:

- [Startup, readiness and failure behaviour](docs/OPERATIONS.md#startup-readiness-and-failure-behaviour): TLS and plugin loading, listener probing, the `ready` line, panics and JWKS fetching.
- [Metrics](docs/OPERATIONS.md#metrics): every Prometheus family, its labels and the cardinality bound.
- [Access log](docs/OPERATIONS.md#access-log): schema 1 fields, log levels and what is never logged.
- [Total deadline and resource protection](docs/OPERATIONS.md#total-deadline-and-resource-protection): deadlines, slow clients, overload and bounded queues.
- [Upstream retries](docs/OPERATIONS.md#upstream-retries): the one stale-connection retry and everything that is never retried.
- [Upstream health](docs/OPERATIONS.md#upstream-health): the `health` block, active probes, passive ejection, selection, reload behaviour, events and status.
- [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors): trusted proxies, the resolved client, `ip_access` lists and CORS preflights.
- [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing): the four filters, protected headers, rewrite semantics and version routing by path or header.
- [Response cache](docs/OPERATIONS.md#response-cache): what is cached, what bypasses it, the header allow-list, limits, coalescing, invalidation and flush.
- [Reload and admin socket](docs/OPERATIONS.md#reload-and-admin-socket): triggers, the pipeline, restart-only changes, generations, state carried over, drain, shutdown and the admin API.
- [Managed mode](docs/OPERATIONS.md#managed-mode-c2): `serve --managed`, the bootstrap, node identity and rotation, readiness, ACK and NACK codes, fencing, reconnects and status; the disk cache, staleness limit, allowed roots and readiness endpoint.
- [Managed runbook](docs/runbooks/managed.md): installing a managed node, rollouts and rollback, control-plane outages, restarts without the control plane, certificates and troubleshooting.
- [Known limitations](docs/OPERATIONS.md#known-limitations): the full list.

## Limits

The main limits of v0.2.0; the full list with the reasons is in [Known limitations](docs/OPERATIONS.md#known-limitations).

- v0.2.0 was not checked with the 5-user usability test (NFR-01), a 24-hour soak (NFR-10), the 1,000 req/s performance baseline (NFR-02/03) or a latency profile of the Python plugins. A 10-minute soak per architecture runs in CI.
- Nobody has done the manual accessibility pass (NFR-11) of the consoles, and sign-in was tested against a fake identity provider, not a real one.
- Rate limits are per node, not a cluster quota: N gateway nodes allow up to N times the configured rate.
- `/metrics` has no authentication: keep `metrics_address` on loopback or behind a network boundary.
- The access log records `client_ip` and `peer_ip`, which are personal data, and paths as sent (without the query): set log retention and access accordingly.
- Route filters cannot set credentials, framing or forwarding headers, and nothing is routed again after a rewrite; upstream credential injection is not built yet.
- CORS is not authentication: an allowed preflight grants nothing, and the actual request still runs the route's JWT and rate limits. Preflights are not rate-limited.
- `timeouts.total_ms` is best effort on Pingora 0.9.1, and WebSocket works over HTTP/1.1 `Upgrade` only (no WebSocket over HTTP/2).
- Certificate rotation, listener changes, `admin.socket_path` and `telemetry.metrics_address` need a restart, and a reload does not follow a swapped symlink (such as a Kubernetes ConfigMap volume).
- A managed node restarted while the control plane is unreachable serves its disk cache after a 15 s wait, and only when the TLS files the cached document names are mounted (the cache holds no secret values, so a listener that uses `certificate_ref` waits for the control plane). A managed node applies a listener change only after a restart, and node certificates have no revocation list (keep them short-lived).

## Test

```sh
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo build --release --locked -p gatewayd
python3 -m venv .venv-e2e
.venv-e2e/bin/pip install -r tests/integration/requirements.txt
ZAAF_INTEROP_PYTHON=$PWD/.venv-e2e/bin/python cargo test --locked -p gateway-distribution --test interop -- --ignored
.venv-e2e/bin/python -m pytest tests/integration -q \
  --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
scripts/check-tls-backend.sh
cargo run --locked -p proto-gen && git diff --exit-code -- crates/gateway-distribution/src/proto
```

The managed-mode end-to-end files (`test_distribution.py`, `test_fencing.py`, `test_rollout.py`, `test_cp_outage.py`, `test_secret_bootstrap.py`, `test_secret_bundle.py`, `test_introspection.py`, `test_python_plugin_managed.py`, `test_api_key.py`, `test_credential_redaction.py`, `test_client_cert_managed.py`) need the control plane and PostgreSQL 17 (`initdb` from `PG_BIN` or `PATH`, or a server in `GATEWAY_CONTROL_TEST_DSN`). They run in the control-plane venv, as in `control-plane.yml` (details in [python/control-plane/README.md](python/control-plane/README.md#development-and-tests)):

```sh
python/control-plane/.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
PG_BIN="$(brew --prefix postgresql@17)/bin" GATEWAYD_BIN="$PWD/target/release/gatewayd" \
  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
    tests/integration/test_rollout.py tests/integration/test_cp_outage.py tests/integration/test_secret_bootstrap.py \
    tests/integration/test_secret_bundle.py tests/integration/test_introspection.py tests/integration/test_python_plugin_managed.py \
    tests/integration/test_api_key.py tests/integration/test_credential_redaction.py tests/integration/test_client_cert_managed.py
```

`tests/integration/test_cp_outage_30min.py` (a 30-minute control-plane outage, also run by the nightly workflow) is not part of that list and is skipped unless `ZAAF_RUN_30MIN=1` is set (the nightly workflow sets it), so a bare `pytest tests/integration` does not spend 35 minutes on it; run it alone with that variable, under `caffeinate -i` on a laptop.

`tests/performance/baseline.py` runs the NFR-02/03 profile: a constant request rate (default 1000 requests/s for 900 s over 100 routes) against one local echo upstream through `gatewayd serve`. It needs the release binary, the packages in `tests/integration/requirements.txt` and the load generator [`oha`](https://github.com/hatoo/oha) on `PATH` (or `--oha PATH`):

```sh
python3 tests/performance/baseline.py --output baseline.json [--rate 1000] [--duration 900] [--routes 100]
```

It samples `/metrics` every 10 s and writes one JSON file with the raw `oha` output, tool versions, the RSS and open-descriptor trend and the internal `pre_upstream` p99. It is not part of CI. Results are published as measured, pass or fail, and compared against NFR-02/03; nothing is hidden.

`tests/performance/plugin_profile.py` runs the latency profile of Python plugins (plugin spec section 16) in five scenarios: A a route without a plugin, B a no-op plugin with one input header, C a plugin that waits 5 ms, D load at twice the capacity of the plugin server, E the plugin server killed and restarted under load. It starts its own gateway, echo upstream (a separate process, or the one named with `--upstream`) and real plugin server (from the checkout, not through systemd) and needs what `baseline.py` needs:

```sh
python3 tests/performance/plugin_profile.py --output plugin-profile.json [--rate 1000] [--duration 300] [--warmup 60] [--concurrency 32] [--scenarios ABCDE] [--restart-delay 1.0] [--upstream HOST:PORT]
```

The plugin stage is judged on the exact `stage_ms.plugin` of the access log, because the buckets of `gatewayd_plugin_call_seconds` are too coarse for a 1.5 ms target (their bounds are reported beside it). Scenario E needs `--duration` of at least 41 s and judges the memory and descriptors of the gateway process; a gateway that does not recover is a `fail`. The verdicts (`pass`, `fail`, `not measured`) are printed and stored with the raw output, and the exit status is 1 when one is `fail`. It is not part of CI. Run it on the lab VM, once per architecture; recorded runs will be kept in `docs/evidence/python-plugin-c4d/` once they exist.

CI runs the same steps on Linux amd64 and arm64. Upstream h2c is verified there and on macOS arm64.

Web console: see [apps/web-console/README.md](apps/web-console/README.md) (`pnpm test`, `pnpm test:e2e`). Local console: see [python/local-console/README.md](python/local-console/README.md) (`pytest`, `pnpm test:e2e:local`; live traffic against a real gatewayd: `pnpm test:e2e:traffic`).

## Layout

| Path | Contents |
|---|---|
| `apps/gatewayd/` | CLI and process lifecycle |
| `apps/web-console/` | Browser console: example mode alone, local console when served by `zaaf-console` |
| `python/local-console/` | `zaaf-console`: local console backend (FastAPI, 127.0.0.1 only) |
| `python/control-plane/` | `gateway-control`: Admin API (FastAPI, PostgreSQL 17, OIDC) and the snapshot distributor (mTLS gRPC) |
| `python/distributor-core/` | `gateway-distributor` (`gateway_distributor`): the node stream server that `gateway-control` runs on, with no database; installed next to the control plane (see [python/control-plane/README.md](python/control-plane/README.md#install)) |
| `python/plugin-server/` | `gateway-plugin-server`: the optional Python plugin server (`gateway_plugin_server`) and the plugin SDK (`gateway_plugin_sdk`), run by `gateway-plugin.service` |
| `crates/gateway-config/` | Native config parser, compiler and route matcher (no I/O) |
| `crates/gateway-distribution/` | Managed mode client: bootstrap, node identity, OpenSSL connector for tonic, envelope and fencing checks, backoff (no Pingora) |
| `crates/gateway-lua/` | Lua plugin bundles, sandbox and bounded executor (no Pingora) |
| `crates/gateway-policy/` | JWT (RS256) validation, JWKS parsing and freshness, identity extraction, authorization rules, introspection response checks and cache, per-node token buckets (no Pingora, no I/O) |
| `crates/gateway-runtime/` | Snapshots, capability gate, Pingora request path, deadline |
| `crates/gateway-schema/` | Request schema subset: bounded JSON Schema checker and validator, not used by the gateway yet (no I/O, no Pingora) |
| `crates/gateway-telemetry/` | Metrics registry and `/metrics` endpoint, access-log line and redaction (no Pingora) |
| `tools/proto-gen/` | Regenerates the checked-in Rust code for `contracts/proto` (not shipped) |
| `tools/schema-oracle/` | Compares `gateway-schema` with a reference JSON Schema library; its own workspace and `Cargo.lock`, not part of the gateway build (not shipped) |
| `scripts/` | `check-tls-backend.sh` (one TLS backend for `gatewayd`), `check-schema-limits.sh` (manual mutation check of the `gateway-schema` limits and rules) |
| `tests/performance/` | NFR-02/03 baseline load script and the Python plugin latency profile (neither runs in CI) |
| `tests/integration/` | End-to-end tests against the release binary |
| `deploy/` | VM install scripts, systemd unit, container recipe, packaging and install tests |
| `docs/OPERATIONS.md` | Operator reference for `gatewayd serve`: startup, metrics, access log, deadlines, retries, upstream health, reload, managed mode, known limitations |
| `docs/runbooks/` | Operator runbooks: VM install, upgrade, rollback, release |
| `docs/` | PRD, technical design, ADRs, implementation plan, acceptance matrix, UI and brand specs |
| `contracts/` | Native config and managed bootstrap JSON Schemas, Lua plugin manifest schema, control/plugin proto |
| `examples/` | Standalone and Kubernetes example configurations |
| `plugins/lua/`, `plugins/python/` | Example Lua plugin bundles (`add-header`) and reference Python plugins (`add-header`, `tier`) |
| `assets/brand/` | Logo |
| `docs/assets/readme/` | README banner, architecture diagram (with `make_svgs.py`) and console screenshots |

Start with [docs/PRD.md](docs/PRD.md), then [docs/TECHNICAL_DESIGN.md](docs/TECHNICAL_DESIGN.md) and [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
