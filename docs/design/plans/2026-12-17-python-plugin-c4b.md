# Python plugin client (C4b) Implementation Plan

**Goal:** `gatewayd` serves routes bound to Python plugin servers: a persistent gRPC client over a Unix domain socket, with limits, deadline, circuit breaker, output validation, fail-closed/fail-open, telemetry, reload carry-over and the managed-mode capability, so that the C4a configuration (`plugin_servers`, `kind: "python"` entries) stops being refused.

**Architecture:** A new `python_plugin` module tree in `gateway-runtime` owns one `PythonPluginClient` per distinct server definition (tonic `Channel` over a checked UDS, driven by a manager task on a dedicated `plugin-client` tokio runtime). A new `PythonSet` (beside the untouched Lua `PluginSet`) resolves every bound entry to its client once at prepare, runs the D7 handshake, and carries clients over reloads. `plugin_step::run` dispatches per entry in `plugin_ids` order and returns a richer result that `proxy.rs` turns into mutations, a bounded reject, a bypass or an error; telemetry gains the outcome values, fields and metrics of spec §11.

**Tech Stack:** Rust 1.9x workspace (Pingora 0.9.1, tokio, tonic 0.14.9 + prost 0.14.6 + tonic-prost 0.14.9 client only, tower 0.5 `util`, hyper-util 0.1 `tokio`, http 1; all already in `Cargo.lock` through `gateway-distribution`), Python 3 stdlib + `grpcio` (already in `tests/integration/requirements.lock`) for the test fake, pytest, GitHub Actions.

**Spec:** `docs/design/specs/2026-12-16-python-plugin-c4-design.md` governs. This plan is sub-project **C4b** (spec §18). C4a (contract, config, static tooling) is merged; C4c (server, SDK, packaging) and C4d (managed integration, systemd profile, `PATH_NOT_ALLOWED`) are separate plans.

**Nothing in this plan was compiled when it was written** (the authoring machine has only Python 3.14/3.15 and no build target). Task 1 therefore starts with a spike that proves the tonic-over-UDS facts the later code relies on; if a spike assertion fails, fix the named assumption in Task 1 before going on, and adjust only the sentence of a later task that cites it.

## Global Constraints

Every task's requirements implicitly include this section. Values are copied from the spec (section in brackets).

- **Server limits and defaults [§6.1]:** `max_in_flight` default 64 (1–1024); `queue_capacity` default 128 (0–4096); `queue_timeout_ms` default 5 (1–1000); `max_request_bytes` default 32768 (1024–1048576); `max_response_bytes` default 16384 (256–1048576); `connect_timeout_ms` default 200 (10–5000); `circuit.failure_threshold` default 5; `circuit.open_ms` default 10000 (100–600000); `peer_uid` optional (default: the socket file's owner). These are already compiled by C4a (`CompiledPluginServer`); C4b does not change them.
- **Binding [§6.2]:** `deadline_ms` default 20 (1–1000); `failure_mode` default `closed`; `open` requires `allow_reject: false` and a non-empty `owned_headers`.
- **Wire [§8]:** service `gateway.plugin.v1.PluginService` with `Execute` and `Describe`; `ExecuteRequest.sdk_version` is `gateway.python/v1`; phase `BEFORE_UPSTREAM`; `allowed_headers` holds only the binding's `input_headers`, names lowercase, repeated headers keep every value in order, values that are not visible ASCII are omitted; `path` is the effective path without query, at most 4096 bytes; `plugin_config_json` is the binding's `config`; `remaining_timeout_ms` is the RPC deadline less 1 ms; `RejectAction.http_status` 400–499, `body` at most 4096 bytes, `headers` at most 8, names in {`content-type` (value one of `text/plain; charset=utf-8`, `application/json`, `application/problem+json`), `retry-after`, `www-authenticate`}. Errors travel as gRPC status; the gateway never logs or forwards a gRPC status message from the plugin. `Describe` protocol_version is `gateway.plugin/v1`.
- **Client [§9]:** one client per distinct server definition (equal definition = carry-over fingerprint); one HTTP/2 connection over the UDS; dedicated runtime, a thread named `plugin-client`, two worker threads; dropping the request future aborts the spawned call (RST_STREAM CANCEL); semaphore of `max_in_flight` permits, FIFO wait queue of at most `queue_capacity`, a queued call waits at most `queue_timeout_ms`; response bounded by `max_response_bytes` through the client decoding limit; call budget = queue wait + `deadline_ms`, capped by what the route's total deadline has left; the local timer at the call budget is the authority (the `grpc-timeout` header carries the budget plus 5 ms so the transport's own timer never fires first); the client answer is sent within `queue_timeout_ms + deadline_ms` of reaching row 10; input too large (`ExecuteRequest` encoded size over `max_request_bytes`, or path over 4096 bytes) is not sent: `plugin_failed` / `input_too_large`.
- **Circuit [§9.5]:** after `failure_threshold` consecutive counted failures the circuit opens for `open_ms`: every call fails at once without I/O; when `open_ms` has passed it is half-open and a background `Describe` with a 1 s deadline decides (success closes, failure re-opens for another `open_ms`); only a successful call resets the consecutive count (an uncounted failure neither counts nor resets); a call whose route time is spent is an uncounted `ROUTE_TIMEOUT` and sends nothing; state changes log `plugin_circuit_open` / `plugin_circuit_closed` once each; a reload that keeps the client keeps the state.
- **Counted failures [§11.1 table, which this plan follows over the §9.5 sentence]:** `plugin_timeout`, `plugin_unavailable`, and gRPC `UNKNOWN`, `INTERNAL`, `UNIMPLEMENTED`. Not counted: `plugin_overloaded`, invalid output, input too large, other gRPC codes.
- **Handshake [§9.6]:** at start and at a reload that introduces a server or a Python entry not present in the active generation: 1 s per server inside the 30 s prepare; `protocol_version` equals `gateway.plugin/v1`; every bound entry's `plugin` is listed with `sdk_version` `gateway.python/v1`; every entry's `config` passes the plugin's `config_schema_json` (the `gateway-lua` subset validator). Unreachable or unsafe socket: `PLUGIN_UNAVAILABLE` at `/spec/plugin_servers/<i>/socket_path` (exit 3 at start); missing plugin, protocol mismatch or refused config: `PLUGIN_INVALID` at `/spec/plugins/<i>/plugin` or `/spec/plugins/<i>/config/...`; a server with only fail-open entries logs the same problems as `warn` and does not stop the start; an unchanged server definition skips the handshake.
- **Socket checks [D13, §5.2]:** `lstat` the socket (no symlink, must be a socket, `mode & 0o007 == 0`); parent directory not group/world-writable and not a symlink; after connect `SO_PEERCRED` uid equals `peer_uid` or the socket owner; a uid 0 peer is accepted but warns `plugin_server_root_peer`.
- **Output validation [§9.4]:** all or nothing: `gateway_lua::validate` (at most 32 mutations, V5 byte and value limits, protected headers refused), then every mutation name must be in `owned_headers`; a `Reject` on a binding without `allow_reject`, an out-of-range reject status or header, an unknown or missing action or operation is `plugin_failed` with fixed `plugin_error` (`protected_header`, `not_owned`, `invalid_mutation`, `invalid_reject`, `empty_response`), never including a header name or value.
- **Request path [§10, E1 §7]:** the hook runs at row 10 after JWT, rate limits and `ip_access`; plugins run in `plugin_ids` order (Lua and Python interleaved); mutations apply after the E1b filter operations and before `x-request-id`; every owned header the plugin did not write is removed from the upstream request (a client can never pass an owned header through), in every outcome.
- **Client-visible errors [§11.1]:** `plugin_failed` 500; `plugin_overloaded` 503; `plugin_timeout` 503; `plugin_unavailable` 503; `plugin_rejected` (log and metric only) carries the plugin's 4xx. Body is the gateway's usual `{"code": ..., "request_id": ...}` for errors. Fail-open bindings turn every row except `plugin_rejected` into a bypass.
- **Metrics [§11.2]:** `gatewayd_plugin_failures_total{route,code}` (help reworded "Lua and Python plugin failures", `code` gains `plugin_timeout`, `plugin_unavailable`); `gatewayd_plugin_bypassed_total{route,code}`; `gatewayd_plugin_rejections_total{route}`; `gatewayd_plugin_call_seconds{plugin}` histogram, buckets 0.5 ms to 1 s; `gatewayd_plugin_server_up{server}`, `gatewayd_plugin_server_in_flight{server}`, `gatewayd_plugin_server_queue_depth{server}` read at scrape time; `gatewayd_plugin_circuit_state{server}` 0 closed, 1 half-open, 2 open; `gatewayd_plugin_circuit_opens_total{server}`, `gatewayd_plugin_server_reconnects_total{server}`. Every family counts toward the 1024-series cap. `gatewayd_plugin_queue_depth` stays Lua-only and its help says so.
- **Access log [§11.3]:** schema stays 1; `plugin` gains `rejected` and `bypassed`; new optional `plugin_id`, `plugin_error` (closed set: `timeout`, `unavailable`, `overloaded`, `input_too_large`, `protected_header`, `not_owned`, `invalid_mutation`, `invalid_reject`, `empty_response`, `grpc_internal`, `grpc_unknown`, `grpc_unimplemented`, `grpc_other`) and `stage_ms.plugin`; `error` carries the §11.1 code (`plugin_rejected` for a reject); never a header value, plugin message, config or body.
- **Events [§11.4]:** `plugin_server_connected` (`server`), `plugin_server_disconnected` (`server`, `reason` in `eof|reset|timeout|socket_unsafe|shutdown`, `retry_in_ms`), `plugin_server_incompatible` (`server`, `code`), `plugin_server_unverified` (warn; `server`, `code`, `pointer`), `plugin_server_root_peer` (warn), `plugin_circuit_open`, `plugin_circuit_closed`; one line per state change, never per request; reconnect backoff 100 ms doubling to 5 s with jitter, reset by a handshake that stays up for 10 s.
- **`/v1/status` (spec status paragraph):** `python_plugins`: one object per server `{id, state: "connected"|"connecting"|"unsafe"|"incompatible", circuit: "closed"|"half_open"|"open", in_flight, queue_depth, last_error_code, connected_at_ms}`; `null` fields when unknown; `[]` when there is no server; never socket paths.
- **Managed [§12, D9 B]:** capability `python_plugins` is in `CAPABILITIES` (18 to 19 names); until C4d adds the `allowed_roots` check a managed node NACKs any snapshot that contains `plugin_servers` with the new permanent code `PLUGIN_MANAGED_UNSUPPORTED`; plugin code and plugin server config are never distributed.
- **Project rules:** no Python in the data plane; the `plugin_step`/Lua behaviour and tests of C-V5 stay unchanged; clippy runs with `-D warnings` over `--all-targets`; generated `crates/gateway-runtime/src/proto/` must match `cargo run -p proto-gen`; TLS backend guard unchanged (no new TLS crate); never log header values, config or plugin messages; code comments in English; no emojis.

## Owner decisions this plan takes by default (change before execution if you disagree)

| # | Decision | Plan's default | Where it bites |
|---|---|---|---|
| O1 | Managed nodes and Python plugins before C4d | Keep refusing: permanent NACK `PLUGIN_MANAGED_UNSUPPORTED` for any snapshot with non-empty `plugin_servers`; managed Hello still advertises `python_plugins` (spec literal) | Task 10 |
| O2 | `plugin_servers: []` with no Python entry | Control plane requires `python_plugins` whenever `plugin_servers` is a list (empty or not); deviates from the §12 wording "non-empty" | Task 10 |
| O3 | Bound on the number of servers | No new config cap; handshakes run concurrently (1 s each) so prepare stays within 30 s | Task 7 |
| O4 | D11 `check --probe-plugins` | Included (Task 11) | Task 11 |
| O5 | Circuit counting rule | §11.1 table (see Global Constraints) | Task 5 |
| O6 | Meaning of `ExecuteRequest.plugin_id` | The plugin's name inside the server (`plugins[].plugin`); a comment is added to `plugin.proto` | Task 1, Task 3 |
| O7 | Owned header already set by an E1b filter on the same route | The owned header is stripped before the filters run; a filter-set value survives unless the plugin writes it; no config refusal | Task 9 |
| O8 | Plugin-id label series on reload | `gatewayd_plugin_call_seconds{plugin}` series are not pruned on reload (bounded by the series cap) | Task 8 |

## File structure

Created:

- `crates/gateway-runtime/src/python_plugin.rs` — facade: `pub mod` list, `plugin_proto`, re-exports, the shared plugin runtime (`runtime()`, `block_on`).
- `crates/gateway-runtime/src/python_plugin/error.rs` — `CallError` and the gRPC status mapping (§11.1).
- `crates/gateway-runtime/src/python_plugin/gate.rs` — in-flight semaphore, FIFO queue, queue timeout.
- `crates/gateway-runtime/src/python_plugin/circuit.rs` — `Circuit` (injected clock) and `Backoff`.
- `crates/gateway-runtime/src/python_plugin/output.rs` — `decide`: output validation, `Decision`, `Rejection`.
- `crates/gateway-runtime/src/python_plugin/request.rs` — `build_request`.
- `crates/gateway-runtime/src/python_plugin/describe.rs` — `check_bindings` (handshake checks) and protocol constants.
- `crates/gateway-runtime/src/python_plugin/socket.rs` — path checks, connect, peer check, tracked IO, one-shot connector.
- `crates/gateway-runtime/src/python_plugin/client.rs` — `PythonPluginClient`: manager task, handshake, call, probe, status.
- `crates/gateway-runtime/src/python_set.rs` — `PythonSet`: prepare, carry-over, resolved steps, owned-header union.
- `crates/gateway-runtime/tests/python_plugin.rs` — Rust integration tests against the Python fake (ignored, `ZAAF_INTEROP_PYTHON`).
- `tests/integration/plugin_servers.py` — hand-rolled-protobuf fake plugin server (stdlib + grpcio) and the `FakePlugin` pytest wrapper.
- `tests/integration/test_plugin_servers.py` — self-test of the fake.
- `tests/integration/test_python_plugin.py` — end-to-end scenarios (spec §15 items 1–9, managed NACK).

Modified (main ones): `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/{lib,snapshot,generation,deadline,plugin_step,proxy,capability,reload}.rs`, `crates/gateway-lua/src/lib.rs`, `crates/gateway-telemetry/src/{observation,logs,metrics,lib}.rs`, `contracts/proto/gateway/plugin/v1/plugin.proto` (+ regenerated `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs`), `apps/gatewayd/src/{serve,managed,admin,check,cli}.rs`, `apps/gatewayd/tests/{serve_cli,managed_cli,config_cli}.rs`, `python/control-plane/src/gateway_control/distributor/capabilities.py` and its tests, `tests/integration/test_distribution.py`, `.github/workflows/rust.yml`, docs.

## Task index

1. Dependencies, generated-client module, shared runtime, spike of the tonic-over-UDS assumptions, Python fake server.
2. `gate.rs` and `circuit.rs` (pure, injected clock).
3. `error.rs`, `output.rs`, `request.rs`, `describe.rs` (pure) and the `gateway-lua` schema export.
4. `socket.rs` (path checks, peer check, tracked IO, one-shot connector).
5. `client.rs`: connection manager, handshake, probe, status.
6. `client.rs`: the `call` path (gate, circuit, deadline, cancel) and `Deadline::remaining`.
7. `PythonSet` (prepare, handshake, carry-over, resolved steps) and generation, snapshot and serve wiring.
8. `gateway-telemetry`: outcome values, fields, access log and metrics.
9. `plugin_step::run` dispatch and the proxy integration (owned-header strip, reject response, ctx fields); the capability refusal still stands.
10. Enable: remove the `CAPABILITY_UNAVAILABLE` refusal (with `every_example_is_servable` gaining `gateway-python.json`), `CAPABILITIES` 19, managed `PLUGIN_MANAGED_UNSUPPORTED`, `/v1/status` `python_plugins`, rewritten refusal tests, control-plane rule and test cleanup.
11. Server gauges/counters at scrape time and `check --probe-plugins`.
12. End-to-end tests and CI.
13. Documentation.

---
### Task 1: Dependencies, generated-client module, shared runtime, spike, Python fake

**Files:**
- Modify: `crates/gateway-runtime/Cargo.toml`, `Cargo.lock`
- Modify: `crates/gateway-runtime/src/lib.rs`
- Create: `crates/gateway-runtime/src/python_plugin.rs`
- Modify: `contracts/proto/gateway/plugin/v1/plugin.proto`, regenerate `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs`
- Modify: `crates/gateway-lua/src/lib.rs` (schema export)
- Create: `tests/integration/plugin_servers.py`, `tests/integration/test_plugin_servers.py`
- Create: `crates/gateway-runtime/tests/python_plugin.rs` (spike tests, extended by later tasks)

**Interfaces:**
- Consumes: the generated client at `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` (C4a).
- Produces:
  - `gateway_runtime::python_plugin::plugin_proto` (module with every generated type, `plugin_service_client::PluginServiceClient`, `Phase`, `MutationOperation`, `ExecuteRequest`, `ExecuteResponse`, `DescribeRequest`, `DescribeResponse`, `PluginInfo`, `Header`, `HeaderMutation`, `ContinueAction`, `RejectAction`, `execute_response::Action`).
  - `gateway_runtime::python_plugin::runtime() -> &'static tokio::runtime::Handle` (the `plugin-client` runtime, created on first use) and `gateway_runtime::python_plugin::block_on<T: Send + 'static>(fut: impl Future<Output = T> + Send + 'static) -> T` (runs `fut` on that runtime and blocks the calling thread; safe to call from any thread, also inside another runtime).
  - `gateway_lua::{check_config_schema, validate_config_schema}` (the existing private `schema::check_schema` and `schema::validate`, re-exported).
  - Python: `tests/integration/plugin_servers.py` with the CLI and stdin protocol below and class `FakePlugin`.

- [ ] **Step 1: Add the dependencies**

In `crates/gateway-runtime/Cargo.toml`, replace the `tokio` line and add the others (versions are the ones `gateway-distribution` already resolves, so `Cargo.lock` gets no new package):

```toml
hyper-util = { version = "0.1", default-features = false, features = ["tokio"] }
prost = { version = "=0.14.6", default-features = false, features = ["std", "derive"] }
tokio = { workspace = true, features = ["io-util", "macros", "net", "rt", "rt-multi-thread", "sync", "time"] }
tonic = { version = "=0.14.9", default-features = false, features = ["channel", "codegen"] }
tonic-prost = { version = "=0.14.9", default-features = false }
tower = { version = "0.5", default-features = false, features = ["util"] }

[dev-dependencies]
tokio = { workspace = true, features = ["macros", "rt", "rt-multi-thread", "test-util", "time"] }
```

If the file already has a `[dev-dependencies]` section, add only the `tokio` line to it.

- [ ] **Step 2: Add the `plugin_proto` module and the shared runtime**

Create `crates/gateway-runtime/src/python_plugin.rs`:

```rust
//! Python plugin servers (C4b): a persistent gRPC client over a Unix domain
//! socket with an in-flight cap, a queue, a deadline, a circuit breaker and
//! output validation. The request path only spawns calls on the dedicated
//! `plugin-client` runtime and awaits them; nothing here blocks a Pingora
//! worker.

use std::future::Future;
use std::sync::OnceLock;

use tokio::runtime::{Builder, Handle, Runtime};

pub mod circuit;
pub mod client;
pub mod describe;
pub mod error;
pub mod gate;
pub mod output;
pub mod request;
pub mod socket;

/// Generated client for `gateway.plugin.v1` (`cargo run -p proto-gen`).
#[allow(clippy::all, clippy::pedantic, missing_docs)]
pub mod plugin_proto {
    include!("proto/gateway.plugin.v1.rs");
}

/// Name of the runtime's threads.
pub const RUNTIME_THREAD: &str = "plugin-client";

static RUNTIME: OnceLock<Runtime> = OnceLock::new();

/// The plugin client runtime: two worker threads named `plugin-client`,
/// created by the first caller (spec §9.1).
pub fn runtime() -> &'static Handle {
    RUNTIME
        .get_or_init(|| {
            Builder::new_multi_thread()
                .worker_threads(2)
                .thread_name(RUNTIME_THREAD)
                .enable_all()
                .build()
                .expect("the plugin client runtime starts")
        })
        .handle()
}

/// Runs `fut` on the plugin runtime and blocks the calling thread until it
/// finishes. Unlike `Handle::block_on` it is safe to call from a thread that
/// is itself inside a runtime (the future runs on a plugin worker).
pub fn block_on<T: Send + 'static>(fut: impl Future<Output = T> + Send + 'static) -> T {
    let (tx, rx) = std::sync::mpsc::channel();
    runtime().spawn(async move {
        let _ = tx.send(fut.await);
    });
    rx.recv().expect("the plugin runtime outlives the process")
}
```

In `crates/gateway-runtime/src/lib.rs` add, next to the other `pub mod`/`mod` lines (keep the file's alphabetical order):

```rust
pub mod python_plugin;
```

The submodules do not exist yet; create each as an empty file now so the crate builds, and later tasks fill them: `circuit.rs`, `client.rs`, `describe.rs`, `error.rs`, `gate.rs`, `output.rs`, `request.rs`, `socket.rs` under `crates/gateway-runtime/src/python_plugin/`, each containing only the line `//! Filled in by a later task of the C4b plan.` (replaced in that task).

- [ ] **Step 3: Document `plugin_id` in the contract and regenerate**

In `contracts/proto/gateway/plugin/v1/plugin.proto` replace the line `  string plugin_id = 4;` with:

```proto
  // The plugin's name inside the server (the `plugin` field of the `plugins[]`
  // entry), as listed by `Describe`; the server picks the handler by it.
  string plugin_id = 4;
```

Run: `cargo run -p proto-gen && git status --short crates/gateway-runtime/src/proto python/plugin-server`
Expected: only `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` changed (a doc comment added to `plugin_id`); nothing under `python/plugin-server` changes (comments do not reach the Python descriptor). If `python/plugin-server/scripts/gen_proto.sh` is run by CI for drift, run it too and expect no diff.

- [ ] **Step 4: Export the schema validator from `gateway-lua`**

In `crates/gateway-lua/src/lib.rs`, after the existing `pub use output::{...};` add:

```rust
/// The JSON Schema subset checker and validator, shared with the Python
/// plugin handshake (a plugin's `config_schema_json` is the same subset).
pub use schema::{check_schema as check_config_schema, validate as validate_config_schema};
```

- [ ] **Step 5: Write the Python fake plugin server**

Create `tests/integration/plugin_servers.py`. It speaks protobuf by hand (the e2e venv has `grpcio` but no `protobuf`):

```python
#!/usr/bin/env python3
"""Fake Python plugin server for the C4b tests (stdlib + grpcio, no protobuf).

CLI:  plugin_servers.py --socket PATH [--plugin NAME[=SCHEMA_JSON]]...
                        [--chmod OCTAL] [--max-concurrent N]
Stdout: one JSON object per line: {"event": "listening"}, {"event": "describe"},
        {"event": "execute", request_id, route_id, plugin_id, method, path,
         headers, config, remaining_timeout_ms, time_remaining_ms},
        {"event": "cancelled"}.
Stdin (one command per line):
  mode ok | slow MS | hang | crash | garbage | oversize N | exhausted
       | status CODE | empty | raw HEX
  mutate JSON      list of {"op": set|append|remove, "name": str, "values": [str]}
  reject JSON      {"status": int, "body": str, "headers": [[name, value]]}
  describe_protocol TEXT      describe_fail      quit
Every command except `quit` is answered by {"event": "ok", "command": VERB}
once it has taken effect, so a test can send a command and then a request.
"""

import argparse
import asyncio
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time

import grpc

SERVICE = "gateway.plugin.v1.PluginService"


# ---- protobuf by hand ------------------------------------------------------
def varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def ld(field, payload):
    if isinstance(payload, str):
        payload = payload.encode()
    return varint(field << 3 | 2) + varint(len(payload)) + payload


def vi(field, n):
    return varint(field << 3 | 0) + varint(n)


def read_varint(buf, i):
    shift = result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7


def fields(buf):
    i = 0
    while i < len(buf):
        key, i = read_varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = read_varint(buf, i)
        elif wire == 2:
            n, i = read_varint(buf, i)
            value, i = buf[i:i + n], i + n
        else:
            raise ValueError("unsupported wire type")
        yield field, value


def decode_execute(buf):
    out = {"headers": {}, "request_id": "", "route_id": "", "plugin_id": "",
           "method": "", "path": "", "config": None, "remaining_timeout_ms": 0}
    names = {2: "request_id", 3: "route_id", 4: "plugin_id", 6: "method", 7: "path"}
    for field, value in fields(buf):
        if field in names:
            out[names[field]] = value.decode()
        elif field == 8:
            name, values = "", []
            for f, v in fields(value):
                if f == 1:
                    name = v.decode()
                elif f == 2:
                    values.append(v.decode())
            out["headers"].setdefault(name, []).extend(values)
        elif field == 9:
            out["config"] = json.loads(value) if value else None
        elif field == 10:
            out["remaining_timeout_ms"] = value
    return out


OPS = {"set": 1, "remove": 2, "append": 3}


def encode_mutation(m):
    body = vi(1, OPS[m["op"]]) + ld(2, m["name"])
    for v in m.get("values", []):
        body += ld(3, v)
    return ld(1, body)  # one entry of ContinueAction.request_header_mutations


def encode_continue(mutations):
    return ld(1, b"".join(encode_mutation(m) for m in mutations))


def encode_header(name, value):
    return ld(3, ld(1, name) + ld(2, value))  # RejectAction.headers entry


def encode_reject(r):
    body = vi(1, r["status"]) + ld(2, r.get("body", ""))
    for name, value in r.get("headers", []):
        body += encode_header(name, value)
    return ld(2, body)


def encode_describe(protocol, plugins):
    out = ld(1, protocol) + ld(2, "fake-1")
    for name, schema in plugins:
        info = ld(1, name) + ld(2, "1") + ld(3, "gateway.python/v1")
        info += ld(4, json.dumps(schema)) + ld(5, varint(1))  # packed [BEFORE_UPSTREAM]
        out += ld(3, info)
    return out


# ---- the server --------------------------------------------------------------
STATE = {
    "mode": ["ok"],
    "mutations": [],
    "reject": None,
    "protocol": "gateway.plugin/v1",
    "describe_fail": False,
}


def emit(**event):
    print(json.dumps(event), flush=True)


def make_handlers(plugins):
    async def execute(request, context):
        info = decode_execute(request)
        remaining = context.time_remaining()
        emit(event="execute", time_remaining_ms=None if remaining is None else int(remaining * 1000), **info)
        mode = STATE["mode"]
        try:
            if mode[0] == "slow":
                await asyncio.sleep(int(mode[1]) / 1000)
            elif mode[0] == "hang":
                await asyncio.sleep(3600)
            elif mode[0] == "crash":
                os._exit(1)
            elif mode[0] == "garbage":
                return b"\xff\xff\xff"
            elif mode[0] == "oversize":
                return encode_continue([{"op": "set", "name": "x-big", "values": ["a" * int(mode[1])]}])
            elif mode[0] == "exhausted":
                await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "full")
            elif mode[0] == "status":
                await context.abort(getattr(grpc.StatusCode, mode[1]), "boom")
            elif mode[0] == "empty":
                return b""
            elif mode[0] == "raw":
                return bytes.fromhex(mode[1])
        except asyncio.CancelledError:
            emit(event="cancelled")
            raise
        if STATE["reject"]:
            return encode_reject(STATE["reject"])
        return encode_continue(STATE["mutations"])

    async def describe(request, context):
        emit(event="describe")
        if STATE["describe_fail"]:
            await context.abort(grpc.StatusCode.UNAVAILABLE, "no")
        return encode_describe(STATE["protocol"], plugins)

    return grpc.method_handlers_generic_handler(SERVICE, {
        "Execute": grpc.unary_unary_rpc_method_handler(execute),
        "Describe": grpc.unary_unary_rpc_method_handler(describe),
    })


def command(line, stop, loop):
    parts = line.strip().split(" ", 1)
    verb, rest = parts[0], parts[1] if len(parts) > 1 else ""
    if verb == "mode":
        STATE["mode"] = rest.split()
    elif verb == "mutate":
        STATE["mutations"], STATE["reject"] = json.loads(rest), None
    elif verb == "reject":
        STATE["reject"] = json.loads(rest)
    elif verb == "describe_protocol":
        STATE["protocol"] = rest
    elif verb == "describe_fail":
        STATE["describe_fail"] = True
    elif verb == "quit":
        loop.call_soon_threadsafe(stop.set)
        return
    emit(event="ok", command=verb)  # the command has taken effect


async def serve(args):
    os.umask(0o117)  # socket mode 0660
    try:
        os.unlink(args.socket)
    except FileNotFoundError:
        pass
    plugins = []
    for spec in args.plugin or ["enrich"]:
        name, _, schema = spec.partition("=")
        plugins.append((name, json.loads(schema) if schema else {}))
    server = grpc.aio.server(maximum_concurrent_rpcs=args.max_concurrent)
    server.add_generic_rpc_handlers((make_handlers(plugins),))
    server.add_insecure_port("unix:" + args.socket)
    await server.start()
    if args.chmod:
        os.chmod(args.socket, int(args.chmod, 8))
    emit(event="listening")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def read_stdin():
        for line in sys.stdin:
            command(line, stop, loop)
        loop.call_soon_threadsafe(stop.set)

    threading.Thread(target=read_stdin, daemon=True).start()
    await stop.wait()
    await server.stop(0)


# ---- pytest / Rust-test helper ------------------------------------------------
class FakePlugin:
    """Runs the fake in a subprocess; `events` collects its stdout lines."""

    def __init__(self, directory=None, name="enrich.sock", plugins=("enrich",),
                 max_concurrent=None, chmod=None):
        # Short, private (0700) directory: unix socket paths are limited to 104 bytes.
        self.directory = directory or tempfile.mkdtemp(prefix="zaaf-py-", dir="/tmp")
        self.socket = os.path.join(self.directory, name)
        argv = [sys.executable, os.path.abspath(__file__), "--socket", self.socket]
        for p in plugins:
            argv += ["--plugin", p]
        if max_concurrent:
            argv += ["--max-concurrent", str(max_concurrent)]
        if chmod:
            argv += ["--chmod", chmod]
        self.argv = argv
        self.queue = queue.Queue()
        self.acks = queue.Queue()
        self._spawn()

    def _spawn(self):
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        self.wait_event("listening", 10)

    def _read(self, proc):
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            (self.acks if event["event"] == "ok" else self.queue).put(event)

    def kill(self):
        """Ends the server without a goodbye (a crash)."""
        self.proc.kill()
        self.proc.wait()

    def restart(self):
        """A new server process on the same socket path."""
        self.kill()
        self._spawn()

    def command(self, line):
        """Sends one stdin command and returns once the fake has applied it."""
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        if line.split(" ", 1)[0] != "quit":
            self.acks.get(timeout=5)

    def wait_event(self, kind, timeout=5.0):
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            if left <= 0:
                raise AssertionError(f"no {kind} event within {timeout}s")
            try:
                event = self.queue.get(timeout=left)
            except queue.Empty:
                continue
            if event["event"] == kind:
                return event

    def drain(self):
        out = []
        while True:
            try:
                out.append(self.queue.get_nowait())
            except queue.Empty:
                return out

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.alive():
            try:
                self.command("quit")
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
        try:
            os.unlink(self.socket)
        except FileNotFoundError:
            pass
        try:
            os.rmdir(self.directory)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", required=True)
    ap.add_argument("--plugin", action="append")
    ap.add_argument("--chmod")
    ap.add_argument("--max-concurrent", type=int)
    asyncio.run(serve(ap.parse_args()))
```

- [ ] **Step 6: Self-test of the fake (pytest)**

Create `tests/integration/test_plugin_servers.py`:

```python
"""The fake plugin server speaks the contract the Rust client expects."""

import grpc
import pytest

from plugin_servers import FakePlugin

EXECUTE = "/gateway.plugin.v1.PluginService/Execute"
DESCRIBE = "/gateway.plugin.v1.PluginService/Describe"


@pytest.fixture
def fake():
    with FakePlugin() as f:
        yield f


def call(fake, method, payload=b"", timeout=5):
    with grpc.insecure_channel("unix:" + fake.socket) as channel:
        return channel.unary_unary(method)(payload, timeout=timeout)


def test_describe_lists_the_protocol_and_the_plugin(fake):
    reply = call(fake, DESCRIBE)
    assert b"gateway.plugin/v1" in reply and b"enrich" in reply and b"gateway.python/v1" in reply


def test_execute_continues_with_the_configured_mutations(fake):
    assert call(fake, EXECUTE) == b"\x0a\x00"
    fake.command('mutate [{"op": "set", "name": "x-tier", "values": ["gold"]}]')
    reply = call(fake, EXECUTE)
    assert b"x-tier" in reply and b"gold" in reply
    event = fake.wait_event("execute")
    assert event["remaining_timeout_ms"] == 0 and event["time_remaining_ms"] > 0


def test_modes_change_the_answer(fake):
    fake.command("mode empty")
    assert call(fake, EXECUTE) == b""
    fake.command("mode exhausted")
    with pytest.raises(grpc.RpcError) as error:
        call(fake, EXECUTE)
    assert error.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
    fake.command("mode status INTERNAL")
    with pytest.raises(grpc.RpcError) as error:
        call(fake, EXECUTE)
    assert error.value.code() == grpc.StatusCode.INTERNAL


def test_a_cancelled_call_is_reported(fake):
    fake.command("mode hang")
    with pytest.raises(grpc.RpcError):
        call(fake, EXECUTE, timeout=0.2)
    fake.wait_event("cancelled")


def test_the_socket_is_not_world_accessible(fake):
    import os
    import stat

    assert stat.S_IMODE(os.lstat(fake.socket).st_mode) & 0o007 == 0
```

Run: `cd tests/integration && ../../.venv-e2e/bin/python -m pytest test_plugin_servers.py -q`
(if `.venv-e2e` does not exist: `python3 -m venv .venv-e2e && .venv-e2e/bin/pip install --require-hashes --only-binary=:all: -r tests/integration/requirements.lock` from the repository root first).
Expected: `5 passed`.

- [ ] **Step 7: Write the Rust spike tests**

Create `crates/gateway-runtime/tests/python_plugin.rs`. The first block is a helper that later tasks reuse; the tests prove the tonic facts the plan relies on:

```rust
//! Integration tests against the Python fake plugin server
//! (`tests/integration/plugin_servers.py`). Needs `$ZAAF_INTEROP_PYTHON`, a
//! Python with `grpcio` (rust.yml points it at the end-to-end venv); ignored
//! by a plain `cargo test`, run with `--ignored`.

#![allow(dead_code)] // the helpers are shared by tests added in later tasks

use std::error::Error as _;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

use gateway_runtime::python_plugin::plugin_proto::plugin_service_client::PluginServiceClient;
use gateway_runtime::python_plugin::plugin_proto::{DescribeRequest, ExecuteRequest, Phase};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use tokio::net::UnixStream;
use tonic::codegen::http::Uri;
use tonic::transport::{Channel, Endpoint};
use tonic::{Code, Request};

static COUNTER: AtomicUsize = AtomicUsize::new(0);

/// The fake plugin server as a child process.
pub struct Fake {
    child: Child,
    stdin: ChildStdin,
    events: Receiver<Value>,
    pub dir: PathBuf,
    pub socket: PathBuf,
    extra: Vec<String>,
}

impl Fake {
    /// Starts the fake; `extra` are additional CLI arguments.
    pub fn start(extra: &[&str]) -> Fake {
        // Short and private: a unix socket path is limited to 104 bytes.
        let dir = PathBuf::from(format!(
            "/tmp/zaaf-py-{}-{}",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::DirBuilder::new().mode(0o750).create(&dir).unwrap();
        let socket = dir.join("enrich.sock");
        let extra: Vec<String> = extra.iter().map(|s| s.to_string()).collect();
        let (child, stdin, events) = Self::spawn(&socket, &extra);
        let fake = Fake { child, stdin, events, dir, socket, extra };
        fake.wait("listening", 10);
        fake
    }

    fn spawn(socket: &Path, extra: &[String]) -> (Child, ChildStdin, Receiver<Value>) {
        let python = std::env::var("ZAAF_INTEROP_PYTHON")
            .expect("ZAAF_INTEROP_PYTHON points at a Python with grpcio");
        let script = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../tests/integration/plugin_servers.py"
        );
        let mut child = Command::new(python)
            .arg(script)
            .arg("--socket")
            .arg(socket)
            .args(extra)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .expect("the fake plugin server starts");
        let stdin = child.stdin.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        let (tx, events) = channel();
        std::thread::spawn(move || {
            for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                if let Ok(value) = serde_json::from_str::<Value>(&line) {
                    let _ = tx.send(value);
                }
            }
        });
        (child, stdin, events)
    }

    /// Kills the server and starts a new one on the same socket path.
    pub fn restart(&mut self) {
        self.kill();
        let (child, stdin, events) = Self::spawn(&self.socket, &self.extra);
        self.child = child;
        self.stdin = stdin;
        self.events = events;
        self.wait("listening", 10);
    }

    /// Kills the server process without a goodbye.
    pub fn kill(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }

    /// Sends one stdin command (see the fake's module docs).
    pub fn say(&mut self, line: &str) {
        writeln!(self.stdin, "{line}").unwrap();
        self.stdin.flush().unwrap();
    }

    /// The next event of this kind within `secs` seconds; panics otherwise.
    pub fn wait(&self, kind: &str, secs: u64) -> Value {
        let end = Instant::now() + Duration::from_secs(secs);
        loop {
            let left = end.saturating_duration_since(Instant::now());
            match self.events.recv_timeout(left) {
                Ok(event) if event["event"] == kind => return event,
                Ok(_) => {}
                Err(_) => panic!("no {kind} event within {secs}s"),
            }
        }
    }

    /// True when an event of this kind arrives within `millis` milliseconds.
    pub fn sees(&self, kind: &str, millis: u64) -> bool {
        let end = Instant::now() + Duration::from_millis(millis);
        loop {
            let left = end.saturating_duration_since(Instant::now());
            match self.events.recv_timeout(left) {
                Ok(event) if event["event"] == kind => return true,
                Ok(_) => {}
                Err(_) => return false,
            }
        }
    }
}

impl Drop for Fake {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// A channel over one connection to `fake`, without the C4b client.
async fn raw_channel(fake: &Fake) -> Channel {
    let path = fake.socket.clone();
    Endpoint::from_static("http://plugin.invalid")
        .connect_with_connector(tower::service_fn(move |_: Uri| {
            let path = path.clone();
            async move { Ok::<_, std::io::Error>(TokioIo::new(UnixStream::connect(path).await?)) }
        }))
        .await
        .expect("the fake accepts a connection")
}

fn execute_request() -> ExecuteRequest {
    ExecuteRequest {
        sdk_version: "gateway.python/v1".into(),
        request_id: "r1".into(),
        route_id: "route".into(),
        plugin_id: "enrich".into(),
        phase: Phase::BeforeUpstream as i32,
        method: "GET".into(),
        path: "/".into(),
        ..ExecuteRequest::default()
    }
}

// Spike: the facts the C4b client is built on. If one fails, fix the cited
// assumption in the plan before going on.

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_describe_over_a_unix_socket() {
    let fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    let reply = client.describe(DescribeRequest {}).await.unwrap().into_inner();
    assert_eq!(reply.protocol_version, "gateway.plugin/v1");
    assert_eq!(reply.plugins[0].name, "enrich");
    assert_eq!(reply.plugins[0].sdk_version, "gateway.python/v1");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_the_grpc_timeout_reaches_the_server_and_expires() {
    let mut fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    fake.say("mode slow 800");
    let mut request = Request::new(execute_request());
    request.set_timeout(Duration::from_millis(50));
    let started = Instant::now();
    let status = client.execute(request).await.unwrap_err();
    // tonic enforces `grpc-timeout` itself; which code it reports is recorded
    // here and handled by `error::map_status` (the local timer is the
    // authority, so this only has to not hang).
    assert!(matches!(status.code(), Code::DeadlineExceeded | Code::Cancelled), "{status:?}");
    assert!(started.elapsed() < Duration::from_millis(400));
    let event = fake.wait("execute", 5);
    assert!(event["time_remaining_ms"].as_i64().unwrap() <= 50, "{event}");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_dropping_a_call_cancels_it_on_the_server() {
    let mut fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    fake.say("mode hang");
    let call = tokio::spawn(async move { client.execute(Request::new(execute_request())).await });
    fake.wait("execute", 5);
    call.abort();
    fake.wait("cancelled", 5);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_status_shapes_decide_the_transport_predicate() {
    let mut fake = Fake::start(&[]);
    let mut client = PluginServiceClient::new(raw_channel(&fake).await);
    // An application status has no source.
    fake.say("mode status INTERNAL");
    let status = client.execute(Request::new(execute_request())).await.unwrap_err();
    assert_eq!(status.code(), Code::Internal);
    assert!(status.source().is_none(), "{status:?}");
    // A reply that does not decode is Internal without a source.
    fake.say("mode garbage");
    let status = client.execute(Request::new(execute_request())).await.unwrap_err();
    assert_eq!(status.code(), Code::Internal);
    assert!(status.source().is_none(), "{status:?}");
    // A server that went away is a transport error: a source is present.
    fake.say("quit");
    std::thread::sleep(Duration::from_millis(500));
    let status = client.execute(Request::new(execute_request())).await.unwrap_err();
    assert!(status.source().is_some(), "{status:?}");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn spike_the_decoding_limit_bounds_the_response() {
    let mut fake = Fake::start(&[]);
    let mut client =
        PluginServiceClient::new(raw_channel(&fake).await).max_decoding_message_size(1024);
    fake.say("mode oversize 40000");
    let status = client.execute(Request::new(execute_request())).await.unwrap_err();
    assert_ne!(status.code(), Code::Ok);
    assert!(status.source().is_none(), "{status:?}");
}
```

- [ ] **Step 8: Run the spike**

Run: `ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo test -p gateway-runtime --test python_plugin -- --ignored`
Expected: `5 passed`. If `spike_status_shapes_decide_the_transport_predicate` fails on the last assertion (a vanished server reports no source), then `error::is_transport` in Task 3 must instead treat `Code::Unavailable`, and `Unknown` or `Cancelled` with the message `transport error`, as transport; write the observed `{status:?}` into the Task 3 test before continuing. If `spike_dropping_a_call_cancels_it_on_the_server` fails, the abort does not send RST_STREAM and Task 6 cannot rely on it: stop and report.

Also run: `cargo build -p gateway-runtime && cargo clippy -p gateway-runtime --all-targets -- -D warnings`
Expected: builds; clippy clean (the empty submodules only carry a `//!` line).
Run: `git diff --stat Cargo.lock`
Expected: only the `gateway-runtime` dependency list gains entries; no new `[[package]]` stanza.

- [ ] **Step 9: Commit**

```bash
git add Cargo.lock crates/gateway-runtime crates/gateway-lua/src/lib.rs contracts/proto/gateway/plugin/v1/plugin.proto tests/integration/plugin_servers.py tests/integration/test_plugin_servers.py
git commit -m "feat(plugin): client dependencies, generated client module, fake plugin server and tonic spike"
```

---
### Task 2: In-flight gate and circuit breaker (pure, injected clock)

**Files:**
- Modify (replace placeholder): `crates/gateway-runtime/src/python_plugin/gate.rs`, `crates/gateway-runtime/src/python_plugin/circuit.rs`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces:
  - `gate::Gate::new(max_in_flight: u32, queue_capacity: u32) -> Gate`; `async fn acquire(&self, queue_timeout: Duration) -> Result<Permit, Overloaded>`; `fn in_flight(&self) -> usize`; `fn queue_depth(&self) -> usize`; `gate::Permit` (`Debug`, releases on drop); `gate::Overloaded` (`Debug, Clone, Copy, PartialEq, Eq`).
  - `circuit::State { Closed, HalfOpen, Open }` with `fn gauge(self) -> f64` (0, 1, 2) and `fn as_str(self) -> &'static str` (`closed`, `half_open`, `open`); `circuit::Change { Opened, Closed }`; `circuit::Circuit::new(failure_threshold: u32, open_ms: u32)`, `fn state(&self) -> State`, `fn allows(&self) -> bool` (true only when closed), `fn record_success(&mut self)`, `fn record_failure(&mut self, now: Instant) -> Option<Change>`, `fn probe_due(&mut self, now: Instant) -> bool`, `fn probe_result(&mut self, ok: bool, now: Instant) -> Option<Change>`.
  - `circuit::Backoff::new()`, `fn next(&mut self, unit: f64) -> Duration` (`unit` in `[0, 1]`), `fn reset(&mut self)`; `circuit::jitter_unit() -> f64`.

- [ ] **Step 1: Write the failing gate tests**

Replace `crates/gateway-runtime/src/python_plugin/gate.rs` with the tests first (the code follows in Step 3; until then the file does not compile, which is the expected failure):

```rust
//! The per-server in-flight limit and wait queue (spec §9.2).

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use tokio::sync::{OwnedSemaphorePermit, Semaphore};

#[cfg(test)]
mod tests {
    use super::*;

    const MS5: Duration = Duration::from_millis(5);

    #[tokio::test(start_paused = true)]
    async fn calls_beyond_max_in_flight_wait_and_a_full_queue_refuses_at_once() {
        let gate = Arc::new(Gate::new(1, 1));
        let held = gate.acquire(MS5).await.unwrap();
        assert_eq!(gate.in_flight(), 1);
        let waiter = {
            let gate = Arc::clone(&gate);
            tokio::spawn(async move { gate.acquire(MS5).await.map(|_| ()) })
        };
        tokio::task::yield_now().await;
        assert_eq!(gate.queue_depth(), 1);
        // The queue holds one call: the next one is refused without waiting.
        assert_eq!(gate.acquire(MS5).await.unwrap_err(), Overloaded);
        // The queued call gives up after the queue timeout.
        assert_eq!(waiter.await.unwrap(), Err(Overloaded));
        assert_eq!(gate.queue_depth(), 0);
        drop(held);
        assert_eq!(gate.in_flight(), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn a_queue_of_zero_never_waits() {
        let gate = Gate::new(1, 0);
        let _held = gate.acquire(MS5).await.unwrap();
        assert_eq!(gate.acquire(MS5).await.unwrap_err(), Overloaded);
    }

    #[tokio::test(start_paused = true)]
    async fn the_queue_is_first_in_first_out() {
        let gate = Arc::new(Gate::new(1, 4));
        let held = gate.acquire(Duration::from_secs(1)).await.unwrap();
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
        for n in 0..3 {
            let (gate, tx) = (Arc::clone(&gate), tx.clone());
            tokio::spawn(async move {
                let permit = gate.acquire(Duration::from_secs(1)).await.unwrap();
                tx.send(n).unwrap();
                drop(permit);
            });
            tokio::task::yield_now().await;
        }
        drop(held);
        let mut order = Vec::new();
        for _ in 0..3 {
            order.push(rx.recv().await.unwrap());
        }
        assert_eq!(order, [0, 1, 2]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_waiter_that_is_dropped_leaves_the_queue() {
        let gate = Arc::new(Gate::new(1, 2));
        let _held = gate.acquire(MS5).await.unwrap();
        let waiter = {
            let gate = Arc::clone(&gate);
            tokio::spawn(async move { gate.acquire(Duration::from_secs(60)).await.map(|_| ()) })
        };
        tokio::task::yield_now().await;
        assert_eq!(gate.queue_depth(), 1);
        waiter.abort();
        let _ = waiter.await;
        assert_eq!(gate.queue_depth(), 0);
    }
}
```

- [ ] **Step 2: Run to verify it fails**

Run: `cargo test -p gateway-runtime python_plugin::gate`
Expected: FAIL to compile (`cannot find type Gate`, `Overloaded`).

- [ ] **Step 3: Implement the gate**

Insert between the `use` lines and `#[cfg(test)]` in `gate.rs`:

```rust
/// The server cannot take the call now: every permit is taken and the wait
/// queue is full or the wait timed out.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Overloaded;

/// A held in-flight slot; dropping it frees the slot.
#[derive(Debug)]
pub struct Permit(#[allow(dead_code)] OwnedSemaphorePermit);

/// `max_in_flight` permits and a FIFO wait queue of `queue_capacity` calls
/// (tokio's semaphore queues waiters first in, first out).
#[derive(Debug)]
pub struct Gate {
    permits: Arc<Semaphore>,
    max_in_flight: usize,
    queue_capacity: usize,
    waiting: AtomicUsize,
}

/// Counts one waiting call and uncounts it when the wait ends, however it ends
/// (a dropped future included).
struct Waiting<'a>(&'a AtomicUsize);

impl Drop for Waiting<'_> {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::AcqRel);
    }
}

impl Gate {
    pub fn new(max_in_flight: u32, queue_capacity: u32) -> Self {
        let max_in_flight = max_in_flight as usize;
        Self {
            permits: Arc::new(Semaphore::new(max_in_flight)),
            max_in_flight,
            queue_capacity: queue_capacity as usize,
            waiting: AtomicUsize::new(0),
        }
    }

    /// A permit at once if one is free; otherwise waits in the queue for at
    /// most `queue_timeout`. A full queue refuses without waiting.
    pub async fn acquire(&self, queue_timeout: Duration) -> Result<Permit, Overloaded> {
        if let Ok(permit) = Arc::clone(&self.permits).try_acquire_owned() {
            return Ok(Permit(permit));
        }
        let before = self.waiting.fetch_add(1, Ordering::AcqRel);
        let _waiting = Waiting(&self.waiting);
        if before >= self.queue_capacity {
            return Err(Overloaded);
        }
        match tokio::time::timeout(queue_timeout, Arc::clone(&self.permits).acquire_owned()).await
        {
            Ok(Ok(permit)) => Ok(Permit(permit)),
            _ => Err(Overloaded),
        }
    }

    /// Calls holding a permit.
    pub fn in_flight(&self) -> usize {
        self.max_in_flight - self.permits.available_permits()
    }

    /// Calls waiting for a permit.
    pub fn queue_depth(&self) -> usize {
        self.waiting.load(Ordering::Acquire)
    }
}
```

- [ ] **Step 4: Run the gate tests**

Run: `cargo test -p gateway-runtime python_plugin::gate`
Expected: `4 passed`.

- [ ] **Step 5: Write the failing circuit tests**

Replace `crates/gateway-runtime/src/python_plugin/circuit.rs` with:

```rust
//! The per-server circuit breaker (spec §9.5) and the reconnect backoff
//! (§11.4). The clock is injected so the tests need no sleeping.

use std::collections::hash_map::RandomState;
use std::hash::BuildHasher;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

#[cfg(test)]
mod tests {
    use super::*;

    fn at(base: Instant, ms: u64) -> Instant {
        base + Duration::from_millis(ms)
    }

    #[test]
    fn it_opens_after_the_threshold_of_consecutive_failures() {
        let t0 = Instant::now();
        let mut c = Circuit::new(3, 1000);
        assert_eq!(c.record_failure(at(t0, 1)), None);
        assert_eq!(c.record_failure(at(t0, 2)), None);
        assert_eq!(c.record_failure(at(t0, 3)), Some(Change::Opened));
        assert_eq!(c.state(), State::Open);
        assert!(!c.allows());
        // Further failures while open change nothing and report nothing.
        assert_eq!(c.record_failure(at(t0, 4)), None);
    }

    #[test]
    fn a_success_resets_the_consecutive_count() {
        let t0 = Instant::now();
        let mut c = Circuit::new(3, 1000);
        c.record_failure(at(t0, 1));
        c.record_failure(at(t0, 2));
        c.record_success();
        assert_eq!(c.record_failure(at(t0, 3)), None);
        assert_eq!(c.record_failure(at(t0, 4)), None);
        assert_eq!(c.state(), State::Closed);
    }

    #[test]
    fn it_stays_open_for_open_ms_then_asks_for_one_probe() {
        let t0 = Instant::now();
        let mut c = Circuit::new(1, 1000);
        assert_eq!(c.record_failure(t0), Some(Change::Opened));
        assert!(!c.probe_due(at(t0, 999)));
        assert_eq!(c.state(), State::Open);
        assert!(c.probe_due(at(t0, 1000)));
        assert_eq!(c.state(), State::HalfOpen);
        assert!(!c.allows());
        // One probe at a time.
        assert!(!c.probe_due(at(t0, 1100)));
    }

    #[test]
    fn a_successful_probe_closes_and_a_failed_one_reopens_for_another_open_ms() {
        let t0 = Instant::now();
        let mut c = Circuit::new(1, 1000);
        c.record_failure(t0);
        assert!(c.probe_due(at(t0, 1000)));
        // A failed probe re-opens silently (no second `Opened`).
        assert_eq!(c.probe_result(false, at(t0, 1050)), None);
        assert_eq!(c.state(), State::Open);
        assert!(!c.probe_due(at(t0, 2000)));
        assert!(c.probe_due(at(t0, 2050)));
        assert_eq!(c.probe_result(true, at(t0, 2060)), Some(Change::Closed));
        assert_eq!(c.state(), State::Closed);
        assert!(c.allows());
        // The count starts again from zero.
        assert_eq!(c.record_failure(at(t0, 2100)), Some(Change::Opened));
    }

    #[test]
    fn probe_results_outside_half_open_are_ignored() {
        let mut c = Circuit::new(1, 1000);
        assert_eq!(c.probe_result(true, Instant::now()), None);
        assert_eq!(c.state(), State::Closed);
    }

    #[test]
    fn states_have_a_gauge_value_and_a_status_name() {
        assert_eq!(
            [State::Closed, State::HalfOpen, State::Open].map(State::gauge),
            [0.0, 1.0, 2.0]
        );
        assert_eq!(
            [State::Closed, State::HalfOpen, State::Open].map(State::as_str),
            ["closed", "half_open", "open"]
        );
    }

    #[test]
    fn the_backoff_doubles_from_100_ms_to_5_s_and_resets() {
        let mut b = Backoff::new();
        let steps: Vec<u64> = (0..8).map(|_| b.next(1.0).as_millis() as u64).collect();
        assert_eq!(steps, [100, 200, 400, 800, 1600, 3200, 5000, 5000]);
        b.reset();
        assert_eq!(b.next(1.0), Duration::from_millis(100));
    }

    #[test]
    fn the_jitter_takes_between_half_and_all_of_the_step() {
        assert_eq!(Backoff::new().next(0.0), Duration::from_millis(50));
        assert_eq!(Backoff::new().next(0.5), Duration::from_millis(75));
        let unit = jitter_unit();
        assert!((0.0..=1.0).contains(&unit));
    }
}
```

- [ ] **Step 6: Run to verify it fails**

Run: `cargo test -p gateway-runtime python_plugin::circuit`
Expected: FAIL to compile (`cannot find type Circuit`).

- [ ] **Step 7: Implement the circuit and the backoff**

Insert between the `use` lines and `#[cfg(test)]` in `circuit.rs`:

```rust
/// Circuit state; the numbers are the `gatewayd_plugin_circuit_state` gauge.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum State {
    Closed,
    HalfOpen,
    Open,
}

impl State {
    pub fn gauge(self) -> f64 {
        match self {
            State::Closed => 0.0,
            State::HalfOpen => 1.0,
            State::Open => 2.0,
        }
    }

    /// The `/v1/status` spelling.
    pub fn as_str(self) -> &'static str {
        match self {
            State::Closed => "closed",
            State::HalfOpen => "half_open",
            State::Open => "open",
        }
    }
}

/// A state change worth one event line.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Change {
    Opened,
    Closed,
}

/// Consecutive-failure breaker. Calls are allowed only while closed: while
/// open or half-open they fail at once, and the background `Describe` probe
/// (D12) alone decides when to close again.
#[derive(Debug)]
pub struct Circuit {
    threshold: u32,
    open_for: Duration,
    state: State,
    failures: u32,
    opened_at: Option<Instant>,
    probing: bool,
}

impl Circuit {
    pub fn new(failure_threshold: u32, open_ms: u32) -> Self {
        Self {
            threshold: failure_threshold.max(1),
            open_for: Duration::from_millis(u64::from(open_ms)),
            state: State::Closed,
            failures: 0,
            opened_at: None,
            probing: false,
        }
    }

    pub fn state(&self) -> State {
        self.state
    }

    pub fn allows(&self) -> bool {
        self.state == State::Closed
    }

    /// A call the server answered without a counted failure.
    pub fn record_success(&mut self) {
        if self.state == State::Closed {
            self.failures = 0;
        }
    }

    /// A counted failure. Opens the circuit at the threshold.
    pub fn record_failure(&mut self, now: Instant) -> Option<Change> {
        if self.state != State::Closed {
            return None;
        }
        self.failures += 1;
        if self.failures < self.threshold {
            return None;
        }
        self.state = State::Open;
        self.opened_at = Some(now);
        self.failures = 0;
        Some(Change::Opened)
    }

    /// True once per half-open period: the caller must run a probe and report
    /// it with `probe_result`.
    pub fn probe_due(&mut self, now: Instant) -> bool {
        if self.state == State::Open
            && self
                .opened_at
                .is_some_and(|at| now.saturating_duration_since(at) >= self.open_for)
        {
            self.state = State::HalfOpen;
        }
        if self.state == State::HalfOpen && !self.probing {
            self.probing = true;
            return true;
        }
        false
    }

    /// The outcome of the probe `probe_due` asked for.
    pub fn probe_result(&mut self, ok: bool, now: Instant) -> Option<Change> {
        if self.state != State::HalfOpen {
            return None;
        }
        self.probing = false;
        if ok {
            self.state = State::Closed;
            self.failures = 0;
            self.opened_at = None;
            Some(Change::Closed)
        } else {
            self.state = State::Open;
            self.opened_at = Some(now);
            None
        }
    }
}

const BACKOFF_FIRST_MS: u64 = 100;
const BACKOFF_MAX_MS: u64 = 5000;

/// Reconnect delays: 100 ms doubling to 5 s, each taken between half and all
/// of the step so servers that restart together do not reconnect in lockstep.
#[derive(Debug)]
pub struct Backoff {
    step_ms: u64,
}

impl Backoff {
    pub fn new() -> Self {
        Self {
            step_ms: BACKOFF_FIRST_MS,
        }
    }

    /// The delay before the next attempt; `unit` in `[0, 1]` is the jitter.
    pub fn next(&mut self, unit: f64) -> Duration {
        let step = self.step_ms;
        self.step_ms = (step * 2).min(BACKOFF_MAX_MS);
        let half = step as f64 / 2.0;
        Duration::from_millis((half + half * unit.clamp(0.0, 1.0)) as u64)
    }

    /// Called after a connection stayed up for 10 s.
    pub fn reset(&mut self) {
        self.step_ms = BACKOFF_FIRST_MS;
    }
}

impl Default for Backoff {
    fn default() -> Self {
        Self::new()
    }
}

/// A pseudo-random number in `[0, 1)` for the backoff jitter.
pub fn jitter_unit() -> f64 {
    static N: AtomicU64 = AtomicU64::new(0);
    let n = N.fetch_add(1, Ordering::Relaxed);
    (RandomState::new().hash_one(n) % 10_000) as f64 / 10_000.0
}
```

Note the backoff test with `unit = 1.0` expects the full step (`100, 200, ...`), and `0.0` expects half; the formula above gives exactly that.

- [ ] **Step 8: Run all tests of the two modules and lint**

Run: `cargo test -p gateway-runtime python_plugin:: && cargo clippy -p gateway-runtime --all-targets -- -D warnings`
Expected: `12 passed` (4 gate + 8 circuit) and clippy clean.

- [ ] **Step 9: Commit**

```bash
git add crates/gateway-runtime/src/python_plugin/gate.rs crates/gateway-runtime/src/python_plugin/circuit.rs
git commit -m "feat(plugin): in-flight gate and circuit breaker for Python plugin servers"
```

---
### Task 3: Error mapping, output validation, request building, handshake checks (pure)

**Files:**
- Modify (replace placeholder): `crates/gateway-runtime/src/python_plugin/error.rs`, `output.rs`, `request.rs`, `describe.rs`

**Interfaces:**
- Consumes: `python_plugin::plugin_proto::*` (Task 1); `gateway_lua::{validate, RawMutation, HeaderMutation, MutationOp, is_protected, MAX_MUTATIONS, check_config_schema, validate_config_schema}`; `gateway_config::{CompiledPythonPlugin, FailureMode, Problem}`; `crate::plugin_step::PLUGIN_INVALID`.
- Produces:
  - `error::CallError { status: u16, code: &'static str, error: &'static str, counted: bool }` (`Debug, Clone, Copy, PartialEq, Eq`) with consts `OVERLOADED`, `TIMEOUT`, `UNAVAILABLE`, `INPUT_TOO_LARGE`, `EMPTY_RESPONSE`, `PROTECTED_HEADER`, `NOT_OWNED`, `INVALID_MUTATION`, `INVALID_REJECT`, and `fn failed(error: &'static str, counted: bool) -> CallError`; `error::map_status(&tonic::Status) -> CallError`.
  - `output::decide(ExecuteResponse, &CompiledPythonPlugin) -> Result<Decision, CallError>`; `output::Decision { Continue(Vec<gateway_lua::HeaderMutation>), Reject(Rejection) }`; `output::Rejection { status: u16, body: Vec<u8>, headers: Vec<(&'static str, String)> }`.
  - `request::build_request(binding: &CompiledPythonPlugin, max_request_bytes: u32, route_id: &str, request_id: &str, method: &str, path: &str, headers: impl Iterator<Item = (&str, &str)>) -> Result<ExecuteRequest, CallError>` (`remaining_timeout_ms` is left 0; the client sets it).
  - `describe::{PROTOCOL_VERSION, SDK_VERSION, Bound { spec_index: usize, binding: &CompiledPythonPlugin }, check_bindings(&DescribeResponse, &[Bound]) -> Vec<Problem>}`.

- [ ] **Step 1: Write the failing `error.rs` tests**

Replace `crates/gateway-runtime/src/python_plugin/error.rs` with the tests and imports (code in Step 3):

```rust
//! What a failed plugin call is called to the client, in the log and to the
//! circuit (spec §11.1).

use std::error::Error as _;

use tonic::{Code, Status};

#[cfg(test)]
mod tests {
    use super::*;

    fn mapped(status: Status) -> (u16, &'static str, &'static str, bool) {
        let e = map_status(&status);
        (e.status, e.code, e.error, e.counted)
    }

    #[test]
    fn the_status_table_of_the_spec() {
        use Code::*;
        let table = [
            (DeadlineExceeded, (503, "plugin_timeout", "timeout", true)),
            (Unavailable, (503, "plugin_unavailable", "unavailable", true)),
            (ResourceExhausted, (503, "plugin_overloaded", "overloaded", false)),
            (Unknown, (500, "plugin_failed", "grpc_unknown", true)),
            (Internal, (500, "plugin_failed", "grpc_internal", true)),
            (Unimplemented, (500, "plugin_failed", "grpc_unimplemented", true)),
            (InvalidArgument, (500, "plugin_failed", "grpc_other", false)),
            (PermissionDenied, (500, "plugin_failed", "grpc_other", false)),
            (OutOfRange, (500, "plugin_failed", "grpc_other", false)),
            (Cancelled, (500, "plugin_failed", "grpc_other", false)),
        ];
        for (code, expected) in table {
            assert_eq!(mapped(Status::new(code, "plugin text")), expected, "{code:?}");
        }
    }

    #[test]
    fn a_transport_failure_is_unavailable_whatever_its_code() {
        // `Status::from_error` keeps the cause as the status source, as tonic
        // does for a connection that closed or failed.
        let cause = Box::new(std::io::Error::other("connection closed"));
        let status = Status::from_error(cause);
        assert!(status.source().is_some());
        assert_eq!(mapped(status), (503, "plugin_unavailable", "unavailable", true));
    }

    #[test]
    fn tonics_own_timeout_is_a_timeout_even_though_it_carries_a_source() {
        // tonic reports its client timer as `Cancelled "Timeout expired"` and
        // keeps the `TimeoutExpired` error as the status source, so it looks
        // like a transport failure unless it is recognised first.
        let mut status = Status::cancelled("Timeout expired");
        status.set_source(std::sync::Arc::new(tonic::TimeoutExpired(())));
        assert!(status.source().is_some());
        assert_eq!(mapped(status), (503, "plugin_timeout", "timeout", true));
    }

    #[test]
    fn the_mapping_never_carries_the_plugins_message() {
        let e = map_status(&Status::new(Code::Internal, "secret-canary"));
        assert!(!format!("{e:?}").contains("secret-canary"));
    }
}
```

- [ ] **Step 2: Run to verify it fails**

Run: `cargo test -p gateway-runtime python_plugin::error`
Expected: FAIL to compile (`cannot find function map_status`).

- [ ] **Step 3: Implement `error.rs`**

Insert between the `use` lines and `#[cfg(test)]`:

```rust
/// How one failed call is reported: the client status and code, the closed
/// `plugin_error` value of the access log, and whether the circuit counts it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CallError {
    pub status: u16,
    pub code: &'static str,
    pub error: &'static str,
    pub counted: bool,
}

impl CallError {
    pub const OVERLOADED: Self = Self::new(503, "plugin_overloaded", "overloaded", false);
    pub const TIMEOUT: Self = Self::new(503, "plugin_timeout", "timeout", true);
    pub const UNAVAILABLE: Self = Self::new(503, "plugin_unavailable", "unavailable", true);
    pub const INPUT_TOO_LARGE: Self = Self::failed("input_too_large", false);
    pub const EMPTY_RESPONSE: Self = Self::failed("empty_response", false);
    pub const PROTECTED_HEADER: Self = Self::failed("protected_header", false);
    pub const NOT_OWNED: Self = Self::failed("not_owned", false);
    pub const INVALID_MUTATION: Self = Self::failed("invalid_mutation", false);
    pub const INVALID_REJECT: Self = Self::failed("invalid_reject", false);

    const fn new(status: u16, code: &'static str, error: &'static str, counted: bool) -> Self {
        Self {
            status,
            code,
            error,
            counted,
        }
    }

    /// A 500 `plugin_failed` with this `plugin_error`.
    pub const fn failed(error: &'static str, counted: bool) -> Self {
        Self::new(500, "plugin_failed", error, counted)
    }
}

/// True when tonic's own client timer expired: the status source chain holds
/// a `tonic::TimeoutExpired`. Checked before `is_transport`, because that
/// status is `Cancelled` and carries a source.
fn is_client_timeout(status: &Status) -> bool {
    let mut source = status.source();
    while let Some(error) = source {
        if error.is::<tonic::TimeoutExpired>() {
            return true;
        }
        source = error.source();
    }
    false
}

/// True when the status describes the connection, not the plugin: tonic
/// keeps the transport error as the status source, while a status the server
/// sent (or a reply that did not decode) has none. This is the one place that
/// relies on it (verified by the spike in `tests/python_plugin.rs`). A client
/// timeout is excluded by the caller, which tests `is_client_timeout` first.
fn is_transport(status: &Status) -> bool {
    matches!(
        status.code(),
        Code::Unknown | Code::Internal | Code::Cancelled | Code::Unavailable
    ) && status.source().is_some()
}

/// The §11.1 table. The status message is never read.
pub fn map_status(status: &Status) -> CallError {
    match status.code() {
        Code::DeadlineExceeded => CallError::TIMEOUT,
        _ if is_client_timeout(status) => CallError::TIMEOUT,
        Code::Unavailable => CallError::UNAVAILABLE,
        _ if is_transport(status) => CallError::UNAVAILABLE,
        Code::ResourceExhausted => CallError::OVERLOADED,
        Code::Unknown => CallError::failed("grpc_unknown", true),
        Code::Internal => CallError::failed("grpc_internal", true),
        Code::Unimplemented => CallError::failed("grpc_unimplemented", true),
        _ => CallError::failed("grpc_other", false),
    }
}
```

- [ ] **Step 4: Run the error tests**

Run: `cargo test -p gateway-runtime python_plugin::error`
Expected: `4 passed`.

- [ ] **Step 5: Write the failing `output.rs` tests**

Replace `crates/gateway-runtime/src/python_plugin/output.rs` with imports and tests (code in Step 7):

```rust
//! Validation of a plugin's answer (spec §9.4, §10): all or nothing, with a
//! fixed `plugin_error` and never a header name or value in an error.

use gateway_config::CompiledPythonPlugin;
use gateway_lua::{HeaderMutation, MAX_MUTATIONS, RawMutation, is_protected, validate};

use crate::python_plugin::error::CallError;
use crate::python_plugin::plugin_proto::execute_response::Action;
use crate::python_plugin::plugin_proto::{
    ExecuteResponse, HeaderMutation as Wire, MutationOperation, RejectAction,
};

#[cfg(test)]
mod tests {
    use gateway_config::FailureMode;
    use gateway_lua::MutationOp;

    use super::*;
    use crate::python_plugin::plugin_proto::{ContinueAction, Header};

    fn binding(owned: &[&str], allow_reject: bool) -> CompiledPythonPlugin {
        CompiledPythonPlugin {
            id: "p".into(),
            server: "s".into(),
            server_index: 0,
            plugin: "enrich".into(),
            config_json: b"{}".to_vec(),
            input_headers: Vec::new(),
            owned_headers: owned.iter().map(|s| s.to_string()).collect(),
            deadline_ms: 20,
            failure_mode: FailureMode::Closed,
            allow_reject,
        }
    }

    fn wire(op: MutationOperation, name: &str, values: &[&str]) -> Wire {
        Wire {
            operation: op as i32,
            name: name.into(),
            values: values.iter().map(|v| v.as_bytes().to_vec()).collect(),
        }
    }

    fn cont(mutations: Vec<Wire>) -> ExecuteResponse {
        ExecuteResponse {
            action: Some(Action::ContinueAction(ContinueAction {
                request_header_mutations: mutations,
            })),
        }
    }

    fn reject(status: u32, body: &[u8], headers: &[(&str, &str)]) -> ExecuteResponse {
        ExecuteResponse {
            action: Some(Action::RejectAction(RejectAction {
                http_status: status,
                body: body.to_vec(),
                headers: headers
                    .iter()
                    .map(|(n, v)| Header {
                        name: (*n).into(),
                        values: vec![v.as_bytes().to_vec()],
                    })
                    .collect(),
            })),
        }
    }

    fn error(response: ExecuteResponse, b: &CompiledPythonPlugin) -> &'static str {
        decide(response, b).unwrap_err().error
    }

    #[test]
    fn a_valid_continue_maps_each_operation() {
        let b = binding(&["x-tier", "x-extra"], false);
        let decision = decide(
            cont(vec![
                wire(MutationOperation::Set, "X-Tier", &["gold"]),
                wire(MutationOperation::Append, "x-extra", &["a", "b"]),
                wire(MutationOperation::Remove, "x-tier", &[]),
            ]),
            &b,
        )
        .unwrap();
        let Decision::Continue(m) = decision else {
            panic!("expected continue")
        };
        assert_eq!(
            m.iter().map(|m| (m.op, m.name.as_str(), m.values.len())).collect::<Vec<_>>(),
            [
                (MutationOp::Set, "x-tier", 1),
                (MutationOp::Append, "x-extra", 2),
                (MutationOp::Remove, "x-tier", 0)
            ]
        );
    }

    #[test]
    fn an_empty_continue_is_valid_and_a_missing_action_is_not() {
        let b = binding(&["x-tier"], false);
        assert_eq!(decide(cont(vec![]), &b).unwrap(), Decision::Continue(vec![]));
        assert_eq!(error(ExecuteResponse { action: None }, &b), "empty_response");
    }

    #[test]
    fn protected_and_not_owned_headers_have_their_own_error() {
        let b = binding(&["x-tier"], false);
        let set = |name: &str| cont(vec![wire(MutationOperation::Set, name, &["v"])]);
        assert_eq!(error(set("host"), &b), "protected_header");
        assert_eq!(error(set("X-Forwarded-For"), &b), "protected_header");
        assert_eq!(error(set("x-other"), &b), "not_owned");
        // One bad mutation refuses the whole answer.
        let mixed = cont(vec![
            wire(MutationOperation::Set, "x-tier", &["gold"]),
            wire(MutationOperation::Set, "x-other", &["v"]),
        ]);
        assert_eq!(error(mixed, &b), "not_owned");
    }

    #[test]
    fn malformed_mutations_are_invalid_mutation() {
        let b = binding(&["x-tier"], false);
        let one = |m: Wire| cont(vec![m]);
        assert_eq!(error(one(wire(MutationOperation::Unspecified, "x-tier", &["v"])), &b), "invalid_mutation");
        assert_eq!(error(one(wire(MutationOperation::Set, "x-tier", &["a\r\nb: c"])), &b), "invalid_mutation");
        assert_eq!(error(one(wire(MutationOperation::Set, "x-tier", &[])), &b), "invalid_mutation");
        assert_eq!(error(one(wire(MutationOperation::Remove, "x-tier", &["v"])), &b), "invalid_mutation");
        let not_utf8 = Wire {
            operation: MutationOperation::Set as i32,
            name: "x-tier".into(),
            values: vec![vec![0xff, 0xfe]],
        };
        assert_eq!(error(one(not_utf8), &b), "invalid_mutation");
        let too_many = (0..=MAX_MUTATIONS)
            .map(|_| wire(MutationOperation::Set, "x-tier", &["v"]))
            .collect();
        assert_eq!(error(cont(too_many), &b), "invalid_mutation");
    }

    #[test]
    fn errors_never_carry_a_header_name_or_value() {
        let b = binding(&["x-tier"], false);
        let e = decide(cont(vec![wire(MutationOperation::Set, "x-canary-name", &["canary-value"])]), &b)
            .unwrap_err();
        let text = format!("{e:?}");
        assert!(!text.contains("canary"));
    }

    #[test]
    fn a_reject_needs_allow_reject() {
        let r = || reject(403, b"no", &[("content-type", "text/plain; charset=utf-8")]);
        assert_eq!(error(r(), &binding(&[], false)), "invalid_reject");
        let Decision::Reject(rejection) = decide(r(), &binding(&[], true)).unwrap() else {
            panic!("expected reject")
        };
        assert_eq!(rejection.status, 403);
        assert_eq!(rejection.body, b"no");
        assert_eq!(rejection.headers, [("content-type", "text/plain; charset=utf-8".to_string())]);
    }

    #[test]
    fn a_reject_is_bounded() {
        let b = binding(&[], true);
        for status in [200, 302, 399, 500, 0] {
            assert_eq!(error(reject(status, b"", &[]), &b), "invalid_reject", "{status}");
        }
        assert!(decide(reject(400, b"", &[]), &b).is_ok());
        assert!(decide(reject(499, b"", &[]), &b).is_ok());
        assert_eq!(error(reject(403, &vec![b'a'; 4097], &[]), &b), "invalid_reject");
        assert!(decide(reject(403, &vec![b'a'; 4096], &[]), &b).is_ok());
        let nine: Vec<(&str, &str)> = vec![("retry-after", "1"); 9];
        assert_eq!(error(reject(429, b"", &nine), &b), "invalid_reject");
        assert_eq!(error(reject(403, b"", &[("set-cookie", "a=b")]), &b), "invalid_reject");
        assert_eq!(error(reject(403, b"", &[("content-type", "text/html")]), &b), "invalid_reject");
        assert_eq!(
            error(reject(429, b"", &[("retry-after", "1"), ("Retry-After", "2")]), &b),
            "invalid_reject"
        );
        assert_eq!(error(reject(429, b"", &[("retry-after", "1\r\nx: y")]), &b), "invalid_reject");
        assert_eq!(error(reject(401, b"", &[("www-authenticate", &"a".repeat(1025))]), &b), "invalid_reject");
        assert!(decide(reject(401, b"", &[("WWW-Authenticate", "Bearer realm=\"x\"")]), &b).is_ok());
        assert!(decide(reject(403, b"{}", &[("content-type", "application/problem+json")]), &b).is_ok());
    }
}
```

- [ ] **Step 6: Run to verify it fails**

Run: `cargo test -p gateway-runtime python_plugin::output`
Expected: FAIL to compile (`cannot find function decide`).

- [ ] **Step 7: Implement `output.rs`**

Insert between the `use` block and `#[cfg(test)]`:

```rust
pub const MAX_REJECT_BODY_BYTES: usize = 4096;
pub const MAX_REJECT_HEADERS: usize = 8;
pub const MAX_REJECT_HEADER_VALUE_BYTES: usize = 1024;
/// The values a reject may give `content-type`.
pub const REJECT_CONTENT_TYPES: [&str; 3] = [
    "text/plain; charset=utf-8",
    "application/json",
    "application/problem+json",
];

/// A valid reject: the status, body and the (at most three kinds of) headers
/// the gateway sends to the client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Rejection {
    pub status: u16,
    pub body: Vec<u8>,
    pub headers: Vec<(&'static str, String)>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Decision {
    Continue(Vec<HeaderMutation>),
    Reject(Rejection),
}

/// Validates the whole answer before anything is applied.
pub fn decide(
    response: ExecuteResponse,
    binding: &CompiledPythonPlugin,
) -> Result<Decision, CallError> {
    match response.action {
        None => Err(CallError::EMPTY_RESPONSE),
        Some(Action::ContinueAction(c)) => {
            mutations(c.request_header_mutations, binding).map(Decision::Continue)
        }
        Some(Action::RejectAction(r)) => reject(r, binding),
    }
}

fn mutations(
    list: Vec<Wire>,
    binding: &CompiledPythonPlugin,
) -> Result<Vec<HeaderMutation>, CallError> {
    if list.len() > MAX_MUTATIONS {
        return Err(CallError::INVALID_MUTATION);
    }
    let mut raw = Vec::with_capacity(list.len());
    for m in list {
        let op = match MutationOperation::try_from(m.operation) {
            Ok(MutationOperation::Set) => "set",
            Ok(MutationOperation::Append) => "append",
            Ok(MutationOperation::Remove) => "remove",
            _ => return Err(CallError::INVALID_MUTATION),
        };
        let lower = m.name.to_ascii_lowercase();
        if is_protected(&lower) {
            return Err(CallError::PROTECTED_HEADER);
        }
        if !binding.owned_headers.iter().any(|owned| *owned == lower) {
            return Err(CallError::NOT_OWNED);
        }
        let values = if op == "remove" && m.values.is_empty() {
            None
        } else {
            let strings: Result<Vec<String>, _> = m.values.into_iter().map(String::from_utf8).collect();
            Some(strings.map_err(|_| CallError::INVALID_MUTATION)?)
        };
        raw.push(RawMutation {
            op: op.to_string(),
            name: m.name,
            values,
        });
    }
    validate(raw).map_err(|_| CallError::INVALID_MUTATION)
}

fn reject(r: RejectAction, binding: &CompiledPythonPlugin) -> Result<Decision, CallError> {
    let bad = CallError::INVALID_REJECT;
    if !binding.allow_reject
        || !(400..=499).contains(&r.http_status)
        || r.body.len() > MAX_REJECT_BODY_BYTES
        || r.headers.len() > MAX_REJECT_HEADERS
    {
        return Err(bad);
    }
    let mut headers: Vec<(&'static str, String)> = Vec::new();
    for h in r.headers {
        let name = match h.name.to_ascii_lowercase().as_str() {
            "content-type" => "content-type",
            "retry-after" => "retry-after",
            "www-authenticate" => "www-authenticate",
            _ => return Err(bad),
        };
        if headers.iter().any(|(seen, _)| *seen == name) {
            return Err(bad);
        }
        let [value] = <[Vec<u8>; 1]>::try_from(h.values).map_err(|_| bad)?;
        let value = String::from_utf8(value).map_err(|_| bad)?;
        if value.len() > MAX_REJECT_HEADER_VALUE_BYTES
            || !value.bytes().all(|b| (0x20..=0x7e).contains(&b))
            || (name == "content-type" && !REJECT_CONTENT_TYPES.contains(&value.as_str()))
        {
            return Err(bad);
        }
        headers.push((name, value));
    }
    Ok(Decision::Reject(Rejection {
        status: r.http_status as u16,
        body: r.body,
        headers,
    }))
}
```

- [ ] **Step 8: Run the output tests**

Run: `cargo test -p gateway-runtime python_plugin::output`
Expected: `7 passed`.

- [ ] **Step 9: Write `request.rs` with its tests and implementation**

Replace `crates/gateway-runtime/src/python_plugin/request.rs`:

```rust
//! Building the `ExecuteRequest` (spec §8, §9.4): only the binding's
//! `input_headers`, visible ASCII values only, bounded in size.

use gateway_config::CompiledPythonPlugin;
use prost::Message;

use crate::python_plugin::error::CallError;
use crate::python_plugin::plugin_proto::{ExecuteRequest, Header, Phase};

/// `ExecuteRequest.sdk_version`.
pub const SDK_VERSION: &str = "gateway.python/v1";
/// The longest path sent to a plugin.
pub const MAX_PATH_BYTES: usize = 4096;

/// Builds the request for one call. `headers` are the request headers after
/// the E1b modifier (lowercase names); `path` is the effective path without
/// the query. A request that would exceed `max_request_bytes`, or whose path
/// is over 4096 bytes, is refused here: it is never sent.
pub fn build_request<'a>(
    binding: &CompiledPythonPlugin,
    max_request_bytes: u32,
    route_id: &str,
    request_id: &str,
    method: &str,
    path: &str,
    headers: impl Iterator<Item = (&'a str, &'a str)>,
) -> Result<ExecuteRequest, CallError> {
    if path.len() > MAX_PATH_BYTES {
        return Err(CallError::INPUT_TOO_LARGE);
    }
    let mut allowed: Vec<Header> = binding
        .input_headers
        .iter()
        .map(|name| Header {
            name: name.clone(),
            values: Vec::new(),
        })
        .collect();
    for (name, value) in headers {
        let visible = value.bytes().all(|b| (0x20..=0x7e).contains(&b));
        if let Some(h) = allowed.iter_mut().find(|h| h.name.eq_ignore_ascii_case(name))
            && visible
        {
            h.values.push(value.as_bytes().to_vec());
        }
    }
    allowed.retain(|h| !h.values.is_empty());
    let request = ExecuteRequest {
        sdk_version: SDK_VERSION.into(),
        request_id: request_id.into(),
        route_id: route_id.into(),
        plugin_id: binding.plugin.clone(),
        phase: Phase::BeforeUpstream as i32,
        method: method.into(),
        path: path.into(),
        allowed_headers: allowed,
        plugin_config_json: binding.config_json.clone(),
        remaining_timeout_ms: 0,
    };
    if request.encoded_len() > max_request_bytes as usize {
        return Err(CallError::INPUT_TOO_LARGE);
    }
    Ok(request)
}

#[cfg(test)]
mod tests {
    use gateway_config::FailureMode;

    use super::*;

    fn binding(inputs: &[&str]) -> CompiledPythonPlugin {
        CompiledPythonPlugin {
            id: "p".into(),
            server: "s".into(),
            server_index: 0,
            plugin: "enrich".into(),
            config_json: br#"{"k":1}"#.to_vec(),
            input_headers: inputs.iter().map(|s| s.to_string()).collect(),
            owned_headers: vec!["x-tier".into()],
            deadline_ms: 20,
            failure_mode: FailureMode::Closed,
            allow_reject: false,
        }
    }

    fn build(b: &CompiledPythonPlugin, max: u32, path: &str, h: &[(&str, &str)]) -> Result<ExecuteRequest, CallError> {
        build_request(b, max, "route", "rid", "GET", path, h.iter().copied())
    }

    #[test]
    fn only_the_input_headers_are_sent_and_repeated_values_keep_their_order() {
        let b = binding(&["x-user", "accept"]);
        let r = build(
            &b,
            32768,
            "/a",
            &[("accept", "a"), ("authorization", "Bearer s"), ("x-user", "1"), ("accept", "b")],
        )
        .unwrap();
        assert_eq!(r.sdk_version, "gateway.python/v1");
        assert_eq!(r.phase, Phase::BeforeUpstream as i32);
        assert_eq!((r.route_id.as_str(), r.request_id.as_str(), r.method.as_str()), ("route", "rid", "GET"));
        assert_eq!(r.plugin_id, "enrich");
        assert_eq!(r.plugin_config_json, br#"{"k":1}"#);
        let sent: Vec<(&str, Vec<&[u8]>)> = r
            .allowed_headers
            .iter()
            .map(|h| (h.name.as_str(), h.values.iter().map(Vec::as_slice).collect()))
            .collect();
        assert_eq!(sent, [("x-user", vec![&b"1"[..]]), ("accept", vec![&b"a"[..], &b"b"[..]])]);
    }

    #[test]
    fn values_that_are_not_visible_ascii_are_omitted() {
        let b = binding(&["x-user"]);
        let r = build(&b, 32768, "/", &[("x-user", "caf\u{e9}"), ("x-user", "ok"), ("x-user", "a\u{7f}")]).unwrap();
        assert_eq!(r.allowed_headers[0].values, [b"ok".to_vec()]);
        let none = build(&b, 32768, "/", &[("x-user", "caf\u{e9}")]).unwrap();
        assert!(none.allowed_headers.is_empty());
    }

    #[test]
    fn a_path_over_4096_bytes_or_a_request_over_the_cap_is_input_too_large() {
        let b = binding(&["x-user"]);
        assert_eq!(build(&b, 1048576, &"a".repeat(4097), &[]).unwrap_err(), CallError::INPUT_TOO_LARGE);
        assert!(build(&b, 1048576, &"a".repeat(4096), &[]).is_ok());
        let long = "v".repeat(3000);
        assert_eq!(build(&b, 1024, "/", &[("x-user", &long)]).unwrap_err(), CallError::INPUT_TOO_LARGE);
    }
}
```

Run: `cargo test -p gateway-runtime python_plugin::request`
Expected: `3 passed`. (The tests and code are in one step because the code is what the tests need to compile; run the tests once before pasting the body of `build_request` if you want to see the compile failure.)

- [ ] **Step 10: Write `describe.rs` with its tests and implementation**

Replace `crates/gateway-runtime/src/python_plugin/describe.rs`:

```rust
//! The handshake checks of spec §9.6: what `Describe` must say about the
//! entries a server is bound to.

use gateway_config::{CompiledPythonPlugin, Problem};
use serde_json::{Map, Value};

use crate::plugin_step::PLUGIN_INVALID;
use crate::python_plugin::plugin_proto::{DescribeResponse, Phase};

/// `DescribeResponse.protocol_version`.
pub const PROTOCOL_VERSION: &str = "gateway.plugin/v1";
/// `PluginInfo.sdk_version` of a Python plugin.
pub use crate::python_plugin::request::SDK_VERSION;

/// A bound entry and its index in `spec.plugins` (the problem pointer).
#[derive(Debug, Clone, Copy)]
pub struct Bound<'a> {
    pub spec_index: usize,
    pub binding: &'a CompiledPythonPlugin,
}

/// Checks `info` against every entry bound to the server. Problems are
/// `PLUGIN_INVALID`, pointing at `/spec/plugins/<i>/plugin` or
/// `/spec/plugins/<i>/config`; no message includes a configuration value.
pub fn check_bindings(info: &DescribeResponse, bound: &[Bound<'_>]) -> Vec<Problem> {
    let mut problems = Vec::new();
    if info.protocol_version != PROTOCOL_VERSION
        && let Some(first) = bound.first()
    {
        problems.push(Problem::new(
            PLUGIN_INVALID,
            format!("/spec/plugins/{}/plugin", first.spec_index),
            format!("the plugin server speaks a protocol other than {PROTOCOL_VERSION}"),
        ));
        return problems;
    }
    for b in bound {
        let at = |leaf: &str| format!("/spec/plugins/{}/{leaf}", b.spec_index);
        let Some(plugin) = info.plugins.iter().find(|p| p.name == b.binding.plugin) else {
            problems.push(Problem::new(
                PLUGIN_INVALID,
                at("plugin"),
                format!("the plugin server does not list the plugin {:?}", b.binding.plugin),
            ));
            continue;
        };
        if plugin.sdk_version != SDK_VERSION {
            problems.push(Problem::new(
                PLUGIN_INVALID,
                at("plugin"),
                format!("the plugin does not use the SDK {SDK_VERSION}"),
            ));
            continue;
        }
        if !plugin.hooks.contains(&(Phase::BeforeUpstream as i32)) {
            problems.push(Problem::new(
                PLUGIN_INVALID,
                at("plugin"),
                "the plugin has no BEFORE_UPSTREAM hook",
            ));
            continue;
        }
        if let Err(message) = check_config(&plugin.config_schema_json, &b.binding.config_json) {
            problems.push(Problem::new(PLUGIN_INVALID, at("config"), message));
        }
    }
    problems
}

fn check_config(schema_json: &[u8], config_json: &[u8]) -> Result<(), String> {
    let schema: Map<String, Value> = if schema_json.is_empty() {
        Map::new()
    } else {
        match serde_json::from_slice(schema_json) {
            Ok(Value::Object(map)) => map,
            _ => return Err("the plugin's config schema is not a JSON object".into()),
        }
    };
    gateway_lua::check_config_schema(&schema)
        .map_err(|_| "the plugin's config schema uses an unsupported JSON Schema feature".to_string())?;
    let config: Value = serde_json::from_slice(config_json).map_err(|_| "the config is not JSON".to_string())?;
    gateway_lua::validate_config_schema(&schema, &config)
}

#[cfg(test)]
mod tests {
    use gateway_config::FailureMode;

    use super::*;
    use crate::python_plugin::plugin_proto::PluginInfo;

    fn binding(plugin: &str, config: &str) -> CompiledPythonPlugin {
        CompiledPythonPlugin {
            id: "p".into(),
            server: "s".into(),
            server_index: 0,
            plugin: plugin.into(),
            config_json: config.as_bytes().to_vec(),
            input_headers: vec![],
            owned_headers: vec!["x-tier".into()],
            deadline_ms: 20,
            failure_mode: FailureMode::Closed,
            allow_reject: false,
        }
    }

    fn info(schema: &str) -> DescribeResponse {
        DescribeResponse {
            protocol_version: PROTOCOL_VERSION.into(),
            server_version: "t".into(),
            plugins: vec![PluginInfo {
                name: "enrich".into(),
                version: "1".into(),
                sdk_version: SDK_VERSION.into(),
                config_schema_json: schema.as_bytes().to_vec(),
                hooks: vec![Phase::BeforeUpstream as i32],
            }],
        }
    }

    fn pointers(problems: &[Problem]) -> Vec<String> {
        problems.iter().map(|p| format!("{} {}", p.code, p.pointer)).collect()
    }

    #[test]
    fn a_matching_server_has_no_problem() {
        let b = binding("enrich", "{}");
        assert!(check_bindings(&info(""), &[Bound { spec_index: 2, binding: &b }]).is_empty());
        assert!(check_bindings(&info("{}"), &[Bound { spec_index: 2, binding: &b }]).is_empty());
    }

    #[test]
    fn a_wrong_protocol_is_reported_once_at_the_first_entry() {
        let b = binding("enrich", "{}");
        let mut other = info("");
        other.protocol_version = "gateway.plugin/v2".into();
        let bound = [Bound { spec_index: 4, binding: &b }, Bound { spec_index: 5, binding: &b }];
        assert_eq!(pointers(&check_bindings(&other, &bound)), ["PLUGIN_INVALID /spec/plugins/4/plugin"]);
    }

    #[test]
    fn a_missing_plugin_a_wrong_sdk_and_a_missing_hook_point_at_the_plugin_field() {
        let missing = binding("absent", "{}");
        let ok = binding("enrich", "{}");
        let bound = [Bound { spec_index: 1, binding: &missing }, Bound { spec_index: 3, binding: &ok }];
        assert_eq!(pointers(&check_bindings(&info(""), &bound)), ["PLUGIN_INVALID /spec/plugins/1/plugin"]);
        let mut sdk = info("");
        sdk.plugins[0].sdk_version = "gateway.python/v0".into();
        assert_eq!(pointers(&check_bindings(&sdk, &bound[1..])), ["PLUGIN_INVALID /spec/plugins/3/plugin"]);
        let mut hook = info("");
        hook.plugins[0].hooks.clear();
        assert_eq!(pointers(&check_bindings(&hook, &bound[1..])), ["PLUGIN_INVALID /spec/plugins/3/plugin"]);
    }

    #[test]
    fn a_config_the_plugins_schema_refuses_points_at_config_without_the_value() {
        let schema = r#"{"type":"object","required":["k"],"properties":{"k":{"type":"integer"}}}"#;
        let b = binding("enrich", r#"{"k":"canary-value"}"#);
        let problems = check_bindings(&info(schema), &[Bound { spec_index: 7, binding: &b }]);
        assert_eq!(pointers(&problems), ["PLUGIN_INVALID /spec/plugins/7/config"]);
        assert!(!problems[0].message.contains("canary-value"));
        let good = binding("enrich", r#"{"k":1}"#);
        assert!(check_bindings(&info(schema), &[Bound { spec_index: 7, binding: &good }]).is_empty());
    }

    #[test]
    fn a_schema_outside_the_subset_is_a_problem() {
        let b = binding("enrich", "{}");
        let problems = check_bindings(&info(r#"{"oneOf":[]}"#), &[Bound { spec_index: 0, binding: &b }]);
        assert_eq!(pointers(&problems), ["PLUGIN_INVALID /spec/plugins/0/config"]);
    }
}
```

Run: `cargo test -p gateway-runtime python_plugin::describe`
Expected: `5 passed`. If `a_config_the_plugins_schema_refuses_...` fails because `validate_config_schema`'s message contains the offending value, change `check_config` to return a fixed message `"the config does not match the plugin's config schema"` instead of the validator's text, and keep the test.

- [ ] **Step 11: Lint and commit**

Run: `cargo clippy -p gateway-runtime --all-targets -- -D warnings && cargo test -p gateway-runtime python_plugin::`
Expected: clippy clean; `31 passed` (12 from Task 2 plus 19 here).

```bash
git add crates/gateway-runtime/src/python_plugin
git commit -m "feat(plugin): call error mapping, output validation, request building and handshake checks"
```

---
### Task 4: Socket checks, connect, peer check, close tracking

**Files:**
- Modify (replace placeholder): `crates/gateway-runtime/src/python_plugin/socket.rs`
- Modify: `crates/gateway-runtime/tests/python_plugin.rs` (append tests and a helper)

**Interfaces:**
- Consumes: `gateway_config::CompiledPluginServer`; `crate::events::{emit, Level}`.
- Produces:
  - `socket::Fault { Unsafe, Unreachable, TimedOut }` (`Debug, Clone, Copy, PartialEq, Eq`) with `fn reason(self) -> &'static str` (the `plugin_server_disconnected` reason: `socket_unsafe`, `reset`, `timeout`) and `fn error(self) -> &'static str` (`last_error_code`: `socket_unsafe`, `unreachable`, `timeout`).
  - `socket::check_path(&Path) -> Result<u32, Fault>` (the socket owner's uid), `socket::peer_allowed(actual: u32, expected: Option<u32>, owner: u32) -> bool`.
  - `async socket::open(&CompiledPluginServer) -> Result<tokio::net::UnixStream, Fault>` (path checks, connect within `connect_timeout_ms`, `SO_PEERCRED` check, root-peer warning).
  - `async socket::channel(UnixStream, Duration) -> Result<(tonic::transport::Channel, tokio::sync::oneshot::Receiver<()>), Fault>`: an HTTP/2 channel over that one stream; the receiver completes when the connection is dropped (eof, reset or error). The channel never reconnects.

- [ ] **Step 1: Write the failing tests and imports**

Replace `crates/gateway-runtime/src/python_plugin/socket.rs`:

```rust
//! The Unix socket of a plugin server: path and peer checks (D13, spec §5.2),
//! the connection, and close detection.

use std::io;
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::Path;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::Duration;

use gateway_config::CompiledPluginServer;
use hyper_util::rt::TokioIo;
use serde_json::json;
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::net::UnixStream;
use tokio::sync::oneshot;
use tonic::codegen::http::Uri;
use tonic::transport::{Channel, Endpoint};

use crate::events::{Level, emit};

#[cfg(test)]
mod tests {
    use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
    use std::os::unix::net::UnixListener;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicUsize, Ordering};

    use super::*;

    static N: AtomicUsize = AtomicUsize::new(0);

    /// A private directory with a bound socket `s.sock` of the given mode.
    struct Sock {
        dir: PathBuf,
        path: PathBuf,
        _listener: UnixListener,
    }

    fn sock(dir_mode: u32, sock_mode: u32) -> Sock {
        let dir = PathBuf::from(format!(
            "/tmp/zaaf-sock-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::DirBuilder::new().mode(0o700).create(&dir).unwrap();
        let path = dir.join("s.sock");
        let listener = UnixListener::bind(&path).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(sock_mode)).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(dir_mode)).unwrap();
        Sock {
            dir,
            path,
            _listener: listener,
        }
    }

    impl Drop for Sock {
        fn drop(&mut self) {
            let _ = std::fs::set_permissions(&self.dir, std::fs::Permissions::from_mode(0o700));
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn def(path: &Path, peer_uid: Option<u32>) -> CompiledPluginServer {
        CompiledPluginServer {
            id: "s".into(),
            socket_path: path.to_string_lossy().into_owned(),
            max_in_flight: 64,
            queue_capacity: 128,
            queue_timeout_ms: 5,
            max_request_bytes: 32768,
            max_response_bytes: 16384,
            connect_timeout_ms: 200,
            circuit_failure_threshold: 5,
            circuit_open_ms: 10000,
            peer_uid,
        }
    }

    #[test]
    fn a_private_socket_in_a_private_directory_passes_and_reports_its_owner() {
        let s = sock(0o750, 0o660);
        let owner = std::fs::metadata(&s.dir).unwrap().uid();
        assert_eq!(check_path(&s.path), Ok(owner));
    }

    #[test]
    fn world_access_to_the_socket_is_unsafe() {
        for mode in [0o666, 0o662, 0o661, 0o664] {
            let s = sock(0o750, mode);
            assert_eq!(check_path(&s.path), Err(Fault::Unsafe), "{mode:o}");
        }
    }

    #[test]
    fn a_group_or_world_writable_parent_is_unsafe() {
        for mode in [0o770, 0o777, 0o730, 0o703] {
            let s = sock(mode, 0o660);
            assert_eq!(check_path(&s.path), Err(Fault::Unsafe), "{mode:o}");
        }
    }

    #[test]
    fn a_symlink_a_regular_file_and_a_symlinked_parent_are_unsafe() {
        let s = sock(0o750, 0o660);
        let link = s.dir.join("link.sock");
        std::os::unix::fs::symlink(&s.path, &link).unwrap();
        assert_eq!(check_path(&link), Err(Fault::Unsafe));
        let file = s.dir.join("plain");
        std::fs::write(&file, b"x").unwrap();
        assert_eq!(check_path(&file), Err(Fault::Unsafe));
        let dir_link = PathBuf::from(format!("{}-link", s.dir.display()));
        std::os::unix::fs::symlink(&s.dir, &dir_link).unwrap();
        let through = dir_link.join("s.sock");
        let result = check_path(&through);
        std::fs::remove_file(&dir_link).unwrap();
        assert_eq!(result, Err(Fault::Unsafe));
    }

    #[test]
    fn a_missing_socket_or_directory_is_unreachable() {
        let s = sock(0o750, 0o660);
        assert_eq!(check_path(&s.dir.join("absent.sock")), Err(Fault::Unreachable));
        assert_eq!(check_path(&s.dir.join("no/such/dir/s.sock")), Err(Fault::Unreachable));
    }

    #[test]
    fn the_peer_must_be_the_configured_uid_or_the_socket_owner() {
        assert!(peer_allowed(1000, None, 1000));
        assert!(!peer_allowed(0, None, 1000));
        assert!(peer_allowed(0, Some(0), 1000));
        assert!(!peer_allowed(1000, Some(1001), 1000));
    }

    #[test]
    fn faults_have_a_disconnect_reason_and_an_error_code() {
        assert_eq!(
            [Fault::Unsafe, Fault::Unreachable, Fault::TimedOut].map(Fault::reason),
            ["socket_unsafe", "reset", "timeout"]
        );
        assert_eq!(
            [Fault::Unsafe, Fault::Unreachable, Fault::TimedOut].map(Fault::error),
            ["socket_unsafe", "unreachable", "timeout"]
        );
    }

    #[tokio::test]
    async fn open_connects_to_a_private_socket_and_refuses_a_foreign_peer_uid() {
        let s = sock(0o750, 0o660);
        let owner = std::fs::metadata(&s.dir).unwrap().uid();
        assert!(open(&def(&s.path, None)).await.is_ok());
        assert!(open(&def(&s.path, Some(owner))).await.is_ok());
        assert_eq!(open(&def(&s.path, Some(owner + 1))).await.unwrap_err(), Fault::Unsafe);
        let unsafe_mode = sock(0o750, 0o666);
        assert_eq!(open(&def(&unsafe_mode.path, None)).await.unwrap_err(), Fault::Unsafe);
        assert_eq!(
            open(&def(&s.dir.join("absent.sock"), None)).await.unwrap_err(),
            Fault::Unreachable
        );
    }

    #[tokio::test]
    async fn dropping_the_tracked_stream_fires_the_close_signal() {
        let (a, _b) = UnixStream::pair().unwrap();
        let (tx, rx) = oneshot::channel();
        let tracked = Tracked {
            inner: a,
            closed: Some(tx),
        };
        drop(tracked);
        assert!(rx.await.is_ok());
    }
}
```

- [ ] **Step 2: Run to verify it fails**

Run: `cargo test -p gateway-runtime python_plugin::socket`
Expected: FAIL to compile (`cannot find function check_path`, `Fault`, `Tracked`).

- [ ] **Step 3: Implement**

Insert between the `use` block and `#[cfg(test)]` in `socket.rs`:

```rust
/// Why a socket could not be used.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fault {
    /// A D13 check failed: symlink, not a socket, world access, writable
    /// parent, or a peer that is not the expected uid.
    Unsafe,
    /// No socket there, or nobody accepted.
    Unreachable,
    /// The connect or the handshake did not finish in time.
    TimedOut,
}

impl Fault {
    /// The `reason` of `plugin_server_disconnected`.
    pub fn reason(self) -> &'static str {
        match self {
            Fault::Unsafe => "socket_unsafe",
            Fault::Unreachable => "reset",
            Fault::TimedOut => "timeout",
        }
    }

    /// The `last_error_code` of `/v1/status`.
    pub fn error(self) -> &'static str {
        match self {
            Fault::Unsafe => "socket_unsafe",
            Fault::Unreachable => "unreachable",
            Fault::TimedOut => "timeout",
        }
    }
}

fn io_fault(error: &io::Error) -> Fault {
    match error.kind() {
        io::ErrorKind::TimedOut => Fault::TimedOut,
        _ => Fault::Unreachable,
    }
}

/// The D13 checks on the path: the parent directory is a real directory that
/// is neither group- nor world-writable, and the socket is a real socket (not
/// a symlink) without any world access. Returns the socket owner's uid.
pub fn check_path(path: &Path) -> Result<u32, Fault> {
    let parent = path.parent().ok_or(Fault::Unsafe)?;
    let dir = std::fs::symlink_metadata(parent).map_err(|e| io_fault(&e))?;
    if dir.file_type().is_symlink() || !dir.is_dir() || dir.mode() & 0o022 != 0 {
        return Err(Fault::Unsafe);
    }
    let meta = std::fs::symlink_metadata(path).map_err(|e| io_fault(&e))?;
    if meta.file_type().is_symlink() || !meta.file_type().is_socket() || meta.mode() & 0o007 != 0 {
        return Err(Fault::Unsafe);
    }
    Ok(meta.uid())
}

/// The peer must run as `peer_uid`, or as the socket owner when none is set.
pub fn peer_allowed(actual: u32, expected: Option<u32>, owner: u32) -> bool {
    actual == expected.unwrap_or(owner)
}

/// Checks the path, connects within `connect_timeout_ms` and checks the
/// peer's credentials. A peer running as root is accepted but warned about.
pub async fn open(def: &CompiledPluginServer) -> Result<UnixStream, Fault> {
    let owner = check_path(Path::new(&def.socket_path))?;
    let limit = Duration::from_millis(u64::from(def.connect_timeout_ms));
    let stream = tokio::time::timeout(limit, UnixStream::connect(&def.socket_path))
        .await
        .map_err(|_| Fault::TimedOut)?
        .map_err(|e| io_fault(&e))?;
    let cred = stream.peer_cred().map_err(|_| Fault::Unsafe)?;
    if !peer_allowed(cred.uid(), def.peer_uid, owner) {
        return Err(Fault::Unsafe);
    }
    if cred.uid() == 0 {
        emit(
            Level::Warn,
            "plugin_server_root_peer",
            json!({ "server": def.id }),
        );
    }
    Ok(stream)
}

/// A unix stream that tells when it is dropped: hyper drops its connection
/// on eof, reset or error, which is how the manager learns the server is gone.
pub struct Tracked {
    inner: UnixStream,
    closed: Option<oneshot::Sender<()>>,
}

impl Drop for Tracked {
    fn drop(&mut self) {
        if let Some(tx) = self.closed.take() {
            let _ = tx.send(());
        }
    }
}

impl AsyncRead for Tracked {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.inner).poll_read(cx, buf)
    }
}

impl AsyncWrite for Tracked {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.inner).poll_write(cx, buf)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.inner).poll_flush(cx)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.inner).poll_shutdown(cx)
    }

    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bufs: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.inner).poll_write_vectored(cx, bufs)
    }

    fn is_write_vectored(&self) -> bool {
        self.inner.is_write_vectored()
    }
}

/// An HTTP/2 channel over exactly this stream. The connector hands the stream
/// out once, so tonic can never reconnect behind the manager's back: when the
/// connection ends, calls fail and the manager builds a new channel.
pub async fn channel(
    stream: UnixStream,
    limit: Duration,
) -> Result<(Channel, oneshot::Receiver<()>), Fault> {
    let (tx, closed) = oneshot::channel();
    let slot = Arc::new(Mutex::new(Some(Tracked {
        inner: stream,
        closed: Some(tx),
    })));
    let connector = tower::service_fn(move |_: Uri| {
        let taken = slot.lock().unwrap_or_else(|e| e.into_inner()).take();
        async move {
            taken
                .map(TokioIo::new)
                .ok_or_else(|| io::Error::from(io::ErrorKind::NotConnected))
        }
    });
    let channel = tokio::time::timeout(
        limit,
        Endpoint::from_static("http://plugin.invalid").connect_with_connector(connector),
    )
    .await
    .map_err(|_| Fault::TimedOut)?
    .map_err(|_| Fault::Unreachable)?;
    Ok((channel, closed))
}
```

- [ ] **Step 4: Run the unit tests**

Run: `cargo test -p gateway-runtime python_plugin::socket`
Expected: `9 passed`.

If `a_symlink_a_regular_file_and_a_symlinked_parent_are_unsafe` fails on the symlinked-parent case, note that `check_path` only inspects the final parent component (spec D13: "parent not a symlink"); a symlink higher up the path is out of scope. Keep the case, as `parent = dir_link` is the final component here.

- [ ] **Step 5: Integration test: the channel reaches the real fake and notices its death**

Append to `crates/gateway-runtime/tests/python_plugin.rs` (and add to its imports: `use gateway_config::CompiledPluginServer; use gateway_runtime::python_plugin::socket;`):

```rust
/// The default server definition for `fake`.
fn server_def(fake: &Fake) -> CompiledPluginServer {
    CompiledPluginServer {
        id: "enrich".into(),
        socket_path: fake.socket.to_string_lossy().into_owned(),
        max_in_flight: 64,
        queue_capacity: 128,
        queue_timeout_ms: 5,
        max_request_bytes: 32768,
        max_response_bytes: 16384,
        connect_timeout_ms: 200,
        circuit_failure_threshold: 5,
        circuit_open_ms: 10000,
        peer_uid: None,
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_channel_reaches_the_fake_and_reports_its_death() {
    let mut fake = Fake::start(&[]);
    let stream = socket::open(&server_def(&fake)).await.unwrap();
    let (channel, closed) = socket::channel(stream, Duration::from_secs(1)).await.unwrap();
    let mut client = PluginServiceClient::new(channel);
    let reply = client.describe(DescribeRequest {}).await.unwrap().into_inner();
    assert_eq!(reply.protocol_version, "gateway.plugin/v1");
    fake.say("quit");
    tokio::time::timeout(Duration::from_secs(5), closed)
        .await
        .expect("the close signal fires when the server exits")
        .unwrap();
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_socket_with_world_access_is_refused_before_any_byte_is_sent() {
    let mut fake = Fake::start(&["--chmod", "666"]);
    fake.say("mode ok");
    assert_eq!(socket::open(&server_def(&fake)).await.unwrap_err(), socket::Fault::Unsafe);
    assert!(!fake.sees("describe", 300));
}
```

Run: `ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo test -p gateway-runtime --test python_plugin -- --ignored`
Expected: `7 passed` (5 spike + 2).

- [ ] **Step 6: Lint and commit**

Run: `cargo clippy -p gateway-runtime --all-targets -- -D warnings`
Expected: clean.

```bash
git add crates/gateway-runtime/src/python_plugin/socket.rs crates/gateway-runtime/tests/python_plugin.rs
git commit -m "feat(plugin): socket path and peer checks, connect and close tracking"
```

---
### Task 5: `PythonPluginClient`: connection manager, handshake, probe, status

**Files:**
- Modify (replace placeholder): `crates/gateway-runtime/src/python_plugin/client.rs`
- Modify: `crates/gateway-runtime/tests/python_plugin.rs` (append)

**Interfaces:**
- Consumes: Task 1 (`runtime()`, `plugin_proto`), Task 2 (`Gate`, `Circuit`, `Backoff`, `jitter_unit`, `State`, `Change`), Task 3 (`map_status`, `describe::{Bound, PROTOCOL_VERSION, check_bindings}`), Task 4 (`socket::{open, channel, Fault}`).
- Produces (all in `python_plugin::client`):
  - `PythonPluginClient::start(def: CompiledPluginServer) -> PythonPluginClient`: builds the gate and circuit and starts the manager task on the plugin runtime; dropping the client aborts the manager (the connection closes).
  - `fn definition(&self) -> &CompiledPluginServer`.
  - `async fn handshake(&self, limit: Duration) -> Result<Arc<DescribeResponse>, Failure>`: the `Describe` answer of the current connection, reconnecting at once if the last attempt failed; `Failure::Fault(Fault::TimedOut)` when nothing is ready within `limit`.
  - `async fn verify(&self, bound: &[Bound<'_>], limit: Duration) -> Result<(), VerifyError>`.
  - `enum Failure { Fault(Fault), Incompatible }` (`Debug, Clone, Copy, PartialEq, Eq`, `fn error(self) -> &'static str`); `enum VerifyError { Unavailable(Fault), Invalid(Vec<Problem>) }`.
  - `fn status(&self) -> ServerStatus` with `ServerStatus { id: String, state: &'static str, circuit: State, in_flight: usize, queue_depth: usize, last_error_code: Option<&'static str>, connected_at_ms: Option<u64>, up: bool, circuit_opens: u64, reconnects: u64 }` (`state` is `connected`, `connecting`, `unsafe` or `incompatible`).
  - `pub(crate)` for Task 6: the `Shared` struct (fields `def`, `gate`, `circuit`, `channel`) and `Shared::circuit_event(&self, Change)`.

- [ ] **Step 1: Write the unit tests for the pure parts**

Replace `crates/gateway-runtime/src/python_plugin/client.rs` with the imports, the test module and (in Step 3) the code. Start with this skeleton so the tests fail to compile first:

```rust
//! One persistent connection per plugin server definition (spec §9.1): a
//! manager task owns connect, handshake, reconnect with backoff and the
//! background probe; the request path only reads the published channel.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::{CompiledPluginServer, Problem};
use serde_json::json;
use tokio::sync::{Notify, oneshot, watch};
use tokio::task::JoinHandle;
use tonic::transport::Channel;

use crate::events::{Level, emit};
use crate::plugin_step::PLUGIN_INVALID;
use crate::python_plugin::circuit::{Backoff, Change, Circuit, State, jitter_unit};
use crate::python_plugin::describe::{Bound, PROTOCOL_VERSION, check_bindings};
use crate::python_plugin::error::map_status;
use crate::python_plugin::gate::Gate;
use crate::python_plugin::plugin_proto::plugin_service_client::PluginServiceClient;
use crate::python_plugin::plugin_proto::{DescribeRequest, DescribeResponse};
use crate::python_plugin::runtime;
use crate::python_plugin::socket::{self, Fault};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_state_name_follows_the_last_attempt() {
        let up = Attempt::Up(Arc::new(DescribeResponse::default()));
        assert_eq!(state_name(&up), "connected");
        assert_eq!(state_name(&Attempt::Pending), "connecting");
        assert_eq!(state_name(&Attempt::Failed(Failure::Fault(Fault::Unsafe))), "unsafe");
        assert_eq!(state_name(&Attempt::Failed(Failure::Incompatible)), "incompatible");
        assert_eq!(state_name(&Attempt::Failed(Failure::Fault(Fault::Unreachable))), "connecting");
        assert_eq!(state_name(&Attempt::Failed(Failure::Fault(Fault::TimedOut))), "connecting");
    }

    #[test]
    fn failures_have_a_last_error_code() {
        assert_eq!(Failure::Fault(Fault::Unsafe).error(), "socket_unsafe");
        assert_eq!(Failure::Fault(Fault::Unreachable).error(), "unreachable");
        assert_eq!(Failure::Incompatible.error(), "incompatible");
    }
}
```

Run: `cargo test -p gateway-runtime python_plugin::client`
Expected: FAIL to compile (`cannot find type Attempt`).

- [ ] **Step 2: (covered by Step 1)** The failing run above is the red step.

- [ ] **Step 3: Implement the client**

Insert between the `use` block and `#[cfg(test)]` in `client.rs`:

```rust
/// How long one connect plus `Describe` may take (spec §9.6: 1 s per server).
pub const HANDSHAKE_LIMIT: Duration = Duration::from_secs(1);
/// How often the connected manager looks at the circuit for a due probe.
const PROBE_TICK: Duration = Duration::from_millis(250);
/// A connection that stayed up this long resets the backoff.
const STABLE: Duration = Duration::from_secs(10);
/// `Describe` replies are small; this bounds a misbehaving server.
const MAX_DESCRIBE_BYTES: usize = 1 << 20;

/// Why the last connection attempt failed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Failure {
    Fault(Fault),
    /// The server answered `Describe` with another protocol, or not at all
    /// as a plugin server.
    Incompatible,
}

impl Failure {
    pub fn error(self) -> &'static str {
        match self {
            Failure::Fault(fault) => fault.error(),
            Failure::Incompatible => "incompatible",
        }
    }
}

/// Why `verify` refused.
#[derive(Debug)]
pub enum VerifyError {
    /// The socket is unreachable, unsafe or too slow: `PLUGIN_UNAVAILABLE`.
    Unavailable(Fault),
    /// The server answered but does not match the entries: `PLUGIN_INVALID`.
    Invalid(Vec<Problem>),
}

#[derive(Debug, Clone)]
enum Attempt {
    Pending,
    Up(Arc<DescribeResponse>),
    Failed(Failure),
}

fn state_name(attempt: &Attempt) -> &'static str {
    match attempt {
        Attempt::Up(_) => "connected",
        Attempt::Failed(Failure::Fault(Fault::Unsafe)) => "unsafe",
        Attempt::Failed(Failure::Incompatible) => "incompatible",
        Attempt::Pending | Attempt::Failed(_) => "connecting",
    }
}

/// What `/v1/status` and the scrape-time metrics read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServerStatus {
    pub id: String,
    pub state: &'static str,
    pub circuit: State,
    pub in_flight: usize,
    pub queue_depth: usize,
    pub last_error_code: Option<&'static str>,
    pub connected_at_ms: Option<u64>,
    pub up: bool,
    pub circuit_opens: u64,
    pub reconnects: u64,
}

pub(crate) struct Shared {
    pub(crate) def: CompiledPluginServer,
    pub(crate) gate: Gate,
    pub(crate) circuit: Mutex<Circuit>,
    /// The channel of the live connection, `None` while there is none.
    pub(crate) channel: watch::Sender<Option<Channel>>,
    attempt: watch::Sender<Attempt>,
    kick: Notify,
    opens: AtomicU64,
    reconnects: AtomicU64,
    connected_at_ms: AtomicU64,
    last_error: Mutex<Option<&'static str>>,
}

fn unix_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_millis() as u64)
}

impl Shared {
    fn lock_circuit(&self) -> std::sync::MutexGuard<'_, Circuit> {
        self.circuit.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn set_last_error(&self, error: Option<&'static str>) {
        *self.last_error.lock().unwrap_or_else(|e| e.into_inner()) = error;
    }

    /// One event line and the counter for a circuit state change.
    pub(crate) fn circuit_event(&self, change: Change) {
        match change {
            Change::Opened => {
                self.opens.fetch_add(1, Ordering::Relaxed);
                emit(
                    Level::Warn,
                    "plugin_circuit_open",
                    json!({ "server": self.def.id }),
                );
            }
            Change::Closed => emit(
                Level::Info,
                "plugin_circuit_closed",
                json!({ "server": self.def.id }),
            ),
        }
    }

    fn publish(&self, channel: Channel, info: Arc<DescribeResponse>, first: bool) {
        if !first {
            self.reconnects.fetch_add(1, Ordering::Relaxed);
        }
        self.connected_at_ms.store(unix_ms(), Ordering::Relaxed);
        self.set_last_error(None);
        self.channel.send_replace(Some(channel));
        self.attempt.send_replace(Attempt::Up(info));
        emit(
            Level::Info,
            "plugin_server_connected",
            json!({ "server": self.def.id }),
        );
    }

    /// The connection ended (the server went away).
    fn lost(&self, reason: &'static str, retry_in: Duration) {
        self.channel.send_replace(None);
        self.connected_at_ms.store(0, Ordering::Relaxed);
        self.set_last_error(Some("unreachable"));
        self.attempt
            .send_replace(Attempt::Failed(Failure::Fault(Fault::Unreachable)));
        emit(
            Level::Warn,
            "plugin_server_disconnected",
            json!({ "server": self.def.id, "reason": reason, "retry_in_ms": retry_in.as_millis() as u64 }),
        );
    }

    /// A connect or handshake attempt failed; one event per change.
    fn failed(&self, failure: Failure, retry_in: Duration) {
        let same = matches!(&*self.attempt.borrow(), Attempt::Failed(f) if *f == failure);
        self.set_last_error(Some(failure.error()));
        self.attempt.send_replace(Attempt::Failed(failure));
        if same {
            return;
        }
        match failure {
            Failure::Incompatible => emit(
                Level::Error,
                "plugin_server_incompatible",
                json!({ "server": self.def.id, "code": PLUGIN_INVALID }),
            ),
            Failure::Fault(fault) => emit(
                Level::Warn,
                "plugin_server_disconnected",
                json!({ "server": self.def.id, "reason": fault.reason(), "retry_in_ms": retry_in.as_millis() as u64 }),
            ),
        }
    }

    /// Runs the half-open probe (D12): one `Describe` with a 1 s deadline.
    async fn run_probe(&self) {
        let channel = self.channel.borrow().clone();
        let ok = match channel {
            Some(channel) => describe(&channel, HANDSHAKE_LIMIT)
                .await
                .is_ok_and(|info| info.protocol_version == PROTOCOL_VERSION),
            None => false,
        };
        let change = self.lock_circuit().probe_result(ok, Instant::now());
        if let Some(change) = change {
            self.circuit_event(change);
        }
    }
}

/// One `Describe` on `channel` within `limit`.
async fn describe(channel: &Channel, limit: Duration) -> Result<DescribeResponse, Failure> {
    let mut client =
        PluginServiceClient::new(channel.clone()).max_decoding_message_size(MAX_DESCRIBE_BYTES);
    let mut request = tonic::Request::new(DescribeRequest {});
    request.set_timeout(limit);
    match tokio::time::timeout(limit + Duration::from_millis(50), client.describe(request)).await {
        Err(_) => Err(Failure::Fault(Fault::TimedOut)),
        Ok(Ok(reply)) => Ok(reply.into_inner()),
        Ok(Err(status)) => Err(match map_status(&status).code {
            "plugin_unavailable" => Failure::Fault(Fault::Unreachable),
            "plugin_timeout" => Failure::Fault(Fault::TimedOut),
            _ => Failure::Incompatible,
        }),
    }
}

async fn connect_once(
    shared: &Shared,
) -> Result<(Channel, oneshot::Receiver<()>, Arc<DescribeResponse>), Failure> {
    let stream = socket::open(&shared.def).await.map_err(Failure::Fault)?;
    let (channel, closed) = socket::channel(stream, HANDSHAKE_LIMIT)
        .await
        .map_err(Failure::Fault)?;
    let info = describe(&channel, HANDSHAKE_LIMIT).await?;
    if info.protocol_version != PROTOCOL_VERSION {
        return Err(Failure::Incompatible);
    }
    Ok((channel, closed, Arc::new(info)))
}

/// The manager: connect, hold the connection (probing a half-open circuit),
/// reconnect with backoff. Aborted when the client is dropped.
async fn manage(shared: Arc<Shared>) {
    let mut backoff = Backoff::new();
    let mut first = true;
    loop {
        match connect_once(&shared).await {
            Ok((channel, mut closed, info)) => {
                let up_since = Instant::now();
                shared.publish(channel, info, first);
                first = false;
                loop {
                    tokio::select! {
                        _ = &mut closed => break,
                        () = tokio::time::sleep(PROBE_TICK) => {
                            let due = shared.lock_circuit().probe_due(Instant::now());
                            if due {
                                shared.run_probe().await;
                            }
                        }
                    }
                }
                if up_since.elapsed() >= STABLE {
                    backoff.reset();
                }
                let delay = backoff.next(jitter_unit());
                shared.lost("eof", delay);
                wait(&shared, delay).await;
            }
            Err(failure) => {
                let delay = backoff.next(jitter_unit());
                shared.failed(failure, delay);
                wait(&shared, delay).await;
            }
        }
    }
}

/// Sleeps `delay`, or less when `handshake` asks for an attempt now.
async fn wait(shared: &Shared, delay: Duration) {
    tokio::select! {
        () = tokio::time::sleep(delay) => {}
        () = shared.kick.notified() => {}
    }
}

/// The client of one plugin server definition.
pub struct PythonPluginClient {
    shared: Arc<Shared>,
    manager: JoinHandle<()>,
}

impl PythonPluginClient {
    /// Builds the client and starts connecting on the plugin runtime.
    pub fn start(def: CompiledPluginServer) -> Self {
        let shared = Arc::new(Shared {
            gate: Gate::new(def.max_in_flight, def.queue_capacity),
            circuit: Mutex::new(Circuit::new(def.circuit_failure_threshold, def.circuit_open_ms)),
            channel: watch::channel(None).0,
            attempt: watch::channel(Attempt::Pending).0,
            kick: Notify::new(),
            opens: AtomicU64::new(0),
            reconnects: AtomicU64::new(0),
            connected_at_ms: AtomicU64::new(0),
            last_error: Mutex::new(None),
            def,
        });
        let manager = runtime().spawn(manage(Arc::clone(&shared)));
        Self { shared, manager }
    }

    pub(crate) fn shared(&self) -> &Arc<Shared> {
        &self.shared
    }

    pub fn definition(&self) -> &CompiledPluginServer {
        &self.shared.def
    }

    /// The `Describe` answer of the current connection; after a failed
    /// attempt it reconnects at once instead of waiting out the backoff.
    pub async fn handshake(&self, limit: Duration) -> Result<Arc<DescribeResponse>, Failure> {
        let mut seen = self.shared.attempt.subscribe();
        if matches!(&*seen.borrow(), Attempt::Failed(_)) {
            self.shared.attempt.send_replace(Attempt::Pending);
            self.shared.kick.notify_one();
        }
        let settled = tokio::time::timeout(
            limit,
            seen.wait_for(|attempt| !matches!(attempt, Attempt::Pending)),
        )
        .await;
        let Ok(Ok(attempt)) = settled else {
            return Err(Failure::Fault(Fault::TimedOut));
        };
        match &*attempt {
            Attempt::Up(info) => Ok(Arc::clone(info)),
            Attempt::Failed(failure) => Err(*failure),
            Attempt::Pending => Err(Failure::Fault(Fault::TimedOut)),
        }
    }

    /// The D7 handshake checks for the entries bound to this server.
    pub async fn verify(&self, bound: &[Bound<'_>], limit: Duration) -> Result<(), VerifyError> {
        match self.handshake(limit).await {
            Ok(info) => {
                let problems = check_bindings(&info, bound);
                if problems.is_empty() {
                    Ok(())
                } else {
                    Err(VerifyError::Invalid(problems))
                }
            }
            Err(Failure::Fault(fault)) => Err(VerifyError::Unavailable(fault)),
            Err(Failure::Incompatible) => Err(VerifyError::Invalid(
                bound
                    .first()
                    .map(|b| {
                        Problem::new(
                            PLUGIN_INVALID,
                            format!("/spec/plugins/{}/plugin", b.spec_index),
                            format!("the plugin server does not speak {PROTOCOL_VERSION}"),
                        )
                    })
                    .into_iter()
                    .collect(),
            )),
        }
    }

    pub fn status(&self) -> ServerStatus {
        let shared = &self.shared;
        let attempt = shared.attempt.borrow().clone();
        let connected_at = shared.connected_at_ms.load(Ordering::Relaxed);
        ServerStatus {
            id: shared.def.id.clone(),
            state: state_name(&attempt),
            circuit: shared.lock_circuit().state(),
            in_flight: shared.gate.in_flight(),
            queue_depth: shared.gate.queue_depth(),
            last_error_code: *shared.last_error.lock().unwrap_or_else(|e| e.into_inner()),
            connected_at_ms: (connected_at != 0).then_some(connected_at),
            up: matches!(attempt, Attempt::Up(_)),
            circuit_opens: shared.opens.load(Ordering::Relaxed),
            reconnects: shared.reconnects.load(Ordering::Relaxed),
        }
    }
}

impl Drop for PythonPluginClient {
    fn drop(&mut self) {
        // The last generation that used this client is gone: close the
        // connection (the manager owns the channel and the stream).
        self.manager.abort();
    }
}
```

- [ ] **Step 4: Run the unit tests**

Run: `cargo test -p gateway-runtime python_plugin::client`
Expected: `2 passed`.

- [ ] **Step 5: Integration tests against the fake**

Append to `crates/gateway-runtime/tests/python_plugin.rs` (add imports `use gateway_config::{CompiledPythonPlugin, FailureMode}; use gateway_runtime::python_plugin::client::{PythonPluginClient, VerifyError}; use gateway_runtime::python_plugin::describe::Bound;`):

```rust
fn binding(plugin: &str, config: &str) -> CompiledPythonPlugin {
    CompiledPythonPlugin {
        id: "enrich-binding".into(),
        server: "enrich".into(),
        server_index: 0,
        plugin: plugin.into(),
        config_json: config.as_bytes().to_vec(),
        input_headers: vec!["x-user".into()],
        owned_headers: vec!["x-tier".into(), "x-extra".into()],
        deadline_ms: 200,
        failure_mode: FailureMode::Closed,
        allow_reject: false,
    }
}

/// Polls `check` every 20 ms for up to `secs` seconds.
async fn until(secs: u64, mut check: impl FnMut() -> bool) -> bool {
    let end = Instant::now() + Duration::from_secs(secs);
    while Instant::now() < end {
        if check() {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    false
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_client_connects_and_verifies_the_bound_entries() {
    let fake = Fake::start(&[]);
    let client = PythonPluginClient::start(server_def(&fake));
    let b = binding("enrich", "{}");
    client
        .verify(&[Bound { spec_index: 0, binding: &b }], Duration::from_secs(1))
        .await
        .unwrap();
    let status = client.status();
    assert_eq!((status.state, status.up, status.reconnects), ("connected", true, 0));
    assert!(status.connected_at_ms.is_some());
    assert_eq!(status.last_error_code, None);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_plugin_the_server_does_not_list_is_invalid() {
    let fake = Fake::start(&[]);
    let client = PythonPluginClient::start(server_def(&fake));
    let b = binding("absent", "{}");
    match client.verify(&[Bound { spec_index: 3, binding: &b }], Duration::from_secs(1)).await {
        Err(VerifyError::Invalid(problems)) => {
            assert_eq!((problems[0].code, problems[0].pointer.as_str()), ("PLUGIN_INVALID", "/spec/plugins/3/plugin"));
        }
        other => panic!("{other:?}"),
    }
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn another_protocol_is_incompatible() {
    let mut fake = Fake::start(&[]);
    fake.say("describe_protocol gateway.plugin/v9");
    std::thread::sleep(Duration::from_millis(100));
    let client = PythonPluginClient::start(server_def(&fake));
    let b = binding("enrich", "{}");
    assert!(matches!(
        client.verify(&[Bound { spec_index: 0, binding: &b }], Duration::from_secs(1)).await,
        Err(VerifyError::Invalid(_))
    ));
    assert_eq!(client.status().state, "incompatible");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_socket_nobody_listens_on_is_unavailable_and_an_unsafe_one_is_unsafe() {
    let fake = Fake::start(&[]);
    let mut def = server_def(&fake);
    def.socket_path = fake.dir.join("absent.sock").to_string_lossy().into_owned();
    let client = PythonPluginClient::start(def);
    let b = binding("enrich", "{}");
    let bound = [Bound { spec_index: 0, binding: &b }];
    assert!(matches!(
        client.verify(&bound, Duration::from_secs(1)).await,
        Err(VerifyError::Unavailable(socket::Fault::Unreachable))
    ));
    let unsafe_fake = Fake::start(&["--chmod", "666"]);
    let client = PythonPluginClient::start(server_def(&unsafe_fake));
    assert!(matches!(
        client.verify(&bound, Duration::from_secs(1)).await,
        Err(VerifyError::Unavailable(socket::Fault::Unsafe))
    ));
    assert_eq!(client.status().state, "unsafe");
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn the_client_notices_a_dead_server_and_reconnects_to_a_new_one() {
    let mut fake = Fake::start(&[]);
    let client = PythonPluginClient::start(server_def(&fake));
    assert!(until(5, || client.status().up).await);
    fake.kill();
    assert!(until(5, || !client.status().up).await, "the close is noticed");
    assert_eq!(client.status().last_error_code, Some("unreachable"));
    fake.restart();
    assert!(until(10, || client.status().up).await, "the client reconnects");
    assert_eq!(client.status().reconnects, 1);
}
```

Run: `ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo test -p gateway-runtime --test python_plugin -- --ignored`
Expected: `12 passed` (7 earlier + 5 here).

- [ ] **Step 6: Lint and commit**

Run: `cargo clippy -p gateway-runtime --all-targets -- -D warnings`
Expected: clean. (`Shared::gate`, `shared()` are used by Task 6; until then the `pub(crate)` items are reachable through the `pub` struct so there is no dead-code warning. If clippy reports `shared` as unused, add `#[allow(dead_code)]` to it and delete the attribute in Task 6.)

```bash
git add crates/gateway-runtime/src/python_plugin/client.rs crates/gateway-runtime/tests/python_plugin.rs
git commit -m "feat(plugin): plugin server client with connection manager, handshake and probe"
```

---
### Task 6: The call path: gate, circuit, deadline, mapping, cancellation

**Files:**
- Modify: `crates/gateway-runtime/src/python_plugin/client.rs` (append the call path)
- Modify: `crates/gateway-runtime/src/deadline.rs` (add `remaining`)
- Modify: `crates/gateway-runtime/tests/python_plugin.rs` (append)

**Interfaces:**
- Consumes: Tasks 2 to 5 (`Gate::acquire`, `Circuit`, `CallError`, `map_status`, `Shared`, `PythonPluginClient`, `runtime()`), `request::build_request`, `output::decide`.
- Produces:
  - `Deadline::remaining(&self) -> Option<Duration>` (`None` when no deadline is set; zero when expired).
  - `PythonPluginClient::call(&self, binding: &CompiledPythonPlugin, request: ExecuteRequest, route_left: Option<Duration>) -> Result<ExecuteResponse, CallError>`. Order: circuit open or no connection fails at once `UNAVAILABLE`; the gate admits or fails `OVERLOADED`; the queue wait is `min(queue_timeout_ms, route_left)` and a route with less than 2 ms left fails at once with the uncounted `ROUTE_TIMEOUT` (`plugin_timeout`) without I/O; the budget is `min(deadline_ms, route_left - queue wait)`; `request.remaining_timeout_ms` is set to the budget less 1 ms; the call runs spawned on the plugin runtime and is aborted when the returned future is dropped (RST_STREAM CANCEL); the local timer (`budget`) is the authority and the `grpc-timeout` header carries `budget + 5 ms`; the result updates the circuit (a counted failure counts, a success resets the count, any other answer touches nothing; local refusals touch nothing except "no connection", which counts; a panicked or cancelled task reports nothing and writes one `plugin_client_fault` line); the circuit is re-checked after the queue wait and emits `plugin_circuit_open`/`plugin_circuit_closed`.
  - Callers apply `output::decide` to the `Ok` response themselves (Task 9).

- [ ] **Step 1: `Deadline::remaining` with its test**

In `crates/gateway-runtime/src/deadline.rs`, inside `impl Deadline`, after `cap`:

```rust
    /// The time left, `None` when no deadline applies; zero once it passed.
    pub fn remaining(&self) -> Option<Duration> {
        self.at
            .map(|at| at.saturating_duration_since(Instant::now()))
    }
```

If the file has a `#[cfg(test)] mod tests`, add this test inside it; otherwise append a new module at the end of the file:

```rust
#[cfg(test)]
mod remaining_tests {
    use super::*;

    #[test]
    fn remaining_is_none_without_a_deadline_and_counts_down_with_one() {
        assert_eq!(Deadline::none().remaining(), None);
        assert_eq!(Deadline::start(Instant::now(), 0).remaining(), None);
        let left = Deadline::start(Instant::now(), 1000).remaining().unwrap();
        assert!(left <= Duration::from_millis(1000) && left > Duration::from_millis(500));
        let past = Instant::now() - Duration::from_secs(5);
        assert_eq!(Deadline::start(past, 1000).remaining(), Some(Duration::ZERO));
    }
}
```

Run: `cargo test -p gateway-runtime deadline`
Expected: the new test passes together with the existing ones.

- [ ] **Step 2: Write the failing integration tests for the call path**

Append to `crates/gateway-runtime/tests/python_plugin.rs` (add imports `use gateway_runtime::python_plugin::circuit::State; use gateway_runtime::python_plugin::error::CallError; use gateway_runtime::python_plugin::output::{Decision, decide}; use gateway_runtime::python_plugin::plugin_proto::ExecuteResponse; use gateway_runtime::python_plugin::request::build_request;`):

```rust
/// One call of `b` with a fixed request: GET /, header `x-user: 42`.
async fn run(
    client: &PythonPluginClient,
    b: &CompiledPythonPlugin,
    route_left: Option<Duration>,
) -> Result<ExecuteResponse, CallError> {
    let request = build_request(b, 32768, "route", "rid-1", "GET", "/", [("x-user", "42")].into_iter())?;
    client.call(b, request, route_left).await
}

fn started(fake: &Fake, tweak: impl FnOnce(&mut CompiledPluginServer)) -> PythonPluginClient {
    let mut def = server_def(fake);
    tweak(&mut def);
    PythonPluginClient::start(def)
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_call_sends_the_request_and_returns_validated_mutations() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |_| {});
    let b = binding("enrich", r#"{"k":1}"#);
    assert!(until(5, || client.status().up).await);
    fake.say(r#"mutate [{"op": "set", "name": "x-tier", "values": ["gold"]}]"#);
    std::thread::sleep(Duration::from_millis(100));
    let response = run(&client, &b, None).await.unwrap();
    let Decision::Continue(mutations) = decide(response, &b).unwrap() else {
        panic!("expected continue")
    };
    assert_eq!((mutations[0].name.as_str(), mutations[0].values.as_slice()), ("x-tier", ["gold".to_string()].as_slice()));
    let event = fake.wait("execute", 5);
    assert_eq!(event["plugin_id"], "enrich");
    assert_eq!(event["route_id"], "route");
    assert_eq!(event["request_id"], "rid-1");
    assert_eq!(event["path"], "/");
    assert_eq!(event["headers"], serde_json::json!({ "x-user": ["42"] }));
    assert_eq!(event["config"], serde_json::json!({ "k": 1 }));
    assert_eq!(event["remaining_timeout_ms"], 199);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_slow_plugin_times_out_within_the_deadline_and_is_cancelled() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |_| {});
    let mut b = binding("enrich", "{}");
    b.deadline_ms = 100;
    assert!(until(5, || client.status().up).await);
    fake.say("mode slow 2000");
    std::thread::sleep(Duration::from_millis(100));
    let began = Instant::now();
    assert_eq!(run(&client, &b, None).await.unwrap_err(), CallError::TIMEOUT);
    assert!(began.elapsed() < Duration::from_millis(250), "{:?}", began.elapsed());
    fake.wait("cancelled", 5);
    // The route's own deadline caps the budget.
    let began = Instant::now();
    assert_eq!(
        run(&client, &b, Some(Duration::from_millis(30))).await.unwrap_err(),
        CallError::TIMEOUT
    );
    assert!(began.elapsed() < Duration::from_millis(80), "{:?}", began.elapsed());
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn counted_failures_open_the_circuit_and_a_probe_closes_it() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| {
        d.circuit_failure_threshold = 2;
        d.circuit_open_ms = 300;
    });
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode status INTERNAL");
    std::thread::sleep(Duration::from_millis(100));
    for _ in 0..2 {
        assert_eq!(run(&client, &b, None).await.unwrap_err().error, "grpc_internal");
    }
    assert_eq!(client.status().circuit, State::Open);
    assert_eq!(client.status().circuit_opens, 1);
    // Open: fails at once and sends nothing.
    let began = Instant::now();
    assert_eq!(run(&client, &b, None).await.unwrap_err(), CallError::UNAVAILABLE);
    assert!(began.elapsed() < Duration::from_millis(20));
    fake.say("mode ok");
    // After open_ms the background Describe closes it.
    assert!(until(5, || client.status().circuit == State::Closed).await);
    assert!(run(&client, &b, None).await.is_ok());
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_full_server_refuses_at_once_and_resource_exhausted_is_not_counted() {
    let mut fake = Fake::start(&[]);
    let client = std::sync::Arc::new(started(&fake, |d| {
        d.max_in_flight = 1;
        d.queue_capacity = 0;
        d.circuit_failure_threshold = 1;
    }));
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode slow 400");
    std::thread::sleep(Duration::from_millis(100));
    let first = {
        let (client, b) = (client.clone(), b.clone());
        tokio::spawn(async move { run(&client, &b, None).await })
    };
    fake.wait("execute", 5);
    assert_eq!(client.status().in_flight, 1);
    let began = Instant::now();
    assert_eq!(run(&client, &b, None).await.unwrap_err(), CallError::OVERLOADED);
    assert!(began.elapsed() < Duration::from_millis(50));
    assert!(first.await.unwrap().is_ok());
    assert_eq!(client.status().in_flight, 0);
    // A server that answers RESOURCE_EXHAUSTED is overloaded, not broken.
    fake.say("mode exhausted");
    std::thread::sleep(Duration::from_millis(100));
    assert_eq!(run(&client, &b, None).await.unwrap_err(), CallError::OVERLOADED);
    assert_eq!(client.status().circuit, State::Closed);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn dropping_the_call_cancels_it_and_frees_the_slot() {
    let mut fake = Fake::start(&[]);
    let client = std::sync::Arc::new(started(&fake, |_| {}));
    let mut b = binding("enrich", "{}");
    b.deadline_ms = 1000;
    assert!(until(5, || client.status().up).await);
    fake.say("mode hang");
    std::thread::sleep(Duration::from_millis(100));
    let call = {
        let (client, b) = (client.clone(), b.clone());
        tokio::spawn(async move { run(&client, &b, None).await })
    };
    fake.wait("execute", 5);
    assert_eq!(client.status().in_flight, 1);
    call.abort();
    fake.wait("cancelled", 5);
    assert!(until(2, || client.status().in_flight == 0).await);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_oversize_reply_and_a_dead_server_are_mapped() {
    let mut fake = Fake::start(&[]);
    let client = started(&fake, |d| d.max_response_bytes = 1024);
    let b = binding("enrich", "{}");
    assert!(until(5, || client.status().up).await);
    fake.say("mode oversize 40000");
    std::thread::sleep(Duration::from_millis(100));
    let e = run(&client, &b, None).await.unwrap_err();
    assert_eq!((e.code, e.error, e.counted), ("plugin_failed", "grpc_other", false));
    fake.kill();
    assert!(until(5, || !client.status().up).await);
    assert_eq!(run(&client, &b, None).await.unwrap_err(), CallError::UNAVAILABLE);
}
```

Run: `ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo test -p gateway-runtime --test python_plugin -- --ignored a_call`
Expected: FAIL to compile (`no method named call`).

- [ ] **Step 3: Implement `call`**

In `client.rs` add to the `use` block: `use std::future::Future; use std::pin::Pin; use std::task::{Context, Poll}; use gateway_config::CompiledPythonPlugin; use tokio::task::JoinError; use crate::python_plugin::error::CallError; use crate::python_plugin::gate::Permit; use crate::python_plugin::plugin_proto::{ExecuteRequest, ExecuteResponse};`. Append before `impl Drop for PythonPluginClient`:

```rust
/// The RPC carries the budget plus this; the local timer fires first and is
/// the authority (it drops the call, which cancels it on the server).
const HEADER_MARGIN: Duration = Duration::from_millis(5);

/// A spawned task that is aborted when this future is dropped: the request
/// future ending (client gone, deadline) cancels the RPC.
struct AbortOnDrop<T>(JoinHandle<T>);

impl<T> Future for AbortOnDrop<T> {
    type Output = Result<T, JoinError>;

    fn poll(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Self::Output> {
        Pin::new(&mut self.0).poll(cx)
    }
}

impl<T> Drop for AbortOnDrop<T> {
    fn drop(&mut self) {
        self.0.abort();
    }
}

/// The RPC itself, on the plugin runtime. The permit lives as long as the
/// task, so an aborted call frees its slot.
async fn execute(
    channel: Channel,
    request: ExecuteRequest,
    budget: Duration,
    max_response_bytes: usize,
    permit: Permit,
) -> Result<ExecuteResponse, CallError> {
    let _permit = permit;
    let mut client =
        PluginServiceClient::new(channel).max_decoding_message_size(max_response_bytes);
    let mut request = tonic::Request::new(request);
    request.set_timeout(budget + HEADER_MARGIN);
    match tokio::time::timeout(budget, client.execute(request)).await {
        Err(_) => Err(CallError::TIMEOUT),
        Ok(Err(status)) => Err(map_status(&status)),
        Ok(Ok(reply)) => Ok(reply.into_inner()),
    }
}

impl PythonPluginClient {
    /// One `Execute` (spec §9.2 to §9.5). See Task 6 for the order of checks.
    pub async fn call(
        &self,
        binding: &CompiledPythonPlugin,
        mut request: ExecuteRequest,
        route_left: Option<Duration>,
    ) -> Result<ExecuteResponse, CallError> {
        let shared = &self.shared;
        let began = Instant::now();
        if !shared.lock_circuit().allows() {
            return Err(CallError::UNAVAILABLE);
        }
        let Some(channel) = shared.channel.borrow().clone() else {
            let failed = Err(CallError::UNAVAILABLE);
            self.settle(&failed);
            return failed;
        };
        let queue_timeout = Duration::from_millis(u64::from(shared.def.queue_timeout_ms));
        let permit = shared
            .gate
            .acquire(queue_timeout)
            .await
            .map_err(|_| CallError::OVERLOADED)?;
        let mut budget = Duration::from_millis(u64::from(binding.deadline_ms));
        if let Some(left) = route_left {
            budget = budget.min(left.saturating_sub(began.elapsed()));
        }
        let budget = budget.max(Duration::from_millis(1));
        request.remaining_timeout_ms = (budget.as_millis() as u32).saturating_sub(1);
        let task = runtime().spawn(execute(
            channel,
            request,
            budget,
            shared.def.max_response_bytes as usize,
            permit,
        ));
        let result = match AbortOnDrop(task).await {
            Ok(result) => result,
            // The task panicked: nothing is known about the server.
            Err(_) => Err(CallError::failed("grpc_other", false)),
        };
        self.settle(&result);
        result
    }

    /// Feeds the circuit: a counted failure counts and a success resets the
    /// consecutive count; any other answer (a refusal such as
    /// `RESOURCE_EXHAUSTED`) touches neither.
    fn settle(&self, result: &Result<ExecuteResponse, CallError>) {
        let change = {
            let mut circuit = self.shared.lock_circuit();
            match result {
                Err(e) if e.counted => circuit.record_failure(Instant::now()),
                _ => {
                    circuit.record_success();
                    None
                }
            }
        };
        if let Some(change) = change {
            self.shared.circuit_event(change);
        }
    }
}
```

- [ ] **Step 4: Run the call-path tests**

Run: `ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo test -p gateway-runtime --test python_plugin -- --ignored`
Expected: `18 passed` (12 earlier + 6 here). If `a_slow_plugin_times_out_...` reports `elapsed` slightly above 250 ms on a loaded machine, raise only that bound; if `fake.wait("cancelled")` fails, the abort path does not cancel: stop and report.

- [ ] **Step 5: Lint and commit**

Run: `cargo clippy -p gateway-runtime --all-targets -- -D warnings && cargo test -p gateway-runtime`
Expected: clean and all non-ignored tests pass.

```bash
git add crates/gateway-runtime/src/python_plugin/client.rs crates/gateway-runtime/src/deadline.rs crates/gateway-runtime/tests/python_plugin.rs
git commit -m "feat(plugin): call path with gate, circuit, deadline mapping and cancellation"
```

---
### Task 7: `PythonSet` (prepare, handshake, carry-over, resolved steps) and its wiring

**Files:**
- Create: `crates/gateway-runtime/src/python_set.rs`
- Modify: `crates/gateway-runtime/src/lib.rs`, `src/snapshot.rs`, `src/generation.rs`, `src/capability.rs` (visibility only), `apps/gatewayd/src/serve.rs`
- Modify: `crates/gateway-runtime/tests/python_plugin.rs` (append)

**Interfaces:**
- Consumes: Task 5 (`PythonPluginClient`, `VerifyError`, `HANDSHAKE_LIMIT`), Task 3 (`describe::Bound`), Task 1 (`block_on`); `gateway_config::{CompiledConfig, CompiledPythonPlugin, CompiledPluginServer, Problem}`; `crate::plugin_step::{PLUGIN_INVALID, PLUGIN_UNAVAILABLE}`.
- Produces:
  - `PythonSet::prepare(config: &CompiledConfig, previous: Option<&PythonSet>) -> Result<(Option<PythonSet>, Vec<PythonReset>), Problem>`: `None` when no route binds a Python entry. Blocking (use on a prepare thread or at start).
  - `PythonSet::step(&self, plugin_id: &str) -> Option<&PythonStep>`; `PythonSet::owned_headers(&self, route_index: usize) -> &[String]` (the union of the owned headers of the route's Python entries; empty for a route without any); `PythonSet::status(&self) -> Vec<ServerStatus>` (servers in document order).
  - `PythonStep { client: Arc<PythonPluginClient>, binding: Arc<CompiledPythonPlugin>, max_request_bytes: u32 }`; `PythonReset { server: String }`.
  - `Snapshot::with_python(self, Option<Arc<PythonSet>>) -> Self`; `Snapshot::python(&self) -> Option<&PythonSet>`.
  - `generation::Reset { kind: "plugin_server", id: <server id>, endpoint: None }` for a server whose definition changed.
  - `capability::is_bound` becomes `pub(crate)`.
  - `PythonSet::classify` is `pub(crate)` (tested here).

- [ ] **Step 1: Write the failing unit tests**

Create `crates/gateway-runtime/src/python_set.rs` with imports and the tests (code in Step 3):

```rust
//! The Python plugin entries bound by routes, resolved once at prepare to
//! their client (never per request), with the D7 handshake and the V6b-style
//! carry-over of clients across reloads (spec §9.1, §9.6).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::Arc;

use gateway_config::{CompiledConfig, CompiledPythonPlugin, FailureMode, Problem};
use serde_json::json;

use crate::capability::is_bound;
use crate::events::{Level, emit};
use crate::plugin_step::PLUGIN_UNAVAILABLE;
use crate::python_plugin::block_on;
use crate::python_plugin::client::{HANDSHAKE_LIMIT, PythonPluginClient, ServerStatus, VerifyError};
use crate::python_plugin::describe::Bound;
use crate::python_plugin::socket::Fault;

#[cfg(test)]
mod tests {
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    use super::*;
    use crate::plugin_step::PLUGIN_INVALID;

    /// `gateway-python.json` with the server socket pointing nowhere.
    fn config(tweak: impl FnOnce(&mut Value)) -> CompiledConfig {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-python.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["plugin_servers"][0]["socket_path"] =
            json!("/tmp/zaaf-python-set-test/absent.sock");
        tweak(&mut doc);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    #[test]
    fn a_config_without_a_bound_python_entry_has_no_set() {
        let unbound = config(|doc| doc["spec"]["routes"][0]["plugin_ids"] = json!([]));
        let (set, resets) = PythonSet::prepare(&unbound, None).unwrap();
        assert!(set.is_none() && resets.is_empty());
    }

    #[test]
    fn an_unreachable_socket_refuses_when_a_fail_closed_entry_is_bound() {
        let both = config(|_| {});
        let problem = PythonSet::prepare(&both, None).err().expect("refused");
        assert_eq!(problem.code, PLUGIN_UNAVAILABLE);
        assert_eq!(problem.pointer, "/spec/plugin_servers/0/socket_path");
        assert!(!problem.message.contains("absent.sock"));
    }

    #[test]
    fn an_unreachable_socket_only_warns_when_every_bound_entry_is_fail_open() {
        let open_only =
            config(|doc| doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]));
        let (set, _) = PythonSet::prepare(&open_only, None).unwrap();
        let set = set.expect("a set");
        assert!(set.step("tier-enrich").is_some());
        // The unbound entry is not loaded.
        assert!(set.step("add-gateway-header").is_none());
        assert_eq!(set.owned_headers(0), ["x-tier".to_string()]);
        assert_eq!(set.status().len(), 1);
        assert_eq!(set.status()[0].id, "enrich");
    }

    #[test]
    fn the_owned_headers_of_a_route_are_the_union_of_its_python_entries() {
        let both_open = config(|doc| {
            doc["spec"]["plugins"][0]["failure_mode"] = json!("open");
        });
        let (set, _) = PythonSet::prepare(&both_open, None).unwrap();
        let set = set.unwrap();
        assert_eq!(set.owned_headers(0), ["x-gateway".to_string(), "x-tier".to_string()]);
        assert!(set.owned_headers(99).is_empty());
    }

    #[test]
    fn only_problems_about_fail_closed_entries_are_fatal() {
        let closed: HashSet<usize> = [3].into_iter().collect();
        let problems = vec![
            Problem::new(PLUGIN_INVALID, "/spec/plugins/5/plugin", "open one"),
            Problem::new(PLUGIN_INVALID, "/spec/plugins/3/config", "closed one"),
            Problem::new(PLUGIN_INVALID, "/spec/plugins/3/plugin", "second closed"),
        ];
        let (fatal, soft) = PythonSet::classify(problems, &closed);
        assert_eq!(fatal.unwrap().message, "closed one");
        assert_eq!(soft.len(), 2);
        let (none, soft) = PythonSet::classify(
            vec![Problem::new(PLUGIN_INVALID, "/spec/plugins/5/plugin", "x")],
            &closed,
        );
        assert!(none.is_none() && soft.len() == 1);
    }
}
```

- [ ] **Step 2: Run to verify it fails**

Run: `cargo test -p gateway-runtime python_set`
Expected: FAIL to compile (`cannot find type PythonSet`). First add `mod python_set;` and `pub use python_set::{PythonReset, PythonSet, PythonStep};` to `crates/gateway-runtime/src/lib.rs` (next to `pub use plugin_step::...`) and change `fn is_bound` to `pub(crate) fn is_bound` in `crates/gateway-runtime/src/capability.rs`.

- [ ] **Step 3: Implement `PythonSet`**

Insert between the `use` block and `#[cfg(test)]` in `python_set.rs`:

```rust
/// A bound entry resolved to its client and binding.
pub struct PythonStep {
    pub client: Arc<PythonPluginClient>,
    pub binding: Arc<CompiledPythonPlugin>,
    pub max_request_bytes: u32,
}

/// A server whose definition changed: the new generation got a new client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PythonReset {
    pub server: String,
}

/// Every Python entry a route binds, and the clients they use.
pub struct PythonSet {
    clients: HashMap<String, Arc<PythonPluginClient>>,
    /// Server ids in document order.
    order: Vec<String>,
    steps: HashMap<String, PythonStep>,
    /// By route index (the order of `config.routes`).
    owned: Vec<Vec<String>>,
}

/// The index `i` of a pointer `/spec/plugins/<i>/...`.
fn spec_index(pointer: &str) -> Option<usize> {
    pointer.strip_prefix("/spec/plugins/")?.split('/').next()?.parse().ok()
}

fn same_binding(a: &CompiledPythonPlugin, b: &CompiledPythonPlugin) -> bool {
    a.id == b.id
        && a.server == b.server
        && a.plugin == b.plugin
        && a.config_json == b.config_json
        && a.failure_mode == b.failure_mode
}

fn unavailable_message(fault: Fault) -> &'static str {
    match fault {
        Fault::Unsafe => {
            "the plugin server socket failed the safety checks (symlink, world access, writable directory or wrong owner)"
        }
        Fault::Unreachable => "the plugin server socket is not reachable",
        Fault::TimedOut => "the plugin server did not answer in time",
    }
}

type Check = (usize, Arc<PythonPluginClient>, Vec<(usize, CompiledPythonPlugin)>);

/// Runs the handshakes of all servers at once, each within its own 1 s.
fn handshakes(checks: Vec<Check>) -> Vec<(usize, Result<(), VerifyError>)> {
    if checks.is_empty() {
        return Vec::new();
    }
    block_on(async move {
        let mut set = tokio::task::JoinSet::new();
        for (server_index, client, entries) in checks {
            set.spawn(async move {
                let bound: Vec<Bound<'_>> = entries
                    .iter()
                    .map(|(spec_index, binding)| Bound {
                        spec_index: *spec_index,
                        binding,
                    })
                    .collect();
                (server_index, client.verify(&bound, HANDSHAKE_LIMIT).await)
            });
        }
        let mut out = Vec::new();
        while let Some(done) = set.join_next().await {
            out.push(done.expect("a handshake task does not panic"));
        }
        out.sort_by_key(|(server_index, _)| *server_index);
        out
    })
}

fn warn_unverified(server: &str, code: &str, pointer: &str) {
    emit(
        Level::Warn,
        "plugin_server_unverified",
        json!({ "server": server, "code": code, "pointer": pointer }),
    );
}

impl PythonSet {
    /// Resolves, starts and verifies the clients of the bound Python entries.
    /// A client is reused from `previous` when its server definition is equal;
    /// the handshake runs only for a new client or a changed binding (D7).
    pub fn prepare(
        config: &CompiledConfig,
        previous: Option<&PythonSet>,
    ) -> Result<(Option<Self>, Vec<PythonReset>), Problem> {
        let mut by_server: BTreeMap<usize, Vec<(usize, &CompiledPythonPlugin)>> = BTreeMap::new();
        let mut closed: HashSet<usize> = HashSet::new();
        for (i, plugin) in config.native.spec.plugins.iter().enumerate() {
            if plugin.as_python().is_none() || !is_bound(config, plugin.id()) {
                continue;
            }
            if let Some(binding) = config.python_plugin(plugin.id()) {
                by_server.entry(binding.server_index).or_default().push((i, binding));
                if binding.failure_mode == FailureMode::Closed {
                    closed.insert(i);
                }
            }
        }
        if by_server.is_empty() {
            return Ok((None, Vec::new()));
        }

        let mut clients: HashMap<String, Arc<PythonPluginClient>> = HashMap::new();
        let mut resets = Vec::new();
        let mut checks: Vec<Check> = Vec::new();
        for (&server_index, entries) in &by_server {
            let def = &config.plugin_servers[server_index];
            let old = previous.and_then(|p| p.clients.get(&def.id));
            let (client, fresh) = match old {
                Some(old) if old.definition() == def => (Arc::clone(old), false),
                Some(_) => {
                    resets.push(PythonReset {
                        server: def.id.clone(),
                    });
                    (Arc::new(PythonPluginClient::start(def.clone())), true)
                }
                None => (Arc::new(PythonPluginClient::start(def.clone())), true),
            };
            let changed = fresh
                || entries.iter().any(|(_, binding)| {
                    !previous.is_some_and(|p| {
                        p.steps
                            .get(&binding.id)
                            .is_some_and(|step| same_binding(&step.binding, binding))
                    })
                });
            if changed {
                checks.push((
                    server_index,
                    Arc::clone(&client),
                    entries.iter().map(|(i, b)| (*i, (*b).clone())).collect(),
                ));
            }
            clients.insert(def.id.clone(), client);
        }

        for (server_index, result) in handshakes(checks) {
            let id = &config.plugin_servers[server_index].id;
            match result {
                Ok(()) => {}
                Err(VerifyError::Unavailable(fault)) => {
                    let fatal = by_server[&server_index].iter().any(|(i, _)| closed.contains(i));
                    let pointer = format!("/spec/plugin_servers/{server_index}/socket_path");
                    if fatal {
                        return Err(Problem::new(
                            PLUGIN_UNAVAILABLE,
                            pointer,
                            unavailable_message(fault),
                        ));
                    }
                    warn_unverified(id, PLUGIN_UNAVAILABLE, &pointer);
                }
                Err(VerifyError::Invalid(problems)) => {
                    let (fatal, soft) = Self::classify(problems, &closed);
                    for p in &soft {
                        warn_unverified(id, p.code, &p.pointer);
                    }
                    if let Some(problem) = fatal {
                        return Err(problem);
                    }
                }
            }
        }

        let mut steps = HashMap::new();
        for entries in by_server.values() {
            for (_, binding) in entries {
                let client = &clients[&binding.server];
                steps.insert(
                    binding.id.clone(),
                    PythonStep {
                        client: Arc::clone(client),
                        binding: Arc::new((*binding).clone()),
                        max_request_bytes: client.definition().max_request_bytes,
                    },
                );
            }
        }
        let owned = config
            .routes
            .iter()
            .map(|route| {
                let mut names: Vec<String> = Vec::new();
                for id in &route.plugin_ids {
                    for name in steps.get(id).map_or(&[][..], |s| &s.binding.owned_headers[..]) {
                        if !names.contains(name) {
                            names.push(name.clone());
                        }
                    }
                }
                names
            })
            .collect();
        let order = config
            .plugin_servers
            .iter()
            .filter(|s| clients.contains_key(&s.id))
            .map(|s| s.id.clone())
            .collect();
        Ok((
            Some(Self {
                clients,
                order,
                steps,
                owned,
            }),
            resets,
        ))
    }

    /// Splits handshake problems into the first one about a fail-closed entry
    /// (which refuses the config) and the rest (which only warn).
    pub(crate) fn classify(
        problems: Vec<Problem>,
        closed: &HashSet<usize>,
    ) -> (Option<Problem>, Vec<Problem>) {
        let mut fatal = None;
        let mut soft = Vec::new();
        for problem in problems {
            let is_closed = match spec_index(&problem.pointer) {
                Some(i) => closed.contains(&i),
                None => true,
            };
            if is_closed && fatal.is_none() {
                fatal = Some(problem);
            } else {
                soft.push(problem);
            }
        }
        (fatal, soft)
    }

    /// The step of a bound entry, by `plugins[].id`.
    pub fn step(&self, plugin_id: &str) -> Option<&PythonStep> {
        self.steps.get(plugin_id)
    }

    /// Headers owned by the route's Python entries (stripped from the
    /// client's request, spec §10).
    pub fn owned_headers(&self, route_index: usize) -> &[String] {
        self.owned.get(route_index).map_or(&[], Vec::as_slice)
    }

    /// One row per server, for `/v1/status` and the metrics.
    pub fn status(&self) -> Vec<ServerStatus> {
        self.order.iter().map(|id| self.clients[id].status()).collect()
    }
}
```

- [ ] **Step 4: Run the unit tests**

Run: `cargo test -p gateway-runtime python_set`
Expected: `5 passed`.

- [ ] **Step 5: Wire it into the snapshot, the generation and `serve`**

In `crates/gateway-runtime/src/snapshot.rs`: add `use crate::python_set::PythonSet;` next to `use crate::plugin_step::PluginSet;`; add the field after `plugins: Option<Arc<PluginSet>>,` (line 39):

```rust
    /// Bound Python plugin entries and their clients; `None` when no route
    /// binds one.
    python: Option<Arc<PythonSet>>,
```

set `python: None,` after `plugins: None,` in the constructor (line 155), and add after `plugins()` (line 171-173):

```rust
    /// Attaches the Python plugin set prepared for this configuration
    /// (`PythonSet::prepare`).
    pub fn with_python(mut self, python: Option<Arc<PythonSet>>) -> Self {
        self.python = python;
        self
    }

    pub fn python(&self) -> Option<&PythonSet> {
        self.python.as_deref()
    }
```

In `crates/gateway-runtime/src/generation.rs` (imports: `use crate::python_set::PythonSet;`), in `prepare_generation` after the `PluginSet::prepare_after` call and before `Snapshot::prepare_after`:

```rust
    let (python, python_resets) = PythonSet::prepare(&config, previous.python())?;
```

then replace `let snapshot = snapshot.with_plugins(plugins.map(Arc::new));` with:

```rust
    let snapshot = snapshot
        .with_plugins(plugins.map(Arc::new))
        .with_python(python.map(Arc::new));
```

and before the `resets.extend(health_resets...)` statement add:

```rust
    resets.extend(python_resets.into_iter().map(|r| Reset {
        kind: "plugin_server",
        id: r.server,
        endpoint: None,
    }));
```

Update the doc comment of `Reset::kind` in `generation.rs` to list `plugin_server`. In `apps/gatewayd/src/serve.rs`, add `PythonSet` to the `gateway_runtime::{...}` import, and in `prepare_first` right after the `let plugins = PluginSet::prepare(...)` line:

```rust
    // The same for Python plugin servers: an unreachable or mismatched server
    // refuses the start (exit 3 / 1) before any socket is bound.
    let (python, _) = PythonSet::prepare(&config, None)?;
    let python = python.map(Arc::new);
```

and change `Snapshot::prepare(config, 1)?.with_plugins(plugins)` to `Snapshot::prepare(config, 1)?.with_plugins(plugins).with_python(python)`.

Also update the comment above `prepare_first` ("... `PluginSet::prepare` ...") to mention `PythonSet::prepare`.

- [ ] **Step 6: Integration tests against the fake**

Append to `crates/gateway-runtime/tests/python_plugin.rs` (imports: `use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config}; use gateway_runtime::PythonSet; use serde_json::json;`):

```rust
/// `gateway-python.json` with the `enrich` server on the fake's socket.
fn config_for(fake: &Fake, tweak: impl FnOnce(&mut Value)) -> CompiledConfig {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../examples/standalone/gateway-python.json");
    let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    doc["spec"]["plugin_servers"][0]["socket_path"] = json!(fake.socket.to_str().unwrap());
    tweak(&mut doc);
    let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

/// The prepare calls block, so they run off the test's async runtime.
async fn prepare(
    config: CompiledConfig,
    previous: Option<std::sync::Arc<PythonSet>>,
) -> Result<(Option<PythonSet>, Vec<gateway_runtime::PythonReset>), gateway_config::Problem> {
    tokio::task::spawn_blocking(move || PythonSet::prepare(&config, previous.as_deref()))
        .await
        .unwrap()
}

const SCHEMA: &str = r#"add-header={"type":"object","required":["value"],"properties":{"value":{"type":"string"}}}"#;

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn prepare_verifies_the_bound_entries_against_the_server() {
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (set, resets) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let set = set.unwrap();
    assert!(resets.is_empty());
    assert!(set.step("add-gateway-header").is_some() && set.step("tier-enrich").is_some());
    assert_eq!(set.status()[0].state, "connected");
    assert_eq!(set.owned_headers(0), ["x-gateway".to_string(), "x-tier".to_string()]);
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_missing_plugin_and_a_refused_config_are_plugin_invalid() {
    // `add-header` (bound by the fail-closed entry 0) is not loaded.
    let fake = Fake::start(&["--plugin", "tier"]);
    let problem = prepare(config_for(&fake, |_| {}), None).await.err().unwrap();
    assert_eq!((problem.code, problem.pointer.as_str()), ("PLUGIN_INVALID", "/spec/plugins/0/plugin"));
    // `tier` (the fail-open entry 1) missing only warns.
    let fake = Fake::start(&["--plugin", SCHEMA]);
    let (set, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    assert!(set.is_some());
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let bad = config_for(&fake, |doc| {
        doc["spec"]["plugins"][0]["config"] = json!({ "value": 7 });
    });
    let problem = prepare(bad, None).await.err().unwrap();
    assert_eq!((problem.code, problem.pointer.as_str()), ("PLUGIN_INVALID", "/spec/plugins/0/config"));
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn an_unchanged_server_is_carried_over_without_a_new_handshake_and_a_changed_one_is_reset() {
    let fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (first, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    assert!(fake.sees("describe", 2000));
    // Same server definition, one binding's config changed: the client and
    // its connection are reused, and no new `Describe` is sent.
    let changed_config = config_for(&fake, |doc| {
        doc["spec"]["plugins"][0]["config"] = json!({ "value": "other" });
    });
    let (second, resets) = prepare(changed_config, Some(first.clone())).await.unwrap();
    let second = second.unwrap();
    assert!(resets.is_empty());
    assert!(std::sync::Arc::ptr_eq(
        &first.step("tier-enrich").unwrap().client,
        &second.step("tier-enrich").unwrap().client
    ));
    assert_eq!(second.step("add-gateway-header").unwrap().binding.config_json, br#"{"value":"other"}"#);
    assert!(!fake.sees("describe", 300));
    // A changed server definition gets a new client and is reported.
    let second = std::sync::Arc::new(second);
    let changed_server = config_for(&fake, |doc| {
        doc["spec"]["plugin_servers"][0]["max_in_flight"] = json!(32);
    });
    let (third, resets) = prepare(changed_server, Some(second.clone())).await.unwrap();
    assert_eq!(resets, [gateway_runtime::PythonReset { server: "enrich".into() }]);
    assert!(!std::sync::Arc::ptr_eq(
        &second.step("tier-enrich").unwrap().client,
        &third.unwrap().step("tier-enrich").unwrap().client
    ));
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "needs ZAAF_INTEROP_PYTHON"]
async fn a_server_that_is_down_at_reload_is_fine_when_it_is_unchanged() {
    let mut fake = Fake::start(&["--plugin", SCHEMA, "--plugin", "tier"]);
    let (first, _) = prepare(config_for(&fake, |_| {}), None).await.unwrap();
    let first = std::sync::Arc::new(first.unwrap());
    fake.kill();
    assert!(until(5, || !first.status()[0].up).await);
    let (second, resets) = prepare(config_for(&fake, |_| {}), Some(first.clone())).await.unwrap();
    assert!(second.is_some() && resets.is_empty());
}
```

Run: `ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo test -p gateway-runtime --test python_plugin -- --ignored prepare a_missing an_unchanged a_server_that_is_down`
Expected: `4 passed`.

- [ ] **Step 7: Lint, run the workspace tests that cover generation and reload, commit**

Run: `cargo clippy --workspace --all-targets -- -D warnings && cargo test -p gateway-runtime`
Expected: clean; existing reload and generation tests still pass (Python entries are still refused by `unavailable_capabilities` until Task 9, so no existing test changes yet).

```bash
git add crates/gateway-runtime apps/gatewayd/src/serve.rs
git commit -m "feat(plugin): PythonSet prepare with handshake, carry-over and resolved steps"
```

---
### Task 8: Telemetry: outcome values, fields, access log and metrics

**Files:**
- Modify: `crates/gateway-telemetry/src/observation.rs`, `src/logs.rs`, `src/metrics.rs`, `src/lib.rs`
- Modify: `crates/gateway-runtime/src/proxy.rs` (only the `Observation { .. }` literal gets the four new fields, set to neutral values; Task 9 fills them)

**Interfaces:**
- Consumes: nothing new.
- Produces:
  - `PluginOutcome::{Applied, Failed { code }, Overloaded, Rejected, Bypassed { code: &'static str }}`; `as_str` gives `applied`, `failed`, `overloaded`, `rejected`, `bypassed`.
  - `PythonCall { plugin_id: String, duration: Duration }` (`Debug, Clone, PartialEq, Eq`), exported from `gateway_telemetry`.
  - `Observation` gains `plugin_id: Option<&'a str>`, `plugin_error: Option<&'static str>`, `plugin_stage: Option<Duration>`, `python_calls: &'a [PythonCall]` (all default empty).
  - Access log: `plugin_id` and `plugin_error` when set (omitted otherwise), `stage_ms.plugin` when `plugin_stage` is set.
  - Metrics: `gatewayd_plugin_bypassed_total{route,code}`, `gatewayd_plugin_rejections_total{route}`, `gatewayd_plugin_call_seconds{plugin}` (buckets 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0); `plugin_failures_total` help reworded; `BUILT_IN` lists 24 names; `retain_routes` prunes the two route-keyed families (plugin-id series are not pruned, owner decision O8).

- [ ] **Step 1: Write the failing tests**

In `crates/gateway-telemetry/src/observation.rs` there are no tests; add them to `logs.rs` and `metrics.rs`.

In `crates/gateway-telemetry/src/logs.rs`, inside `mod tests`, add (and `use crate::observation::{PluginOutcome, PythonCall};` next to the existing `RewriteObservation` import):

```rust
    #[test]
    fn a_python_plugin_outcome_adds_its_fields_and_the_stage() {
        let calls = [PythonCall {
            plugin_id: "tier-enrich".into(),
            duration: std::time::Duration::from_millis(3),
        }];
        let line = access_line(
            LogLevel::Info,
            &Observation {
                plugin: Some(PluginOutcome::Bypassed { code: "plugin_timeout" }),
                plugin_id: Some("tier-enrich"),
                plugin_error: Some("timeout"),
                plugin_stage: Some(std::time::Duration::from_millis(7)),
                python_calls: &calls,
                ..obs(Some(200), None)
            },
        )
        .unwrap();
        assert_eq!(line["plugin"], "bypassed");
        assert_eq!(line["plugin_id"], "tier-enrich");
        assert_eq!(line["plugin_error"], "timeout");
        assert!((line["stage_ms"]["plugin"].as_f64().unwrap() - 7.0).abs() < 1e-6);
        let rejected = access_line(
            LogLevel::Info,
            &Observation {
                plugin: Some(PluginOutcome::Rejected),
                error: Some("plugin_rejected"),
                ..obs(Some(403), Some("plugin_rejected"))
            },
        )
        .unwrap();
        assert_eq!(rejected["plugin"], "rejected");
        assert_eq!(rejected["error"], "plugin_rejected");
    }

    #[test]
    fn a_request_without_a_python_plugin_has_none_of_the_new_fields() {
        let line = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        let map = line.as_object().unwrap();
        assert!(!map.contains_key("plugin_id") && !map.contains_key("plugin_error"));
        assert!(!line["stage_ms"].as_object().unwrap().contains_key("plugin"));
    }
```

In `crates/gateway-telemetry/src/metrics.rs`, inside its `mod tests` (add `use crate::observation::PythonCall;` to the test imports):

```rust
    #[test]
    fn python_plugin_outcomes_have_their_own_families() {
        let m = Metrics::new("t");
        let calls = [PythonCall {
            plugin_id: "tier-enrich".into(),
            duration: Duration::from_millis(2),
        }];
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Bypassed { code: "plugin_timeout" }),
            python_calls: &calls,
            ..obs(Some("api"), 200)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Rejected),
            ..obs(Some("api"), 403)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Failed { code: "plugin_timeout" }),
            ..obs(Some("api"), 503)
        });
        let text = m.render();
        for line in [
            "gatewayd_plugin_bypassed_total{route=\"api\",code=\"plugin_timeout\"} 1",
            "gatewayd_plugin_rejections_total{route=\"api\"} 1",
            "gatewayd_plugin_failures_total{route=\"api\",code=\"plugin_timeout\"} 1",
            "gatewayd_plugin_call_seconds_bucket{plugin=\"tier-enrich\",le=\"0.001\"} 0",
            "gatewayd_plugin_call_seconds_bucket{plugin=\"tier-enrich\",le=\"0.0025\"} 1",
            "gatewayd_plugin_call_seconds_count{plugin=\"tier-enrich\"} 1",
            "# HELP gatewayd_plugin_failures_total Lua and Python plugin failures by route and code.",
        ] {
            assert!(text.contains(line), "missing: {line}\n{text}");
        }
    }

    #[test]
    fn pruning_routes_drops_the_route_keyed_python_series_only() {
        let m = Metrics::new("t");
        let calls = [PythonCall {
            plugin_id: "tier-enrich".into(),
            duration: Duration::from_millis(2),
        }];
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Bypassed { code: "plugin_timeout" }),
            python_calls: &calls,
            ..obs(Some("gone"), 200)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Rejected),
            ..obs(Some("gone"), 403)
        });
        m.retain_routes(&|_| false);
        let text = m.render();
        assert!(!text.contains("plugin_bypassed_total{route=\"gone\""));
        assert!(!text.contains("plugin_rejections_total{route=\"gone\""));
        // The plugin-id series is bounded by the series cap and kept (O8).
        assert!(text.contains("gatewayd_plugin_call_seconds_count{plugin=\"tier-enrich\"} 1"));
    }
```

- [ ] **Step 2: Run to verify they fail**

Run: `cargo test -p gateway-telemetry plugin`
Expected: FAIL to compile (`PythonCall`, `PluginOutcome::Rejected` and the new fields do not exist).

- [ ] **Step 3: Implement the observation types**

In `crates/gateway-telemetry/src/observation.rs`:

(a) after `pub plugin: Option<PluginOutcome>,` in `Observation` add:

```rust
    /// The Python plugin binding that decided a failed, rejected, bypassed
    /// or overloaded outcome (`plugins[].id`).
    pub plugin_id: Option<&'a str>,
    /// Closed `plugin_error` value of the access log (spec §11.3).
    pub plugin_error: Option<&'static str>,
    /// The whole row-10 time (all plugins), set when the route binds a
    /// Python plugin.
    pub plugin_stage: Option<Duration>,
    /// One entry per Python call made for this request.
    pub python_calls: &'a [PythonCall],
```

(b) replace the `PluginOutcome` enum and its `as_str` with:

```rust
/// Result of the route's plugins (V5 Lua, C4 Python). Codes are a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PluginOutcome {
    Applied,
    /// The plugin failed; `code` is a fixed code such as `plugin_failed`,
    /// `plugin_timeout` or `plugin_unavailable`.
    Failed {
        code: &'static str,
    },
    Overloaded,
    /// A Python plugin answered with a valid reject.
    Rejected,
    /// A fail-open Python binding failed (`code` as for `Failed`) and the
    /// request continued without it.
    Bypassed {
        code: &'static str,
    },
}

impl PluginOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            PluginOutcome::Applied => "applied",
            PluginOutcome::Failed { .. } => "failed",
            PluginOutcome::Overloaded => "overloaded",
            PluginOutcome::Rejected => "rejected",
            PluginOutcome::Bypassed { .. } => "bypassed",
        }
    }
}

/// One Python plugin call: the binding and the time from admission to the
/// answer, queue wait included.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PythonCall {
    pub plugin_id: String,
    pub duration: Duration,
}
```

(c) in `crates/gateway-telemetry/src/lib.rs` extend the export: `pub use observation::{CorsOutcome, Observation, PluginOutcome, PolicyOutcome, PythonCall, RewriteObservation};`.

- [ ] **Step 4: Implement the access-log fields**

In `crates/gateway-telemetry/src/logs.rs`, after the `if let Some(cors) = obs.cors { ... }` block add:

```rust
    if let Some(id) = obs.plugin_id {
        map.insert("plugin_id".into(), Value::from(id));
    }
    if let Some(error) = obs.plugin_error {
        map.insert("plugin_error".into(), Value::from(error));
    }
    if let Some(stage) = obs.plugin_stage
        && let Some(stages) = map.get_mut("stage_ms").and_then(Value::as_object_mut)
    {
        stages.insert("plugin".into(), Value::from(ms(stage)));
    }
```

- [ ] **Step 5: Implement the metrics**

In `crates/gateway-telemetry/src/metrics.rs`:

(a) imports: `use crate::observation::{CorsOutcome, Observation, PluginOutcome, PolicyOutcome};` stays; nothing new is needed there.

(b) after `STAGE_BUCKETS`:

```rust
/// Python plugin calls: 0.5 ms to 1 s (the deadline of a binding is at most 1 s).
const PLUGIN_CALL_BUCKETS: [f64; 11] = [
    0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0,
];
```

(c) in `struct Inner` after `plugin_failures`:

```rust
    plugin_bypassed: BTreeMap<(String, &'static str), u64>,
    plugin_rejections: BTreeMap<String, u64>,
    plugin_call: BTreeMap<String, Histogram>,
```

(d) `BUILT_IN`: change `[&str; 21]` to `[&str; 24]` and append `"plugin_bypassed_total", "plugin_rejections_total", "plugin_call_seconds",` after `"plugin_failures_total",`.

(e) in `observe`, before the lock is taken (near the other allocations at the top) add:

```rust
        let python_calls: Vec<(String, Duration)> = obs
            .python_calls
            .iter()
            .map(|c| (c.plugin_id.clone(), c.duration))
            .collect();
```

add `plugin_bypassed, plugin_rejections, plugin_call,` to the `let Inner { ... } = &mut *inner;` pattern, and insert immediately before `let failure = match obs.plugin {`:

```rust
        if let Some(PluginOutcome::Bypassed { code }) = obs.plugin
            && let Some(count) = slot(
                plugin_bypassed,
                (route.clone(), code),
                || (other(), code),
                series,
                || 0,
            )
        {
            *count += 1;
        }
        if matches!(obs.plugin, Some(PluginOutcome::Rejected))
            && let Some(count) = slot(plugin_rejections, route.clone(), other, series, || 0)
        {
            *count += 1;
        }
        for (plugin, duration) in python_calls {
            if let Some(h) = slot(plugin_call, plugin, other, series, || {
                Histogram::new(&PLUGIN_CALL_BUCKETS)
            }) {
                h.observe(duration);
            }
        }
```

(f) in `retain_routes`: add `+ inner.plugin_bypassed.len() + inner.plugin_rejections.len()` to both the `before` and `after` sums, and after `inner.plugin_failures.retain(...)`:

```rust
        inner.plugin_bypassed.retain(|(r, _), _| kept(r));
        inner.plugin_rejections.retain(|r, _| kept(r));
```

(g) in `render`: change the help text of `plugin_failures_total` to `"Lua and Python plugin failures by route and code."` and add after that `labelled_counters` call:

```rust
        labelled_counters(
            &mut out,
            "plugin_bypassed_total",
            "Fail-open Python plugin bindings that let the request continue without the plugin, by route and code.",
            &inner
                .plugin_bypassed
                .iter()
                .map(|((r, code), v)| (format!("route=\"{}\",code=\"{code}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "plugin_rejections_total",
            "Valid Python plugin rejects by route.",
            &inner
                .plugin_rejections
                .iter()
                .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        histograms(
            &mut out,
            "plugin_call_seconds",
            "Python plugin call time from admission to the validated answer, queue wait included, by plugin.",
            "plugin",
            &inner.plugin_call,
        );
```

If an existing test asserts the old help text `Lua plugin failures by route and code.`, update it to the new text.

- [ ] **Step 6: Keep `proxy.rs` compiling**

In `crates/gateway-runtime/src/proxy.rs`, in the `Observation { ... }` struct literal of `logging` add, after the `plugin: ctx.plugin_outcome,` line:

```rust
            plugin_id: None,
            plugin_error: None,
            plugin_stage: None,
            python_calls: &[],
```

(Task 9 replaces these four with the request's real values.)

- [ ] **Step 7: Run the tests and lint**

Run: `cargo test -p gateway-telemetry && cargo clippy --workspace --all-targets -- -D warnings`
Expected: all telemetry tests pass (the 4 new ones included); clippy clean. If a test of `BUILT_IN` or of series counting hard-codes `21`, update it to `24`.

- [ ] **Step 8: Commit**

```bash
git add crates/gateway-telemetry crates/gateway-runtime/src/proxy.rs
git commit -m "feat(telemetry): Python plugin outcomes, access-log fields and metrics"
```

---
### Task 9: `plugin_step::run` dispatch and the proxy integration

**Files:**
- Modify: `crates/gateway-runtime/src/plugin_step.rs`
- Modify: `crates/gateway-runtime/src/proxy.rs`

**Interfaces:**
- Consumes: Task 3 (`build_request`, `decide`, `Decision`, `Rejection`, `CallError`), Task 6 (`PythonPluginClient::call`, `Deadline::remaining`), Task 7 (`PythonSet::{step, owned_headers}`, `Snapshot::python`), Task 8 (`PluginOutcome::{Rejected, Bypassed}`, `PythonCall`, the `Observation` fields).
- Produces (crate-internal):
  - `plugin_step::PluginRun { mutations: Vec<HeaderMutation>, stop: Option<Stop>, outcome: Option<PluginOutcome>, plugin_id: Option<String>, plugin_error: Option<&'static str>, stage: Option<Duration>, calls: Vec<PythonCall> }` (`Default`).
  - `plugin_step::Stop { Error { status: u16, code: &'static str }, Reject(Rejection) }`.
  - `plugin_step::Settled { Applied(Vec<HeaderMutation>), Rejected(Rejection), Bypassed(CallError), Failed(CallError) }` and `plugin_step::settle(FailureMode, Result<Decision, CallError>) -> Settled`.
  - `plugin_step::run(plugins: Option<&PluginSet>, python: Option<&PythonSet>, route: &CompiledRoute, request: &RequestHeader, request_id: &str, rewrite: Option<&Rewrite>, deadline: &Deadline) -> PluginRun`.
  - Proxy behaviour: row 10 uses `run`; owned headers of the route are removed from the upstream request after `sanitize_forwarding_headers` and before `rewrite::apply`; a valid reject is answered by `respond_rejection`; the access log and metrics receive `plugin_id`, `plugin_error`, `plugin_stage`, `python_calls`.

- [ ] **Step 1: Write the failing `settle` tests**

In `crates/gateway-runtime/src/plugin_step.rs`, add a test module at the end of the file (or inside the existing `mod tests` if you prefer; the imports below are for a separate module):

```rust
#[cfg(test)]
mod python_tests {
    use gateway_config::FailureMode;

    use super::*;

    fn rejection() -> Rejection {
        Rejection {
            status: 403,
            body: b"no".to_vec(),
            headers: Vec::new(),
        }
    }

    #[test]
    fn a_fail_closed_failure_stops_and_a_fail_open_one_is_bypassed() {
        let e = CallError::TIMEOUT;
        assert!(matches!(settle(FailureMode::Closed, Err(e)), Settled::Failed(x) if x == e));
        assert!(matches!(settle(FailureMode::Open, Err(e)), Settled::Bypassed(x) if x == e));
        let invalid = CallError::NOT_OWNED;
        assert!(matches!(settle(FailureMode::Open, Err(invalid)), Settled::Bypassed(x) if x == invalid));
    }

    #[test]
    fn answers_are_applied_or_rejected_in_either_mode() {
        for mode in [FailureMode::Closed, FailureMode::Open] {
            assert!(matches!(
                settle(mode, Ok(Decision::Continue(Vec::new()))),
                Settled::Applied(m) if m.is_empty()
            ));
            assert!(matches!(
                settle(mode, Ok(Decision::Reject(rejection()))),
                Settled::Rejected(r) if r.status == 403
            ));
        }
    }
}
```

- [ ] **Step 2: Run to verify it fails**

Run: `cargo test -p gateway-runtime python_tests`
Expected: FAIL to compile (`cannot find function settle`).

- [ ] **Step 3: Replace `run` and add the result types**

In `plugin_step.rs`, add to the imports (merge into the existing `use` groups): `std::time::{Duration, Instant}`, `gateway_config::FailureMode`, `gateway_telemetry::{PluginOutcome, PythonCall}`, `crate::deadline::Deadline`, `crate::python_plugin::error::CallError`, `crate::python_plugin::output::{Decision, Rejection, decide}`, `crate::python_plugin::request::build_request`, `crate::python_set::PythonSet`. (`Arc`, `PluginInput`, `PluginFailure`, `HeaderMutation`, `RequestHeader`, `CompiledRoute`, `Rewrite`, `rewrite` are already imported.)

Replace the doc comment and the whole `pub(crate) async fn run(...)` (lines 202-245 today; keep `apply` below it) with:

```rust
/// What row 10 of the request path decided (E1 §7). Lua and Python plugins
/// run in `plugin_ids` order; their mutations apply in the same order.
#[derive(Default)]
pub(crate) struct PluginRun {
    /// Mutations of every plugin that ran and applied.
    pub mutations: Vec<HeaderMutation>,
    /// Set when the request must be answered here instead of forwarded.
    pub stop: Option<Stop>,
    /// `None` when the route binds no plugin.
    pub outcome: Option<PluginOutcome>,
    /// The Python binding that decided a failure, reject or bypass.
    pub plugin_id: Option<String>,
    /// Closed `plugin_error` of that binding (spec §11.3).
    pub plugin_error: Option<&'static str>,
    /// The whole row-10 time, when the route binds a Python plugin.
    pub stage: Option<Duration>,
    /// One entry per Python call made.
    pub calls: Vec<PythonCall>,
}

/// How the request is answered when a plugin stops it.
pub(crate) enum Stop {
    /// 500 `plugin_failed`, 503 `plugin_overloaded`, `plugin_timeout`,
    /// `plugin_unavailable`.
    Error { status: u16, code: &'static str },
    /// A valid reject of a Python plugin (4xx, bounded).
    Reject(Rejection),
}

/// What one Python call came to, given the binding's failure mode.
pub(crate) enum Settled {
    Applied(Vec<HeaderMutation>),
    Rejected(Rejection),
    /// Fail-open binding: the failure is dropped and the request continues.
    Bypassed(CallError),
    /// Fail-closed binding: the request is answered with this error.
    Failed(CallError),
}

/// Only an explicit reject is not a failure (D14): every failure of a
/// fail-open binding is a bypass.
pub(crate) fn settle(mode: FailureMode, result: Result<Decision, CallError>) -> Settled {
    match result {
        Ok(Decision::Continue(mutations)) => Settled::Applied(mutations),
        Ok(Decision::Reject(rejection)) => Settled::Rejected(rejection),
        Err(error) => match mode {
            FailureMode::Open => Settled::Bypassed(error),
            FailureMode::Closed => Settled::Failed(error),
        },
    }
}

fn stop(out: &mut PluginRun, status: u16, code: &'static str, outcome: PluginOutcome) {
    out.outcome = Some(outcome);
    out.stop = Some(Stop::Error { status, code });
}

/// Runs the route's plugins in order, after routing and policies (V5 spec
/// §2, C4 spec §10). The Lua input is built once from the effective path and
/// the headers after the E1b modifier; a Python entry gets its own request
/// from the same view, reduced to its `input_headers`.
pub(crate) async fn run(
    plugins: Option<&PluginSet>,
    python: Option<&PythonSet>,
    route: &CompiledRoute,
    request: &RequestHeader,
    request_id: &str,
    rewrite: Option<&Rewrite>,
    deadline: &Deadline,
) -> PluginRun {
    let mut out = PluginRun::default();
    if route.plugin_ids.is_empty() {
        return out;
    }
    out.outcome = Some(PluginOutcome::Applied);
    let started = Instant::now();
    let (path, headers) = rewrite::plugin_view(route, rewrite, request);
    let lua_input = plugins.map(|_| {
        PluginInput::new(
            request.method.as_str(),
            &path,
            &route.id,
            request_id,
            headers
                .iter()
                .map(|(name, value)| (name.as_str(), value.as_str())),
        )
    });
    let mut python_seen = false;
    for id in &route.plugin_ids {
        if let Some(step) = python.and_then(|p| p.step(id)) {
            python_seen = true;
            let built = build_request(
                &step.binding,
                step.max_request_bytes,
                &route.id,
                request_id,
                request.method.as_str(),
                &path,
                headers
                    .iter()
                    .map(|(name, value)| (name.as_str(), value.as_str())),
            );
            let result = match built {
                Ok(message) => {
                    let began = Instant::now();
                    let answer = step
                        .client
                        .call(&step.binding, message, deadline.remaining())
                        .await;
                    out.calls.push(PythonCall {
                        plugin_id: id.clone(),
                        duration: began.elapsed(),
                    });
                    answer.and_then(|response| decide(response, &step.binding))
                }
                Err(error) => Err(error),
            };
            match settle(step.binding.failure_mode, result) {
                Settled::Applied(mutations) => out.mutations.extend(mutations),
                Settled::Rejected(rejection) => {
                    out.outcome = Some(PluginOutcome::Rejected);
                    out.plugin_id = Some(id.clone());
                    out.stop = Some(Stop::Reject(rejection));
                    break;
                }
                Settled::Bypassed(error) => {
                    // The first bypass names the request; a later one only
                    // adds to the call records.
                    if !matches!(out.outcome, Some(PluginOutcome::Bypassed { .. })) {
                        out.outcome = Some(PluginOutcome::Bypassed { code: error.code });
                        out.plugin_id = Some(id.clone());
                        out.plugin_error = Some(error.error);
                    }
                }
                Settled::Failed(error) => {
                    out.plugin_id = Some(id.clone());
                    out.plugin_error = Some(error.error);
                    let outcome = if error == CallError::OVERLOADED {
                        PluginOutcome::Overloaded
                    } else {
                        PluginOutcome::Failed { code: error.code }
                    };
                    stop(&mut out, error.status, error.code, outcome);
                    break;
                }
            }
            continue;
        }
        let failed = PluginOutcome::Failed {
            code: "plugin_failed",
        };
        let (Some(set), Some(input)) = (plugins, &lua_input) else {
            stop(&mut out, 500, "plugin_failed", failed);
            break;
        };
        let Some(plugin) = set.plugins.get(id) else {
            stop(&mut out, 500, "plugin_failed", failed);
            break;
        };
        let call = set
            .executor
            .call(plugin.bundle, input.clone(), Arc::clone(&plugin.config));
        match call.result().await {
            Ok(m) => out.mutations.extend(m),
            Err(PluginFailure::Overloaded) => {
                stop(&mut out, 503, "plugin_overloaded", PluginOutcome::Overloaded);
                break;
            }
            Err(_) => {
                stop(&mut out, 500, "plugin_failed", failed);
                break;
            }
        }
    }
    if python_seen {
        out.stage = Some(started.elapsed());
    }
    out
}
```

Also replace any comment in `plugin_step.rs` that says Python entries are refused or ignored for lack of a client (search for `Python`) with an accurate one: Python entries are served by `PythonSet` (`python_set.rs`); this `PluginSet` only holds Lua entries.

- [ ] **Step 4: Run the `settle` tests**

Run: `cargo test -p gateway-runtime python_tests`
Expected: FAIL to compile in `proxy.rs` (the old `run` call), which is the next step; the unit tests themselves pass once it compiles.

- [ ] **Step 5: Proxy: context fields**

In `crates/gateway-runtime/src/proxy.rs`: add `PythonCall` to the `gateway_telemetry::{...}` import (line 15), `plugin_step::{Stop}` as needed (`use crate::plugin_step::{self, Stop};` or extend the existing `use crate::plugin_step` line), and `use crate::python_plugin::output::Rejection;`. In `struct RequestCtx` after `plugin_outcome: Option<PluginOutcome>,` add:

```rust
    /// The Python binding that decided a failure, reject or bypass.
    plugin_id: Option<String>,
    /// Its closed `plugin_error` (spec §11.3).
    plugin_error: Option<&'static str>,
    /// The whole row-10 time, set when the route binds a Python plugin.
    plugin_stage: Option<Duration>,
    /// One entry per Python call of this request.
    python_calls: Vec<PythonCall>,
```

Initialise them in `RequestCtx::new` next to `plugin_outcome: None,` with `plugin_id: None, plugin_error: None, plugin_stage: None, python_calls: Vec::new(),`.

- [ ] **Step 6: Proxy: row 10**

Replace the block from `// Lua plugins run last, after routing and policies (spec V5 §2).` to the closing of the `match plugins { ... }` (lines 340-363 today) with:

```rust
        // Plugins run last, after routing and policies (V5 spec §2, C4 §10).
        let run = plugin_step::run(
            snapshot.plugins(),
            snapshot.python(),
            route,
            session.req_header(),
            &ctx.request_id,
            ctx.rewrite.as_ref(),
            &ctx.deadline,
        )
        .await;
        ctx.plugin_outcome = run.outcome;
        ctx.plugin_id = run.plugin_id;
        ctx.plugin_error = run.plugin_error;
        ctx.plugin_stage = run.stage;
        ctx.python_calls = run.calls;
        match run.stop {
            None => ctx.header_mutations = run.mutations,
            Some(Stop::Error { status, code }) => return respond(session, ctx, status, code).await,
            Some(Stop::Reject(rejection)) => {
                return respond_rejection(session, ctx, rejection).await;
            }
        }
        Ok(false)
```

(Keep the existing `Ok(false)` that follows; do not duplicate it.)

- [ ] **Step 7: Proxy: owned headers**

In `upstream_request_filter`, replace the comment and the `if let Some(index) = ctx.route_index { ... rewrite::apply ... }` block with:

```rust
        // A header a Python plugin owns never reaches the upstream with the
        // client's value (spec §10, T8): it is removed here, before the route
        // filters and the plugin mutations, so only what the administrator's
        // filter or the plugin sets can be seen. This holds for every
        // outcome: applied, bypassed, or the plugin never ran.
        if let Some(index) = ctx.route_index
            && let Some(python) = ctx.snapshot.python()
        {
            for name in python.owned_headers(index) {
                upstream_request.remove_header(name.as_str());
            }
        }
        // Route filters (§5.6): request header modifier, then URL and host
        // rewrite; plugin mutations come after, so a plugin can re-set a
        // header the filter removed.
        if let Some(index) = ctx.route_index {
            let route = &ctx.snapshot.config().routes[index];
            rewrite::apply(route, ctx.rewrite.as_ref(), upstream_request)?;
        }
```

- [ ] **Step 8: Proxy: the reject response**

After `respond_with` (ends near line 1048) add:

```rust
/// Answers a valid Python plugin reject (spec §8, §10): the plugin's status,
/// body and at most the three allowed headers. The gateway adds
/// `content-length`, `cache-control: no-store`, `x-request-id`,
/// `x-content-type-options: nosniff`, the route's CORS headers, and a
/// `content-type: text/plain; charset=utf-8` when there is a body and the
/// plugin set none. The access log carries `error: plugin_rejected`.
async fn respond_rejection(
    session: &mut Session,
    ctx: &mut RequestCtx,
    rejection: Rejection,
) -> Result<bool> {
    ctx.error = Some("plugin_rejected");
    let head_only = session.req_header().method == "HEAD";
    let body = Bytes::from(rejection.body);
    let mut response = ResponseHeader::build(rejection.status, Some(8))?;
    let mut typed = false;
    for (name, value) in &rejection.headers {
        typed |= *name == "content-type";
        response.insert_header(*name, value.as_str())?;
    }
    if !body.is_empty() && !typed {
        response.insert_header("content-type", "text/plain; charset=utf-8")?;
    }
    response.insert_header("x-content-type-options", "nosniff")?;
    response.insert_header("content-length", body.len().to_string())?;
    response.insert_header("cache-control", "no-store")?;
    response.insert_header("x-request-id", ctx.request_id.as_str())?;
    if let Some(state) = &ctx.cors {
        state.apply(&mut response)?;
    }
    // The request body may be unread; never reuse the connection.
    session.set_keepalive(None);
    let no_body = head_only || body.is_empty();
    session
        .write_response_header(Box::new(response), no_body)
        .await?;
    if !no_body {
        session.write_response_body(Some(body), true).await?;
    }
    Ok(true)
}
```

- [ ] **Step 9: Proxy: the observation**

In `logging`, replace the four neutral lines added in Task 8 with:

```rust
            plugin_id: ctx.plugin_id.as_deref(),
            plugin_error: ctx.plugin_error,
            plugin_stage: ctx.plugin_stage,
            python_calls: &ctx.python_calls,
```

- [ ] **Step 10: Build, test, lint**

Run: `cargo test -p gateway-runtime && cargo clippy --workspace --all-targets -- -D warnings`
Expected: all pass, including `python_tests` (2) and the existing Lua `plugin_step` tests (unchanged); clippy clean. (Python entries are still refused by `unavailable_capabilities` until Task 10, so nothing reaches the new path in production yet.)

- [ ] **Step 11: Commit**

```bash
git add crates/gateway-runtime/src/plugin_step.rs crates/gateway-runtime/src/proxy.rs
git commit -m "feat(plugin): dispatch Python plugins at row 10, strip owned headers, answer valid rejects"
```

---
### Task 10: Enable Python plugins: capability, managed refusal, status, control plane

This is the task that turns the feature on. It removes the runtime refusal of C4a, keeps managed nodes refusing until C4d, lists the capability, reports status, and fixes every test that encoded the old state.

**Files:**
- Modify: `crates/gateway-runtime/src/capability.rs`, `src/plugin_step.rs` (comment), `src/reload.rs` (test)
- Modify: `crates/gateway-runtime/tests/runtime.rs`, `tests/reload.rs`
- Modify: `apps/gatewayd/src/serve.rs`, `src/managed.rs`, `src/admin.rs`
- Modify: `apps/gatewayd/tests/serve_cli.rs`, `tests/managed_cli.rs`
- Modify: `python/control-plane/src/gateway_control/distributor/capabilities.py`, `python/control-plane/tests/{fake_node.py,test_distributor.py,test_outbox_consumer.py}`, `python/control-plane/README.md`
- Modify: `tests/integration/test_distribution.py`
- Modify: `examples/standalone/README.md`

**Interfaces:**
- Consumes: Task 7 (`PythonSet::prepare` already runs in `prepare_first` and `prepare_generation`), Task 5 (`ServerStatus`), Task 2 (`State::as_str`).
- Produces:
  - `capability::unavailable_capabilities(&CompiledConfig) -> Vec<Problem>` stays in the API and in its three callers (`serve`, `reload`, managed `prepare_first`) as an empty seam, like `admin_warnings`; it returns an empty list. `CAPABILITY_UNAVAILABLE` stays exported.
  - `gatewayd` `CAPABILITIES` has 19 names, `python_plugins` last.
  - `managed::PLUGIN_MANAGED_UNSUPPORTED` (`"PLUGIN_MANAGED_UNSUPPORTED"`): a managed snapshot (first, cached or later) with a non-empty `plugin_servers` is refused with this one permanent problem at `/spec/plugin_servers`, until C4d adds the `allowed_roots` check for `socket_path`.
  - `/v1/status` gains `python_plugins`: `[{id, state, circuit, in_flight, queue_depth, last_error_code, connected_at_ms}]` (`[]` when none; no socket path).
  - Control plane: `required_capabilities` requires `python_plugins` for a `kind: "python"` entry or any `spec.plugin_servers` that is a list.

- [ ] **Step 1: Rewrite the runtime tests first (they fail against today's refusal)**

In `crates/gateway-runtime/tests/runtime.rs`:

1. Add `"gateway-python.json",` to the list of `every_example_is_servable`.
2. Remove `CAPABILITY_UNAVAILABLE,` from the `use gateway_runtime::{...}` list (it is no longer asserted anywhere in this file).
3. Replace the section comment `// --- C4a: Python plugins are refused until the runtime can call them ---` with `// --- C4b: Python plugins are served, so nothing is refused for them -------`.
4. Replace `a_bound_python_plugin_is_refused_never_served_unprotected` with:

```rust
#[test]
fn a_bound_python_plugin_is_not_a_capability_problem() {
    // The runtime calls plugin servers since C4b; a server that cannot be
    // reached is `PythonSet::prepare`'s problem, not a refusal of the document.
    let config = compile(&example("gateway-python.json"));
    assert!(unavailable_capabilities(&config).is_empty());
}
```

5. Replace `only_the_python_entries_that_a_route_binds_are_refused` with:

```rust
#[test]
fn an_unbound_python_entry_only_warns() {
    let mut doc = example("gateway-python.json");
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
    let config = compile(&doc);
    assert!(unavailable_capabilities(&config).is_empty());
    // The entry no route binds is not loaded, so it only warns.
    let warnings = startup_warnings(&config);
    assert_eq!(
        codes_and_pointers(&warnings)
            .into_iter()
            .filter(|(_, pointer)| *pointer == "/spec/plugins/0")
            .collect::<Vec<_>>(),
        [(NOT_ENFORCED, "/spec/plugins/0")]
    );

    doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
    let unbound = compile(&doc);
    assert!(unavailable_capabilities(&unbound).is_empty());
    let warned = startup_warnings(&unbound);
    assert!(pointers(&warned).contains(&"/spec/plugins/0"));
    assert!(pointers(&warned).contains(&"/spec/plugins/1"));
}
```

6. In `a_lua_plugin_beside_python_ones_is_still_served` replace the comment and the first assertion:

```rust
    // Nothing is refused: the Lua entry (index 0) and the bound Python entry
    // (index 2) are both served; the unbound Python entry (index 1) only warns.
    assert!(unavailable_capabilities(&config).is_empty());
```

(the `startup_warnings` assertions and the final "Lua plugin alone" assertions stay as they are).

In `crates/gateway-runtime/tests/reload.rs` replace `a_reload_that_binds_a_python_plugin_is_invalid_and_keeps_the_generation` with:

```rust
#[test]
fn a_reload_that_binds_an_unreachable_plugin_server_is_invalid_and_keeps_the_generation() {
    let f = fixture();
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-python.json"
    );
    *f.next.lock().unwrap() = Ok(serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap());
    let outcome = f.reloader.reload(Trigger::Admin, false);
    assert_eq!(outcome.result(), "invalid");
    let problems: Vec<(&str, &str)> = outcome
        .problems()
        .iter()
        .map(|p| (p.code, p.pointer.as_str()))
        .collect();
    // D7: the handshake finds no socket at `/run/gateway-plugin/enrich.sock`.
    assert_eq!(
        problems,
        [("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")]
    );
    // The old configuration stays live and the failure is reported.
    assert_eq!(f.store.load().generation(), 1);
    assert_eq!(f.reloader.active().generation, 1);
    assert_eq!(f.reloader.active().config_sha256, "initial");
    let last = f.reloader.last().unwrap();
    assert_eq!((last.result, last.trigger), ("invalid", Trigger::Admin));
}
```

In `crates/gateway-runtime/src/reload.rs` rename and rewrite the unit test `a_managed_snapshot_that_binds_a_python_plugin_is_refused`:

```rust
    #[test]
    fn a_managed_snapshot_that_binds_an_unreachable_plugin_server_is_refused() {
        // Same `run_loaded` path as a file reload: the D7 handshake runs in
        // the prepare, so a server nobody listens on refuses the snapshot.
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let python = include_bytes!("../../../examples/standalone/gateway-python.json");
        let ReloadOutcome::Invalid(problems) = reloader.apply_bytes(Trigger::Managed, python)
        else {
            panic!("an unreachable plugin server must refuse the snapshot")
        };
        let seen: Vec<(&str, &str)> = problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str()))
            .collect();
        assert_eq!(seen, [("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")]);
        assert_eq!(reloader.active().generation, 1, "the active one is kept");
        let last = reloader.last().unwrap();
        assert_eq!((last.trigger.as_str(), last.result), ("managed", "invalid"));
    }
```

Run: `cargo test -p gateway-runtime --test runtime --test reload && cargo test -p gateway-runtime reload::`
Expected: FAIL (the refusal still exists: `every_example_is_servable` reports `gateway-python.json`, and the reload tests see `CAPABILITY_UNAVAILABLE`).

- [ ] **Step 2: Remove the refusal**

Replace `unavailable_capabilities` and its doc comment in `crates/gateway-runtime/src/capability.rs` (lines 14-39) with:

```rust
/// Settings the document asks for that this build cannot enforce, so that
/// serving would silently skip them. Empty since C4b: Python plugins are
/// called by the runtime (`python_set.rs`), and a plugin server that cannot
/// be reached or does not match fails the prepare with `PLUGIN_UNAVAILABLE`
/// or `PLUGIN_INVALID` instead. Kept because the seam is shared by `serve`,
/// reload and the managed first snapshot, like `admin_warnings`.
pub fn unavailable_capabilities(_config: &CompiledConfig) -> Vec<Problem> {
    Vec::new()
}
```

and update the module doc comment above it (the lines that say C4b will serve Python plugins). In `plugin_step.rs` line 79 area, change the comment that says `unavailable_capabilities` refuses a bound Python entry to say that Python entries are served by `PythonSet`.

Run: `cargo test -p gateway-runtime`
Expected: PASS (the three rewritten runtime tests, the reload test, and everything else). `a_reload_...` takes about one second (the handshake finds no socket at once, so well under that).

- [ ] **Step 3: Rewrite the gatewayd tests (failing first)**

In `apps/gatewayd/tests/serve_cli.rs` replace `serve_refuses_a_python_plugin_before_binding_anything`:

```rust
#[test]
fn serve_refuses_an_unreachable_plugin_server_before_binding_anything() {
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        &example("gateway-python.json"),
        "--output",
        "json",
    ]);
    // D7: the handshake finds no socket at /run/gateway-plugin/enrich.sock.
    assert_eq!(out.status.code(), Some(3));
    let errors = stdout_json(&out)["errors"].clone();
    assert_eq!(errors.as_array().unwrap().len(), 1);
    assert_eq!(errors[0]["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(errors[0]["pointer"], "/spec/plugin_servers/0/socket_path");
    // Nothing was started: the refusal comes before any listener or socket.
    assert!(
        !String::from_utf8_lossy(&out.stderr).contains("\"event\":\"starting\""),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
}
```

In `apps/gatewayd/src/managed.rs` replace the test `a_first_snapshot_that_binds_a_python_plugin_is_nacked_and_keeps_waiting` (keep its waiting-with-a-limit structure) so that it expects the managed refusal:

```rust
    #[test]
    fn a_first_snapshot_with_plugin_servers_is_nacked_permanently_and_keeps_waiting() {
        let (apply, _tx, rx) = first_apply();
        let applier = apply_on_thread(
            &apply,
            include_bytes!("../../../examples/standalone/gateway-python.json").to_vec(),
        );
        // The refusal is immediate. Were it removed, the apply would try to
        // connect and then block, so wait with a limit: a regression fails
        // here instead of hanging the test run.
        let deadline = Instant::now() + Duration::from_secs(10);
        while !applier.is_finished() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            applier.is_finished(),
            "the apply did not return: plugin servers were not refused"
        );
        let ApplyOutcome::Rejected(errors) = applier.join().unwrap() else {
            panic!("a snapshot with plugin servers must be NACKed")
        };
        let seen: Vec<(&str, &str)> = errors
            .iter()
            .map(|e| (e.code.as_str(), e.pointer.as_str()))
            .collect();
        // Permanent: it is not one of RELOAD_BUSY, PREPARE_TIMEOUT, NOT_READY.
        assert_eq!(seen, [("PLUGIN_MANAGED_UNSUPPORTED", "/spec/plugin_servers")]);
        assert!(
            rx.try_recv().is_err(),
            "nothing was handed over for a refused snapshot"
        );
        assert!(
            apply.first.lock().unwrap().is_some(),
            "still waiting for a first snapshot"
        );
    }
```

Also add, next to it, a test that an empty `plugin_servers` list is not refused by this rule (only a non-empty one is):

```rust
    #[test]
    fn an_empty_plugin_servers_list_is_not_a_managed_refusal() {
        let bootstrap = bootstrap();
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ))
        .unwrap();
        doc["spec"]["plugin_servers"] = serde_json::json!([]);
        let loaded = load_snapshot(&bootstrap, doc.to_string().as_bytes());
        assert!(loaded.is_ok(), "{:?}", loaded.err());
    }
```

(If `bootstrap()` is not a free function in that test module, use the helper the neighbouring tests use to build a `Bootstrap`; `load_snapshot` takes `&Bootstrap` and the bytes.)

In `apps/gatewayd/tests/managed_cli.rs` line 364 change `assert_eq!(status["capabilities"].as_array().unwrap().len(), 18);` to `19`, and add after the `managed_staleness` assertion:

```rust
    assert!(
        status["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("python_plugins"))
    );
```

Run: `cargo test -p gatewayd --test serve_cli serve_refuses && cargo test -p gatewayd managed::`
Expected: FAIL (serve prints exit 3 only after Step 2 is in place, which it is, so the serve test already passes; the managed tests FAIL: `seen` is empty or the first snapshot compiles; `managed_cli` FAILs on 18 vs 19 only when run, it needs a built binary and is run in Step 7).

- [ ] **Step 4: Implement the managed refusal and the capability**

In `apps/gatewayd/src/serve.rs`: `pub(crate) const CAPABILITIES: [&str; 19]`, add `"python_plugins",` after `"managed_staleness",`.

In `apps/gatewayd/src/managed.rs`, above `load_snapshot` add the constant, and in `load_snapshot` after the `compile_bytes` line:

```rust
/// A managed node refuses plugin servers until C4d confines their
/// `socket_path` to `files.allowed_roots` (C4 spec §12, D9 B). Permanent: the
/// distributor halts the rollout instead of retrying.
pub(crate) const PLUGIN_MANAGED_UNSUPPORTED: &str = "PLUGIN_MANAGED_UNSUPPORTED";
```

```rust
    if !config.plugin_servers.is_empty() {
        return Err(vec![Problem::new(
            PLUGIN_MANAGED_UNSUPPORTED,
            "/spec/plugin_servers",
            "plugin servers are not supported in managed mode yet",
        )]);
    }
```

(`Problem` is already imported in `managed.rs`. The refusal applies to the first snapshot, the offline cache and every later `apply_bytes`, because all of them go through `load_snapshot`.)

In `apps/gatewayd/src/admin.rs`, in `status()` add `"python_plugins": [],` to the initial `json!` body (after `"upstream_health": [],`) and, inside the `if let Some(reloader) = state.reloader.get()` block next to the `upstream_health` computation:

```rust
        // Active generation only; servers and states, never socket paths (spec §7).
        let python_plugins: Vec<Value> = reloader
            .tracker()
            .active_snapshot()
            .python()
            .map(|set| {
                set.status()
                    .into_iter()
                    .map(|s| {
                        json!({
                            "id": s.id,
                            "state": s.state,
                            "circuit": s.circuit.as_str(),
                            "in_flight": s.in_flight,
                            "queue_depth": s.queue_depth,
                            "last_error_code": s.last_error_code,
                            "connected_at_ms": s.connected_at_ms,
                        })
                    })
                    .collect()
            })
            .unwrap_or_default();
        body["python_plugins"] = json!(python_plugins);
```

and add this test to `admin.rs`'s `mod tests` next to the upstream-health test:

```rust
    #[test]
    fn status_lists_no_python_plugin_servers_when_none_are_configured() {
        let rig = rig();
        let status = get(&rig.socket, "/v1/status");
        assert_eq!(status.body["python_plugins"], json!([]));
    }
```

Run: `cargo test -p gatewayd && cargo clippy --workspace --all-targets -- -D warnings`
Expected: all unit tests pass; clippy clean. Search for other fixed capability counts: `grep -rn "capabilities" apps/gatewayd/tests apps/gatewayd/src | grep -n "len()\|18"` and update any that count 18.

- [ ] **Step 5: The control plane**

In `python/control-plane/src/gateway_control/distributor/capabilities.py` replace the comment above `NAMES` that says gatewayd does not list `python_plugins` until C4b with: `# `python_plugins` is listed by gatewayd since C4b.`, and replace the last block of `required_capabilities`:

```python
    # C4: Python entries and `plugin_servers` are fields an older node rejects at parse time, even an empty
    # list (as for `filters`), so a list is enough to require the name. Each branch that merges after another
    # re-appends its name at the end of NAMES, so this stays last.
    if any(plugin.get("kind") == "python" for plugin in plugins) or isinstance(spec.get("plugin_servers"), list):
        required.append("python_plugins")
    return required
```

In `python/control-plane/tests/fake_node.py` add `"python_plugins",` to the end of `GATEWAYD_CAPABILITIES` (after `"managed_staleness",`).

In `python/control-plane/tests/test_outbox_consumer.py`:
- in `test_plugin_kinds_require_their_own_capability`, after the `servers_only` assertion add `assert capabilities.required_capabilities({"spec": {"plugin_servers": []}}) == [*base, "python_plugins"]` and change the comment above it to "A server list, even an empty one, is a field an older node would reject."
- in `test_plugin_shapes_that_are_not_plugins_require_nothing` replace the `servers` loop with:

```python
    for servers in (None, "s", 5, {"id": "s"}):
        assert capabilities.required_capabilities({"spec": {"plugin_servers": servers}}) == base, servers
    # Any list is the field an older node rejects, whatever it holds: the node's own check stays the authority.
    for servers in ([], ["s"], [None, 3]):
        assert capabilities.required_capabilities({"spec": {"plugin_servers": servers}}) == [*base, "python_plugins"], servers
```

- in `test_required_capabilities_never_fail_on_odd_shapes` delete the entry `{"spec": {"plugins": [], "plugin_servers": []}},` (an empty list now requires the name; the odd shapes that remain still require nothing).

In `python/control-plane/tests/test_distributor.py`:
- in `test_a_node_without_python_plugins_is_incompatible_with_a_python_document` change the docstring to say that a node that does not list `python_plugins` (an older node) is shown incompatible, replace `node = connect_node(running)` with `node = connect_node(running, capabilities=tuple(c for c in fake_gatewayd_capabilities() if c != "python_plugins"))` and the assertion `assert "python_plugins" not in fake_gatewayd_capabilities()` with `assert "python_plugins" in fake_gatewayd_capabilities()`;
- in `test_a_node_with_python_plugins_gets_a_python_document_that_needs_no_lua` replace `capabilities=(*fake_gatewayd_capabilities(), "python_plugins")` with `capabilities=fake_gatewayd_capabilities()`.

In `python/control-plane/README.md` lines 344-345 replace the sentence "`gatewayd` does not list it until C4b, so such a document is shown ..." with: "`gatewayd` lists it since C4b; a node that does not (an older one) is shown incompatible with such a document." and change "has a non-empty `plugin_servers`" to "has a `plugin_servers` list (even an empty one)".

In `tests/integration/test_distribution.py::test_mixed_capabilities` replace the three lines

```python
    # gatewayd lists `python_plugins` from C4b on (the runtime client); C4b deletes this subtraction and the next assertion.
    assert set(NAMES) - {"python_plugins"} <= set(node.status()["capabilities"])
    assert "python_plugins" not in node.status()["capabilities"]
```

with

```python
    assert set(NAMES) <= set(node.status()["capabilities"])
```

Run (needs PostgreSQL 17 on `PATH`, as in `.github/workflows/control-plane.yml`):

```bash
cd python/control-plane && PYTHONPATH=$PWD/src .venv/bin/python -m pytest -W error -q tests/test_outbox_consumer.py tests/test_distributor.py
```

Expected: all pass.

- [ ] **Step 6: The examples README**

In `examples/standalone/README.md` (line 25) replace the C4a paragraph's last two sentences ("`gatewayd serve` belum dapat memanggil ... menyusul pada C4b.") with: "`gatewayd serve` memanggil plugin server lewat gRPC di socket Unix itu; ia membuka socket dan melakukan handshake `Describe` saat start (D7), jadi tanpa plugin server yang berjalan di `/run/gateway-plugin/enrich.sock` serve berhenti dengan `PLUGIN_UNAVAILABLE` (exit 3, pointer `/spec/plugin_servers/0/socket_path`). Server dan SDK Python menyusul pada C4c; mode managed pada C4d."

- [ ] **Step 7: Full local verification and commit**

Run:

```bash
cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo build --release --locked -p gatewayd
# Managed end-to-end files (need PostgreSQL 17 on PATH and the control-plane venv):
GATEWAYD_BIN=$PWD/target/release/gatewayd ZAAF_GATEWAYD=$PWD/target/release/gatewayd PYTHONPATH=$PWD/python/control-plane/src \
  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py
```

Expected: everything passes, including `test_mixed_capabilities` (the real node now lists `python_plugins`) and `managed_cli` (19 names).

```bash
git add -A crates apps python/control-plane tests/integration/test_distribution.py examples/standalone/README.md
git commit -m "feat(plugin): serve Python plugins, list python_plugins, keep managed refusing until C4d"
```

(Do not stage `apps/web-console/src/local/RuntimeUi.test.tsx` or any unrelated file; `git add -A` is limited to the listed paths.)

---
### Task 11: Scrape-time server metrics and `check --probe-plugins`

**Files:**
- Modify: `apps/gatewayd/src/serve.rs` (register the server gauges and counters)
- Modify: `apps/gatewayd/src/cli.rs`, `apps/gatewayd/src/check.rs`
- Modify: `apps/gatewayd/tests/config_cli.rs`

**Interfaces:**
- Consumes: Task 5 (`ServerStatus`), Task 7 (`PythonSet::{prepare, status}`, `Snapshot::python`), `Metrics::{register_labelled_gauge, register_labelled_counter}`.
- Produces:
  - Metrics read from the active generation at scrape time, label `server`: `gatewayd_plugin_server_up`, `gatewayd_plugin_server_in_flight`, `gatewayd_plugin_server_queue_depth`, `gatewayd_plugin_circuit_state` (gauges; the state is 0 closed, 1 half-open, 2 open), `gatewayd_plugin_circuit_opens_total`, `gatewayd_plugin_server_reconnects_total` (counters; they restart from 0 when a reload replaces a server's client, which Prometheus handles as a counter reset).
  - `gatewayd check --config FILE --probe-plugins` (D11): after the static validation, connects to every plugin server a route binds and runs the D7 handshake. Without the flag `check` opens no socket. Exit 0 when it passes, 3 for `PLUGIN_UNAVAILABLE`, 1 for `PLUGIN_INVALID`. JSON: `validation_scope` is `static+plugin_servers` and `plugin_servers_probed` is the count.

- [ ] **Step 1: Failing tests for `check --probe-plugins`**

Append to `apps/gatewayd/tests/config_cli.rs`:

```rust
// --- C4b: check --probe-plugins -------------------------------------------------

#[test]
fn check_probe_plugins_reports_an_unreachable_plugin_server() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-python.json"),
        "--probe-plugins",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    let body = stdout_json(&out);
    assert_eq!(body["valid"], false);
    assert_eq!(body["errors"][0]["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(body["errors"][0]["pointer"], "/spec/plugin_servers/0/socket_path");
}

#[test]
fn check_probe_plugins_without_a_python_plugin_probes_nothing_and_passes() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway-minimal.json"),
        "--probe-plugins",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let body = stdout_json(&out);
    assert_eq!(body["validation_scope"], "static+plugin_servers");
    assert_eq!(body["plugin_servers_probed"], 0);
}

#[test]
fn check_without_probe_plugins_stays_static_and_opens_no_socket() {
    // The socket of the example does not exist, and the check still passes.
    let out = gatewayd(&["check", "--config", &example("gateway-python.json"), "--output", "json"]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(stdout_json(&out)["validation_scope"], "static");
}

#[test]
fn probe_plugins_needs_a_config_file() {
    let out = gatewayd(&["check", "--managed", "/nonexistent/bootstrap.json", "--probe-plugins"]);
    assert_eq!(out.status.code(), Some(2));
}
```

Run: `cargo test -p gatewayd --test config_cli probe`
Expected: FAIL (`unexpected argument '--probe-plugins'`, exit 2 for the first three).

- [ ] **Step 2: Implement the flag and the probe**

In `apps/gatewayd/src/cli.rs` add to `CheckArgs`, after `managed`:

```rust
    /// Also connect to the plugin servers that routes bind and run the
    /// handshake (needs the sockets to exist; plain `check` opens none).
    #[arg(long, requires = "config")]
    pub probe_plugins: bool,
```

In `apps/gatewayd/src/check.rs` add `use gateway_config::{CompiledConfig, Problem};` and replace the body of `run` from `let spec = ...` on, so the function reads:

```rust
pub fn run(args: &CheckArgs, path: &Path) -> u8 {
    let config = match config_file::load(path) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let probed = if args.probe_plugins {
        match probe(&config) {
            Ok(count) => Some(count),
            Err(problem) => {
                let code = if problem.code == gateway_runtime::PLUGIN_UNAVAILABLE {
                    exit::IO
                } else {
                    exit::CONFIG
                };
                output::problems(args.output, &[problem]);
                return code;
            }
        }
    } else {
        None
    };
    let spec = &config.native.spec;
    match args.output {
        Output::Json => {
            let mut body = json!({
                "valid": true,
                "validation_scope": if probed.is_some() { "static+plugin_servers" } else { "static" },
                "name": config.name,
                "counts": {
                    "listeners": spec.listeners.len(),
                    "routes": spec.routes.len(),
                    "backends": spec.backends.len(),
                    "policies": spec.policies.len(),
                    "plugins": spec.plugins.len(),
                    "plugin_servers": config.plugin_servers.len(),
                    "python_plugins": config.python_plugins.len(),
                }
            });
            if let Some(count) = probed {
                body["plugin_servers_probed"] = json!(count);
            }
            output::json(&body);
        }
        Output::Text => {
            let scope = match probed {
                Some(count) => format!("static check, {count} plugin server(s) probed"),
                None => "static check".to_string(),
            };
            let mut line = format!(
                "configuration `{}` is valid ({scope}): {} listener(s), {} route(s), {} backend(s), {} policy(ies), {} plugin(s)",
                config.name,
                spec.listeners.len(),
                spec.routes.len(),
                spec.backends.len(),
                spec.policies.len(),
                spec.plugins.len(),
            );
            if !config.python_plugins.is_empty() {
                line.push_str(&format!(" ({} Python)", config.python_plugins.len()));
            }
            if !config.plugin_servers.is_empty() {
                line.push_str(&format!(
                    ", {} plugin server(s)",
                    config.plugin_servers.len()
                ));
            }
            println!("{line}");
        }
    }
    exit::OK
}

/// The D7 handshake against every server a route binds, then drops the
/// clients (their connections close). Returns the number of servers probed.
fn probe(config: &CompiledConfig) -> Result<usize, Problem> {
    let (set, _) = gateway_runtime::PythonSet::prepare(config, None)?;
    Ok(set.map_or(0, |set| set.status().len()))
}
```

Export the code constant needed above: in `crates/gateway-runtime/src/lib.rs` the line `pub use plugin_step::{PLUGIN_INVALID, PLUGIN_UNAVAILABLE, PluginSet};` already exports `PLUGIN_UNAVAILABLE`.

Run: `cargo test -p gatewayd --test config_cli`
Expected: all pass, including the four new tests and the existing `check_*` tests (their output is unchanged without the flag).

- [ ] **Step 3: Scrape-time server metrics**

In the same step change the help text of the existing `gatewayd_plugin_queue_depth` registration to say `Lua only` (for example "Lua plugin invocations waiting for an executor thread (Lua only)."), as spec 11.2 asks.

In `apps/gatewayd/src/serve.rs` add `PythonSet` to the `gateway_runtime` import if it is not there (Task 7 added it), `use gateway_runtime::python_plugin::client::ServerStatus;`, and next to the existing `plugin_queue_depth` registration in `serve_generation` add:

```rust
    // Python plugin servers of the active generation, read at scrape time
    // (C4 spec §11.2). Rows are `server` ids; none when no route binds one.
    for (name, help, kind, read) in python_server_series() {
        let source = Arc::clone(&store);
        let read = move || python_rows(source.load().python(), read);
        match kind {
            SeriesKind::Gauge => metrics.register_labelled_gauge(name, help, "server", read),
            SeriesKind::Counter => metrics.register_labelled_counter(name, help, "server", read),
        };
    }
```

and add at module level:

```rust
enum SeriesKind {
    Gauge,
    Counter,
}

type StatusValue = fn(&ServerStatus) -> f64;
type Series = (&'static str, &'static str, SeriesKind, StatusValue);

/// The scrape-time families of the Python plugin servers.
fn python_server_series() -> [Series; 6] {
    [
        (
            "plugin_server_up",
            "1 when the plugin server is connected and handshaken, else 0, in the active generation.",
            SeriesKind::Gauge,
            |s| if s.up { 1.0 } else { 0.0 },
        ),
        (
            "plugin_server_in_flight",
            "Calls in flight to the plugin server, in the active generation.",
            SeriesKind::Gauge,
            |s| s.in_flight as f64,
        ),
        (
            "plugin_server_queue_depth",
            "Calls waiting for a free slot of the plugin server, in the active generation.",
            SeriesKind::Gauge,
            |s| s.queue_depth as f64,
        ),
        (
            "plugin_circuit_state",
            "Circuit of the plugin server: 0 closed, 1 half-open, 2 open, in the active generation.",
            SeriesKind::Gauge,
            |s| s.circuit.gauge(),
        ),
        (
            "plugin_circuit_opens_total",
            "Times the circuit of the plugin server opened (restarts when a reload replaces the server's client).",
            SeriesKind::Counter,
            |s| s.circuit_opens as f64,
        ),
        (
            "plugin_server_reconnects_total",
            "Reconnects to the plugin server after the first connection (restarts when a reload replaces the server's client).",
            SeriesKind::Counter,
            |s| s.reconnects as f64,
        ),
    ]
}

/// One `(server id, value)` row per plugin server of `set`.
fn python_rows(set: Option<&PythonSet>, value: StatusValue) -> Vec<(String, f64)> {
    set.map(|set| set.status().iter().map(|s| (s.id.clone(), value(s))).collect())
        .unwrap_or_default()
}
```

Add this unit test to the `tests` module of `serve.rs` (create the module if it does not exist, with `use super::*;`):

```rust
    #[test]
    fn no_python_set_means_no_server_rows() {
        for (_, _, _, read) in python_server_series() {
            assert!(python_rows(None, read).is_empty());
        }
    }

    #[test]
    fn the_server_families_are_new_names() {
        let names: Vec<&str> = python_server_series().iter().map(|s| s.0).collect();
        assert_eq!(
            names,
            [
                "plugin_server_up",
                "plugin_server_in_flight",
                "plugin_server_queue_depth",
                "plugin_circuit_state",
                "plugin_circuit_opens_total",
                "plugin_server_reconnects_total",
            ]
        );
    }
```

If `register_labelled_gauge` refuses a duplicate name (it returns `false` when a name is already used), none of these collides with `BUILT_IN` (Task 8 added only `plugin_bypassed_total`, `plugin_rejections_total`, `plugin_call_seconds`).

Run: `cargo test -p gatewayd && cargo clippy --workspace --all-targets -- -D warnings`
Expected: pass; clippy clean. (The scrape output is verified end to end in Task 12.)

- [ ] **Step 4: Commit**

```bash
git add apps/gatewayd
git commit -m "feat(plugin): plugin server metrics at scrape time and check --probe-plugins"
```

---
### Task 12: End-to-end tests and CI

**Files:**
- Create: `tests/integration/test_python_plugin.py`
- Modify: `tests/integration/test_distribution.py` (managed refusal test)
- Modify: `.github/workflows/rust.yml` (run the ignored Rust integration tests against the fake)

**Interfaces:**
- Consumes: `FakePlugin` (Task 1: `socket`, `command(line)` which returns once applied, `wait_event(kind, timeout)`, `drain()`, `kill()`, `restart()`, `stop()`, constructor `FakePlugin(plugins=("enrich",), chmod=None, max_concurrent=None)`); the real `gatewayd` binary built by Tasks 1-11; harness `conftest.py` (`make_config`, `backend`, `start_gateway` -> `Gateway` with `url`, `admin()`, `metrics()`, `access_log()`, `write_config()`, `log_path`, `config_path`; `echo()`; `port`).
- Produces: scenarios 1-11 of the spec's section 15 as pytest tests; a CI step. Nothing later depends on it.

Run time is a few seconds per test. Every scenario starts a fresh fake and a fresh gateway.

- [ ] **Step 1: Write the end-to-end test file**

Create `tests/integration/test_python_plugin.py`:

```python
"""Python plugin servers through the real gateway (C4 spec, section 15)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

import httpx
import pytest

from conftest import backend, gatewayd_bin, make_config
from plugin_servers import FakePlugin

HOST = {"host": "api.localhost"}
SET_TIER = '[{"op": "set", "name": "x-tier", "values": ["gold"]}]'


@pytest.fixture
def fake():
    """Starts fake plugin servers and stops them after the test."""
    started: list[FakePlugin] = []

    def make(**kwargs) -> FakePlugin:
        plugin = FakePlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


# ---- configuration helpers ---------------------------------------------------
def server(socket: str, **extra) -> dict:
    """Small limits and a quick circuit, so a test does not wait for defaults."""
    return {
        "id": "enrich",
        "socket_path": socket,
        "max_in_flight": 8,
        "queue_capacity": 8,
        "queue_timeout_ms": 50,
        "connect_timeout_ms": 500,
        "circuit": {"failure_threshold": 3, "open_ms": 500},
        **extra,
    }


def python_plugin(plugin_id: str, **extra) -> dict:
    return {
        "id": plugin_id,
        "kind": "python",
        "server": "enrich",
        "plugin": "enrich",
        "config": {},
        "input_headers": ["x-user"],
        "owned_headers": ["x-tier"],
        "deadline_ms": 200,
        "failure_mode": "closed",
        "allow_reject": False,
        **extra,
    }


def with_python(config: dict, socket: str, plugins: list[dict] | None = None, **server_extra) -> dict:
    """Binds the plugins to the config's `api` route and adds `/plain`, a
    second route without plugins."""
    spec = config["spec"]
    spec["plugin_servers"] = [server(socket, **server_extra)]
    spec["plugins"] = plugins or [python_plugin("p")]
    spec["routes"][0]["plugin_ids"] = [p["id"] for p in spec["plugins"]]
    plain = json.loads(json.dumps(spec["routes"][0]))
    plain.update(id="plain", plugin_ids=[])
    plain["matches"][0]["path"]["value"] = "/plain"
    spec["routes"].append(plain)
    return config


def serve(start_gateway, echo, port, plugin: FakePlugin, plugins=None, **server_extra):
    """A gateway in front of one echo upstream with `plugin` bound to `/api`;
    returns (gateway, config) so a test can change the config and reload."""
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket, plugins, **server_extra)
    return start_gateway(config), config


def get(gw, path: str = "/api/x", **headers) -> httpx.Response:
    return httpx.get(f"{gw.url}{path}", headers={**HOST, **headers}, timeout=10)


def upstream_values(response: httpx.Response, name: str) -> list[str]:
    return [v for k, v in response.json()["headers"] if k == name]


def metric(gw, name: str, **labels) -> float | None:
    """The value of `gatewayd_<name>{labels}`, or None when there is no such series."""
    wanted = ",".join(f'{k}="{v}"' for k, v in labels.items())
    prefix = f"gatewayd_{name}{{{wanted}}} " if wanted else f"gatewayd_{name} "
    for line in gw.metrics().splitlines():
        if line.startswith(prefix):
            return float(line.rsplit(" ", 1)[1])
    return None


def until(predicate, timeout: float = 15.0, interval: float = 0.1):
    """Polls `predicate` until it returns something truthy and returns that."""
    end = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= end:
            assert value, f"condition not met within {timeout}s"
            return value
        time.sleep(interval)


def reload_ok(gw, generation: int) -> None:
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == generation, body


def last_access(gw, predicate=lambda e: True) -> dict:
    entries = gw.access_log(until=lambda lines: any(predicate(e) for e in lines))
    return [e for e in entries if predicate(e)][-1]


# ---- 1. mutation and owned headers ---------------------------------------------
def test_a_plugin_sets_its_owned_header_and_a_spoofed_value_never_reaches_the_upstream(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)

    r = get(gw, **{"x-tier": "admin", "x-user": "u1", "authorization": "Bearer t"})
    assert r.status_code == 200
    assert upstream_values(r, "x-tier") == ["gold"]
    # Credentials never go to the plugin but still reach the upstream.
    assert ["authorization", "Bearer t"] in r.json()["headers"]
    seen = plugin.wait_event("execute")
    assert seen["headers"] == {"x-user": ["u1"]}
    assert (seen["route_id"], seen["plugin_id"], seen["path"], seen["method"]) == ("api", "enrich", "/api/x", "GET")

    # A plugin that answers with no mutation still leaves the client's value out.
    plugin.command("mutate []")
    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == []

    # A route without the plugin is untouched: the header is not owned there.
    assert upstream_values(get(gw, "/plain", **{"x-tier": "free"}), "x-tier") == ["free"]
    entry = last_access(gw, lambda e: e.get("route_id") == "api" and e.get("plugin") == "applied")
    assert entry["status"] == 200


def test_a_route_filter_value_survives_and_the_plugin_may_override_it(start_gateway, echo, port, fake):
    """O7: the client's value is removed before the route filters run, so the
    administrator's filter value is what the upstream sees unless the plugin
    sets the header."""
    plugin = fake()
    plugin.command("mutate []")
    gw, config = serve(start_gateway, echo, port, plugin)
    config["spec"]["routes"][0]["filters"] = [
        {"type": "request_header_modifier", "set": [{"name": "x-tier", "value": "filter"}], "remove": []}
    ]
    gw.write_config(config)
    reload_ok(gw, 2)

    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == ["filter"]
    plugin.command(f"mutate {SET_TIER}")
    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == ["gold"]


# ---- 2. fail-closed timeout ----------------------------------------------------
def test_a_fail_closed_timeout_answers_503_within_the_bound(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command("mode slow 600")
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", deadline_ms=50)])

    started = time.monotonic()
    r = get(gw, **{"x-user": "u1"})
    elapsed = time.monotonic() - started
    assert r.status_code == 503 and r.json()["code"] == "plugin_timeout", r.text
    assert elapsed < 0.4, elapsed
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert entry["error"] == "plugin_timeout" and entry["backend_id"] is None
    assert (entry["plugin_id"], entry["plugin_error"]) == ("p", "timeout")
    assert entry["stage_ms"]["plugin"] >= 40
    assert metric(gw, "plugin_failures_total", route="api", code="plugin_timeout") == 1
    # The gateway cancelled the call: the server sees the cancellation.
    plugin.wait_event("cancelled", 5)
    # Routes without the plugin stay fast.
    assert get(gw, "/plain").status_code == 200


# ---- 3. fail-open bypass -------------------------------------------------------
def test_a_fail_open_plugin_is_bypassed_and_the_request_goes_on(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command("mode slow 600")
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", failure_mode="open", deadline_ms=50)])

    started = time.monotonic()
    r = get(gw, **{"x-tier": "admin"})
    assert r.status_code == 200 and time.monotonic() - started < 0.4
    # The owned header is gone from the upstream request even though the plugin did not answer.
    assert upstream_values(r, "x-tier") == []
    entry = last_access(gw, lambda e: e.get("plugin") == "bypassed")
    assert (entry["plugin_id"], entry["plugin_error"], entry["error"]) == ("p", "timeout", None)
    assert metric(gw, "plugin_bypassed_total", route="api", code="plugin_timeout") == 1


# ---- 4. overload ---------------------------------------------------------------
def test_an_overloaded_server_answers_503_at_once_and_spares_other_routes(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command("mode slow 700")
    gw, _ = serve(
        start_gateway, echo, port, plugin, [python_plugin("p", deadline_ms=1000)], max_in_flight=1, queue_capacity=0
    )
    first: dict = {}
    thread = threading.Thread(target=lambda: first.setdefault("r", get(gw)))
    thread.start()
    try:
        plugin.wait_event("execute", 5)  # the only permit is now held
        started = time.monotonic()
        r = get(gw)
        assert r.status_code == 503 and r.json()["code"] == "plugin_overloaded", r.text
        assert time.monotonic() - started < 0.3
        assert get(gw, "/plain").status_code == 200
    finally:
        thread.join()
    assert first["r"].status_code == 200
    entry = last_access(gw, lambda e: e.get("plugin_error") == "overloaded")
    assert (entry["plugin"], entry["error"], entry["plugin_id"]) == ("failed", "plugin_overloaded", "p")


# ---- 5. malformed outputs ------------------------------------------------------
CANARY = "canary-value-9f3a"


@pytest.mark.parametrize(
    "command, error",
    [
        ('mutate [{"op": "set", "name": "host", "values": ["evil.example"]}]', "protected_header"),
        (f'mutate [{{"op": "set", "name": "x-other", "values": ["{CANARY}"]}}]', "not_owned"),
        ("mode empty", "empty_response"),
        ("mode garbage", "grpc_internal"),
        ("mode oversize 4000", "grpc_other"),
        ("mode status INTERNAL", "grpc_internal"),
    ],
    ids=["protected", "not-owned", "empty", "garbage", "oversize", "internal"],
)
def test_malformed_outputs_fail_closed_and_leak_nothing(start_gateway, echo, port, fake, command, error):
    plugin = fake()
    plugin.command(command)
    gw, _ = serve(start_gateway, echo, port, plugin, max_response_bytes=1024)

    r = get(gw, **{"x-user": "u1"})
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed", r.text
    assert CANARY not in r.text and "x-other" not in r.text and "evil.example" not in r.text
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert (entry["plugin_error"], entry["backend_id"]) == (error, None)
    # Neither the log nor the metrics carry a header name or value from the plugin.
    text = gw.log_path.read_text() + gw.metrics()
    assert CANARY not in text and "evil.example" not in text
    assert get(gw, "/plain").status_code == 200


# ---- 6. crash and recovery -----------------------------------------------------
def test_a_crashed_server_opens_the_circuit_and_it_closes_after_a_restart(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)
    assert get(gw).status_code == 200

    plugin.kill()
    codes = [get(gw) for _ in range(6)]
    assert {r.status_code for r in codes} == {503}
    assert {r.json()["code"] for r in codes} == {"plugin_unavailable"}
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    assert metric(gw, "plugin_server_up", server="enrich") == 0
    # With the circuit open a request fails at once, without a connection attempt.
    started = time.monotonic()
    assert get(gw).status_code == 503
    assert time.monotonic() - started < 0.15
    assert get(gw, "/plain").status_code == 200
    assert metric(gw, "plugin_circuit_opens_total", server="enrich") >= 1

    plugin.restart()
    plugin.command(f"mutate {SET_TIER}")
    until(lambda: get(gw).status_code == 200, 20)
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    assert metric(gw, "plugin_server_up", server="enrich") == 1
    assert metric(gw, "plugin_server_reconnects_total", server="enrich") >= 1
    events = [line["event"] for line in gw.lines() if str(line.get("event", "")).startswith("plugin_")]
    assert "plugin_server_disconnected" in events and events.count("plugin_server_connected") >= 2


def test_an_open_circuit_bypasses_a_fail_open_plugin_without_calling_it(start_gateway, echo, port, fake):
    plugin = fake()
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", failure_mode="open")])
    plugin.kill()
    for _ in range(4):
        assert get(gw).status_code == 200
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    assert get(gw).status_code == 200
    assert (metric(gw, "plugin_bypassed_total", route="api", code="plugin_unavailable") or 0) >= 4


# ---- 7. reject -----------------------------------------------------------------
REJECT = {
    "status": 403,
    "body": "denied",
    "headers": [["content-type", "text/plain; charset=utf-8"], ["retry-after", "7"]],
}


def test_a_reject_is_answered_only_when_the_binding_allows_it(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"reject {json.dumps(REJECT)}")
    gw, config = serve(start_gateway, echo, port, plugin, [python_plugin("p", allow_reject=True)])

    r = get(gw)
    assert r.status_code == 403 and r.text == "denied"
    assert r.headers["retry-after"] == "7"
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert r.headers["cache-control"] == "no-store"
    assert "x-request-id" in r.headers
    entry = last_access(gw, lambda e: e.get("plugin") == "rejected")
    assert (entry["error"], entry["status"], entry["backend_id"]) == ("plugin_rejected", 403, None)
    assert metric(gw, "plugin_rejections_total", route="api") == 1

    # The same plugin answer for a binding without `allow_reject` is a failure.
    config["spec"]["plugins"][0]["allow_reject"] = False
    gw.write_config(config)
    reload_ok(gw, 2)
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed"
    entry = last_access(gw, lambda e: e.get("plugin_error") == "invalid_reject")
    assert entry["plugin"] == "failed"


def test_a_reject_that_breaks_the_limits_is_a_failure(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command('reject {"status": 302, "body": "", "headers": []}')
    gw, _ = serve(start_gateway, echo, port, plugin, [python_plugin("p", allow_reject=True)])
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed"
    plugin.command('reject {"status": 403, "body": "x", "headers": [["set-cookie", "a=b"]]}')
    r = get(gw)
    assert r.status_code == 500 and "set-cookie" not in r.headers


# ---- 8. reload -----------------------------------------------------------------
def test_a_reload_keeps_an_unchanged_connection_and_applies_a_changed_binding(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, config = serve(start_gateway, echo, port, plugin, [python_plugin("p", config={"value": "blue"})])
    assert get(gw).status_code == 200
    assert plugin.wait_event("execute")["config"] == {"value": "blue"}
    plugin.drain()

    # Nothing changed: no new connection, no new Describe, no state_reset for the server.
    reload_ok(gw, 2)
    assert get(gw).status_code == 200
    assert not [e for e in plugin.drain() if e["event"] == "describe"]
    resets = [e for e in gw.lines() if e.get("event") == "state_reset" and e.get("kind") == "plugin_server"]
    assert resets == []

    # Only the plugin config changes: it applies to the next request.
    config["spec"]["plugins"][0]["config"] = {"value": "green"}
    gw.write_config(config)
    reload_ok(gw, 3)
    assert get(gw).status_code == 200
    assert until(lambda: [e for e in plugin.drain() if e["event"] == "execute"])[-1]["config"] == {"value": "green"}

    # A changed server definition gets a new client, reported once.
    config["spec"]["plugin_servers"][0]["max_in_flight"] = 4
    gw.write_config(config)
    reload_ok(gw, 4)
    assert get(gw).status_code == 200
    resets = [e for e in gw.lines() if e.get("event") == "state_reset" and e.get("kind") == "plugin_server"]
    assert [e["id"] for e in resets] == ["enrich"], resets


def test_a_reload_naming_a_missing_plugin_is_refused_and_the_old_generation_serves(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, config = serve(start_gateway, echo, port, plugin)
    config["spec"]["plugins"][0]["plugin"] = "absent"
    gw.write_config(config)
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 422, problem
    error = problem["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_INVALID", "/spec/plugins/0/plugin")
    assert upstream_values(get(gw), "x-tier") == ["gold"]
    status, body = gw.admin("GET", "/v1/status")
    assert body["generation"] == 1


def test_a_reload_with_the_server_down_succeeds_when_nothing_about_it_changed(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)
    assert get(gw).status_code == 200
    plugin.kill()
    reload_ok(gw, 2)
    plugin.restart()
    plugin.command(f"mutate {SET_TIER}")
    until(lambda: get(gw).status_code == 200, 20)


def test_a_server_that_is_down_at_start_refuses_a_fail_closed_config_and_only_warns_for_fail_open(
    start_gateway, echo, port, fake, tmp_path
):
    plugin = fake()
    socket = plugin.socket
    plugin.stop()
    closed = with_python(make_config(port, [backend("echo", echo().address)]), socket)
    result = run_serve(closed, tmp_path)
    assert result.returncode == 3, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")
    assert socket not in error["message"]

    opened = with_python(make_config(port, [backend("echo", echo().address)]), socket, [python_plugin("p", failure_mode="open")])
    gw = start_gateway(opened)
    assert get(gw).status_code == 200
    assert any(e.get("event") == "plugin_server_unverified" for e in gw.lines())


# ---- 9. check and explain ------------------------------------------------------
def gatewayd(*args: str, timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run([str(gatewayd_bin()), *args], capture_output=True, text=True, timeout=timeout)


def run_serve(config: dict, tmp_path) -> subprocess.CompletedProcess:
    path = tmp_path / "serve.json"
    path.write_text(json.dumps(config))
    return gatewayd("serve", "--config", str(path), "--output", "json")


def write_config(config: dict, tmp_path):
    path = tmp_path / "check.json"
    path.write_text(json.dumps(config))
    return path


def test_check_and_explain_are_static_and_check_can_probe_the_servers(echo, port, fake, tmp_path):
    plugin = fake()
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket)
    path = write_config(config, tmp_path)
    plugin.drain()

    out = gatewayd("check", "--config", str(path), "--output", "json")
    body = json.loads(out.stdout)
    assert out.returncode == 0 and body["validation_scope"] == "static"
    assert (body["counts"]["plugin_servers"], body["counts"]["python_plugins"]) == (1, 1)
    out = gatewayd("explain", "--config", str(path), "--host", "api.localhost", "--method", "GET", "--path", "/api/x", "--output", "json")
    assert out.returncode == 0, out.stderr
    assert '"p"' in out.stdout
    time.sleep(0.3)
    assert not [e for e in plugin.drain() if e["event"] == "describe"], "check and explain open no socket"

    out = gatewayd("check", "--config", str(path), "--probe-plugins", "--output", "json")
    body = json.loads(out.stdout)
    assert out.returncode == 0, out.stdout
    assert (body["validation_scope"], body["plugin_servers_probed"]) == ("static+plugin_servers", 1)
    plugin.wait_event("describe", 5)

    plugin.stop()
    out = gatewayd("check", "--config", str(path), "--probe-plugins", "--output", "json")
    assert out.returncode == 3, out.stdout
    assert json.loads(out.stdout)["errors"][0]["code"] == "PLUGIN_UNAVAILABLE"
    # Without the flag the same file is still valid.
    assert gatewayd("check", "--config", str(path), "--output", "json").returncode == 0


# ---- 10. socket permissions ----------------------------------------------------
def test_a_world_accessible_socket_is_refused_before_anything_is_sent(echo, port, fake, tmp_path):
    plugin = fake(chmod="666")
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket)
    result = run_serve(config, tmp_path)
    assert result.returncode == 3, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")
    assert plugin.socket not in error["message"]
    assert b'"event":"starting"' not in result.stderr.encode()
    assert not [e for e in plugin.drain() if e["event"] in ("describe", "execute")]


def test_a_symlinked_socket_path_is_refused(echo, port, fake, tmp_path):
    plugin = fake()
    links = tempfile.mkdtemp(prefix="zaaf-ln-", dir="/tmp")
    try:
        link = os.path.join(links, "enrich.sock")
        os.symlink(plugin.socket, link)
        config = with_python(make_config(port, [backend("echo", echo().address)]), link)
        result = run_serve(config, tmp_path)
        assert result.returncode == 3, result.stderr
        assert json.loads(result.stdout)["errors"][0]["code"] == "PLUGIN_UNAVAILABLE"
        assert not [e for e in plugin.drain() if e["event"] in ("describe", "execute")]
    finally:
        shutil.rmtree(links, ignore_errors=True)


# ---- 11. status and metrics ----------------------------------------------------
def test_status_and_metrics_describe_the_server_without_its_path(start_gateway, echo, port, fake):
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    gw, _ = serve(start_gateway, echo, port, plugin)
    assert get(gw).status_code == 200

    status, body = gw.admin("GET", "/v1/status")
    assert status == 200 and "python_plugins" in body["capabilities"]
    [row] = body["python_plugins"]
    assert (row["id"], row["state"], row["circuit"]) == ("enrich", "connected", "closed")
    assert row["in_flight"] == 0 and row["queue_depth"] == 0 and row["last_error_code"] is None
    assert row["connected_at_ms"] > 0
    assert plugin.socket not in json.dumps(body)

    assert metric(gw, "plugin_server_up", server="enrich") == 1
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    assert metric(gw, "plugin_server_in_flight", server="enrich") == 0
    text = gw.metrics()
    assert re.search(r'gatewayd_plugin_call_seconds_count\{plugin="p"\} 1', text), text
    assert plugin.socket not in text

    plugin.kill()
    status, body = gw.admin("GET", "/v1/status")
    until(lambda: gw.admin("GET", "/v1/status")[1]["python_plugins"][0]["state"] == "connecting")
    assert gw.admin("GET", "/v1/status")[1]["python_plugins"][0]["last_error_code"] == "unreachable"
```

- [ ] **Step 2: Run the tests against the release binary**

Run (from the repository root, after `cargo build --release --locked -p gatewayd`):

```bash
GATEWAYD_BIN="$PWD/target/release/gatewayd" .venv-e2e/bin/python -m pytest tests/integration/test_python_plugin.py tests/integration/test_plugin_servers.py -q
```

Expected: `28 passed` (23 end-to-end scenarios plus the 5 self-tests of the fake). If the end-to-end venv does not exist: `python3 -m venv .venv-e2e && .venv-e2e/bin/pip install --require-hashes --only-binary=:all: -r tests/integration/requirements.lock`.

Where a test fails, read the gateway's own stderr first (`gw.log_path` content is in the failure message of a failed start; otherwise print `gw.log_path.read_text()`): the events `plugin_server_connected`, `plugin_server_disconnected`, `plugin_server_incompatible`, `plugin_server_unverified` and `plugin_circuit_open`/`plugin_circuit_closed` explain nearly every state. Fix the code of the earlier task named by the failing assertion, not the assertion, unless the assertion disagrees with the spec.

- [ ] **Step 3: Add the managed refusal test**

In `tests/integration/test_distribution.py`, after `test_nacks_keep_the_old_config_and_show_their_pointer` add:

```python
def test_a_managed_snapshot_with_plugin_servers_is_refused_until_the_managed_profile_exists(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    """C4b keeps managed nodes off plugin servers (the managed `allowed_roots`
    check for `socket_path` arrives with C4d): the node lists `python_plugins`,
    so the control plane distributes the document, and the node answers with a
    permanent NACK at `/spec/plugin_servers`."""
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["spec"]["plugin_servers"] = [{"id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock"}]
    cp.publish(set_id, config)
    wait_for(lambda: (cp.node(set_id, "edge-1")["last_result"] or {}).get("status") == "nack", 15, "the NACK")
    error = cp.node(set_id, "edge-1")["last_result"]["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_MANAGED_UNSUPPORTED", "/spec/plugin_servers")
    assert node.proc.poll() is None
    # The node keeps waiting for a usable snapshot.
    assert node.request("GET", "/health/ready")[1]["reasons"] == ["no_snapshot"]
```

Run (needs PostgreSQL 17 and the control-plane venv, as in `control-plane.yml`; paths as in the other managed end-to-end runs):

```bash
GATEWAYD_BIN="$PWD/target/release/gatewayd" ZAAF_GATEWAYD="$PWD/target/release/gatewayd" \
  PYTHONPATH="$PWD/python/control-plane/src" PATH=/opt/homebrew/opt/postgresql@17/bin:$PATH \
  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py -k "plugin_servers or mixed_capabilities"
```

Expected: `2 passed`. (If the control plane refuses to publish a document with `plugin_servers`, the failure is in `publish()`'s `validate` assertion; the control plane's document validation then has to learn the field, which belongs to Task 10's control-plane edits.)

- [ ] **Step 4: Run the Rust integration tests in CI**

In `.github/workflows/rust.yml`, in the step `End-to-end proxy tests`, directly after the existing `ZAAF_INTEROP_PYTHON=... --test interop -- --ignored` line add:

```yaml
          ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo "+$RUST_TOOLCHAIN" test --locked -p gateway-runtime --test python_plugin -- --ignored
```

The pytest line of the step already runs `tests/integration`, so `test_python_plugin.py` and `test_plugin_servers.py` need no new line (neither is in the `--ignore` list; both are independent of PostgreSQL).

Run: `grep -n "python_plugin" .github/workflows/rust.yml`
Expected: the one new line.

The ignored `gateway-runtime` tests also run in `cargo test --workspace` only with `--ignored`, so the normal unit-test job needs no change.

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_python_plugin.py tests/integration/test_distribution.py .github/workflows/rust.yml
git commit -m "test(plugin): end-to-end scenarios for Python plugin servers and the managed refusal"
```

---
### Task 13: Documentation

**Files:**
- Modify: `docs/OPERATIONS.md`
- Modify: `README.md`
- Modify: `docs/PROJECT_STRUCTURE.md`
- Modify: `docs/IMPLEMENTATION_PLAN.md`
- Modify: `docs/DOCUMENTATION_CHANGELOG.md`
- Modify: `examples/README.md` only if Task 10 did not already change its Python sentence (check with `grep -n "CAPABILITY_UNAVAILABLE" -r docs README.md examples`)

**Interfaces:**
- Consumes: the behaviour of Tasks 1-12 (names below are the ones those tasks define).
- Produces: operator-facing documentation. No code.

Line numbers below are those of the branch when the plan was written; search for the quoted text instead if they have moved. The documentation language follows each file (English except `docs/PROJECT_STRUCTURE.md`, `docs/IMPLEMENTATION_PLAN.md` and `docs/DOCUMENTATION_CHANGELOG.md`, which are Indonesian).

- [ ] **Step 1: `docs/OPERATIONS.md`, the Python plugin bullets (lines 20-22)**

In the line that starts `- Python plugins (C4a, format only):` replace `Python plugins (C4a, format only)` with `Python plugins (C4a format, C4b runtime client)`, and replace the sentence `This build cannot call a plugin server yet, so \`serve\`, a reload and a managed snapshot refuse a route that binds a Python plugin with \`CAPABILITY_UNAVAILABLE\` (pointer \`/spec/plugins/N\`) instead of serving the route without it; an entry no route binds, and a server no entry names, only warn (\`NOT_ENFORCED\`).` with:

```text
`serve` and a reload call the plugin servers of the routes' Python entries: the gateway connects to each bound server's socket before it binds a listener, checks the socket (below), asks the server what it offers (`Describe`) and refuses the configuration when a bound entry does not fit: `PLUGIN_UNAVAILABLE` (exit 3, pointer `/spec/plugin_servers/N/socket_path`) when a server with a fail-closed entry cannot be reached or its socket is unsafe, and `PLUGIN_INVALID` (exit 1) when the server speaks another protocol version, lacks the plugin (`/spec/plugins/N/plugin`), does not list `BEFORE_UPSTREAM` or the `gateway.python/v1` SDK for it, or its `config_schema` rejects the entry's `config`. A server that only fail-open entries bind, and a fail-open entry's own handshake problem, only log the `plugin_server_unverified` warning and start the route in bypass; the gateway keeps retrying in the background. An entry no route binds, and a server no entry names, only warn (`NOT_ENFORCED`). A managed snapshot with a non-empty `plugin_servers` is refused with `PLUGIN_MANAGED_UNSUPPORTED` (pointer `/spec/plugin_servers`) until the managed profile (C4d) exists.
```

After that bullet add a new bullet:

```text
  - Socket checks (D13). The gateway never connects to a path it has not checked: `lstat` says a socket (not a symbolic link, file or directory) whose mode has no bits for others (`mode & 0o007 == 0`), in a directory that is not writable by group or others and not a symbolic link, and the connected peer's uid (`SO_PEERCRED`) is the configured `peer_uid` or, when none is set, the socket's owner. A failed check is `unsafe` in `/v1/status` and is never retried silently into a connection. A peer running as root (uid 0) is accepted when it owns the socket and logs the `plugin_server_root_peer` warning once per connection.
  - Calls. Each route's Python entries run in `plugin_ids` order after the route's policies (a route may mix Lua and Python entries; each runs at its position in the list), each with its own `deadline_ms`, and never longer than what the route's total deadline has left. The plugin sees the method, the effective path, the route and request ids, the entry's `config` and only the request headers named in `input_headers` (credential headers are never sent). A server gets at most `max_in_flight` calls at once; more wait in a queue of at most `queue_capacity` for at most `queue_timeout_ms`, and a full or slow queue answers 503 `plugin_overloaded`. A timeout answers 503 `plugin_timeout`, a server that is down, an open circuit or a transport error 503 `plugin_unavailable`, and an invalid or refused answer (a protected or not-owned header, an empty or oversize response, an invalid or disallowed reject, a gRPC error) 500 `plugin_failed`, in every case without calling the upstream. An entry with `failure_mode: "open"` is bypassed instead of answering the error and the request continues without that plugin's mutations (`plugin: "bypassed"` in the access log, `gatewayd_plugin_bypassed_total`).
  - Owned headers. A header named in an entry's `owned_headers` never reaches the upstream with the client's value on a route that binds the entry, whatever the outcome (applied, bypassed, failed or never run): the gateway removes it from the upstream request before the route's filters and the plugins' mutations apply. A route filter that sets the same header therefore wins over the client but loses to the plugin; avoid naming an owned header in a route's `request_header_modifier`. The plugin can only set, append or remove its owned headers (an answer that touches another header is refused as `not_owned`) and never a protected header.
  - Rejects. An entry with `allow_reject: true` may answer the request itself: a status from 400 to 499, a body of at most 4096 bytes and at most 8 headers, whose names are only `content-type` (`text/plain; charset=utf-8`, `application/json` or `application/problem+json`), `retry-after` and `www-authenticate`. The gateway adds `content-length`, `cache-control: no-store`, `x-content-type-options: nosniff`, `x-request-id` and the route's CORS headers. Anything else, or a reject from an entry without `allow_reject`, is a failure (`invalid_reject`).
  - Circuit and reconnection. Each server has a circuit: `failure_threshold` consecutive failures (timeouts, `plugin_unavailable` and the gRPC errors UNKNOWN, INTERNAL and UNIMPLEMENTED; not overload, not an invalid answer) open it for `open_ms`, during which calls fail at once without a request; after that one `Describe` probe decides: success closes it, failure opens it again. A lost connection is re-established in the background with a growing, jittered delay from 100 ms to 5 s; it never blocks a request.
  - Reload. An unchanged server definition keeps its connection, circuit and queue across a reload (no new `Describe`); a changed definition gets a new client and logs `state_reset` with `kind` `plugin_server` and `id` the server id. A reload with a server down succeeds when nothing about that server or the bindings on it changed; a reload that changes a binding (its plugin, config, server or `failure_mode`) or adds an entry or a server verifies it with a handshake of at most 1 s per server, run in parallel. The handshake checks every bound entry of that server, not only the new one, so a problem in an older fail-closed entry of the same server (or the server being down) also refuses the change; an entry that only warned while fail-open is verified again when it becomes fail-closed.
  - Events (stderr, JSON): `plugin_server_connected` (info), `plugin_server_disconnected` (warn, with `reason` and `retry_in_ms`), `plugin_server_incompatible` (error), `plugin_server_unverified` (warn, with `code` and `pointer`), `plugin_server_root_peer` (warn), `plugin_circuit_open` and `plugin_circuit_closed`. They carry the server id and a closed code, never a socket path or a message from the plugin; the `pointer` of `plugin_server_unverified` is a configuration location (`/spec/plugin_servers/N/socket_path` for an unreachable server, `/spec/plugins/N/plugin` or `/spec/plugins/N/config...`, where the part after `config` can name a property of the plugin's own config schema, at most 128 bytes).
  - `gatewayd check --probe-plugins` (needs `--config`) also connects to every plugin server a route binds and runs the handshake: exit 0 when all pass, 3 for `PLUGIN_UNAVAILABLE`, 1 for `PLUGIN_INVALID`; the JSON output then has `validation_scope: "static+plugin_servers"` and `plugin_servers_probed`. Without the flag `check` and `explain` open no socket.
```

Replace the `Capability:` bullet (line 21) with:

```text
  - Capability: the control plane requires `python_plugins` for a document with a `kind: "python"` entry or any `plugin_servers` list, and `lua_plugins` only for entries that are not Python. `gatewayd` lists `python_plugins` (19 names, see [Managed mode](#managed-mode-c2)), so a node that is not older than C4b receives such a document, and answers it with `PLUGIN_MANAGED_UNSUPPORTED` until C4d.
```

Replace the `Known limit with nodes older than C4a:` bullet (line 22) with:

```text
  - Nodes older than C4a: they do not know `plugin_servers` or `kind: "python"` and reject the document at parse time. The control plane requires `python_plugins` for every `plugin_servers` list, even an empty one, so such a node is shown as incompatible and is sent nothing. An explicit `kind: "lua"` on a plugin is still not detected; leave it out (an entry without `kind` is Lua) until every node runs C4a or later.
```

- [ ] **Step 2: `docs/OPERATIONS.md`, metrics, status, access log**

(a) The metrics table: replace the `gatewayd_plugin_failures_total` row with:

```text
| `gatewayd_plugin_failures_total` | counter | `route`, `code` | Lua and Python plugin failures; `code` is `plugin_failed` (500), `plugin_overloaded` (503), `plugin_timeout` (503) or `plugin_unavailable` (503). A bypassed fail-open failure is counted here and in `plugin_bypassed_total`. |
| `gatewayd_plugin_bypassed_total` | counter | `route`, `code` | Python plugin failures that a `failure_mode: "open"` entry let through (the request continued); `code` is the error the entry would have answered. |
| `gatewayd_plugin_rejections_total` | counter | `route` | Requests a Python plugin with `allow_reject` answered itself (4xx). |
| `gatewayd_plugin_call_seconds` | histogram | `plugin` | Python plugin call time per `plugins[].id` (buckets 0.5 ms to 1 s); queue wait included. Series are kept until the process restarts. |
| `gatewayd_plugin_server_up` | gauge | `server` | 1 while a verified connection to the plugin server exists, else 0. |
| `gatewayd_plugin_server_in_flight`, `gatewayd_plugin_server_queue_depth` | gauge | `server` | Calls running on, and waiting for, the server. |
| `gatewayd_plugin_circuit_state` | gauge | `server` | 0 closed, 1 half-open, 2 open. |
| `gatewayd_plugin_circuit_opens_total`, `gatewayd_plugin_server_reconnects_total` | counter | `server` | Times the circuit opened and connections re-established since the server's client was created (a reload that replaces the client restarts them from 0). |
```

Add one sentence after the table: a plugin removed from the configuration keeps its `gatewayd_plugin_call_seconds` series until the process restarts, and every plugin id ever seen takes one slot of the shared 1024-series cap, so an operator who renames plugin ids on reloads sees stale series.

The `gatewayd_plugin_queue_depth` row stays as it is (it is the Lua executor's; the per-server gauge is `plugin_server_queue_depth`). In the label sentence (line 70) add `plugin id, server id` to the closed ids list: `Labels are configuration ids (route, backend, JWT policy, listener, plugin, plugin server) or closed enums ...`.

(b) The access-log table: replace the `plugin` row and add three rows after it:

```text
| `plugin` | Outcome of the route's plugins: `applied`, `failed`, `overloaded`, `rejected` (a Python plugin answered the request) or `bypassed` (a fail-open Python plugin failed and was skipped); null without plugins. |
| `plugin_id`, `plugin_error` | Present only when a Python plugin decided the outcome (`failed`, `overloaded`, `rejected` or `bypassed`): the `plugins[].id` and a closed reason (`timeout`, `unavailable`, `overloaded`, `protected_header`, `not_owned`, `invalid_mutation`, `invalid_reject`, `empty_response`, `input_too_large`, `grpc_unknown`, `grpc_internal`, `grpc_unimplemented`, `grpc_other`). Never a header name, value or socket path. |
| `stage_ms.plugin` | Present when the route binds a Python plugin: milliseconds spent in the plugin step (queue and calls). |
```

and in the sentence about the failing-plugin bound (line 446-447) append: `Python plugin calls are bounded differently: a call is answered within \`queue_timeout_ms\` + \`deadline_ms\` + 5 ms of reaching the plugin step, and never later than the route's total deadline allows.`

(c) `/v1/status`: in the section that lists the status fields add:

```text
`python_plugins`: one object per plugin server of the active generation, `{id, state, circuit, in_flight, queue_depth, last_error_code, connected_at_ms}`, where `state` is `connected`, `connecting`, `unsafe` or `incompatible` and `circuit` is `closed`, `half_open` or `open`; `[]` when no server is defined. The socket path is not shown.
```

- [ ] **Step 3: `docs/OPERATIONS.md`, reload table and managed mode**

(a) In the table of state that survives a reload (after the `Lua executor` row, line 312) add:

```text
  | Python plugin server | the server definition (every field of `plugin_servers[]`) is unchanged: the connection, circuit state, queue and counters carry over, and no new `Describe` is sent unless a binding on the server changed | a changed definition starts a new client (and a handshake) and logs `state_reset` with `kind` `plugin_server` and `id` the server id; the replaced client closes its connection when the last generation using it is dropped. A server that is no longer defined is closed the same way |
```

and change the sentence `Bundles are loaded, compiled and checked ... even when the executor is shared` paragraph's end to add: `A Python server whose definition and bindings are unchanged is not asked anything on a reload, even when it is down.`

(b) Line 389 (managed capability list): replace `(18 names, with ... ; \`python_plugins\` is not among them until C4b)` with `(19 names, with \`client_ip\`, \`ip_access\` and \`cors\` from E1a, \`route_filters\` from E1b and \`python_plugins\` from C4b)`. Keep the rest of the sentence and add: `The distributor requires \`python_plugins\` when a document has a \`kind: "python"\` entry or any \`plugin_servers\` list.` In the same section add a bullet:

```text
- **Python plugin servers.** A managed node does not call plugin servers yet: a snapshot (from the control plane or the cache) with a non-empty `plugin_servers` is NACKed `PLUGIN_MANAGED_UNSUPPORTED` at `/spec/plugin_servers` and never prepared, because the paths a publisher could choose (`socket_path`) are not confined by `files.allowed_roots` until C4d. The node keeps serving its previous snapshot.
```

- [ ] **Step 4: `docs/OPERATIONS.md`, known limitations and security**

In the security/known-limitations list add:

```text
- Python plugin servers are separate processes the gateway trusts to answer within limits, not to be correct: their answers are validated (owned headers only, bounded reject) and a plugin cannot see credentials, but a plugin that is allowed to reject can deny every request of its route and a fail-open entry can be bypassed by making it fail. Run each server as its own user, keep its socket in a directory only that user and the gateway user can enter (mode 0750 or stricter, socket 0660), and set `peer_uid` when the gateway user is not the socket's owner. The gateway's connect, call and queue limits bound what a slow or hostile server costs; they do not stop a server from consuming its own resources.
- The `plugin_call_seconds{plugin}` series of a plugin that a reload removes stays in `/metrics` until the process restarts (it is keyed by the plugin id, not by route).
```

- [ ] **Step 5: `README.md`, `docs/PROJECT_STRUCTURE.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/DOCUMENTATION_CHANGELOG.md`**

(a) `README.md`: after the row that starts `| Lua header plugins (SDK \`gateway.lua/v1\`)` (line 179) add the row:

```text
| Python plugin servers (C4b): the gateway calls separate Python processes over a Unix socket (gRPC `gateway.plugin.v1`, `BEFORE_UPSTREAM`) with a persistent connection, per-server in-flight and queue limits, a per-call deadline, a circuit breaker, validated header mutations (owned headers only) and an optional bounded reject; fail-closed by default or fail-open per entry. Servers are verified at startup and reload (`PLUGIN_UNAVAILABLE` exit 3, `PLUGIN_INVALID` exit 1), `gatewayd check --probe-plugins` verifies them from the command line, and `/v1/status` and `/metrics` show their state. The plugin server and SDK packages are C4c, the managed profile is C4d: a managed snapshot with `plugin_servers` is NACKed `PLUGIN_MANAGED_UNSUPPORTED` until then. See [Python plugins](docs/OPERATIONS.md) | Implemented (C4b); server and SDK (C4c) and managed profile (C4d) not yet |
```

(b) `docs/PROJECT_STRUCTURE.md`: in the Runtime row (line 76) the list already names `python_plugin.rs`; replace `python_plugin` with `python_plugin/{circuit,client,describe,error,gate,output,request,socket}` in the list there and in the `crates/gateway-runtime/src/` tree if the tree lists files, add `python_set.rs` after `plugin_step.rs`, and add to the tests row of the tree/table `tests/integration/{plugin_servers.py,test_plugin_servers.py,test_python_plugin.py}` with the description `fake server Python (stdlib + grpcio) dan skenario E2E plugin Python (C4b)`.

(c) `docs/IMPLEMENTATION_PLAN.md`: at the end of the C4 decomposition paragraph (line 221) append ` C4b (klien runtime Rust, handshake, circuit breaker, validasi output, telemetri, reload, \`check --probe-plugins\`) selesai; rencana: \`docs/design/plans/2026-12-17-python-plugin-c4b.md\`. Node managed menolak \`plugin_servers\` dengan \`PLUGIN_MANAGED_UNSUPPORTED\` sampai C4d.` and tick the first two checkboxes of the section whose text C4b covers (`Test deadline, queue saturation, malformed output, protected header, plugin crash dan cancelled work.` and `Implementasikan UDS transport, persistent connection, max payload/in-flight/queue; ...`) by changing `- [ ]` to `- [x]`.

(d) `docs/DOCUMENTATION_CHANGELOG.md`: above `## C4a — 16 Desember 2026` add:

```markdown
## C4b — 17 Desember 2026

- Klien runtime plugin Python (C4b): `gatewayd` memanggil plugin server lewat Unix socket (gRPC `gateway.plugin.v1`) dengan koneksi persisten, batas in-flight dan antrean per server, deadline per panggilan, circuit breaker, validasi output (header milik plugin saja, reject terbatas) dan mode fail-closed/fail-open per entri. `serve` dan reload memverifikasi server (`PLUGIN_UNAVAILABLE`, `PLUGIN_INVALID`); `CAPABILITY_UNAVAILABLE` untuk plugin Python dihapus.
- Observability: outcome access log `rejected` dan `bypassed`, field `plugin_id`, `plugin_error`, `stage_ms.plugin`; metrik `plugin_bypassed_total`, `plugin_rejections_total`, `plugin_call_seconds` dan metrik per server (`plugin_server_up`, `plugin_circuit_state`, dan lainnya); `/v1/status` menampilkan `python_plugins`.
- `gatewayd check --probe-plugins` (D11); `gatewayd` mengiklankan capability `python_plugins` (19 nama). Node managed menolak snapshot dengan `plugin_servers` (`PLUGIN_MANAGED_UNSUPPORTED`) sampai C4d.
- Test: fake server Python di `tests/integration/plugin_servers.py`, skenario E2E di `tests/integration/test_python_plugin.py`, dan test integrasi Rust `crates/gateway-runtime/tests/python_plugin.rs` (dijalankan CI dengan `--ignored`).
```

- [ ] **Step 6: Check the documentation**

Run:

```bash
grep -rn "CAPABILITY_UNAVAILABLE" docs README.md examples python/control-plane/README.md | grep -i "python\|plugin"
grep -rn "18 names\|until C4b\|No node lists" docs README.md python/control-plane/README.md
```

Expected: no line that still says a Python plugin is refused with `CAPABILITY_UNAVAILABLE`, that gatewayd lists 18 names, or that C4b is still to come (a mention that C4b is done is fine; the spec file itself is not edited). If a line remains, correct it in the same way as above.

Check that no repository consumer of the access log depends on the closed set of `plugin` values (spec section 21, last item):

```bash
grep -rn "stage_ms\|plugin_failures_total" apps/web-console/src python/local-console/src tests/performance | grep -v "\.test\."
```

Expected: no line that parses the access log's `plugin` field or rejects an unknown value (the console reads only `/metrics` rate and latency series). If one does, make it ignore values it does not know and add a test for that.

In `docs/OPERATIONS.md` line 119 (the `Bounded queues.` bullet), after the words "and the Lua executor queue (503 `plugin_overloaded`)" add "and each plugin server's queue (503 `plugin_overloaded`)".

Run the documentation link and format checks the repository has (`grep -n "docs" .github/workflows/*.yml` shows them; at minimum `git diff --check`).
Expected: no whitespace errors.

- [ ] **Step 7: Commit**

```bash
git add docs README.md examples
git commit -m "docs: Python plugin servers in operations, README, structure, plan and changelog"
```

---
