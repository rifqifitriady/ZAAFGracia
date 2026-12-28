# ZAAF Gracia — C4: optional external Python plugins over a Unix domain socket

Date: 2026-12-16. Status: design written without an interactive owner. Every open question has a recommended decision in §3; the ones marked **OWNER DECISION** are genuine owner choices (security posture, scope, operational trade-off) and are to be confirmed or overridden at the spec gate. No code was written.
Builds on: V5 (`2026-12-13-core-v4-and-v5-design.md`, merged: Lua executor, header-mutation validator), E1a (`2026-12-15-edge-policies-e1-design.md`, merged locally: request order, client IP, `ip_access`, CORS, protected-header list moved to `gateway-config`), C1 and C2 (merged), and C3 (`2026-12-15-managed-rollout-c3-design.md`, on the C3 branches, not on `main`; its node-side half, C3b, is the dependency of §12). Sources: `docs/IMPLEMENTATION_PLAN.md` §4 C4 (and V5, C3, §1 dependencies), `docs/PRD.md` FR-19, FR-08, NFR-05, NFR-08, NFR-12, `docs/ACCEPTANCE_MATRIX.md` FR-19, `docs/TECHNICAL_DESIGN.md` §12 and §17, `docs/adr/DECISIONS.md` ADR-003, `docs/OPERATIONS.md` (Metrics, Access log, Known limitations, Managed mode), `docs/PROJECT_STRUCTURE.md`, `contracts/proto/gateway/plugin/v1/plugin.proto`, `contracts/config/native-v1alpha1.schema.json`, and the code on `main` at 2b80e4f (`crates/gateway-runtime/src/{plugin_step,proxy,capability,snapshot,reload}.rs`, `crates/gateway-lua/src/{output,input,schema,bundle}.rs`, `crates/gateway-config/src/{model,structure,compile,protected,error}.rs`, `crates/gateway-telemetry/src/{observation,metrics}.rs`, `apps/gatewayd/src/{serve,check,explain}.rs`, `python/control-plane/src/gateway_control/distributor/capabilities.py`, `deploy/vm/gatewayd.service`).

## 1. Purpose and scope

Let an administrator add a small amount of Python logic to selected routes without putting Python in the data plane. The gateway calls a separate, local, long-running plugin server over a Unix domain socket (UDS) at one point of the request path (before the upstream is chosen), with a bounded deadline, bounded queue and bounded payload. If the plugin cannot answer, the request is refused (fail-closed) unless the binding is an explicitly optional enrichment, in which case the request continues without it (fail-open). The plugin server runs as another user, has no control-plane credential and no gateway secret, and is supervised by systemd, not by `gatewayd`.

**In scope (C4).**
- The `BEFORE_UPSTREAM` hook, request headers only (§4).
- Config: `plugin_servers[]` and a `kind: "python"` form of the existing `plugins[]` entry, bound by the existing `route.plugin_ids` (§6); static validation in `gatewayd check`, static display in `gatewayd explain`, runtime state in `/v1/status` (§7).
- The wire contract: additive changes to `plugin.proto` (§8).
- The Rust client in `crates/gateway-runtime/src/python_plugin.rs`: persistent UDS connection, in-flight cap, queue, deadline, payload caps, circuit breaker, reload carry-over, output validation (§9, §10).
- Error vocabulary, metrics, log fields (§11).
- The managed-mode interaction: capability `python_plugins`, distribution through C1 to C3, path confinement (§12).
- A Python plugin server and SDK (`python/plugin-server`), a reference plugin, systemd units and an install option (§5, §14).
- Tests, a separate p95/p99 latency profile, and the list of what can only be verified later (§15, §16).

**Not in C4, and where it goes.**

| Item | Owner |
|---|---|
| Request body, response headers/body, per-chunk hooks, `log` phase, any hook before authentication | A later capability behind its own spec (E12 for body transforms; TD §12 allows only BEFORE_UPSTREAM in M2) |
| Untrusted or multi-tenant plugins, plugin code distribution through the control plane, plugin marketplace | Out of scope for ADR-003; BC-14 discovery in E6 |
| CPU-heavy worker-process pool with kill-on-deadline | Follow-on C4e, not scheduled (D6) |
| Kubernetes sidecar packaging of the plugin server | K-series |
| Resolved client IP, JWT subject or claims passed to the plugin | Later; needs additive proto fields and an owner decision on identity exposure (§20) |
| Control-plane secret bundles for the plugin server's own credentials | E2; until then the plugin reads its own credentials from systemd credentials (§5.4) |
| Console UI for plugin servers and Python bindings | Later console task; the local console passes the documents through unchanged and the generated TypeScript types are regenerated (§21) |
| Plugin servers on another host, TCP or mTLS transport | Not planned; UDS only |

## 2. What exists today

- `crates/gateway-lua` runs trusted Lua bundles on a bounded executor; `gateway_lua::validate` accepts at most 32 mutations (`set`, `append`, `remove`), refuses protected headers (`gateway_config::is_protected_request_header`: 16 names plus every `x-forwarded-*`), CR/LF and non-visible-ASCII values, and caps names (128 bytes), values (4096 bytes) and the total (16 KiB).
- `crates/gateway-runtime/src/plugin_step.rs` builds a `PluginSet` at prepare (bundles loaded, configs checked against the manifest schema, executor started or shared with the previous generation, V6b), runs a route's plugins in `plugin_ids` order after JWT and rate limits, and answers 503 `plugin_overloaded` or 500 `plugin_failed`. `proxy.rs` records `PluginOutcome::{Applied, Failed{code}, Overloaded}` for the access log and `gatewayd_plugin_failures_total{route,code}`.
- Config model: `Spec.plugins: Vec<Plugin{id, bundle, config}>` (`deny_unknown_fields`), `plugin_root`, `lua_executor`, `Route.plugin_ids`. `compile.rs` requires `plugin_root` and `lua_executor` whenever `plugins` is non-empty.
- `contracts/proto/gateway/plugin/v1/plugin.proto` exists (`PluginService.Execute`, `BEFORE_UPSTREAM`, `SET`/`REMOVE` mutations, `ContinueAction`, `RejectAction`). No Rust, Python or test code uses it. `tools/proto-gen` compiles only `control.proto`.
- `gateway-distribution` already links `tonic` 0.14.9 and `prost` 0.14.6 without TLS features; `gateway-runtime` links neither. A precedent for a Rust test against a Python `grpc.aio` server exists (`crates/gateway-distribution/tests/interop.rs`, `ZAAF_INTEROP_PYTHON`).
- Not present: `crates/gateway-runtime/src/python_plugin.rs`, `python/plugin-server/` (only listed in PROJECT_STRUCTURE), `tests/integration/test_python_plugin.py`, any plugin systemd unit.
- `serve.rs` lists 16 capabilities (`lua_plugins` among them); `capabilities.py` requires `lua_plugins` for any non-empty `spec.plugins`.

## 3. Decisions

| # | Question | Options | Recommendation | Why |
|---|---|---|---|---|
| D1 | **OWNER DECISION.** Who starts, supervises and restarts the plugin server? | A: a separate systemd unit under another user, `gatewayd` only connects. B: `gatewayd` spawns and supervises a child. C: `gatewayd` supervises through a helper daemon. | **A** | A child inherits the gateway's file descriptors, environment, identity files and privileges unless carefully dropped, and puts a process supervisor, `exec` rights and a restart policy in the data plane, against ADR-001. With A the credential boundary is the OS user boundary and systemd gives restart, watchdog, resource limits and hardening for free. Cost: one more unit to install (optional, off by default). |
| D2 | **OWNER DECISION.** Config shape | A: new top-level `plugin_servers[]`, and `plugins[]` entries gain `kind: "lua" \| "python"`; routes keep one ordered `plugin_ids`. B: a separate `external_plugins[]` and `route.external_plugin_ids`. C: servers only, routes bind server plus plugin name inline. | **A** | Keeps one ordered chain (Lua and Python can interleave, order stays explicit), keeps every existing config valid (no `kind` means Lua), reuses ids, `DUPLICATE_REFERENCE` and explain. Shared resources (socket, in-flight, queue, circuit) belong to the server, per-binding choices (deadline, failure mode, owned headers) to the plugin entry. |
| D3 | **OWNER DECISION.** What may a Python plugin write and read? | A: same as Lua (any non-protected header; sees every non-credential header). B: each binding declares `owned_headers` (writes) and `input_headers` (reads); anything else is refused. | **B** | A fail-open plugin that sets `x-tier` leaves a client-supplied `x-tier` in place when it fails, so a client can spoof the enrichment by making the plugin fail. With B the gateway strips the binding's `owned_headers` from the upstream request whenever the plugin does not apply (fail-open, circuit open), and a plugin cannot touch headers it did not declare. Least privilege also limits what leaves the node (PII in headers the plugin does not need). Stricter than Lua on purpose; Lua is unchanged. |
| D4 | **OWNER DECISION.** Status per failure | A: all failures 500. B: 500 for a wrong answer, 503 for unavailable, overloaded and timeout. C: timeout 504. | **B** | 500 means the plugin answered wrongly (a bug, not retryable); 503 means capacity or availability and the request was never forwarded, so retry is safe. 504 stays reserved for upstream deadline so on-call can tell a slow backend from a slow plugin on status-class dashboards. Lua parity: `plugin_failed` 500, `plugin_overloaded` 503 are unchanged. |
| D5 | **OWNER DECISION.** May a Python plugin reject a request? | A: continue only. B: `RejectAction` always allowed. C: allowed only when the binding sets `allow_reject: true`, 4xx only, bounded body and headers. | **C** | The proto and TD §12 already name reject. A default-off flag keeps an enrichment plugin from denying traffic, and 4xx-only keeps plugin output out of the gateway's own 5xx vocabulary. A fail-open binding must have `allow_reject: false` (a plugin that may deny is not optional). |
| D6 | **OWNER DECISION.** CPU-heavy handlers | A: v1 ships async in-process handlers plus a loop watchdog; CPU-bound termination is documented only. B: v1 ships a pool of long-lived worker processes killed on deadline. | **A**, B as follow-on C4e | The plan's checkbox says "CPU-heavy process termination documented". TD §12 asks for worker processes. A meets the plan, keeps 64 in-flight cheap (I/O-bound enrichment is the realistic use) and gives a hard guarantee anyway: a handler that blocks the event loop stops the systemd watchdog ping and the whole server is killed and restarted, and the gateway's circuit opens meanwhile. The cost is that one stuck call takes the server down for all its routes. |
| D7 | **OWNER DECISION.** Must the plugin server be up when the gateway starts or reloads? | A: never (runtime concern only). B: always (handshake at every prepare). C: verify on change: a handshake is required at start and for a new or changed server binding or plugin entry, and is skipped when the server definition is unchanged from the active generation; a server whose bound entries are all fail-open only warns. | **C** | A lets a published config bind a plugin that does not exist: the canary node ACKs, the soak passes, every node then 503s (C3's ACK means "prepared and active"). B blocks every unrelated reload and rollback while the plugin server is down, in the middle of an incident. C catches the typo and the missing plugin at the moment of the change and never blocks an unrelated change. Handshake failures use the existing codes: `PLUGIN_UNAVAILABLE` (unreachable, exit 3) and `PLUGIN_INVALID` (plugin name missing, config refused, protocol mismatch, exit 1). Readiness is never changed by a later plugin outage (a per-node local fault must not make every node fail its load-balancer check at once). |
| D8 | **OWNER DECISION.** Contract change | A: use `plugin.proto` as it is. B: additive changes inside package v1: `MUTATION_OPERATION_APPEND = 3`, a `Describe` RPC, documented limits. | **B** | Lua has `append`; the proto does not, and TD says mutations are validated "like Lua". The gateway needs a way to verify the plugin server (D7) and to probe an open circuit without user traffic. Both changes are additive (new enum value, new RPC, no renumbering); no consumer exists yet, so no compatibility cost. |
| D9 | **OWNER DECISION.** Managed mode before C3b | A: allow it with node-side checks only. B: Python plugins in a managed snapshot require C3b's `files.allowed_roots` and the capability; C4 ships standalone first and the managed integration after C3b lands. | **B** | A snapshot chooses `socket_path`; without confinement a publisher can aim the node at any local socket (the admin socket, a container runtime socket) and send it request headers. C3 closes the same hole for `plugin_root` and certificate files with `allowed_roots`. The capability name and the control-plane change are cheap and ship in C4a; the confinement check ships in C4d once C3b exists. |
| D10 | Where does the client live? | A: `python_plugin.rs` in `gateway-runtime` (the plan's file), adding `tonic`/`prost` to that crate. B: a new crate. | **A** | Matches the plan and PROJECT_STRUCTURE; the dependency versions are already pinned in the workspace by `gateway-distribution`. Calls run on a dedicated client runtime thread (like `jwks-refresh`), so tonic tasks never run on Pingora's workers and a stuck plugin cannot starve them. |
| D11 | **OWNER DECISION** (deferrable). Offline check against live servers | A: none. B: `gatewayd check --probe-plugins`, opt-in, same handshake as D7, exit 3 or 1. | **B** | `check` stays static and network-free by default (FR-14, dry-run rules). The probe is a local, explicit, bounded action that lets an operator verify a change before restart. It is the same code as the prepare handshake. Can be cut from C4b without affecting anything else. |
| D12 | An open circuit is probed by | A: a real user request. B: a background `Describe` call. | **B** | A user request must never be the experiment; with fail-closed that user gets a 503 for nothing. |
| D13 | Peer verification of the socket | A: trust the path. B: check path shape and mode on every connect, and compare the peer's UID (`SO_PEERCRED`) with the socket file owner or the configured `peer_uid`. | **B** | Closes the permission-race and wrong-listener cases (§13) at the cost of a few syscalls per reconnect, off the request path. |
| D14 | Fail-open scope | A: every failure bypasses. B: every plugin failure (timeout, unavailable, overloaded, invalid output, input too large) bypasses; an explicit `Reject` is not a failure. | **B** | Matches "optional enrichment": nothing the plugin does or fails to do can block the request. Each bypassed request is counted and logged. |
| D15 | Fail-closed default and where fail-open is allowed | `failure_mode` default `closed`; `open` is allowed only when `allow_reject` is false and `owned_headers` is non-empty. | As stated | Plan: "fail-open only for optional enrichment". The compiler enforces the conditions, not documentation. |

## 4. Where the hook runs

### 4.1 Request order

E1 §7 is the base. C4 changes row 10 and relies on C3b's gate for row 1a.

| # | Step | Python plugin impact |
|---|---|---|
| 1 | Client IP | none |
| 1a | Managed staleness gate (C3b, `serve_gate`): 503 `config_stale` when closed | When closed, no later step runs, so no plugin call is made |
| 2 | Admission, header size, dot segments | none |
| 3 | Route match | none |
| 4–6 | CORS decision, `ip_access`, preflight answer | A preflight is answered by the gateway and never calls a plugin; a refused network never reaches one |
| 7 | Stream/deadline setup, declared body limit (413) | The route's total deadline starts here; a plugin call is capped by what is left (§9.3) |
| 8 | E1b request filters and rewrite computed | The plugin sees the effective path and the headers after the request header modifier, as Lua does (E1 §7) |
| 9 | JWT, then rate limits | A request refused here (401, 403, 429, 503) never calls a plugin, so unauthenticated or limited traffic cannot consume plugin capacity. A rate-limit token is spent before the plugin runs and is not refunded on a plugin failure (fail closed, as for Lua) |
| 10 | **Plugins, Lua and Python, in `plugin_ids` order** | Each call sees the same input built from the original request; mutations are collected and applied in order after the filters |
| 11–13 | Upstream pick, upstream request (mutations applied, owned headers stripped on bypass), response modifiers | none |

The gate in row 1a is not in E1's table or in the C3 text as a numbered row; C3 §10.6 says it closes "before route selection". This spec fixes it directly after client IP resolution and E1/C3b should show it as row 1a (conflict P9).

### 4.2 Phases

| Phase | In C4 | Notes |
|---|---|---|
| Request headers, before upstream (`PHASE_BEFORE_UPSTREAM`) | Yes | Method, effective path without query, route id, request id, allow-listed headers, the binding's config |
| Request body | No | Never sent; a body is not read for the plugin |
| Response headers / body | No | The plugin cannot see or change a response |
| WebSocket, SSE, gRPC requests | The head only | The hook runs once on the request head before the upgrade; frames and messages are never sent |
| Query string | No | Same as Lua |
| Credentials (`authorization`, `proxy-authorization`, `cookie`) | Never | Refused in `input_headers` at compile time |
| Resolved client IP, JWT identity | No | See §20 |

## 5. Process model

### 5.1 Who does what

- `gatewayd` never starts, signals or restarts the plugin server. It connects, reconnects with backoff, verifies, calls and trips its own circuit.
- systemd starts the plugin server (unit `gateway-plugin.service`, `Type=notify`), restarts it on failure and kills it when its watchdog stops (§5.3).
- The gateway unit orders itself after the plugin unit when Python plugins are installed (`After=`, `Wants=`, never `Requires=`; a plugin server failure must not stop `gatewayd`).

### 5.2 Socket path and permissions

- The plugin server owns the socket. Default `socket_path` `/run/gateway-plugin/<server-id>.sock`; the directory comes from `RuntimeDirectory=gateway-plugin` with `RuntimeDirectoryMode=0750`, owner and group `gateway-plugin`.
- Access is by group: `gatewayd.service` gets a drop-in `SupplementaryGroups=gateway-plugin` (a managed node: `gatewayd-managed.service`, with `install.sh --managed`, C4d). The plugin user is not in group `gateway`, so it cannot read `/etc/gateway` (0750 root:gateway) or the identity key, the admin socket (0660 group gateway) or `/var/lib/gateway`.
- The server sets `umask 0117` before `bind`, so the socket is created 0660 and never exists with wider rights; it then verifies mode, owner and type with `lstat` and exits if they differ. It removes a stale socket only after a failed connect to it.
- `gatewayd` checks on every connect attempt (off the request path), failing with `plugin_unavailable`, `reason: "socket_unsafe"` in the event: the path is a socket (`S_ISSOCK`), not a symlink (`lstat`); `mode & 0o007 == 0`; the parent directory is not group- or world-writable and is not a symlink; after connect, the peer UID from `SO_PEERCRED` equals `peer_uid` when configured, else the socket file's owner. A peer UID 0 logs a `warn` (`plugin_server_root_peer`) but is allowed (containers).
- `socket_path` is absolute, at most 100 bytes (UDS limit) and has no NUL; `check` verifies the shape only, never touches the filesystem.

### 5.3 Supervision and the crash loop

- `Restart=on-failure`, `RestartSec=1`, `StartLimitIntervalSec=60`, `StartLimitBurst=10`: a crash loop stops after 10 starts in a minute and the unit stays `failed`, visible to monitoring (`gatewayd_plugin_server_up == 0` and systemd state). The gateway does not hide it: its circuit is open and fail-closed routes answer 503 immediately, no queueing, no timeout.
- `WatchdogSec=10`: the server pings `sd_notify` `WATCHDOG=1` from its event loop every 3 s. A handler that blocks the loop (CPU loop, blocking I/O) stops the ping and systemd kills and restarts the server. This is the hard guarantee behind D6.
- A normal stop (`SIGTERM`) drains in-flight calls for at most 2 s, then exits. A reload of the gateway does not restart the plugin server.

### 5.4 Unit hardening (`deploy/vm/gateway-plugin.service`, new)

`User=gateway-plugin`, `Group=gateway-plugin`, `NoNewPrivileges=yes`, `CapabilityBoundingSet=` (empty), `AmbientCapabilities=` (empty), `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, `ProtectProc=invisible`, `ProcSubset=pid`, `RestrictSUIDSGID=yes`, `LockPersonality=yes`, `RestrictNamespaces=yes`, `SystemCallFilter=@system-service` with `~@privileged @resources`, `InaccessiblePaths=-/etc/gateway -/var/lib/gateway -/run/gateway` (the `-` keeps a missing path from failing the start; `/run/gateway` exists only once the node has run, so it is hidden only when it exists at the start of this unit, and the admin socket is protected by its mode and group as well), `RestrictAddressFamilies=AF_UNIX` and `IPAddressDeny=any` by default (an enrichment plugin that needs the network gets a documented drop-in adding `AF_INET AF_INET6` and `IPAddressAllow=`), `MemoryMax=512M`, `TasksMax=64`, `CPUQuota=200%`, `LimitNOFILE=4096`, `RuntimeDirectory=gateway-plugin`, `RuntimeDirectoryMode=0750`, `RuntimeDirectoryPreserve=yes` (a managed node lists the directory in `files.allowed_roots`, and `gatewayd check --managed` refuses a root that does not exist), `ConfigurationDirectory=gateway-plugin` with `ConfigurationDirectoryMode=0750` (`/etc/gateway-plugin` is `root:gateway-plugin` and `server.json` is 0640, so it is readable by the plugin user and by the members of the group `gateway-plugin`, which include `gatewayd` and `gatewayd-managed` through their drop-ins; keep secrets out of it), `WatchdogSec=10`. Credentials the plugin needs (for example a Redis password) come from systemd `LoadCredential=` on this unit, never from the gateway config or the control plane. `MemoryDenyWriteExecute=yes` is attempted and kept only if the pinned `grpcio` works under it (§21).

`deploy/vm/install.sh` gains an opt-in `--with-python-plugins` that creates the user and group, installs the unit, the group drop-in for `gatewayd.service` (with `--managed`, the same drop-in for `gatewayd-managed.service` instead, C4d) and the server virtualenv; it is off by default and `uninstall.sh` removes only what it installed. The current `gatewayd.service` is unchanged (`RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6` already allows UDS).

## 6. Config schema

Contract change in `native-v1alpha1` (same `apiVersion`, fields added; an older `gatewayd` rejects the new fields through `deny_unknown_fields`, which is the safe direction, and the managed distributor shows such a node as incompatible, §12).

### 6.1 `spec.plugin_servers[]` (new, optional, default empty)

| Field | Type | Default | Bounds |
|---|---|---|---|
| `id` | identifier `^[a-z][a-z0-9-]{0,62}$` | required | unique (`DUPLICATE_ID`) |
| `socket_path` | string | required | absolute, 1–100 bytes, no NUL; two servers with one path: `ADDRESS_CONFLICT` |
| `max_in_flight` | integer | 64 | 1–1024 |
| `queue_capacity` | integer | 128 | 0–4096 |
| `queue_timeout_ms` | integer | 5 | 1–1000 |
| `max_request_bytes` | integer | 32768 | 1024–1048576 |
| `max_response_bytes` | integer | 16384 | 256–1048576 |
| `connect_timeout_ms` | integer | 200 | 10–5000 |
| `circuit.failure_threshold` | integer | 5 | 1–1000 consecutive counted failures |
| `circuit.open_ms` | integer | 10000 | 100–600000 |
| `peer_uid` | integer | absent | 0–4294967294; absent means the socket file's owner |

The defaults are TD §12's (64 in flight, queue 128, 32 KiB, 10 s circuit); the 5 ms queue timeout is the Lua executor's; the failure threshold of 5 is new (TD says "configured threshold" without a value).

### 6.2 `spec.plugins[]` entry, Python form

```json
{
  "id": "tier-enrich",
  "kind": "python",
  "server": "enrich",
  "plugin": "tier",
  "config": { "default_tier": "free" },
  "input_headers": ["x-api-key-id"],
  "owned_headers": ["x-tier"],
  "deadline_ms": 20,
  "failure_mode": "open",
  "allow_reject": false
}
```

| Field | Type | Default | Rule |
|---|---|---|---|
| `kind` | `"lua"` or `"python"` | `"lua"` when absent | A Lua entry is unchanged: `id`, `bundle`, `config` (a `kind` of `lua` is accepted). |
| `server` | id | required for Python | Must name a `plugin_servers` entry (`UNKNOWN_REFERENCE`). |
| `plugin` | identifier | required for Python | The plugin name inside the server (its bundle id). |
| `config` | object | required | At most 8 KiB serialized (it is sent on every call); no secret may be placed here (§13). |
| `input_headers` | array of `headerName` | `[]` | 0–32 lowercase names; `authorization`, `proxy-authorization`, `cookie` refused (`INVALID_VALUE`). Only these headers are sent. |
| `owned_headers` | array of `headerName` | required | 1–32 lowercase names; none may be protected (`is_protected_request_header`). The only headers the plugin may set, append or remove. |
| `deadline_ms` | integer | 20 | 1–1000. |
| `failure_mode` | `"closed"` or `"open"` | `"closed"` | `open` requires `allow_reject: false` and a non-empty `owned_headers` (`INVALID_VALUE`). |
| `allow_reject` | boolean | false | Whether a `RejectAction` is accepted. |

The JSON Schema `plugin` definition becomes a `oneOf` (Lua form, Python form), each with `additionalProperties: false`; `bundle` is forbidden on a Python entry and the Python fields on a Lua entry. In `model.rs` the entry is a tagged enum with `deny_unknown_fields`.

### 6.3 Cross-checks in `compile.rs`

- Route binding: `plugin_ids` still resolves against `plugins[]`; `DUPLICATE_REFERENCE` for repeats.
- `plugin_root` and `lua_executor` are required only when a **Lua** entry is bound by a route (today: whenever `plugins` is non-empty). A config with only Lua entries behaves exactly as today; the relaxed requirement matters only for configs that bind Python entries alone.
- Two Python entries bound to one route may not share an `owned_headers` name (new code `CONFLICTING_PLUGINS`, pointer into the second entry).
- A server named by no entry: warning `NOT_ENFORCED` ("plugin server is not used"), like unbound plugins.
- Startup warning `PLUGIN_SERVER_CAPACITY` when `max_in_flight + queue_capacity` of a server exceeds `limits.max_in_flight` (requests waiting for a plugin hold a global in-flight slot; same advice as Lua in OPERATIONS).
- Startup warning `PLUGIN_PAYLOAD_RISK` when `max_request_bytes` is below the worst case of the binding (32 input headers at 4096-byte values plus 8 KiB config); that request fails with `plugin_failed` at runtime (§9.4).

## 7. `gatewayd check`, `explain` and `/v1/status`

- **`check`** stays static and network-free. It validates everything in §6, prints `plugin_servers` and `python_plugins` counts next to the existing `plugins` count (JSON fields added, `plugins` unchanged), and uses the existing `{code, pointer, message}` problems. It never opens a socket. `check --probe-plugins` (D11) additionally runs the §9.6 handshake against every bound server with a 5 s total budget: exit 3 `PLUGIN_UNAVAILABLE`, exit 1 `PLUGIN_INVALID`, nothing else is called and no route logic is run. The JSON output then has `validation_scope: "static+plugin_servers"` (`"static"` without the flag), `plugin_servers_probed` (the number of servers probed), and `plugin_servers_unverified` (a count) with `plugin_servers_unverified_ids` (config ids, sorted; present only when the count is above 0). As `serve` would, a server that only fail-open entries bind and that fails the probe does not fail the check: the command exits 0 and reports it as unverified. When several servers fail, the first fatal problem in the document order of `plugin_servers` decides the exit code (3 for `PLUGIN_UNAVAILABLE`, 1 for `PLUGIN_INVALID`).
- **`explain`** stays static: the JSON gains a `plugins` array beside the unchanged `plugin_ids`: `{id, kind, server, plugin, failure_mode, deadline_ms, allow_reject}` for Python entries and `{id, kind: "lua", bundle}` for Lua ones; text output adds one line per Python plugin and keeps "static routing only: policies and plugins were not evaluated". It never calls a plugin.
- **`/v1/status`** gains `python_plugins`: one object per server `{id, state: "connected"|"connecting"|"unsafe"|"incompatible", circuit: "closed"|"half_open"|"open", in_flight, queue_depth, last_error_code, connected_at_ms}`; `null` fields when unknown; `[]` without servers. `capabilities` includes `python_plugins` (§12). Nothing in it contains a message from the plugin.

## 8. Wire contract (`plugin.proto`, additive within v1)

Unchanged: `Execute`, `Phase`, `Header`, `ExecuteRequest` fields 1–10, `HeaderMutation`, `ContinueAction`, `RejectAction`, `ExecuteResponse`. Additions:

- `MutationOperation.MUTATION_OPERATION_APPEND = 3` (add values after existing ones, as Lua's `append`).
- `rpc Describe(DescribeRequest) returns (DescribeResponse)`: the server answers `protocol_version` (`gateway.plugin/v1`), `server_version`, and for each loaded plugin `name`, `version`, `sdk_version`, `config_schema_json` (bytes, the JSON Schema subset of `gateway-lua/src/schema.rs`) and `hooks`. It carries no request data and is the only call made outside a user request.
- Comments (no wire effect) that become contract: `ExecuteRequest.sdk_version` is `gateway.python/v1`; `allowed_headers` holds only the binding's `input_headers`, names lowercase, repeated headers keep every value in order, values that are not visible ASCII are omitted; `path` is the effective path without query, at most 4096 bytes; `plugin_config_json` is the binding's `config`; `remaining_timeout_ms` is the RPC deadline less 1 ms; `RejectAction.http_status` 400–499, `body` at most 4096 bytes, `headers` at most 8, names in {`content-type` (value one of `text/plain; charset=utf-8`, `application/json`, `application/problem+json`), `retry-after`, `www-authenticate`}.
- Errors travel as gRPC status, never as a message body. The gateway never logs or forwards a gRPC status message from the plugin.

Generation: `tools/proto-gen` compiles `plugin.proto` too and writes `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` (client only, same flags as for control); `python/plugin-server/scripts/gen_proto.sh` mirrors the control plane's script; both generated trees are committed and CI fails on drift, as for control.

## 9. The Rust client (`python_plugin.rs`)

### 9.1 Structure

- One `PythonPluginClient` per distinct server definition, holding the persistent connection (one HTTP/2 connection over the UDS; HTTP/2 multiplexes the 64 calls), the in-flight limit, the wait queue, the circuit and the connection state task. It runs on a dedicated client runtime (a thread named `plugin-client`, two worker threads) created at the first prepare that needs it. The request path only `spawn`s the call on that runtime and awaits the join handle; when the call's own timer (`deadline_ms`) fires, the spawned task is aborted, which sends `RST_STREAM(CANCEL)` and so cancels the handler in the plugin. A client disconnect does not cancel a running call; the call is bounded by `deadline_ms` (at most 1000 ms) and the server's in-flight and queue limits.
- `PluginSet` stays Lua-only and holds the Lua executor as now; a separate `PythonSet` holds a map `server id -> Arc<PythonPluginClient>` and the resolved Python entries; `plugin_step::run` dispatches per entry in `plugin_ids` order across both.
- **Reload carry-over (V6b pattern).** A client is reused by the next generation when the server's fingerprint (socket path and every §6.1 field) is unchanged: connection, in-flight permits, queue and circuit state survive a reload. A change of only a binding's `config`, deadline, failure mode or header lists reuses the client. A changed server gets a new client; the old one is dropped with the last generation holding it, on the janitor thread, and its connection closes.

### 9.2 Limits

- **In flight.** A semaphore of `max_in_flight` permits. A call that finds no permit joins the wait queue if fewer than `queue_capacity` calls wait, else fails at once `plugin_overloaded`. A queued call waits at most `queue_timeout_ms`, then fails `plugin_overloaded`. The wait queue is FIFO. The server also enforces its own `max_in_flight` (gRPC `maximum_concurrent_rpcs`) and answers `RESOURCE_EXHAUSTED`, which maps to `plugin_overloaded`.
- **Global slot.** A request waiting for a plugin keeps its `limits.max_in_flight` slot (§6.3 warning).
- **Message sizes.** The request is built before queueing; an `Execute` response is bounded by `max_response_bytes` through the client's decoding limit; a `Describe` answer is read under a fixed limit of 1 MiB (`MAX_DESCRIBE_BYTES` in the client), because the handshake does not depend on a plugin's limits and C4b shipped with that limit, and the server refuses to start with a `Describe` answer above it (ADR-020, item 1; amended 2026-12-24); the server enforces `max_request_bytes` on receive.

### 9.3 Deadline

The call budget is queue wait (at most `queue_timeout_ms`) plus the RPC deadline `deadline_ms`, further capped by what the route's total deadline has left. The queue wait is bounded by `queue_timeout_ms` and by the route time left, whichever is shorter; the RPC budget is `deadline_ms` capped by the route time left after the wait. A call whose route has less than 2 ms left, before or after the wait, fails at once as `plugin_timeout` without sending anything, and the circuit does not count it (the server was never asked). The client wraps the RPC (not the queue wait, which has its own bound) in a local timer of exactly the call's RPC budget, so a server that ignores the header cannot hold the request; the RPC carries `grpc-timeout` of that budget plus 5 ms, so the local timer fires first and the cancel to the server is deterministic. When the timer fires the call is aborted (cancel to the server) and the outcome is `plugin_timeout`. The client answer is therefore sent within `queue_timeout_ms + deadline_ms` of reaching row 10 (plus scheduling time).

### 9.4 Input and output

- Input is built from the same `PluginInput` source as Lua (effective path, headers after the E1b modifier), reduced to `input_headers`. A request whose serialized `ExecuteRequest` exceeds `max_request_bytes`, or whose path exceeds 4096 bytes, is not sent: outcome `plugin_failed` with `plugin_error: "input_too_large"`.
- Output is validated before anything is applied, all or nothing: `gateway_lua::validate` (the V5 validator, unchanged) on the mutations, then the binding's `owned_headers` (every mutation name must be in the list). Any violation, an unknown or missing action, an unknown operation, a `Reject` on a binding without `allow_reject`, or an out-of-range reject status or header is `plugin_failed` with a fixed `plugin_error` (`protected_header`, `not_owned`, `invalid_mutation`, `invalid_reject`, `empty_response`), never including a header name or value.

### 9.5 Circuit breaker (per server)

Counted failures are `plugin_timeout`, `plugin_unavailable` and the gRPC statuses UNKNOWN, INTERNAL and UNIMPLEMENTED (the table in §11.1 is the full list; any other status is reported but not counted). `plugin_overloaded`, invalid output and input-too-large are not counted (they say nothing about server health). After `failure_threshold` consecutive counted failures the circuit opens for `open_ms`: every call fails at once without I/O (`plugin_unavailable`, or bypass for fail-open) and no request reaches the socket. When `open_ms` has passed the circuit is half-open; a background `Describe` (D12) with a 1 s deadline decides: success closes it, failure re-opens it for another `open_ms`. Only a successful call resets the consecutive count; an uncounted failure (for example `RESOURCE_EXHAUSTED`, invalid output) neither counts nor resets it, and a call refused before it was sent (circuit open, queue full, route time spent) touches nothing. State changes log `plugin_circuit_open` and `plugin_circuit_closed` once each. A reload that keeps the client keeps the state.

### 9.6 Handshake (prepare, D7)

On start, and on a reload or managed apply that introduces a server or a Python entry not present in the active generation, `prepare` (on its `reload-prepare` thread, within its 30 s deadline, with a 1 s deadline per server) connects, applies the §5.2 checks, calls `Describe`, and checks: `protocol_version` equals `gateway.plugin/v1`; every bound entry's `plugin` is listed and its `sdk_version` is `gateway.python/v1`; every entry's `config` passes the plugin's `config_schema_json` (the subset validator of `gateway-lua`). Unreachable or unsafe socket: `PLUGIN_UNAVAILABLE` at `/spec/plugin_servers/<i>/socket_path` (exit 3 at start; a rejected reload otherwise). Missing plugin, protocol mismatch or refused config: `PLUGIN_INVALID` at `/spec/plugins/<i>/plugin` or `/spec/plugins/<i>/config/...`. A server with only fail-open entries logs the same problems as `warn` and does not stop the start. An unchanged server definition with unchanged entries skips the handshake; an existing entry whose plugin, config, server or failure mode changed is checked again (a fail-open entry that only warned is checked again when it becomes fail-closed).

## 10. What a plugin may and must not do

**May.** Set, append or remove request headers named in the binding's `owned_headers` (at most 32 mutations, the V5 byte and value limits). Reject with a 4xx status when `allow_reject` is true. Read the method, effective path, route id, request id, and the headers in `input_headers`.

**Must not (enforced by the gateway, not by the plugin).**
- Touch a protected header (`host`, framing, hop-by-hop, credentials, `forwarded`, `x-forwarded-*`, `x-real-ip`, `x-request-id`) or any header outside `owned_headers`.
- Change the method, path, query, route, backend, upstream, listener, TLS or timeouts. The hook runs after routing and the security policies, so it cannot alter an auth or rate-limit decision that was already made.
- See credentials, the query string, the body or secrets.
- Reject with 1xx, 2xx, 3xx or 5xx, set cookies, or emit headers other than the three reject headers.
- Slow other routes: a saturated server answers `plugin_overloaded` quickly, and a route without a Python binding is unaffected (test, §15).

**Outcome on the upstream request.** Applied: owned headers set by the plugin win; any owned header the plugin did not write is **removed** from the upstream request as sent by the client, so a client can never pass an owned header through (applies in every outcome in which the plugin did not apply, §3 D3). Mutations apply in `plugin_ids` order after the E1b filter operations, before `x-request-id`.

## 11. Error vocabulary, metrics and logs

### 11.1 Client-visible errors

Body is the gateway's usual `{"code": ..., "request_id": ...}`.

| Code | Status | When | Counted by the circuit |
|---|---|---|---|
| `plugin_failed` (existing) | 500 | Invalid or oversize output, protected or not-owned header, invalid reject, empty response, input too large, plugin application error (gRPC `UNKNOWN`, `INTERNAL`, `INVALID_ARGUMENT`, `UNIMPLEMENTED`, `PERMISSION_DENIED`) | `UNKNOWN`, `INTERNAL`, `UNIMPLEMENTED` only |
| `plugin_overloaded` (existing) | 503 | In-flight full and queue full, queue timeout, server `RESOURCE_EXHAUSTED` | no |
| `plugin_timeout` (new) | 503 | The RPC deadline or the local timer elapsed; or the route's own deadline ran out before the RPC was sent (§9.3) | yes, except when the route ran out |
| `plugin_unavailable` (new) | 503 | No connection, socket unsafe, circuit open, `UNAVAILABLE`, server shutting down | yes |
| `plugin_rejected` (new, log and metric only) | the plugin's 4xx | A valid `RejectAction` | no |

Fail-open bindings turn every row except `plugin_rejected` into a bypass (the request continues, owned headers are stripped). Startup and prepare codes are the existing `PLUGIN_UNAVAILABLE` (exit 3) and `PLUGIN_INVALID` (exit 1); new problem codes: `CONFLICTING_PLUGINS`, `PLUGIN_SERVER_CAPACITY` and `PLUGIN_PAYLOAD_RISK` (warnings). The managed NACK for a plugin socket outside the allowed roots is the existing `PATH_NOT_ALLOWED` (§12); the interim code `PLUGIN_MANAGED_UNSUPPORTED` of C4b is gone.

### 11.2 Metrics (names follow `gatewayd_plugin_*`; labels are config ids or closed enums; each family counts toward the 1024-series cap)

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `gatewayd_plugin_failures_total` (existing, doc reworded "Lua and Python plugin failures") | counter | `route`, `code` | `code` gains `plugin_timeout`, `plugin_unavailable` |
| `gatewayd_plugin_bypassed_total` | counter | `route`, `code` | Requests that continued after at least one fail-open binding went without its plugin, once per request, under the code of the first such binding. A request that a later binding rejects or fails is counted under that outcome only |
| `gatewayd_plugin_rejections_total` | counter | `route` | Valid plugin rejects |
| `gatewayd_plugin_call_seconds` | histogram | `plugin` | Python only: from reaching the in-flight gate (queue wait included) to the validated answer, for a call that was admitted and made an RPC; a refusal made without one (open circuit, spent route, no connection, full or timed-out queue) is not observed; buckets 0.5 ms to 1 s |
| `gatewayd_plugin_server_up` | gauge | `server` | 1 connected and handshaken, else 0 |
| `gatewayd_plugin_server_in_flight`, `gatewayd_plugin_server_queue_depth` | gauge | `server` | Read from the active generation's client at scrape time |
| `gatewayd_plugin_circuit_state` | gauge | `server` | 0 closed, 1 half-open, 2 open |
| `gatewayd_plugin_circuit_opens_total`, `gatewayd_plugin_server_reconnects_total` | counter | `server` | State changes |

`gatewayd_plugin_queue_depth` (existing) stays Lua-only and its help text says so.

### 11.3 Access log (schema stays 1, additive)

`plugin` gains the values `rejected` and `bypassed` beside `applied`, `failed`, `overloaded` (a documented, additive extension; a consumer must ignore values it does not know, as for `retried`). New optional fields: `plugin_id` and `plugin_error`, present only when a Python plugin decided the outcome (`plugin_error` is absent for `rejected`, which is not an error; closed set of `plugin_error`: `timeout`, `unavailable`, `overloaded`, `input_too_large`, `protected_header`, `not_owned`, `invalid_mutation`, `invalid_reject`, `empty_response`, `grpc_internal`, `grpc_unknown`, `grpc_unimplemented`, `grpc_other`), and `stage_ms.plugin` (the whole row-10 time), present whenever the route binds a Python plugin. `error` carries the §11.1 code (`plugin_rejected` for a reject). Never a header value, plugin message, config or body.

### 11.4 Event lines (through the access-log queue)

`plugin_server_connected` (`server`), `plugin_server_disconnected` (`server`, `reason` closed enum: `eof`, `reset`, `timeout`, `socket_unsafe`, `shutdown`; `retry_in_ms`), `plugin_server_incompatible` (`server`, `code`), `plugin_server_unverified` (`warn`; `server`, `code` which is `PLUGIN_UNAVAILABLE` or `PLUGIN_INVALID`, and `pointer`, a configuration location of at most 128 bytes after `/config` that can name a property of the plugin's own config schema: logged by `prepare` for a handshake problem that only fail-open entries have, instead of refusing the configuration), `plugin_server_root_peer` (`warn`), `plugin_circuit_open`, `plugin_circuit_closed`, and `plugin_client_fault` (`error` level, `server`) when a call task panics or is cancelled, which is a client bug and is not reported to the circuit; written once per client, not once per call. One line per state change, never per request. Reconnect backoff 100 ms doubling to 5 s with jitter, reset by a handshake that stays up for 10 s.

## 12. Managed mode

- **Capability `python_plugins`.** Added to `CAPABILITIES` in `serve.rs` (today 19 names, `python_plugins` the last). `capabilities.py` requires `python_plugins` when any `spec.plugins[]` entry has `kind: "python"` or `spec.plugin_servers` is a list (even an empty one, which an older node rejects at parse time), and requires `lua_plugins` only for entries without `kind` or with `kind: "lua"` (today it requires `lua_plugins` for any plugin entry, which would wrongly mark a Python-only document as needing Lua). A node without the name is shown incompatible and is sent nothing, as for `cors`.
- **Distribution.** The server definitions and bindings are ordinary snapshot content: C1 stores and validates them (validation runs the same `gatewayd` code, so the new schema and compile rules apply with no Python-side copy), C2 delivers them, C3 canaries and rolls them back like any content. **Plugin code and plugin server config are never distributed**; they are installed by the node operator. A snapshot can only name a server and a plugin that already exist on the node.
- **Canary and ACK.** Because of D7, a canary node whose plugin server is missing or lacks the named plugin NACKs `PLUGIN_UNAVAILABLE` or `PLUGIN_INVALID` (permanent NACK, so C3 halts the rollout) instead of ACKing and failing traffic later. The handshake runs only for a server or a Python entry that the active generation does not have (§9.6: an unchanged server definition with unchanged entries skips it), so a later snapshot that, for example, changes only a deadline is ACKed even when the plugin server is down at that moment; a canary ACK proves the server was reachable when the entry was introduced, not that it is reachable now.
- **Path confinement (D9).** Every `plugin_servers[].socket_path` of a snapshot must lie inside the bootstrap's `files.allowed_roots`, else NACK `PATH_NOT_ALLOWED`. The default root is the bootstrap file's directory, which does not contain `/run/gateway-plugin`; the operator adds that directory explicitly. C4b kept a managed node refusing any snapshot that contains `plugin_servers` (`PLUGIN_MANAGED_UNSUPPORTED`, D9 B) so that no node served a socket path nobody confined; C4d removed that refusal when it added the check. The node's own admin socket is refused even inside a root, because the bootstrap owns it and a publisher must not be able to aim the node's plugin client at its own admin API.
- **Staleness gate order.** Row 1a (§4.1): a stale node answers 503 `config_stale` before any plugin work. The plugin server needs no control-plane connection, so a control-plane outage does not affect it; a plugin server outage does not affect the control-plane stream or readiness. PRD NFR-05 asks that plugin outage be judged by its own freshness: the plugin has its own state (circuit, `python_plugins` status), and no plugin result is cached.
- **Offline restart (C3b cache).** A node that restarts with the control plane down loads its cached snapshot, then runs the D7 handshake like any start. With the plugin server down the cached apply fails with `PLUGIN_UNAVAILABLE` (the event `cache_apply_failed` with that error code); the node stays up without a listener and keeps waiting for the control plane, and a SIGHUP applies the cache once the plugin server is back, as for any cached apply that fails (for example a missing TLS key). It does not exit 3 and systemd does not retry it (amended 2026-12-24: the C4d implementation follows the existing cache path, and a retry loop would hide a missing server behind restarts). Nothing retries on its own, so the runbook asks for an alert on readiness `no_snapshot` that lasts longer than five minutes and names `systemctl reload gatewayd-managed` as the recovery. Unit ordering (`After=`) matters; a cache whose bindings are all fail-open starts with a warning.
- **Status.** `/v1/status` and the node inventory show server ids and states only, not socket paths.

## 13. Security model and threat table

Assets: the gateway's credentials and keys; control-plane identity; request headers (may hold PII); traffic availability; the host. The plugin server is trusted administrator code (ADR-003), but its process is treated as one that can crash, hang or be compromised.

| # | Threat | Control | Residual |
|---|---|---|---|
| T1 | Plugin tries to read gateway secrets, the node identity key or the control-plane credential | Separate user, not in group `gateway`; `InaccessiblePaths` for `/etc/gateway`, `/var/lib/gateway`, `/run/gateway`; no `gatewayd` configuration or key is ever sent to it; the CP identity never leaves `gatewayd` | A plugin running as the same user (personal install without the unit) has the gateway's rights; documented as unsupported for production |
| T2 | Slow or hung plugin holds requests | `deadline_ms`, local timer, queue timeout, in-flight cap, circuit; fail-fast when open; routes without a binding unaffected | A stuck call occupies one in-flight slot until its deadline |
| T3 | Plugin blocks its own event loop (CPU loop) | systemd watchdog kills and restarts the server; circuit opens in the meantime | All routes on that server fail for the restart time; use one server per criticality class |
| T4 | Crash loop | `StartLimit*`; fast-failing circuit; `plugin_server_up` metric; reconnect backoff 100 ms to 5 s | After 10 starts a minute the unit stays failed until an operator acts |
| T5 | Payload bomb from the client (huge allowed header) | `input_headers` allow-list, 4096-byte path cap, `max_request_bytes`, `max_header_bytes`; oversize fails that request only | A client can make its own request fail on a fail-closed route; sized by `PLUGIN_PAYLOAD_RISK` warning |
| T6 | Payload bomb from the plugin (huge or malformed response) | Client decoding limit `max_response_bytes`; V5 validator limits; fixed error text; all or nothing | none |
| T7 | Plugin writes headers it should not (privilege or identity spoofing, header injection) | Protected list, CR/LF and visible-ASCII rules, `owned_headers` allow-list; refusal makes the whole output invalid | none |
| T8 | Client spoofs an enrichment header by making a fail-open plugin fail | Owned headers are removed from the client's request whenever the plugin does not apply | The backend must still treat the header as gateway-owned (documented) |
| T9 | Fail-open misused to skip a security decision | Fail-open requires `allow_reject: false` and owned headers; hook runs after JWT, rate limits and `ip_access` so it cannot be the only control; docs say never to use it for authorization | A backend that authorizes only on a plugin-set header while the binding is fail-open is misconfigured (documented) |
| T10 | UDS permission race or squatting (another local user binds the path first, swaps a symlink, widens the mode) | Socket created under a 0750 directory with `umask 0117`; on every connect `lstat` (socket, no symlink, no world bits, parent not group/world-writable) and `SO_PEERCRED` UID equals owner or `peer_uid` | A root-level attacker is out of scope |
| T11 | A managed publisher points the node at an arbitrary socket | D9: `allowed_roots` confinement; no managed Python plugins before C3b | The operator chooses the allowed roots. The list is shared by every path kind (sockets, `plugin_root`, TLS and CA files), and the socket root `/run/gateway-plugin` is owned by the plugin user, so a compromised plugin server together with a hostile publisher could place a file there and have the node use it as a `plugin_root`, certificate or CA file; the root holds sockets only and nothing else is named under it |
| T12 | Plugin config carries a secret that then lands in drafts, audit and logs | The gateway config schema has no secret field; `config` is documented as non-secret and capped at 8 KiB; plugin credentials come from systemd credentials; the access log never prints config | An author can still paste a secret into `config`; same residual as Lua |
| T13 | Information leakage in errors and logs | Fixed error codes; no gRPC message, header value or config in logs, metrics or responses; canary test (NFR-08) extended to the plugin paths | none |
| T14 | Plugin makes the gateway's global in-flight cap a denial of service for other routes | `PLUGIN_SERVER_CAPACITY` warning; short queue timeout; operator guidance to keep `limits.max_in_flight` well above server capacity | Noisy neighbour among routes sharing one server: use separate servers |
| T15 | Replay or reordering of RPC responses | One request per HTTP/2 stream; the response is matched by stream | none |
| T16 | Exfiltration to a malicious listener behind the socket path | D13 checks; only allow-listed headers ever leave | A legitimate but malicious plugin server can read what it is given |

## 14. The Python plugin server and SDK

Package `python/plugin-server` (`gateway-plugin-server`, `requires-python >=3.12` like the control plane; the TD baseline names 3.13), dependencies pinned exactly as the control plane pins them (`grpcio==1.85.4`, `protobuf==7.36.2`), `codegen` extra with `grpcio-tools`. No database, HTTP client or control-plane code.

- `gateway_plugin_server/{main,server,limits,loader}.py` (PROJECT_STRUCTURE) plus `proto/` (generated) and `watchdog.py`. `main` reads a JSON config (`/etc/gateway-plugin/server.json`: `socket_path`, `plugin_dir`, `max_in_flight`, `max_request_bytes`, `max_response_bytes`), sets `umask 0117`, binds, sends `READY=1`, starts the watchdog task.
- `limits` enforces the server side: `maximum_concurrent_rpcs`, receive and send message limits, the per-call deadline from `remaining_timeout_ms` (also the gRPC deadline), and a loop-lag monitor that stops the watchdog ping when the loop is stalled for more than 5 s.
- `loader` loads each `<plugin_dir>/<name>/manifest.json` and `plugin.py` at start (trusted code; no sandbox; symlinks and paths outside `plugin_dir` refused, as for Lua bundles), validates the manifest against a new `contracts/config/python-plugin-v1.schema.json` modelled on `lua-plugin-v1.schema.json` (`id`, `version`, `sdk_version: "gateway.python/v1"`, `hooks: ["before_upstream"]`, `capabilities: ["request.headers.write"]`, `config_schema` limited to the same JSON Schema subset), and answers `Describe` from it.
- SDK, import `gateway_plugin_sdk` (same distribution): `Request` (frozen: `method`, `path`, `route_id`, `request_id`, `headers` as a case-insensitive multi-map, `config`), `Continue(mutations)`, `Reject(status, body, headers)`, `Mutation.set/append/remove`, and the decorator `@before_upstream` on an `async def`. Handlers are `async`; a synchronous handler is refused at load (D6). Cancellation is `asyncio.CancelledError`; the SDK documents that a handler must not swallow it and must not block the loop.
- Reference plugin `plugins/python/add-header/{manifest.json,plugin.py}` mirroring `plugins/lua/add-header`, and `examples/standalone/gateway-python.json` (one server, one fail-closed binding, one fail-open enrichment binding).

## 15. Testing

Follows the plan's four checkboxes and the repo's conventions (unit tests beside code, Rust integration against a Python fake, `tests/integration/test_python_plugin.py` end to end).

**Rust unit (`gateway-config`, `gateway-runtime`).** Schema and compile: every §6 bound and error (`UNKNOWN_REFERENCE`, `CONFLICTING_PLUGINS`, `ADDRESS_CONFLICT`, fail-open conditions, protected and credential header refusals, oneOf separation, `plugin_root` required only for Lua, existing Lua fixtures unchanged). `python_plugin.rs`: semaphore and queue (full, timeout, FIFO), deadline mapping from gRPC codes, circuit with an injected clock (threshold, open, half-open via `Describe`, reset, reload carry-over), output validation matrix (protected, not owned, too many, CR/LF, reject outside range, reject without `allow_reject`, empty), owned-header stripping on every non-applied outcome, input-too-large, status mapping table of §11.1, access-log and metric fields, no value in any error string.

**Rust integration with a fake plugin (`crates/gateway-runtime/tests/python_plugin.rs`, ignored by default, run with `ZAAF_INTEROP_PYTHON` as in `interop.rs`).** A scripted Python `grpc.aio` fake over a temporary UDS: ok, slow (deadline), hang, crash mid-call, garbage bytes, oversize response, `RESOURCE_EXHAUSTED`, cancel observation (the fake records `CANCELLED` when the client drops), socket unsafe (mode 0666, symlink, wrong owner), reconnect after restart.

**Python plugin server (`python/plugin-server/tests`).** Loader (manifest, symlinks, sync handler refused), limits (concurrency, message size, deadline), cancellation reaches the handler, watchdog stops on a blocked loop, `Describe` content, reference plugin.

**End to end (`tests/integration/test_python_plugin.py`, real `gatewayd` and the real plugin server, plus the fake from `tests/integration/plugin_servers.py` for faults).**
1. Deadline: a slow plugin gives 503 `plugin_timeout` within `deadline_ms + queue_timeout_ms + margin`; fail-open continues.
2. Queue saturation: concurrency above `max_in_flight + queue_capacity` gives `plugin_overloaded` promptly; a route without a binding keeps its latency (assert p99 within a stated factor of its idle value).
3. Malformed output, protected header, not-owned header, invalid reject: 500 `plugin_failed`, upstream not called, access log fields, no value leaked (canary).
4. Plugin crash and restart: calls fail `plugin_unavailable`, circuit opens, the request path stays fast while open, closes after the server returns; kill during a call.
5. Cancelled work: a call that passes its deadline is cancelled on the server (fake observes `CANCELLED`); a client disconnect does not cancel a running call, which is bounded by `deadline_ms` (at most 1000 ms) and the server's in-flight and queue limits.
6. Fail-closed by default; fail-open only for the optional binding; owned header spoof test (client sends `x-tier: admin`, plugin down, upstream must not see it).
7. Reject: allowed only with `allow_reject`, status and header bounds.
8. Reload: unchanged server keeps connection and circuit; changed binding config applies; a binding to a missing plugin is rejected `PLUGIN_INVALID` and the active generation keeps serving; plugin server down at reload with an unchanged server succeeds (D7).
9. `check` and `explain` output (static, no socket opened: assert with a server path that does not exist); `check --probe-plugins` exit codes.
10. Permissions: socket mode, symlink and wrong-owner refusal (Linux).
11. Credential boundary: the plugin server process environment and readable paths contain no gateway key, identity file or admin socket access (a canary file `0640 root:gateway` is unreadable by the plugin user, Linux/root runners only). Known gap: the C4b end-to-end suite does not exercise this item; it runs only where a Linux root CI runner exists.

**Managed (C4d).** With the C2 fake control plane: `python_plugins` required and a node lacking it shown incompatible; Python-only document does not require `lua_plugins`; canary NACK on missing plugin halts the rollout; `PATH_NOT_ALLOWED` for a socket outside `allowed_roots`; control-plane outage does not change plugin behaviour; staleness gate closed means no plugin call (fake records zero calls).

**Verifiable only later.** Everything needing Linux (`SO_PEERCRED` semantics, systemd hardening, watchdog kill, `InaccessiblePaths`, `StartLimit`) runs on a Linux runner or lab VM, and the Linux workflow covers it once it has run (local macOS runs cover logic only; peer credentials work on macOS but the unit tests do not). amd64/arm64 numbers for the profile, the 24-hour mixed soak with plugin failure (H1, plan checkbox at line 288), managed tests after C3b, Kubernetes sidecar packaging, and a real hostile-plugin review before any claim for untrusted plugins.

## 16. End-to-end latency profile

Separate from NFR-02/03, as the note after the PRD NFR table requires (JWT, Lua and Python profiles are reported separately and do not inherit untested targets) and NFR-12. A new `tests/performance/plugin_profile.py` modelled on `baseline.py` (not part of CI; writes one JSON file with the raw load-tool output, versions, RSS/fd trend, the gateway's `gatewayd_plugin_call_seconds` histogram and `stage_ms.plugin`; results are recorded as measured, pass or fail).

Conditions: 4 vCPU/4 GiB lab VM (amd64 and arm64 separately), release build, gateway and plugin server on the same host, upstream echo on another, 1000 req/s for 5 minutes after a 1-minute warm-up, 32 concurrent, 1 KiB responses, keep-alive, one plugin server process.

| Scenario | Proposed target (not yet measured) |
|---|---|
| A. Route with no plugin (control) | Reported; NFR-02 conditions |
| B. No-op Python plugin, 1 input header | Plugin stage p95 at most 1.5 ms, p99 at most 4 ms (`gatewayd_plugin_call_seconds`); end-to-end p99 at most 6 ms above scenario A, reported as a separate experiment, not subtracted |
| C. Plugin doing 5 ms of simulated async work | Stage p99 at most 10 ms; error rate below 0.1 % |
| D. 2x capacity (offered load above `max_in_flight`) | Overload answers `plugin_overloaded` within `queue_timeout_ms + 5 ms`; scenario-A routes in the same run keep p99 within 20 % of their idle value |
| E. Server killed and restarted during load | Requests fail within the deadline then fast; recovery within `open_ms + restart time`; no growth of RSS, fds or queue after recovery |

The targets are proposals to catch regressions and are confirmed or revised by the first measured run; TD §18's "internal stage p99 includes plugin" is reported as the stage figure of scenario B (conflict P10). Hardware and versions are recorded like `baseline.py` does.

## 17. Conflicts between documents and code

| # | Conflict | Resolution |
|---|---|---|
| P1 | The plan and PROJECT_STRUCTURE name `crates/gateway-runtime/src/python_plugin.rs`, `python/plugin-server/...` (including a README) and `tests/integration/test_python_plugin.py`; none exists. `docs/ACCEPTANCE_MATRIX.md` also cites `tools/check_blueprint.py`, which is not in the repo. | They are C4's deliverables (§14, §15). The missing blueprint checker is not a C4 dependency; noted, not fixed here. |
| P2 | TD §12 sends CPU-heavy work to a terminable worker process; the plan only asks that termination be documented. | D6: async handlers plus watchdog now; worker pool as C4e. |
| P3 | `plugin.proto` has `SET` and `REMOVE`; Lua also has `append`, and TD says mutations are validated "like Lua". | D8: add `APPEND = 3`. |
| P4 | TD §12 says "continue/reject"; the proto's `RejectAction` has no bounds; Lua has no reject; OPERATIONS says a failing plugin is 500. | §3 D5 and §8: bounded, opt-in 4xx reject. |
| P5 | The proto says `allowed_headers` without saying which; Lua shows every non-credential header; TD says "header allowlist". | §6.2 `input_headers` per binding. |
| P6 | TD §12's default payload of 32 KiB equals the example `limits.max_header_bytes` of 32 KiB, so a full header set plus config cannot fit. | `input_headers` allow-list, 8 KiB config cap, `PLUGIN_PAYLOAD_RISK` warning (§6.3, §9.4). |
| P7 | `compile.rs` requires `plugin_root` and `lua_executor` for any `plugins`; the schema's `plugin` requires `bundle`; `capabilities.py` requires `lua_plugins` for any plugin entry. | §6 and §12 make all three kind-aware. |
| P8 | The C3 spec counts the capability list as 13 growing to 14; `serve.rs` has 16 after E1a. | C3 plus C4 make it 18 (17 with `managed_staleness`); the C3 text is stale and the code is the authority. |
| P9 | E1's request-order table has no managed-gate row; C3 §10.6 says the gate closes "before route selection". | §4.1 fixes it as row 1a, right after client IP resolution. |
| P10 | TD §18 defines the internal-stage p99 as including the plugin; the PRD note after the NFR table says Python is reported separately. | §16 reports the plugin stage as its own figure and keeps NFR-02 for plugin-free routes. |
| P11 | OPERATIONS and the access-log table describe `plugin` as three values and `gatewayd_plugin_failures_total` as Lua-only. | §11 extends both additively; OPERATIONS wording changes with C4b. |
| P12 | TD §12 says "circuit open 10 detik setelah threshold terkonfigurasi" but no threshold exists. | Default 5 consecutive counted failures (§6.1). |
| P13 | TD §12 says fail-open for "enrichment explicitly optional" but not how a client-supplied header is kept from surviving a bypass. | D3, D15: owned headers stripped, compiler-enforced conditions. |
| P14 | The control-plane `pyproject.toml` says Python `>=3.12`; TD §2 baseline says CPython 3.13. | The plugin server follows the control plane's pyproject (`>=3.12`), CI pins the interpreter. |
| P15 | OPERATIONS states plugins "see the forwarding headers as the client sent them" and the resolved client IP is not available to plugins (E1 §13). | Same for Python; no client-IP field in the proto (§20). |
| P16 | The C3 spec lives only on the C3 branches, not on `main`. | Referenced like the U3-managed spec does; C4d starts after C3b merges. |

## 18. Decomposition

Four plans and pull requests, in this order; each ends green on its own.

| Part | Delivers | Independently testable by | Depends on |
|---|---|---|---|
| **C4a: contract, config and static tooling** | `plugin.proto` additions and `proto-gen` for it (Rust and Python generated trees, drift check); `native-v1alpha1` schema (`plugin_servers`, Python `plugin` form), `model.rs`, `structure.rs`, `compile.rs` (kind-aware requirements, `CONFLICTING_PLUGINS`, warnings), `check` and `explain` output, `unavailable_capabilities` returning `CAPABILITY_UNAVAILABLE` for a bound Python entry (so a config that binds a plugin this build cannot run is refused, never served unprotected; `python_plugins` is added to `CAPABILITIES` only in C4b, when it is enforced), the `capabilities.py` change (a node without the name is shown incompatible), regenerated web-console types, example and schema tests. | `cargo test -p gateway-config`, schema and fixture tests, control-plane `capabilities` tests, web-console type check | main |
| **C4b: Rust runtime client** | `python_plugin.rs` (connection, limits, deadline, circuit, handshake, carry-over), `plugin_step` dispatch, output validation with owned headers, outcomes, metrics, access-log fields, events, `/v1/status`, `check --probe-plugins`, OPERATIONS and README text; capability enforced. | Unit tests; Rust integration against the Python fake (`ZAAF_INTEROP_PYTHON`); `tests/integration/test_python_plugin.py` faults 1-9 | C4a |
| **C4c: plugin server, SDK, packaging** | `python/plugin-server` (server, limits, loader, watchdog, SDK), `python-plugin-v1.schema.json`, reference plugin, `gateway-plugin.service`, `install.sh --with-python-plugins`, `docs/runbooks/python-plugins.md` (install, upgrade, crash-loop response, drop-in for network access, security notes). | Python tests, end-to-end with the real server (faults 10-11 on Linux) | C4a, C4b for the end-to-end |
| **C4d: managed integration, profile and hardening** | `PATH_NOT_ALLOWED` for `socket_path` (after C3b), the managed tests of §15, `plugin_profile.py` and its first recorded run, chaos scenario E, updates to ACCEPTANCE_MATRIX (FR-19) and the plan. | Managed fakes; the profile on the lab VM | C4b, C4c, C3b |
| C4e (not scheduled) | Worker-process pool with kill-on-deadline for CPU-bound handlers (D6 B) | n/a | C4c |

After C4a nothing changes for users; after C4b the gateway can call a server; after C4c an operator can install it; after C4d it is safe to publish through the control plane.

## 19. Risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | One stuck handler takes the whole server down (watchdog restart) and all its routes fail for that time | One server per criticality class; circuit makes failure fast; C4e removes it for CPU-bound code |
| R2 | A fail-closed plugin is a new single point of failure for its routes | Documented; `plugin_server_up` metric and alert guidance; fail-open only where the enrichment is optional |
| R3 | The 20 ms default deadline is tight for plugins that do I/O | Per-binding `deadline_ms` up to 1000; the profile reports the real cost; a warning above 100 ms in the runbook |
| R4 | tonic over UDS and its timeout semantics differ from what is assumed | §21 verification before coding. The spike showed tonic enforces `grpc-timeout` itself; the local timer is kept so the cancel to the server is deterministic |
| R5 | Header sets large enough to exceed `max_request_bytes` make fail-closed requests fail | `PLUGIN_PAYLOAD_RISK`, `input_too_large` code, operator sizing in the runbook |
| R6 | D7 makes `gatewayd` fail to start when its plugin server is down | `After=` ordering, systemd restart, fail-open-only servers only warn; documented |
| R7 | Noisy neighbour among routes sharing a server | Separate servers; per-server metrics |
| R8 | An operator misuses a plugin-set header as authorization | T8/T9 documentation; the compiler forbids reject on fail-open bindings; hook runs after authentication |
| R9 | Python dependency drift or CVEs (`grpcio`, `protobuf`) in a second runtime | Exact pins, lockfile, the same CI audit as the control plane; plugin server is optional |
| R10 | Linux-only security properties are unverified until the Linux workflow has run | §15 "only later"; run on a lab VM before release; no production claim from macOS runs |
| R11 | The access-log `plugin` value set grows | Documented additive change; consumers must ignore unknown values (as already required) |

## 20. Out of scope

Everything in the second table of §1, plus: retrying a failed plugin call (a plugin is never called twice for one request), caching plugin results, plugin-to-plugin calls, hot-loading plugin code through the gateway, per-consumer plugin rules, a plugin-specific rate limit, and passing the resolved client IP or JWT identity. The last is the most likely follow-up (it needs additive fields `client_ip` and `identity` in `ExecuteRequest` and an owner decision on exposing identity to a plugin); the proto reserves no field for it now to avoid committing to a shape.

## 21. Verify before coding

- tonic 0.14.9 with only `channel` and `codegen` features can connect over a UDS (a `tower` connector returning `TokioIo<UnixStream>`) and enforces `grpc-timeout` itself (verified by the spike: `Cancelled "Timeout expired"` with a `TimeoutExpired` source). The local timer (budget, with the header carrying budget plus 5 ms) is kept as the deterministic cancel, not as a requirement.
- Dropping the spawned call's join handle (abort guard) sends `RST_STREAM(CANCEL)` and a `grpc.aio` handler sees `CancelledError`.
- A dedicated tokio runtime thread for the client coexists with Pingora's runtime, with the janitor drop and with the existing `jwks-refresh` thread; shutdown joins it within the drain budget.
- `protox` and `tonic-prost-build` produce client-only code for `plugin.proto` with the flags used for `control.proto`; `grpc_tools.protoc` produces importable Python modules with the same path mapping.
- `grpcio==1.85.4` accepts `unix:/path` binding under `umask 0117` and exposes the peer credentials needed for logging; `grpc.aio` `maximum_concurrent_rpcs` and message limits behave as assumed; `sd_notify` is implemented without a new dependency.
- `MemoryDenyWriteExecute=yes` works with the pinned `grpcio`; if not, it is dropped from the unit and the runbook says why.
- `SO_PEERCRED`/`peer_cred` works on both Linux targets and macOS in tokio's `UnixStream`.
- `gateway_lua::validate` is usable unchanged for Python mutations (its `RawMutation` takes `op`, `name`, optional string `values`); the `bytes` values of the proto convert strictly (non-UTF-8 means invalid output).
- The `gateway-config` schema `oneOf` for `plugin` is accepted by the console's Ajv setup (`strict: true`) and by `gen-types.mjs`; the generated `native-config.ts` has no drift.
- The C1 validator runs the new schema and compile rules through the same `gatewayd` helper (no Python copy of the schema to update).
- The C3 `files.allowed_roots` field and the `serve_gate` insertion point exist in the code that C4d builds on, and the capability list count at that time.
- The existing access-log consumers in the repo (console traffic view, tests) tolerate the new `plugin` values and fields.

## 22. Definition of done

C4 is done when C4a to C4d are each done and:
- the four plan checkboxes (deadline, saturation, malformed output, protected header, crash, cancelled work; UDS, persistent connection, limits, no control-plane credential; fail-open only for optional enrichment, default fail-closed, CPU-heavy termination documented; E2E with a recorded p95/p99 profile) have passing tests, with no skip for a missing dependency;
- the credential-boundary and permission tests pass on Linux, and the profile is recorded for amd64 and arm64, pass or fail, with hardware and versions;
- no plugin message, header value, config or body appears in any log, metric, status or response (canary test);
- a gateway without Python bindings behaves exactly as before and serves traffic while a plugin server is saturated, down or crash-looping;
- the documentation changes below are made and a whole-branch review is clean.

**Documentation changes made with C4 (in the plans, not by this spec):** `docs/OPERATIONS.md` (Python plugins section, metrics and access-log rows, known limitations, managed capability and `PATH_NOT_ALLOWED` for sockets), `README.md` status table, `docs/TECHNICAL_DESIGN.md` §12 (defaults, owned headers, async plus watchdog, D6) and §17 (new codes), `docs/IMPLEMENTATION_PLAN.md` C4 (file names, decomposition, checkbox evidence), `docs/PROJECT_STRUCTURE.md` (new files, `python/plugin-server` layout, `plugins/python`), `docs/ACCEPTANCE_MATRIX.md` FR-19 evidence, `docs/adr/DECISIONS.md` (a new ADR for the process model, D1, D3, D6), the E1 spec's request-order table (rows 1a and 10), `docs/DOCUMENTATION_CHANGELOG.md`, and a runbook `docs/runbooks/python-plugins.md`.

## 23. Amendments

Changes to this spec after it was merged. Each one records what the implementation did and why.

- **2026-12-24, C4d.**
  - Section 9.2: a `Describe` answer is read under a fixed 1 MiB limit, not under `max_response_bytes` (ADR-020 item 1).
  - Section 12: the offline restart with the plugin server down waits and applies on SIGHUP; it does not exit 3 (ADR-021 item 4). The interim code `PLUGIN_MANAGED_UNSUPPORTED` is removed (ADR-021 item 1). The node's admin socket cannot be a plugin socket (ADR-021 item 2).
  - Section 16: the plugin stage is judged on the exact `stage_ms.plugin` of the access log, because the buckets of `gatewayd_plugin_call_seconds` (0.5 ms to 1 s, in steps) cannot resolve a 1.5 ms target; the bucket bounds are reported beside it. The plugin server of the profile runs as a subprocess of the script, the echo upstream runs in a process of its own on the same host (or elsewhere, with `--upstream`; the result records which), and the responses are those of the echo upstream (a few hundred bytes, as in `baseline.py`), not exactly 1 KiB. The answers to refused requests in scenario D are timed by the gateway (`duration_ms` in the access log), not by a client. The thresholds of scenario E that section 16 leaves open (a 2 s recovery margin, the gateway's own RSS within 110 % and at most 8 more descriptors after recovery, a gateway that never recovers is a failure) are the profile script's own (ADR-021 item 7).
  - Section 5.2: the group drop-in also exists for `gatewayd-managed.service`.
  - Section 11.1: the managed NACK for a plugin socket is `PATH_NOT_ALLOWED`; `PLUGIN_MANAGED_UNSUPPORTED` is gone (ADR-021 item 1).
  - Section 5.4: `gateway-plugin.service` has `RuntimeDirectoryPreserve=yes` so that `/run/gateway-plugin`, an allowed root of a managed node, still exists when the plugin unit has stopped; it exists once the plugin unit has started since boot or the installer has created it, and the runbook (section 8) lists the cases where it is still missing (ADR-021 item 5). The configuration directory is `ConfigurationDirectoryMode=0750`, readable by the members of the group `gateway-plugin` and not by the plugin user only. The `InaccessiblePaths` entries carry a `-` prefix. `install.sh --managed --with-python-plugins` installs the group drop-in for `gatewayd-managed.service`.
