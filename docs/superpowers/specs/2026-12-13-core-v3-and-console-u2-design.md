# ZAAF Gracia — Core gateway V3 and local console U2

Date: 2026-12-13. Status: approved design, awaiting written-spec review.
Builds on: `docs/superpowers/specs/2026-12-12-core-v2-and-console-u1-design.md` (V2 core and U1 console, both merged to `main` at 7ca0587).
Scope: two parallel sub-projects, each with its own implementation plan.

- **A. Core gateway V3:** TLS (downstream and upstream) and streaming protocols (gRPC, WebSocket, SSE), from `docs/IMPLEMENTATION_PLAN.md` task V3.
- **B. Local console U2:** a Python FastAPI backend that connects the U1 console to `gatewayd check`/`explain`, with an admin login, from task U2 and `docs/ui/WEB_CONSOLE_DESIGN.md` §7–9.

V4–V8, U3/U4, M2+ and the remaining backlog are out of scope.

## 1. Decisions taken

| Decision | Choice |
|---|---|
| Order | V3 and U2 in parallel; the `..;` path-parameter backlog item is folded into V3. |
| Long-lived streams | New optional `timeouts.stream_idle_ms` (default 300000). Stream requests (see §3.3) use it as their upstream read timeout; every other request keeps `upstream_header_ms`. |
| U2 backend | Python + FastAPI, as ADR-009 and the U2 plan say (`python/local-console/`). |
| U2 → Rust validator | Run the `gatewayd` binary as a bounded subprocess (temp file, argv, no shell). No bindings, no CLI contract change. |
| Admin login | Single user `admin`, default password `admin123` (owner's request), stored as an argon2id hash, **must be changed at first login** before any other API works. |

## 2. Shared contract changes

- `contracts/config/native-v1alpha1.schema.json` gains `spec.timeouts.stream_idle_ms` (integer, 1000–86400000, optional). Sub-project A changes the schema, the Rust model/compile, and regenerates the one generated file `apps/web-console/src/contract/native-config.ts` so the console's drift check stays green on `main`. No console form exposes the field in this round (backlog).
- No other schema change. Error shape stays `{code, pointer, message}` with RFC 6901 pointers.
- Sub-project B does not touch the schema or the generated contract file, so the two branches never edit the same file except the root README (resolved at merge).

## 3. Sub-project A — core gateway V3

### 3.1 TLS downstream

- A listener with `protocol: HTTPS` loads `tls.certificate_file` (PEM chain) and `tls.private_key_file` at `serve` startup through Pingora's OpenSSL TLS settings. ALPN offers `h2` and `http/1.1` when `listener.http2` is true, otherwise only `http/1.1`.
- Missing or unreadable file → `TLS_UNAVAILABLE`, exit 3. Key that does not match the certificate, unparsable PEM, or a certificate already expired at startup → `TLS_INVALID`, exit 1. Pointers name the listener's `tls` fields. Messages never include key material or file contents.
- `check` keeps validating shape only (V1 behaviour); it does not read the files. The README says so.
- Rotation = restart in V3. Hot certificate reload is V6.
- TLS listeners are covered by the existing probe, readiness (TCP connect) and `LISTENER_UNAVAILABLE` behaviour.

### 3.2 TLS upstream

- Backend `tls.enabled: true` → the peer uses TLS with SNI = `tls.server_name`, hostname verification against `server_name`, and trust roots from `tls.ca_file` when set, otherwise the system roots.
- Verification cannot be disabled; there is no insecure option in the schema and none is added.
- Handshake or verification failure → 502 `upstream_tls` (distinct from `upstream_unavailable`), retries stay off. (A TLS failure is never retried. The only retry, added before v0.1.0, is for a bodiless `GET`, `HEAD` or `OPTIONS` whose reused pooled connection was closed before any byte of a response; see README "Upstream retries" and ADR-019.)
- ALPN to an upstream TLS backend follows `backend.protocol` (`HTTP1` → `http/1.1`, `HTTP2` → `h2`).

### 3.3 Streaming protocols

- **gRPC** (over h2 downstream, h2 or h2c upstream): unary, client-streaming, server-streaming and bidi. Status and trailers are forwarded unchanged; a non-OK `grpc-status` in trailers is not rewritten. `grpc-timeout` is forwarded; client cancellation (RST_STREAM) cancels the upstream stream.
- **WebSocket**: `Upgrade: websocket` over HTTP/1.1 is proxied both ways. An upgraded connection holds its in-flight permit for its lifetime (documented).
- **SSE**: `text/event-stream` responses are streamed chunk by chunk without buffering.
- **Stream idle timeout** (amended 2026-12-13 after the plan's source check): Pingora 0.9.1 fixes the upstream read timeout before the request head is sent (`pingora-proxy-0.9.1/src/proxy_h1.rs:43`, `proxy_h2.rs:271`) and one timeout covers the response head and every read, so it cannot switch once the response is a stream. Instead a *request* is a stream when it carries `Upgrade: websocket`, `content-type: application/grpc*` or `Accept: text/event-stream`; for such requests the upstream read timeout (response head and every read) and the HTTP/1 downstream read timeout are `timeouts.stream_idle_ms`. Every other request keeps `upstream_header_ms`, including a stream response to a request without those signals. The README records this.
- HTTP/1 response trailers remain unsupported (Pingora 0.9.1); documented, not claimed.

### 3.4 Capability gate and hygiene

- The gate stops refusing HTTPS listeners and upstream TLS. It still refuses policies and plugins (V4/V5).
- `..;` and other `;`-parameter forms of dot segments (a segment whose part before `;` is `.` or `..`, including `%2e` forms) get 400 `bad_request`, like plain dot segments.

### 3.5 Testing and CI for A

- Certificates are generated at test time by a small helper (test CA, server cert for `api.localhost`, wrong-host cert, expired cert); nothing secret is committed.
- E2E (pytest, real release binary):
  - TLS: HTTPS handshake on h1 and h2 (ALPN), wrong upstream hostname → 502 `upstream_tls`, custom `ca_file` accepted, untrusted CA rejected, expired/mismatched listener key → exit 1 before binding.
  - gRPC: all four call types, non-OK status in trailers, deadline, cancellation reaches upstream.
  - WebSocket: two-way echo, survives an idle gap longer than `upstream_header_ms`, closes after `stream_idle_ms`.
  - SSE: first event arrives before the upstream finishes; a gap longer than `upstream_header_ms` survives.
  - `..;` → 400.
- Unit tests for the new compile field and errors. CI `rust.yml` unchanged in shape; the E2E step runs the new tests on Linux amd64 and arm64.

## 4. Sub-project B — local console U2

### 4.1 Process

`zaaf-console --config FILE [--gatewayd PATH] [--state-dir DIR] [--port 8090]` in `python/local-console/` (Python ≥ 3.12, FastAPI, uvicorn, argon2-cffi; dependencies pinned with hashes). It serves the built console (`apps/web-console/dist`) and the API on one origin, bound to `127.0.0.1` only; any other `--host` is refused at startup (remote access needs TLS and is out of scope). SPA fallback never covers `/api/*`.

### 4.2 Admin login

- Users file `STATE_DIR/auth.json` (mode 0600) holds one user `admin` with an argon2id hash and a `must_change_password` flag. On first start it is created with password `admin123` and `must_change_password: true`.
- `POST /api/auth/login` (`{username, password}`) → session cookie `zaaf_session`: random 256-bit id, `HttpOnly`, `SameSite=Strict`, `Path=/`, server-side in-memory session store, 8 h absolute / 30 min idle expiry. `POST /api/auth/logout` ends it.
- While `must_change_password` is true, every API except `GET /api/auth/session`, `POST /api/auth/password` and logout returns 403 `password_change_required`. `POST /api/auth/password` (`{current_password, new_password}`) requires at least 12 characters and a value different from `admin123` and from the current password, then clears the flag and rotates the session.
- Brute force: 5 failed logins → 30 s lockout for that username (in memory); responses never reveal whether the username exists.
- `zaaf-console reset-password --state-dir DIR` resets to `admin123` with `must_change_password: true` (local recovery).
- Unauthenticated API requests get 401 Problem Details; the console shows a login page, a forced change-password page, and a logout control in the header.

### 4.3 Draft and API

- Draft file `STATE_DIR/draft.json` (0600, atomic temp-file + rename) with a monotonically increasing version used as the ETag. `--config` is the base and is never written (apply is U3).
- Endpoints (all require a session; mutating ones also `X-ZAAF-Console: 1`), Problem Details on error:

| Method / path | Result |
|---|---|
| `GET /api/console/context` | `{mode: "local", source: "file", runtime_connected: false, capabilities: {validate: true, explain: true, apply: false}, user: "admin"}` |
| `GET /api/console/draft` | draft + `ETag` |
| `PUT /api/console/draft` | requires `If-Match`; stale → 412, missing → 428; body ≤ 4 MiB |
| `POST /api/console/validate` | runs `gatewayd check --output json` on the current draft → `{version, valid, errors[]}` |
| `POST /api/console/explain` | `{host, method, path, headers[], listener?}` → `{version, ...gatewayd explain JSON}` |
| `GET /api/console/diff` | structured JSON-pointer diff of draft vs base |

### 4.4 Running gatewayd

Draft written to a private temp dir (0700) file (0600); `gatewayd` invoked with an argv list (no shell), 5 s timeout, 1 MiB stdout/stderr cap, process killed on timeout, temp files removed in `finally`. Exit 0/1 → validation result; exit 2 → 400 Problem (bad explain input); exit 3, timeout, crash or oversized output → 502/504 Problem with a safe message. Request fields for explain are passed only as separate argv items after validation of length and characters.

### 4.5 Local-server security

`Host` must be `127.0.0.1:<port>` or `localhost:<port>` and `Origin` (when present) must match — blocks DNS rebinding. Mutating requests need `X-ZAAF-Console: 1` plus the `SameSite=Strict` session. No token in browser storage, no endpoint that runs commands or reads arbitrary paths, no secrets in logs.

### 4.6 Console changes

- On start the app calls `GET /api/auth/session`, then `/api/console/context`. Local mode header: "Local console · source: file · gateway not running" plus the signed-in user and Logout. If the API is unreachable (e.g. `pnpm dev` alone), the app keeps U1 example mode unchanged.
- Validate and Explain become enabled in local mode; Apply stays disabled ("Requires runtime apply (U3)").
- Draft edits auto-save (debounced) with `If-Match`; on 412 a banner offers "Reload server draft" or "Keep my changes and overwrite"; input is never silently discarded.
- Validate results map Rust error pointers onto the same fields as the schema check, labelled "Rust compiler — static validation"; stale results (older version) are not shown.
- Explain panel: method, host, path, headers, optional listener; result shows matched route/listener/policies/backends and states that no traffic was sent.
- All new copy in `src/i18n/strings.ts`; accessibility patterns as U1 (focus, `aria-live`, WCAG 2.2 AA).

### 4.7 Testing and CI for B

- pytest (adapter, against the real `gatewayd` release binary): login/lockout/forced change/reset-password, session expiry, 401/403/412/428, Host/Origin rejection, missing `X-ZAAF-Console`, argv-injection-looking input, fake slow/crashing/oversized gatewayd, oversized draft, temp-file cleanup, file modes 0600.
- Vitest for the API client and new UI states; Playwright E2E against the real backend + real gatewayd: first login forces password change, validate shows a Rust error on the field, fixing it validates clean, explain shows the route, two-tab conflict shows the banner; axe on login and change-password pages.
- New `.github/workflows/local-console.yml` (hardened like the others: SHA-pinned actions, `persist-credentials: false`, `contents: read`, `timeout-minutes`) that builds `gatewayd`, builds the console, runs pytest and the E2E on Linux.

## 5. Out of scope and risks

- Out of scope: apply/reload (U3/V6), remote access and TLS for the console, multiple users/roles (C1), JWT/rate limit (V4), Lua (V5), metrics (V7).
- Settled: Pingora 0.9.1 does not allow changing the read timeout after the request is sent; §3.3 uses request-based stream detection.
- Risk: the default password is known publicly; mitigated by the forced change before any other API works, loopback-only binding, lockout, and hashing.

## 6. Definition of done

A: all §3.5 tests pass locally and on Linux amd64/arm64 CI; `serve` handles HTTPS listeners and TLS upstreams end to end.
B: all §4.7 tests pass locally and in CI; the console validates and explains through the real `gatewayd`; the default password cannot be used for anything except changing it.
Both: README status table updated to say exactly what is implemented.
