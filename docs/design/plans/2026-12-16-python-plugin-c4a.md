# Python plugins, C4a: contract, config and static tooling — Implementation Plan

**Goal:** Put the whole C4 configuration and wire contract in place and make every static tool understand it, while `gatewayd serve` still refuses to serve a route that binds a Python plugin (nothing can call a plugin server before C4b).

**Architecture:** `plugin.proto` gains `APPEND` and `Describe` (additive, inside v1) and `proto-gen` generates the Rust client tree and a new Python tree. The native schema gains `plugin_servers` and a `kind: "python"` form of `plugins[]`; `gateway-config` parses it into a tagged `Plugin` enum, checks shapes in `structure.rs` and resolves defaults and references in a new `python_plugin.rs` into `CompiledPluginServer` and `CompiledPythonPlugin` (what C4b's runtime client will consume). `gateway-runtime` returns `CAPABILITY_UNAVAILABLE` for a bound Python entry and reports unused servers, capacity and payload risks as warnings; `gatewayd check` and `explain` show servers and plugins statically; the control plane requires the new `python_plugins` capability; the web console types and schema check follow the schema.

**Tech Stack:** Rust 1.99.1 workspace (Pingora 0.9.1, `serde`, `protox` 0.10.0 and `tonic-prost-build` 0.14.9 inside `tools/proto-gen`), Python 3.12 (`grpcio==1.85.4`, `protobuf==7.36.2`, `grpcio-tools==1.85.4`, `pytest==9.2.0`), React 19 + Ajv 8 + `json-schema-to-typescript` 16.0.0 in `apps/web-console`.

**Source of truth:** `docs/design/specs/2026-12-16-python-plugin-c4-design.md` (the spec; section numbers below refer to it). This plan implements only **C4a** (spec §18). C4b (Rust runtime client), C4c (plugin server, SDK, packaging) and C4d (managed integration, profile) are separate plans that start from the interfaces this plan produces.

## Global Constraints

Every task's requirements include this section. Values are copied from the spec.

**Scope and ordering (spec §18, C4a row).** C4a delivers: `plugin.proto` additions and `proto-gen` for it (Rust and Python generated trees, drift check); `native-v1alpha1` schema (`plugin_servers`, Python `plugin` form), `model.rs`, `structure.rs`, `compile.rs` (kind-aware requirements, `CONFLICTING_PLUGINS`, warnings), `check` and `explain` output, `unavailable_capabilities` returning `CAPABILITY_UNAVAILABLE` for a bound Python entry (so a config that binds a plugin this build cannot run is refused, never served unprotected; `python_plugins` is added to `CAPABILITIES` only in C4b, when it is enforced), the `capabilities.py` change (a node without the name is shown incompatible), regenerated web-console types, example and schema tests. "After C4a nothing changes for users." A Lua-only configuration behaves exactly as today.

**Request order (spec §4.1; E1 §7 is the base).** The plugin hook is row 10: after JWT and rate limits (row 9), before the upstream pick; "a request refused here (401, 403, 429, 503) never calls a plugin". Plugins, Lua and Python, run "in `plugin_ids` order". C4a changes no request path; it only keeps this order true by refusing what it cannot run.

**Server fields (spec §6.1), `spec.plugin_servers[]` (new, optional, default empty).**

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

**Python entry fields (spec §6.2), `spec.plugins[]` with `kind: "python"`.**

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
| `config` | object | required | At most 8 KiB serialized (it is sent on every call); no secret may be placed here. |
| `input_headers` | array of `headerName` | `[]` | 0–32 lowercase names; `authorization`, `proxy-authorization`, `cookie` refused (`INVALID_VALUE`). Only these headers are sent. |
| `owned_headers` | array of `headerName` | required | 1–32 lowercase names; none may be protected (`is_protected_request_header`). The only headers the plugin may set, append or remove. |
| `deadline_ms` | integer | 20 | 1–1000. |
| `failure_mode` | `"closed"` or `"open"` | `"closed"` | `open` requires `allow_reject: false` and a non-empty `owned_headers` (`INVALID_VALUE`). |
| `allow_reject` | boolean | false | Whether a `RejectAction` is accepted. |

"The JSON Schema `plugin` definition becomes a `oneOf` (Lua form, Python form), each with `additionalProperties: false`; `bundle` is forbidden on a Python entry and the Python fields on a Lua entry. In `model.rs` the entry is a tagged enum with `deny_unknown_fields`."

**Cross-checks (spec §6.3).**
- Route binding: `plugin_ids` still resolves against `plugins[]`; `DUPLICATE_REFERENCE` for repeats.
- `plugin_root` and `lua_executor` are required only for **Lua** entries; "A config with only Lua entries behaves exactly as today".
- Two Python entries bound to one route may not share an `owned_headers` name (new code `CONFLICTING_PLUGINS`, pointer into the second entry).
- A server named by no entry: warning `NOT_ENFORCED` ("plugin server is not used"), like unbound plugins.
- Startup warning `PLUGIN_SERVER_CAPACITY` when `max_in_flight + queue_capacity` of a server exceeds `limits.max_in_flight`.
- Startup warning `PLUGIN_PAYLOAD_RISK` when `max_request_bytes` is below the worst case of the binding.

**Decisions that bind the config (spec §3).**
- D3: each binding declares `owned_headers` (writes) and `input_headers` (reads); anything else is refused. Stricter than Lua on purpose; Lua is unchanged.
- D5: `RejectAction` only when the binding sets `allow_reject: true`; "A fail-open binding must have `allow_reject: false` (a plugin that may deny is not optional)."
- D15: "`failure_mode` default `closed`; `open` is allowed only when `allow_reject` is false and `owned_headers` is non-empty." The compiler enforces the conditions, not documentation.
- D2: one ordered chain: "Keeps every existing config valid (no `kind` means Lua), reuses ids, `DUPLICATE_REFERENCE` and explain."
- D8: contract change is additive inside package v1.
- D9/D7/D10 are C4b to C4d and must stay possible: nothing in C4a opens a socket or links `tonic` into `gateway-runtime`.

**`check` and `explain` (spec §7).** "`check` stays static and network-free. It validates everything in §6, prints `plugin_servers` and `python_plugins` counts next to the existing `plugins` count (JSON fields added, `plugins` unchanged), and uses the existing `{code, pointer, message}` problems. It never opens a socket." "`explain` stays static: the JSON gains a `plugins` array beside the unchanged `plugin_ids`: `{id, kind, server, plugin, failure_mode, deadline_ms, allow_reject}` for Python entries and `{id, kind: "lua", bundle}` for Lua ones; text output adds one line per Python plugin and keeps "static routing only: policies and plugins were not evaluated". It never calls a plugin."

**Wire contract (spec §8), additive within v1.** "`MutationOperation.MUTATION_OPERATION_APPEND = 3` (add values after existing ones, as Lua's `append`)." "`rpc Describe(DescribeRequest) returns (DescribeResponse)`: the server answers `protocol_version` (`gateway.plugin/v1`), `server_version`, and for each loaded plugin `name`, `version`, `sdk_version`, `config_schema_json` (bytes, the JSON Schema subset of `gateway-lua/src/schema.rs`) and `hooks`." Unchanged: `Execute`, `Phase`, `Header`, `ExecuteRequest` fields 1–10, `HeaderMutation`, `ContinueAction`, `RejectAction`, `ExecuteResponse`. Comments that become contract: `ExecuteRequest.sdk_version` is `gateway.python/v1`; `allowed_headers` holds only the binding's `input_headers`, names lowercase, repeated headers keep every value in order, values that are not visible ASCII are omitted; `path` is the effective path without query, at most 4096 bytes; `plugin_config_json` is the binding's `config`; `remaining_timeout_ms` is the RPC deadline less 1 ms; `RejectAction.http_status` 400–499, `body` at most 4096 bytes, `headers` at most 8, names in {`content-type` (value one of `text/plain; charset=utf-8`, `application/json`, `application/problem+json`), `retry-after`, `www-authenticate`}. "Errors travel as gRPC status, never as a message body." "Generation: `tools/proto-gen` compiles `plugin.proto` too and writes `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` (client only, same flags as for control); `python/plugin-server/scripts/gen_proto.sh` mirrors the control plane's script; both generated trees are committed and CI fails on drift, as for control."

**Error vocabulary (spec §11.1, problem codes only).** New problem codes: `CONFLICTING_PLUGINS`, `PLUGIN_SERVER_CAPACITY` and `PLUGIN_PAYLOAD_RISK` (warnings). `CAPABILITY_UNAVAILABLE` and `NOT_ENFORCED` already exist. Runtime error names (`plugin_failed`, `plugin_overloaded`, `plugin_timeout`, `plugin_unavailable`, `plugin_rejected`) and the managed NACK `PLUGIN_MANAGED_UNSUPPORTED` are C4b to C4d and are not introduced here.

**Managed mode (spec §12).** "`capabilities.py` requires `python_plugins` when any `spec.plugins[]` entry has `kind: "python"` or `spec.plugin_servers` is non-empty, and requires `lua_plugins` only for entries without `kind` or with `kind: "lua"` (today it requires `lua_plugins` for any plugin entry, which would wrongly mark a Python-only document as needing Lua). A node without the name is shown incompatible and is sent nothing, as for `cors`." "Plugin code and plugin server config are never distributed."

**Toolchain and style.** Python `>=3.12` (P14: the plugin server follows the control plane's `pyproject.toml`). `grpcio==1.85.4`, `protobuf==7.36.2`. Cargo commands use `--locked -j 4`. No emojis. Code comments and docs in English, except `examples/standalone/README.md`, which is Indonesian.

---

## How to read and run this plan

**Patches.** Every ````diff` block is a unified patch for `git apply`, to be applied from the repository root, in the order of the plan, on the branch this plan is executed on (`feat/python-plugin-c4`, which starts at the spec commit on top of `main`). Files shown with `new file mode` are created by the patch. If `main` has moved (see "Reconciliation with E1b and C3") and a hunk no longer applies, use `git apply --3way` and resolve by hand: each hunk shows exactly the lines that must exist afterwards. Generated files (the Rust and Python proto trees and `apps/web-console/src/contract/native-config.ts`) are never in a patch: a command regenerates them.

**Environment.** From the repository root (Linux CI needs nothing beyond the CI toolchain; the two `OPENSSL_*` variables are for macOS, and `cmake` must be on `PATH`):

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1   # macOS only
# One Python 3.12 environment with the control plane's hash-checked lock (it pins grpcio, protobuf,
# grpcio-tools and pytest at the versions of the Tech Stack line); the same install CI does:
python3.12 -m venv python/control-plane/.venv
python/control-plane/.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r python/control-plane/requirements.lock
python/control-plane/.venv/bin/python -m pip install --no-deps --no-build-isolation -e python/control-plane
export PY="$PWD/python/control-plane/.venv/bin/python"
```

Console tasks also need `pnpm install --frozen-lockfile` in `apps/web-console` (Node 24, pnpm 12.14.0). Distributor tests need PostgreSQL 17 (a throwaway `initdb` cluster is started by `python/control-plane/tests/conftest.py` when `GATEWAY_CONTROL_TEST_DSN` is not set) and a built `gatewayd` (`export ZAAF_GATEWAYD="$PWD/target/debug/gatewayd"`, after `cargo build --locked -j 4 -p gatewayd`).

**Commands that must fail.** Steps named "Run the tests and see them fail" give the expected failure. A step that passes unexpectedly means the test does not test the change: stop and fix the test.

---

## Plan decisions beyond the spec text

The spec is silent or ambiguous on these points. Each is a decision of this plan, listed so a reviewer can overrule it before code is written.

1. **`plugin_root` and `lua_executor` are required whenever any Lua entry is defined, not only when a route binds one.** Spec §6.3 says "required only when a **Lua** entry is bound by a route (today: whenever `plugins` is non-empty)" and in the same sentence "A config with only Lua entries behaves exactly as today". Both cannot hold: today an unbound Lua entry already fails with `MISSING_DEPENDENCY` (test `plugins_require_root_and_executor`). This plan keeps today's behaviour for Lua (any Lua entry needs both) and relaxes it only for documents without Lua entries, which is the case that matters (a Python-only document). The message becomes "required when Lua plugins are configured".
2. **The three new warnings are produced by `gateway-runtime::startup_warnings`, not by `compile_config`.** `compile_config` returns errors only and `gatewayd check` is static; warnings are what `serve` and reload print, which is also where `NOT_ENFORCED` for an unbound plugin already lives. `check` therefore does not print them.
3. **`PLUGIN_PAYLOAD_RISK` uses an exact worst case:** 4096 bytes of path (spec §8) plus the serialized `config` length plus, for each `input_headers` name, its name length plus 4096 bytes of value (`CompiledPythonPlugin::worst_case_request_bytes`). The spec's "32 headers at 4096 bytes plus 8 KiB config" is the upper bound of the same formula; the exact form avoids warning about a binding that cannot reach it.
4. **`input_headers` and `owned_headers` must have unique names and refuse `*`,** as E1a's CORS header lists do (message "* is not supported; list the header names"). The spec says only "0–32 lowercase names".
5. **Which rule lives where.** Shape checks that a JSON Schema can express (`config` size, socket path shape, ranges, names) are `SCHEMA_VIOLATION` in `structure.rs` and in the schema. Rules that need other parts of the document or the protected list are `INVALID_VALUE`/`UNKNOWN_REFERENCE`/`DUPLICATE_ID`/`ADDRESS_CONFLICT`/`CONFLICTING_PLUGINS` in `compile.rs`. The "open requires `allow_reject: false`" rule is Rust-only (no `if/then` in the schema), as the spec's "`INVALID_VALUE`" implies.
6. **`CONFLICTING_PLUGINS` points at `/spec/plugins/{i}/owned_headers/{m}` of the later entry in route order,** and one pair of entries is reported once even when several routes bind both.
7. **Compiled forms ship now.** `CompiledPluginServer` (derives `Eq` and `Hash`: it is the fingerprint C4b's reload carry-over keys on, spec §9.1) and `CompiledPythonPlugin` (defaults resolved, `config_json` serialized once, `server_index`), with `CompiledConfig::{plugin_servers, python_plugins, plugin_server(id), python_plugin(id)}`. C4b and `explain` consume them; nothing is added later to the compile step.
8. **`kind: "lua"` is accepted and written back only when it was present** (so a round trip does not rewrite existing documents). An unknown `kind` is `INVALID_VALUE` at `/spec/plugins/{i}/kind` and the value is never echoed.
9. **`plugin_step::prepare_after` ignores Python entries** (it builds the Lua set from Lua entries only). A Python id can never reach `run` in C4a because `unavailable_capabilities` refuses the configuration first.
10. **`unavailable_capabilities` refuses only entries a route binds.** An unbound Python entry is not loaded, so it only warns (`NOT_ENFORCED`), exactly like an unbound Lua entry. The message names no value of the document.
11. **`python_plugins` is added to the control plane's `NAMES` now but not to gatewayd's `CAPABILITIES`.** Until C4b every real node therefore shows incompatible with a Python document, which is the intended safety. `tests/integration/test_distribution.py::test_mixed_capabilities` asserts that a real node lists every control-plane name; it subtracts `python_plugins` with a comment, and C4b deletes the subtraction.
12. **The `python/plugin-server` skeleton starts here** (`pyproject.toml`, generated proto tree, `scripts/gen_proto.sh`, a contract test, a README stating the status, and its own CI workflow), because the spec's C4a includes the Python generated tree and its drift check. It reuses the control plane's hash-checked `requirements.lock` until C4c adds its own lock. C4c fills in the server.
13. **`explain` always includes `plugins`** (an empty array for a route without plugins) so the JSON shape does not depend on the route. Existing exact-JSON tests are updated.
14. **Console: the plugin list shows `python: <server>/<plugin>` in the Bundle column,** and `schemaCheck.ts` filters the plugin `oneOf` branch by `kind` the way it already does for policies. The plugin form, server list and editors are a later console task (spec §1, "Console UI for plugin servers and Python bindings").
15. **Managed refusal.** Spec §12 says that until C3b a managed node NACKs any snapshot containing `plugin_servers` with `PLUGIN_MANAGED_UNSUPPORTED`, but §18 assigns that code to no part. C4a does not add it: no socket is ever opened in C4a, so a socket path cannot be abused yet; a bound Python entry is already NACKed through `unavailable_capabilities`; and the control plane never sends such a document to a node without `python_plugins`. C4b adds the code at the moment sockets become reachable.
16. **Rollback authority.** Nothing in C4a touches managed documents or roles. The owner decision is that rollback needs the admin role, and it supersedes the C3 spec wherever the two differ. This plan does not depend on either text; C4d must follow the owner decision when it writes the managed tests.

## Reconciliation with the E1b and C3 branches

Neither branch is on `main` yet. The names C4a introduces do not collide with theirs:

| Area | E1b (`feat-edge-e1b`) | C3 | C4a (this plan) |
|---|---|---|---|
| Schema `$defs` | `requestHeaderName`, `responseHeaderName`, `headerValue`, `queryName`, `queryValue`, `requestHeaderChange`, `responseHeaderChange`, `queryChange`, `routeFilter` | none | `pluginServer`; `plugin` becomes a `oneOf`; property `plugin_servers` |
| Model | `Route.filters`, `CompiledRoute.filters` | none | `Spec.plugin_servers`, `Plugin` enum, `LuaPlugin`, `PythonPlugin`, `PluginServer`, `PluginCircuit`, `FailureMode`, `LuaKind`, `PythonKind`, `CompiledPluginServer`, `CompiledPythonPlugin`, `CompiledConfig.{plugin_servers, python_plugins}` |
| New problem codes | none (filter problems use `INVALID_VALUE` and `UNKNOWN_FIELD` at filter pointers) | halt, NACK and runtime names of its own (none starts with `PLUGIN_` or is `CONFLICTING_PLUGINS`) | `CONFLICTING_PLUGINS` |
| gatewayd capability names | `route_filters` (16 to 17 names) | `managed_staleness` | `python_plugins` is **not** added in C4a (C4b) |
| control-plane `NAMES` / `required_capabilities` | `route_filters` | `managed_staleness` | `python_plugins` |
| `plugin_step.rs` | edits `run` | none | edits `prepare_after` only |
| `config_cli.rs`, `parse.rs`, `compile.rs` tests | append new tests | none | append new tests |
| `explain.rs` | rewrites the JSON body | none | adds `plugins` |
| `gen-types.mjs`, `schemaCheck.ts` | `relevant()` and title handling for filter branches | none | titles for the plugin `oneOf` and `pluginServer.circuit`; `relevant()` plugin branch; `HEADER_ENTRY` |

Whichever branch merges second does this, in this order:

1. Take the other branch's version of every conflicting hunk first and re-apply this plan's hunk (each diff above shows the complete change; no hunk depends on line numbers).
2. `apps/gatewayd/src/serve.rs` (nothing to merge in C4a) and `capabilities.py`: keep one `NAMES` tuple with each branch's name appended **at the end, in merge order** (`..., "cors", "python_plugins"` becomes `..., "cors", "route_filters", "python_plugins"` when E1b lands first), and move each rule in `required_capabilities` to the same relative position; `test_required_capabilities_follow_the_document` asserts `required_capabilities(full) == list(NAMES)`, so its `full` document must contain an entry that triggers every rule. Add the other branch's trigger to `full`.
3. `explain.rs`: keep E1b's rewritten body and re-add `"plugins": plugins_json(&config, route)` and the plugin text lines from Task 5.
4. `apps/web-console/src/contract/native-config.ts` is never merged by hand: after resolving `gen-types.mjs` (both branches' title assignments) and `schemaCheck.ts` (both `relevant()` branches), run `pnpm gen:types` and `pnpm check:types`.
5. Count sentences: `docs/OPERATIONS.md` says the capability list has 16 names. C4a does not change gatewayd's list, so the count changes only with E1b (17), C3 (`managed_staleness`) and C4b (`python_plugins`); C4b's plan updates it to whatever the code then has (the code is the authority, spec P8).
6. `tests/integration/test_distribution.py`: if C3 adds names to the fake node, keep the `- {"python_plugins"}` subtraction until C4b.

---

## File map

| Path | Task | Responsibility |
|---|---|---|
| `contracts/proto/gateway/plugin/v1/plugin.proto` | 1 | Additive wire contract |
| `tools/proto-gen/src/main.rs` | 1 | Generates both proto trees (Rust) |
| `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` | 1 (generated) | Plugin client code, not yet compiled into the crate |
| `python/plugin-server/{pyproject.toml,README.md,scripts/gen_proto.sh,src/gateway_plugin_server/**,tests/test_proto.py}` | 1 | Skeleton and generated Python tree |
| `.github/workflows/{rust.yml,plugin-server.yml}` | 1 | Drift checks |
| `examples/standalone/gateway-python.json` | 2 | The example document |
| `contracts/config/native-v1alpha1.schema.json` | 2 | Schema |
| `crates/gateway-config/src/{model,structure}.rs` | 2 | Parse and shape checks |
| `crates/gateway-config/src/python_plugin.rs`, `compile.rs`, `error.rs`, `lib.rs` | 3 | Defaults, references, conflicts, compiled forms |
| `crates/gateway-runtime/src/{capability,lib}.rs` | 4 | Refusal and warnings |
| `apps/gatewayd/src/{check,explain}.rs` | 5 | Static output |
| `python/control-plane/src/gateway_control/distributor/capabilities.py` | 6 | Capability derivation |
| `apps/web-console/{scripts/gen-types.mjs,src/schema/schemaCheck.ts,src/pages/gateways/ApiGatewayDetailPage.tsx,src/contract/native-config.ts}` | 7 | Console types and checks |
| `docs/*`, `examples/standalone/README.md` | 8 | Documentation |

---

## Task 1: Wire contract and generated trees

Deliverable: `plugin.proto` carries the C4 additions; `cargo run -p proto-gen` writes both generated Rust trees; `python/plugin-server` exists with its generated Python tree, a contract test and a drift check; CI fails on drift of either tree. Reviewer gate: the proto change is additive (no renumbering) and both generators are deterministic.

**Files:**
- Modify: `contracts/proto/gateway/plugin/v1/plugin.proto`
- Modify: `tools/proto-gen/src/main.rs` (two targets instead of one)
- Create (generated): `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs`
- Create: `python/plugin-server/pyproject.toml`, `python/plugin-server/README.md`, `python/plugin-server/scripts/gen_proto.sh`, `python/plugin-server/src/gateway_plugin_server/__init__.py`, `python/plugin-server/src/gateway_plugin_server/proto/{,gateway/,gateway/plugin/,gateway/plugin/v1/}__init__.py` (empty), `python/plugin-server/tests/test_proto.py`
- Create (generated): `python/plugin-server/src/gateway_plugin_server/proto/gateway/plugin/v1/plugin_pb2.py`, `plugin_pb2_grpc.py`
- Modify: `.github/workflows/rust.yml`
- Create: `.github/workflows/plugin-server.yml`

**Interfaces:**
- Consumes: the existing `tools/proto-gen` (control proto only), `python/control-plane/scripts/gen_proto.sh` (the model for the new script) and the control plane's `requirements.lock`.
- Produces: `PluginService.Describe(DescribeRequest) -> DescribeResponse`; `MutationOperation.MUTATION_OPERATION_APPEND = 3`; messages `DescribeRequest {}`, `PluginInfo {name=1, version=2, sdk_version=3, config_schema_json=4 (bytes), hooks=5 (repeated Phase)}`, `DescribeResponse {protocol_version=1, server_version=2, plugins=3}`. Rust: `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` (client only; C4b adds `tonic` and `prost` to `gateway-runtime` and `include!`s it; it is deliberately not a module of any crate in C4a). Python: package `gateway_plugin_server.proto.gateway.plugin.v1` with `plugin_pb2` and `plugin_pb2_grpc`, importable with `src` on the path. `proto_gen::TARGETS: [(&str, &str); 2]` (proto file, output directory).

- [ ] **Step 1: Write the failing tests**

The Rust tests assert the two targets and, on the compiled descriptor, that `APPEND` and `Describe` exist while the v1 numbers are unchanged. The Python test asserts the same through the generated module. The patch also creates the package skeleton (`pyproject.toml`, README) that the tests run in.

````diff
diff --git a/python/plugin-server/README.md b/python/plugin-server/README.md
new file mode 100644
index 0000000..f6a6f6a
--- /dev/null
+++ b/python/plugin-server/README.md
@@ -0,0 +1,20 @@
+# gateway-plugin-server
+
+Optional external Python plugins for ZAAF Gracia (milestone C4, spec
+`docs/design/specs/2026-12-16-python-plugin-c4-design.md`). A plugin runs in this
+separate, local process; `gatewayd` calls it over a Unix domain socket at one point of the
+request path (before the upstream is chosen) and never starts it.
+
+Status: C4a only. This directory holds the generated wire contract
+(`src/gateway_plugin_server/proto`, from `contracts/proto/gateway/plugin/v1/plugin.proto`).
+The server, the loader, the limits, the `gateway_plugin_sdk` package and the systemd unit
+arrive with C4c.
+
+Regenerate the contract after changing `plugin.proto` (needs the `codegen` extra):
+
+```sh
+python3 -m venv .venv
+.venv/bin/python -m pip install -e '.[codegen,test]'
+scripts/gen_proto.sh .venv/bin/python
+.venv/bin/python -m pytest -q
+```
diff --git a/python/plugin-server/pyproject.toml b/python/plugin-server/pyproject.toml
new file mode 100644
index 0000000..4199795
--- /dev/null
+++ b/python/plugin-server/pyproject.toml
@@ -0,0 +1,32 @@
+[build-system]
+requires = ["setuptools==84.2.1"]
+build-backend = "setuptools.build_meta"
+
+[project]
+name = "gateway-plugin-server"
+version = "0.2.0"
+description = "ZAAF Gracia optional external Python plugin server and SDK (UDS, BEFORE_UPSTREAM)"
+readme = "README.md"
+requires-python = ">=3.12"
+license = "GPL-3.0-only"
+dependencies = [
+  "grpcio==1.85.4",
+  "protobuf==7.36.2",
+]
+
+[project.optional-dependencies]
+test = [
+  "pytest==9.2.0",
+]
+# Only to regenerate src/gateway_plugin_server/proto (scripts/gen_proto.sh); never imported at runtime.
+codegen = [
+  "grpcio-tools==1.85.4",
+]
+
+[tool.setuptools.packages.find]
+where = ["src"]
+
+[tool.pytest.ini_options]
+testpaths = ["tests"]
+pythonpath = ["src"]
+filterwarnings = ["error"]
diff --git a/python/plugin-server/tests/test_proto.py b/python/plugin-server/tests/test_proto.py
new file mode 100644
index 0000000..96b8114
--- /dev/null
+++ b/python/plugin-server/tests/test_proto.py
@@ -0,0 +1,89 @@
+"""The generated wire contract (C4a spec section 8): the additive changes are present, nothing
+existing moved, and a message survives a round trip."""
+
+from __future__ import annotations
+
+from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
+from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc
+
+
+def numbers(message: type) -> dict[str, int]:
+    return {field.name: field.number for field in message.DESCRIPTOR.fields}
+
+
+def test_the_mutation_operations_keep_their_numbers_and_gain_append() -> None:
+    assert {value.name: value.number for value in pb.MutationOperation.DESCRIPTOR.values} == {
+        "MUTATION_OPERATION_UNSPECIFIED": 0,
+        "MUTATION_OPERATION_SET": 1,
+        "MUTATION_OPERATION_REMOVE": 2,
+        "MUTATION_OPERATION_APPEND": 3,
+    }
+    assert pb.MUTATION_OPERATION_APPEND == 3
+
+
+def test_the_service_has_execute_and_describe() -> None:
+    service = pb.DESCRIPTOR.services_by_name["PluginService"]
+    assert [(m.name, m.input_type.name, m.output_type.name) for m in service.methods] == [
+        ("Execute", "ExecuteRequest", "ExecuteResponse"),
+        ("Describe", "DescribeRequest", "DescribeResponse"),
+    ]
+    # The stub and the servicer the C4c server subclasses.
+    assert hasattr(rpc.PluginServiceStub, "__init__")
+    assert {"Execute", "Describe"} <= set(dir(rpc.PluginServiceServicer))
+
+
+def test_execute_request_fields_are_unchanged() -> None:
+    assert numbers(pb.ExecuteRequest) == {
+        "sdk_version": 1,
+        "request_id": 2,
+        "route_id": 3,
+        "plugin_id": 4,
+        "phase": 5,
+        "method": 6,
+        "path": 7,
+        "allowed_headers": 8,
+        "plugin_config_json": 9,
+        "remaining_timeout_ms": 10,
+    }
+
+
+def test_the_describe_messages_have_the_documented_fields() -> None:
+    assert numbers(pb.DescribeRequest) == {}
+    assert numbers(pb.PluginInfo) == {
+        "name": 1,
+        "version": 2,
+        "sdk_version": 3,
+        "config_schema_json": 4,
+        "hooks": 5,
+    }
+    assert numbers(pb.DescribeResponse) == {"protocol_version": 1, "server_version": 2, "plugins": 3}
+
+
+def test_a_describe_response_round_trips() -> None:
+    response = pb.DescribeResponse(
+        protocol_version="gateway.plugin/v1",
+        server_version="0.2.0",
+        plugins=[
+            pb.PluginInfo(
+                name="tier",
+                version="1.0.0",
+                sdk_version="gateway.python/v1",
+                config_schema_json=b'{"type":"object"}',
+                hooks=[pb.PHASE_BEFORE_UPSTREAM],
+            )
+        ],
+    )
+    again = pb.DescribeResponse.FromString(response.SerializeToString())
+    assert again == response
+    assert again.plugins[0].hooks == [pb.PHASE_BEFORE_UPSTREAM]
+
+
+def test_an_append_mutation_round_trips() -> None:
+    action = pb.ContinueAction(
+        request_header_mutations=[
+            pb.HeaderMutation(operation=pb.MUTATION_OPERATION_APPEND, name="x-tier", values=[b"gold"])
+        ]
+    )
+    again = pb.ExecuteResponse.FromString(pb.ExecuteResponse(continue_action=action).SerializeToString())
+    assert again.WhichOneof("action") == "continue_action"
+    assert again.continue_action.request_header_mutations[0].operation == pb.MUTATION_OPERATION_APPEND
diff --git a/tools/proto-gen/src/main.rs b/tools/proto-gen/src/main.rs
index 124411d..6d13002 100644
--- a/tools/proto-gen/src/main.rs
+++ b/tools/proto-gen/src/main.rs
@@ -1,33 +1,167 @@
-//! Regenerates `crates/gateway-distribution/src/proto/gateway.control.v1.rs`
-//! from `contracts/proto/gateway/control/v1/control.proto`, with `protox`
+//! Regenerates the checked-in Rust code for `contracts/proto`, with `protox`
 //! (pure Rust) instead of `protoc`. Run from anywhere:
 //! `cargo run --locked -p proto-gen`. CI runs it and fails on a diff.
+//!
+//! | proto | output |
+//! |---|---|
+//! | `gateway/control/v1/control.proto` | `crates/gateway-distribution/src/proto/gateway.control.v1.rs` |
+//! | `gateway/plugin/v1/plugin.proto` | `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` |
+//!
+//! Both are client-only (`build_server(false)`, `build_transport(false)`):
+//! the gateway is the client of the control plane and of a plugin server.
 
 use std::path::Path;
 use std::process::ExitCode;
 
+/// One proto file and the directory its generated Rust goes to, relative to
+/// the repository root.
+const TARGETS: [(&str, &str); 2] = [
+    (
+        "gateway/control/v1/control.proto",
+        "crates/gateway-distribution/src/proto",
+    ),
+    (
+        "gateway/plugin/v1/plugin.proto",
+        "crates/gateway-runtime/src/proto",
+    ),
+];
+
 fn main() -> ExitCode {
     let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
     let includes = root.join("contracts/proto");
-    let out_dir = root.join("crates/gateway-distribution/src/proto");
-    let descriptors = match protox::compile(["gateway/control/v1/control.proto"], [&includes]) {
-        Ok(descriptors) => descriptors,
-        Err(error) => {
-            eprintln!("proto-gen: {error}");
+    for (proto, out) in TARGETS {
+        let out_dir = root.join(out);
+        if let Err(error) = generate(proto, &includes, &out_dir) {
+            eprintln!("proto-gen: {proto}: {error}");
             return ExitCode::from(1);
         }
-    };
-    let generated = tonic_prost_build::configure()
+    }
+    ExitCode::SUCCESS
+}
+
+fn generate(proto: &str, includes: &Path, out_dir: &Path) -> Result<(), String> {
+    std::fs::create_dir_all(out_dir).map_err(|e| e.to_string())?;
+    let descriptors = protox::compile([proto], [includes]).map_err(|e| e.to_string())?;
+    tonic_prost_build::configure()
         .build_client(true)
         .build_server(false)
         .build_transport(false)
-        .out_dir(&out_dir)
-        .compile_fds(descriptors);
-    match generated {
-        Ok(()) => ExitCode::SUCCESS,
-        Err(error) => {
-            eprintln!("proto-gen: {error}");
-            ExitCode::from(1)
+        .out_dir(out_dir)
+        .compile_fds(descriptors)
+        .map_err(|e| e.to_string())
+}
+
+#[cfg(test)]
+mod tests {
+    use super::*;
+
+    #[test]
+    fn both_protos_are_listed_with_distinct_output_directories() {
+        assert_ne!(TARGETS[0].1, TARGETS[1].1);
+        for (proto, out) in TARGETS {
+            assert!(proto.ends_with(".proto"), "{proto}");
+            assert!(out.ends_with("/src/proto"), "{out}");
         }
     }
+
+    /// The wire contract of C4a: the existing numbers never move, the
+    /// additions are new numbers and a new rpc (spec section 8).
+    #[test]
+    fn plugin_proto_keeps_v1_and_adds_append_and_describe() {
+        let includes = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/proto");
+        let set = protox::compile(["gateway/plugin/v1/plugin.proto"], [includes]).unwrap();
+        let file = &set.file[0];
+        assert_eq!(file.package(), "gateway.plugin.v1");
+
+        let operation = file
+            .enum_type
+            .iter()
+            .find(|e| e.name() == "MutationOperation")
+            .unwrap();
+        let values: Vec<(&str, i32)> = operation
+            .value
+            .iter()
+            .map(|v| (v.name(), v.number()))
+            .collect();
+        assert_eq!(
+            values,
+            [
+                ("MUTATION_OPERATION_UNSPECIFIED", 0),
+                ("MUTATION_OPERATION_SET", 1),
+                ("MUTATION_OPERATION_REMOVE", 2),
+                ("MUTATION_OPERATION_APPEND", 3),
+            ]
+        );
+
+        let service = &file.service[0];
+        assert_eq!(service.name(), "PluginService");
+        let methods: Vec<(&str, &str, &str)> = service
+            .method
+            .iter()
+            .map(|m| (m.name(), m.input_type(), m.output_type()))
+            .collect();
+        assert_eq!(
+            methods,
+            [
+                (
+                    "Execute",
+                    ".gateway.plugin.v1.ExecuteRequest",
+                    ".gateway.plugin.v1.ExecuteResponse"
+                ),
+                (
+                    "Describe",
+                    ".gateway.plugin.v1.DescribeRequest",
+                    ".gateway.plugin.v1.DescribeResponse"
+                ),
+            ]
+        );
+
+        let fields = |message: &str| -> Vec<(i32, String)> {
+            file.message_type
+                .iter()
+                .find(|m| m.name() == message)
+                .unwrap_or_else(|| panic!("no message {message}"))
+                .field
+                .iter()
+                .map(|f| (f.number(), f.name().to_string()))
+                .collect()
+        };
+        let named = |pairs: &[(i32, &str)]| -> Vec<(i32, String)> {
+            pairs.iter().map(|(n, s)| (*n, s.to_string())).collect()
+        };
+        assert_eq!(
+            fields("ExecuteRequest"),
+            named(&[
+                (1, "sdk_version"),
+                (2, "request_id"),
+                (3, "route_id"),
+                (4, "plugin_id"),
+                (5, "phase"),
+                (6, "method"),
+                (7, "path"),
+                (8, "allowed_headers"),
+                (9, "plugin_config_json"),
+                (10, "remaining_timeout_ms"),
+            ])
+        );
+        assert_eq!(fields("DescribeRequest"), named(&[]));
+        assert_eq!(
+            fields("PluginInfo"),
+            named(&[
+                (1, "name"),
+                (2, "version"),
+                (3, "sdk_version"),
+                (4, "config_schema_json"),
+                (5, "hooks"),
+            ])
+        );
+        assert_eq!(
+            fields("DescribeResponse"),
+            named(&[
+                (1, "protocol_version"),
+                (2, "server_version"),
+                (3, "plugins"),
+            ])
+        );
+    }
 }
````

- [ ] **Step 2: Run the tests and see them fail**

```bash
cargo test --locked -j 4 -p proto-gen
```

Expected: `plugin_proto_keeps_v1_and_adds_append_and_describe` FAILS (the descriptor has no `MUTATION_OPERATION_APPEND`); `both_protos_are_listed_with_distinct_output_directories` passes.

```bash
(cd python/plugin-server && "$PY" -m pytest -q)
```

Expected: collection errors, `ModuleNotFoundError` for `gateway_plugin_server` (nothing is generated yet).

- [ ] **Step 3: Change the contract, add the script, the init files and the CI jobs**

The proto change is additive: a new enum value, a new RPC and three new messages; field numbers 1–10 of `ExecuteRequest` and every existing message are untouched. The new script mirrors the control plane's: it maps the `contracts/proto` directory onto the Python package so the generated modules import each other under `gateway_plugin_server.proto...`. The Rust drift step in `rust.yml` now covers both generated directories; `plugin-server.yml` runs the Python drift check and the tests with the control plane's hash-checked lock (C4c adds a lock of its own).

````diff
diff --git a/.github/workflows/plugin-server.yml b/.github/workflows/plugin-server.yml
new file mode 100644
index 0000000..3c63547
--- /dev/null
+++ b/.github/workflows/plugin-server.yml
@@ -0,0 +1,56 @@
+name: plugin-server
+
+on:
+  push:
+    branches: [main]
+    paths:
+      - "python/plugin-server/**"
+      - "python/control-plane/requirements.lock"
+      - "contracts/proto/**"
+      - ".github/workflows/plugin-server.yml"
+  pull_request:
+    paths:
+      - "python/plugin-server/**"
+      - "python/control-plane/requirements.lock"
+      - "contracts/proto/**"
+      - ".github/workflows/plugin-server.yml"
+  workflow_dispatch:
+
+concurrency:
+  group: plugin-server-${{ github.workflow }}-${{ github.ref }}
+  cancel-in-progress: true
+
+permissions:
+  contents: read
+
+jobs:
+  plugin-server:
+    name: Plugin server (Linux amd64)
+    runs-on: ubuntu-24.04
+    timeout-minutes: 20
+    steps:
+      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
+        with:
+          persist-credentials: false
+      # C4a has no lock file of its own: the control plane's hash-checked lock pins the same
+      # grpcio, protobuf, grpcio-tools and pytest versions. C4c adds python/plugin-server/requirements.lock.
+      - name: Install the pinned toolchain (hash-checked)
+        run: |
+          python3 -m venv python/plugin-server/.venv
+          python/plugin-server/.venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r python/control-plane/requirements.lock
+          python/plugin-server/.venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e python/plugin-server
+      - name: Generated Python proto code is current
+        working-directory: python/plugin-server
+        run: |
+          scripts/gen_proto.sh .venv/bin/python
+          git diff --exit-code -- src/gateway_plugin_server/proto
+          # `git diff` ignores untracked files: a regeneration that adds a file must fail too.
+          drift="$(git status --porcelain --untracked-files=all -- src/gateway_plugin_server/proto)"
+          if [ -n "$drift" ]; then
+            echo "$drift"
+            echo "::error::src/gateway_plugin_server/proto differs from a fresh regeneration"
+            exit 1
+          fi
+      - name: Tests
+        working-directory: python/plugin-server
+        run: .venv/bin/python -m pytest -q
diff --git a/.github/workflows/rust.yml b/.github/workflows/rust.yml
index 32c3912..76483e8 100644
--- a/.github/workflows/rust.yml
+++ b/.github/workflows/rust.yml
@@ -80,9 +80,9 @@ jobs:
       - name: Generated Rust proto code is current
         run: |
           cargo "+$RUST_TOOLCHAIN" run --locked -p proto-gen
-          git diff --exit-code -- crates/gateway-distribution/src/proto
+          git diff --exit-code -- crates/gateway-distribution/src/proto crates/gateway-runtime/src/proto
           # New files are invisible to git diff.
-          untracked="$(git status --porcelain --untracked-files=all -- crates/gateway-distribution/src/proto)"
+          untracked="$(git status --porcelain --untracked-files=all -- crates/gateway-distribution/src/proto crates/gateway-runtime/src/proto)"
           if [ -n "$untracked" ]; then
             echo "proto-gen wrote files that are not checked in:" >&2
             echo "$untracked" >&2
diff --git a/contracts/proto/gateway/plugin/v1/plugin.proto b/contracts/proto/gateway/plugin/v1/plugin.proto
index 21d051d..fd6ffae 100644
--- a/contracts/proto/gateway/plugin/v1/plugin.proto
+++ b/contracts/proto/gateway/plugin/v1/plugin.proto
@@ -3,8 +3,17 @@ syntax = "proto3";
 package gateway.plugin.v1;
 
 // BEFORE_UPSTREAM only for M2. Body and credentials are absent by default.
+//
+// C4 contract (additive within v1; field numbers and existing values never
+// change). The gateway is the only client and the plugin server the only
+// server; both talk over a Unix domain socket. Errors travel as gRPC status
+// codes, never as a message body, and the gateway never logs or forwards a
+// gRPC status message from the plugin.
 service PluginService {
   rpc Execute(ExecuteRequest) returns (ExecuteResponse);
+  // Verifies the server at start, at reload and while a circuit is open. It
+  // carries no request data and is the only call made outside a user request.
+  rpc Describe(DescribeRequest) returns (DescribeResponse);
 }
 
 enum Phase {
@@ -18,6 +27,7 @@ message Header {
 }
 
 message ExecuteRequest {
+  // `gateway.python/v1`.
   string sdk_version = 1;
   string request_id = 2;
   string route_id = 3;
@@ -25,10 +35,15 @@ message ExecuteRequest {
   Phase phase = 5;
   string method = 6;
   // Path only, without raw query string; bounded and normalized by gateway.
+  // The effective path, at most 4096 bytes.
   string path = 7;
+  // Only the binding's `input_headers`: names lowercase, a repeated header
+  // keeps every value in order, values that are not visible ASCII are omitted.
   repeated Header allowed_headers = 8;
+  // The binding's `config` as compact JSON, at most 8 KiB.
   bytes plugin_config_json = 9;
-  // Remaining local budget; enforce an RPC deadline as well.
+  // Remaining local budget; enforce an RPC deadline as well. The RPC deadline
+  // less 1 ms.
   uint32 remaining_timeout_ms = 10;
 }
 
@@ -36,6 +51,8 @@ enum MutationOperation {
   MUTATION_OPERATION_UNSPECIFIED = 0;
   MUTATION_OPERATION_SET = 1;
   MUTATION_OPERATION_REMOVE = 2;
+  // Adds one value after the existing ones, as Lua's `append`.
+  MUTATION_OPERATION_APPEND = 3;
 }
 
 message HeaderMutation {
@@ -48,6 +65,10 @@ message ContinueAction {
   repeated HeaderMutation request_header_mutations = 1;
 }
 
+// Accepted only for a binding with `allow_reject: true`. `http_status` is
+// 400-499, `body` at most 4096 bytes, at most 8 `headers` whose names are
+// `content-type` (value `text/plain; charset=utf-8`, `application/json` or
+// `application/problem+json`), `retry-after` or `www-authenticate`.
 message RejectAction {
   uint32 http_status = 1;
   bytes body = 2;
@@ -60,3 +81,24 @@ message ExecuteResponse {
     RejectAction reject_action = 2;
   }
 }
+
+message DescribeRequest {}
+
+message PluginInfo {
+  // The plugin's name inside the server (its bundle id).
+  string name = 1;
+  string version = 2;
+  // `gateway.python/v1`.
+  string sdk_version = 3;
+  // The JSON Schema subset of `gateway-lua/src/schema.rs` that the binding's
+  // `config` must satisfy.
+  bytes config_schema_json = 4;
+  repeated Phase hooks = 5;
+}
+
+message DescribeResponse {
+  // `gateway.plugin/v1`.
+  string protocol_version = 1;
+  string server_version = 2;
+  repeated PluginInfo plugins = 3;
+}
diff --git a/python/plugin-server/scripts/gen_proto.sh b/python/plugin-server/scripts/gen_proto.sh
new file mode 100755
index 0000000..81acc87
--- /dev/null
+++ b/python/plugin-server/scripts/gen_proto.sh
@@ -0,0 +1,15 @@
+#!/bin/sh
+# Regenerates src/gateway_plugin_server/proto/gateway/plugin/v1/plugin_pb2{,_grpc}.py from
+# contracts/proto/gateway/plugin/v1/plugin.proto (C4). The import path maps the proto
+# directory onto the package, so the generated modules import each other as
+# gateway_plugin_server.proto.gateway.plugin.v1. Needs grpcio-tools (the `codegen` extra).
+# Usage: scripts/gen_proto.sh [PYTHON]   (default: the package's .venv)
+set -eu
+here=$(cd "$(dirname "$0")/.." && pwd)
+python=${1:-"$here/.venv/bin/python"}
+cd "$here"
+"$python" -m grpc_tools.protoc \
+  -Igateway_plugin_server/proto=../../contracts/proto \
+  --python_out=src \
+  --grpc_python_out=src \
+  gateway_plugin_server/proto/gateway/plugin/v1/plugin.proto
diff --git a/python/plugin-server/src/gateway_plugin_server/__init__.py b/python/plugin-server/src/gateway_plugin_server/__init__.py
new file mode 100644
index 0000000..770c510
--- /dev/null
+++ b/python/plugin-server/src/gateway_plugin_server/__init__.py
@@ -0,0 +1,2 @@
+"""ZAAF Gracia plugin server. C4a ships only the generated wire contract (`proto/`); the server,
+loader, limits and the `gateway_plugin_sdk` package arrive with C4c."""
````

The `__init__.py` files that make the proto tree a package are empty and not generated, so they are created by a command and committed with the tree:

```bash
mkdir -p python/plugin-server/src/gateway_plugin_server/proto/gateway/plugin/v1
touch python/plugin-server/src/gateway_plugin_server/proto/__init__.py \
      python/plugin-server/src/gateway_plugin_server/proto/gateway/__init__.py \
      python/plugin-server/src/gateway_plugin_server/proto/gateway/plugin/__init__.py \
      python/plugin-server/src/gateway_plugin_server/proto/gateway/plugin/v1/__init__.py
```

- [ ] **Step 4: Generate both trees**

```bash
cargo run --locked -j 4 -p proto-gen
sh python/plugin-server/scripts/gen_proto.sh "$PY"
```

Expected: `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` (about 300 lines) and `plugin_pb2.py`, `plugin_pb2_grpc.py` appear; the control tree is regenerated byte for byte (next command).

```bash
git diff --exit-code -- crates/gateway-distribution/src/proto python/control-plane/src/gateway_control/proto
git status --porcelain
```

Expected: the first command prints nothing (exit 0); the second lists exactly the files of this task.

- [ ] **Step 5: Run the tests and see them pass**

```bash
cargo test --locked -j 4 -p proto-gen
(cd python/plugin-server && "$PY" -m pytest -q)
```

Expected: `2 passed` for `proto-gen`; `6 passed` for `tests/test_proto.py`.

- [ ] **Step 6: Commit**

```bash
git add contracts/proto tools/proto-gen python/plugin-server crates/gateway-runtime/src/proto .github/workflows/rust.yml .github/workflows/plugin-server.yml
git commit -m "feat(proto): add APPEND and Describe to plugin.proto and generate the plugin client and Python trees"
```

---

## Task 2: Config document contract (schema, model, shape checks, example)

Deliverable: a document with `plugin_servers` and `kind: "python"` entries parses, every shape rule of spec §6 is a `SCHEMA_VIOLATION` with a pointer, Lua-only documents are unchanged, and the bundled example parses. Reviewer gate: the schema and the Rust parser accept and refuse the same documents, and no existing Lua test changes.

**Files:**
- Create: `examples/standalone/gateway-python.json`
- Modify: `contracts/config/native-v1alpha1.schema.json`
- Modify: `crates/gateway-config/src/model.rs`, `crates/gateway-config/src/structure.rs`
- Modify (compile fixes only): `crates/gateway-config/src/compile.rs` (one line), `crates/gateway-runtime/src/capability.rs` (one line), `crates/gateway-runtime/src/plugin_step.rs` (`prepare_after` selects Lua entries)
- Test: `crates/gateway-config/tests/parse.rs`

**Interfaces:**
- Consumes: `error::nested`, `Checker` (`header_names`, ranges) in `structure.rs`, `codes::{SCHEMA_VIOLATION, MISSING_FIELD, UNKNOWN_FIELD, INVALID_VALUE}`.
- Produces (all re-exported by `gateway_config` through `pub use model::*`):
  - `Spec.plugin_servers: Vec<PluginServer>` (`#[serde(default, skip_serializing_if = "Vec::is_empty")]`).
  - `enum Plugin { Lua(LuaPlugin), Python(PythonPlugin) }` with `fn id(&self) -> &str`, `fn as_lua(&self) -> Option<&LuaPlugin>`, `fn as_python(&self) -> Option<&PythonPlugin>`; `Serialize` is untagged, `Deserialize` is hand-written and peeks `kind`.
  - `struct LuaPlugin { id: String, kind: Option<LuaKind>, bundle: String, config: Map<String, Value> }`, `enum LuaKind { Lua }`.
  - `struct PythonPlugin { id, kind: PythonKind, server: String, plugin: String, config: Map<String, Value>, input_headers: Vec<String>, owned_headers: Vec<String>, deadline_ms: Option<u64>, failure_mode: Option<FailureMode>, allow_reject: Option<bool> }`, `enum PythonKind { Python }`, `enum FailureMode { Closed, Open }`.
  - `struct PluginServer { id, socket_path, max_in_flight, queue_capacity, queue_timeout_ms, max_request_bytes, max_response_bytes, connect_timeout_ms (each `Option<u64>`), circuit: Option<PluginCircuit>, peer_uid: Option<u64> }`, `struct PluginCircuit { failure_threshold: Option<u64>, open_ms: Option<u64> }` (the model keeps `u64`, as the rest of `model.rs`; the compiled forms narrow to `u32` after the range checks).
  - `structure.rs` constants `MAX_PLUGIN_CONFIG_BYTES = 8192`, `MAX_SOCKET_PATH_BYTES = 100`.
  - `examples/standalone/gateway-python.json`, document name `standalone-python-plugins`.

- [ ] **Step 1: Write the failing tests**

The tests cover: a full document parses and round-trips without writing defaults back; Lua entries with and without `kind`; unknown and non-string `kind`; Lua fields on a Python entry and the reverse (`UNKNOWN_FIELD` pointers); every required Python field (`MISSING_FIELD`); the bounds of every server and entry field; the socket path rules (relative, NUL, 101 bytes); the 8 KiB `config` cap; and unknown fields in a server and its circuit. The example is the document the later tasks reuse: one server `enrich` with every default written out, a fail-closed plugin that owns `x-gateway` and a fail-open one that reads `x-api-key-id` and owns `x-tier`, both bound to `echo-route`.

````diff
diff --git a/crates/gateway-config/tests/parse.rs b/crates/gateway-config/tests/parse.rs
index af7c04d..6a01f65 100644
--- a/crates/gateway-config/tests/parse.rs
+++ b/crates/gateway-config/tests/parse.rs
@@ -1,6 +1,6 @@
 mod common;
 
-use gateway_config::{ConfigError, Policy, codes, parse_config};
+use gateway_config::{ConfigError, FailureMode, LuaKind, Plugin, Policy, codes, parse_config};
 use serde_json::{Value, json};
 
 fn only_problem(err: ConfigError) -> (String, String, String) {
@@ -17,6 +17,7 @@ fn all_shipped_examples_parse() {
         "gateway-lua.json",
         "gateway-health.json",
         "gateway-edge.json",
+        "gateway-python.json",
     ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
@@ -824,3 +825,542 @@ fn cors_bounds_are_schema_violations() {
         (codes::INVALID_VALUE, "/spec/policies/0/allow_methods/0")
     );
 }
+
+// --- C4a: plugin_servers and the Python plugin form --------------------------
+
+fn python_entry() -> Value {
+    json!({
+        "id": "tier-enrich",
+        "kind": "python",
+        "server": "enrich",
+        "plugin": "tier",
+        "config": { "default_tier": "free" },
+        "input_headers": ["x-api-key-id"],
+        "owned_headers": ["x-tier"],
+        "deadline_ms": 20,
+        "failure_mode": "open",
+        "allow_reject": false
+    })
+}
+
+fn plugin_server() -> Value {
+    json!({ "id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock" })
+}
+
+fn python_doc() -> Value {
+    let mut doc = common::minimal();
+    doc["spec"]["plugins"] = json!([python_entry()]);
+    doc["spec"]["plugin_servers"] = json!([plugin_server()]);
+    doc
+}
+
+fn with_entry(entry: Value) -> Value {
+    let mut doc = python_doc();
+    doc["spec"]["plugins"] = json!([entry]);
+    doc
+}
+
+fn with_server(server: Value) -> Value {
+    let mut doc = python_doc();
+    doc["spec"]["plugin_servers"] = json!([server]);
+    doc
+}
+
+fn with_entry_field(field: &str, value: Value) -> Value {
+    let mut entry = python_entry();
+    entry[field] = value;
+    with_entry(entry)
+}
+
+fn with_server_field(field: &str, value: Value) -> Value {
+    let mut server = plugin_server();
+    server[field] = value;
+    with_server(server)
+}
+
+#[test]
+fn a_python_plugin_and_its_server_parse_with_every_field() {
+    let mut doc = python_doc();
+    doc["spec"]["plugin_servers"] = json!([{
+        "id": "enrich",
+        "socket_path": "/run/gateway-plugin/enrich.sock",
+        "max_in_flight": 64,
+        "queue_capacity": 128,
+        "queue_timeout_ms": 5,
+        "max_request_bytes": 32768,
+        "max_response_bytes": 16384,
+        "connect_timeout_ms": 200,
+        "circuit": { "failure_threshold": 5, "open_ms": 10000 },
+        "peer_uid": 996
+    }]);
+    let config = parse_config(&common::bytes(&doc)).unwrap();
+    let python = config.spec.plugins[0].as_python().unwrap();
+    assert_eq!(config.spec.plugins[0].id(), "tier-enrich");
+    assert!(config.spec.plugins[0].as_lua().is_none());
+    assert_eq!(python.server, "enrich");
+    assert_eq!(python.plugin, "tier");
+    assert_eq!(python.config["default_tier"], "free");
+    assert_eq!(python.input_headers, ["x-api-key-id"]);
+    assert_eq!(python.owned_headers, ["x-tier"]);
+    assert_eq!(python.deadline_ms, Some(20));
+    assert_eq!(python.failure_mode, Some(FailureMode::Open));
+    assert_eq!(python.allow_reject, Some(false));
+    let server = &config.spec.plugin_servers[0];
+    assert_eq!(server.socket_path, "/run/gateway-plugin/enrich.sock");
+    assert_eq!(server.max_in_flight, Some(64));
+    assert_eq!(server.circuit.as_ref().unwrap().open_ms, Some(10000));
+    assert_eq!(server.peer_uid, Some(996));
+}
+
+#[test]
+fn only_id_server_plugin_config_and_owned_headers_are_required() {
+    let mut doc = common::minimal();
+    doc["spec"]["plugins"] = json!([{
+        "id": "stamp", "kind": "python", "server": "enrich", "plugin": "stamp",
+        "config": {}, "owned_headers": ["x-stamp"]
+    }]);
+    doc["spec"]["plugin_servers"] = json!([plugin_server()]);
+    let config = parse_config(&common::bytes(&doc)).unwrap();
+    let python = config.spec.plugins[0].as_python().unwrap();
+    assert!(python.input_headers.is_empty());
+    assert_eq!(python.deadline_ms, None);
+    assert_eq!(python.failure_mode, None);
+    assert_eq!(python.allow_reject, None);
+    assert_eq!(config.spec.plugin_servers[0].max_in_flight, None);
+    assert_eq!(config.spec.plugin_servers[0].circuit, None);
+    // What was not written is not written back (the console never adds defaults).
+    let written = serde_json::to_value(&config).unwrap();
+    assert!(written["spec"]["plugins"][0].get("deadline_ms").is_none());
+    assert!(written["spec"]["plugins"][0].get("input_headers").is_none());
+    assert!(
+        written["spec"]["plugin_servers"][0]
+            .get("circuit")
+            .is_none()
+    );
+}
+
+#[test]
+fn a_python_document_round_trips_through_the_model() {
+    let doc = python_doc();
+    let config = parse_config(&common::bytes(&doc)).unwrap();
+    assert_eq!(serde_json::to_value(&config).unwrap(), doc);
+}
+
+#[test]
+fn lua_entries_with_and_without_kind_keep_working() {
+    let mut doc = common::minimal();
+    doc["spec"]["plugins"] = json!([
+        { "id": "a", "bundle": "add-header", "config": {} },
+        { "id": "b", "kind": "lua", "bundle": "add-header", "config": {} }
+    ]);
+    doc["spec"]["plugin_root"] = json!("/etc/gateway/plugins");
+    doc["spec"]["lua_executor"] =
+        json!({ "threads": 1, "queue_capacity": 8, "queue_timeout_ms": 5 });
+    let config = parse_config(&common::bytes(&doc)).unwrap();
+    let Plugin::Lua(a) = &config.spec.plugins[0] else {
+        panic!("a is not Lua")
+    };
+    let Plugin::Lua(b) = &config.spec.plugins[1] else {
+        panic!("b is not Lua")
+    };
+    assert_eq!((a.kind, b.kind), (None, Some(LuaKind::Lua)));
+    assert_eq!(a.bundle, "add-header");
+    // `kind` is written back exactly when the document had it.
+    assert_eq!(serde_json::to_value(&config).unwrap(), doc);
+    assert!(config.spec.plugin_servers.is_empty());
+    assert!(
+        serde_json::to_value(&config).unwrap()["spec"]
+            .get("plugin_servers")
+            .is_none()
+    );
+}
+
+#[test]
+fn an_unknown_plugin_kind_is_refused_at_kind_without_echoing_it() {
+    let (code, pointer, message) = only_problem(
+        parse_config(&common::bytes(&with_entry_field("kind", json!("ruby")))).unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::INVALID_VALUE, "/spec/plugins/0/kind")
+    );
+    assert!(!message.contains("ruby"), "{message}");
+    assert!(
+        message.contains("lua") && message.contains("python"),
+        "{message}"
+    );
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_entry_field("kind", json!(7)))).unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::INVALID_VALUE, "/spec/plugins/0/kind")
+    );
+}
+
+#[test]
+fn lua_and_python_fields_do_not_mix() {
+    let mut lua_with_server = json!({ "id": "a", "bundle": "add-header", "config": {} });
+    lua_with_server["server"] = json!("enrich");
+    let (code, pointer, _) =
+        only_problem(parse_config(&common::bytes(&with_entry(lua_with_server))).unwrap_err());
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::UNKNOWN_FIELD, "/spec/plugins/0/server")
+    );
+
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_entry_field(
+            "bundle",
+            json!("add-header"),
+        )))
+        .unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::UNKNOWN_FIELD, "/spec/plugins/0/bundle")
+    );
+
+    let mut lua_kind_python_fields =
+        json!({ "id": "a", "kind": "lua", "bundle": "add-header", "config": {} });
+    lua_kind_python_fields["owned_headers"] = json!(["x-a"]);
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_entry(lua_kind_python_fields))).unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::UNKNOWN_FIELD, "/spec/plugins/0/owned_headers")
+    );
+}
+
+#[test]
+fn the_required_fields_of_a_python_plugin_are_reported_by_name() {
+    for field in ["id", "server", "plugin", "config", "owned_headers"] {
+        let mut entry = python_entry();
+        entry.as_object_mut().unwrap().remove(field);
+        let (code, pointer, _) =
+            only_problem(parse_config(&common::bytes(&with_entry(entry))).unwrap_err());
+        assert_eq!(
+            (code.as_str(), pointer.as_str()),
+            (
+                codes::MISSING_FIELD,
+                format!("/spec/plugins/0/{field}").as_str()
+            ),
+            "{field}"
+        );
+    }
+}
+
+#[test]
+fn a_plugin_that_is_not_an_object_is_refused() {
+    let mut doc = python_doc();
+    doc["spec"]["plugins"] = json!(["tier-enrich"]);
+    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::INVALID_VALUE, "/spec/plugins/0")
+    );
+    assert_eq!(message, "invalid value, expected a plugin object");
+}
+
+#[test]
+fn plugin_server_bounds_are_schema_violations() {
+    let p = "/spec/plugin_servers/0";
+    let between = |field: &str, min: u64, max: u64| {
+        violation(
+            &format!("{p}/{field}"),
+            &format!("must be between {min} and {max}"),
+        )
+    };
+    let cases = [
+        (
+            with_server_field("id", json!("Enrich")),
+            violation(
+                &format!("{p}/id"),
+                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
+            ),
+        ),
+        (
+            with_server_field("max_in_flight", json!(0)),
+            between("max_in_flight", 1, 1024),
+        ),
+        (
+            with_server_field("max_in_flight", json!(1025)),
+            between("max_in_flight", 1, 1024),
+        ),
+        (
+            with_server_field("queue_capacity", json!(4097)),
+            between("queue_capacity", 0, 4096),
+        ),
+        (
+            with_server_field("queue_timeout_ms", json!(0)),
+            between("queue_timeout_ms", 1, 1000),
+        ),
+        (
+            with_server_field("queue_timeout_ms", json!(1001)),
+            between("queue_timeout_ms", 1, 1000),
+        ),
+        (
+            with_server_field("max_request_bytes", json!(1023)),
+            between("max_request_bytes", 1024, 1_048_576),
+        ),
+        (
+            with_server_field("max_request_bytes", json!(1_048_577)),
+            between("max_request_bytes", 1024, 1_048_576),
+        ),
+        (
+            with_server_field("max_response_bytes", json!(255)),
+            between("max_response_bytes", 256, 1_048_576),
+        ),
+        (
+            with_server_field("connect_timeout_ms", json!(9)),
+            between("connect_timeout_ms", 10, 5000),
+        ),
+        (
+            with_server_field("connect_timeout_ms", json!(5001)),
+            between("connect_timeout_ms", 10, 5000),
+        ),
+        (
+            with_server_field("circuit", json!({ "failure_threshold": 0 })),
+            between("circuit/failure_threshold", 1, 1000),
+        ),
+        (
+            with_server_field("circuit", json!({ "failure_threshold": 1001 })),
+            between("circuit/failure_threshold", 1, 1000),
+        ),
+        (
+            with_server_field("circuit", json!({ "open_ms": 99 })),
+            between("circuit/open_ms", 100, 600_000),
+        ),
+        (
+            with_server_field("circuit", json!({ "open_ms": 600_001 })),
+            between("circuit/open_ms", 100, 600_000),
+        ),
+        (
+            with_server_field("peer_uid", json!(4_294_967_295u64)),
+            between("peer_uid", 0, 4_294_967_294),
+        ),
+    ];
+    for (doc, expected) in cases {
+        assert_eq!(
+            problems(&doc),
+            std::slice::from_ref(&expected),
+            "{expected:?}"
+        );
+    }
+    // The extremes themselves are valid.
+    for (field, value) in [
+        ("max_in_flight", json!(1)),
+        ("max_in_flight", json!(1024)),
+        ("queue_capacity", json!(0)),
+        ("queue_timeout_ms", json!(1000)),
+        ("max_request_bytes", json!(1024)),
+        ("max_response_bytes", json!(1_048_576)),
+        ("connect_timeout_ms", json!(10)),
+        (
+            "circuit",
+            json!({ "failure_threshold": 1000, "open_ms": 100 }),
+        ),
+        ("peer_uid", json!(0)),
+        ("peer_uid", json!(4_294_967_294u64)),
+    ] {
+        parse_config(&common::bytes(&with_server_field(field, value.clone())))
+            .unwrap_or_else(|e| panic!("{field} {value}: {e}"));
+    }
+}
+
+#[test]
+fn a_socket_path_must_be_absolute_short_and_free_of_nul() {
+    let path = "/spec/plugin_servers/0/socket_path";
+    let too_long = format!("/{}", "a".repeat(100));
+    let wide = format!("/{}", "é".repeat(50)); // 51 characters, 101 bytes
+    let cases = [
+        (
+            "run/gateway-plugin/enrich.sock".to_string(),
+            vec![violation(path, "must be an absolute path")],
+        ),
+        (
+            String::new(),
+            vec![
+                violation(path, "must be an absolute path"),
+                violation(path, "length must be between 1 and 100 bytes"),
+            ],
+        ),
+        (
+            "/run/gateway\0plugin.sock".to_string(),
+            vec![violation(path, "must not contain a NUL character")],
+        ),
+        (
+            too_long,
+            vec![violation(path, "length must be between 1 and 100 bytes")],
+        ),
+        (
+            wide,
+            vec![violation(path, "length must be between 1 and 100 bytes")],
+        ),
+    ];
+    for (socket_path, expected) in cases {
+        assert_eq!(
+            problems(&with_server_field("socket_path", json!(socket_path))),
+            expected,
+            "{socket_path:?}"
+        );
+    }
+    let exactly_100 = format!("/{}", "a".repeat(99));
+    parse_config(&common::bytes(&with_server_field(
+        "socket_path",
+        json!(exactly_100),
+    )))
+    .unwrap();
+}
+
+#[test]
+fn python_plugin_bounds_are_schema_violations() {
+    let p = "/spec/plugins/0";
+    let names = |n: usize| -> Vec<String> { (0..n).map(|i| format!("x-h{i}")).collect() };
+    let cases = [
+        (
+            with_entry_field("server", json!("Enrich")),
+            violation(
+                &format!("{p}/server"),
+                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
+            ),
+        ),
+        (
+            with_entry_field("plugin", json!("1tier")),
+            violation(
+                &format!("{p}/plugin"),
+                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
+            ),
+        ),
+        (
+            with_entry_field("deadline_ms", json!(0)),
+            violation(&format!("{p}/deadline_ms"), "must be between 1 and 1000"),
+        ),
+        (
+            with_entry_field("deadline_ms", json!(1001)),
+            violation(&format!("{p}/deadline_ms"), "must be between 1 and 1000"),
+        ),
+        (
+            with_entry_field("owned_headers", json!([])),
+            violation(
+                &format!("{p}/owned_headers"),
+                "must contain at least 1 item(s)",
+            ),
+        ),
+        (
+            with_entry_field("owned_headers", json!(names(33))),
+            violation(
+                &format!("{p}/owned_headers"),
+                "must contain at most 32 item(s)",
+            ),
+        ),
+        (
+            with_entry_field("input_headers", json!(names(33))),
+            violation(
+                &format!("{p}/input_headers"),
+                "must contain at most 32 item(s)",
+            ),
+        ),
+        (
+            with_entry_field("owned_headers", json!(["X-Tier"])),
+            violation(
+                &format!("{p}/owned_headers/0"),
+                "must be a lowercase HTTP header name",
+            ),
+        ),
+        (
+            with_entry_field("input_headers", json!(["bad name"])),
+            violation(
+                &format!("{p}/input_headers/0"),
+                "must be a lowercase HTTP header name",
+            ),
+        ),
+        (
+            with_entry_field("input_headers", json!(["*"])),
+            violation(
+                &format!("{p}/input_headers/0"),
+                "* is not supported; list the header names",
+            ),
+        ),
+        (
+            with_entry_field("owned_headers", json!(["x-tier", "x-tier"])),
+            violation(&format!("{p}/owned_headers/1"), "items must be unique"),
+        ),
+    ];
+    for (doc, expected) in cases {
+        assert_eq!(
+            problems(&doc),
+            std::slice::from_ref(&expected),
+            "{expected:?}"
+        );
+    }
+    parse_config(&common::bytes(&with_entry_field(
+        "owned_headers",
+        json!(names(32)),
+    )))
+    .unwrap();
+    parse_config(&common::bytes(&with_entry_field(
+        "deadline_ms",
+        json!(1000),
+    )))
+    .unwrap();
+}
+
+#[test]
+fn a_python_plugin_config_is_capped_at_8_kib_serialized() {
+    // {"v":"..."} is 8 bytes of structure around the value.
+    let fits = "a".repeat(8192 - 8);
+    parse_config(&common::bytes(&with_entry_field(
+        "config",
+        json!({ "v": fits }),
+    )))
+    .unwrap();
+    let over = "a".repeat(8192 - 8 + 1);
+    assert_eq!(
+        problems(&with_entry_field("config", json!({ "v": over }))),
+        [violation(
+            "/spec/plugins/0/config",
+            "must be at most 8192 bytes when serialized"
+        )]
+    );
+}
+
+#[test]
+fn plugin_server_and_circuit_unknown_fields_point_at_the_field() {
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_server_field(
+            "tcp",
+            json!("127.0.0.1:1"),
+        )))
+        .unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::UNKNOWN_FIELD, "/spec/plugin_servers/0/tcp")
+    );
+    let (code, pointer, _) = only_problem(
+        parse_config(&common::bytes(&with_server_field(
+            "circuit",
+            json!({ "threshold": 3 }),
+        )))
+        .unwrap_err(),
+    );
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (
+            codes::UNKNOWN_FIELD,
+            "/spec/plugin_servers/0/circuit/threshold"
+        )
+    );
+    let mut doc = python_doc();
+    doc["spec"]["plugin_servers"][0]
+        .as_object_mut()
+        .unwrap()
+        .remove("socket_path");
+    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
+    assert_eq!(
+        (code.as_str(), pointer.as_str()),
+        (codes::MISSING_FIELD, "/spec/plugin_servers/0/socket_path")
+    );
+}
diff --git a/examples/standalone/gateway-python.json b/examples/standalone/gateway-python.json
new file mode 100644
index 0000000..76f62a2
--- /dev/null
+++ b/examples/standalone/gateway-python.json
@@ -0,0 +1,148 @@
+{
+  "apiVersion": "gateway.example.org/v1alpha1",
+  "kind": "GatewayConfig",
+  "metadata": {
+    "name": "standalone-python-plugins"
+  },
+  "spec": {
+    "listeners": [
+      {
+        "id": "http",
+        "address": "127.0.0.1:8080",
+        "protocol": "HTTP",
+        "http2": false
+      }
+    ],
+    "admin": {
+      "socket_path": "/run/gateway/admin.sock"
+    },
+    "telemetry": {
+      "metrics_address": "127.0.0.1:9090",
+      "log_level": "info"
+    },
+    "limits": {
+      "max_in_flight": 1024,
+      "max_header_bytes": 32768,
+      "max_body_bytes": 16777216
+    },
+    "timeouts": {
+      "connect_ms": 1000,
+      "upstream_header_ms": 5000,
+      "idle_ms": 60000,
+      "total_ms": 30000
+    },
+    "backends": [
+      {
+        "id": "echo",
+        "protocol": "HTTP1",
+        "load_balancing": "round_robin",
+        "endpoints": [
+          {
+            "address": "127.0.0.1:9000",
+            "weight": 1
+          }
+        ],
+        "tls": {
+          "enabled": false
+        }
+      }
+    ],
+    "routes": [
+      {
+        "id": "echo-route",
+        "listener_id": "http",
+        "hostnames": [
+          "api.localhost"
+        ],
+        "matches": [
+          {
+            "path": {
+              "type": "PathPrefix",
+              "value": "/api"
+            },
+            "methods": [
+              "GET",
+              "POST"
+            ]
+          }
+        ],
+        "action": {
+          "type": "forward",
+          "backend_refs": [
+            {
+              "backend_id": "echo",
+              "weight": 1
+            }
+          ]
+        },
+        "policy_ids": [
+          "ip-limit"
+        ],
+        "plugin_ids": [
+          "add-gateway-header",
+          "tier-enrich"
+        ]
+      }
+    ],
+    "policies": [
+      {
+        "id": "ip-limit",
+        "kind": "local_rate_limit",
+        "rate_per_second": 100,
+        "burst": 200,
+        "key": "client_ip"
+      }
+    ],
+    "plugins": [
+      {
+        "id": "add-gateway-header",
+        "kind": "python",
+        "server": "enrich",
+        "plugin": "add-header",
+        "config": {
+          "value": "gateway-mvp"
+        },
+        "owned_headers": [
+          "x-gateway"
+        ],
+        "deadline_ms": 20,
+        "failure_mode": "closed",
+        "allow_reject": false
+      },
+      {
+        "id": "tier-enrich",
+        "kind": "python",
+        "server": "enrich",
+        "plugin": "tier",
+        "config": {
+          "default_tier": "free"
+        },
+        "input_headers": [
+          "x-api-key-id"
+        ],
+        "owned_headers": [
+          "x-tier"
+        ],
+        "deadline_ms": 20,
+        "failure_mode": "open",
+        "allow_reject": false
+      }
+    ],
+    "plugin_servers": [
+      {
+        "id": "enrich",
+        "socket_path": "/run/gateway-plugin/enrich.sock",
+        "max_in_flight": 64,
+        "queue_capacity": 128,
+        "queue_timeout_ms": 5,
+        "max_request_bytes": 32768,
+        "max_response_bytes": 16384,
+        "connect_timeout_ms": 200,
+        "circuit": {
+          "failure_threshold": 5,
+          "open_ms": 10000
+        }
+      }
+    ]
+  }
+}
````

- [ ] **Step 2: Run the tests and see them fail**

```bash
cargo test --locked -j 4 -p gateway-config --test parse
```

Expected: compilation fails (`unresolved imports gateway_config::FailureMode, gateway_config::LuaKind`; `no method named as_python`, `id` and `as_lua` found for struct `Plugin`; `no field plugin_servers on type Spec`).

- [ ] **Step 3: Implement schema, model and shape checks**

Notes for the reviewer:
- `Plugin` cannot use `#[serde(untagged)]` for reading: an untagged enum hides which field was wrong. The hand-written `Deserialize` peeks `kind` (absent or `"lua"` selects Lua, `"python"` selects Python, anything else is `INVALID_VALUE` at `/kind` without echoing the value), then deserializes the chosen struct with `deny_unknown_fields`, so a mixed entry reports the exact unknown field.
- Schema: `plugin` becomes a `oneOf` of two closed objects. `owned_headers` and `input_headers` reuse `headerName` with `not: {const: "*"}`, as the CORS lists do. `socket_path` is checked with `maxLength: 100` characters in the schema and in bytes in Rust (a multi-byte path is longer in bytes than in characters).
- `plugin_step::prepare_after`, the capability warning and `unique_ids` change only enough to compile: the Lua executor sees Lua entries, and plugin ids are read through `Plugin::id`.

````diff
diff --git a/contracts/config/native-v1alpha1.schema.json b/contracts/config/native-v1alpha1.schema.json
index d0d8671..2f19310 100644
--- a/contracts/config/native-v1alpha1.schema.json
+++ b/contracts/config/native-v1alpha1.schema.json
@@ -191,6 +191,14 @@
             "queue_timeout_ms"
           ],
           "additionalProperties": false
+        },
+        "plugin_servers": {
+          "type": "array",
+          "items": {
+            "$ref": "#/$defs/pluginServer"
+          },
+          "minItems": 0,
+          "default": []
         }
       },
       "required": [
@@ -957,24 +965,196 @@
       ]
     },
     "plugin": {
+      "oneOf": [
+        {
+          "type": "object",
+          "properties": {
+            "id": {
+              "type": "string",
+              "pattern": "^[a-z][a-z0-9-]{0,62}$"
+            },
+            "kind": {
+              "const": "lua"
+            },
+            "bundle": {
+              "type": "string",
+              "pattern": "^[a-z][a-z0-9-]{0,62}$"
+            },
+            "config": {
+              "type": "object"
+            }
+          },
+          "required": [
+            "id",
+            "bundle",
+            "config"
+          ],
+          "additionalProperties": false
+        },
+        {
+          "type": "object",
+          "properties": {
+            "id": {
+              "type": "string",
+              "pattern": "^[a-z][a-z0-9-]{0,62}$"
+            },
+            "kind": {
+              "const": "python"
+            },
+            "server": {
+              "type": "string",
+              "pattern": "^[a-z][a-z0-9-]{0,62}$"
+            },
+            "plugin": {
+              "type": "string",
+              "pattern": "^[a-z][a-z0-9-]{0,62}$"
+            },
+            "config": {
+              "type": "object"
+            },
+            "input_headers": {
+              "type": "array",
+              "items": {
+                "allOf": [
+                  {
+                    "$ref": "#/$defs/headerName"
+                  },
+                  {
+                    "not": {
+                      "const": "*"
+                    }
+                  }
+                ]
+              },
+              "minItems": 0,
+              "maxItems": 32,
+              "uniqueItems": true,
+              "default": []
+            },
+            "owned_headers": {
+              "type": "array",
+              "items": {
+                "allOf": [
+                  {
+                    "$ref": "#/$defs/headerName"
+                  },
+                  {
+                    "not": {
+                      "const": "*"
+                    }
+                  }
+                ]
+              },
+              "minItems": 1,
+              "maxItems": 32,
+              "uniqueItems": true
+            },
+            "deadline_ms": {
+              "type": "integer",
+              "minimum": 1,
+              "maximum": 1000,
+              "default": 20
+            },
+            "failure_mode": {
+              "enum": [
+                "closed",
+                "open"
+              ],
+              "default": "closed"
+            },
+            "allow_reject": {
+              "type": "boolean",
+              "default": false
+            }
+          },
+          "required": [
+            "id",
+            "kind",
+            "server",
+            "plugin",
+            "config",
+            "owned_headers"
+          ],
+          "additionalProperties": false
+        }
+      ]
+    },
+    "pluginServer": {
       "type": "object",
       "properties": {
         "id": {
           "type": "string",
           "pattern": "^[a-z][a-z0-9-]{0,62}$"
         },
-        "bundle": {
+        "socket_path": {
           "type": "string",
-          "pattern": "^[a-z][a-z0-9-]{0,62}$"
+          "minLength": 1,
+          "maxLength": 100,
+          "pattern": "^/[^\\u0000]*$"
+        },
+        "max_in_flight": {
+          "type": "integer",
+          "minimum": 1,
+          "maximum": 1024,
+          "default": 64
+        },
+        "queue_capacity": {
+          "type": "integer",
+          "minimum": 0,
+          "maximum": 4096,
+          "default": 128
+        },
+        "queue_timeout_ms": {
+          "type": "integer",
+          "minimum": 1,
+          "maximum": 1000,
+          "default": 5
+        },
+        "max_request_bytes": {
+          "type": "integer",
+          "minimum": 1024,
+          "maximum": 1048576,
+          "default": 32768
+        },
+        "max_response_bytes": {
+          "type": "integer",
+          "minimum": 256,
+          "maximum": 1048576,
+          "default": 16384
         },
-        "config": {
-          "type": "object"
+        "connect_timeout_ms": {
+          "type": "integer",
+          "minimum": 10,
+          "maximum": 5000,
+          "default": 200
+        },
+        "circuit": {
+          "type": "object",
+          "properties": {
+            "failure_threshold": {
+              "type": "integer",
+              "minimum": 1,
+              "maximum": 1000,
+              "default": 5
+            },
+            "open_ms": {
+              "type": "integer",
+              "minimum": 100,
+              "maximum": 600000,
+              "default": 10000
+            }
+          },
+          "additionalProperties": false
+        },
+        "peer_uid": {
+          "type": "integer",
+          "minimum": 0,
+          "maximum": 4294967294
         }
       },
       "required": [
         "id",
-        "bundle",
-        "config"
+        "socket_path"
       ],
       "additionalProperties": false
     },
diff --git a/crates/gateway-config/src/compile.rs b/crates/gateway-config/src/compile.rs
index fa7e4b1..45aa431 100644
--- a/crates/gateway-config/src/compile.rs
+++ b/crates/gateway-config/src/compile.rs
@@ -241,7 +241,7 @@ pub fn compile_config(
         &mut problems,
     );
     let plugin_ids = unique_ids(
-        spec.plugins.iter().map(|p| p.id.as_str()),
+        spec.plugins.iter().map(Plugin::id),
         "/spec/plugins",
         &mut problems,
     );
diff --git a/crates/gateway-config/src/model.rs b/crates/gateway-config/src/model.rs
index 4fba35d..39cffdf 100644
--- a/crates/gateway-config/src/model.rs
+++ b/crates/gateway-config/src/model.rs
@@ -50,6 +50,9 @@ pub struct Spec {
     pub plugin_root: Option<String>,
     #[serde(default, skip_serializing_if = "Option::is_none")]
     pub lua_executor: Option<LuaExecutor>,
+    /// External plugin servers (C4). Never written when empty.
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub plugin_servers: Vec<PluginServer>,
 }
 
 #[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
@@ -515,14 +518,177 @@ pub struct CorsPolicy {
     pub max_age_seconds: Option<u64>,
 }
 
+/// One `spec.plugins[]` entry: a Lua bundle (the original form, `kind` absent
+/// or `"lua"`) or a Python plugin served by a `plugin_servers` entry (C4).
+///
+/// The kind is read first and the matching struct deserialized on its own,
+/// so an unknown or misplaced field is reported at its own pointer, like
+/// `Policy` (see `crate::error::nested`).
+#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
+#[serde(untagged)]
+pub enum Plugin {
+    Lua(LuaPlugin),
+    Python(PythonPlugin),
+}
+
+impl<'de> Deserialize<'de> for Plugin {
+    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
+        use serde::de::Error;
+        use serde_json::Value;
+
+        const KINDS: &[&str] = &["lua", "python"];
+
+        let value = Value::deserialize(deserializer)?;
+        let Value::Object(object) = &value else {
+            return Err(D::Error::custom("invalid value, expected a plugin object"));
+        };
+        match object.get("kind") {
+            None => from_value(value).map(Plugin::Lua),
+            Some(Value::String(kind)) if kind == "lua" => from_value(value).map(Plugin::Lua),
+            Some(Value::String(kind)) if kind == "python" => from_value(value).map(Plugin::Python),
+            Some(Value::String(other)) => Err(nested(
+                "/kind",
+                &D::Error::unknown_variant(other, KINDS).to_string(),
+            )),
+            Some(_) => Err(nested("/kind", "invalid value, expected a string")),
+        }
+        .map_err(D::Error::custom)
+    }
+}
+
+impl Plugin {
+    pub fn id(&self) -> &str {
+        match self {
+            Plugin::Lua(p) => &p.id,
+            Plugin::Python(p) => &p.id,
+        }
+    }
+
+    pub fn as_lua(&self) -> Option<&LuaPlugin> {
+        match self {
+            Plugin::Lua(p) => Some(p),
+            Plugin::Python(_) => None,
+        }
+    }
+
+    pub fn as_python(&self) -> Option<&PythonPlugin> {
+        match self {
+            Plugin::Python(p) => Some(p),
+            Plugin::Lua(_) => None,
+        }
+    }
+}
+
+/// `kind: "lua"`, the only value of the Lua form's optional `kind`.
+#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
+pub enum LuaKind {
+    #[serde(rename = "lua")]
+    Lua,
+}
+
+/// A Lua bundle plugin (V5). `kind` is written back only when the document
+/// had it.
 #[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
 #[serde(deny_unknown_fields)]
-pub struct Plugin {
+pub struct LuaPlugin {
     pub id: String,
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub kind: Option<LuaKind>,
     pub bundle: String,
     pub config: serde_json::Map<String, serde_json::Value>,
 }
 
+/// `kind: "python"`.
+#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
+pub enum PythonKind {
+    #[serde(rename = "python")]
+    Python,
+}
+
+/// Whether a plugin failure stops the request or lets it continue without
+/// the plugin.
+#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize, Serialize)]
+#[serde(rename_all = "snake_case")]
+pub enum FailureMode {
+    Closed,
+    Open,
+}
+
+/// A Python plugin binding (C4). `compile_config` resolves the defaults
+/// (`CompiledPythonPlugin`).
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct PythonPlugin {
+    pub id: String,
+    pub kind: PythonKind,
+    /// The `plugin_servers` entry that serves the plugin.
+    pub server: String,
+    /// The plugin's name inside that server.
+    pub plugin: String,
+    /// Sent on every call; at most 8 KiB serialized, never a secret.
+    pub config: serde_json::Map<String, serde_json::Value>,
+    /// The only request headers the plugin receives. Default: none.
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub input_headers: Vec<String>,
+    /// The only request headers the plugin may set, append or remove.
+    pub owned_headers: Vec<String>,
+    /// Default 20.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub deadline_ms: Option<u64>,
+    /// Default `closed`.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub failure_mode: Option<FailureMode>,
+    /// Default `false`.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub allow_reject: Option<bool>,
+}
+
+/// `spec.plugin_servers[]` (C4): a plugin server that `gatewayd` connects to
+/// over a Unix domain socket. The gateway never starts it. Every number has
+/// a default that `compile_config` resolves (`CompiledPluginServer`).
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct PluginServer {
+    pub id: String,
+    pub socket_path: String,
+    /// Default 64.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_in_flight: Option<u64>,
+    /// Default 128.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub queue_capacity: Option<u64>,
+    /// Default 5.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub queue_timeout_ms: Option<u64>,
+    /// Default 32768.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_request_bytes: Option<u64>,
+    /// Default 16384.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_response_bytes: Option<u64>,
+    /// Default 200.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub connect_timeout_ms: Option<u64>,
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub circuit: Option<PluginCircuit>,
+    /// The user id the socket's peer must have. Absent: the socket file's
+    /// owner.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub peer_uid: Option<u64>,
+}
+
+/// `plugin_servers[].circuit`.
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct PluginCircuit {
+    /// Consecutive counted failures that open the circuit. Default 5.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub failure_threshold: Option<u64>,
+    /// Default 10000.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub open_ms: Option<u64>,
+}
+
 #[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
 #[serde(deny_unknown_fields)]
 pub struct LuaExecutor {
diff --git a/crates/gateway-config/src/structure.rs b/crates/gateway-config/src/structure.rs
index d6abd99..bd211e2 100644
--- a/crates/gateway-config/src/structure.rs
+++ b/crates/gateway-config/src/structure.rs
@@ -231,8 +231,14 @@ pub(crate) fn check(config: &NativeConfig) -> Vec<Problem> {
 
     for (i, plugin) in spec.plugins.iter().enumerate() {
         let p = format!("/spec/plugins/{i}");
-        c.identifier(&format!("{p}/id"), &plugin.id);
-        c.identifier(&format!("{p}/bundle"), &plugin.bundle);
+        c.identifier(&format!("{p}/id"), plugin.id());
+        match plugin {
+            Plugin::Lua(lua) => c.identifier(&format!("{p}/bundle"), &lua.bundle),
+            Plugin::Python(python) => check_python_plugin(&mut c, &p, python),
+        }
+    }
+    for (i, server) in spec.plugin_servers.iter().enumerate() {
+        check_plugin_server(&mut c, &format!("/spec/plugin_servers/{i}"), server);
     }
     if let Some(root) = &spec.plugin_root {
         c.length("/spec/plugin_root", root, 1, 512);
@@ -342,6 +348,93 @@ fn check_client_ip(c: &mut Checker, p: &str, client_ip: &ClientIp) {
     c.opt_range(&format!("{p}/max_hops"), client_ip.max_hops, 1, 10);
 }
 
+/// The serialized `config` of a Python plugin is sent on every call.
+pub(crate) const MAX_PLUGIN_CONFIG_BYTES: usize = 8192;
+/// Longest `socket_path` (the Unix socket address limit).
+pub(crate) const MAX_SOCKET_PATH_BYTES: usize = 100;
+
+/// A Python `plugins[]` entry (C4): references, bounds and header lists. What
+/// needs other entries (the server exists, owned headers are not protected,
+/// the fail-open conditions) lives in `compile.rs`.
+fn check_python_plugin(c: &mut Checker, p: &str, plugin: &PythonPlugin) {
+    c.identifier(&format!("{p}/server"), &plugin.server);
+    c.identifier(&format!("{p}/plugin"), &plugin.plugin);
+    let config_bytes = serde_json::to_vec(&plugin.config).map_or(0, |bytes| bytes.len());
+    if config_bytes > MAX_PLUGIN_CONFIG_BYTES {
+        c.problem(
+            &format!("{p}/config"),
+            &format!("must be at most {MAX_PLUGIN_CONFIG_BYTES} bytes when serialized"),
+        );
+    }
+    c.header_names(&format!("{p}/input_headers"), &plugin.input_headers, 0, 32);
+    c.header_names(&format!("{p}/owned_headers"), &plugin.owned_headers, 1, 32);
+    c.opt_range(&format!("{p}/deadline_ms"), plugin.deadline_ms, 1, 1000);
+}
+
+/// A `plugin_servers[]` entry (C4): the socket path shape and every bound.
+fn check_plugin_server(c: &mut Checker, p: &str, server: &PluginServer) {
+    c.identifier(&format!("{p}/id"), &server.id);
+    let path = format!("{p}/socket_path");
+    if !server.socket_path.starts_with('/') {
+        c.problem(&path, "must be an absolute path");
+    }
+    if server.socket_path.contains('\0') {
+        c.problem(&path, "must not contain a NUL character");
+    }
+    if server.socket_path.is_empty() || server.socket_path.len() > MAX_SOCKET_PATH_BYTES {
+        c.problem(
+            &path,
+            &format!("length must be between 1 and {MAX_SOCKET_PATH_BYTES} bytes"),
+        );
+    }
+    c.opt_range(&format!("{p}/max_in_flight"), server.max_in_flight, 1, 1024);
+    c.opt_range(
+        &format!("{p}/queue_capacity"),
+        server.queue_capacity,
+        0,
+        4096,
+    );
+    c.opt_range(
+        &format!("{p}/queue_timeout_ms"),
+        server.queue_timeout_ms,
+        1,
+        1000,
+    );
+    c.opt_range(
+        &format!("{p}/max_request_bytes"),
+        server.max_request_bytes,
+        1024,
+        1_048_576,
+    );
+    c.opt_range(
+        &format!("{p}/max_response_bytes"),
+        server.max_response_bytes,
+        256,
+        1_048_576,
+    );
+    c.opt_range(
+        &format!("{p}/connect_timeout_ms"),
+        server.connect_timeout_ms,
+        10,
+        5000,
+    );
+    if let Some(circuit) = &server.circuit {
+        c.opt_range(
+            &format!("{p}/circuit/failure_threshold"),
+            circuit.failure_threshold,
+            1,
+            1000,
+        );
+        c.opt_range(
+            &format!("{p}/circuit/open_ms"),
+            circuit.open_ms,
+            100,
+            600_000,
+        );
+    }
+    c.opt_range(&format!("{p}/peer_uid"), server.peer_uid, 0, 4_294_967_294);
+}
+
 /// `kind: cors` (E1a). Origin grammar and the `*` rules live in `compile.rs`.
 fn check_cors(c: &mut Checker, p: &str, cors: &CorsPolicy) {
     let origins = format!("{p}/allow_origins");
@@ -512,6 +605,24 @@ impl Checker {
         }
     }
 
+    /// A list of `min` to `max` unique lowercase header names, none of them
+    /// the `*` wildcard (spec C4 section 6.2).
+    fn header_names(&mut self, pointer: &str, names: &[String], min: usize, max: usize) {
+        self.min_items(pointer, names.len(), min);
+        self.max_items(pointer, names.len(), max);
+        for (j, name) in names.iter().enumerate() {
+            if name == "*" {
+                self.problem(
+                    &format!("{pointer}/{j}"),
+                    "* is not supported; list the header names",
+                );
+            } else {
+                self.header_name(&format!("{pointer}/{j}"), name);
+            }
+        }
+        self.unique(pointer, names);
+    }
+
     fn header_name(&mut self, pointer: &str, name: &str) {
         if !header_name_ok(name) {
             self.problem(pointer, "must be a lowercase HTTP header name");
diff --git a/crates/gateway-runtime/src/capability.rs b/crates/gateway-runtime/src/capability.rs
index 474f56a..4112f30 100644
--- a/crates/gateway-runtime/src/capability.rs
+++ b/crates/gateway-runtime/src/capability.rs
@@ -92,7 +92,7 @@ fn other_warnings(config: &CompiledConfig) -> Vec<Problem> {
         if !config
             .routes
             .iter()
-            .any(|r| r.plugin_ids.contains(&plugin.id))
+            .any(|r| r.plugin_ids.iter().any(|id| id == plugin.id()))
         {
             warnings.push(Problem::new(
                 NOT_ENFORCED,
diff --git a/crates/gateway-runtime/src/plugin_step.rs b/crates/gateway-runtime/src/plugin_step.rs
index 21da5ef..2ef1ee6 100644
--- a/crates/gateway-runtime/src/plugin_step.rs
+++ b/crates/gateway-runtime/src/plugin_step.rs
@@ -7,7 +7,7 @@ use std::path::Path;
 use std::sync::Arc;
 use std::time::Duration;
 
-use gateway_config::{CompiledConfig, CompiledRoute, Problem};
+use gateway_config::{CompiledConfig, CompiledRoute, LuaPlugin, Problem};
 use gateway_lua::{
     Bundle, BundleError, BundleErrorKind, ExecutorConfig, HeaderMutation, LuaExecutor, MutationOp,
     PluginFailure, PluginInput, check_config, load_bundle, resolve_root,
@@ -73,12 +73,15 @@ impl PluginSet {
         previous: Option<&PluginSet>,
     ) -> Result<(Option<Self>, bool), Problem> {
         let spec = &config.native.spec;
-        let bound: Vec<usize> = spec
+        // Lua entries only: a Python entry is served by its plugin server,
+        // never by this set (C4; the runtime refuses one it cannot call in
+        // `unavailable_capabilities` before it gets here).
+        let bound: Vec<(usize, &LuaPlugin)> = spec
             .plugins
             .iter()
             .enumerate()
+            .filter_map(|(i, p)| Some((i, p.as_lua()?)))
             .filter(|(_, p)| config.routes.iter().any(|r| r.plugin_ids.contains(&p.id)))
-            .map(|(i, _)| i)
             .collect();
         if bound.is_empty() {
             return Ok((None, previous.is_some()));
@@ -96,8 +99,7 @@ impl PluginSet {
         let mut bundles: Vec<Bundle> = Vec::new();
         let mut by_name: HashMap<String, usize> = HashMap::new();
         let mut plugins = HashMap::new();
-        for i in bound {
-            let plugin = &spec.plugins[i];
+        for (i, plugin) in bound {
             let index = match by_name.get(&plugin.bundle) {
                 Some(&index) => index,
                 None => {
````

- [ ] **Step 4: Run the tests and see them pass**

```bash
cargo test --locked -j 4 -p gateway-config --test parse
```

Expected: `49 passed`.

- [ ] **Step 5: Format, lint and run the workspace tests**

```bash
cargo fmt --all --check
cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
cargo test --locked -j 4 --workspace
```

Expected: no formatting diff, no warning, every test passes (the Lua tests are untouched).

- [ ] **Step 6: Commit**

```bash
git add examples/standalone/gateway-python.json contracts/config/native-v1alpha1.schema.json crates/gateway-config crates/gateway-runtime
git commit -m "feat(config): plugin_servers and the Python plugin form in the native schema and model"
```

---

## Task 3: Compile Python plugins (defaults, references, conflicts)

Deliverable: `compile_config` resolves every default, checks references, credential and protected headers, the fail-open conditions and per-route owned-header conflicts, and exposes `CompiledPluginServer` and `CompiledPythonPlugin`. Reviewer gate: C4b can build a client from `CompiledConfig` alone, and Lua-only configurations compile exactly as before (except the `MISSING_DEPENDENCY` message, decision 1).

**Files:**
- Create: `crates/gateway-config/src/python_plugin.rs`
- Modify: `crates/gateway-config/src/compile.rs`, `crates/gateway-config/src/error.rs`, `crates/gateway-config/src/lib.rs`
- Test: `crates/gateway-config/tests/compile.rs`

**Interfaces:**
- Consumes: Task 2's `Plugin`, `PythonPlugin`, `PluginServer`, `FailureMode`; `is_protected_request_header`; `unique_ids`, `dedup_ids` helpers of `compile.rs`.
- Produces (exported from `gateway_config`):
  - `codes::CONFLICTING_PLUGINS = "CONFLICTING_PLUGINS"`.
  - Constants `DEFAULT_MAX_IN_FLIGHT: u32 = 64`, `DEFAULT_QUEUE_CAPACITY = 128`, `DEFAULT_QUEUE_TIMEOUT_MS = 5`, `DEFAULT_MAX_REQUEST_BYTES = 32_768`, `DEFAULT_MAX_RESPONSE_BYTES = 16_384`, `DEFAULT_CONNECT_TIMEOUT_MS = 200`, `DEFAULT_CIRCUIT_FAILURE_THRESHOLD = 5`, `DEFAULT_CIRCUIT_OPEN_MS = 10_000`, `DEFAULT_DEADLINE_MS = 20`, `MAX_PLUGIN_PATH_BYTES: usize = 4096`, `MAX_PLUGIN_HEADER_VALUE_BYTES: usize = 4096`, `CREDENTIAL_HEADERS: [&str; 3]`.
  - `struct CompiledPluginServer { id, socket_path, max_in_flight, queue_capacity, queue_timeout_ms, max_request_bytes, max_response_bytes, connect_timeout_ms, circuit_failure_threshold, circuit_open_ms: u32 (ids and path are String), peer_uid: Option<u32> }` deriving `Debug, Clone, PartialEq, Eq, Hash`.
  - `struct CompiledPythonPlugin { id, server, server_index: usize, plugin, config_json: Vec<u8>, input_headers: Vec<String>, owned_headers: Vec<String>, deadline_ms: u32, failure_mode: FailureMode, allow_reject: bool }` with `fn worst_case_request_bytes(&self) -> usize`.
  - `CompiledConfig.plugin_servers: Vec<CompiledPluginServer>`, `CompiledConfig.python_plugins: Vec<CompiledPythonPlugin>`, `CompiledConfig::python_plugin(&self, id: &str) -> Option<&CompiledPythonPlugin>`, `CompiledConfig::plugin_server(&self, id: &str) -> Option<&CompiledPluginServer>`.
  - Problems: `DUPLICATE_ID` at `/spec/plugin_servers/{i}/id`; `ADDRESS_CONFLICT` at `/spec/plugin_servers/{i}/socket_path` (the later entry); `UNKNOWN_REFERENCE` at `/spec/plugins/{i}/server`; `INVALID_VALUE` at `/spec/plugins/{i}/input_headers/{m}` ("credentials are never sent to a plugin"), `/spec/plugins/{i}/owned_headers/{m}` ("is managed by the gateway and cannot be set by a plugin") and `/spec/plugins/{i}/failure_mode` ("a plugin that may reject cannot be fail-open; set allow_reject to false"); `CONFLICTING_PLUGINS` at `/spec/plugins/{later}/owned_headers/{m}` ("another plugin bound to the same route already owns this header").

- [ ] **Step 1: Write the failing tests**

The tests assert: every default of the example resolved; lookups by id; a Lua-only document has no Python state; the worst-case size formula; the Lua root and executor requirement; the three references (server id uniqueness, shared socket path, unknown server); credential input and protected owned headers; the fail-open conditions; and the owned-header conflicts (route order, two routes binding the same pair reported once, entries that are unbound or bound by different routes never conflict).

````diff
diff --git a/crates/gateway-config/tests/compile.rs b/crates/gateway-config/tests/compile.rs
index 3ed9a86..ac92d70 100644
--- a/crates/gateway-config/tests/compile.rs
+++ b/crates/gateway-config/tests/compile.rs
@@ -1,8 +1,8 @@
 mod common;
 
 use gateway_config::{
-    AllowedOrigins, CompileContext, ConfigError, ForwardedHeader, PathRule, codes, compile_config,
-    parse_config,
+    AllowedOrigins, CompileContext, CompiledPluginServer, ConfigError, FailureMode,
+    ForwardedHeader, PathRule, codes, compile_config, parse_config,
 };
 use serde_json::{Value, json};
 
@@ -40,6 +40,7 @@ fn compiles_every_shipped_example() {
         "gateway-jwt.json",
         "gateway-lua.json",
         "gateway-edge.json",
+        "gateway-python.json",
     ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
@@ -913,3 +914,359 @@ fn a_route_binds_at_most_one_cors_policy() {
     doc["spec"]["routes"][0]["policy_ids"] = json!(["ip", "a"]);
     compile(&doc).unwrap();
 }
+
+// --- C4a: plugin servers and Python plugins ----------------------------------
+
+fn python_entry(id: &str, owned: &[&str]) -> Value {
+    json!({
+        "id": id,
+        "kind": "python",
+        "server": "enrich",
+        "plugin": id,
+        "config": { "default_tier": "free" },
+        "owned_headers": owned
+    })
+}
+
+fn python_doc(entries: &[Value]) -> Value {
+    let mut doc = common::minimal();
+    doc["spec"]["plugins"] = json!(entries);
+    doc["spec"]["plugin_servers"] =
+        json!([{ "id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock" }]);
+    doc["spec"]["routes"][0]["plugin_ids"] =
+        json!(entries.iter().map(|e| e["id"].clone()).collect::<Vec<_>>());
+    doc
+}
+
+fn conflict(pointer: &str) -> (&'static str, String, String) {
+    (
+        codes::CONFLICTING_PLUGINS,
+        pointer.to_string(),
+        "another plugin bound to the same route already owns this header".to_string(),
+    )
+}
+
+#[test]
+fn plugin_server_defaults_are_resolved() {
+    let compiled = compile(&python_doc(&[python_entry("tier", &["x-tier"])])).unwrap();
+    assert_eq!(
+        compiled.plugin_servers,
+        [CompiledPluginServer {
+            id: "enrich".into(),
+            socket_path: "/run/gateway-plugin/enrich.sock".into(),
+            max_in_flight: 64,
+            queue_capacity: 128,
+            queue_timeout_ms: 5,
+            max_request_bytes: 32768,
+            max_response_bytes: 16384,
+            connect_timeout_ms: 200,
+            circuit_failure_threshold: 5,
+            circuit_open_ms: 10000,
+            peer_uid: None,
+        }]
+    );
+    let mut doc = python_doc(&[python_entry("tier", &["x-tier"])]);
+    doc["spec"]["plugin_servers"][0] = json!({
+        "id": "enrich",
+        "socket_path": "/run/gateway-plugin/enrich.sock",
+        "max_in_flight": 1,
+        "queue_capacity": 0,
+        "queue_timeout_ms": 9,
+        "max_request_bytes": 2048,
+        "max_response_bytes": 512,
+        "connect_timeout_ms": 11,
+        "circuit": { "failure_threshold": 2, "open_ms": 300 },
+        "peer_uid": 996
+    });
+    let server = &compile(&doc).unwrap().plugin_servers[0];
+    assert_eq!(
+        (
+            server.max_in_flight,
+            server.queue_capacity,
+            server.queue_timeout_ms,
+            server.max_request_bytes,
+            server.max_response_bytes,
+            server.connect_timeout_ms,
+            server.circuit_failure_threshold,
+            server.circuit_open_ms,
+            server.peer_uid
+        ),
+        (1, 0, 9, 2048, 512, 11, 2, 300, Some(996))
+    );
+}
+
+#[test]
+fn python_plugin_defaults_and_lookups() {
+    let mut entry = python_entry("tier", &["x-tier", "x-plan"]);
+    entry["input_headers"] = json!(["x-api-key-id"]);
+    let compiled = compile(&python_doc(&[entry])).unwrap();
+    let plugin = compiled.python_plugin("tier").unwrap();
+    assert_eq!(plugin.server, "enrich");
+    assert_eq!(plugin.server_index, 0);
+    assert_eq!(plugin.plugin, "tier");
+    assert_eq!(plugin.config_json, br#"{"default_tier":"free"}"#);
+    assert_eq!(plugin.input_headers, ["x-api-key-id"]);
+    assert_eq!(plugin.owned_headers, ["x-tier", "x-plan"]);
+    assert_eq!(
+        (plugin.deadline_ms, plugin.failure_mode, plugin.allow_reject),
+        (20, FailureMode::Closed, false)
+    );
+    assert_eq!(compiled.plugin_server("enrich").unwrap().id, "enrich");
+    assert!(compiled.python_plugin("nope").is_none());
+    assert!(compiled.plugin_server("nope").is_none());
+    assert_eq!(compiled.routes[0].plugin_ids, ["tier"]);
+}
+
+#[test]
+fn a_lua_only_document_has_no_python_state() {
+    let compiled = compile(&common::minimal()).unwrap();
+    assert!(compiled.plugin_servers.is_empty());
+    assert!(compiled.python_plugins.is_empty());
+}
+
+#[test]
+fn the_worst_case_request_counts_path_config_and_each_input_header() {
+    let mut entry = python_entry("tier", &["x-tier"]);
+    entry["input_headers"] = json!(["x-api-key-id", "x-a"]);
+    let compiled = compile(&python_doc(&[entry])).unwrap();
+    let plugin = compiled.python_plugin("tier").unwrap();
+    assert_eq!(
+        plugin.worst_case_request_bytes(),
+        4096 + plugin.config_json.len() + (12 + 4096) + (3 + 4096)
+    );
+    let bare = compile(&python_doc(&[python_entry("tier", &["x-tier"])])).unwrap();
+    assert_eq!(
+        bare.python_plugin("tier")
+            .unwrap()
+            .worst_case_request_bytes(),
+        4096 + bare.python_plugin("tier").unwrap().config_json.len()
+    );
+}
+
+#[test]
+fn plugin_root_and_executor_are_required_only_when_a_lua_entry_exists() {
+    // Python entries alone need neither.
+    compile(&python_doc(&[python_entry("tier", &["x-tier"])])).unwrap();
+    // One Lua entry brings the requirement back, even beside Python ones.
+    let mut doc = python_doc(&[python_entry("tier", &["x-tier"])]);
+    doc["spec"]["plugins"]
+        .as_array_mut()
+        .unwrap()
+        .push(json!({ "id": "lua-one", "bundle": "add-header", "config": {} }));
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [
+            (codes::MISSING_DEPENDENCY, "/spec/plugin_root".to_string()),
+            (codes::MISSING_DEPENDENCY, "/spec/lua_executor".to_string()),
+        ]
+    );
+    assert_eq!(
+        compile_problems(&doc)[0].2,
+        "required when Lua plugins are configured"
+    );
+    doc["spec"]["plugin_root"] = json!("/etc/gateway/plugins");
+    doc["spec"]["lua_executor"] =
+        json!({ "threads": 1, "queue_capacity": 8, "queue_timeout_ms": 5 });
+    compile(&doc).unwrap();
+}
+
+#[test]
+fn references_are_checked() {
+    // A server that does not exist.
+    let mut doc = python_doc(&[python_entry("tier", &["x-tier"])]);
+    doc["spec"]["plugins"][0]["server"] = json!("missing");
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [(
+            codes::UNKNOWN_REFERENCE,
+            "/spec/plugins/0/server".to_string()
+        )]
+    );
+    assert_eq!(
+        compile_problems(&doc)[0].2,
+        "refers to a plugin server that does not exist"
+    );
+
+    // Two servers with one id, and with one socket path.
+    let mut doc = python_doc(&[python_entry("tier", &["x-tier"])]);
+    let server = doc["spec"]["plugin_servers"][0].clone();
+    doc["spec"]["plugin_servers"]
+        .as_array_mut()
+        .unwrap()
+        .push(server);
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [
+            (codes::DUPLICATE_ID, "/spec/plugin_servers/1/id".to_string()),
+            (
+                codes::ADDRESS_CONFLICT,
+                "/spec/plugin_servers/1/socket_path".to_string()
+            ),
+        ]
+    );
+    let mut doc = python_doc(&[python_entry("tier", &["x-tier"])]);
+    doc["spec"]["plugin_servers"]
+        .as_array_mut()
+        .unwrap()
+        .push(json!({
+            "id": "other", "socket_path": "/run/gateway-plugin/enrich.sock"
+        }));
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [(
+            codes::ADDRESS_CONFLICT,
+            "/spec/plugin_servers/1/socket_path".to_string()
+        )]
+    );
+
+    // One plugin id across the two kinds, and a route that binds one twice.
+    let mut doc = python_doc(&[python_entry("tier", &["x-tier"])]);
+    doc["spec"]["plugins"]
+        .as_array_mut()
+        .unwrap()
+        .push(json!({ "id": "tier", "bundle": "add-header", "config": {} }));
+    doc["spec"]["plugin_root"] = json!("/etc/gateway/plugins");
+    doc["spec"]["lua_executor"] =
+        json!({ "threads": 1, "queue_capacity": 8, "queue_timeout_ms": 5 });
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [(codes::DUPLICATE_ID, "/spec/plugins/1/id".to_string())]
+    );
+    let mut doc = python_doc(&[python_entry("tier", &["x-tier"])]);
+    doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier", "tier"]);
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [(
+            codes::DUPLICATE_REFERENCE,
+            "/spec/routes/0/plugin_ids/1".to_string()
+        )]
+    );
+}
+
+#[test]
+fn credential_headers_are_never_inputs_and_protected_headers_are_never_owned() {
+    for name in ["authorization", "proxy-authorization", "cookie"] {
+        let mut entry = python_entry("tier", &["x-tier"]);
+        entry["input_headers"] = json!(["x-ok", name]);
+        assert_eq!(
+            compile_problems(&python_doc(&[entry])),
+            [invalid(
+                "/spec/plugins/0/input_headers/1",
+                "credentials are never sent to a plugin"
+            )],
+            "{name}"
+        );
+    }
+    // Other protected names may be read: only credentials are refused as input.
+    let mut entry = python_entry("tier", &["x-tier"]);
+    entry["input_headers"] = json!(["host", "x-forwarded-for", "forwarded"]);
+    compile(&python_doc(&[entry])).unwrap();
+
+    for name in [
+        "host",
+        "content-length",
+        "authorization",
+        "cookie",
+        "forwarded",
+        "x-real-ip",
+        "x-request-id",
+        "x-forwarded-for",
+        "x-forwarded-anything",
+    ] {
+        assert_eq!(
+            compile_problems(&python_doc(&[python_entry("tier", &["x-tier", name])])),
+            [invalid(
+                "/spec/plugins/0/owned_headers/1",
+                "is managed by the gateway and cannot be set by a plugin"
+            )],
+            "{name}"
+        );
+    }
+}
+
+#[test]
+fn fail_open_is_for_plugins_that_cannot_reject() {
+    let with = |mode: Option<&str>, reject: Option<bool>| {
+        let mut entry = python_entry("tier", &["x-tier"]);
+        if let Some(mode) = mode {
+            entry["failure_mode"] = json!(mode);
+        }
+        if let Some(reject) = reject {
+            entry["allow_reject"] = json!(reject);
+        }
+        python_doc(&[entry])
+    };
+    assert_eq!(
+        compile_problems(&with(Some("open"), Some(true))),
+        [invalid(
+            "/spec/plugins/0/failure_mode",
+            "a plugin that may reject cannot be fail-open; set allow_reject to false"
+        )]
+    );
+    for (mode, reject) in [
+        (Some("closed"), Some(true)),
+        (Some("open"), Some(false)),
+        (Some("open"), None),
+        (None, Some(true)),
+        (None, None),
+    ] {
+        compile(&with(mode, reject)).unwrap_or_else(|e| panic!("{mode:?} {reject:?}: {e}"));
+    }
+    let open = compile(&with(Some("open"), None)).unwrap();
+    assert_eq!(
+        open.python_plugin("tier").unwrap().failure_mode,
+        FailureMode::Open
+    );
+    let rejecting = compile(&with(None, Some(true))).unwrap();
+    assert!(rejecting.python_plugin("tier").unwrap().allow_reject);
+}
+
+#[test]
+fn two_plugins_on_one_route_may_not_own_the_same_header() {
+    let a = python_entry("a", &["x-a", "x-shared"]);
+    let b = python_entry("b", &["x-b", "x-shared"]);
+    // The later binding of the route is the one reported.
+    let doc = python_doc(&[a.clone(), b.clone()]);
+    assert_eq!(
+        compile_problems(&doc),
+        [conflict("/spec/plugins/1/owned_headers/1")]
+    );
+    // Order is the route's, not the document's.
+    let mut reversed = python_doc(&[a.clone(), b.clone()]);
+    reversed["spec"]["routes"][0]["plugin_ids"] = json!(["b", "a"]);
+    assert_eq!(
+        compile_problems(&reversed),
+        [conflict("/spec/plugins/0/owned_headers/1")]
+    );
+    // Two routes reaching the same pair report it once.
+    let mut two_routes = python_doc(&[a.clone(), b.clone()]);
+    let mut second = two_routes["spec"]["routes"][0].clone();
+    second["id"] = json!("second");
+    second["matches"][0]["path"]["value"] = json!("/other");
+    two_routes["spec"]["routes"]
+        .as_array_mut()
+        .unwrap()
+        .push(second);
+    assert_eq!(
+        compile_problems(&two_routes),
+        [conflict("/spec/plugins/1/owned_headers/1")]
+    );
+    // The same pair on different routes is fine.
+    let mut apart = python_doc(&[a.clone(), b.clone()]);
+    apart["spec"]["routes"][0]["plugin_ids"] = json!(["a"]);
+    let mut other = apart["spec"]["routes"][0].clone();
+    other["id"] = json!("other");
+    other["matches"][0]["path"]["value"] = json!("/other");
+    other["plugin_ids"] = json!(["b"]);
+    apart["spec"]["routes"].as_array_mut().unwrap().push(other);
+    compile(&apart).unwrap();
+    // Unbound entries do not conflict, and distinct headers never do.
+    let mut unbound = python_doc(&[a, b]);
+    unbound["spec"]["routes"][0]["plugin_ids"] = json!(["a"]);
+    compile(&unbound).unwrap();
+    compile(&python_doc(&[
+        python_entry("a", &["x-a"]),
+        python_entry("b", &["x-b"]),
+    ]))
+    .unwrap();
+}
````

- [ ] **Step 2: Run the tests and see them fail**

```bash
cargo test --locked -j 4 -p gateway-config --test compile
```

Expected: compilation fails (`CompiledPluginServer` is not found in `gateway_config`).

- [ ] **Step 3: Implement the compile step**

`python_plugin.rs` holds the pure compile functions so `compile.rs` only orchestrates. `CompiledPluginServer` derives `Eq` and `Hash` on purpose: C4b keys reload carry-over on it (spec §9.1: "a client is reused when the server's fingerprint is unchanged"). `config_json` is serialized once here because it is sent on every call.

````diff
diff --git a/crates/gateway-config/src/compile.rs b/crates/gateway-config/src/compile.rs
index 45aa431..32c64a9 100644
--- a/crates/gateway-config/src/compile.rs
+++ b/crates/gateway-config/src/compile.rs
@@ -9,6 +9,10 @@ use crate::cidr::{Cidr, CidrSet};
 use crate::cors::{CompiledCors, compile_cors};
 use crate::error::{ConfigError, Problem, codes};
 use crate::model::*;
+use crate::python_plugin::{
+    CompiledPluginServer, CompiledPythonPlugin, check_owned_conflicts, compile_python_plugin,
+    compile_server,
+};
 
 /// Inputs that change how a configuration compiles. Standalone file mode is
 /// the only context in V2; managed and Kubernetes contexts come later.
@@ -35,6 +39,25 @@ pub struct CompiledConfig {
     /// Exact before PathPrefix, then longer path, then more header and
     /// query predicates, then configuration order. `select_route` walks it.
     pub order: Vec<(usize, usize)>,
+    /// `spec.plugin_servers`, defaults resolved, in document order (C4).
+    pub plugin_servers: Vec<CompiledPluginServer>,
+    /// The Python entries of `spec.plugins`, defaults resolved, in document
+    /// order (C4). A route's `plugin_ids` mixes Lua and Python ids: look an
+    /// id up with `python_plugin`.
+    pub python_plugins: Vec<CompiledPythonPlugin>,
+}
+
+impl CompiledConfig {
+    /// The Python entry with this plugin id; `None` for a Lua entry or an
+    /// unknown id.
+    pub fn python_plugin(&self, id: &str) -> Option<&CompiledPythonPlugin> {
+        self.python_plugins.iter().find(|p| p.id == id)
+    }
+
+    /// The plugin server with this id.
+    pub fn plugin_server(&self, id: &str) -> Option<&CompiledPluginServer> {
+        self.plugin_servers.iter().find(|s| s.id == id)
+    }
 }
 
 #[derive(Debug, Clone)]
@@ -245,6 +268,11 @@ pub fn compile_config(
         "/spec/plugins",
         &mut problems,
     );
+    let server_ids = unique_ids(
+        spec.plugin_servers.iter().map(|s| s.id.as_str()),
+        "/spec/plugin_servers",
+        &mut problems,
+    );
 
     let mut listeners = Vec::new();
     let mut bound: HashSet<SocketAddr> = HashSet::new();
@@ -361,6 +389,38 @@ pub fn compile_config(
         }
     }
 
+    // Plugin servers and the Python entries that use them (C4).
+    let mut plugin_servers = Vec::new();
+    let mut sockets: HashSet<&str> = HashSet::new();
+    for (i, server) in spec.plugin_servers.iter().enumerate() {
+        if !sockets.insert(server.socket_path.as_str()) {
+            problems.push(Problem::new(
+                codes::ADDRESS_CONFLICT,
+                format!("/spec/plugin_servers/{i}/socket_path"),
+                "another plugin server already uses this socket path",
+            ));
+        }
+        plugin_servers.push(compile_server(server));
+    }
+    let mut python_plugins = Vec::new();
+    for (i, plugin) in spec.plugins.iter().enumerate() {
+        let Plugin::Python(python) = plugin else {
+            continue;
+        };
+        let p = format!("/spec/plugins/{i}");
+        match server_ids.get(python.server.as_str()) {
+            Some(&server_index) => {
+                python_plugins.push(compile_python_plugin(
+                    python,
+                    server_index,
+                    &p,
+                    &mut problems,
+                ));
+            }
+            None => problems.push(unknown_reference(format!("{p}/server"), "plugin server")),
+        }
+    }
+
     let mut routes = Vec::new();
     for (i, r) in spec.routes.iter().enumerate() {
         let p = format!("/spec/routes/{i}");
@@ -453,22 +513,35 @@ pub fn compile_config(
         check_policy_binding(r, i, spec, &policy_ids, &mut problems);
     }
 
-    if !spec.plugins.is_empty() {
+    // `plugin_root` and `lua_executor` serve Lua bundles only; a document
+    // whose plugins are all Python needs neither (C4).
+    if spec.plugins.iter().any(|p| p.as_lua().is_some()) {
         if spec.plugin_root.is_none() {
             problems.push(Problem::new(
                 codes::MISSING_DEPENDENCY,
                 "/spec/plugin_root",
-                "required when plugins are configured",
+                "required when Lua plugins are configured",
             ));
         }
         if spec.lua_executor.is_none() {
             problems.push(Problem::new(
                 codes::MISSING_DEPENDENCY,
                 "/spec/lua_executor",
-                "required when plugins are configured",
+                "required when Lua plugins are configured",
             ));
         }
     }
+    // Two Python plugins on one route may not own the same header.
+    let mut reported = HashSet::new();
+    for route in &spec.routes {
+        let bound: Vec<(usize, &PythonPlugin)> = dedup_ids(&route.plugin_ids)
+            .filter_map(|id| {
+                let &index = plugin_ids.get(id)?;
+                Some((index, spec.plugins[index].as_python()?))
+            })
+            .collect();
+        check_owned_conflicts(&bound, &mut reported, &mut problems);
+    }
 
     ConfigError::from_problems(problems)?;
 
@@ -493,6 +566,8 @@ pub fn compile_config(
         backends,
         routes,
         order,
+        plugin_servers,
+        python_plugins,
     })
 }
 
diff --git a/crates/gateway-config/src/error.rs b/crates/gateway-config/src/error.rs
index cb62f1f..b8b9cb3 100644
--- a/crates/gateway-config/src/error.rs
+++ b/crates/gateway-config/src/error.rs
@@ -19,6 +19,7 @@ pub mod codes {
     pub const INVALID_MATCH: &str = "INVALID_MATCH";
     pub const MISSING_DEPENDENCY: &str = "MISSING_DEPENDENCY";
     pub const CONFLICTING_POLICIES: &str = "CONFLICTING_POLICIES";
+    pub const CONFLICTING_PLUGINS: &str = "CONFLICTING_PLUGINS";
 }
 
 /// One problem found in a configuration document.
diff --git a/crates/gateway-config/src/lib.rs b/crates/gateway-config/src/lib.rs
index 233544a..104dc47 100644
--- a/crates/gateway-config/src/lib.rs
+++ b/crates/gateway-config/src/lib.rs
@@ -10,6 +10,7 @@ mod error;
 mod model;
 mod parse;
 mod protected;
+mod python_plugin;
 mod request;
 mod route;
 mod structure;
@@ -30,5 +31,12 @@ pub use error::{ConfigError, Problem, codes};
 pub use model::*;
 pub use parse::parse_config;
 pub use protected::{PROTECTED_REQUEST_HEADERS, is_protected_request_header};
+pub use python_plugin::{
+    CREDENTIAL_HEADERS, CompiledPluginServer, CompiledPythonPlugin,
+    DEFAULT_CIRCUIT_FAILURE_THRESHOLD, DEFAULT_CIRCUIT_OPEN_MS, DEFAULT_CONNECT_TIMEOUT_MS,
+    DEFAULT_DEADLINE_MS, DEFAULT_MAX_IN_FLIGHT, DEFAULT_MAX_REQUEST_BYTES,
+    DEFAULT_MAX_RESPONSE_BYTES, DEFAULT_QUEUE_CAPACITY, DEFAULT_QUEUE_TIMEOUT_MS,
+    MAX_PLUGIN_HEADER_VALUE_BYTES, MAX_PLUGIN_PATH_BYTES,
+};
 pub use request::{RequestMeta, RequestMetaError};
 pub use route::select_route;
diff --git a/crates/gateway-config/src/python_plugin.rs b/crates/gateway-config/src/python_plugin.rs
new file mode 100644
index 0000000..03dd423
--- /dev/null
+++ b/crates/gateway-config/src/python_plugin.rs
@@ -0,0 +1,215 @@
+//! Python plugins (C4): the compiled form of `spec.plugin_servers[]` and of
+//! the Python `spec.plugins[]` entries, with every default resolved.
+//!
+//! The runtime client (C4b) keys one connection on a `CompiledPluginServer`
+//! (two equal values describe the same server, so a reload may carry the
+//! connection, queue and circuit over) and reads a binding's per-route
+//! choices from a `CompiledPythonPlugin`.
+
+use std::collections::HashSet;
+
+use crate::error::{Problem, codes};
+use crate::model::{FailureMode, PluginServer, PythonPlugin};
+use crate::protected::is_protected_request_header;
+
+/// `plugin_servers[].max_in_flight` when absent.
+pub const DEFAULT_MAX_IN_FLIGHT: u32 = 64;
+/// `plugin_servers[].queue_capacity` when absent.
+pub const DEFAULT_QUEUE_CAPACITY: u32 = 128;
+/// `plugin_servers[].queue_timeout_ms` when absent (the Lua executor's).
+pub const DEFAULT_QUEUE_TIMEOUT_MS: u32 = 5;
+/// `plugin_servers[].max_request_bytes` when absent.
+pub const DEFAULT_MAX_REQUEST_BYTES: u32 = 32_768;
+/// `plugin_servers[].max_response_bytes` when absent.
+pub const DEFAULT_MAX_RESPONSE_BYTES: u32 = 16_384;
+/// `plugin_servers[].connect_timeout_ms` when absent.
+pub const DEFAULT_CONNECT_TIMEOUT_MS: u32 = 200;
+/// `plugin_servers[].circuit.failure_threshold` when absent.
+pub const DEFAULT_CIRCUIT_FAILURE_THRESHOLD: u32 = 5;
+/// `plugin_servers[].circuit.open_ms` when absent.
+pub const DEFAULT_CIRCUIT_OPEN_MS: u32 = 10_000;
+/// `plugins[].deadline_ms` when absent.
+pub const DEFAULT_DEADLINE_MS: u32 = 20;
+
+/// The longest effective path the gateway sends to a plugin.
+pub const MAX_PLUGIN_PATH_BYTES: usize = 4096;
+/// The longest header value the gateway accepts from a client for a plugin
+/// (`gateway_lua::input` caps values at the same size).
+pub const MAX_PLUGIN_HEADER_VALUE_BYTES: usize = 4096;
+
+/// Request headers that carry credentials. A plugin never receives them.
+pub const CREDENTIAL_HEADERS: [&str; 3] = ["authorization", "proxy-authorization", "cookie"];
+
+/// A `plugin_servers[]` entry with its defaults. Equal values describe the
+/// same server; `id` is part of the value.
+#[derive(Debug, Clone, PartialEq, Eq, Hash)]
+pub struct CompiledPluginServer {
+    pub id: String,
+    pub socket_path: String,
+    pub max_in_flight: u32,
+    pub queue_capacity: u32,
+    pub queue_timeout_ms: u32,
+    pub max_request_bytes: u32,
+    pub max_response_bytes: u32,
+    pub connect_timeout_ms: u32,
+    pub circuit_failure_threshold: u32,
+    pub circuit_open_ms: u32,
+    /// `None`: the socket file's owner.
+    pub peer_uid: Option<u32>,
+}
+
+/// A Python `plugins[]` entry with its defaults.
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct CompiledPythonPlugin {
+    pub id: String,
+    /// The `plugin_servers[]` id, and its index in `CompiledConfig::plugin_servers`.
+    pub server: String,
+    pub server_index: usize,
+    /// The plugin's name inside the server.
+    pub plugin: String,
+    /// `config` as compact JSON, at most 8 KiB: what `plugin_config_json`
+    /// carries on every call.
+    pub config_json: Vec<u8>,
+    /// Lowercase, in the order written; never a credential header.
+    pub input_headers: Vec<String>,
+    /// Lowercase, in the order written; never a protected header.
+    pub owned_headers: Vec<String>,
+    pub deadline_ms: u32,
+    pub failure_mode: FailureMode,
+    pub allow_reject: bool,
+}
+
+impl CompiledPythonPlugin {
+    /// The most bytes a call of this binding can carry, counting the path at
+    /// its cap, the configuration, and each input header's name and a value
+    /// at its cap. Protobuf framing is not counted, so it is a floor of the
+    /// worst case: a server whose `max_request_bytes` is below it can refuse
+    /// a request that a client built from legal headers.
+    pub fn worst_case_request_bytes(&self) -> usize {
+        MAX_PLUGIN_PATH_BYTES
+            + self.config_json.len()
+            + self
+                .input_headers
+                .iter()
+                .map(|name| name.len() + MAX_PLUGIN_HEADER_VALUE_BYTES)
+                .sum::<usize>()
+    }
+}
+
+/// `config` as compact JSON (what the gateway sends on every call).
+pub(crate) fn config_json(config: &serde_json::Map<String, serde_json::Value>) -> Vec<u8> {
+    serde_json::to_vec(config).unwrap_or_default()
+}
+
+/// Resolves a server's defaults. Ranges were checked by `parse_config`, so
+/// the narrowing casts cannot truncate.
+pub(crate) fn compile_server(server: &PluginServer) -> CompiledPluginServer {
+    let circuit = server.circuit.as_ref();
+    CompiledPluginServer {
+        id: server.id.clone(),
+        socket_path: server.socket_path.clone(),
+        max_in_flight: server
+            .max_in_flight
+            .map_or(DEFAULT_MAX_IN_FLIGHT, |v| v as u32),
+        queue_capacity: server
+            .queue_capacity
+            .map_or(DEFAULT_QUEUE_CAPACITY, |v| v as u32),
+        queue_timeout_ms: server
+            .queue_timeout_ms
+            .map_or(DEFAULT_QUEUE_TIMEOUT_MS, |v| v as u32),
+        max_request_bytes: server
+            .max_request_bytes
+            .map_or(DEFAULT_MAX_REQUEST_BYTES, |v| v as u32),
+        max_response_bytes: server
+            .max_response_bytes
+            .map_or(DEFAULT_MAX_RESPONSE_BYTES, |v| v as u32),
+        connect_timeout_ms: server
+            .connect_timeout_ms
+            .map_or(DEFAULT_CONNECT_TIMEOUT_MS, |v| v as u32),
+        circuit_failure_threshold: circuit
+            .and_then(|c| c.failure_threshold)
+            .map_or(DEFAULT_CIRCUIT_FAILURE_THRESHOLD, |v| v as u32),
+        circuit_open_ms: circuit
+            .and_then(|c| c.open_ms)
+            .map_or(DEFAULT_CIRCUIT_OPEN_MS, |v| v as u32),
+        peer_uid: server.peer_uid.map(|v| v as u32),
+    }
+}
+
+/// Resolves a binding's defaults and checks the rules that need more than the
+/// entry itself: credential and protected headers, and the fail-open
+/// conditions. The caller resolves `server_index` (and reports
+/// `UNKNOWN_REFERENCE` when the server does not exist).
+pub(crate) fn compile_python_plugin(
+    plugin: &PythonPlugin,
+    server_index: usize,
+    pointer: &str,
+    problems: &mut Vec<Problem>,
+) -> CompiledPythonPlugin {
+    for (j, name) in plugin.input_headers.iter().enumerate() {
+        if CREDENTIAL_HEADERS.contains(&name.as_str()) {
+            problems.push(Problem::new(
+                codes::INVALID_VALUE,
+                format!("{pointer}/input_headers/{j}"),
+                "credentials are never sent to a plugin",
+            ));
+        }
+    }
+    for (j, name) in plugin.owned_headers.iter().enumerate() {
+        if is_protected_request_header(name) {
+            problems.push(Problem::new(
+                codes::INVALID_VALUE,
+                format!("{pointer}/owned_headers/{j}"),
+                "is managed by the gateway and cannot be set by a plugin",
+            ));
+        }
+    }
+    let failure_mode = plugin.failure_mode.unwrap_or(FailureMode::Closed);
+    let allow_reject = plugin.allow_reject.unwrap_or(false);
+    if failure_mode == FailureMode::Open && allow_reject {
+        problems.push(Problem::new(
+            codes::INVALID_VALUE,
+            format!("{pointer}/failure_mode"),
+            "a plugin that may reject cannot be fail-open; set allow_reject to false",
+        ));
+    }
+    CompiledPythonPlugin {
+        id: plugin.id.clone(),
+        server: plugin.server.clone(),
+        server_index,
+        plugin: plugin.plugin.clone(),
+        config_json: config_json(&plugin.config),
+        input_headers: plugin.input_headers.clone(),
+        owned_headers: plugin.owned_headers.clone(),
+        deadline_ms: plugin.deadline_ms.map_or(DEFAULT_DEADLINE_MS, |v| v as u32),
+        failure_mode,
+        allow_reject,
+    }
+}
+
+/// `CONFLICTING_PLUGINS` for one route: two Python entries bound to it that
+/// own the same header. `bound` lists the route's Python entries in
+/// `plugin_ids` order as `(index in spec.plugins, entry)`. The problem points
+/// at the owned header of the later entry; `reported` keeps a pointer that
+/// several routes reach from being reported twice.
+pub(crate) fn check_owned_conflicts(
+    bound: &[(usize, &PythonPlugin)],
+    reported: &mut HashSet<String>,
+    problems: &mut Vec<Problem>,
+) {
+    for (n, (index, plugin)) in bound.iter().enumerate() {
+        for (m, name) in plugin.owned_headers.iter().enumerate() {
+            let taken = bound[..n]
+                .iter()
+                .any(|(_, earlier)| earlier.owned_headers.contains(name));
+            let pointer = format!("/spec/plugins/{index}/owned_headers/{m}");
+            if taken && reported.insert(pointer.clone()) {
+                problems.push(Problem::new(
+                    codes::CONFLICTING_PLUGINS,
+                    pointer,
+                    "another plugin bound to the same route already owns this header",
+                ));
+            }
+        }
+    }
+}
````

- [ ] **Step 4: Run the tests and see them pass**

```bash
cargo test --locked -j 4 -p gateway-config
```

Expected: `45 passed` in `tests/compile.rs`, `49 passed` in `tests/parse.rs`, unit tests pass.

- [ ] **Step 5: Format, lint and run the workspace tests**

```bash
cargo fmt --all --check
cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
cargo test --locked -j 4 --workspace
```

Expected: clean and green.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-config
git commit -m "feat(config): compile Python plugins with defaults, references and owned-header conflicts"
```

---

## Task 4: The runtime refuses a bound Python plugin and warns about the rest

Deliverable: `serve`, reload and a managed snapshot refuse a route that binds a Python plugin with `CAPABILITY_UNAVAILABLE`; unused servers, capacity and payload risks are startup warnings. Reviewer gate: a Python binding can never be served without its plugin, and a Lua-only configuration has no new warning.

**Files:**
- Modify: `crates/gateway-runtime/src/capability.rs`, `crates/gateway-runtime/src/lib.rs`
- Test: `crates/gateway-runtime/tests/runtime.rs`, `crates/gateway-runtime/tests/reload.rs`, `apps/gatewayd/tests/serve_cli.rs`

**Interfaces:**
- Consumes: `CompiledConfig::{python_plugin, plugin_server, plugin_servers, python_plugins}`, `CompiledPythonPlugin::worst_case_request_bytes`, `Plugin::{as_python, id}`.
- Produces: `unavailable_capabilities(&CompiledConfig) -> Vec<Problem>` now returns one `CAPABILITY_UNAVAILABLE` problem per Python entry bound by a route (pointer `/spec/plugins/{i}`, message "Python plugins are not available in this build; unbind the plugin from its routes"); `startup_warnings` gains `NOT_ENFORCED` at `/spec/plugin_servers/{i}` ("plugin server is not used"), `PLUGIN_SERVER_CAPACITY` at `/spec/plugin_servers/{i}/max_in_flight` and `PLUGIN_PAYLOAD_RISK` at `/spec/plugins/{i}`; `gateway_runtime::{PLUGIN_SERVER_CAPACITY, PLUGIN_PAYLOAD_RISK}` string constants. C4b changes only the first function (it stops refusing once the client exists) and moves `gateway-python.json` into `every_example_is_servable`.

- [ ] **Step 1: Write the failing tests**

Runtime tests: the example is refused with the two pointers and a message that carries no document value; only bound entries are refused; a Lua plugin beside Python ones is still served; the three warnings and their thresholds. Reload test: reloading to the Python example is `invalid`, keeps generation 1 and returns the same problems. CLI test: `serve` exits 1 with `CAPABILITY_UNAVAILABLE` and never logs `starting`. `every_example_is_servable` deliberately stays without `gateway-python.json`.

````diff
diff --git a/apps/gatewayd/tests/serve_cli.rs b/apps/gatewayd/tests/serve_cli.rs
index e986bd1..63c5108 100644
--- a/apps/gatewayd/tests/serve_cli.rs
+++ b/apps/gatewayd/tests/serve_cli.rs
@@ -122,6 +122,28 @@ fn serve_checks_plugin_config_against_the_bundle_schema() {
     assert_eq!(error["pointer"], "/spec/plugins/0/config/value");
 }
 
+#[test]
+fn serve_refuses_a_python_plugin_before_binding_anything() {
+    let out = gatewayd_with_timeout(&[
+        "serve",
+        "--config",
+        &example("gateway-python.json"),
+        "--output",
+        "json",
+    ]);
+    assert_eq!(out.status.code(), Some(1));
+    let errors = stdout_json(&out)["errors"].clone();
+    assert_eq!(errors[0]["code"], "CAPABILITY_UNAVAILABLE");
+    assert_eq!(errors[0]["pointer"], "/spec/plugins/0");
+    assert_eq!(errors[1]["pointer"], "/spec/plugins/1");
+    // Nothing was started: the refusal comes before any listener or socket.
+    assert!(
+        !String::from_utf8_lossy(&out.stderr).contains("\"event\":\"starting\""),
+        "{}",
+        String::from_utf8_lossy(&out.stderr)
+    );
+}
+
 #[test]
 fn serve_reports_busy_listener_address() {
     let busy = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
diff --git a/crates/gateway-runtime/tests/reload.rs b/crates/gateway-runtime/tests/reload.rs
index 0c80b02..f44b398 100644
--- a/crates/gateway-runtime/tests/reload.rs
+++ b/crates/gateway-runtime/tests/reload.rs
@@ -133,6 +133,31 @@ fn invalid_and_restart_required_reloads_keep_the_active_generation() {
     assert_eq!(f.store.load().generation(), 1);
 }
 
+#[test]
+fn a_reload_that_binds_a_python_plugin_is_invalid_and_keeps_the_generation() {
+    let f = fixture();
+    let path = concat!(
+        env!("CARGO_MANIFEST_DIR"),
+        "/../../examples/standalone/gateway-python.json"
+    );
+    *f.next.lock().unwrap() = Ok(serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap());
+    let outcome = f.reloader.reload(Trigger::Admin, false);
+    assert_eq!(outcome.result(), "invalid");
+    let problems: Vec<(&str, &str)> = outcome
+        .problems()
+        .iter()
+        .map(|p| (p.code, p.pointer.as_str()))
+        .collect();
+    assert_eq!(
+        problems,
+        [
+            ("CAPABILITY_UNAVAILABLE", "/spec/plugins/0"),
+            ("CAPABILITY_UNAVAILABLE", "/spec/plugins/1"),
+        ]
+    );
+    assert_eq!(f.store.load().generation(), 1);
+}
+
 #[test]
 fn reloads_are_refused_before_ready_and_while_shutting_down() {
     let f = fixture();
diff --git a/crates/gateway-runtime/tests/runtime.rs b/crates/gateway-runtime/tests/runtime.rs
index ee36dbf..673d6fc 100644
--- a/crates/gateway-runtime/tests/runtime.rs
+++ b/crates/gateway-runtime/tests/runtime.rs
@@ -1,6 +1,7 @@
 use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
 use gateway_runtime::{
-    ENDPOINT_UNRESOLVED, METRICS_EXPOSED, NOT_ENFORCED, Snapshot, SnapshotStore, StaleGeneration,
+    CAPABILITY_UNAVAILABLE, ENDPOINT_UNRESOLVED, METRICS_EXPOSED, NOT_ENFORCED,
+    PLUGIN_PAYLOAD_RISK, PLUGIN_SERVER_CAPACITY, Snapshot, SnapshotStore, StaleGeneration,
     admin_warnings, startup_warnings, telemetry_warnings, unavailable_capabilities,
 };
 use serde_json::{Value, json};
@@ -201,3 +202,135 @@ fn store_only_moves_generations_forward() {
         }
     );
 }
+
+// --- C4a: Python plugins are refused until the runtime can call them ---------
+
+fn codes_and_pointers(problems: &[gateway_config::Problem]) -> Vec<(&str, &str)> {
+    problems
+        .iter()
+        .map(|p| (p.code, p.pointer.as_str()))
+        .collect()
+}
+
+#[test]
+fn a_bound_python_plugin_is_refused_never_served_unprotected() {
+    // `every_example_is_servable` does not list gateway-python.json: C4b moves it there.
+    let unavailable = unavailable_capabilities(&compile(&example("gateway-python.json")));
+    assert_eq!(
+        codes_and_pointers(&unavailable),
+        [
+            (CAPABILITY_UNAVAILABLE, "/spec/plugins/0"),
+            (CAPABILITY_UNAVAILABLE, "/spec/plugins/1"),
+        ]
+    );
+    // The message never carries a value of the document.
+    for problem in &unavailable {
+        assert_eq!(
+            problem.message,
+            "Python plugins are not available in this build; unbind the plugin from its routes"
+        );
+    }
+}
+
+#[test]
+fn only_the_python_entries_that_a_route_binds_are_refused() {
+    let mut doc = example("gateway-python.json");
+    doc["spec"]["routes"][0]["plugin_ids"] = json!(["tier-enrich"]);
+    let config = compile(&doc);
+    assert_eq!(
+        codes_and_pointers(&unavailable_capabilities(&config)),
+        [(CAPABILITY_UNAVAILABLE, "/spec/plugins/1")]
+    );
+    // The entry no route binds is not loaded, so it only warns.
+    assert!(pointers(&startup_warnings(&config)).contains(&"/spec/plugins/0"));
+
+    doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
+    let unbound = compile(&doc);
+    assert!(unavailable_capabilities(&unbound).is_empty());
+    let warned = startup_warnings(&unbound);
+    assert!(pointers(&warned).contains(&"/spec/plugins/0"));
+    assert!(pointers(&warned).contains(&"/spec/plugins/1"));
+}
+
+#[test]
+fn a_lua_plugin_beside_python_ones_is_still_served() {
+    let mut doc = example("gateway-python.json");
+    let lua = example("gateway-lua.json");
+    let mut lua_entry = lua["spec"]["plugins"][0].clone();
+    lua_entry["id"] = json!("lua-header");
+    doc["spec"]["plugins"]
+        .as_array_mut()
+        .unwrap()
+        .push(lua_entry);
+    doc["spec"]["plugin_root"] = lua["spec"]["plugin_root"].clone();
+    doc["spec"]["lua_executor"] = lua["spec"]["lua_executor"].clone();
+    doc["spec"]["routes"][0]["plugin_ids"] = json!(["lua-header", "tier-enrich"]);
+    let config = compile(&doc);
+    // Only the bound Python entry (index 1) is refused: the Lua entry (index 2)
+    // is still enforced and the unbound Python entry (index 0) only warns.
+    assert_eq!(
+        codes_and_pointers(&unavailable_capabilities(&config)),
+        [(CAPABILITY_UNAVAILABLE, "/spec/plugins/1")]
+    );
+}
+
+#[test]
+fn a_plugin_server_no_entry_names_is_reported_not_enforced() {
+    let mut doc = example("gateway-python.json");
+    doc["spec"]["plugin_servers"]
+        .as_array_mut()
+        .unwrap()
+        .push(json!({ "id": "spare", "socket_path": "/run/gateway-plugin/spare.sock" }));
+    let warnings = startup_warnings(&compile(&doc));
+    let spare: Vec<_> = warnings
+        .iter()
+        .filter(|w| w.pointer == "/spec/plugin_servers/1")
+        .collect();
+    assert_eq!(spare.len(), 1);
+    assert_eq!(spare[0].code, NOT_ENFORCED);
+    assert_eq!(spare[0].message, "plugin server is not used");
+    assert!(!pointers(&warnings).contains(&"/spec/plugin_servers/0"));
+}
+
+#[test]
+fn a_server_that_can_outgrow_the_global_in_flight_limit_is_warned() {
+    let mut doc = example("gateway-python.json");
+    // 64 + 128 = 192 fits under 1024; 192 over a limit of 191 does not.
+    doc["spec"]["limits"]["max_in_flight"] = json!(191);
+    let warnings = startup_warnings(&compile(&doc));
+    let capacity: Vec<_> = warnings
+        .iter()
+        .filter(|w| w.code == PLUGIN_SERVER_CAPACITY)
+        .collect();
+    assert_eq!(capacity.len(), 1);
+    assert_eq!(capacity[0].pointer, "/spec/plugin_servers/0/max_in_flight");
+    doc["spec"]["limits"]["max_in_flight"] = json!(192);
+    assert!(
+        startup_warnings(&compile(&doc))
+            .iter()
+            .all(|w| w.code != PLUGIN_SERVER_CAPACITY)
+    );
+}
+
+#[test]
+fn a_server_too_small_for_the_binding_worst_case_is_warned() {
+    let mut doc = example("gateway-python.json");
+    // tier-enrich reads one header: 4096 + config + (12 + 4096) bytes at worst.
+    doc["spec"]["plugin_servers"][0]["max_request_bytes"] = json!(8000);
+    let warnings = startup_warnings(&compile(&doc));
+    let risk: Vec<_> = warnings
+        .iter()
+        .filter(|w| w.code == PLUGIN_PAYLOAD_RISK)
+        .collect();
+    assert_eq!(codes_and_pointers_of(&risk), ["/spec/plugins/1"]);
+    doc["spec"]["plugin_servers"][0]["max_request_bytes"] = json!(8300);
+    assert!(
+        startup_warnings(&compile(&doc))
+            .iter()
+            .all(|w| w.code != PLUGIN_PAYLOAD_RISK)
+    );
+}
+
+fn codes_and_pointers_of<'a>(problems: &[&'a gateway_config::Problem]) -> Vec<&'a str> {
+    problems.iter().map(|p| p.pointer.as_str()).collect()
+}
````

- [ ] **Step 2: Run the tests and see them fail**

```bash
cargo test --locked -j 4 -p gateway-runtime --test runtime --test reload
```

Expected: compilation fails (`PLUGIN_PAYLOAD_RISK` and `PLUGIN_SERVER_CAPACITY` are not exported).

- [ ] **Step 3: Implement the refusal and the warnings**

````diff
diff --git a/crates/gateway-runtime/src/capability.rs b/crates/gateway-runtime/src/capability.rs
index 4112f30..cad764d 100644
--- a/crates/gateway-runtime/src/capability.rs
+++ b/crates/gateway-runtime/src/capability.rs
@@ -3,21 +3,46 @@
 //! A gateway must never look like it protects a route with a policy it does
 //! not run, so `serve` refuses configurations that bind unavailable
 //! capabilities, and warns about configured values it does not apply yet.
-//! Every capability a route can bind (JWT and rate-limit policies, Lua
-//! plugins) is enforced by this build, so nothing is refused today.
+//! JWT and rate-limit policies and Lua plugins are enforced by this build.
+//! Python plugins (C4) compile and check, but nothing calls a plugin server
+//! yet, so a route that binds one is refused instead of served unprotected.
 
 use gateway_config::{CompiledConfig, ListenerProtocol, Problem};
 
 pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
 pub const NOT_ENFORCED: &str = "NOT_ENFORCED";
+/// A plugin server may accept more concurrent calls than the whole gateway.
+pub const PLUGIN_SERVER_CAPACITY: &str = "PLUGIN_SERVER_CAPACITY";
+/// A bound Python plugin can build a request larger than its server accepts.
+pub const PLUGIN_PAYLOAD_RISK: &str = "PLUGIN_PAYLOAD_RISK";
 
 /// Problems that make the configuration unservable by this build.
 ///
-/// Empty since V5: JWT and rate-limit policies (V4) and Lua plugins (V5)
-/// are all enforced. Kept so `serve` and `check` stay ready for the next
-/// capability that compiles before it can be enforced.
-pub fn unavailable_capabilities(_config: &CompiledConfig) -> Vec<Problem> {
-    Vec::new()
+/// A Python plugin bound by a route is refused: until the runtime calls
+/// plugin servers (C4b) serving the route would skip a plugin the document
+/// promises. An entry no route binds is never loaded and only warns. The
+/// message names no value of the document.
+pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
+    let spec = &config.native.spec;
+    spec.plugins
+        .iter()
+        .enumerate()
+        .filter(|(_, plugin)| plugin.as_python().is_some() && is_bound(config, plugin.id()))
+        .map(|(i, _)| {
+            Problem::new(
+                CAPABILITY_UNAVAILABLE,
+                format!("/spec/plugins/{i}"),
+                "Python plugins are not available in this build; unbind the plugin from its routes",
+            )
+        })
+        .collect()
+}
+
+fn is_bound(config: &CompiledConfig, plugin_id: &str) -> bool {
+    config
+        .routes
+        .iter()
+        .any(|r| r.plugin_ids.iter().any(|id| id == plugin_id))
 }
 
 /// Configured values that are accepted but not applied yet.
@@ -89,11 +114,7 @@ fn other_warnings(config: &CompiledConfig) -> Vec<Problem> {
         }
     }
     for (i, plugin) in spec.plugins.iter().enumerate() {
-        if !config
-            .routes
-            .iter()
-            .any(|r| r.plugin_ids.iter().any(|id| id == plugin.id()))
-        {
+        if !is_bound(config, plugin.id()) {
             warnings.push(Problem::new(
                 NOT_ENFORCED,
                 format!("/spec/plugins/{i}"),
@@ -101,6 +122,49 @@ fn other_warnings(config: &CompiledConfig) -> Vec<Problem> {
             ));
         }
     }
+    warnings.extend(plugin_server_warnings(config));
+    warnings
+}
+
+/// Python plugin servers: unused ones, ones that can outgrow the gateway,
+/// and bindings whose worst-case request exceeds what the server accepts.
+fn plugin_server_warnings(config: &CompiledConfig) -> Vec<Problem> {
+    let spec = &config.native.spec;
+    let mut warnings = Vec::new();
+    for (i, server) in config.plugin_servers.iter().enumerate() {
+        if !config.python_plugins.iter().any(|p| p.server == server.id) {
+            warnings.push(Problem::new(
+                NOT_ENFORCED,
+                format!("/spec/plugin_servers/{i}"),
+                "plugin server is not used",
+            ));
+        }
+        let worst_case = u64::from(server.max_in_flight) + u64::from(server.queue_capacity);
+        if worst_case > spec.limits.max_in_flight {
+            warnings.push(Problem::new(
+                PLUGIN_SERVER_CAPACITY,
+                format!("/spec/plugin_servers/{i}/max_in_flight"),
+                "max_in_flight plus queue_capacity exceeds limits.max_in_flight; the gateway limit applies first",
+            ));
+        }
+    }
+    for (i, plugin) in spec.plugins.iter().enumerate() {
+        let Some(compiled) = config.python_plugin(plugin.id()) else {
+            continue;
+        };
+        let Some(server) = config.plugin_server(&compiled.server) else {
+            continue;
+        };
+        if is_bound(config, plugin.id())
+            && compiled.worst_case_request_bytes() > server.max_request_bytes as usize
+        {
+            warnings.push(Problem::new(
+                PLUGIN_PAYLOAD_RISK,
+                format!("/spec/plugins/{i}"),
+                "the worst-case request can exceed the server's max_request_bytes; such a request fails the plugin call",
+            ));
+        }
+    }
     warnings
 }
 
diff --git a/crates/gateway-runtime/src/lib.rs b/crates/gateway-runtime/src/lib.rs
index d2bd0ef..e213b43 100644
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -26,8 +26,9 @@ mod weighted;
 
 pub use access_log::{ACCESS_LOG_THREAD, AccessLog};
 pub use capability::{
-    CAPABILITY_UNAVAILABLE, METRICS_EXPOSED, NOT_ENFORCED, admin_warnings, startup_warnings,
-    telemetry_warnings, unavailable_capabilities,
+    CAPABILITY_UNAVAILABLE, METRICS_EXPOSED, NOT_ENFORCED, PLUGIN_PAYLOAD_RISK,
+    PLUGIN_SERVER_CAPACITY, admin_warnings, startup_warnings, telemetry_warnings,
+    unavailable_capabilities,
 };
 pub use deadline::{DEADLINE_EXCEEDED, Deadline};
 pub use events::{
````

- [ ] **Step 4: Run the tests and see them pass**

```bash
cargo test --locked -j 4 -p gateway-runtime --test runtime --test reload
cargo test --locked -j 4 -p gatewayd --test serve_cli serve_refuses_a_python
```

Expected: `20 passed` in each runtime test binary; `1 passed` for the CLI test.

- [ ] **Step 5: Format, lint and run the workspace tests**

```bash
cargo fmt --all --check
cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
cargo test --locked -j 4 --workspace
```

Expected: clean and green.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-runtime apps/gatewayd/tests
git commit -m "feat(runtime): refuse a bound Python plugin until C4b and warn about unused servers, capacity and payload risk"
```

---

## Task 5: `gatewayd check` and `explain` show servers and Python plugins

Deliverable: `check` prints the two new counts, `explain` lists each plugin of the matched route with defaults resolved; neither opens a socket or calls a plugin. Reviewer gate: JSON fields are only added (`plugins` count and `plugin_ids` unchanged), and the static scope sentence is kept.

**Files:**
- Modify: `apps/gatewayd/src/check.rs`, `apps/gatewayd/src/explain.rs`
- Test: `apps/gatewayd/tests/config_cli.rs`

**Interfaces:**
- Consumes: `CompiledConfig::{plugin_servers, python_plugins, python_plugin}`, `Plugin::{id, as_lua}`, `LuaPlugin.bundle`, `FailureMode`.
- Produces: `check` JSON `counts` gains `plugin_servers` and `python_plugins`; `check` text appends ` (N Python)` after the plugin count and `, M plugin server(s)` when non-zero; `explain` JSON gains `plugins: [...]` beside `plugin_ids` with `{id, kind: "python", server, plugin, failure_mode, deadline_ms, allow_reject}` or `{id, kind: "lua", bundle}`; `explain` text prints one line per Python plugin, before the unchanged "static routing only" line.

- [ ] **Step 1: Write the failing tests**

The two existing exact-JSON tests (`check_accepts_example_as_json`, `explain_selects_echo_route_for_api_orders`) gain the new fields (decision 13). New tests: counts and text for the Python example; `check` never opens the socket (the example's socket does not exist and the exit code is 0); `CONFLICTING_PLUGINS` is reported with its pointer; `explain` shows defaults resolved for both entries and a Lua entry by bundle; the text lines.

````diff
diff --git a/apps/gatewayd/tests/config_cli.rs b/apps/gatewayd/tests/config_cli.rs
index 06a228e..a230840 100644
--- a/apps/gatewayd/tests/config_cli.rs
+++ b/apps/gatewayd/tests/config_cli.rs
@@ -51,7 +51,10 @@ fn check_accepts_example_as_json() {
             "valid": true,
             "validation_scope": "static",
             "name": "standalone-demo",
-            "counts": { "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 0 }
+            "counts": {
+                "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 0,
+                "plugin_servers": 0, "python_plugins": 0
+            }
         })
     );
 }
@@ -155,7 +158,8 @@ fn explain_selects_echo_route_for_api_orders() {
             "route_id": "echo-route",
             "action": { "type": "forward", "backend_refs": [ { "backend_id": "echo", "weight": 1 } ] },
             "policy_ids": ["ip-limit"],
-            "plugin_ids": []
+            "plugin_ids": [],
+            "plugins": []
         })
     );
 }
@@ -348,3 +352,146 @@ fn explain_on_invalid_config_exits_one() {
     ]);
     assert_eq!(out.status.code(), Some(1));
 }
+
+// --- C4a: Python plugins in check and explain -------------------------------
+
+#[test]
+fn check_counts_servers_and_python_plugins() {
+    let out = gatewayd(&[
+        "check",
+        "--config",
+        &example("gateway-python.json"),
+        "--output",
+        "json",
+    ]);
+    assert_eq!(out.status.code(), Some(0));
+    assert_eq!(
+        stdout_json(&out),
+        json!({
+            "valid": true,
+            "validation_scope": "static",
+            "name": "standalone-python-plugins",
+            "counts": {
+                "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 2,
+                "plugin_servers": 1, "python_plugins": 2
+            }
+        })
+    );
+}
+
+#[test]
+fn check_text_names_servers_and_python_plugins() {
+    let out = gatewayd(&["check", "--config", &example("gateway-python.json")]);
+    assert_eq!(out.status.code(), Some(0));
+    let stdout = String::from_utf8(out.stdout).unwrap();
+    assert_eq!(
+        stdout,
+        "configuration `standalone-python-plugins` is valid (static check): 1 listener(s), 1 route(s), 1 backend(s), 1 policy(ies), 2 plugin(s) (2 Python), 1 plugin server(s)\n"
+    );
+}
+
+#[test]
+fn check_never_opens_the_plugin_socket() {
+    // The socket path in the example does not exist; a static check must not care.
+    assert!(!Path::new("/run/gateway-plugin/enrich.sock").exists());
+    let out = gatewayd(&["check", "--config", &example("gateway-python.json")]);
+    assert_eq!(out.status.code(), Some(0));
+}
+
+#[test]
+fn check_reports_a_conflicting_owned_header_with_its_pointer() {
+    let mut doc: Value =
+        serde_json::from_slice(&std::fs::read(example("gateway-python.json")).unwrap()).unwrap();
+    doc["spec"]["plugins"][1]["owned_headers"] = json!(["x-gateway"]);
+    let path = temp_file("conflicting-plugins.json", doc.to_string().as_bytes());
+    let out = gatewayd(&[
+        "check",
+        "--config",
+        path.to_str().unwrap(),
+        "--output",
+        "json",
+    ]);
+    assert_eq!(out.status.code(), Some(1));
+    let errors = &stdout_json(&out)["errors"];
+    assert_eq!(errors[0]["code"], "CONFLICTING_PLUGINS");
+    assert_eq!(errors[0]["pointer"], "/spec/plugins/1/owned_headers/0");
+}
+
+fn explain_python(extra: &[&str]) -> Output {
+    let config = example("gateway-python.json");
+    let mut args = vec![
+        "explain",
+        "--config",
+        config.as_str(),
+        "--host",
+        "api.localhost",
+        "--method",
+        "GET",
+        "--path",
+        "/api/orders",
+    ];
+    args.extend_from_slice(extra);
+    gatewayd(&args)
+}
+
+#[test]
+fn explain_lists_each_plugin_with_defaults_resolved() {
+    let out = explain_python(&["--output", "json"]);
+    assert_eq!(out.status.code(), Some(0));
+    let body = stdout_json(&out);
+    assert_eq!(
+        body["plugin_ids"],
+        json!(["add-gateway-header", "tier-enrich"])
+    );
+    assert_eq!(
+        body["plugins"],
+        json!([
+            {
+                "id": "add-gateway-header", "kind": "python", "server": "enrich",
+                "plugin": "add-header", "failure_mode": "closed", "deadline_ms": 20,
+                "allow_reject": false
+            },
+            {
+                "id": "tier-enrich", "kind": "python", "server": "enrich",
+                "plugin": "tier", "failure_mode": "open", "deadline_ms": 20,
+                "allow_reject": false
+            }
+        ])
+    );
+}
+
+#[test]
+fn explain_lists_a_lua_plugin_by_bundle() {
+    let out = gatewayd(&[
+        "explain",
+        "--config",
+        &example("gateway-lua.json"),
+        "--host",
+        "api.localhost",
+        "--method",
+        "GET",
+        "--path",
+        "/api/orders",
+        "--output",
+        "json",
+    ]);
+    assert_eq!(out.status.code(), Some(0));
+    let plugins = stdout_json(&out)["plugins"].clone();
+    assert_eq!(plugins[0]["kind"], "lua");
+    assert!(plugins[0]["bundle"].is_string(), "{plugins}");
+    assert!(plugins[0].get("server").is_none());
+}
+
+#[test]
+fn explain_text_adds_one_line_per_python_plugin() {
+    let out = explain_python(&[]);
+    assert_eq!(out.status.code(), Some(0));
+    let stdout = String::from_utf8(out.stdout).unwrap();
+    assert_eq!(
+        stdout,
+        "route `echo-route` on listener `http` -> forward to echo (weight 1)\n\
+         plugin `add-gateway-header`: Python `add-header` on server `enrich` (fail closed, deadline 20 ms)\n\
+         plugin `tier-enrich`: Python `tier` on server `enrich` (fail open, deadline 20 ms)\n\
+         static routing only: policies and plugins were not evaluated\n"
+    );
+}
````

- [ ] **Step 2: Run the tests and see them fail**

```bash
cargo test --locked -j 4 -p gatewayd --test config_cli
```

Expected: 7 tests fail (`check_accepts_example_as_json`, `check_counts_servers_and_python_plugins`, `check_text_names_servers_and_python_plugins`, `explain_selects_echo_route_for_api_orders`, `explain_lists_each_plugin_with_defaults_resolved`, `explain_lists_a_lua_plugin_by_bundle`, `explain_text_adds_one_line_per_python_plugin`), 14 pass.

- [ ] **Step 3: Implement**

````diff
diff --git a/apps/gatewayd/src/check.rs b/apps/gatewayd/src/check.rs
index c0c520f..738ecae 100644
--- a/apps/gatewayd/src/check.rs
+++ b/apps/gatewayd/src/check.rs
@@ -25,17 +25,31 @@ pub fn run(args: &CheckArgs, path: &Path) -> u8 {
                 "backends": spec.backends.len(),
                 "policies": spec.policies.len(),
                 "plugins": spec.plugins.len(),
+                "plugin_servers": config.plugin_servers.len(),
+                "python_plugins": config.python_plugins.len(),
             }
         })),
-        Output::Text => println!(
-            "configuration `{}` is valid (static check): {} listener(s), {} route(s), {} backend(s), {} policy(ies), {} plugin(s)",
-            config.name,
-            spec.listeners.len(),
-            spec.routes.len(),
-            spec.backends.len(),
-            spec.policies.len(),
-            spec.plugins.len(),
-        ),
+        Output::Text => {
+            let mut line = format!(
+                "configuration `{}` is valid (static check): {} listener(s), {} route(s), {} backend(s), {} policy(ies), {} plugin(s)",
+                config.name,
+                spec.listeners.len(),
+                spec.routes.len(),
+                spec.backends.len(),
+                spec.policies.len(),
+                spec.plugins.len(),
+            );
+            if !config.python_plugins.is_empty() {
+                line.push_str(&format!(" ({} Python)", config.python_plugins.len()));
+            }
+            if !config.plugin_servers.is_empty() {
+                line.push_str(&format!(
+                    ", {} plugin server(s)",
+                    config.plugin_servers.len()
+                ));
+            }
+            println!("{line}");
+        }
     }
     exit::OK
 }
diff --git a/apps/gatewayd/src/explain.rs b/apps/gatewayd/src/explain.rs
index f1a5196..d6b3b17 100644
--- a/apps/gatewayd/src/explain.rs
+++ b/apps/gatewayd/src/explain.rs
@@ -1,4 +1,7 @@
-use gateway_config::{PreflightDecision, Problem, RequestMeta, select_preflight, select_route};
+use gateway_config::{
+    CompiledConfig, CompiledRoute, FailureMode, PreflightDecision, Problem, RequestMeta,
+    select_preflight, select_route,
+};
 use serde_json::{Value, json};
 
 use crate::cli::{ExplainArgs, Output};
@@ -62,6 +65,7 @@ pub fn run(args: &ExplainArgs) -> u8 {
                 },
                 "policy_ids": route.policy_ids,
                 "plugin_ids": route.plugin_ids,
+                "plugins": plugins_json(&config, route),
                 });
                 if let Some(cors_preflight) = cors_preflight {
                     body["cors_preflight"] = cors_preflight;
@@ -102,6 +106,11 @@ pub fn run(args: &ExplainArgs) -> u8 {
                         ),
                     }
                 }
+                for plugin in &route.plugin_ids {
+                    if let Some(line) = plugin_line(&config, plugin) {
+                        println!("{line}");
+                    }
+                }
                 println!("static routing only: policies and plugins were not evaluated");
             }
             None => println!(
@@ -113,6 +122,55 @@ pub fn run(args: &ExplainArgs) -> u8 {
     exit::OK
 }
 
+/// One entry per plugin the route binds, in `plugin_ids` order. Python
+/// entries show their defaults resolved; nothing here calls a plugin.
+fn plugins_json(config: &CompiledConfig, route: &CompiledRoute) -> Vec<Value> {
+    route
+        .plugin_ids
+        .iter()
+        .filter_map(|id| {
+            if let Some(plugin) = config.python_plugin(id) {
+                return Some(json!({
+                    "id": plugin.id,
+                    "kind": "python",
+                    "server": plugin.server,
+                    "plugin": plugin.plugin,
+                    "failure_mode": failure_mode_name(plugin.failure_mode),
+                    "deadline_ms": plugin.deadline_ms,
+                    "allow_reject": plugin.allow_reject,
+                }));
+            }
+            let lua = config
+                .native
+                .spec
+                .plugins
+                .iter()
+                .find(|p| p.id() == id)?
+                .as_lua()?;
+            Some(json!({ "id": lua.id, "kind": "lua", "bundle": lua.bundle }))
+        })
+        .collect()
+}
+
+fn plugin_line(config: &CompiledConfig, id: &str) -> Option<String> {
+    let plugin = config.python_plugin(id)?;
+    Some(format!(
+        "plugin `{}`: Python `{}` on server `{}` (fail {}, deadline {} ms)",
+        plugin.id,
+        plugin.plugin,
+        plugin.server,
+        failure_mode_name(plugin.failure_mode),
+        plugin.deadline_ms
+    ))
+}
+
+fn failure_mode_name(mode: FailureMode) -> &'static str {
+    match mode {
+        FailureMode::Closed => "closed",
+        FailureMode::Open => "open",
+    }
+}
+
 fn build_request(args: &ExplainArgs) -> Result<RequestMeta, Problem> {
     let mut request = RequestMeta::new(&args.host, &args.method, &args.path)
         .map_err(|e| Problem::new(INVALID_REQUEST, "", e.to_string()))?;
````

- [ ] **Step 4: Run the tests and see them pass**

```bash
cargo test --locked -j 4 -p gatewayd --test config_cli
```

Expected: `21 passed`.

- [ ] **Step 5: Format, lint and run the workspace tests**

```bash
cargo fmt --all --check
cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
cargo test --locked -j 4 --workspace
```

Expected: clean and green.

- [ ] **Step 6: Commit**

```bash
git add apps/gatewayd
git commit -m "feat(cli): show plugin servers and Python plugins in check and explain"
```

---

## Task 6: The control plane requires `python_plugins` for Python documents

Deliverable: `required_capabilities` derives `lua_plugins` only from Lua entries and `python_plugins` from Python entries or `plugin_servers`; a node without the name is shown incompatible and is sent nothing; a real node (which does not list the name until C4b) is incompatible with a Python document. Reviewer gate: Lua-only documents require exactly what they did, and the function never raises on odd shapes.

**Files:**
- Modify: `python/control-plane/src/gateway_control/distributor/capabilities.py`
- Test: `python/control-plane/tests/test_outbox_consumer.py`, `python/control-plane/tests/test_distributor.py`, `tests/integration/test_distribution.py`

**Interfaces:**
- Consumes: `capabilities.NAMES`, `required_capabilities(document)`; the fake node's `GATEWAYD_CAPABILITIES` (unchanged: it mirrors what gatewayd lists, and gatewayd does not list `python_plugins` yet).
- Produces: `NAMES` ends with `"python_plugins"` (after `"cors"`); `required_capabilities` appends `python_plugins` last. An entry counts as Python only with `kind == "python"`; every other object counts as Lua (as before the field existed); non-object entries and non-list values are ignored.

- [ ] **Step 1: Write the failing tests**

Unit tests: the all-features document now contains a Python entry and a server and must equal `NAMES`; Lua entries with and without `kind` need only `lua_plugins`; a Python entry and a server need only `python_plugins`; a mixed document needs both in order; a server alone needs `python_plugins`; odd shapes (`plugin_servers: "s"`, `plugins: ["x", 3, None]`) require nothing. Distributor tests (real PostgreSQL): a node without the name is marked incompatible with `["python_plugins"]` and gets nothing; a node that lists it gets the document. Integration: `test_mixed_capabilities` subtracts `python_plugins` from the set a real node must list (decision 11).

````diff
diff --git a/python/control-plane/tests/test_distributor.py b/python/control-plane/tests/test_distributor.py
index 67f2fb0..03977cc 100644
--- a/python/control-plane/tests/test_distributor.py
+++ b/python/control-plane/tests/test_distributor.py
@@ -334,6 +334,38 @@ def test_a_node_without_an_edge_capability_still_gets_a_document_that_does_not_u
     ]
 
 
+def test_a_node_without_python_plugins_is_incompatible_with_a_python_document(
+    start_distributor: Start, connect_node: Connect, database: str, payments: str
+) -> None:
+    """C4a: gatewayd lists `python_plugins` from C4b on, so until then (and on any older node) a
+    document with a Python entry or a plugin server is shown incompatible, never NACKed at parse time."""
+    running = start_distributor()
+    node = connect_node(running)
+    assert "python_plugins" not in fake_gatewayd_capabilities()
+    spec = {
+        "plugins": [{"id": "p", "kind": "python", "server": "s", "plugin": "x", "config": {}, "owned_headers": ["x-a"]}],
+        "plugin_servers": [{"id": "s", "socket_path": "/run/gateway-plugin/s.sock"}],
+    }
+    publish_document(database, payments, {**DOCUMENT, "spec": spec})
+    node.no_snapshot(2.0)
+    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
+        ("incompatible", ["python_plugins"])
+    ]
+
+
+def test_a_node_with_python_plugins_gets_a_python_document_that_needs_no_lua(
+    start_distributor: Start, connect_node: Connect, database: str, payments: str
+) -> None:
+    running = start_distributor()
+    node = connect_node(running, capabilities=(*fake_gatewayd_capabilities(), "python_plugins"))
+    spec = {"plugins": [{"id": "p", "kind": "python"}], "plugin_servers": [{"id": "s"}]}
+    publish_document(database, payments, {**DOCUMENT, "spec": spec})
+    assert list(node.snapshot().required_capabilities) == ["routing", "managed", "python_plugins"]
+    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
+        ("compatible", [])
+    ]
+
+
 def test_a_mixed_fleet_sends_a_cors_document_only_to_the_nodes_that_know_cors(
     start_distributor: Start, connect_node: Connect, database: str, payments: str
 ) -> None:
diff --git a/python/control-plane/tests/test_outbox_consumer.py b/python/control-plane/tests/test_outbox_consumer.py
index 494d938..4233a17 100644
--- a/python/control-plane/tests/test_outbox_consumer.py
+++ b/python/control-plane/tests/test_outbox_consumer.py
@@ -53,7 +53,8 @@ def test_required_capabilities_follow_the_document() -> None:
             "listeners": [{"protocol": "HTTPS", "client_ip": {"trusted_proxies": ["10.0.0.0/8"]}}],
             "backends": [{"tls": {"enabled": True}}, {"health": {"passive": {"consecutive_failures": 5}}}],
             "policies": [{"kind": "jwt"}, {"kind": "local_rate_limit"}, {"kind": "ip_access"}, {"kind": "cors"}],
-            "plugins": [{"id": "p"}],
+            "plugins": [{"id": "p"}, {"id": "q", "kind": "python"}],
+            "plugin_servers": [{"id": "s"}],
         }
     }
     assert capabilities.required_capabilities(full) == list(capabilities.NAMES)
@@ -81,6 +82,23 @@ def test_edge_fields_require_their_capabilities() -> None:
         assert capabilities.required_capabilities({"spec": {"listeners": listeners}}) == ["routing", "managed"], listeners
 
 
+def test_plugin_kinds_require_their_own_capability() -> None:
+    """C4a: a Python entry or a plugin server needs `python_plugins` and not `lua_plugins`; a node
+    without the name is shown incompatible, never sent a document it would NACK at parse time."""
+    lua = {"spec": {"plugins": [{"id": "a"}]}}
+    assert capabilities.required_capabilities(lua) == ["routing", "managed", "lua_plugins"]
+    explicit_lua = {"spec": {"plugins": [{"id": "a", "kind": "lua"}]}}
+    assert capabilities.required_capabilities(explicit_lua) == ["routing", "managed", "lua_plugins"]
+    python = {"spec": {"plugins": [{"id": "a", "kind": "python"}], "plugin_servers": [{"id": "s"}]}}
+    assert capabilities.required_capabilities(python) == ["routing", "managed", "python_plugins"]
+    both = {"spec": {"plugins": [{"id": "a"}, {"id": "b", "kind": "python"}]}}
+    assert capabilities.required_capabilities(both) == ["routing", "managed", "lua_plugins", "python_plugins"]
+    # A server definition alone is already a field an older node would reject.
+    servers_only = {"spec": {"plugin_servers": [{"id": "s"}]}}
+    assert capabilities.required_capabilities(servers_only) == ["routing", "managed", "python_plugins"]
+    assert capabilities.NAMES[-1] == "python_plugins"
+
+
 # --- the consumer --------------------------------------------------------------------------------
 
 
@@ -278,7 +296,9 @@ def test_required_capabilities_never_fail_on_odd_shapes() -> None:
         {"spec": {"listeners": 5, "backends": "x", "policies": {"kind": "jwt"}, "plugins": "p"}},
         {"spec": {"listeners": ["HTTPS"], "backends": [{"tls": {"enabled": "true"}}, {"tls": True}], "policies": [3, {"kind": ["jwt"]}]}},
         {"spec": {"backends": [{"health": []}, {"health": True}]}},
-        {"spec": {"plugins": []}},
+        {"spec": {"plugins": [], "plugin_servers": []}},
+        {"spec": {"plugin_servers": "s"}},
+        {"spec": {"plugins": ["x", 3, None]}},
         {"spec": {"listeners": [{"client_ip": []}, {"client_ip": 1}], "policies": [{"kind": "Cors"}, {"kind": None}]}},
     ):
         assert capabilities.required_capabilities(document) == ["routing", "managed"], document
diff --git a/tests/integration/test_distribution.py b/tests/integration/test_distribution.py
index d9a1136..2e5c027 100644
--- a/tests/integration/test_distribution.py
+++ b/tests/integration/test_distribution.py
@@ -228,7 +228,8 @@ def test_mixed_capabilities(
     node = start_node()
     lacking = fake_nodes("edge-2", capabilities=("routing", "managed", "reload"))
     wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
-    assert set(NAMES) <= set(node.status()["capabilities"])
+    # gatewayd lists `python_plugins` from C4b on (the runtime client); C4b deletes this subtraction.
+    assert set(NAMES) - {"python_plugins"} <= set(node.status()["capabilities"])
     port = free_port()
     lua = json.loads((REPO / "examples" / "standalone" / "gateway-lua.json").read_text())
     config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
````

- [ ] **Step 2: Run the tests and see them fail**

```bash
(cd python/control-plane && "$PY" -m pytest -q tests/test_outbox_consumer.py -k "required_capabilities or plugin_kinds")
```

Expected: `test_plugin_kinds_require_their_own_capability` and `test_required_capabilities_never_fail_on_odd_shapes` fail (a Python entry still requires `lua_plugins`; the odd list still requires it).

- [ ] **Step 3: Implement**

````diff
diff --git a/python/control-plane/src/gateway_control/distributor/capabilities.py b/python/control-plane/src/gateway_control/distributor/capabilities.py
index 5dbb15e..c401b5a 100644
--- a/python/control-plane/src/gateway_control/distributor/capabilities.py
+++ b/python/control-plane/src/gateway_control/distributor/capabilities.py
@@ -8,7 +8,7 @@ from typing import Any
 
 ALWAYS = ("routing", "managed")
 # Every name this module can require; each must be one gatewayd lists (checked end to end).
-NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health", "client_ip", "ip_access", "cors")
+NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health", "client_ip", "ip_access", "cors", "python_plugins")
 
 
 def _objects(value: Any) -> list[dict[str, Any]]:
@@ -30,7 +30,9 @@ def required_capabilities(document: Any) -> list[str]:
         required.append("jwt")
     if "local_rate_limit" in kinds:
         required.append("local_rate_limit")
-    if isinstance(spec.get("plugins"), list) and spec["plugins"]:
+    # C4a: an entry is Python only with `kind: "python"`; any other object is Lua, as before the field existed.
+    plugins = _objects(spec.get("plugins"))
+    if any(plugin.get("kind") != "python" for plugin in plugins):
         required.append("lua_plugins")
     # A node without E3 does not know the field: shown as incompatible rather than NACKed.
     if any(isinstance(b.get("health"), dict) for b in _objects(spec.get("backends"))):
@@ -42,4 +44,8 @@ def required_capabilities(document: Any) -> list[str]:
         required.append("ip_access")
     if "cors" in kinds:
         required.append("cors")
+    # C4a: Python entries and `plugin_servers` are fields an older node rejects at parse time. The name
+    # is listed by gatewayd from C4b on; until then every node is shown incompatible with such a document.
+    if any(plugin.get("kind") == "python" for plugin in plugins) or _objects(spec.get("plugin_servers")):
+        required.append("python_plugins")
     return required
````

- [ ] **Step 4: Run the tests and see them pass**

```bash
cargo build --locked -j 4 -p gatewayd
export ZAAF_GATEWAYD="$PWD/target/debug/gatewayd"
(cd python/control-plane && "$PY" -m pytest -q)
```

Expected: the whole control-plane suite passes (706 tests at the time of writing), including the two new distributor tests.

- [ ] **Step 5: Run the end-to-end check against a real node**

```bash
"$PY" -m pip install -r tests/integration/requirements.txt
GATEWAYD_BIN="$PWD/target/debug/gatewayd" "$PY" -m pytest -q tests/integration/test_distribution.py -k mixed_capabilities
```

Expected: `1 passed` (a real `gatewayd` lists every control-plane name except `python_plugins`).

- [ ] **Step 6: Commit**

```bash
git add python/control-plane tests/integration/test_distribution.py
git commit -m "feat(control-plane): require python_plugins for Python documents and lua_plugins only for Lua entries"
```

---

## Task 7: Web console types, schema check and plugin list

Deliverable: `native-config.ts` is regenerated using `LuaPlugin`, `PythonPlugin`, `PluginServer` and `PluginCircuit`; the schema check reports only the branch of an entry's `kind`; the plugin list shows Python plugins. Reviewer gate: `pnpm check:types` is clean (no hand edit of the generated file) and `pnpm typecheck`, `pnpm lint` and `pnpm test` pass.

**Files:**
- Modify: `apps/web-console/scripts/gen-types.mjs`, `apps/web-console/src/schema/schemaCheck.ts`, `apps/web-console/src/pages/gateways/ApiGatewayDetailPage.tsx`
- Modify (generated): `apps/web-console/src/contract/native-config.ts`
- Test: `apps/web-console/src/schema/schemaCheck.test.ts`, `apps/web-console/src/pages/gateways/ApiGatewayDetailPage.test.tsx`

**Interfaces:**
- Consumes: the schema of Task 2 (`$defs.plugin.oneOf[0|1]`, `$defs.pluginServer.properties.circuit`).
- Produces: types `Plugin = LuaPlugin | PythonPlugin`, `PythonPlugin`, `PluginServer`, `PluginCircuit`; `schemaCheck.ts` exports `PLUGIN_KINDS = ['lua', 'python']`; the plugin list renders `python: <server>/<plugin>` and filters on it. Ajv compiles the plugin `oneOf` under `strict: true` (spec §21 item).

- [ ] **Step 1: Write the failing tests**

The schema tests cover: Lua entries with and without `kind` and a Python entry with its server are valid; branch order Lua then Python; only the entry's own branch is reported (unknown field, missing `owned_headers`, missing `bundle`); header-name messages for `input_headers` and `owned_headers`; a relative socket path and an empty owned list. The page test lists a Python plugin by `python: enrich/tier` and filters on it.

````diff
diff --git a/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.test.tsx b/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.test.tsx
index 81320f7..705d37f 100644
--- a/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.test.tsx
+++ b/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.test.tsx
@@ -89,6 +89,23 @@ describe('API Gateway detail', () => {
     expect(screen.getByText('No plugin matches the filter.')).toBeInTheDocument();
   });
 
+  it('lists a Python plugin by its server and plugin name and filters on them', async () => {
+    const draft = loadExampleConfig();
+    draft.spec.plugin_servers = [{ id: 'enrich', socket_path: '/run/gateway-plugin/enrich.sock' }];
+    draft.spec.plugins = [
+      { id: 'audit-log', bundle: 'audit.lua', config: {} },
+      { id: 'tier-enrich', kind: 'python', server: 'enrich', plugin: 'tier', config: {}, owned_headers: ['x-tier'] },
+    ];
+    const { user } = renderDetail(draft);
+    await user.click(await screen.findByRole('tab', { name: 'Plugins' }));
+    const table = screen.getByRole('table', { name: 'Plugins' });
+    const row = within(table).getByRole('row', { name: /tier-enrich/ });
+    expect(within(row).getByText('python: enrich/tier')).toBeInTheDocument();
+    await user.type(screen.getByRole('searchbox', { name: 'Filter by plugin ID or bundle' }), 'enrich/tier');
+    expect(within(screen.getByRole('table', { name: 'Plugins' })).getAllByRole('row')).toHaveLength(2);
+    expect(screen.queryByText('audit-log')).toBeNull();
+  });
+
   it('says there are no plugins when the draft has none', async () => {
     const { user } = renderApp('/gateways/api-gateway/standalone-demo');
     await user.click(await screen.findByRole('tab', { name: 'Plugins' }));
diff --git a/apps/web-console/src/schema/schemaCheck.test.ts b/apps/web-console/src/schema/schemaCheck.test.ts
index b372bda..569f255 100644
--- a/apps/web-console/src/schema/schemaCheck.test.ts
+++ b/apps/web-console/src/schema/schemaCheck.test.ts
@@ -197,3 +197,59 @@ describe('unchangedIssues', () => {
     expect(unchangedIssues([path], checked, checked)).toEqual([path]);
   });
 });
+
+describe('checkSchema: C4a Python plugins', () => {
+  function withPlugins(plugins: unknown[], servers?: unknown[]) {
+    const config = loadExampleConfig() as unknown as { spec: Record<string, unknown> };
+    config.spec.plugins = plugins;
+    if (servers) config.spec.plugin_servers = servers;
+    return config;
+  }
+  const python = { id: 'p', kind: 'python', server: 's', plugin: 'x', config: {}, owned_headers: ['x-a'] };
+  const server = { id: 's', socket_path: '/run/gateway-plugin/s.sock' };
+
+  it('accepts a Lua entry with or without kind and a Python entry with its server', () => {
+    const lua = { id: 'l', bundle: 'add-header', config: {} };
+    expect(checkSchema(withPlugins([lua, { ...lua, id: 'm', kind: 'lua' }, python], [server]))).toEqual([]);
+  });
+
+  it('keeps the order of the schema branches: Lua first, Python second', () => {
+    const kinds = schema.$defs.plugin.oneOf.map((branch) => branch.properties.kind.const);
+    expect(kinds).toEqual(['lua', 'python']);
+  });
+
+  it('reports only the branch of the entry\'s kind', () => {
+    expect(checkSchema(withPlugins([{ ...python, colour: 'red' }], [server]))).toEqual([
+      { code: 'schema.unknown_field', pointer: '/spec/plugins/0/colour', message: 'Unknown field "colour".' },
+    ]);
+    const missing: Record<string, unknown> = { ...python };
+    delete missing.owned_headers;
+    expect(checkSchema(withPlugins([missing], [server]))).toEqual([
+      { code: 'schema.required', pointer: '/spec/plugins/0/owned_headers', message: 'This field is required.' },
+    ]);
+    expect(checkSchema(withPlugins([{ id: 'l', config: {} }]))).toEqual([
+      { code: 'schema.required', pointer: '/spec/plugins/0/bundle', message: 'This field is required.' },
+    ]);
+  });
+
+  it('explains header-name lists of a Python entry like the policy lists', () => {
+    const found = checkSchema(withPlugins([{ ...python, input_headers: ['X-Api-Key'], owned_headers: ['*'] }], [server]));
+    expect(found).toContainEqual({
+      code: 'schema.pattern',
+      pointer: '/spec/plugins/0/input_headers/0',
+      message: 'Must be a lowercase HTTP header name.',
+    });
+    expect(found).toContainEqual({
+      code: 'schema.not',
+      pointer: '/spec/plugins/0/owned_headers/0',
+      message: '* is not supported. List the header names.',
+    });
+  });
+
+  it('reports a plugin server with a relative socket path and an empty owned list', () => {
+    const found = checkSchema(withPlugins([{ ...python, owned_headers: [] }], [{ id: 's', socket_path: 'rel.sock' }]));
+    const keys = found.map((issue) => `${issue.code} ${issue.pointer}`);
+    expect(keys).toContain('schema.min_items /spec/plugins/0/owned_headers');
+    expect(keys).toContain('schema.pattern /spec/plugin_servers/0/socket_path');
+  });
+});
````

- [ ] **Step 2: Run the tests and see them fail**

```bash
(cd apps/web-console && pnpm exec vitest run src/schema src/pages/gateways)
```

Expected: 3 tests fail (`reports only the branch of the entry's kind`, `explains header-name lists of a Python entry like the policy lists`, `lists a Python plugin by its server and plugin name and filters on them`).

- [ ] **Step 3: Implement and regenerate the types**

`gen-types.mjs` names the generated types (the schema's `oneOf` branches have no titles), `schemaCheck.ts` tells the plugin branch apart from a policy branch by the instance path (Ajv reports both as `#/oneOf/N/...`), and the page reads `plugin.kind` to show what a plugin runs.

````diff
diff --git a/apps/web-console/scripts/gen-types.mjs b/apps/web-console/scripts/gen-types.mjs
index 0f05cb1..b274d50 100644
--- a/apps/web-console/scripts/gen-types.mjs
+++ b/apps/web-console/scripts/gen-types.mjs
@@ -23,6 +23,10 @@ defs.policy.oneOf[3].title = 'CorsPolicy';
 // "allow, deny or both" is an anyOf, like health's below: enforced by Ajv and Rust,
 // left out of the generated type so IpAccessPolicy stays a plain interface.
 delete defs.policy.oneOf[2].anyOf;
+// A plugin is a Lua bundle or a Python plugin server entry, told apart by `kind`.
+defs.plugin.oneOf[0].title = 'LuaPlugin';
+defs.plugin.oneOf[1].title = 'PythonPlugin';
+defs.pluginServer.properties.circuit.title = 'PluginCircuit';
 defs.backend.properties.endpoints.items.title = 'Endpoint';
 defs.backend.properties.tls.title = 'BackendTls';
 defs.backend.properties.health.title = 'BackendHealth';
diff --git a/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.tsx b/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.tsx
index 4973da3..404b0d2 100644
--- a/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.tsx
+++ b/apps/web-console/src/pages/gateways/ApiGatewayDetailPage.tsx
@@ -1,6 +1,7 @@
 import { useId, useState } from 'react';
 import { Tab, TabList, TabPanel, Tabs } from 'react-aria-components';
 import { Link, useParams } from 'react-router';
+import type { Plugin } from '../../contract/native-config';
 import { useDraft } from '../../draft/DraftProvider';
 import { strings } from '../../i18n/strings';
 import { useRuntime } from '../../local/Runtime';
@@ -78,6 +79,11 @@ function Routes() {
   );
 }
 
+/** What a plugin runs: a Lua bundle, or a Python plugin on its server (C4a; the form comes later). */
+function pluginTarget(plugin: Plugin): string {
+  return plugin.kind === 'python' ? `python: ${plugin.server}/${plugin.plugin}` : plugin.bundle;
+}
+
 function Plugins() {
   const { draft } = useDraft();
   const [query, setQuery] = useState('');
@@ -85,7 +91,7 @@ function Plugins() {
   const reasonId = useId();
   const needle = query.trim().toLowerCase();
   const plugins = draft.spec.plugins.filter(
-    (plugin) => needle === '' || plugin.id.toLowerCase().includes(needle) || plugin.bundle.toLowerCase().includes(needle),
+    (plugin) => needle === '' || plugin.id.toLowerCase().includes(needle) || pluginTarget(plugin).toLowerCase().includes(needle),
   );
   const usedBy = (id: string) => draft.spec.routes.filter((route) => route.plugin_ids.includes(id)).map((route) => route.id);
   return (
@@ -124,7 +130,7 @@ function Plugins() {
               {plugins.map((plugin) => (
                 <tr key={plugin.id}>
                   <th scope="row">{plugin.id}</th>
-                  <td className="mono">{plugin.bundle}</td>
+                  <td className="mono">{pluginTarget(plugin)}</td>
                   <td>{usedBy(plugin.id).join(', ') || '—'}</td>
                 </tr>
               ))}
diff --git a/apps/web-console/src/schema/schemaCheck.ts b/apps/web-console/src/schema/schemaCheck.ts
index e11c275..177c03f 100644
--- a/apps/web-console/src/schema/schemaCheck.ts
+++ b/apps/web-console/src/schema/schemaCheck.ts
@@ -24,7 +24,13 @@ export const POLICY_KINDS = ['local_rate_limit', 'jwt', 'ip_access', 'cors'] as
 const IP_ACCESS_ANY_OF = /^#(?:\/\$defs\/policy)?\/oneOf\/2\/anyOf(\/|$)/;
 /** Address list entries (`$defs/cidr`) and header-name list entries (`$defs/headerName`). */
 const CIDR_ENTRY = /\/(allow|deny|trusted_proxies)\/\d+$/;
-const HEADER_ENTRY = /\/(allow_headers|expose_headers)\/\d+$/;
+const HEADER_ENTRY = /\/(allow_headers|expose_headers|input_headers|owned_headers)\/\d+$/;
+
+// `$defs/plugin` is a oneOf as well (C4a): the Lua form first, the Python form second. Ajv reports
+// its paths from the schema's root too (`#/oneOf/N/...`), the same shape as a policy's, so the
+// instance path tells the two apart.
+const PLUGIN_ENTRY = /^\/spec\/plugins\/\d+(\/|$)/;
+export const PLUGIN_KINDS = ['lua', 'python'] as const;
 
 /** The value at an RFC 6901 pointer, or undefined when the path does not exist. */
 export function valueAt(document: unknown, pointer: string): unknown {
@@ -39,10 +45,21 @@ export function valueAt(document: unknown, pointer: string): unknown {
     );
 }
 
-/** Policies are a oneOf; keep only errors from the branch that matches the policy's `kind`. */
+/** A plugin without `kind` is a Lua plugin; any other value of `kind` matches no branch. */
+function pluginBranch(kind: unknown): number {
+  return kind === undefined ? 0 : PLUGIN_KINDS.indexOf(kind as (typeof PLUGIN_KINDS)[number]);
+}
+
+/** Policies and plugins are a oneOf; keep only errors from the branch that matches the entry's `kind`. */
 function relevant(error: ErrorObject, document: unknown): boolean {
   const branch = POLICY_BRANCH.exec(error.schemaPath);
   if (!branch) return true;
+  if (PLUGIN_ENTRY.test(error.instancePath)) {
+    const pluginPointer = error.instancePath.split('/').slice(0, 4).join('/');
+    const kind = (valueAt(document, pluginPointer) as { kind?: unknown } | undefined)?.kind;
+    const index = pluginBranch(kind);
+    return index === -1 || index === Number(branch[1]);
+  }
   const policyPointer = error.instancePath.split('/').slice(0, 4).join('/');
   const kind = (valueAt(document, policyPointer) as { kind?: unknown } | undefined)?.kind;
   const index = POLICY_KINDS.indexOf(kind as (typeof POLICY_KINDS)[number]);
````

```bash
(cd apps/web-console && pnpm gen:types)
```

Expected: `Wrote .../src/contract/native-config.ts`; `git diff` shows `LuaPlugin`, `PythonPlugin`, `PluginServer`, `PluginCircuit` and `plugin_servers?: PluginServer[]`.

- [ ] **Step 4: Run the checks and see them pass**

```bash
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm exec vitest run)
```

Expected: `Contract types are up to date.`, no TypeScript or ESLint error, and all test files pass (55 files, 710 tests at the time of writing).

- [ ] **Step 5: Commit**

```bash
git add apps/web-console
git commit -m "feat(console): regenerate config types and keep the schema check and plugin list working for Python plugins"
```

---

## Task 8: Documentation and final verification

Deliverable: the operator and project docs describe what C4a does and does not do, and the whole branch is verified. Reviewer gate: no document claims that `serve` runs Python plugins, and no document says who may roll back (owner decision: rollback needs the admin role; C3's text is not repeated here).

**Files:**
- Modify: `docs/OPERATIONS.md`, `docs/PROJECT_STRUCTURE.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `examples/standalone/README.md`

**Interfaces:** consumes everything above; produces text only.

- [ ] **Step 1: Apply the documentation changes**

`OPERATIONS.md` gets one paragraph in the plugins section (format, static tools, refusal, warnings, capability); the Indonesian example README gets a short paragraph; `PROJECT_STRUCTURE.md` lists the new plugin-server files and the second generated tree; `IMPLEMENTATION_PLAN.md` records the C4a to C4d decomposition under C4; the changelog gets an entry. The OPERATIONS capability count (16 names) is intentionally unchanged because gatewayd's list does not change until C4b.

````diff
diff --git a/docs/DOCUMENTATION_CHANGELOG.md b/docs/DOCUMENTATION_CHANGELOG.md
index 2887ce2..433d64a 100644
--- a/docs/DOCUMENTATION_CHANGELOG.md
+++ b/docs/DOCUMENTATION_CHANGELOG.md
@@ -1,5 +1,10 @@
 # Changelog dokumentasi
 
+## C4a — 16 Desember 2026
+
+- Kontrak plugin Python (C4a): `plugin.proto` menambah `MUTATION_OPERATION_APPEND` dan RPC `Describe`; `proto-gen` kini menghasilkan pohon Rust plugin dan `python/plugin-server` menghasilkan pohon Python (keduanya di-commit, drift diperiksa CI).
+- Schema `native-v1alpha1` menambah `plugin_servers` dan bentuk plugin `kind: "python"`; `check`/`explain` menampilkan server dan plugin Python secara statis; `serve` menolak plugin Python dengan `CAPABILITY_UNAVAILABLE` sampai runtime klien (C4b). Contoh `examples/standalone/gateway-python.json`.
+
 ## v0.4 — 12 Desember 2026
 
 - Review empat vendor Kong/Tyk/Apigee/Traefik menggunakan primary docs, membedakan product families/OSS/commercial/add-ons; tidak mengklaim benchmark atau feature parity.
diff --git a/docs/IMPLEMENTATION_PLAN.md b/docs/IMPLEMENTATION_PLAN.md
index b27255b..e390349 100644
--- a/docs/IMPLEMENTATION_PLAN.md
+++ b/docs/IMPLEMENTATION_PLAN.md
@@ -218,6 +218,8 @@ fn path_prefix_obeys_segment_boundary() {
 
 ### C4 — Python external plugin opt-in
 
+**Dekomposisi (spec `docs/design/specs/2026-12-16-python-plugin-c4-design.md` §18):** C4a kontrak, konfigurasi dan tooling statis (plugin.proto + `proto-gen`, schema `plugin_servers`, compile, `check`/`explain`, capability `python_plugins` di control plane; `serve` menolak plugin Python dengan `CAPABILITY_UNAVAILABLE`); C4b klien runtime Rust; C4c plugin server, SDK dan packaging; C4d integrasi managed dan profil. Rencana C4a: `docs/design/plans/2026-12-16-python-plugin-c4a.md`.
+
 **Files:** `python/plugin-server/pyproject.toml`, source plugin server sesuai PROJECT_STRUCTURE, `crates/gateway-runtime/src/python_plugin.rs`, `tests/integration/test_python_plugin.py`.
 
 **Consumes:** plugin.proto dan header mutation validator V5. **Produces:** before_upstream RPC bounded dengan fail policy.
diff --git a/docs/OPERATIONS.md b/docs/OPERATIONS.md
index 6511393..a6c702c 100644
--- a/docs/OPERATIONS.md
+++ b/docs/OPERATIONS.md
@@ -17,6 +17,7 @@ How `gatewayd serve` starts, what it exposes and where its limits are. This is t
 
 - Listener certificates and keys and upstream `ca_file` bundles are read once at startup. A missing or unreadable file fails with `TLS_UNAVAILABLE` (exit 3); a file that is not PEM, a key that does not match its certificate, or an expired listener certificate fails with `TLS_INVALID` (exit 1). Expiry is checked for listener certificates only: certificates in a `ca_file` are not checked at startup, so an expired CA fails later at handshake time as 502 `upstream_tls`. Use absolute paths for `certificate_file`, `private_key_file` and `ca_file`: relative paths are resolved against gatewayd's working directory (not the config file's directory), and under systemd that is `/`, so a relative path fails with `TLS_UNAVAILABLE`. Listener files are loaded before any socket is bound. Private keys must be unencrypted PEM: a passphrase-protected key is not supported and fails with `TLS_INVALID`. `check` validates their shape only and never reads them. Replacing a listener certificate or key requires a restart; a reload does not notice changed contents at an unchanged path (an upstream `ca_file` is re-read on every reload, see [Reload and admin socket](#reload-and-admin-socket)).
 - Plugins bound by a route are loaded at startup, before any socket is bound, and again on every reload: `plugin_root` (relative paths resolve against the configuration file's directory) must be a directory; each bundle is `plugin_root/<bundle>/manifest.json` plus `plugin.lua`, with no symbolic links inside the root. A missing or unreadable file fails with `PLUGIN_UNAVAILABLE` (exit 3); an invalid manifest, a script that does not compile (bytecode is refused), or a plugin `config` that does not match the bundle's `config_schema` fails with `PLUGIN_INVALID` (exit 1, pointer into `/spec/plugins/N`). Unbound plugins are not loaded and are reported as `NOT_ENFORCED`. Replacing a bundle takes effect on the next reload.
+- Python plugins (C4a, format only): `spec.plugin_servers` defines Unix-socket plugin servers and a `spec.plugins` entry with `kind: "python"` names a server and a plugin on it (see `examples/standalone/gateway-python.json`). `gatewayd check` validates the whole document statically (it never opens a socket) and prints the `plugin_servers` and `python_plugins` counts; `gatewayd explain` lists each plugin of the matched route with its defaults resolved and never calls it. This build cannot call a plugin server yet, so `serve`, a reload and a managed snapshot refuse a route that binds a Python plugin with `CAPABILITY_UNAVAILABLE` (pointer `/spec/plugins/N`) instead of serving the route without it; an entry no route binds, and a server no entry names, only warn (`NOT_ENFORCED`). `PLUGIN_SERVER_CAPACITY` warns when a server's `max_in_flight` plus `queue_capacity` exceeds `limits.max_in_flight`, and `PLUGIN_PAYLOAD_RISK` when a bound plugin's worst-case request can exceed its server's `max_request_bytes`. Two plugins bound to the same route cannot own the same header (`CONFLICTING_PLUGINS`). The control plane requires the `python_plugins` capability for such a document, which no node lists yet.
 - Listener ports are probed and held until just before Pingora binds. A busy or overlapping listener address (for example `0.0.0.0:P` together with `127.0.0.1:P`) fails with `LISTENER_UNAVAILABLE` and exit 3.
 - The metrics endpoint is bound at startup, after the configuration is prepared and before the listeners are released; a busy address fails with `METRICS_UNAVAILABLE` (exit 3), an unparsable one with `INVALID_ADDRESS` (exit 1; `check` does not parse `metrics_address`, it only checks its length). Port 0 picks a free port; the `starting` event reports the bound `metrics_address`, and the readiness probe waits for it together with the listeners. The endpoint serves one scrape at a time with a 2 s timeout.
 - `starting` and `ready` are always written, and some other lines ignore `telemetry.log_level` too: the `warn` lines for problems found at startup (the level is applied only afterwards) and the fatal lines (`LISTENER_UNAVAILABLE`, `runtime_panic`). Every other event line (reload events included) and access-log line follows `telemetry.log_level`, which a reload can change (`error`: gateway-generated 5xx; `warn`: also every non-2xx/3xx response; `info`: every request; `debug`: adds the `stream` field and Pingora's own warnings/errors as `{"event":"pingora"}` lines without their message text).
diff --git a/docs/PROJECT_STRUCTURE.md b/docs/PROJECT_STRUCTURE.md
index c3f2406..b688b0e 100644
--- a/docs/PROJECT_STRUCTURE.md
+++ b/docs/PROJECT_STRUCTURE.md
@@ -24,7 +24,7 @@ api-gateway-mvp/
 ├── python/
 │   ├── control-plane/{pyproject.toml,requirements.lock,src/gateway_control/,tests/,README.md}  # C1, C2
 │   ├── controller/README.md
-│   └── plugin-server/README.md
+│   └── plugin-server/{pyproject.toml,src/gateway_plugin_server/proto/,scripts/gen_proto.sh,tests/,README.md}  # C4a: kontrak; server pada C4c
 ├── experiments/pingora-spike/{Cargo.toml,src/,README.md}
 ├── contracts/
 │   ├── config/native-v1alpha1.schema.json
@@ -86,7 +86,7 @@ Semua path berikut relatif terhadap root project. Path ini adalah peta target ke
 | CP schema | `python/control-plane/src/gateway_control/migrations/{0001_initial,0002_distribution}.sql` | C1: deployment set, draft, validasi, revision, audit, outbox dan role override; C2: set_epochs, node_identities, node_status |
 | Controller | `python/controller/pyproject.toml`, `python/controller/src/gateway_controller/{main,watch,queue,leader,reconcile,translate,permissions,status,distribution}.py` | Adapter Kubernetes, tanpa PostgreSQL wajib |
 | Plugin server | `python/plugin-server/pyproject.toml`, `python/plugin-server/src/gateway_plugin_server/{main,server,limits,loader}.py` | Runtime plugin terpisah, tanpa DB/admin credential |
-| Generated contracts | `crates/gateway-distribution/src/proto/gateway.control.v1.rs` (`cargo run -p proto-gen`), `python/control-plane/src/gateway_control/proto/` (`scripts/gen_proto.sh`) | Dihasilkan dari `contracts/proto`, di-commit, diperiksa drift di CI |
+| Generated contracts | `crates/gateway-distribution/src/proto/gateway.control.v1.rs` dan `crates/gateway-runtime/src/proto/gateway.plugin.v1.rs` (`cargo run -p proto-gen`), `python/control-plane/src/gateway_control/proto/` dan `python/plugin-server/src/gateway_plugin_server/proto/` (`scripts/gen_proto.sh` pada masing-masing) | Dihasilkan dari `contracts/proto`, di-commit, diperiksa drift di CI |
 | Linux packaging | `deploy/vm/{gatewayd.service,install.sh,uninstall.sh}` | User, directories, permissions, lifecycle; uninstall tidak menghapus config tanpa opsi eksplisit |
 | Container | `deploy/Dockerfile.gatewayd`, `deploy/Dockerfile.control-plane`, `deploy/Dockerfile.controller` | Non-root multi-stage build dengan base image terpin |
 | Kubernetes | `deploy/kubernetes/base/{deployment,service,rbac,controller}.yaml`, `deploy/helm/` | Preview pre-provisioned, kemudian packaging setelah uji |
diff --git a/examples/standalone/README.md b/examples/standalone/README.md
index 5c21182..f7edbb9 100644
--- a/examples/standalone/README.md
+++ b/examples/standalone/README.md
@@ -22,6 +22,8 @@ Saat startup, port listener diperiksa dan ditahan sampai tepat sebelum Pingora m
 
 Batas policy V4: limit lokal berlaku per node, bukan kuota cluster; bucket `jwt_subject` dipisah per policy dan subject. Key JWKS yang dicabut tetap dipercaya sampai fetch berikutnya berhasil, dan fetch ulang dimulai pada `min(refresh_seconds, 3/4 · max_stale_seconds)`. `jwks_url` harus memakai nama DNS (bukan IP atau host numerik). Token diambil hanya dari tepat satu header `Authorization: Bearer` (ASCII yang terlihat saja; beberapa header atau nilai lain menghasilkan 401), paling banyak 8192 byte; `sub` wajib ada, tidak kosong, paling banyak 256 byte dan tanpa karakter kontrol. Batas 100 000 key per policy adalah 16 shard × 6 250, sehingga key baru bisa mendapat 429 lebih awal; key `client_ip` adalah alamat lengkap (IPv6 tidak dikelompokkan per /64). Field access log `jwt_policy` berisi id policy JWT yang memvalidasi token, selain itu null (juga null pada 401, 503 dan 429). Penjelasan lengkap ada di [README utama](../../README.md).
 
+Contoh Python (C4a): `gateway-python.json` mendefinisikan satu plugin server (`plugin_servers`, socket Unix `/run/gateway-plugin/enrich.sock`) dan dua plugin `kind: "python"` yang diikat ke route `echo-route`. `gatewayd check` dan `gatewayd explain` menerimanya secara statis tanpa membuka socket; `gatewayd serve` belum dapat memanggil plugin server dan menolak konfigurasi ini dengan `CAPABILITY_UNAVAILABLE` (exit 1, pointer `/spec/plugins/0` dan `/spec/plugins/1`) daripada menyajikan route tanpa plugin. Runtime pemanggil menyusul pada C4b.
+
 Reload (V6b): reload (`POST /v1/reload`, `gatewayd reload` atau SIGHUP) mempertahankan state yang definisinya tidak berubah: bucket limit lokal dan cache JWKS dari policy dengan `id` dan setelan yang sama yang masih diikat oleh suatu route, serta executor Lua selama daftar bundle dan `lua_executor` sama (perubahan `config` plugin saja tidak mengganti executor). Policy yang berubah mulai dengan bucket penuh atau cache JWKS kosong, dan perubahan bundle atau `lua_executor` memulai executor baru; setiap reset dicatat dengan satu event `state_reset` (`info`, `kind` `rate_limit`, `jwks` atau `lua_pool`) yang mengikuti `telemetry.log_level` dan tidak memiliki metrik. Sebelum generasi dipublikasikan, reload menunggu sampai 5 detik hingga setiap cache JWKS memiliki key yang masih berlaku; bila gagal, route JWT-nya menjawab 503 `jwks_unavailable` sampai key tiba. Satu thread `jwks-refresh` memperbarui semua cache JWKS. Executor Lua yang diganti tetap berjalan selama generasi lama yang memakainya masih ada, sehingga jumlah thread Lua bisa melebihi `lua_executor.threads` selama itu.
 
 Batasan yang diketahui: `timeouts.total_ms` (dan `total_timeout_ms` per route, yang diutamakan; 0 berarti nonaktif) diterapkan sebagai best effort untuk request non-stream: sebelum header respons terkirim hasilnya 504 `deadline_exceeded`, sesudahnya koneksi ditutup, dan batas dapat terlampaui hingga `upstream_header_ms` jika upstream berhenti setelah potongan respons pertama; request stream (header `Upgrade: websocket`, `content-type: application/grpc*` atau `Accept: text/event-stream`) memakai `timeouts.stream_idle_ms` (default 300000) sebagai batas jeda (tidak terkena `total_ms`), sedangkan request lain tetap dibatasi `upstream_header_ms` di antara potongan body dari upstream; SIGINT menghentikan proses seketika (hanya SIGTERM yang melakukan drain); upstream HTTP/2 (h2c) diverifikasi oleh E2E CI di Linux dan secara lokal di macOS arm64. Pakai path absolut untuk `certificate_file`, `private_key_file` dan `ca_file`: path relatif diselesaikan terhadap direktori kerja gatewayd, bukan direktori file konfigurasi. Kedaluwarsa hanya diperiksa untuk sertifikat listener; sertifikat di `ca_file` yang kedaluwarsa gagal saat handshake sebagai `upstream_tls`.
````

- [ ] **Step 2: Verify the whole branch**

```bash
cargo fmt --all --check
cargo clippy --locked -j 4 --workspace --all-targets -- -D warnings
cargo test --locked -j 4 --workspace
cargo run --locked -j 4 -p proto-gen
git diff --exit-code -- crates/gateway-distribution/src/proto crates/gateway-runtime/src/proto
sh python/plugin-server/scripts/gen_proto.sh "$PY"
git diff --exit-code -- python/plugin-server/src/gateway_plugin_server/proto
(cd python/plugin-server && "$PY" -m pytest -q)
cargo build --locked -j 4 -p gatewayd
export ZAAF_GATEWAYD="$PWD/target/debug/gatewayd"
(cd python/control-plane && "$PY" -m pytest -q)
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm exec vitest run)
cargo run --locked -q -p gatewayd -- check --config examples/standalone/gateway-python.json
cargo run --locked -q -p gatewayd -- serve --config examples/standalone/gateway-python.json || echo "exit=$?"
```

Expected: everything passes; the `check` line is ``configuration `standalone-python-plugins` is valid (static check): 1 listener(s), 1 route(s), 1 backend(s), 1 policy(ies), 2 plugin(s) (2 Python), 1 plugin server(s)``; `serve` prints a `CAPABILITY_UNAVAILABLE` problem for `/spec/plugins/0` and `/spec/plugins/1` and ends with `exit=1`.

- [ ] **Step 3: Commit**

```bash
git add docs examples/standalone/README.md
git commit -m "docs: C4a contract, config and static tooling"
```

---

## What can only be verified later

- The generated `gateway.plugin.v1.rs` compiles and links under the pinned `tonic`/`prost` 0.14 once C4b adds the dependencies to `gateway-runtime` (it was compiled once, outside this plan, by `include!`-ing it into `gateway-distribution`).
- Linux-only behaviour: the new CI workflow `plugin-server.yml` and the extended drift step of `rust.yml` run for the first time on GitHub (billing currently blocks hosted runners; local commits count as done meanwhile). `actionlint` was not available, the YAML was only parsed.
- `SO_PEERCRED`, socket modes and everything that opens a socket: C4b and C4c.
- Merge with the E1b and C3 branches (see Reconciliation); the managed tests after C3b (C4d).

## Self-review

**Spec coverage (C4a row of §18).**

| C4a item | Task |
|---|---|
| `plugin.proto` additions and `proto-gen` (Rust and Python trees, drift check) | 1 |
| schema `plugin_servers`, Python `plugin` form | 2 |
| `model.rs`, `structure.rs` | 2 |
| `compile.rs`: kind-aware requirements, `CONFLICTING_PLUGINS`, warnings | 3 (requirements, conflicts), 4 (warnings, see decision 2) |
| `check` and `explain` output | 5 |
| `unavailable_capabilities` returns `CAPABILITY_UNAVAILABLE` for a bound Python entry | 4 |
| `capabilities.py` (node without the name shown incompatible) | 6 |
| regenerated web-console types | 7 |
| example and schema tests | 2 (example, parse tests), 7 (Ajv tests) |
| spec §6.1 bounds and §6.2 rules | 2 (shape), 3 (references, credentials, protected, fail-open) |
| spec §6.3 warnings `NOT_ENFORCED`, `PLUGIN_SERVER_CAPACITY`, `PLUGIN_PAYLOAD_RISK` | 4 |
| spec §7 `check` and `explain` | 5 |
| spec §8 wire contract and its comments | 1 |
| spec §12 capability bullet | 6 |

**Placeholders.** The plan has none: every code step is a patch or a command, and every generated file has its generating command.

**Type consistency.** `Plugin`, `LuaPlugin`, `PythonPlugin`, `PluginServer`, `PluginCircuit`, `FailureMode` (Task 2) are the names Tasks 3, 4 and 5 use; `CompiledPluginServer`, `CompiledPythonPlugin`, `CompiledConfig::{plugin_servers, python_plugins, plugin_server, python_plugin}` (Task 3) are used by Tasks 4 and 5; `PLUGIN_SERVER_CAPACITY` and `PLUGIN_PAYLOAD_RISK` (Task 4) are the names in the spec; the capability name `python_plugins` is the same in Tasks 6, 8 and the spec.

**Deliberate gaps.** The spec's `PLUGIN_MANAGED_UNSUPPORTED` (decision 15) and the `python_plugins` entry in gatewayd's `CAPABILITIES` (spec §18) are not in C4a.

## Execution handoff

Plan complete. Tasks 1 to 8 are strictly ordered (each patch is applied on the result of the previous ones).
