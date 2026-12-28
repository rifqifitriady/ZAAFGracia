# Python plugins on managed nodes, latency profile and evidence (C4d) Implementation Plan

**How to use this plan:** execute the tasks in order, one at a time, and have each task reviewed before the next one starts. A task is done when its tests pass, its commit is made and the reviewer has no open finding. Each task can be rejected on its own. Task 7 needs a Linux host and may be done after the others have merged; the plan says what stays open until then.

**Goal:** a managed node serves routes that call a Python plugin server. A publisher can name a plugin server in a snapshot, but only a socket inside the node's `files.allowed_roots`; a canary whose plugin server is missing or lacks the plugin NACKs permanently and halts the rollout; the control plane and the plugin server can each fail without affecting the other. An operator installs it with one command (`install.sh --managed --with-python-plugins`). The latency profile of the spec is a script that anyone can run, the first run is recorded, and the evidence for FR-19 is in the repository.

**Architecture:** the Rust change is small, because the managed apply paths already run the plugin handshake (D7) for the first snapshot, the cached snapshot and every later snapshot. C4d removes the refusal `PLUGIN_MANAGED_UNSUPPORTED` from `apps/gatewayd/src/managed.rs`, adds every `plugin_servers[].socket_path` to the paths that `gateway_distribution::paths::PathPolicy` confines to `files.allowed_roots` (`PATH_NOT_ALLOWED`), and makes the node's own admin socket a path no snapshot can name. The rest is deployment (the installer, a drop-in for `gatewayd-managed.service`, `RuntimeDirectoryPreserve=yes` on the plugin unit, `uninstall.sh`), end-to-end tests with the fake control plane, the real control plane and a real or fake plugin server, `tests/performance/plugin_profile.py` (scenarios A to E of spec section 16), the recorded run, and the documents that stop being true.

**Tech Stack:** Rust (`gatewayd`, `gateway-distribution`), Python 3.12 or newer for the tests and the profile script (`pytest`, `httpx` and `grpcio` from the existing hash-checked lock `tests/integration/requirements.lock`; the profile script uses the standard library plus `oha` as the load tool, like `tests/performance/baseline.py`), bash and shellcheck for the installer and host tests, systemd, GitHub Actions. No new runtime dependency and no new lock entry.

**Source of truth:** `docs/design/specs/2026-12-16-python-plugin-c4-design.md` (the spec; section numbers below refer to it). This plan implements only **C4d** (spec section 18). C4a, C4b and C4c are merged; the worker-process pool (C4e) is separate and is not touched here. The managed control plane is C1, C2 and C3 (spec `docs/design/specs/2026-12-15-managed-rollout-c3-design.md`, bootstrap `files.allowed_roots`, section 10.8).

**Verified in the repository before this plan was written** (file paths, symbols and line numbers below were read, not remembered):

- `apps/gatewayd/src/managed.rs` has `pub(crate) const PLUGIN_MANAGED_UNSUPPORTED` (line 341) and the refusal in `load_snapshot` (line 348 onward). `load_snapshot` is the one function every managed snapshot goes through (first, cached, later), and `snapshot_paths` (line 377) builds the `(pointer, path)` list that `PathPolicy::for_bootstrap(bootstrap).check_all(..)` checks. `Spec::plugin_servers` is `Vec<PluginServer>` with `id: String` and `socket_path: String` (`crates/gateway-config/src/model.rs`, line 785).
- `crates/gateway-distribution/src/paths.rs`: `PathPolicy::for_bootstrap` denies the three identity files and the bootstrap file, and the cache directory as a tree. It does not deny `bootstrap.admin_socket`.
- The permanent/temporary split of NACK codes is `gateway_distribution::client::TEMPORARY` (`RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`); the control plane has the same list as `plan.TEMPORARY_CODES` (`python/control-plane/src/gateway_control/plan.py`). `PATH_NOT_ALLOWED`, `PLUGIN_UNAVAILABLE` and `PLUGIN_INVALID` are in neither, so each is a permanent NACK that halts a rollout.
- A cached snapshot that fails to apply logs `cache_apply_failed` with the error codes and the node keeps waiting for the control plane or a SIGHUP; it does not exit. The spec text of section 12 ("exit 3 and a systemd retry") describes something else (decision P2).
- `python_plugins` is the last of the 19 names of `CAPABILITIES` in `apps/gatewayd/src/serve.rs`, and the control plane's `capabilities.py` is already kind-aware (C4a). Tests: `python/control-plane/tests/test_distributor.py` (`test_a_node_without_python_plugins_is_incompatible_with_a_python_document`, `test_a_node_with_python_plugins_gets_a_python_document_that_needs_no_lua`) and `python/control-plane/tests/test_outbox_consumer.py` (the `required_capabilities` cases). They stay as they are and Task 2 runs them.
- The staleness gate (`serve_gate`, 503 `config_stale`) exists and runs before any plugin work; row 1a is already in the E1 request-order table.
- `deploy/vm/install.sh` refuses `--with-python-plugins` together with `--managed` (lines 79 to 82, exit 2) and its managed branch (from line 240) exits before the plugin unit or any drop-in is installed. `deploy/vm/uninstall.sh` does not know `gatewayd-managed.service`. `deploy/package.sh` copies only `deploy/vm/gatewayd.service.d/python-plugins.conf`. `deploy/vm/gatewayd-managed.service` has `ExecStartPre=... check --managed` and `RestartPreventExitStatus=1 2`.
- The histogram `gatewayd_plugin_call_seconds` has the buckets 0.5, 1, 2.5, 5, 10, 25, 50, 100, 250, 500 ms and 1 s, so a p95 target of 1.5 ms cannot be judged from the histogram alone; the access log carries the exact `stage_ms.plugin` per request (decision P9).

**Checked before this plan was written:** the Python and shell code in Tasks 2 to 5 parses (`py_compile`, `bash -n`); the installer diff and the dry-run diff apply with `git apply --check`; the changed dry-run test passes against the changed installer in a sandbox, and fails when the installer's creation of `/run/gateway-plugin` is taken out; the pure helpers of the profile script pass their 18 tests with the repository's test helpers stubbed, and those tests fail when the recovery rule or the growth rule is broken on purpose. **Not run before the plan was written** (each runs where the step says, mostly in the task that owns it, or in CI): `cargo` (Task 1, Step 3), `tests/integration/test_python_plugin_managed.py` (Task 2, Step 2), the new Rust test in `paths.rs` (Task 1), `deploy/tests/plugin-managed-smoke.sh` (Task 4; it needs Linux with systemd, so also Task 7), the profile against a real gateway (Task 5, Step 3), `shellcheck` and every CI job. Whoever implements a task and finds that a pasted file does not run fixes the file and tells the reviewer.

## Global Constraints

Every task's requirements include this section. Values are copied from the spec; the section is in brackets.

- **Capability [12]:** `python_plugins` is already in `CAPABILITIES`. The control plane requires it when any `spec.plugins[]` entry has `kind: "python"` or `spec.plugin_servers` is a list (even an empty one), and requires `lua_plugins` only for entries without `kind` or with `kind: "lua"`. A node without the name is shown incompatible and is sent nothing. This is unchanged and has tests; do not touch it.
- **Distribution [12]:** server definitions and bindings are ordinary snapshot content: C1 stores and validates them, C2 delivers them, C3 canaries and rolls them back like any content. **Plugin code and plugin server configuration are never distributed**; the node operator installs them. A snapshot can only name a server and a plugin that already exist on the node.
- **Canary and ACK [12, D7]:** because the handshake runs inside prepare, a node whose plugin server is missing or lacks the named plugin NACKs `PLUGIN_UNAVAILABLE` (server unreachable or its socket unsafe, fail-closed entry) or `PLUGIN_INVALID` (wrong protocol, missing plugin, missing hook or SDK, config rejected by the plugin's schema). Both are permanent NACKs, so C3 halts the rollout. A fail-open entry only warns (`plugin_server_unverified`) and starts in bypass.
- **Path confinement [12, D9]:** every `plugin_servers[].socket_path` of a snapshot must lie inside the bootstrap's `files.allowed_roots`, else the NACK `PATH_NOT_ALLOWED` with the pointer `/spec/plugin_servers/N/socket_path`. The default root is the bootstrap file's directory, which does not contain `/run/gateway-plugin`; the operator adds that directory explicitly. The check is lexical first (with `.` and `..` resolved) and then, when the path exists, after resolving symbolic links. Messages never name the path.
- **Staleness gate [12, 4.1]:** row 1a: a stale node answers 503 `config_stale` before any plugin work. The plugin server needs no control-plane connection, so a control-plane outage does not affect it; a plugin server outage does not affect the control-plane stream or readiness. Plugin results are never cached.
- **Offline restart [12]:** a node that restarts with the control plane down loads its cached snapshot and runs the same handshake as any start. The spec text says "exit 3 and a systemd retry"; the code waits instead (decision P2). Unit ordering (`After=`) matters.
- **Status [12]:** `/v1/status` and the node inventory show server ids and states only, never socket paths.
- **Process model, socket and unit [5.1, 5.2, 5.4]:** unchanged from C4c: `gatewayd` never starts, signals or restarts the plugin server; the gateway unit orders itself after the plugin unit with `After=` and `Wants=`, never `Requires=`; the socket is created under `umask 0117` in `/run/gateway-plugin` (0750, owner and group `gateway-plugin`); the gateway joins the group `gateway-plugin` with `SupplementaryGroups=`; the plugin user is never in group `gateway`. The managed unit gets the same drop-in as the standalone unit.
- **Errors [11.1]:** client-visible codes are unchanged (`plugin_failed` 500, `plugin_overloaded` 503, `plugin_timeout` 503, `plugin_unavailable` 503). Startup and prepare codes are `PLUGIN_UNAVAILABLE` and `PLUGIN_INVALID`; the managed NACK `PLUGIN_MANAGED_UNSUPPORTED` of C4b is removed (it is in no tagged release (the only tag is `v0.1.0`)).
- **Limits [6.1, 9.2]:** `max_in_flight` default 64, `queue_capacity` default 128, `queue_timeout_ms` default 5, `max_request_bytes` default 32768, `max_response_bytes` default 16384. The gateway reads a `Describe` answer under its own limit of 1 MiB (`MAX_DESCRIBE_BYTES`), not under `max_response_bytes`; the spec is amended to say so (ADR-020 item 1).
- **Tests for C4d [15, 18]:** with the C2 fake control plane: `python_plugins` required and a node lacking it shown incompatible; a Python-only document does not require `lua_plugins`; a canary NACK on a missing plugin halts the rollout; `PATH_NOT_ALLOWED` for a socket outside `allowed_roots`; a control-plane outage does not change plugin behaviour; a closed staleness gate means no plugin call (the fake records zero calls). Also the offline restart with the plugin server down and then up, and a canary value in a plugin config that must appear in no status, metric, log or NACK reason on the accepted, refused and failed-from-cache paths.
- **Latency profile [16]:** a new `tests/performance/plugin_profile.py` modelled on `baseline.py`, not part of CI, writing one JSON file with the raw load-tool output, versions, RSS and descriptor trend, the gateway's `gatewayd_plugin_call_seconds` histogram and `stage_ms.plugin`; results are recorded as measured, pass or fail. Conditions: 4 vCPU and 4 GiB lab VM (amd64 and arm64 separately), release build, gateway and plugin server on the same host, upstream echo on another, 1000 req/s for 5 minutes after a 1-minute warm-up, 32 concurrent, 1 KiB responses, keep-alive, one plugin server process. Scenarios and proposed targets:

  | Scenario | Proposed target (not yet measured) |
  |---|---|
  | A. Route with no plugin (control) | Reported; NFR-02 conditions |
  | B. No-op Python plugin, 1 input header | Plugin stage p95 at most 1.5 ms, p99 at most 4 ms; end-to-end p99 at most 6 ms above scenario A, reported as a separate experiment, not subtracted |
  | C. Plugin doing 5 ms of simulated async work | Stage p99 at most 10 ms; error rate below 0.1 % |
  | D. 2x capacity (offered load above `max_in_flight`) | Overload answers `plugin_overloaded` within `queue_timeout_ms + 5 ms`; scenario-A routes in the same run keep p99 within 20 % of their idle value |
  | E. Server killed and restarted during load | Requests fail within the deadline then fast; recovery within `open_ms + restart time`; no growth of RSS, fds or queue after recovery |

- **Documentation changes of C4 [22]:** OPERATIONS (managed capability and `PATH_NOT_ALLOWED` for sockets, known limitations), README status table, TECHNICAL_DESIGN section 12 and section 17, IMPLEMENTATION_PLAN C4 (checkbox evidence), PROJECT_STRUCTURE, ACCEPTANCE_MATRIX FR-19, the E1 spec's request-order table (row 10), DOCUMENTATION_CHANGELOG, the decision record, the runbooks.
- **Definition of done of C4 [22] that C4d closes:** the credential-boundary and permission tests pass on Linux and the profile is recorded for amd64 and arm64 with hardware and versions, pass or fail; no plugin message, header value, config or body appears in any log, metric, status or response (canary test); a gateway without Python bindings behaves exactly as before and serves traffic while a plugin server is saturated, down or crash-looping.
- **Out of scope for C4d [1, 18, 20]:** the worker-process pool (C4e), distributing plugin code or server configuration through the control plane, plugin servers on another host, the 24-hour soak (a later milestone; this plan only keeps the box open), a Kubernetes sidecar package, the hostile-plugin review.
- **Project rules:** no Python in the data plane; the Rust crates other than `gatewayd` and `gateway-distribution`, `plugin.proto` and the native schema are not changed by this plan; plain English in code comments and in docs written in English (the existing Indonesian documents keep their language: TECHNICAL_DESIGN, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX, the decision record, DOCUMENTATION_CHANGELOG and PROJECT_STRUCTURE are Indonesian); no credentials or placeholder secrets anywhere; never log a header value, plugin config or request body; commit messages are plain and carry no trailers; no emojis.

## Decisions this plan takes by default (change before execution if you disagree)

The full list with reasons is in the last section. The ones that change code, tests or behaviour are:

| # | Decision | Plan's default | Where it bites |
|---|---|---|---|
| P1 | The node's own admin socket as a plugin socket | Refused with `PATH_NOT_ALLOWED` (added to the denied files of `PathPolicy::for_bootstrap`) | Task 1 |
| P2 | Offline restart with the plugin server down | Keep the implemented behaviour (the node waits, logs `cache_apply_failed`, a SIGHUP applies the cache); amend the spec text that says "exit 3". Nothing retries on its own, so the runbooks ask for an alert on readiness `no_snapshot` lasting more than five minutes and name `systemctl reload gatewayd-managed` as the recovery (decision P17 asks whether to add an automatic retry instead) | Task 2, Task 4, Task 6 |
| P3 | `PLUGIN_UNAVAILABLE` and `PLUGIN_INVALID` in managed mode | Stay permanent NACKs, so a canary without the plugin server halts the rollout | Task 1, Task 2 |
| P4 | `RuntimeDirectoryPreserve=yes` on `gateway-plugin.service` | Yes, so `/run/gateway-plugin` (an allowed root the bootstrap check needs) survives a stop of the plugin server; confirmed on Linux in Task 4 and Task 7 | Task 3, Task 4 |
| P5 | Drop-in for the managed unit | A separate file `deploy/vm/gatewayd-managed.service.d/python-plugins.conf` | Task 3 |
| P6 | Installer on a managed node | Installs the plugin unit and the managed drop-in, creates `/run/gateway-plugin` before the bootstrap check (P18), restarts the plugin server before the managed unit, never edits the bootstrap file, prints the hint about `files.allowed_roots` only when the bootstrap lacks that root | Task 3 |
| P7 | `uninstall.sh` and the managed unit | Also removes `gatewayd-managed.service` and its drop-in (a gap that exists today) | Task 3 |
| P8 | `PLUGIN_MANAGED_UNSUPPORTED` | Removed entirely, no alias; it is in no tagged release (the only tag is `v0.1.0`) | Task 1 |
| P9 | Profile judging | Judge on the exact `stage_ms.plugin` from the access log; report the histogram bucket bounds beside it | Task 5 |
| P10 | Evidence | Both architectures are needed before the last C4 box and FR-19 are called complete | Task 7 |
| P11 | The merged spec | Amended in place with a dated "Amendments" section | Task 6 |
| P12 | Fail-open-only unverified servers | Unchanged: a fail-open entry only warns and bypasses | Task 2 |
| P13 | Response size in the profile | The echo upstream's body (a few hundred bytes, as in `baseline.py`), not exactly 1 KiB | Task 5, Task 7 |
| P14 | Scenario E thresholds the spec leaves open | 2 s recovery margin; the **gateway process** (not the restarted plugin server) stays within 110 % RSS and 8 more descriptors; queue empty; a gateway that never recovers fails | Task 5, Task 7 |
| P16 | Where the upstream and the load generator run in the profile | The echo upstream runs in a process of its own on the profile host, or elsewhere with `--upstream HOST:PORT`; `oha` runs on the profile host; the result records the placement | Task 5, Task 7 |
| P17 | Automatic retry of a failed cache apply on `PLUGIN_UNAVAILABLE` | Not added; the runbook gives an alert and the manual recovery | Task 4, Task 6 |
| P18 | Who creates `/run/gateway-plugin` and when | The installer creates it (managed installs) before the bootstrap check, the unit keeps it after a stop, the uninstaller removes it | Task 3, Task 4 |
| P19 | What may be committed from host logs | Only text that was read and cleaned of host names, user names, home paths, addresses and tokens; otherwise a summary in the evidence README | Task 7 |

## File structure

Created:

- `deploy/vm/gatewayd-managed.service.d/python-plugins.conf` - the drop-in of the managed unit.
- `deploy/tests/plugin-managed-smoke.sh` - the Linux host test for a managed node with the plugin server.
- `tests/integration/test_python_plugin_managed.py` - the managed scenarios.
- `tests/performance/plugin_profile.py` - the latency profile, and `tests/integration/test_plugin_profile.py` - the tests of its pure helpers and of its exit status.
- `docs/evidence/python-plugin-c4d/README.md` and the raw result files that Task 7 records.

Modified: `apps/gatewayd/src/managed.rs`, `crates/gateway-distribution/src/paths.rs`, `contracts/config/managed-bootstrap-v1alpha1.schema.json`, `python/control-plane/tests/test_plan.py`, `tests/integration/test_distribution.py`, `deploy/vm/{install.sh,uninstall.sh,gateway-plugin.service}`, `deploy/package.sh`, `deploy/tests/install-managed-dryrun.sh`, `python/plugin-server/{tests/test_unit_files.py,tests/test_install.py,README.md}`, `.github/workflows/{control-plane,rust,package}.yml`, `README.md`, `examples/standalone/README.md`, `docs/{OPERATIONS,TECHNICAL_DESIGN,IMPLEMENTATION_PLAN,ACCEPTANCE_MATRIX,PROJECT_STRUCTURE,DOCUMENTATION_CHANGELOG}.md`, `docs/adr/DECISIONS.md`, `docs/runbooks/{python-plugins,managed}.md`, `docs/design/specs/2026-12-16-python-plugin-c4-design.md`, `docs/design/specs/2026-12-15-edge-policies-e1-design.md`.

## Task index

1. Managed snapshots may name plugin servers; `PATH_NOT_ALLOWED` for their sockets.
2. Managed end-to-end scenarios and their CI wiring.
3. Installer, units and packaging for a managed node with the plugin server.
4. Host smoke test, runbooks and README text for a managed node.
5. The latency profile `tests/performance/plugin_profile.py`.
6. Document reconciliation: spec amendments, E1 row, technical design, decision record, project documents.
7. Linux and lab evidence: smoke tests, boundary tests, the first recorded profile, FR-19.

Working directory for every command is the repository root unless a `cd` is shown. Rust commands use the toolchain named in `rust-toolchain.toml`; CI runs `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings` and `cargo test --workspace --locked`, and so does each task that changes Rust. The Python tests of the control plane run in `python/control-plane/.venv` (see `python/control-plane/README.md`); the end-to-end tests that need PostgreSQL and the control plane run in that venv with `tests/integration/requirements.lock` installed into it, as `.github/workflows/control-plane.yml` does.

---
### Task 1: Managed snapshots may name plugin servers; `PATH_NOT_ALLOWED` for their sockets

This task turns the managed profile on in the node. After it, a managed node accepts a snapshot that names plugin servers when each socket lies inside `files.allowed_roots`, refuses one that does not with a permanent NACK, and never lets a publisher name the node's own admin socket. The handshake that makes a missing server or plugin a NACK already exists on every managed apply path; this task only adds a test that proves it for the first snapshot.

**Files:**
- Modify: `apps/gatewayd/src/managed.rs` (remove the constant and the refusal, extend `snapshot_paths`, replace four tests, add new tests)
- Modify: `crates/gateway-distribution/src/paths.rs` (deny the node's admin socket; module and function comments)
- Modify: `contracts/config/managed-bootstrap-v1alpha1.schema.json` (description of `files.allowed_roots`)
- Modify: `python/control-plane/tests/test_plan.py` (the classification rows of the removed code)
- Modify: `tests/integration/test_distribution.py` (replace one test)
- Modify: `docs/OPERATIONS.md` (lines 20, 29, 384, 400, 412, 509), `docs/runbooks/managed.md` (lines 62 and 277), `README.md` (line 180)

**Interfaces:**
- Consumes: `PathPolicy::{for_bootstrap, check_all}` and `PATH_NOT_ALLOWED` (`gateway_distribution::paths`); `Spec::plugin_servers[].socket_path` (`gateway_config::model::PluginServer`); `Bootstrap::{admin_socket, allowed_roots}`; `gateway_distribution::client::TEMPORARY`; `gateway_runtime::{PLUGIN_UNAVAILABLE, PLUGIN_INVALID}`.
- Produces: a managed snapshot with `plugin_servers` is prepared like any other; each `socket_path` is checked as `/spec/plugin_servers/N/socket_path`; `PLUGIN_MANAGED_UNSUPPORTED` no longer exists in the source, the tests or the documents that describe the present behaviour (the historical C4b plan and changelog entry keep their words). `bootstrap.admin_socket` is a denied file of `PathPolicy::for_bootstrap`.

- [ ] **Step 1: Write the failing tests in `apps/gatewayd/src/managed.rs`**

First give the test module a bootstrap with explicit roots. In `mod tests`, replace the function `bootstrap()` (it starts with `fn bootstrap() -> Bootstrap {` and builds `let doc = json!({ ... })`) by these three functions; the JSON is the same as before:

```rust
    fn bootstrap_document() -> serde_json::Value {
        json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://127.0.0.1:8471" },
            "identity": {
                "certificate_file": "/etc/gateway/node.crt",
                "private_key_file": "/etc/gateway/node.key",
                "ca_file": "/etc/gateway/ca.pem"
            },
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090" }
        })
    }

    fn parse_bootstrap(doc: serde_json::Value) -> Bootstrap {
        parse(
            &serde_json::to_vec(&doc).unwrap(),
            PathBuf::from("/etc/gateway/b.json"),
        )
        .unwrap()
    }

    /// The default bootstrap: no `files`, so the only root is its directory, `/etc/gateway`.
    fn bootstrap() -> Bootstrap {
        parse_bootstrap(bootstrap_document())
    }

    /// The same bootstrap with `files.allowed_roots` written out. `parse` does not
    /// look at the disk, so the roots need not exist.
    fn bootstrap_with_roots(roots: &[&str]) -> Bootstrap {
        let mut doc = bootstrap_document();
        doc["files"] = json!({ "allowed_roots": roots });
        parse_bootstrap(doc)
    }
```

Then replace the four tests `a_first_snapshot_with_plugin_servers_is_nacked_permanently_and_keeps_waiting`, `the_managed_refusal_is_permanent_so_the_distributor_does_not_retry_it`, `an_empty_plugin_servers_list_is_not_a_managed_refusal` and `the_managed_refusal_comes_from_the_load_every_snapshot_goes_through` (a contiguous block ending just before `fn verified(`) with this block:

```rust
    /// A minimal snapshot that names one plugin server and binds nothing to it
    /// (an unbound server is only the `NOT_ENFORCED` warning).
    fn with_plugin_socket(socket: &'static str) -> impl FnOnce(&mut serde_json::Value) {
        move |doc| {
            doc["spec"]["plugin_servers"] =
                json!([{ "id": "enrich", "socket_path": socket }]);
        }
    }

    fn seen(problems: &[Problem]) -> Vec<(&str, &str)> {
        problems
            .iter()
            .map(|p| (p.code, p.pointer.as_str()))
            .collect()
    }

    #[test]
    fn a_plugin_socket_inside_an_allowed_root_is_accepted() {
        let b = bootstrap_with_roots(&["/run/gateway-plugin"]);
        let loaded = load_snapshot(
            &b,
            &minimal(with_plugin_socket("/run/gateway-plugin/enrich.sock")),
        );
        assert!(loaded.is_ok(), "{:?}", loaded.err());
    }

    #[test]
    fn a_plugin_socket_outside_the_allowed_roots_is_refused_with_its_pointer_and_without_its_path() {
        // The default root is /etc/gateway; the socket directory is not in it.
        let Err(problems) = load_snapshot(
            &bootstrap(),
            &minimal(with_plugin_socket("/run/gateway-plugin/enrich.sock")),
        ) else {
            panic!("a socket outside every root must be refused")
        };
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
        assert!(
            problems
                .iter()
                .all(|p| !p.message.contains("gateway-plugin")),
            "a message must not name the path: {problems:?}"
        );
    }

    #[test]
    fn a_dot_dot_path_cannot_climb_out_of_a_plugin_socket_root() {
        let b = bootstrap_with_roots(&["/run/gateway-plugin"]);
        let Err(problems) = load_snapshot(
            &b,
            &minimal(with_plugin_socket(
                "/run/gateway-plugin/../gateway/other.sock",
            )),
        ) else {
            panic!("a path that leaves the root after `..` must be refused")
        };
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
    }

    #[test]
    fn each_plugin_server_is_checked_with_its_own_index() {
        let b = bootstrap_with_roots(&["/run/gateway-plugin"]);
        let bytes = minimal(|doc| {
            doc["spec"]["plugin_servers"] = json!([
                { "id": "a", "socket_path": "/run/gateway-plugin/a.sock" },
                { "id": "b", "socket_path": "/tmp/b.sock" },
            ]);
        });
        let problems = load_snapshot(&b, &bytes).err().unwrap();
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/1/socket_path")]
        );
    }

    #[test]
    fn the_nodes_own_admin_socket_is_never_a_plugin_socket() {
        // The bootstrap owns the admin socket. A snapshot that gives its own admin
        // path a different value is ignored with a warning, so the compiler's
        // ADDRESS_CONFLICT check (plugin socket against the snapshot's admin path)
        // does not see a clash with the node's real admin socket. The path policy
        // does, even though `/run` is an allowed root here.
        let b = bootstrap_with_roots(&["/run"]);
        let bytes = minimal(|doc| {
            doc["spec"]["admin"]["socket_path"] = json!("/run/elsewhere/admin.sock");
            doc["spec"]["plugin_servers"] =
                json!([{ "id": "enrich", "socket_path": "/run/gateway/admin.sock" }]);
        });
        let problems = load_snapshot(&b, &bytes).err().unwrap();
        assert_eq!(
            seen(&problems),
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
    }

    #[test]
    fn an_empty_plugin_servers_list_loads_like_no_list() {
        let bootstrap = bootstrap();
        let mut doc: serde_json::Value = serde_json::from_slice(include_bytes!(
            "../../../examples/standalone/gateway-minimal.json"
        ))
        .unwrap();
        doc["spec"]["plugin_servers"] = serde_json::json!([]);
        let loaded = load_snapshot(&bootstrap, doc.to_string().as_bytes());
        assert!(loaded.is_ok(), "{:?}", loaded.err());
    }

    #[test]
    fn the_python_example_is_confined_by_the_same_load_every_snapshot_goes_through() {
        // The first snapshot, the offline cache and every later snapshot are all
        // compiled by `load_snapshot`, so one test of it covers them. The example
        // names the socket `/run/gateway-plugin/enrich.sock` and its TLS files
        // (see `gateway-python.json`); with the default root all of them are outside.
        let python = include_bytes!("../../../examples/standalone/gateway-python.json");
        let problems = load_snapshot(&bootstrap(), python).err().unwrap();
        assert!(
            problems
                .iter()
                .any(|p| p.pointer == "/spec/plugin_servers/0/socket_path"
                    && p.code == "PATH_NOT_ALLOWED"),
            "{problems:?}"
        );
    }

    #[test]
    fn the_confinement_codes_are_permanent_so_the_distributor_does_not_retry_them() {
        // `TEMPORARY` is the set the node's startup wait and the distributor retry.
        // A refusal that no retry can change must stay out of it, otherwise a
        // canary would wait for a plugin server that is not coming.
        for code in [
            "PATH_NOT_ALLOWED",
            gateway_runtime::PLUGIN_UNAVAILABLE,
            gateway_runtime::PLUGIN_INVALID,
        ] {
            assert!(
                !gateway_distribution::client::TEMPORARY.contains(&code),
                "{code} must not be a temporary NACK code"
            );
        }
    }

    #[test]
    fn a_first_snapshot_whose_plugin_socket_is_outside_the_roots_is_nacked_and_keeps_waiting() {
        let (apply, _tx, rx) = first_apply();
        let applier = apply_on_thread(
            &apply,
            minimal(with_plugin_socket("/run/gateway-plugin/enrich.sock")),
        );
        // The refusal is immediate. Were it missing, the apply would try to connect to
        // the socket, so wait with a limit: a regression fails here instead of hanging.
        let deadline = Instant::now() + Duration::from_secs(10);
        while !applier.is_finished() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            applier.is_finished(),
            "the apply did not return: the socket path was not confined"
        );
        let ApplyOutcome::Rejected(errors) = applier.join().unwrap() else {
            panic!("a socket outside the allowed roots must be NACKed")
        };
        let seen: Vec<(&str, &str)> = errors
            .iter()
            .map(|e| (e.code.as_str(), e.pointer.as_str()))
            .collect();
        assert_eq!(
            seen,
            [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
        );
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

Check before running that `Problem` is in scope in the test module (`use super::*;` brings in whatever `managed.rs` imports; the file already uses `Problem` in `load_snapshot`). Then run the new tests and see them fail for the right reason, which is that the refusal is still there:

```bash
cargo test -p gatewayd --locked managed::tests::a_plugin_socket 2>&1 | tail -20
```

Expected: `a_plugin_socket_inside_an_allowed_root_is_accepted` fails with `PLUGIN_MANAGED_UNSUPPORTED` in the message. (The constant still exists at this point, so everything compiles.)

- [ ] **Step 2: Remove the refusal and confine the socket paths**

In `apps/gatewayd/src/managed.rs`:

1. Delete the four lines of the constant and its doc comment, and the blank line after them (lines 338 to 342 before the edit):

```rust
/// A managed node refuses plugin servers until C4d confines their
/// `socket_path` to `files.allowed_roots` (C4 spec §12, D9 B). Permanent: the
/// distributor halts the rollout instead of retrying.
pub(crate) const PLUGIN_MANAGED_UNSUPPORTED: &str = "PLUGIN_MANAGED_UNSUPPORTED";

```

2. In `load_snapshot`, delete the refusal and keep the comment that says every snapshot comes through here. Replace

```rust
    // First, cached or later: every snapshot comes through here.
    if !config.plugin_servers.is_empty() {
        return Err(vec![Problem::new(
            PLUGIN_MANAGED_UNSUPPORTED,
            "/spec/plugin_servers",
            "plugin servers are not supported in managed mode yet",
        )]);
    }
    let refused =
```

by

```rust
    // First, cached or later: every snapshot comes through here, so the plugin
    // server sockets are confined for all of them (C4 spec §12, D9).
    let refused =
```

3. In the doc comment of `snapshot_paths` replace the last sentence and add the loop. The comment becomes:

```rust
/// The node-local paths a snapshot names, absolute, with their pointers:
/// `plugin_root` resolves against the bootstrap directory (as the runtime
/// resolves it in managed mode), TLS files against the working directory
/// (as `listener_tls` and the upstream CA bundle open them), and a plugin
/// server's `socket_path` is absolute by schema, so it is taken as written.
```

and in the body, after the `for (i, backend) in spec.backends.iter().enumerate()` loop and before the final `paths` line, add:

```rust
    for (i, server) in spec.plugin_servers.iter().enumerate() {
        paths.push((
            format!("/spec/plugin_servers/{i}/socket_path"),
            PathBuf::from(&server.socket_path),
        ));
    }
```

In `crates/gateway-distribution/src/paths.rs` make the admin socket a denied file. In `for_bootstrap` replace

```rust
    /// The bootstrap's roots; the identity files, the bootstrap file and
    /// the cache directory are denied.
    pub fn for_bootstrap(bootstrap: &Bootstrap) -> Self {
        Self::new(
            bootstrap.allowed_roots.clone(),
            &[
                &bootstrap.certificate_file,
                &bootstrap.private_key_file,
                &bootstrap.ca_file,
                &bootstrap.path,
            ],
```

by

```rust
    /// The bootstrap's roots; the identity files, the bootstrap file, the
    /// node's own admin socket and the cache directory are denied. The admin
    /// socket is denied because the bootstrap owns it: a snapshot that names it
    /// as a plugin server socket would make the node call its own admin API.
    pub fn for_bootstrap(bootstrap: &Bootstrap) -> Self {
        Self::new(
            bootstrap.allowed_roots.clone(),
            &[
                &bootstrap.certificate_file,
                &bootstrap.private_key_file,
                &bootstrap.ca_file,
                &bootstrap.path,
                &bootstrap.admin_socket,
            ],
```

and in the module comment at the top of the file replace "The node identity files, the bootstrap file and the cache directory are refused even inside a root." by "The node identity files, the bootstrap file, the node's admin socket and the cache directory are refused even inside a root."

Add this test at the end of `mod tests` in the same file, so that the denial is covered where it is made (the test in `managed.rs` covers it through a whole snapshot):

```rust
    #[test]
    fn the_nodes_own_admin_socket_is_refused_inside_an_allowed_root() {
        let base = dir("admin");
        let document = serde_json::json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://cp.example:8471" },
            "identity": {
                "certificate_file": base.join("node.crt"),
                "private_key_file": base.join("node.key"),
                "ca_file": base.join("ca.pem")
            },
            "admin": { "socket_path": base.join("admin.sock") },
            "telemetry": { "metrics_address": "127.0.0.1:9090" },
            "files": { "allowed_roots": [&base] }
        });
        let Ok(bootstrap) = crate::bootstrap::parse(
            &serde_json::to_vec(&document).unwrap(),
            base.join("bootstrap.json"),
        ) else {
            panic!("the bootstrap document must parse");
        };
        let policy = PathPolicy::for_bootstrap(&bootstrap);
        assert_eq!(
            code(&policy, &base.join("admin.sock")),
            Some(PATH_NOT_ALLOWED)
        );
        assert_eq!(code(&policy, &base.join("plugins.sock")), None);
        std::fs::remove_dir_all(base).unwrap();
    }
```

- [ ] **Step 3: Run the Rust tests and the lints**

```bash
cargo fmt --all
cargo test -p gatewayd --locked managed:: 2>&1 | tail -15
cargo test -p gateway-distribution --locked 2>&1 | tail -5
cargo clippy --workspace --all-targets --locked -- -D warnings 2>&1 | tail -5
```

Expected: every `managed::` test passes (the exact count is whatever the module has, none failed), the distribution crate passes, clippy prints no warning. If `cargo fmt` rewrites the new tests, keep its output. `grep -rn PLUGIN_MANAGED_UNSUPPORTED apps crates` prints nothing.

- [ ] **Step 4: Update the control-plane tests**

In `python/control-plane/tests/test_plan.py` replace the block

```python
        # A node that refuses plugin servers in managed mode (C4) will not accept a retry: it is not temporary.
        (["PLUGIN_MANAGED_UNSUPPORTED"], "permanent"),
        (["PLUGIN_MANAGED_UNSUPPORTED", "RELOAD_BUSY"], "permanent"),
        (["PLUGIN_MANAGED_UNSUPPORTED", "RESTART_REQUIRED"], "permanent"),
```

by

```python
        # A plugin socket outside the roots, a missing plugin server and a missing plugin (C4d) will not
        # change with a retry: none is temporary, so a rollout halts instead of waiting.
        (["PATH_NOT_ALLOWED"], "permanent"),
        (["PLUGIN_UNAVAILABLE"], "permanent"),
        (["PLUGIN_INVALID"], "permanent"),
        (["PLUGIN_UNAVAILABLE", "RELOAD_BUSY"], "permanent"),
        (["PLUGIN_INVALID", "RESTART_REQUIRED"], "permanent"),
```

and replace the test `test_the_managed_plugin_refusal_is_not_a_temporary_code` by

```python
def test_the_plugin_confinement_and_handshake_codes_are_not_temporary_codes() -> None:
    for code in ("PATH_NOT_ALLOWED", "PLUGIN_UNAVAILABLE", "PLUGIN_INVALID"):
        assert code not in plan.TEMPORARY_CODES
```

Run: `python/control-plane/.venv/bin/python -m pytest python/control-plane/tests/test_plan.py -q`. Expected: all pass.

In `tests/integration/test_distribution.py` replace the whole test `test_a_managed_snapshot_with_plugin_servers_is_refused_until_the_managed_profile_exists` (docstring and body, as read in the repository at lines 162 to 184) by:

```python
def test_a_managed_snapshot_naming_a_plugin_socket_outside_the_allowed_roots_is_refused(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    """C4d: a managed node accepts plugin servers, but only a socket inside `files.allowed_roots`
    (the default root is the bootstrap file's directory, which does not hold `/run/gateway-plugin`).
    The node lists `python_plugins`, so the control plane distributes the document, and the node
    answers with a permanent NACK at the socket's pointer without calling the socket."""
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["spec"]["plugin_servers"] = [{"id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock"}]
    cp.publish(set_id, config)
    wait_for(lambda: (cp.node(set_id, "edge-1")["last_result"] or {}).get("status") == "nack", 15, "the NACK")
    error = cp.node(set_id, "edge-1")["last_result"]["errors"][0]
    assert (error["code"], error["pointer"]) == ("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")
    assert "/run/gateway-plugin" not in json.dumps(cp.node(set_id, "edge-1")["last_result"])
    assert node.proc.poll() is None
    # The node keeps waiting for a usable snapshot.
    assert node.request("GET", "/health/ready")[1]["reasons"] == ["no_snapshot"]
```

`json` is already imported at the top of that file (line 7). The end-to-end run needs PostgreSQL 17 and a release build, as in the README ("managed-mode end-to-end files"):

```bash
cargo build --release --locked -p gatewayd
PG_BIN="$(brew --prefix postgresql@17)/bin" GATEWAYD_BIN="$PWD/target/release/gatewayd" \
  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py -k "plugin_socket"
```

Expected: `1 passed`. (On Linux set `PG_BIN` to the PostgreSQL 17 `bin` directory instead; the CI job sets `GATEWAY_CONTROL_TEST_DSN`.) If PostgreSQL is not available on the machine, say so in the task report: CI runs this file.

- [ ] **Step 5: Update the bootstrap schema description and the documents this task makes false**

In `contracts/config/managed-bootstrap-v1alpha1.schema.json` the description of `files.allowed_roots` becomes (one line, same property):

```json
          "description": "Directories that snapshot paths (listener and upstream TLS files, plugin_root, plugin server socket_path) must lie in, as written and after resolving symlinks. Default: the bootstrap file's directory. The identity files, the bootstrap file, the node's admin socket and the cache directory are refused even inside a root."
```

Check the schema still parses and any test that reads it passes: `python3 -c "import json; json.load(open('contracts/config/managed-bootstrap-v1alpha1.schema.json'))"` and `cargo test -p gateway-distribution --locked bootstrap`.

`docs/OPERATIONS.md` (English), exact edits:

1. Line 20 (the Python plugins bullet): delete the sentence `A managed snapshot with a non-empty `plugin_servers` is refused with `PLUGIN_MANAGED_UNSUPPORTED` (pointer `/spec/plugin_servers`) until the managed profile (C4d) exists. ` (with the space after the full stop) and nothing else in that line. Then, at the end of the bullet's first sentence group, nothing is added: the managed text lives in the managed section below.
2. Line 29: replace `, so a node that is not older than C4b receives such a document, and answers it with `PLUGIN_MANAGED_UNSUPPORTED` until C4d.` by `, so a node that is not older than C4b receives such a document. A managed node accepts it when every plugin server socket lies inside its `files.allowed_roots` (see the Python plugin servers bullet below).`
3. Line 384 (the list of NACK codes, the `paths` item): replace `` `PATH_NOT_ALLOWED`, one per certificate, key, CA or `plugin_root` path outside `files.allowed_roots`, with its pointer; `` by `` `PATH_NOT_ALLOWED`, one per certificate, key, CA, `plugin_root` or plugin server `socket_path` path outside `files.allowed_roots`, with its pointer; ``. The `apply` item below it already covers `PLUGIN_UNAVAILABLE` and `PLUGIN_INVALID` ("the configuration's own problems, with the codes and pointers that `gatewayd check` and a reload report").
4. Line 400 (Allowed roots): after `and each backend's `tls/ca_file`` insert `, and each plugin server's `socket_path` (`/spec/plugin_servers/N/socket_path`)`; after `The identity files, the bootstrap file` insert `, the node's admin socket`; and at the end of the line replace `name the directories that hold the certificates, keys and plugins instead.` by `name the directories that hold the certificates, keys and plugins instead, and add the plugin server's socket directory (`/run/gateway-plugin`) when snapshots name a plugin server.`
5. Line 412: replace the whole bullet by:

```markdown
- **Python plugin servers.** A managed node calls plugin servers like a standalone one. The server definitions and the bindings are ordinary snapshot content; the plugin code and the server's `server.json` are never distributed (install them on the node, see [Python plugins](runbooks/python-plugins.md#8-managed-nodes)). Each `plugin_servers[].socket_path` must lie inside `files.allowed_roots`: the default root, the bootstrap file's directory, does not hold `/run/gateway-plugin`, so add it to the bootstrap (`"files": {"allowed_roots": ["/run/gateway-plugin", ...]}`) and restart the node. A socket outside every root is NACKed `PATH_NOT_ALLOWED` at `/spec/plugin_servers/N/socket_path`; the node's own admin socket is refused even inside a root. The handshake runs while the snapshot is prepared, for the first snapshot, the cached one and every later one: a fail-closed entry whose server is unreachable is NACKed `PLUGIN_UNAVAILABLE`, and a server that lacks the plugin or the hook is NACKed `PLUGIN_INVALID`. All three codes are permanent, so a rollout whose canary lacks the plugin server halts, and the node keeps serving its previous snapshot. A server that is down at a later snapshot is not asked again when its definition did not change. A node that restarts with the control plane down applies its cache; when the plugin server is down at that moment the cached apply fails (`cache_apply_failed`, error code `PLUGIN_UNAVAILABLE`), the node keeps waiting, and a SIGHUP applies the cache once the plugin server is back. A stale node answers 503 `config_stale` before any plugin call, and a control-plane outage or a plugin server outage does not change the other.
```

   (The anchor `#8-managed-nodes` is the new section of the runbook created in Task 4; until then the link is dangling, which a link check in the repository does not catch because the runbook edit lands in the same branch. Task 4 checks it.)
6. Line 509 (the security bullet about local file paths): replace `A snapshot names local file paths: listener certificate and key files, a backend `ca_file`, and `plugin_root`, whose Lua code then runs.` by `A snapshot names local file paths: listener certificate and key files, a backend `ca_file`, `plugin_root`, whose Lua code then runs, and the Unix socket of each plugin server, whose Python plugins then see request headers.`; the rest of the line is unchanged.

`docs/runbooks/managed.md` (English): line 62, in the `files.allowed_roots` bullet, replace `confines every certificate, key, CA and `plugin_root` path a published document may name. The identity files, the bootstrap file and the cache directory are refused even inside a root.` by `confines every certificate, key, CA, `plugin_root` and plugin server socket path a published document may name. The identity files, the bootstrap file, the node's admin socket and the cache directory are refused even inside a root.`; and line 277 (troubleshooting row `NACK PATH_NOT_ALLOWED`): after `Move the file under a root in `files.allowed_roots`, or add the directory to the bootstrap and restart.` insert ` For a plugin socket (`/spec/plugin_servers/N/socket_path`) add `/run/gateway-plugin`.`.

`README.md` line 180 (the Python plugin servers row): replace `; the managed profile is C4d: a managed snapshot with `plugin_servers` is NACKed `PLUGIN_MANAGED_UNSUPPORTED` until then. See [Python plugins](docs/OPERATIONS.md) | Implemented (C4b client, C4c server and SDK); managed profile (C4d) not yet |` by `; a managed node accepts plugin servers whose sockets lie inside `files.allowed_roots` (`PATH_NOT_ALLOWED` otherwise). See [Python plugins](docs/OPERATIONS.md) | Implemented (C4b client, C4c server and SDK, C4d managed profile); latency profile and Linux evidence in progress |`.

Verify no stale text is left:

```bash
grep -rIn 'PLUGIN_MANAGED_UNSUPPORTED' apps crates python tests contracts docs/OPERATIONS.md docs/runbooks README.md deploy
```

Expected: no output. (`docs/design/plans/`, `docs/DOCUMENTATION_CHANGELOG.md` and the specs keep it as history.)

- [ ] **Step 6: Commit**

```bash
git add apps/gatewayd/src/managed.rs crates/gateway-distribution/src/paths.rs contracts/config/managed-bootstrap-v1alpha1.schema.json \
  python/control-plane/tests/test_plan.py tests/integration/test_distribution.py docs/OPERATIONS.md docs/runbooks/managed.md README.md
git commit -m "feat(managed): accept plugin servers and confine their sockets to the allowed roots"
```

---
### Task 2: Managed end-to-end scenarios and their CI wiring

**Files:**
- Create: `tests/integration/test_python_plugin_managed.py`
- Modify: `.github/workflows/control-plane.yml`, `.github/workflows/rust.yml`, `.github/workflows/package.yml`
- Modify: `README.md` (lines 286 and 292), `python/control-plane/README.md` (line 585)

**Interfaces:**
- Consumes (all exist today): from `tests/integration`: `control_plane.{ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for}`, `managed_cache.{Plane, apply, nodes, plane, served_and_cached, set_contact}`, `fake_control_plane.pb`, `fake_node.{FakeNode, hello}`, `pgcluster.{PgServer, postgres_17}`, `pki.TestCa`, `plugin_servers.FakePlugin`, `real_plugin_server.RealPlugin`, `test_python_plugin.{SET_TIER, python_plugin, upstream_values, with_python}`, `test_rollout.{ack, published, register, rollout, set_policy, state}`, `upstreams.free_port`, and from `conftest.py` the fixtures `ca`, `echo` and the function `backend`. Task 1's node behaviour.
- Produces: twelve tests, in three groups (accepted and refused snapshots, the staleness gate with restarts and outages including the canary test, one rollout on the real control plane). A new file that runs only in `control-plane.yml`.

The scenarios map to spec section 15, "Managed (C4d)", and to the plan's decisions:

| Spec item | Test |
|---|---|
| Node and control plane agree on the capability | not new: `python/control-plane/tests/test_distributor.py::test_a_node_without_python_plugins_is_incompatible_with_a_python_document`, `::test_a_node_with_python_plugins_gets_a_python_document_that_needs_no_lua` and `python/control-plane/tests/test_outbox_consumer.py` (the `required_capabilities` cases); Step 3 runs them |
| `PATH_NOT_ALLOWED` for a socket outside `allowed_roots` | `test_a_socket_outside_the_allowed_roots_is_refused_without_touching_the_server` (fake plane) and, for the real control plane, Task 1's `test_distribution.py` test |
| Canary NACK on a missing plugin halts the rollout | `test_a_canary_whose_plugin_server_lacks_the_plugin_halts_the_rollout` (real control plane and PostgreSQL) |
| Control-plane outage does not change plugin behaviour | `test_a_control_plane_outage_leaves_the_plugin_path_alone` |
| Plugin outage does not touch the control-plane stream or readiness | `test_a_plugin_server_outage_leaves_the_control_plane_stream_and_readiness_alone` |
| Closed staleness gate means no plugin call | `test_a_stale_node_calls_no_plugin` (the fake records zero `execute` events) |
| Offline restart with the server down, then up (decision P2) | `test_an_offline_restart_waits_for_the_plugin_server_and_serves_from_the_cache_once_it_is_back` |
| D7 on the first and on a later snapshot | `test_the_first_snapshot_binding_a_missing_plugin_...`, `test_a_later_snapshot_binding_a_missing_plugin_...`, `test_an_unreachable_server_refuses_...`, `test_an_unchanged_server_is_not_asked_again_...` |
| The real server end to end | `test_a_managed_node_calls_the_real_plugin_server_a_snapshot_names` |
| FR-18 and the C4 secrecy rule: a plugin config value reaches the plugin and no other surface (status, metrics, access and operational log, NACK reason), on the accepted, `PLUGIN_INVALID` and `cache_apply_failed` paths | `test_no_surface_of_a_managed_node_carries_a_value_from_a_plugin_config` |

- [ ] **Step 1: Create `tests/integration/test_python_plugin_managed.py`**

The file parses (`python3 -m py_compile`) but has not been run: it needs a release build and PostgreSQL 17, which Step 2 provides. Create it exactly as follows.

```python
"""Python plugin servers on a managed node (C4 spec sections 12 and 15, "Managed (C4d)").

Node-side behaviour runs a real `gatewayd --managed` against the fake control plane of
`fake_control_plane.py` and a plugin server (the fake of `plugin_servers.py`, or the real server of
`real_plugin_server.py`); the rollout test uses the real control plane and PostgreSQL 17. The socket of a
plugin server must lie inside the node's `files.allowed_roots`, so every node here lists the directory of
its plugin server in the bootstrap file.

Runs in the control-plane venv (control-plane.yml); rust.yml and package.yml ignore it."""

from __future__ import annotations

import json
import signal
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import managed_cache
from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import pb
from fake_node import FakeNode, hello
from managed_cache import Plane, apply, nodes, plane, served_and_cached
from pgcluster import PgServer, postgres_17
from pki import TestCa
from plugin_servers import FakePlugin
from real_plugin_server import RealPlugin
from test_python_plugin import CANARY, SET_TIER, python_plugin, upstream_values, with_python
from test_rollout import ack, published, register, rollout, set_policy, state
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
REQUIRED = ("routing", "managed", "python_plugins")
HOST = {"host": "api.localhost"}
LIMIT = 1800


# ---- fixtures and helpers ------------------------------------------------------------------------


@pytest.fixture
def fake() -> Iterator[Callable[..., FakePlugin]]:
    started: list[FakePlugin] = []

    def make(**kwargs: Any) -> FakePlugin:
        plugin = FakePlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


@pytest.fixture
def real() -> Iterator[Callable[..., RealPlugin]]:
    started: list[RealPlugin] = []

    def make(**kwargs: Any) -> RealPlugin:
        plugin = RealPlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def fake_nodes(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
    opened: list[FakeNode] = []

    def connect(node_id: str) -> FakeNode:
        cert = ca.issue_client(f"{node_id}-{len(opened)}", [f"zaaf://node/{node_id}"])
        node = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello(node_id))
        opened.append(node)
        return node

    yield connect
    for node in opened:
        node.close()


def start_node(ca: TestCa, port: int, roots: list[str], node_id: str = "edge-1") -> ManagedNode:
    """A managed node whose bootstrap lists `roots` besides its own directory, the test CA and `plugins/`."""
    node = ManagedNode(ca, node_id, port, start=False)
    node.edit_bootstrap(lambda doc: doc["files"]["allowed_roots"].extend(roots))
    node.start()
    return node


def plugin_config(node: ManagedNode, port: int, upstream: str, socket_path: str, plugins: list[dict] | None = None, **server_extra: Any) -> dict:
    """A servable document for `node`: `/api` bound to the plugins of `with_python`, `/plain` unbound."""
    config = document(port, node.socket, [backend("echo-a", upstream)])
    return with_python(config, socket_path, plugins, **server_extra)


def payload(config: dict) -> bytes:
    return json.dumps(config).encode()


def errors(result: Any) -> list[tuple[str, str]]:
    return [(e.code, e.pointer) for e in result.errors]


def get(port: int, path: str = "/api/x", **headers: str) -> httpx.Response:
    return httpx.get(f"http://127.0.0.1:{port}{path}", headers={**HOST, **headers}, timeout=10)


# ---- accepted and refused snapshots ----------------------------------------------------------------


def test_a_managed_node_calls_the_real_plugin_server_a_snapshot_names(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, real: Callable[..., RealPlugin]
) -> None:
    plugin = real()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    stamp = python_plugin("stamp", plugin="add-header", config={"value": "managed"}, input_headers=[], owned_headers=["x-gateway"])
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket, [stamp])
    assert plane().hello().node_id == "edge-1"
    result = apply(plane(), payload(config), 1, required=REQUIRED)
    assert result.status == ACK, errors(result)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    response = get(port, **{"x-gateway": "spoofed"})
    assert response.status_code == 200
    assert upstream_values(response, "x-gateway") == ["managed"]
    [row] = node.status()["python_plugins"]
    assert (row["id"], row["state"], row["circuit"]) == ("enrich", "connected", "closed")
    assert plugin.socket not in json.dumps(node.status()), "the status names no socket path"
    assert 'gatewayd_plugin_server_up{server="enrich"} 1' in node.metrics()


def test_a_socket_outside_the_allowed_roots_is_refused_without_touching_the_server(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    node = start_node(ca, plane.port, [])  # the directory of the plugin server is not a root
    nodes.append(node)
    config = plugin_config(node, free_port(), echo("echo-a").address, plugin.socket)
    assert plane().hello().node_id == "edge-1"
    result = apply(plane(), payload(config), 1, required=REQUIRED)
    assert result.status == NACK
    assert errors(result) == [("PATH_NOT_ALLOWED", "/spec/plugin_servers/0/socket_path")]
    assert plugin.socket not in result.errors[0].message, "a refusal never names the path"
    assert [e for e in plugin.drain() if e["event"] in ("describe", "execute")] == [], "the server was never asked"
    assert node.proc.poll() is None
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})


def test_the_first_snapshot_binding_a_missing_plugin_is_refused_and_the_node_keeps_waiting(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake(plugins=("other",))
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    result = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED)
    assert (result.status, errors(result)) == (NACK, [("PLUGIN_INVALID", "/spec/plugins/0/plugin")])
    assert node.proc.poll() is None
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    fixed = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", plugin="other")])
    assert apply(plane(), payload(fixed), 2, required=REQUIRED).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")


def test_an_unreachable_server_refuses_a_fail_closed_snapshot_and_only_warns_for_a_fail_open_one(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.kill()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    closed = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED)
    assert (closed.status, errors(closed)) == (NACK, [("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")])
    assert plugin.socket not in closed.errors[0].message
    optional = [python_plugin("p", failure_mode="open")]
    opened = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket, optional)), 2, required=REQUIRED)
    assert opened.status == ACK, errors(opened)
    wait_for(lambda: node.events("plugin_server_unverified"), 10, "the unverified warning")
    response = get(port, **{"x-tier": "admin"})
    assert response.status_code == 200
    assert upstream_values(response, "x-tier") == [], "the owned header never survives a bypass"


def test_a_later_snapshot_binding_a_missing_plugin_keeps_the_active_generation(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    assert apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    generation = node.status()["generation"]
    ghost = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", plugin="ghost")])
    result = apply(plane(), payload(ghost), 2, required=REQUIRED)
    assert (result.status, errors(result)) == (NACK, [("PLUGIN_INVALID", "/spec/plugins/0/plugin")])
    assert node.status()["generation"] == generation
    assert upstream_values(get(port), "x-tier") == ["gold"], "generation 1 still serves, through the plugin"


def test_an_unchanged_server_is_not_asked_again_and_may_be_down_at_the_next_snapshot(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"
    assert apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket)), 1, required=REQUIRED).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    plugin.drain()
    slower = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", deadline_ms=300)])
    assert apply(plane(), payload(slower), 2, required=REQUIRED).status == ACK
    assert [e for e in plugin.drain() if e["event"] == "describe"] == [], "a deadline change needs no new handshake"
    plugin.kill()
    slowest = plugin_config(node, port, upstream, plugin.socket, [python_plugin("p", deadline_ms=400)])
    result = apply(plane(), payload(slowest), 3, required=REQUIRED)
    assert result.status == ACK, errors(result)  # D7: the server is down, its definition did not change


# ---- the staleness gate, restarts and outages ------------------------------------------------------


def test_a_stale_node_calls_no_plugin(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    """Row 1a of the request order: the gate closes before any plugin work, so the fake sees no call."""
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), max_stale_seconds=LIMIT, required=REQUIRED)
    node.stop()
    plane.down()
    managed_cache.set_contact(node.cache_dir, LIMIT - 20)  # stale 20 s after the start: room for a slow runner
    node.start()
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert upstream_values(get(port), "x-tier") == ["gold"], "fresh: the plugin runs"
    wait_for(lambda: get(port).status_code == 503, 40, "config_stale")
    plugin.drain()
    for _ in range(5):
        response = get(port)
        assert (response.status_code, response.json()["code"]) == (503, "config_stale")
    assert [e for e in plugin.drain() if e["event"] == "execute"] == [], "a stale node never calls the plugin"


def test_an_offline_restart_waits_for_the_plugin_server_and_serves_from_the_cache_once_it_is_back(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    """C3b's cache path runs the same handshake as any snapshot. A server that is down at that moment is
    not an exit: the node logs `cache_apply_failed`, keeps waiting and applies the cache on SIGHUP."""
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), required=REQUIRED)
    node.stop()
    plane.down()
    plugin.kill()
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 30, "cache_apply_failed")
    assert node.events("cache_apply_failed")[-1]["error_codes"] == ["PLUGIN_UNAVAILABLE"]
    assert node.proc.poll() is None, "the node waits; it does not exit"
    assert node.ready()[0] == 503
    plugin.restart()
    plugin.command(f"mutate {SET_TIER}")
    node.signal(signal.SIGHUP)
    wait_for(lambda: node.ready()[0] == 200, 30, "ready from the cache after SIGHUP")
    assert upstream_values(get(port), "x-tier") == ["gold"]


def test_a_control_plane_outage_leaves_the_plugin_path_alone(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    plugin.command(f"mutate {SET_TIER}")
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), required=REQUIRED)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    plane.down()
    wait_for(lambda: "gatewayd_managed_connected 0" in node.metrics(), 60, "disconnected")
    plugin.drain()
    assert upstream_values(get(port), "x-tier") == ["gold"]
    plugin.wait_event("execute", 5)
    assert 'gatewayd_plugin_server_up{server="enrich"} 1' in node.metrics()
    assert node.ready()[0] == 200


def test_a_plugin_server_outage_leaves_the_control_plane_stream_and_readiness_alone(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port = free_port()
    config = plugin_config(node, port, echo("echo-a").address, plugin.socket)
    served_and_cached(node, plane, payload(config), required=REQUIRED)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    plugin.kill()
    wait_for(lambda: get(port).status_code == 503, 10, "the fail-closed route refuses")
    assert get(port, "/plain/x").status_code == 200, "a route without a binding is unaffected"
    assert "gatewayd_managed_connected 1" in node.metrics()
    assert node.ready()[0] == 200


def test_no_surface_of_a_managed_node_carries_a_value_from_a_plugin_config(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, real: Callable[..., RealPlugin]
) -> None:
    """A plugin config is operator data and may be sensitive. Whether the snapshot is accepted, refused with
    PLUGIN_INVALID, or fails to apply from the cache, the value reaches the plugin and nothing else: not the
    node's status, its metrics, its access and operational log, nor the reason of a NACK."""
    plugin = real()
    node = start_node(ca, plane.port, [plugin.directory])
    nodes.append(node)
    port, upstream = free_port(), echo("echo-a").address
    assert plane().hello().node_id == "edge-1"

    def stamp(value: str) -> list[dict]:
        return [python_plugin("stamp", plugin="add-header", config={"value": value}, input_headers=[], owned_headers=["x-gateway"])]

    def surfaces() -> str:
        return node.log_path.read_text() + node.metrics() + json.dumps(node.status())

    # Refused: the value is longer than the plugin's schema allows (128), the case where a schema message would quote it.
    refused = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket, stamp(CANARY * 8))), 1, required=REQUIRED)
    assert (refused.status, [e.code for e in refused.errors]) == (NACK, ["PLUGIN_INVALID"])
    assert CANARY not in " ".join(e.message + e.pointer for e in refused.errors), "the reason of a NACK never quotes the value"
    assert CANARY not in surfaces()

    # Accepted: the value goes to the upstream header the plugin sets, and to no gateway surface.
    accepted = apply(plane(), payload(plugin_config(node, port, upstream, plugin.socket, stamp(CANARY))), 2, required=REQUIRED)
    assert accepted.status == ACK, errors(accepted)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    response = get(port)
    assert upstream_values(response, "x-gateway") == [CANARY], "the plugin did receive its config"
    assert CANARY not in surfaces()

    # Failed from the cache: the server is down when the node restarts without a control plane.
    wait_for(lambda: (node.cache_dir / managed_cache.SNAPSHOT).exists(), 10, "snapshot.v1")
    node.stop()
    plane.down()
    plugin.kill()
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 30, "cache_apply_failed")
    assert CANARY not in surfaces()


# ---- rollout (real control plane) -------------------------------------------------------------------


def test_a_canary_whose_plugin_server_lacks_the_plugin_halts_the_rollout(
    cp: ControlPlane, ca: TestCa, fake_nodes: Callable[..., FakeNode], echo: Any, fake: Callable[..., FakePlugin]
) -> None:
    plugin = fake()  # serves the plugin "enrich" only
    set_id = cp.create_set("plugins")
    register(cp, "edge-c", set_id, canary=True)
    register(cp, "edge-1", set_id)
    set_policy(cp, set_id, 0)
    canary = start_node(ca, cp.port, [plugin.directory], node_id="edge-c")
    try:
        default = fake_nodes("edge-1")
        wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
        port, upstream = free_port(), echo("echo-a").address
        published(cp, set_id, document(port, canary.socket, [backend("echo-a", upstream)]))
        ack(default, "edge-1")
        wait_for(lambda: cp.node(set_id, "edge-c")["converged"], 15, "generation 1 on the canary")
        set_policy(cp, set_id, 3)
        ghost = plugin_config(canary, port, upstream, plugin.socket, [python_plugin("p", plugin="ghost")])
        rollout_id = published(cp, set_id, ghost)["rollout"]["id"]
        wait_for(lambda: state(cp, set_id, rollout_id) == "halted", 15, "the halt")
        detail = rollout(cp, set_id, rollout_id)
        assert detail["halt_reason"] == [{"node_id": "edge-c", "code": "PLUGIN_INVALID", "pointer": "/spec/plugins/0/plugin"}]
        assert get(port).status_code == 200, "the canary keeps serving generation 1"
        item = cp.node(set_id, "edge-1")
        assert item["active"] is None or item["active"]["generation"] == 1, "the default cohort never received generation 2"
    finally:
        canary.stop()
```

- [ ] **Step 2: Run the file**

It needs a release build, PostgreSQL 17 and the control-plane virtualenv with the integration lock installed, exactly as the README describes for the other managed-mode files:

```bash
cargo build --release --locked -p gatewayd
python/control-plane/.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
PG_BIN="$(brew --prefix postgresql@17)/bin" GATEWAYD_BIN="$PWD/target/release/gatewayd" \
  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_python_plugin_managed.py
```

Expected: `12 passed`. Because the file has not been run before, a failure has three possible causes, in this order of likelihood: a helper whose name or signature differs from what the file assumes (fix the test, and keep the scenario it describes), a timing limit that is too tight on a slow machine (raise the `wait_for` limit, not the product), or a real defect in the node (stop and report it to the reviewer; do not weaken the assertion). Two assertions deserve a look if they fail:

- `test_an_offline_restart_waits_...` asserts `error_codes == ["PLUGIN_UNAVAILABLE"]` and that the node does not exit. That is the implemented behaviour and decision P2; if the node exits instead, that is a defect or a change since this plan was written, and the spec amendment of Task 6 must follow what the node does.
- `test_no_surface_of_a_managed_node_carries_a_value_from_a_plugin_config` asserts that the NACK for a too-long value is `PLUGIN_INVALID`. If the node refuses the value earlier with another code, keep the canary assertions and change only the expected code after reading the NACK; if the canary shows up in any surface, that is a product defect: stop and report it.
- `test_a_canary_whose_plugin_server_lacks_the_plugin_halts_the_rollout` asserts `halt_reason == [{"node_id": "edge-c", "code": "PLUGIN_INVALID", "pointer": "/spec/plugins/0/plugin"}]`. If the control plane renders `halt_reason` with other keys, change the expected value to what `GET /v1/sets/{id}/rollouts/{id}` returns, after checking in `python/control-plane/src/gateway_control` that the codes and pointers are copied from the node's NACK.

- [ ] **Step 3: Run the capability tests that are not new**

```bash
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests/test_distributor.py python/control-plane/tests/test_outbox_consumer.py python/control-plane/tests/test_plan.py
```

Expected: all pass (these files need PostgreSQL for the distributor tests; the venv README says how it is found).

- [ ] **Step 4: Wire the file into CI**

The file runs only where PostgreSQL and the control plane exist. In `.github/workflows/control-plane.yml`:

1. In both `paths:` lists (the `push` one and the `pull_request` one) add, after the line `- "tests/integration/**"`, the two lines
   ```yaml
      - "python/plugin-server/**"
      - "plugins/python/**"
   ```
   (six spaces, as the neighbouring lines have). The file uses the real plugin server and the reference plugins, and until now a change to either did not start this job.
2. In the step `End-to-end managed-mode tests`, change the pytest command to
   ```yaml
          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
            tests/integration/test_rollout.py tests/integration/test_cp_outage.py tests/integration/test_secret_bootstrap.py \
            tests/integration/test_python_plugin_managed.py
   ```
   (ten and twelve spaces, as in the file today).

In `.github/workflows/rust.yml` (line 115) and `.github/workflows/package.yml` (line 121) the last `--ignore` line is `--ignore=tests/integration/test_secret_bootstrap.py`; change each to `--ignore=tests/integration/test_secret_bootstrap.py --ignore=tests/integration/test_python_plugin_managed.py`. Keep the line continuation exactly as the neighbouring lines have it.

In `README.md` line 286 add `` `test_python_plugin_managed.py` `` after `` `test_secret_bootstrap.py` `` inside the parentheses (with a comma), and on line 292 and in `python/control-plane/README.md` line 585 append ` tests/integration/test_python_plugin_managed.py` after `tests/integration/test_secret_bootstrap.py` (these are continuation lines of a shell command: keep the existing backslashes, and make the last line end without one).

Check the workflow files are still valid YAML: `python3 -c "import yaml,sys; [yaml.safe_load(open(f)) for f in sys.argv[1:]]" .github/workflows/control-plane.yml .github/workflows/rust.yml .github/workflows/package.yml` (if PyYAML is not installed, `python/control-plane/.venv/bin/python` has it or use `ruby -ryaml -e 'ARGV.each { |f| YAML.load_file(f) }' ...`). Expected: no output.

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_python_plugin_managed.py .github/workflows/control-plane.yml .github/workflows/rust.yml .github/workflows/package.yml README.md python/control-plane/README.md
git commit -m "test(managed): end-to-end scenarios for plugin servers on a managed node"
```

---
### Task 3: Installer, units and packaging for a managed node with the plugin server

After this task `install.sh --managed --with-python-plugins` installs everything a managed node needs from the host side: the plugin unit, the plugin virtualenv and check, and a drop-in that makes `gatewayd-managed.service` join the plugin group and start after the plugin server. It does not edit the bootstrap file (the operator owns it) and says so. `uninstall.sh` learns the managed unit, which it never knew.

**Files:**
- Create: `deploy/vm/gatewayd-managed.service.d/python-plugins.conf`
- Modify: `deploy/vm/install.sh`, `deploy/vm/uninstall.sh`, `deploy/vm/gateway-plugin.service`, `deploy/package.sh`
- Modify: `deploy/tests/install-managed-dryrun.sh`
- Modify: `python/plugin-server/tests/test_unit_files.py`, `python/plugin-server/tests/test_install.py`

**Interfaces:**
- Consumes: the existing installer sections (user and group creation, virtualenv build and stamp, the plugin check before `current` moves, `PLUGIN_UNIT`, `PLUGIN_DROPIN_DIR`, the `failed` handling of the standalone branch), the dry-run test's helpers `run`, `called`, `fail`, `$sb`, `$release`, `$CALLS`, `STUB_MANAGED_ENABLED` and `STUB_RESTART_FAIL`.
- Produces: the installer and the dry-run behaviour listed here; the drop-in file with the path `deploy/vm/gatewayd-managed.service.d/python-plugins.conf` (shipped in the tarball, installed to `/etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf`); `RuntimeDirectoryPreserve=yes` in `gateway-plugin.service`; `uninstall.sh` removing `gatewayd-managed.service`, that drop-in and `/run/gateway-plugin`; the installer creating `/run/gateway-plugin` for a managed node (decision P18).

Behaviour of the installer on a managed node (exact, so the dry-run test can check it):

| Case | Result |
|---|---|
| `--managed --with-python-plugins` on a clean host | The managed unit, the plugin unit and the managed drop-in are installed; `/run/gateway-plugin` is created (0750, `gateway-plugin:gateway-plugin`) before the bootstrap check; `gateway-plugin.service` is enabled and restarted first; the managed unit is restarted only when it is already enabled; `gatewayd.service` and its drop-in are never touched; the plugin check runs against the new release before `current` moves; a hint about `files.allowed_roots` is printed unless the bootstrap file already lists `/run/gateway-plugin` |
| A bootstrap file that already lists `/run/gateway-plugin` and a host where the directory does not exist (first install over a leftover bootstrap, `--no-start`, a reinstall after an uninstall) | The directory is created before `check --managed`, so the check passes and `current` moves; no hint is printed (decision P18) |
| `--with-python-plugins` on a standalone node | The installer does not create `/run/gateway-plugin`: the unit does, and a standalone node checks no allowed roots |
| Upgrade of a managed node that has the plugin unit | Same, without the flag (the existing rule: an existing `gateway-plugin.service` means `with_python=1`); the plugin server restarts before the managed unit |
| Restart of the plugin server fails | Reported (`gateway-plugin.service failed to restart`), the managed unit is still restarted, the exit status is 1 |
| Restart of the managed unit fails | Reported, exit 1 |
| `--no-start` | Units and drop-in installed, nothing restarted |
| Release without the managed drop-in | Exit 3 before anything is touched, the message names the file |

- [ ] **Step 1: Write the failing tests**

`python/plugin-server/tests/test_unit_files.py`: in the dictionary `single` of `test_the_plugin_unit_has_the_hardening_of_the_spec`, add after the line `"RuntimeDirectoryMode": "0750",` the line

```python
        "RuntimeDirectoryPreserve": "yes",
```

and append these two tests at the end of the file:

```python
def test_the_managed_drop_in_is_the_standalone_one_for_the_managed_unit() -> None:
    managed = parse(VM / "gatewayd-managed.service.d" / "python-plugins.conf")
    standalone = parse(VM / "gatewayd.service.d" / "python-plugins.conf")
    assert managed == standalone
    assert "Requires" not in managed["Unit"]


def test_the_managed_unit_itself_never_names_the_plugin_unit() -> None:
    # The coupling lives in the drop-in only, so a node installed without the plugin server is unchanged.
    text = (VM / "gatewayd-managed.service").read_text()
    assert "gateway-plugin" not in text
```

`python/plugin-server/tests/test_install.py`:

1. In `test_the_install_dry_run_passes`, replace the last scenario line `"== --managed with --with-python-plugins is refused (exit 2)",` by these six lines (they are the headings that the dry-run script of Step 3 prints):

```python
        "== --managed --with-python-plugins: plugin unit, plugin check and the drop-in of the managed unit; no standalone unit",
        "== a bootstrap file that lists the plugin socket directory is checked after the installer created it; no hint then",
        "== managed upgrade with the plugin server: the plugin server is restarted before the managed unit",
        "== a failed plugin server restart does not skip the managed restart; both are reported and the exit is non-zero",
        "== --managed --with-python-plugins --no-start: units and drop-in installed, nothing restarted",
        "== a managed tarball without the managed drop-in stops the install (exit 3)",
```


2. In `_uninstall`, replace the two lines that create the directory and the units

```python
    (tmp_path / "units" / "gatewayd.service.d").mkdir(parents=True)
    for unit in ("gatewayd.service", "gateway-plugin.service", "gatewayd.service.d/python-plugins.conf"):
```

by

```python
    (tmp_path / "units" / "gatewayd.service.d").mkdir(parents=True)
    (tmp_path / "units" / "gatewayd-managed.service.d").mkdir()
    for unit in (
        "gatewayd.service",
        "gateway-plugin.service",
        "gatewayd.service.d/python-plugins.conf",
        "gatewayd-managed.service",
        "gatewayd-managed.service.d/python-plugins.conf",
    ):
```

and after `(tmp_path / "units" / "gatewayd.service.d" / "operator.conf").write_text("x\n")` (inside `if extra_dropin:`) add `(tmp_path / "units" / "gatewayd-managed.service.d" / "operator.conf").write_text("x\n")`.

3. In `test_uninstall_removes_the_units_and_keeps_configuration_and_users` add, after the `gatewayd.service.d` assertion:

```python
    assert not (units / "gatewayd-managed.service").exists()
    assert not (units / "gatewayd-managed.service.d").exists()
    assert "systemctl disable --now gatewayd-managed.service" in calls
```

4. In `test_uninstall_purge_keeps_a_drop_in_it_did_not_install` add at the end:

```python
    managed = tmp_path / "units" / "gatewayd-managed.service.d"
    assert not (managed / "python-plugins.conf").exists()
    assert (managed / "operator.conf").exists()
```

5. In `_uninstall`, add `.replace("/run/gateway-plugin", f"{tmp_path}/run-plugin")` to the chain of replacements, extend the assertion to `assert "/run/gateway-plugin" not in script and "/etc/gateway" not in script and "/opt/zaaf-gracia" not in script`, and create the kept socket directory next to the others with `(tmp_path / "run-plugin").mkdir()`. In `test_uninstall_removes_the_units_and_keeps_configuration_and_users` add `assert not (tmp_path / "run-plugin").exists()` (the directory is kept by `RuntimeDirectoryPreserve=yes` after a stop, so only the uninstall removes it).

6. In `test_package_stages_the_plugin_server_files` add `"deploy/vm/gatewayd-managed.service.d/python-plugins.conf",` after the `gatewayd.service.d/python-plugins.conf` entry of the expected files.

Run them and see them fail (the dry-run, the unit files and the uninstall tests; the files they need do not exist yet):

```bash
python/plugin-server/.venv/bin/python -m pytest -q python/plugin-server/tests/test_unit_files.py python/plugin-server/tests/test_install.py 2>&1 | tail -15
```

Expected: several failures, among them `test_the_managed_drop_in_is_the_standalone_one_for_the_managed_unit` (file not found) and `test_the_install_dry_run_passes`. If `python/plugin-server/.venv` does not exist yet, create it as the plugin-server README describes (`python3.12 -m venv`, then the dev lock).

- [ ] **Step 2: The drop-in, the plugin unit, `uninstall.sh` and `package.sh`**

Create `deploy/vm/gatewayd-managed.service.d/python-plugins.conf`:

```ini
# Installed by install.sh --managed --with-python-plugins as /etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf.
# The node joins the group that owns the plugin socket directory and starts after the plugin server.
# Wants=, never Requires=: a plugin server failure must not stop the node (C4 spec section 5.1).
# The bootstrap file must list /run/gateway-plugin in files.allowed_roots (docs/runbooks/python-plugins.md, section 8).
[Unit]
After=gateway-plugin.service
Wants=gateway-plugin.service

[Service]
SupplementaryGroups=gateway-plugin
```

In `deploy/vm/gateway-plugin.service` replace the block

```ini
# /run/gateway-plugin holds the socket (0660, created under umask 0117). gatewayd.service joins the group
# gateway-plugin through a drop-in; the plugin user is not in group gateway.
RuntimeDirectory=gateway-plugin
RuntimeDirectoryMode=0750
```

by

```ini
# /run/gateway-plugin holds the socket (0660, created under umask 0117). gatewayd.service joins the group
# gateway-plugin through a drop-in; the plugin user is not in group gateway.
# The directory is kept when the unit stops: a managed node lists it in files.allowed_roots, and
# `gatewayd check --managed` (run before every start of the node) refuses a root that does not exist.
# The server removes a stale socket file itself at its next start.
RuntimeDirectory=gateway-plugin
RuntimeDirectoryMode=0750
RuntimeDirectoryPreserve=yes
```

In `deploy/vm/uninstall.sh`:

1. After the block that disables `gatewayd.service` add

```bash
if systemctl list-unit-files gatewayd-managed.service >/dev/null 2>&1; then
  systemctl disable --now gatewayd-managed.service || true
fi
```

2. Replace the two lines

```bash
rm -f /etc/systemd/system/gatewayd.service /etc/systemd/system/gateway-plugin.service
rm -f /etc/systemd/system/gatewayd.service.d/python-plugins.conf
rmdir /etc/systemd/system/gatewayd.service.d 2>/dev/null || true
```

by

```bash
rm -f /etc/systemd/system/gatewayd.service /etc/systemd/system/gatewayd-managed.service /etc/systemd/system/gateway-plugin.service
rm -f /etc/systemd/system/gatewayd.service.d/python-plugins.conf /etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf
rmdir /etc/systemd/system/gatewayd.service.d /etc/systemd/system/gatewayd-managed.service.d 2>/dev/null || true
```

   After `systemctl daemon-reload` and `rm -rf /opt/zaaf-gracia` add (the unit keeps the directory after a stop, so nothing else removes it; left behind, it would be a directory owned by a user that `--purge` deletes):

```bash
rm -rf /run/gateway-plugin
```

   and in the comment in the `--purge` branch change "The gatewayd.service.d directory is not removed here" to "The gatewayd.service.d and gatewayd-managed.service.d directories are not removed here".

   With `/etc/gateway` purged a managed node's bootstrap file goes too; the cache under `/var/lib/gateway` goes with `--purge` as before.

In `deploy/package.sh`, after the line that installs `deploy/vm/gatewayd.service.d/python-plugins.conf` add

```bash
mkdir -p "$dir/deploy/vm/gatewayd-managed.service.d"
install -m 0644 "$repo/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$dir/deploy/vm/gatewayd-managed.service.d/"
```

- [ ] **Step 3: The installer and the dry-run test**

The two diffs below were made against the files as they are on `main` at the time of writing and checked with `git apply --check`. Save each to a file under `/tmp` (or paste it to `git apply` on standard input), run `git apply --check` first, then apply. If `--check` fails because someone changed the file meanwhile, apply the hunks by hand: each hunk is one self-contained edit described by its context.

`deploy/vm/install.sh` (what it does: the header comment is rewritten; the exit-2 refusal block is removed; the prerequisite check names the managed drop-in for a managed install; the managed branch installs the plugin unit and the managed drop-in, restarts the plugin server first, tracks failures and prints the hint only when the bootstrap file does not list the directory; the plugin block creates `/run/gateway-plugin` for a managed install before the bootstrap check; `MANAGED_DROPIN_DIR` and `PLUGIN_RUNTIME_DIR` are new):

```diff
--- a/deploy/vm/install.sh
+++ b/deploy/vm/install.sh
@@ -20,7 +20,10 @@
 # (needs python3 >= 3.12 with venv, and network access unless PIP_NO_INDEX and PIP_FIND_LINKS point at a
 # wheelhouse), seeds /etc/gateway-plugin/server.json, checks the plugins as gateway-plugin before `current` moves,
 # installs gateway-plugin.service and the gatewayd.service drop-in, and restarts the plugin server before gatewayd.
-# Off by default; not supported together with --managed until the managed profile (C4d).
+# Off by default. With --managed it installs the same plugin unit and a drop-in for gatewayd-managed.service instead of
+# the one for gatewayd.service; the operator then adds /run/gateway-plugin to files.allowed_roots in the bootstrap file,
+# because a snapshot may only name a plugin socket inside an allowed root (docs/runbooks/python-plugins.md, section 8);
+# the installer creates /run/gateway-plugin itself so that `check --managed` finds that root before the unit has run.
 # The virtualenv is stamped with the lock, the server sources and the python3 major.minor. The release that
 # `current` names is never rebuilt in place (the running plugin server would lose its interpreter): a changed lock,
 # changed sources, another python3 or a changed plugin tree for that release is refused with exit 4; bump VERSION
@@ -36,6 +39,7 @@
 STATE_DIR=/var/lib/gateway
 UNIT=/etc/systemd/system/gatewayd.service
 MANAGED_UNIT=/etc/systemd/system/gatewayd-managed.service
+MANAGED_DROPIN_DIR=/etc/systemd/system/gatewayd-managed.service.d
 BOOTSTRAP_FILE="$CONF_DIR/bootstrap.json"
 SERVICE_USER=gateway
 PLUGIN_USER=gateway-plugin
@@ -43,6 +47,7 @@
 PLUGIN_CONF_FILE="$PLUGIN_CONF_DIR/server.json"
 PLUGIN_UNIT=/etc/systemd/system/gateway-plugin.service
 PLUGIN_DROPIN_DIR=/etc/systemd/system/gatewayd.service.d
+PLUGIN_RUNTIME_DIR=/run/gateway-plugin
 
 start=1
 managed=0
@@ -76,10 +81,6 @@
 if [[ -e "$PLUGIN_UNIT" ]]; then
   with_python=1
 fi
-if [[ $managed -eq 1 && $with_python -eq 1 ]]; then
-  echo "--with-python-plugins is not supported on a managed node until the managed profile (C4d)" >&2
-  exit 2
-fi
 
 # The tarball root is two levels above this script (deploy/vm/install.sh).
 root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
@@ -98,8 +99,14 @@
 
 # Python plugin server prerequisites: everything that can refuse runs here, before anything is touched.
 if [[ $with_python -eq 1 ]]; then
+  # A managed node gets its drop-in on gatewayd-managed.service, a standalone one on gatewayd.service.
+  if [[ $managed -eq 1 ]]; then
+    dropin_source=deploy/vm/gatewayd-managed.service.d/python-plugins.conf
+  else
+    dropin_source=deploy/vm/gatewayd.service.d/python-plugins.conf
+  fi
   for file in python/plugin-server/requirements.lock python/plugin-server/pyproject.toml python/plugin-server/src \
-    deploy/vm/gateway-plugin.service deploy/vm/gatewayd.service.d/python-plugins.conf deploy/vm/plugin-server.json; do
+    deploy/vm/gateway-plugin.service "$dropin_source" deploy/vm/plugin-server.json; do
     if [[ ! -e "$root/$file" ]]; then
       echo "this release has no $file; it was not built with the Python plugin server" >&2
       exit 3
@@ -201,6 +208,12 @@
     install -m 0640 -o root -g "$PLUGIN_USER" "$root/deploy/vm/plugin-server.json" "$PLUGIN_CONF_FILE"
     echo "seeded $PLUGIN_CONF_FILE from deploy/vm/plugin-server.json"
   fi
+  if [[ $managed -eq 1 ]]; then
+    # The bootstrap file may list this directory as an allowed root already, and `check --managed` below refuses a
+    # root that does not exist. The unit creates it when it starts and keeps it (RuntimeDirectoryPreserve=yes); until
+    # then, on a first install, after an uninstall or with --no-start, it is created here with the same owner and mode.
+    install -d -m 0750 -o "$PLUGIN_USER" -g "$PLUGIN_USER" "$PLUGIN_RUNTIME_DIR"
+  fi
 fi
 
 install -d -m 0750 -o root -g "$SERVICE_USER" "$CONF_DIR"
@@ -239,15 +252,42 @@
 
 if [[ $managed -eq 1 ]]; then
   install -m 0644 "$root/deploy/vm/gatewayd-managed.service" "$MANAGED_UNIT"
+  if [[ $with_python -eq 1 ]]; then
+    install -m 0644 "$root/deploy/vm/gateway-plugin.service" "$PLUGIN_UNIT"
+    install -d -m 0755 "$MANAGED_DROPIN_DIR"
+    install -m 0644 "$root/$dropin_source" "$MANAGED_DROPIN_DIR/python-plugins.conf"
+  fi
   systemctl daemon-reload
+  # As for a standalone node, a service that fails to restart is reported and the next one is still restarted.
+  failed=0
+  if [[ $with_python -eq 1 ]]; then
+    systemctl enable gateway-plugin.service
+    if [[ $start -eq 1 ]]; then
+      # The plugin server first, so the node's handshake finds it (restart: an upgrade switches to the new code).
+      if ! systemctl restart gateway-plugin.service; then
+        echo "gateway-plugin.service failed to restart; see: journalctl -u gateway-plugin.service" >&2
+        failed=1
+      fi
+    fi
+  fi
   if [[ $start -eq 1 ]]; then
     if systemctl is-enabled --quiet gatewayd-managed.service; then
       # restart (not start) so an upgrade switches to the new binary.
-      systemctl restart gatewayd-managed.service
+      if ! systemctl restart gatewayd-managed.service; then
+        echo "gatewayd-managed.service failed to restart; see: journalctl -u gatewayd-managed.service" >&2
+        failed=1
+      fi
     else
       echo "gatewayd-managed.service is not enabled yet: write $BOOTSTRAP_FILE, then 'systemctl enable --now gatewayd-managed.service'"
     fi
   fi
+  if [[ $with_python -eq 1 ]] && { [[ ! -e "$BOOTSTRAP_FILE" ]] || ! grep -qF "$PLUGIN_RUNTIME_DIR" "$BOOTSTRAP_FILE"; }; then
+    echo "plugin server installed: add $PLUGIN_RUNTIME_DIR to files.allowed_roots in $BOOTSTRAP_FILE, or a snapshot that names its socket is refused with PATH_NOT_ALLOWED"
+  fi
+  if [[ $failed -eq 1 ]]; then
+    echo "installed zaaf-gracia $version, but a service failed to restart" >&2
+    exit 1
+  fi
   echo "installed zaaf-gracia $version (managed node; gatewayd.service untouched)"
   exit 0
 fi
```

`deploy/tests/install-managed-dryrun.sh` (what it does: copies the managed drop-in into the fake release; the stub binary now refuses `check --managed` when the bootstrap lists a root that does not exist, as the real one does, so the scenario that lists `/run/gateway-plugin` fails without the installer's `install -d`; the sandbox rewrite covers `/run/gateway-plugin`; the last scenario, which tested the refusal, is replaced by the six scenarios of the table above):

```diff
--- a/deploy/tests/install-managed-dryrun.sh
+++ b/deploy/tests/install-managed-dryrun.sh
@@ -8,6 +8,7 @@
 repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
 sb="$(mktemp -d)"
 trap 'rm -rf "$sb"' EXIT
+export RUN_PLUGIN="$sb/run-plugin" # stands for /run/gateway-plugin, the directory of the plugin socket
 fail() { echo "FAIL: $*" >&2; echo "--- call log" >&2; cat "$sb/calls.log" >&2 || true; exit 1; }
 
 # The stubs. `install` drops -o/-g (no root here) and `mv -T` falls back to BSD `-h` on macOS; everything else only logs.
@@ -86,23 +87,26 @@
 mkdir -p "$sb/units" "$release/bin" "$release/deploy/vm" "$release/examples/standalone"
 printf '0.2.0\n' >"$release/VERSION"
 printf '{}\n' >"$release/examples/standalone/gateway-minimal.json"
+# `check --managed` refuses an allowed root that does not exist, as the real one does.
 # shellcheck disable=SC2016  # the stub must expand $* and $CALLS when it runs, not when it is written
-printf '#!/bin/sh\necho "gatewayd $*" >>"$CALLS"\n' >"$release/bin/gatewayd"
+printf '#!/bin/sh\necho "gatewayd $*" >>"$CALLS"\nif [ "$1 $2" = "check --managed" ] && grep -qF "$RUN_PLUGIN" "$3" && [ ! -d "$RUN_PLUGIN" ]; then\n  echo "allowed root $RUN_PLUGIN does not exist" >&2\n  exit 1\nfi\n' >"$release/bin/gatewayd"
 chmod +x "$release/bin/gatewayd"
 cp "$repo/deploy/vm/gatewayd.service" "$repo/deploy/vm/gatewayd-managed.service" "$release/deploy/vm/"
 cp "$repo/deploy/vm/gateway-plugin.service" "$repo/deploy/vm/plugin-server.json" "$release/deploy/vm/"
 mkdir -p "$release/deploy/vm/gatewayd.service.d" "$release/python/plugin-server" "$release/plugins/python/add-header"
 cp "$repo/deploy/vm/gatewayd.service.d/python-plugins.conf" "$release/deploy/vm/gatewayd.service.d/"
+mkdir -p "$release/deploy/vm/gatewayd-managed.service.d"
+cp "$repo/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$release/deploy/vm/gatewayd-managed.service.d/"
 printf 'grpcio==0\n' >"$release/python/plugin-server/requirements.lock"
 printf '[project]\n' >"$release/python/plugin-server/pyproject.toml"
 mkdir -p "$release/python/plugin-server/src/gateway_plugin_server"
 printf 'VALUE = 1\n' >"$release/python/plugin-server/src/gateway_plugin_server/__init__.py"
 # shellcheck disable=SC2016  # \$EUID is install.sh's own text to match literally, not a variable here
 sed -e "s#/opt/zaaf-gracia#$sb/opt#g" -e "s#/etc/systemd/system#$sb/units#g" \
-  -e "s#/etc/gateway#$sb/etc#g" -e "s#/var/lib/gateway#$sb/state#g" \
+  -e "s#/run/gateway-plugin#$RUN_PLUGIN#g" -e "s#/etc/gateway#$sb/etc#g" -e "s#/var/lib/gateway#$sb/state#g" \
   -e 's#\$EUID -ne 0#0 -ne 0#' "$repo/deploy/vm/install.sh" >"$release/deploy/vm/install.sh"
 chmod +x "$release/deploy/vm/install.sh"
-if grep -E "/(etc|opt|var)/(gateway|zaaf-gracia|systemd)" "$release/deploy/vm/install.sh" | grep -v "^#"; then
+if grep -E "/(etc|opt|var|run)/(gateway|zaaf-gracia|systemd)" "$release/deploy/vm/install.sh" | grep -v "^#"; then
   fail "a real system path survived the rewrite"
 fi
 
@@ -166,6 +170,7 @@
 
 echo "== --with-python-plugins: venv, seeded server.json, check before the switch, units, plugin server restarted first"
 run python --with-python-plugins
+[[ ! -e "$RUN_PLUGIN" ]] || fail "a standalone install created the plugin runtime directory (the unit does that)"
 [[ -f "$sb/etc-plugin/server.json" ]] || fail "server.json was not seeded"
 [[ -f "$sb/units/gateway-plugin.service" ]] || fail "gateway-plugin.service was not installed"
 [[ -f "$sb/units/gatewayd.service.d/python-plugins.conf" ]] || fail "the gatewayd drop-in was not installed"
@@ -310,9 +315,63 @@
 [[ "$rc" -eq 3 ]] || fail "a tarball without plugin files exited $rc, not 3"
 grep -q 'plugin-server.json' "$sb/out.log" || fail "no message naming the missing file"
 
-echo "== --managed with --with-python-plugins is refused (exit 2)"
+echo "== --managed --with-python-plugins: plugin unit, plugin check and the drop-in of the managed unit; no standalone unit"
+rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin" "${sb:?}/run-plugin"
+mkdir -p "$sb/units"
+run managed-python --managed --with-python-plugins
+[[ -f "$sb/units/gatewayd-managed.service" && -f "$sb/units/gateway-plugin.service" ]] || fail "managed+python: a unit was not installed"
+cmp -s "$release/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$sb/units/gatewayd-managed.service.d/python-plugins.conf" || fail "managed+python: the managed drop-in was not installed"
+[[ ! -e "$sb/units/gatewayd.service" && ! -e "$sb/units/gatewayd.service.d" ]] || fail "managed+python: the standalone unit or its drop-in was installed"
+[[ -f "$sb/etc-plugin/server.json" ]] || fail "managed+python: server.json was not seeded"
+[[ ! -e "$sb/etc/gateway.json" ]] || fail "managed+python: gateway.json was seeded"
+grep -q "gateway_plugin_server.main --check --config $sb/etc-plugin/server.json --plugin-dir $sb/opt/releases/0.2.0/plugins/python" "$CALLS" || fail "managed+python: the plugin check did not run against the new release"
+called "systemctl enable gateway-plugin.service" || fail "managed+python: gateway-plugin.service not enabled"
+! called "systemctl enable gatewayd-managed.service" || fail "managed+python: the installer enabled the managed unit"
+! grep -q 'gatewayd.service' "$CALLS" || fail "managed+python: the standalone unit was touched"
+grep -q 'files.allowed_roots' "$sb/out.log" || fail "managed+python: no hint about allowed roots"
+[[ -d "$RUN_PLUGIN" ]] || fail "managed+python: the plugin runtime directory was not created"
+
+echo "== a bootstrap file that lists the plugin socket directory is checked after the installer created it; no hint then"
+rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state" "${sb:?}/etc-plugin" "${sb:?}/run-plugin"
+mkdir -p "$sb/units" "$sb/etc"
+printf '{"files":{"allowed_roots":["%s"]}}\n' "$RUN_PLUGIN" >"$sb/etc/bootstrap.json"
+if "$release/bin/gatewayd" check --managed "$sb/etc/bootstrap.json" 2>/dev/null; then
+  fail "the stub accepted a root that does not exist, so this scenario would prove nothing"
+fi
+run managed-python-root-listed --managed --with-python-plugins
+called "gatewayd check --managed $sb/etc/bootstrap.json" || fail "managed+python: the bootstrap was not checked"
+[[ -d "$RUN_PLUGIN" ]] || fail "managed+python: the runtime directory was not created before the bootstrap check"
+! grep -q 'files.allowed_roots' "$sb/out.log" || fail "managed+python: a hint was printed although the bootstrap lists the root"
+
+echo "== managed upgrade with the plugin server: the plugin server is restarted before the managed unit"
+printf '{}\n' >"$sb/etc/bootstrap.json"
+STUB_MANAGED_ENABLED=1 run managed-python-upgrade
+plugin_line="$(grep -nx 'systemctl restart gateway-plugin.service' "$CALLS" | cut -d: -f1)"
+managed_line="$(grep -nx 'systemctl restart gatewayd-managed.service' "$CALLS" | cut -d: -f1)"
+[[ -n "$plugin_line" && -n "$managed_line" && "$plugin_line" -lt "$managed_line" ]] || fail "managed+python: the plugin server was not restarted before the managed unit"
+called "gatewayd check --managed $sb/etc/bootstrap.json" || fail "managed+python: bootstrap not checked"
+
+echo "== a failed plugin server restart does not skip the managed restart; both are reported and the exit is non-zero"
+: >"$CALLS"
 rc=0
+STUB_MANAGED_ENABLED=1 STUB_RESTART_FAIL=gateway-plugin.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" >"$sb/out.log" 2>&1 || rc=$?
+[[ "$rc" -eq 1 ]] || fail "a failed plugin server restart on a managed node exited $rc, not 1"
+grep -q 'gateway-plugin.service failed to restart' "$sb/out.log" || fail "managed+python: the failed restart was not reported"
+called "systemctl restart gatewayd-managed.service" || fail "managed+python: the managed unit was not restarted after the failed plugin restart"
+rc=0
+STUB_MANAGED_ENABLED=1 STUB_RESTART_FAIL=gatewayd-managed.service PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" >"$sb/out.log" 2>&1 || rc=$?
+[[ "$rc" -eq 1 ]] || fail "a failed managed restart exited $rc, not 1"
+grep -q 'gatewayd-managed.service failed to restart' "$sb/out.log" || fail "managed+python: the failed managed restart was not reported"
+
+echo "== --managed --with-python-plugins --no-start: units and drop-in installed, nothing restarted"
+run managed-python-no-start --managed --with-python-plugins --no-start
+! grep -q 'restart' "$CALLS" || fail "managed+python --no-start: something was restarted"
+
+echo "== a managed tarball without the managed drop-in stops the install (exit 3)"
+mv "$release/deploy/vm/gatewayd-managed.service.d/python-plugins.conf" "$sb/managed-dropin.hold"
+rc=0
 PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --managed --with-python-plugins >"$sb/out.log" 2>&1 || rc=$?
-[[ "$rc" -eq 2 ]] || fail "managed plus python exited $rc, not 2"
-grep -q 'not supported on a managed node' "$sb/out.log" || fail "no message about managed"
+mv "$sb/managed-dropin.hold" "$release/deploy/vm/gatewayd-managed.service.d/python-plugins.conf"
+[[ "$rc" -eq 3 ]] || fail "a tarball without the managed drop-in exited $rc, not 3"
+grep -q 'gatewayd-managed.service.d/python-plugins.conf' "$sb/out.log" || fail "no message naming the missing drop-in"
 echo "install.sh dry-run: all checks passed"
```

- [ ] **Step 4: Run the tests and the static checks**

```bash
bash -n deploy/vm/install.sh deploy/vm/uninstall.sh deploy/package.sh deploy/tests/install-managed-dryrun.sh
deploy/tests/install-managed-dryrun.sh | tail -3
python/plugin-server/.venv/bin/python -m pytest -q python/plugin-server/tests/test_unit_files.py python/plugin-server/tests/test_install.py 2>&1 | tail -5
shellcheck deploy/*.sh deploy/vm/*.sh deploy/tests/*.sh
```

Expected: `bash -n` prints nothing; the dry-run ends with `install.sh dry-run: all checks passed`; pytest passes; `shellcheck` prints nothing. (`shellcheck` has not been run on the shell changes of this plan, only `bash -n` and the dry-run; CI's `package.yml` runs `shellcheck`, so run it here if you can and fix what it says. The `${sb:?}` guards in the dry-run diff are there for it.)

- [ ] **Step 5: Commit**

```bash
git add deploy/vm/gatewayd-managed.service.d/python-plugins.conf deploy/vm/install.sh deploy/vm/uninstall.sh deploy/vm/gateway-plugin.service \
  deploy/package.sh deploy/tests/install-managed-dryrun.sh python/plugin-server/tests/test_unit_files.py python/plugin-server/tests/test_install.py
git commit -m "feat(deploy): install the Python plugin server on a managed node"
```

---
### Task 4: Host smoke test, runbooks and package text for a managed node

**Files:**
- Create: `deploy/tests/plugin-managed-smoke.sh`
- Modify: `.github/workflows/package.yml` (one step)
- Modify: `docs/runbooks/python-plugins.md`, `docs/runbooks/managed.md`, `docs/OPERATIONS.md` (line 514), `python/plugin-server/README.md` (line 10), `python/plugin-server/tests/test_install.py` (one line)

**Interfaces:**
- Consumes: Task 3's installer, drop-in and `uninstall.sh`; the pattern of `deploy/tests/plugin-smoke.sh` (a disposable Linux host with systemd, passwordless `sudo`, network for pip).
- Produces: a host test that proves, on a real systemd, that the drop-in is read (`SupplementaryGroups=`, `Wants=`, `After=`, no `Requires=`), that `/run/gateway-plugin` outlives a stop of the plugin server (decision P4), that the installer creates `/run/gateway-plugin` with the unit's owner and mode and the uninstaller removes it together with the managed drop-in; the runbook section 8 that the OPERATIONS text of Task 1 links to (the link `#8-managed-nodes` that Task 1 writes into OPERATIONS.md dangles until this task, and no check looks for it: land Tasks 1 and 4 together, or accept that gap).

- [ ] **Step 1: Create `deploy/tests/plugin-managed-smoke.sh`**

It needs no control plane: it checks what the installer and systemd do for a managed node, while the node's behaviour is covered by Task 2. `bash -n` accepts it; it has not run on Linux (it runs in `package.yml` and in Task 7). Create it with mode 0755:

```bash
#!/usr/bin/env bash
# Scripted VM test of the Python plugin server next to a managed node (C4 spec sections 5.2 and 12, D9).
# Runs on a disposable Linux host with systemd as PID 1, python3 >= 3.12 with venv, network access for pip and
# passwordless sudo (GitHub ubuntu-24.04 runners). Never run it on a host you care about.
# Usage: deploy/tests/plugin-managed-smoke.sh path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz
# It starts from a host with no ZAAF Gracia install and ends the same way. It needs no control plane: it checks what
# the installer and systemd do for a managed node, not the node itself (tests/integration/test_python_plugin_managed.py).
set -eEuo pipefail

if [[ $# -ne 1 ]]; then
  echo "usage: $0 path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz" >&2
  exit 2
fi
tarball="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
work="$(mktemp -d)"
cleanup() {
  sudo systemctl stop gateway-plugin 2>/dev/null || true
  rm -rf "$work"
}
trap cleanup EXIT
fail() {
  echo "FAIL: $*" >&2
  sudo journalctl -u gateway-plugin --no-pager -n 40 >&2 || true
  exit 1
}
step() { echo "== $*"; }
trap 'fail "unexpected failure at line $LINENO"' ERR

cd /

tar -xzf "$tarball" -C "$work"
release="$(find "$work" -mindepth 1 -maxdepth 1 -type d | head -1)"
version="$(cat "$release/VERSION")"

step "install with --managed --with-python-plugins --no-start"
sudo "$release/deploy/vm/install.sh" --managed --with-python-plugins --no-start
[[ -f /etc/systemd/system/gatewayd-managed.service && -f /etc/systemd/system/gateway-plugin.service ]] || fail "a unit is missing"
[[ -f /etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf ]] || fail "the managed drop-in is missing"
[[ ! -e /etc/systemd/system/gatewayd.service && ! -e /etc/systemd/system/gatewayd.service.d ]] || fail "a standalone unit was installed"
# The installer made the socket directory before the bootstrap check could look for it, with the owner and mode the unit gives it.
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "the installer did not create /run/gateway-plugin"
# Only a problem with how systemd reads the files fails the step; warnings about sandbox options a given systemd lacks do not.
verify="$(systemd-analyze verify /etc/systemd/system/gateway-plugin.service /etc/systemd/system/gatewayd-managed.service 2>&1 || true)"
if grep -E -i 'unknown (key|section)|failed to parse|invalid' <<<"$verify"; then
  fail "systemd-analyze verify found a problem in the units"
fi

step "systemd reads the drop-in: the managed node joins the plugin group and starts after the plugin server"
[[ "$(systemctl show -p SupplementaryGroups --value gatewayd-managed)" == *gateway-plugin* ]] || fail "no SupplementaryGroups"
[[ "$(systemctl show -p Wants --value gatewayd-managed)" == *gateway-plugin.service* ]] || fail "no Wants="
[[ "$(systemctl show -p After --value gatewayd-managed)" == *gateway-plugin.service* ]] || fail "no After="
[[ "$(systemctl show -p Requires --value gatewayd-managed)" != *gateway-plugin.service* ]] || fail "Requires= must not name the plugin unit"

step "the socket directory outlives a stop of the plugin server (check --managed needs it as an allowed root)"
sudo systemctl start gateway-plugin
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "/run/gateway-plugin mode"
sudo systemctl stop gateway-plugin
[[ -d /run/gateway-plugin ]] || fail "/run/gateway-plugin was removed when the plugin server stopped"
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "/run/gateway-plugin changed owner or mode"
sudo systemctl start gateway-plugin
systemctl is-active --quiet gateway-plugin || fail "the plugin server did not start again over the kept directory"

step "uninstall removes the managed drop-in and the kept socket directory"
sudo systemctl stop gateway-plugin
[[ -d /run/gateway-plugin ]] || fail "the kept socket directory is gone before the uninstall"
sudo "$release/deploy/vm/uninstall.sh" --purge
[[ ! -e /etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf ]] || fail "the managed drop-in is left"
[[ ! -e /run/gateway-plugin ]] || fail "the uninstall left /run/gateway-plugin, which a later check --managed would still find"
if getent passwd gateway-plugin >/dev/null; then fail "purge left the plugin user"; fi

echo "plugin-managed-smoke: all steps passed for $version"
```

```bash
chmod 0755 deploy/tests/plugin-managed-smoke.sh
bash -n deploy/tests/plugin-managed-smoke.sh
shellcheck deploy/tests/plugin-managed-smoke.sh
```

Expected: no output (skip `shellcheck` if it is not installed; CI runs it on `deploy/tests/*.sh`).

In `python/plugin-server/tests/test_install.py`, add the new script to `test_the_scripts_parse_and_are_executable`, so that a syntax error in it is caught without a Linux host: change the tuple to `("vm/install.sh", "vm/uninstall.sh", "package.sh", "tests/install-managed-dryrun.sh", "tests/plugin-managed-smoke.sh")`.

The script starts from a host with no ZAAF Gracia install, as `plugin-smoke.sh` does. In `.github/workflows/package.yml` add the step directly after the step `Python plugin server host test` (the steps run one after the other on one runner, and each smoke test ends by uninstalling with `--purge`):

```yaml
      - name: Python plugin server on a managed node, host test
        run: deploy/tests/plugin-managed-smoke.sh "dist/zaaf-gracia-$VERSION-linux-${{ matrix.arch }}.tar.gz"
```

This test needs a Linux host with systemd, which a CI runner or a lab VM provides (Task 7). `plugin-managed-smoke.sh` is the first place that checks `RuntimeDirectoryPreserve=yes` on real systemd. If the line `[[ -d /run/gateway-plugin ]] || fail ...` fails there, the decision P4 is wrong for that systemd version: stop, report it, and do not paper over it with a different assertion.

- [ ] **Step 2: The runbook for the plugin server (`docs/runbooks/python-plugins.md`, English)**

1. Line 5: replace `A managed node cannot use it yet (see [managed.md](managed.md)); the installer refuses `--with-python-plugins` together with `--managed` until the managed profile (C4d) exists.` by `A managed node uses the same server (section 8).`
2. After the paragraph that starts `Running the installer again for a newer release` add the paragraph:

   `With `--managed` the installer does the same for a managed node, but installs the drop-in for `gatewayd-managed.service` (`/etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf`, the same three settings) and never touches `gatewayd.service`; it does not write the bootstrap file. Section 8 lists what the operator adds.`
3. In the table of exits delete the row `| 2 | `--with-python-plugins` together with `--managed` (or on a host that already has `gatewayd-managed.service`) |`.
4. In section 4, the bullet that starts `Stop:`: append `The directory `/run/gateway-plugin` stays until reboot (`RuntimeDirectoryPreserve=yes`), so a managed node that lists it in `files.allowed_roots` still passes `gatewayd check --managed`.`
5. Section 7: replace `removes the unit and the drop-in and keeps` by `removes the units and the drop-ins (for a managed node `gatewayd-managed.service` and its drop-in too) and keeps`.
6. Append a new section at the end of the file:

````markdown

## 8. Managed nodes

A managed node (`gatewayd serve --managed`, see [managed.md](managed.md)) calls the same plugin server as a standalone one. A snapshot from the control plane defines the server (`plugin_servers`) and binds plugins to routes; it never carries plugin code or the server's `server.json`. Those stay on the node, installed by you.

**Install.** On every node of the deployment set:

```bash
sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/install.sh --managed --with-python-plugins
```

It installs the plugin server as in section 1 and a drop-in for `gatewayd-managed.service` (`SupplementaryGroups=gateway-plugin`, `After=` and `Wants=gateway-plugin.service`, never `Requires=`). It restarts the plugin server before the managed unit, and restarts the managed unit only when it is already enabled. It does not edit `/etc/gateway/bootstrap.json`. If the node was already running when the drop-in was added, restart it (`sudo systemctl restart gatewayd-managed`); a reload is not enough, because a process takes its supplementary groups when it starts and SIGHUP does not change them.

**Allow the socket directory.** Add `/run/gateway-plugin` to `files.allowed_roots` in the bootstrap file and restart the node:

```json
"files": { "allowed_roots": ["/etc/gateway/tls", "/run/gateway-plugin"] }
```

Without it, a snapshot that names the plugin socket is refused with `PATH_NOT_ALLOWED` (pointer `/spec/plugin_servers/N/socket_path`); the default root is the directory of the bootstrap file. A root must exist when the node starts (`gatewayd check --managed` refuses a missing one). The installer creates `/run/gateway-plugin` (0750, `gateway-plugin:gateway-plugin`) before it checks the bootstrap file, so a bootstrap that lists the directory passes on a first install, after `--no-start` and after a reinstall; the plugin unit creates it again at every boot and keeps it when the server stops or fails to start, and the managed unit starts after the plugin unit. The socket must also be the same path in the snapshot's `plugin_servers[].socket_path` and in `/etc/gateway-plugin/server.json` on each node.

**Roll out in the right order.** Install the plugin server (and the plugins the snapshot binds) on every node before you publish a snapshot that names it. A node without the server answers `PLUGIN_UNAVAILABLE`, one whose server lacks the plugin or the hook answers `PLUGIN_INVALID`; both are permanent NACKs, so the rollout halts at the canary and the node keeps serving its previous snapshot. Fix the node and follow section 5 of the managed runbook. A fail-open binding does not NACK: the node starts with that route in bypass and logs `plugin_server_unverified`.

**Restart without the control plane.** A node that restarts while the control plane is down applies its cached snapshot, and that runs the same handshake. If the plugin server is not up at that moment the apply fails (`cache_apply_failed`, error code `PLUGIN_UNAVAILABLE`), the node stays up without a listener and keeps waiting; after the plugin server is back run `sudo systemctl reload gatewayd-managed` (SIGHUP) and the cache is applied. Starting the plugin server before the node (the drop-in orders it) avoids the wait. Nothing retries on its own, so watch for it: alert on readiness (`/health/ready` answering 503 with the reason `no_snapshot`) that lasts longer than five minutes after a node start, and answer it with `sudo systemctl reload gatewayd-managed` once the plugin server is up.

**A rollout halted by a plugin NACK.** `PLUGIN_UNAVAILABLE` and `PLUGIN_INVALID` are permanent, so a plugin server that is restarted at the moment a snapshot is published can halt a rollout at the canary. A node that had no snapshot yet stays `no_snapshot` and serves nothing until it gets one. After the server is back, resume the rollout as section 5 of the managed runbook says; a node that still shows `no_snapshot` after that gets its snapshot on a new stream: `sudo systemctl reload gatewayd-managed`. Avoid publishing while a plugin server is being restarted.

**Independence.** A stale node (control plane unreachable for longer than the set's limit) answers 503 `config_stale` and calls no plugin. A control-plane outage does not change plugin calls, and a plugin server outage does not change the stream to the control plane or the node's readiness; the bound fail-closed routes answer 503 and the other routes serve. `/v1/status` and the node inventory show server ids and states only, never the socket path.
````

- [ ] **Step 3: The managed runbook (`docs/runbooks/managed.md`, English)**

1. Section 2, step 1 (line 23): at the end of the first paragraph, after `disable it for good: `sudo systemctl disable --now gatewayd.service`.`, add ` To run Python plugins on this node add `--with-python-plugins` (see [Python plugins](python-plugins.md#8-managed-nodes)): it installs the plugin server and a drop-in for `gatewayd-managed.service`, and you add `/run/gateway-plugin` to `files.allowed_roots` in step 4.`
2. In the list of bootstrap fields (the bullets under `files.allowed_roots`, line 62 onward) insert a new bullet directly after the `files.allowed_roots` bullet:

   `   - A node that runs the Python plugin server lists `/run/gateway-plugin` in `files.allowed_roots`, besides the directories of its TLS files. Every root must exist when the node starts (`check --managed` refuses a missing one); the plugin unit keeps `/run/gateway-plugin` for that reason.`
3. Section 14 (troubleshooting), after the `NACK PATH_NOT_ALLOWED` row add:

```markdown
| Node `no_snapshot` (readiness 503) for minutes after a start with the control plane down, or after a NACKed first snapshot | `/health/ready`, journal `cache_apply_failed` or `managed_apply`, `systemctl status gateway-plugin` | The plugin server was not up when the cache or the first snapshot was applied. Start it, then `sudo systemctl reload gatewayd-managed`; after a halted rollout resume it first (section 5). Alert on this state lasting longer than five minutes ([Python plugins](python-plugins.md#8-managed-nodes)). |
| NACK `PLUGIN_UNAVAILABLE` or `PLUGIN_INVALID` | The pointer in `last_result.errors` (`/spec/plugin_servers/N/socket_path`, `/spec/plugins/N/plugin`); on the node `systemctl status gateway-plugin`, `ls -ld /run/gateway-plugin`, `id gateway` | The node's plugin server is down, cannot be reached by the node's user, or lacks the plugin or hook the snapshot binds. Install or repair it on the node ([Python plugins](python-plugins.md#8-managed-nodes)); restart the node when the plugin group was added after the node started; then handle the halted rollout (section 5). Both codes are permanent. |
```

- [ ] **Step 4: The two shorter texts**

`docs/OPERATIONS.md` line 514: replace the ending `; a managed node cannot use `--with-python-plugins` until C4d.` by `. On a managed node the plugin server must be installed on every node of a deployment set before a snapshot names it, and its socket directory must be an allowed root (the Python plugin servers bullet of the managed section).`

`python/plugin-server/README.md` line 10: replace the whole line by `Status: C4d. The server, the loader, the limits, the watchdog, the SDK, the hardened systemd unit and the installer option exist, for a standalone node and for a managed node (see `docs/runbooks/python-plugins.md`, section 8). The worker-process pool (C4e) does not.`

Check the links and the stale text:

```bash
grep -n '8-managed-nodes' docs/OPERATIONS.md docs/runbooks/*.md
grep -rIn 'until C4d\|until the managed profile' README.md docs/OPERATIONS.md docs/runbooks python/plugin-server/README.md deploy
```

Expected: the first prints the links of Task 1 and this task; the second prints nothing.

- [ ] **Step 5: Commit**

```bash
git add deploy/tests/plugin-managed-smoke.sh .github/workflows/package.yml docs/runbooks/python-plugins.md docs/runbooks/managed.md docs/OPERATIONS.md python/plugin-server/README.md
git commit -m "docs(deploy): managed-node install, host test and runbook for the plugin server"
```

---
### Task 5: The latency profile `tests/performance/plugin_profile.py`

**Files:**
- Create: `tests/performance/plugin_profile.py`, `tests/integration/test_plugin_profile.py`
- Modify: `README.md` (a paragraph after line 303 and the table row at line 326), `docs/OPERATIONS.md` (line 452), `.github/workflows/rust.yml` (one path in each filter)

**Interfaces:**
- Consumes: from `tests/integration`: `conftest.{Gateway, backend, make_config}`, `real_plugin_server.server_environment`, `upstreams.{EchoServer, free_port}`; the release binary (`GATEWAYD_BIN` or `target/release/gatewayd`); the load tool `oha` on `PATH`; the metric families `gatewayd_requests_total{route,status_class,error}`, `gatewayd_plugin_call_seconds` (histogram, label `plugin`), `gatewayd_plugin_server_{in_flight,queue_depth,up}` and `gatewayd_plugin_circuit_state` (label `server`), `gatewayd_access_log_dropped_total`, `gatewayd_build_info`, `process_resident_memory_bytes`, `process_open_fds`; the access-log fields `stage_ms.plugin`, `route_id`, `duration_ms` and `plugin_error`.
- Produces: a command line `python3 tests/performance/plugin_profile.py --output FILE [--rate 1000] [--duration 300] [--warmup 60] [--concurrency 32] [--scenarios ABCDE] [--restart-delay 1.0] [--oha oha] [--upstream HOST:PORT]`; one JSON file with the keys `versions`, `profile`, `placement` (where the gateway, the plugin server, the load generator and the upstream ran), `scenarios` (per scenario: the raw `oha` summary pieces, `gateway_requests`, `gateway_5xx`, `gateway_error_rate`, `access_log_dropped`, `gateway_build_info`, the one-second `trend` of RSS, descriptors, queue depth, in-flight, circuit state and server state, and for plugin scenarios `plugin_stage_ms` (`lines`, `p50`, `p95`, `p99`, exact, from the access log), `plugin_call_seconds_bucket_bound_ms` (the histogram's upper bounds for p95 and p99, `null` above the last bucket) and `plugin_failures`) and `verdicts` (`pass`, `fail` or `not measured` per criterion); exit status 1 when any verdict is `fail`, 2 when `oha` is missing or when scenario E is asked for with a `--duration` too short to show a recovery (41 s at the default `--restart-delay`; the script says so and starts nothing).

How the scenarios of spec section 16 are run (the plan's choices where the spec is silent are marked):

| Scenario | What the script does | Verdicts |
|---|---|---|
| A | `oha` at `--rate` against `/plain/` (no plugin), after `--warmup` seconds of warm-up | `A_error_rate` below 0.1 % (plan's choice, the same bound as C) |
| B | `/noop/`: plugin `profile` with `work_ms` 0 and one input header, deadline 20 ms | `B_stage_p95_ms` at most 1.5, `B_stage_p99_ms` at most 4, `B_error_rate`, `B_end_to_end_p99_over_A_ms` at most 6 (reported as a separate experiment, not subtracted from anything) |
| C | `/work/`: the plugin waits 5 ms with `asyncio.sleep` | `C_stage_p99_ms` at most 10, `C_error_rate` below 0.1 % |
| D | The plugin server process allows 8 calls in flight and the gateway's server entry has `max_in_flight` 8, `queue_capacity` 8 and `queue_timeout_ms` 5, the binding's deadline is 200 ms and the plugin waits 20 ms (capacity 400 req/s); 800 req/s are offered on `/work/` with 64 connections, the answers to refused requests are timed by the gateway, as `duration_ms` of the access-log lines with `plugin_error` `overloaded` on that route (a client thread of the script would add its own scheduling delay to a 5 ms limit), and a plugin-free route (`/plain/`) runs at 200 req/s alongside, after an idle measurement of the same route at the same rate for the same `--duration` | `D_overload_answered_within_queue_timeout_plus_5_ms` (p99 of those durations at most 10 ms; no refused request at all is a `fail`, because the overload was not reached); `D_control_p99_within_20_percent_of_idle` |
| E | On `/noop/` at `--rate`, the server is killed 30 % into the run (`--duration`) and started again after `--restart-delay` seconds (default 1, the `RestartSec` of the unit); a prober on the route every 50 ms records the status and latency of each request; the run is preceded by `--warmup` seconds of load, and `--duration` must be at least `e_min_duration` (41 s at the default restart delay: kill at 30 % of the run, 10 s open window, restart, 2 s margin, 5 s to settle and a 10 s window to compare) | `E_recovered` (**`fail` when no request is answered 200 after the restart**; `not measured` only when the prober recorded nothing after the kill), `E_recovery_within_open_ms_plus_restart_time` (recovery within 10 s `open_ms` plus `--restart-delay` plus 2 s, the 2 s margin being the plan's choice), `E_no_gateway_rss_growth` (the median RSS of the **gateway process** from 5 s after the recovery on, at most 110 % of its median in the 10 s before the kill) and `E_no_gateway_fd_growth` (at most 8 more descriptors, same windows), both the plan's reading of "no growth", and `E_queue_empty_after_recovery` (`fail` when there is no sample after the recovery). The memory and descriptors of the restarted plugin server are in the result for information only: a fresh process says nothing about a leak. The latency of failures before and after the circuit opens (`failure_latency_ms`) is recorded and not judged |

Three limits of the script are by design and are recorded in the results, not hidden: the plugin server runs as a subprocess of the script from the checkout (the systemd restart, the watchdog and the unit's limits are checked on the VM by `plugin-smoke.sh`, not here); the responses are whatever the echo upstream answers (a few hundred bytes, as in `baseline.py`), not exactly 1 KiB, and the raw `oha` summary carries the actual size (decisions P9 and P13); and the gateway, the plugin server and `oha` share the host. The echo upstream runs in a process of its own, not in a thread of the script, or is an existing server given with `--upstream HOST:PORT`, for example on another machine, which takes its work off the processors that the gateway and the plugin server use. The `placement` key says which it was, because a profile with the upstream on the same host measures something else than one with the upstream elsewhere (decision P16). Memory: the gateway reports `process_resident_memory_bytes` with a fixed 4096-byte page, so on a host with larger pages its absolute value is off; the verdicts compare the gateway with itself, a ratio, so they are not affected, and the plugin server's memory is read from `ps` (kilobytes) and is exact.

- [ ] **Step 1: Write the test of the pure helpers**

These tests keep the arithmetic under the verdicts from changing unnoticed. They run with the rest of `tests/integration` (they need neither a release build nor `oha`) and import the script by path, so they fail until Step 2. They pass with the imports of the repository's test helpers stubbed (18 tests); they have not run inside the repository. They include the tests that must be able to fail: a gateway that never answers again fails the recovery verdicts, a gateway whose memory or descriptors grow fails (and the restarted server's small numbers do not hide it), an overload with no refused request fails, a run too short for scenario E is refused, and the script exits with 1 on a failed verdict. Create `tests/integration/test_plugin_profile.py`:

```python
"""The pure helpers of `tests/performance/plugin_profile.py`: percentiles, histogram bounds, verdicts, the recovery and
growth rules of scenario E, and metric parsing.

The script itself needs a release build and the load tool `oha` and is run by hand (spec section 16); these tests keep
the arithmetic that its verdicts rest on from changing unnoticed, and they show that a bad run does fail: a gateway
that never recovers, a gateway that grows, an overload that never happened, a run too short to tell. They run with the
rest of tests/integration."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "performance"))

import plugin_profile as profile  # noqa: E402

METRICS = """\
gatewayd_plugin_call_seconds_bucket{plugin="noop",le="0.0005"} 3
gatewayd_plugin_call_seconds_bucket{plugin="noop",le="0.001"} 10
gatewayd_plugin_call_seconds_bucket{plugin="noop",le="+Inf"} 12
gatewayd_plugin_call_seconds_bucket{plugin="other",le="0.0005"} 99
gatewayd_plugin_server_up{server="enrich"} 1
gatewayd_requests_total{route="noop",status_class="2xx",error="none"} 40
gatewayd_requests_total{route="noop",status_class="5xx",error="plugin_timeout"} 2
gatewayd_requests_total{route="plain",status_class="2xx",error="none"} 7
"""


def test_percentile_takes_the_value_at_the_rank_and_never_invents_one() -> None:
    assert profile.percentile([], 0.99) is None
    assert profile.percentile([5.0], 0.99) == 5.0
    assert profile.percentile([float(n) for n in range(1, 101)], 0.5) == 51.0
    assert profile.percentile([float(n) for n in range(1, 101)], 0.99) == 100.0
    assert profile.percentile([3.0, 1.0, 2.0], 0.95) == 3.0


def test_a_verdict_is_pass_at_the_limit_fail_above_it_and_not_measured_without_a_value() -> None:
    assert profile.judge(None, 1.5) == "not measured"
    assert profile.judge(1.5, 1.5) == "pass"
    assert profile.judge(1.6, 1.5) == "fail"
    assert profile.judge(0.9, 1.0, below=False) == "fail"
    assert profile.judge(1.0, 1.0, below=False) == "pass"


def test_buckets_are_read_for_one_plugin_only() -> None:
    cumulative = profile.buckets(METRICS, "gatewayd_plugin_call_seconds", 'plugin="noop"')
    assert cumulative == [(0.0005, 3.0), (0.001, 10.0), (float("inf"), 12.0)]


def test_the_upper_bound_is_the_first_bucket_that_holds_the_fraction_and_none_above_the_last_bound() -> None:
    cumulative = [(0.0005, 3.0), (0.001, 10.0), (float("inf"), 12.0)]
    assert profile.upper_bound(cumulative, 0.2) == 0.0005
    assert profile.upper_bound(cumulative, 0.5) == 0.001
    assert profile.upper_bound(cumulative, 0.99) is None  # 12 observations, 11.88 needed: only +Inf holds them
    assert profile.upper_bound([], 0.5) is None
    assert profile.upper_bound([(0.001, 0.0), (float("inf"), 0.0)], 0.5) is None


def test_a_histogram_difference_counts_only_what_happened_between_two_scrapes() -> None:
    before = [(0.0005, 1.0), (0.001, 4.0), (float("inf"), 4.0)]
    after = [(0.0005, 3.0), (0.001, 10.0), (float("inf"), 12.0)]
    assert profile.delta(before, after) == [(0.0005, 2.0), (0.001, 6.0), (float("inf"), 8.0)]


def test_counters_and_samples_are_summed_by_label() -> None:
    assert profile.counter(METRICS, "requests_total", route="noop") == 42.0
    assert profile.counter(METRICS, "requests_total", route="noop", status_class="5xx") == 2.0
    assert profile.counter(METRICS, "requests_total", route="missing") == 0.0
    assert profile.sample(METRICS, 'gatewayd_plugin_server_up{server="enrich"}') == 1.0
    assert profile.sample(METRICS, "gatewayd_nothing") is None


def test_milliseconds_and_the_load_tool_percentiles() -> None:
    assert profile.ms(None) is None
    assert profile.ms(0.0015) == 1.5
    assert profile.latency_ms({"latencyPercentiles": {"p99": 0.004}}, "p99") == 4.0
    assert profile.latency_ms({}, "p99") is None


RECOVERY_LIMIT_S = 13.0


def test_a_gateway_that_never_answers_again_fails_the_recovery_verdicts() -> None:
    assert profile.judge_recovery(True, None, RECOVERY_LIMIT_S) == {
        "E_recovered": "fail", "E_recovery_within_open_ms_plus_restart_time": "fail",
    }


def test_recovery_is_not_measured_only_when_nothing_was_probed_after_the_kill() -> None:
    assert set(profile.judge_recovery(False, None, RECOVERY_LIMIT_S).values()) == {"not measured"}


def test_recovery_passes_inside_the_limit_and_fails_after_it() -> None:
    assert profile.judge_recovery(True, 12.9, RECOVERY_LIMIT_S) == {
        "E_recovered": "pass", "E_recovery_within_open_ms_plus_restart_time": "pass",
    }
    late = profile.judge_recovery(True, 13.1, RECOVERY_LIMIT_S)
    assert late["E_recovered"] == "pass" and late["E_recovery_within_open_ms_plus_restart_time"] == "fail"


def row(rss: float, fds: float, plugin_rss: float = 1.0, plugin_fds: float = 1.0) -> dict:
    return {"gateway_rss_bytes": rss, "gateway_open_fds": fds, "plugin_rss_bytes": plugin_rss, "plugin_open_fds": plugin_fds}


def test_a_steady_gateway_passes_and_a_growing_one_fails_on_memory_and_on_descriptors() -> None:
    before = [row(100e6, 40), row(100e6, 40), row(101e6, 41)]
    steady = profile.gateway_growth(before, [row(103e6, 44), row(104e6, 45)])
    assert steady == {"E_no_gateway_rss_growth": "pass", "E_no_gateway_fd_growth": "pass"}
    grown = profile.gateway_growth(before, [row(125e6, 52), row(126e6, 53)])
    assert grown == {"E_no_gateway_rss_growth": "fail", "E_no_gateway_fd_growth": "fail"}
    only_fds = profile.gateway_growth(before, [row(100e6, 50)])
    assert only_fds == {"E_no_gateway_rss_growth": "pass", "E_no_gateway_fd_growth": "fail"}


def test_the_growth_verdicts_read_the_gateway_and_not_the_restarted_plugin_server() -> None:
    before = [row(100e6, 40, plugin_rss=80e6, plugin_fds=30)]
    after = [row(100e6, 40, plugin_rss=20e6, plugin_fds=9)]  # a fresh server is small: that must not hide anything
    assert set(profile.gateway_growth(before, after).values()) == {"pass"}
    grown = [row(150e6, 70, plugin_rss=20e6, plugin_fds=9)]  # the gateway grew while the new server is small
    assert set(profile.gateway_growth(before, grown).values()) == {"fail"}


def test_growth_fails_without_samples_after_the_recovery_and_is_not_measured_without_samples_before() -> None:
    assert set(profile.gateway_growth([row(100e6, 40)], []).values()) == {"fail"}
    assert set(profile.gateway_growth([], [row(100e6, 40)]).values()) == {"not measured"}
    assert set(profile.gateway_growth([{"gateway_rss_bytes": None, "gateway_open_fds": None}], [row(1, 1)]).values()) == {"not measured"}


def test_an_overload_that_refused_nothing_fails_and_a_slow_refusal_fails() -> None:
    assert profile.judge_overload([], 10.0) == "fail"
    assert profile.judge_overload([5.1, 5.2, 5.3], 10.0) == "pass"
    assert profile.judge_overload([5.1] * 98 + [20.0, 21.0], 10.0) == "fail"


def test_scenario_e_needs_time_for_the_circuit_the_restart_and_a_window_to_compare() -> None:
    # (open 10 s + restart 1 s + margin 2 s + settle 5 s + window 10 s) is 28 s after the kill, which is at 30 % of the run.
    assert profile.e_min_duration(1.0) == 41
    assert profile.e_min_duration(5.0) > profile.e_min_duration(1.0)
    assert 0.7 * profile.e_min_duration(1.0) >= 28


def test_overloaded_answers_are_read_from_the_access_log_after_the_offset_for_one_route(tmp_path: Path) -> None:
    lines = [
        {"route_id": "work", "plugin_error": "overloaded", "duration_ms": 5.5},
        {"route_id": "work", "plugin_error": "overloaded", "duration_ms": 6.5},
        {"route_id": "work", "duration_ms": 25.0},
        {"route_id": "plain", "plugin_error": "overloaded", "duration_ms": 1.0},
        {"route_id": "work", "plugin_error": "timeout", "duration_ms": 200.0},
    ]
    log = tmp_path / "access.log"
    log.write_text(json.dumps({"route_id": "work", "plugin_error": "overloaded", "duration_ms": 99.0}) + "\n")
    offset = log.stat().st_size
    with open(log, "a") as handle:
        handle.write("not json\n")
        handle.writelines(json.dumps(line) + "\n" for line in lines)
    gw = SimpleNamespace(log_path=log)
    assert profile.overloaded_durations(gw, offset, "work") == [5.5, 6.5]
    assert profile.overloaded_durations(gw, offset, "plain") == [1.0]


def run_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *extra: str) -> int:
    monkeypatch.setattr(sys, "argv", ["plugin_profile.py", "--output", str(tmp_path / "out.json"), "--oha", sys.executable, *extra])
    return profile.main()


def test_the_script_exits_with_one_when_a_scenario_e_verdict_fails_and_with_zero_when_all_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    never = {"verdicts": profile.judge_recovery(True, None, RECOVERY_LIMIT_S)}
    monkeypatch.setattr(profile, "scenario_e", lambda args: never)
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "60") == 1
    assert json.loads((tmp_path / "out.json").read_text())["verdicts"]["E_recovered"] == "fail"
    fine = {"verdicts": profile.judge_recovery(True, 12.0, RECOVERY_LIMIT_S)}
    monkeypatch.setattr(profile, "scenario_e", lambda args: fine)
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "60") == 0


def test_the_script_refuses_scenario_e_in_a_run_too_short_to_tell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(profile, "scenario_e", lambda args: pytest.fail("the scenario must not start"))
    assert run_main(monkeypatch, tmp_path, "--scenarios", "E", "--duration", "10") == 2
    assert "scenario E needs --duration of at least" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()
```

Run: `cd tests/integration && ../../.venv-e2e/bin/python -m pytest -q test_plugin_profile.py` (the virtualenv of the end-to-end tests, created as in `.github/workflows/rust.yml`: `python3 -m venv .venv-e2e` and the hash-checked install of `tests/integration/requirements.lock`; any environment with `httpx` and `pytest` works). Expected before Step 2: `ModuleNotFoundError: No module named 'plugin_profile'`.

- [ ] **Step 2: Create `tests/performance/plugin_profile.py`**

The file parses (`python3 -m py_compile`) and its helpers pass the tests of Step 1, but it has not been run against a real gateway: that needs a release build and `oha`, which Step 3 uses. Create it exactly as follows.

```python
"""FR-19 / C4 spec section 16: the latency profile of Python plugins, five scenarios.

Not part of CI. Needs the release binary (`cargo build --release --locked -p gatewayd`, or GATEWAYD_BIN), the
packages in tests/integration/requirements.txt and the load generator `oha` on PATH. The gateway and the real plugin
server (python/plugin-server, started from the checkout as a subprocess) run on this host. The upstream is an echo
server in a separate process on this host, or an existing one given with --upstream HOST:PORT (for example on another
machine, so that the upstream does not compete with the gateway for the processors). The load generator runs on this
host as well. The placement is written into the result, because it changes what the numbers mean. Results are written
as measured, pass or fail; nothing is hidden. Run it on the lab VM, once per architecture, with the defaults:

    python3 tests/performance/plugin_profile.py --output plugin-profile-amd64.json \
        [--rate 1000] [--duration 300] [--warmup 60] [--concurrency 32] [--scenarios ABCDE] [--oha oha] \
        [--upstream HOST:PORT]

A: route without a plugin (control). B: no-op plugin, one input header. C: plugin that waits 5 ms (async).
D: offered load at twice the capacity of the server, with a plugin-free route alongside; the answers to refused
requests are timed by the gateway (access log), not by a client. E: the server is killed during load and started again
after --restart-delay seconds (default 1, the `RestartSec` of the unit). Scenario E needs a run long enough to see the
circuit reopen and the gateway settle (see e_min_duration); it judges the memory and descriptors of the gateway
process, not those of the restarted server. It measures the gateway side only: the real systemd restart and the
watchdog are checked on the VM.

Memory: the gateway reports `process_resident_memory_bytes` with a fixed 4096-byte page factor, so its absolute value
can be off on a host with larger pages; the verdicts compare the gateway with itself (a ratio), which is not affected.
The server's memory is read from `ps` in kilobytes and is reported for information only.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from importlib import metadata
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

from conftest import Gateway, backend, make_config  # noqa: E402
from real_plugin_server import server_environment  # noqa: E402
from upstreams import EchoServer, free_port  # noqa: E402

HOST = {"host": "api.localhost"}
SERVER_ID = "enrich"

# The proposals of spec section 16, to be confirmed or revised by the first measured run.
B_STAGE_P95_MS, B_STAGE_P99_MS, B_E2E_P99_OVER_A_MS = 1.5, 4.0, 6.0
C_STAGE_P99_MS, ERROR_RATE = 10.0, 0.001
D_CONTROL_P99_FACTOR = 1.2
E_RECOVERY_MARGIN_S = 2.0  # this plan's margin for the circuit to notice the restart (spec: open_ms + restart time)
E_RSS_GROWTH, E_FD_GROWTH = 1.10, 8  # this plan's reading of "no growth" after recovery, for the gateway process
E_OPEN_MS = 10000  # circuit open_ms of the gateway for a plugin server (spec section 10)
E_SETTLE_S, E_WINDOW_S = 5.0, 10.0  # seconds after recovery before, and seconds before the kill and after the settle, that are compared

MANIFEST = {
    "id": "profile",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {
        "type": "object",
        "properties": {"work_ms": {"type": "integer", "minimum": 0, "maximum": 1000}},
        "required": ["work_ms"],
        "additionalProperties": False,
    },
}
SOURCE = '''"""Profile plugin: waits config.work_ms (async) and sets one header."""

import asyncio

from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue:
    work = request.config["work_ms"]
    if work:
        await asyncio.sleep(work / 1000)
    return Continue([Mutation.set("x-profile", "1")])
'''


# ---- the plugin server ---------------------------------------------------------------------------------


class PluginServer:
    """The real server as a subprocess. `kill()` is a crash, `start()` the restart systemd would do."""

    def __init__(self, max_in_flight: int = 64) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="zaaf-pp-", dir="/tmp"))  # short: socket paths are limited
        self.socket = str(self.directory / "enrich.sock")
        plugins = self.directory / "plugins"
        target = plugins / "profile"
        target.mkdir(parents=True)
        for path in (plugins, target):
            os.chmod(path, 0o755)  # the loader refuses group- or world-writable files
        (target / "manifest.json").write_text(json.dumps(MANIFEST))
        (target / "plugin.py").write_text(SOURCE)
        for path in target.iterdir():
            os.chmod(path, 0o644)
        self.config = self.directory / "server.json"
        self.config.write_text(json.dumps({"socket_path": self.socket, "plugin_dir": str(plugins), "max_in_flight": max_in_flight}))
        self.log_path = self.directory / "server.log"
        self.proc: subprocess.Popen[bytes] | None = None
        self.start()

    def start(self) -> None:
        with open(self.log_path, "ab") as log:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(self.config)],
                env=server_environment(), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"plugin server exited {self.proc.returncode}:\n{self.log_path.read_text()}")
            if self._accepts():
                return
            time.sleep(0.05)
        raise RuntimeError(f"plugin server did not listen within 15 s:\n{self.log_path.read_text()}")

    def _accepts(self) -> bool:
        import socket

        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(self.socket)
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()

    def rss_bytes(self) -> int | None:
        if self.proc is None or self.proc.poll() is not None:
            return None
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(self.proc.pid)], capture_output=True, text=True, check=False).stdout.strip()
        return int(out) * 1024 if out.isdigit() else None

    def open_fds(self) -> int | None:
        if self.proc is None or self.proc.poll() is not None:
            return None
        try:
            return len(os.listdir(f"/proc/{self.proc.pid}/fd"))
        except OSError:
            return None  # not Linux

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        shutil.rmtree(self.directory, ignore_errors=True)


# ---- gateway configuration -------------------------------------------------------------------------------


def binding(plugin_id: str, work_ms: int, owned: str, deadline_ms: int) -> dict:
    return {
        "id": plugin_id, "kind": "python", "server": SERVER_ID, "plugin": "profile", "config": {"work_ms": work_ms},
        "input_headers": ["x-user"], "owned_headers": [owned], "deadline_ms": deadline_ms,
        "failure_mode": "closed", "allow_reject": False,
    }


def gateway_config(port: int, upstream: str, socket_path: str, *, work_ms: int = 5, deadline_ms: int = 20, **server: object) -> dict:
    """Routes `/plain/`, `/noop/` (work 0 ms) and `/work/` (work `work_ms`), one plugin server."""
    doc = make_config(port, [backend("echo", upstream)], limits={"max_in_flight": 4096})
    template = doc["spec"]["routes"][0]

    def route(name: str, plugin_ids: list[str]) -> dict:
        return {**template, "id": name, "plugin_ids": plugin_ids, "matches": [{"path": {"type": "PathPrefix", "value": f"/{name}/"}, "methods": ["GET"]}]}

    doc["spec"]["routes"] = [route("plain", []), route("noop", ["noop"]), route("work", ["work"])]
    doc["spec"]["plugin_servers"] = [{"id": SERVER_ID, "socket_path": socket_path, **server}]
    doc["spec"]["plugins"] = [binding("noop", 0, "x-noop", deadline_ms), binding("work", work_ms, "x-work", deadline_ms)]
    return doc


# ---- measuring ---------------------------------------------------------------------------------------------


def sample(text: str, series: str) -> float | None:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def buckets(text: str, name: str, labels: str) -> list[tuple[float, float]]:
    out = []
    for line in text.splitlines():
        if line.startswith(f'{name}_bucket{{{labels},le="'):
            le = line.split('le="', 1)[1].split('"', 1)[0]
            out.append((float("inf") if le == "+Inf" else float(le), float(line.rsplit(" ", 1)[1])))
    return out


def delta(before: list[tuple[float, float]], after: list[tuple[float, float]]) -> list[tuple[float, float]]:
    seen = dict(before)
    return [(bound, count - seen.get(bound, 0.0)) for bound, count in after]


def upper_bound(cumulative: list[tuple[float, float]], q: float) -> float | None:
    """The upper bound of the first bucket that holds the fraction `q` of the observations (None: above the last bound)."""
    if not cumulative or cumulative[-1][1] <= 0:
        return None
    for bound, count in cumulative:
        if count >= q * cumulative[-1][1]:
            return None if bound == float("inf") else bound
    return None


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def ms(seconds: float | None) -> float | None:
    return None if seconds is None else seconds * 1000


def judge(value: float | None, limit: float, *, below: bool = True) -> str:
    if value is None:
        return "not measured"
    return "pass" if (value <= limit if below else value >= limit) else "fail"


def median(rows: list[dict], key: str) -> float | None:
    values = [row[key] for row in rows if row.get(key) is not None]
    return statistics.median(values) if values else None


def judge_recovery(probed: bool, recovery_s: float | None, limit_s: float) -> dict[str, str]:
    """`not measured` only when the prober saw nothing after the kill. A gateway that never answers 200 again fails."""
    names = ("E_recovered", "E_recovery_within_open_ms_plus_restart_time")
    if not probed:
        return dict.fromkeys(names, "not measured")
    if recovery_s is None:
        return dict.fromkeys(names, "fail")
    return {names[0]: "pass", names[1]: judge(recovery_s, limit_s)}


def gateway_growth(before_rows: list[dict], after_rows: list[dict]) -> dict[str, str]:
    """Memory and descriptors of the GATEWAY process, medians before the kill against medians after the recovery.

    No sample before the kill: not measured (the sampler never worked). Samples before but none after: fail, because
    nothing shows that the gateway is still there and healthy."""
    keys = {"E_no_gateway_rss_growth": "gateway_rss_bytes", "E_no_gateway_fd_growth": "gateway_open_fds"}
    before = {name: median(before_rows, key) for name, key in keys.items()}
    if None in before.values():
        return dict.fromkeys(keys, "not measured")
    after = {name: median(after_rows, key) for name, key in keys.items()}
    if None in after.values():
        return dict.fromkeys(keys, "fail")
    return {
        "E_no_gateway_rss_growth": judge(after["E_no_gateway_rss_growth"], before["E_no_gateway_rss_growth"] * E_RSS_GROWTH),
        "E_no_gateway_fd_growth": judge(after["E_no_gateway_fd_growth"], before["E_no_gateway_fd_growth"] + E_FD_GROWTH),
    }


def judge_overload(durations_ms: list[float], limit_ms: float) -> str:
    """No refused request at all means the overload was never reached: that is a failed run, not a pass."""
    return "fail" if not durations_ms else judge(percentile(durations_ms, 0.99), limit_ms)


def e_min_duration(restart_delay: float) -> int:
    """Shortest --duration for scenario E: the kill is at 30 % of the run; after it the circuit stays open for
    `open_ms`, the server is away `restart_delay`, then come the margin, the settle time and a window to compare."""
    after_kill = E_OPEN_MS / 1000 + restart_delay + E_RECOVERY_MARGIN_S + E_SETTLE_S + E_WINDOW_S
    return int(after_kill / 0.7) + 1


class Sampler(threading.Thread):
    """Gateway and plugin-server samples every `period` seconds: memory, descriptors, server state."""

    def __init__(self, gw: Gateway, server: PluginServer, period: float = 1.0) -> None:
        super().__init__(daemon=True)
        self.gw, self.server, self.period = gw, server, period
        self.stop_event = threading.Event()
        self.samples: list[dict] = []

    def run(self) -> None:
        series = f'{{server="{SERVER_ID}"}}'
        while not self.stop_event.wait(self.period):
            try:
                text = self.gw.metrics()
            except Exception:
                continue
            self.samples.append({
                "t": time.time(),
                "gateway_rss_bytes": sample(text, "process_resident_memory_bytes"),
                "gateway_open_fds": sample(text, "process_open_fds"),
                "plugin_rss_bytes": self.server.rss_bytes(),
                "plugin_open_fds": self.server.open_fds(),
                "queue_depth": sample(text, f"gatewayd_plugin_server_queue_depth{series}"),
                "in_flight": sample(text, f"gatewayd_plugin_server_in_flight{series}"),
                "circuit_state": sample(text, f"gatewayd_plugin_circuit_state{series}"),
                "server_up": sample(text, f"gatewayd_plugin_server_up{series}"),
            })

    def finish(self) -> list[dict]:
        self.stop_event.set()
        self.join()
        return self.samples


class Prober(threading.Thread):
    """One request at a time on one route, every `interval` seconds: (time, status, code, latency ms)."""

    def __init__(self, url: str, interval: float) -> None:
        super().__init__(daemon=True)
        self.url, self.interval = url, interval
        self.stop_event = threading.Event()
        self.results: list[tuple[float, int, str | None, float]] = []

    def run(self) -> None:
        with httpx.Client(timeout=5) as client:
            while not self.stop_event.wait(self.interval):
                started = time.monotonic()
                try:
                    response = client.get(self.url, headers=HOST)
                    code = response.json().get("code") if response.status_code >= 500 else None
                    status = response.status_code
                except (httpx.HTTPError, ValueError):
                    status, code = 0, None
                self.results.append((time.time(), status, code, (time.monotonic() - started) * 1000))

    def finish(self) -> list[tuple[float, int, str | None, float]]:
        self.stop_event.set()
        self.join()
        return self.results


def start_oha(oha: str, url: str, rate: int, seconds: int, concurrency: int) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [oha, "-q", str(rate), "-c", str(concurrency), "-z", f"{seconds}s", "--no-tui", "--output-format", "json", "-H", "host: api.localhost", url],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def finish_oha(proc: subprocess.Popen[str]) -> dict:
    stdout, stderr = proc.communicate()
    return json.loads(stdout) if stdout.strip().startswith("{") else {"stderr": stderr, "returncode": proc.returncode}


def latency_ms(raw: dict, key: str) -> float | None:
    value = (raw.get("latencyPercentiles") or {}).get(key)
    return None if value is None else float(value) * 1000


def access_lines(gw: Gateway, offset: int):
    """The access-log lines after `offset`, one at a time: a run of minutes writes a large file."""
    with open(gw.log_path, "rb") as handle:
        handle.seek(offset)
        for raw in handle:
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict):
                yield line


def stage_values(gw: Gateway, offset: int, route: str) -> list[float]:
    """`stage_ms.plugin` of every access-log line of `route` after `offset` (exact, unlike the histogram)."""
    values = []
    for line in access_lines(gw, offset):
        stage = (line.get("stage_ms") or {}).get("plugin")
        if line.get("route_id") == route and stage is not None:
            values.append(float(stage))
    return values


def overloaded_durations(gw: Gateway, offset: int, route: str) -> list[float]:
    """`duration_ms` of the requests of `route` that the gateway refused as overloaded, as the gateway timed them."""
    return [
        float(line["duration_ms"]) for line in access_lines(gw, offset)
        if line.get("route_id") == route and line.get("plugin_error") == "overloaded" and line.get("duration_ms") is not None
    ]


def counter(text: str, name: str, **labels: str) -> float:
    total = 0.0
    for line in text.splitlines():
        if line.startswith(f"gatewayd_{name}") and all(f'{k}="{v}"' in line for k, v in labels.items()):
            total += float(line.rsplit(" ", 1)[1])
    return total


def report(gw: Gateway, raw: dict, route: str, plugin_id: str | None,
           before: str, after: str, offset: int, trend: list[dict]) -> dict:
    requests = counter(after, "requests_total", route=route) - counter(before, "requests_total", route=route)
    errors = sum(
        float(line.rsplit(" ", 1)[1]) for line in after.splitlines()
        if line.startswith("gatewayd_requests_total{") and f'route="{route}"' in line and 'status_class="5xx"' in line
    ) - sum(
        float(line.rsplit(" ", 1)[1]) for line in before.splitlines()
        if line.startswith("gatewayd_requests_total{") and f'route="{route}"' in line and 'status_class="5xx"' in line
    )
    out: dict = {
        "oha_status_codes": raw.get("statusCodeDistribution"),
        "oha_latency_ms": {key: latency_ms(raw, key) for key in ("p50", "p95", "p99", "p99.9")},
        "oha_requests_per_second": (raw.get("summary") or {}).get("requestsPerSec"),
        "gateway_requests": requests,
        "gateway_5xx": errors,
        "gateway_error_rate": errors / requests if requests else None,
        "access_log_dropped": counter(after, "access_log_dropped_total") - counter(before, "access_log_dropped_total"),
        "gateway_build_info": next((line for line in after.splitlines() if line.startswith("gatewayd_build_info")), None),
        "trend": trend,
    }
    if plugin_id:
        stage = stage_values(gw, offset, route)
        diff = delta(buckets(before, "gatewayd_plugin_call_seconds", f'plugin="{plugin_id}"'),
                     buckets(after, "gatewayd_plugin_call_seconds", f'plugin="{plugin_id}"'))
        out["plugin_stage_ms"] = {"lines": len(stage), "p50": percentile(stage, 0.5), "p95": percentile(stage, 0.95), "p99": percentile(stage, 0.99)}
        out["plugin_call_seconds_bucket_bound_ms"] = {"p95": ms(upper_bound(diff, 0.95)), "p99": ms(upper_bound(diff, 0.99))}
        out["plugin_failures"] = counter(after, "plugin_failures_total", route=route) - counter(before, "plugin_failures_total", route=route)
    return out


def measure(oha: str, gw: Gateway, server: PluginServer, route: str, plugin_id: str | None, args: argparse.Namespace) -> dict:
    url = f"http://127.0.0.1:{gw.port}/{route}/x"
    if args.warmup:
        finish_oha(start_oha(oha, url, args.rate, args.warmup, args.concurrency))
    before, offset = gw.metrics(), gw.log_path.stat().st_size
    sampler = Sampler(gw, server)
    sampler.start()
    raw = finish_oha(start_oha(oha, url, args.rate, args.duration, args.concurrency))
    trend = sampler.finish()
    return report(gw, raw, route, plugin_id, before, gw.metrics(), offset, trend)


# ---- scenarios ---------------------------------------------------------------------------------------------


class Upstream:
    """`--upstream HOST:PORT`: an existing server, neither started nor stopped here. Otherwise an echo server in a
    process of its own on this host, so that its work is not done by the threads of the load script."""

    def __init__(self, external: str | None) -> None:
        self.proc: subprocess.Popen[str] | None = None
        if external:
            self.address = external
            return
        self.proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve-echo"], stdout=subprocess.PIPE, text=True)
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline().strip()
        if not line:
            raise RuntimeError("the echo upstream did not report an address")
        self.address = line

    def close(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


def serve_echo() -> int:
    """Child mode of this script: an echo upstream that prints its address and runs until it is terminated."""
    upstream = EchoServer("profile", quiet=True)
    print(upstream.address, flush=True)
    threading.Event().wait()
    return 0


def with_gateway(config_for, args, body):
    """Runs `body(gw, server)` against a fresh upstream, plugin server and gateway; everything is stopped after."""
    upstream = Upstream(args.upstream)
    server = None
    workdir = Path(tempfile.mkdtemp(prefix="zaaf-profile-"))
    gw = None
    try:
        server = PluginServer(max_in_flight=config_for.get("server_max_in_flight", 64))
        port = free_port()
        gw = Gateway(gateway_config(port, upstream.address, server.socket, **config_for.get("config", {})), workdir)
        return body(gw, server)
    finally:
        if gw is not None:
            gw.stop()
        if server is not None:
            server.stop()
        upstream.close()
        shutil.rmtree(workdir, ignore_errors=True)


def scenarios_abc(args: argparse.Namespace) -> dict:
    def body(gw: Gateway, server: PluginServer) -> dict:
        return {
            "A": measure(args.oha, gw, server, "plain", None, args) if "A" in args.scenarios else None,
            "B": measure(args.oha, gw, server, "noop", "noop", args) if "B" in args.scenarios else None,
            "C": measure(args.oha, gw, server, "work", "work", args) if "C" in args.scenarios else None,
        }

    return with_gateway({}, args, body)


def scenario_d(args: argparse.Namespace) -> dict:
    """Offered load at 2x capacity: 8 in flight and 20 ms of work give 400 requests/s; 800 are offered.

    The answers to refused requests are timed by the gateway (`duration_ms` of the access-log lines that carry
    `plugin_error: overloaded`), not by a client thread of this script, which would add its own scheduling delay.
    The plugin-free control runs for the same time and at the same rate once idle and once alongside the overload."""
    capacity, work_ms, queue_timeout_ms = 400, 20, 5

    def body(gw: Gateway, server: PluginServer) -> dict:
        control_url = f"http://127.0.0.1:{gw.port}/plain/x"
        idle = finish_oha(start_oha(args.oha, control_url, 200, args.duration, 8))
        before, offset = gw.metrics(), gw.log_path.stat().st_size
        sampler = Sampler(gw, server)
        sampler.start()
        loaded = start_oha(args.oha, f"http://127.0.0.1:{gw.port}/work/x", 2 * capacity, args.duration, 64)
        control = start_oha(args.oha, control_url, 200, args.duration, 8)
        loaded_raw, control_raw = finish_oha(loaded), finish_oha(control)
        trend = sampler.finish()
        refused = overloaded_durations(gw, offset, "work")
        out = report(gw, loaded_raw, "work", "work", before, gw.metrics(), offset, trend)
        out.update({
            "capacity_requests_per_second": capacity,
            "offered_requests_per_second": 2 * capacity,
            "overloaded_answer_ms": {"source": "access log duration_ms", "count": len(refused), "p50": percentile(refused, 0.5), "p99": percentile(refused, 0.99)},
            "control_idle_p99_ms": latency_ms(idle, "p99"),
            "control_under_load_p99_ms": latency_ms(control_raw, "p99"),
        })
        out["verdicts"] = {
            "D_overload_answered_within_queue_timeout_plus_5_ms": judge_overload(refused, queue_timeout_ms + 5),
            "D_control_p99_within_20_percent_of_idle": judge(
                out["control_under_load_p99_ms"],
                (out["control_idle_p99_ms"] or 0) * D_CONTROL_P99_FACTOR) if out["control_idle_p99_ms"] else "not measured",
        }
        return out

    config = {"work_ms": work_ms, "deadline_ms": 200, "max_in_flight": 8, "queue_capacity": 8, "queue_timeout_ms": queue_timeout_ms}
    return with_gateway({"server_max_in_flight": 8, "config": config}, args, body)


def scenario_e(args: argparse.Namespace) -> dict:
    """The server is killed at 30 % of the run and started again `restart_delay` seconds later.

    Verdicts: the gateway answers 200 again (a gateway that never does fails the run), it does so within
    open_ms + restart time + margin, and the GATEWAY process shows no memory or descriptor growth. The numbers of the
    restarted plugin server are reported for information: a fresh process says nothing about leaks."""

    def body(gw: Gateway, server: PluginServer) -> dict:
        url = f"http://127.0.0.1:{gw.port}/noop/x"
        if args.warmup:
            finish_oha(start_oha(args.oha, url, args.rate, args.warmup, args.concurrency))
        before, offset = gw.metrics(), gw.log_path.stat().st_size
        prober = Prober(url, 0.05)
        sampler = Sampler(gw, server, 0.5)
        sampler.start()
        prober.start()
        load = start_oha(args.oha, url, args.rate, args.duration, args.concurrency)
        time.sleep(args.duration * 0.3)
        killed_at = time.time()
        server.kill()
        time.sleep(args.restart_delay)
        server.start()
        restarted_at = time.time()
        raw = finish_oha(load)
        results, trend = prober.finish(), sampler.finish()
        probes_after_kill = [r for r in results if r[0] >= killed_at]
        failures = [r for r in probes_after_kill if r[1] != 200]
        recoveries = [r[0] for r in results if r[0] >= restarted_at and r[1] == 200]
        recovered_at = min(recoveries) if recoveries else None
        # Failures before the circuit opened wait for the deadline; after that they are answered at once.
        first_failure = min((r[0] for r in failures), default=None)
        opened = [s["t"] for s in trend if s["t"] >= killed_at and s.get("circuit_state") == 2]
        slow = [r[3] for r in failures if not opened or r[0] < min(opened)]
        fast = [r[3] for r in failures if opened and r[0] >= min(opened)]
        before_kill = [s for s in trend if killed_at - E_WINDOW_S <= s["t"] < killed_at]
        after_recovery = [s for s in trend if recovered_at is not None and s["t"] >= recovered_at + E_SETTLE_S]
        out = report(gw, raw, "noop", "noop", before, gw.metrics(), offset, trend)
        out.update({
            "killed_at": killed_at, "restarted_at": restarted_at, "restart_delay_s": args.restart_delay,
            "probes_after_kill": len(probes_after_kill),
            "first_failure_after_kill_s": None if first_failure is None else first_failure - killed_at,
            "recovery_from_kill_s": None if recovered_at is None else recovered_at - killed_at,
            "failure_latency_ms": {"before_circuit_open_max": max(slow, default=None), "after_circuit_open_p99": percentile(fast, 0.99)},
            "gateway_rss_bytes_before_after": [median(before_kill, "gateway_rss_bytes"), median(after_recovery, "gateway_rss_bytes")],
            "gateway_open_fds_before_after": [median(before_kill, "gateway_open_fds"), median(after_recovery, "gateway_open_fds")],
            "plugin_server_rss_bytes_before_after_information_only": [median(before_kill, "plugin_rss_bytes"), median(after_recovery, "plugin_rss_bytes")],
            "plugin_server_open_fds_before_after_information_only": [median(before_kill, "plugin_open_fds"), median(after_recovery, "plugin_open_fds")],
            "queue_depth_after_recovery": median(after_recovery, "queue_depth"),
        })
        out["verdicts"] = {
            **judge_recovery(bool(probes_after_kill), out["recovery_from_kill_s"], E_OPEN_MS / 1000 + args.restart_delay + E_RECOVERY_MARGIN_S),
            **gateway_growth(before_kill, after_recovery),
            "E_queue_empty_after_recovery": judge(out["queue_depth_after_recovery"], 0) if after_recovery else "fail",
        }
        return out

    return with_gateway({}, args, body)


# ---- main ----------------------------------------------------------------------------------------------------


def versions(oha: str, results: dict) -> dict:
    def package(name: str) -> str | None:
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            return None

    return {
        "gatewayd": next((r["gateway_build_info"] for r in results.values() if r and r.get("gateway_build_info")), None),
        "oha": subprocess.run([oha, "--version"], capture_output=True, text=True, check=False).stdout.strip(),
        "python": platform.python_version(),
        "grpcio": package("grpcio"),
        "protobuf": package("protobuf"),
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpus": os.cpu_count(),
        "commit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=False).stdout.strip(),
    }


def results_upstream(args: argparse.Namespace) -> str:
    return f"external {args.upstream}" if args.upstream else "this host, separate process"


def verdicts_abc(results: dict) -> dict:
    out: dict[str, str] = {}
    a, b, c = results.get("A"), results.get("B"), results.get("C")
    if a:
        out["A_error_rate"] = judge(a["gateway_error_rate"], ERROR_RATE)
    if b:
        stage = b["plugin_stage_ms"]
        out["B_stage_p95_ms"] = judge(stage["p95"], B_STAGE_P95_MS)
        out["B_stage_p99_ms"] = judge(stage["p99"], B_STAGE_P99_MS)
        out["B_error_rate"] = judge(b["gateway_error_rate"], ERROR_RATE)
        if a and a["oha_latency_ms"]["p99"] is not None and b["oha_latency_ms"]["p99"] is not None:
            out["B_end_to_end_p99_over_A_ms"] = judge(b["oha_latency_ms"]["p99"] - a["oha_latency_ms"]["p99"], B_E2E_P99_OVER_A_MS)
    if c:
        out["C_stage_p99_ms"] = judge(c["plugin_stage_ms"]["p99"], C_STAGE_P99_MS)
        out["C_error_rate"] = judge(c["gateway_error_rate"], ERROR_RATE)
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=300, help="seconds per scenario")
    parser.add_argument("--warmup", type=int, default=60, help="seconds, scenarios A to C")
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--scenarios", default="ABCDE")
    parser.add_argument("--restart-delay", type=float, default=1.0)
    parser.add_argument("--oha", default="oha")
    parser.add_argument("--upstream", metavar="HOST:PORT", help="an existing upstream; default: an echo server in a separate process here")
    parser.add_argument("--serve-echo", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve_echo:
        return serve_echo()
    if shutil.which(args.oha) is None:
        print(f"error: load generator `{args.oha}` not found; install oha or pass --oha", file=sys.stderr)
        return 2
    if "E" in args.scenarios and args.duration < e_min_duration(args.restart_delay):
        print(
            f"error: scenario E needs --duration of at least {e_min_duration(args.restart_delay)} s with --restart-delay "
            f"{args.restart_delay}: the circuit stays open {E_OPEN_MS // 1000} s after the kill and the gateway is then compared "
            "with itself after it settled; a shorter run cannot show recovery or growth",
            file=sys.stderr,
        )
        return 2
    results: dict = {}
    if set("ABC") & set(args.scenarios):
        results.update(scenarios_abc(args))
    if "D" in args.scenarios:
        results["D"] = scenario_d(args)
    if "E" in args.scenarios:
        results["E"] = scenario_e(args)
    verdicts = verdicts_abc(results)
    for name in "DE":
        verdicts.update((results.get(name) or {}).get("verdicts", {}))
    document = {
        "versions": versions(args.oha, results),
        "profile": {"rate": args.rate, "duration_s": args.duration, "warmup_s": args.warmup, "concurrency": args.concurrency, "scenarios": args.scenarios, "restart_delay_s": args.restart_delay},
        "placement": {
            "gateway": "this host, subprocess", "plugin_server": "this host, subprocess", "load_generator": "this host, subprocess",
            "upstream": results_upstream(args),
        },
        "scenarios": results,
        "verdicts": verdicts,
    }
    args.output.write_text(json.dumps(document, indent=2))
    print(json.dumps(verdicts, indent=2))
    return 0 if "fail" not in verdicts.values() else 1


if __name__ == "__main__":
    raise SystemExit(main())
```

```bash
python3 -m py_compile tests/performance/plugin_profile.py
cd tests/integration && ../../.venv-e2e/bin/python -m pytest -q test_plugin_profile.py
```

Expected: no output from `py_compile`, then `18 passed`.

- [ ] **Step 3: A short local run (a smoke test, not a recorded result)**

It checks that the script starts a gateway, a plugin server and an upstream process, that `oha` runs, and that the JSON has the shape above. Needs `cargo build --release --locked -p gatewayd` and `oha` (`brew install oha` on macOS, or the project's release from its repository on Linux). Scenario E needs a longer run than the others (see its row), so the smoke is two runs:

```bash
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python tests/performance/plugin_profile.py --output /tmp/plugin-profile-smoke-abcd.json \
  --scenarios ABCD --rate 200 --duration 10 --warmup 2 --concurrency 8
.venv-e2e/bin/python tests/performance/plugin_profile.py --output /tmp/plugin-profile-smoke-e.json \
  --scenarios E --rate 200 --duration 45 --warmup 5 --concurrency 8
.venv-e2e/bin/python tests/performance/plugin_profile.py --output /tmp/plugin-profile-smoke-short.json \
  --scenarios E --duration 10; echo "exit $?"
```

Expected: the first two runs print the verdict table as JSON and write their files, the third prints that scenario E needs a longer `--duration`, writes nothing and prints `exit 2`. The verdicts at this size are not a result (a laptop under other load may print `fail` for B or D); what must hold is that no verdict is missing for a scenario that ran, `plugin_stage_ms.lines` is greater than 0 for B, C and E, `access_log_dropped` is 0, D has `overloaded_answer_ms.count` greater than 0, and E has `recovery_from_kill_s` set, a `gateway_rss_bytes_before_after` pair with two numbers and `E_recovered` `pass`. In `placement`, `upstream` reads `this host, separate process`. The failing cases (a gateway that never answers again, one that grows) cannot be produced on purpose with a healthy gateway; the helper tests of Step 1 are what shows that they fail. When something is wrong in the script, fix the script and say so in the task report. Delete the smoke output (`rm /tmp/plugin-profile-smoke-*.json`); it is not committed.

- [ ] **Step 4: Documents**

`README.md`: insert this paragraph and block directly before the line `CI runs the same steps on Linux amd64 and arm64. Upstream h2c is verified there and on macOS arm64.`:

```markdown
`tests/performance/plugin_profile.py` runs the latency profile of Python plugins (C4 spec section 16) in five scenarios: A a route without a plugin, B a no-op plugin with one input header, C a plugin that waits 5 ms, D load at twice the capacity of the plugin server, E the plugin server killed and restarted under load. It starts its own gateway, echo upstream (a separate process, or the one named with `--upstream`) and real plugin server (from the checkout, not through systemd) and needs what `baseline.py` needs:

```sh
python3 tests/performance/plugin_profile.py --output plugin-profile.json [--rate 1000] [--duration 300] [--warmup 60] [--concurrency 32] [--scenarios ABCDE] [--restart-delay 1.0] [--upstream HOST:PORT]
```

The plugin stage is judged on the exact `stage_ms.plugin` of the access log, because the buckets of `gatewayd_plugin_call_seconds` are too coarse for a 1.5 ms target (their bounds are reported beside it). Scenario E needs `--duration` of at least 41 s and judges the memory and descriptors of the gateway process; a gateway that does not recover is a `fail`. The verdicts (`pass`, `fail`, `not measured`) are printed and stored with the raw output, and the exit status is 1 when one is `fail`. It is not part of CI. Run it on the lab VM, once per architecture; recorded runs are kept in `docs/evidence/python-plugin-c4d/`.
```

Replace the row at line 326, `| `tests/performance/` | NFR-02/03 baseline load script (not in CI) |`, by `| `tests/performance/` | NFR-02/03 baseline load script and the Python plugin latency profile (neither runs in CI) |`.

`.github/workflows/rust.yml`: the helper tests of this task import `tests/performance/plugin_profile.py`, which no path filter named, so a change to the script alone would not have started them. In both `paths:` lists (`push` and `pull_request`) add, after the line `- "tests/integration/**"`, the line `      - "tests/performance/plugin_profile.py"` (six spaces). Check the file is valid YAML as in Task 2.

`docs/OPERATIONS.md` line 452 (the known limitation about the baseline): append to the end of the bullet ` The Python plugin latency profile (`tests/performance/plugin_profile.py`) has not been recorded on the lab VM yet; its targets are proposals until a recorded run confirms or revises them.`

- [ ] **Step 5: Commit**

```bash
git add tests/performance/plugin_profile.py tests/integration/test_plugin_profile.py README.md docs/OPERATIONS.md .github/workflows/rust.yml
git commit -m "test(performance): latency profile for Python plugins"
```

---
### Task 6: Document reconciliation

This task makes the documents say what the code now does. It changes no code. The spec is amended in place with a dated section (decision P11), the Indonesian documents stay in Indonesian, the English ones in English. Every old text below was read in the repository; if a line has moved, search for the quoted text.

**Files:**
- Modify: `docs/design/specs/2026-12-16-python-plugin-c4-design.md`, `docs/design/specs/2026-12-15-edge-policies-e1-design.md`
- Modify: `docs/TECHNICAL_DESIGN.md` (section 12 and the table of section 17), `docs/IMPLEMENTATION_PLAN.md` (line 221), `docs/ACCEPTANCE_MATRIX.md` (FR-19, line 27), `docs/PROJECT_STRUCTURE.md` (lines 40, 44 to 46, 100), `docs/DOCUMENTATION_CHANGELOG.md`, `docs/adr/DECISIONS.md`, `README.md` (line 180), `examples/standalone/README.md` (line 25)

**Interfaces:**
- Consumes: the behaviour of Tasks 1 to 5 (names of files, codes, commands).
- Produces: the amended spec (section 9.2, section 11.1, section 12, a new section 23), E1's request-order row 10, TECHNICAL_DESIGN section 12 and a new row in section 17, ADR-021, ADR-020's follow-ups, and a changelog entry. Nothing in them contradicts the code.

- [ ] **Step 1: The C4 spec (`docs/design/specs/2026-12-16-python-plugin-c4-design.md`, English)**

Edit these texts exactly.

1. Section 9.2, bullet **Message sizes.** Replace `the response is bounded by `max_response_bytes` through the client's decoding limit; the server enforces `max_request_bytes` on receive.` by `an `Execute` response is bounded by `max_response_bytes` through the client's decoding limit; a `Describe` answer is read under a fixed limit of 1 MiB (`MAX_DESCRIBE_BYTES` in the client), because the handshake does not depend on a plugin's limits and C4b shipped with that limit, and the server refuses to start with a `Describe` answer above it (ADR-020, item 1; amended 2026-12-24); the server enforces `max_request_bytes` on receive.`
2. Section 11.1, last paragraph. Replace `(warnings), and the managed NACK `PLUGIN_MANAGED_UNSUPPORTED` (§12).` by `(warnings). The managed NACK for a plugin socket outside the allowed roots is the existing `PATH_NOT_ALLOWED` (§12); the interim code `PLUGIN_MANAGED_UNSUPPORTED` of C4b is gone.`
3. Section 12, bullet **Canary and ACK.** Replace the bold lead-in `**Canary and ACK (C4d behaviour; until then a managed node refuses `plugin_servers` with `PLUGIN_MANAGED_UNSUPPORTED`, see the next bullet).**` by `**Canary and ACK.**`.
4. Section 12, bullet **Path confinement.** Replace the lead-in `**Path confinement (D9, C4d).** With C3b, every` by `**Path confinement (D9).** Every`, and replace the last two sentences (from `Until C4d adds this check,` to `adds the `allowed_roots` check.`) by `C4b kept a managed node refusing any snapshot that contains `plugin_servers` (`PLUGIN_MANAGED_UNSUPPORTED`, D9 B) so that no node served a socket path nobody confined; C4d removed that refusal when it added the check. The node's own admin socket is refused even inside a root, because the bootstrap owns it and a publisher must not be able to aim the node's plugin client at its own admin API.`
5. Section 12, bullet **Offline restart.** Replace the whole bullet by:

   `- **Offline restart (C3b cache).** A node that restarts with the control plane down loads its cached snapshot, then runs the D7 handshake like any start. With the plugin server down the cached apply fails with `PLUGIN_UNAVAILABLE` (the event `cache_apply_failed` with that error code); the node stays up without a listener and keeps waiting for the control plane, and a SIGHUP applies the cache once the plugin server is back, as for any cached apply that fails (for example a missing TLS key). It does not exit 3 and systemd does not retry it (amended 2026-12-24: the C4d implementation follows the existing cache path, and a retry loop would hide a missing server behind restarts). Nothing retries on its own, so the runbook asks for an alert on readiness `no_snapshot` that lasts longer than five minutes and names `systemctl reload gatewayd-managed` as the recovery. Unit ordering (`After=`) matters; a cache whose bindings are all fail-open starts with a warning.`
6. Section 5.4, in the unit list: replace `` `RuntimeDirectory=gateway-plugin`, `RuntimeDirectoryMode=0750`, `ConfigurationDirectory=gateway-plugin` `` by `` `RuntimeDirectory=gateway-plugin`, `RuntimeDirectoryMode=0750`, `RuntimeDirectoryPreserve=yes` (a managed node lists the directory in `files.allowed_roots`, and `gatewayd check --managed` refuses a root that does not exist), `ConfigurationDirectory=gateway-plugin` ``.
7. Append at the end of the file (after the last paragraph of section 22) a new section:

```markdown

## 23. Amendments

Changes to this spec after it was merged. Each one records what the implementation did and why.

- **2026-12-24, C4d.**
  - Section 9.2: a `Describe` answer is read under a fixed 1 MiB limit, not under `max_response_bytes` (ADR-020 item 1).
  - Section 12: the offline restart with the plugin server down waits and applies on SIGHUP; it does not exit 3 (ADR-021 item 4). The interim code `PLUGIN_MANAGED_UNSUPPORTED` is removed (ADR-021 item 1). The node's admin socket cannot be a plugin socket (ADR-021 item 2).
  - Section 16: the plugin stage is judged on the exact `stage_ms.plugin` of the access log, because the buckets of `gatewayd_plugin_call_seconds` (0.5 ms to 1 s, in steps) cannot resolve a 1.5 ms target; the bucket bounds are reported beside it. The plugin server of the profile runs as a subprocess of the script, the echo upstream runs in a process of its own on the same host (or elsewhere, with `--upstream`; the result records which), and the responses are those of the echo upstream (a few hundred bytes, as in `baseline.py`), not exactly 1 KiB. The answers to refused requests in scenario D are timed by the gateway (`duration_ms` in the access log), not by a client. The thresholds of scenario E that section 16 leaves open (a 2 s recovery margin, the gateway's own RSS within 110 % and at most 8 more descriptors after recovery, a gateway that never recovers is a failure) are the profile script's own (ADR-021 item 7).
  - Section 5.4: `gateway-plugin.service` has `RuntimeDirectoryPreserve=yes` so that `/run/gateway-plugin`, an allowed root of a managed node, exists whenever the node is checked (ADR-021 item 5).
```

Check: `grep -n RuntimeDirectoryPreserve docs/design/specs/2026-12-16-python-plugin-c4-design.md` prints the lines of section 5.4 and of the amendment, and `grep -n PLUGIN_MANAGED_UNSUPPORTED docs/design/specs/2026-12-16-python-plugin-c4-design.md` now prints only the lines of the new text in sections 11.1, 12 and 23 (the history it describes).

- [ ] **Step 2: The E1 spec (`docs/design/specs/2026-12-15-edge-policies-e1-design.md`, English)**

1. Line 16 (the "Request order" row of the summary table): replace `→ Lua plugins →` by `→ Lua and Python plugins →`.
2. Row 10 of the request-order table, replace
   `| 10 | Lua plugins (input per below) | `request_filter` | 500 `plugin_failed`, 503 `plugin_overloaded` |`
   by
   `| 10 | Plugins, Lua and Python, in `plugin_ids` order (input per below; a Python plugin sees only the headers its binding lists) | `request_filter` | 500 `plugin_failed`, 503 `plugin_overloaded`, `plugin_timeout`, `plugin_unavailable` |`
3. At the end of the paragraph that starts `**Lua plugins and the rewrite** *(spec)*.` append ` Python plugins (C4) see the same effective path and the request headers after the request header modifier, limited to the headers each binding lists (C4 spec section 4.1).`

- [ ] **Step 3: `docs/TECHNICAL_DESIGN.md` (Indonesian)**

Section 12 (heading `## 12. Plugin Python eksternal`): replace its three paragraphs (from `` `plugin.proto` hanya mendukung `` to `` ... yang sudah dievaluasi. ``) by:

```markdown
`plugin.proto` mendukung `BEFORE_UPSTREAM` pada M2 (`Execute` dan `Describe`). Request berisi method, path efektif tanpa query, route ID, request ID, header yang dipilih tiap binding (`input_headers`; `authorization`, `proxy-authorization` dan `cookie` tidak pernah dikirim) dan sisa timeout. Tidak ada body atau credential default. Hasil berupa continue atau reject dan mutation (`set`, `append`, `remove`) yang divalidasi seperti Lua, dengan satu tambahan: tiap binding menyatakan `owned_headers`, satu-satunya header yang boleh diubah plugin. Reject hanya diterima bila binding menetapkan `allow_reject: true` (status 4xx, body dan header terbatas).

Default per server: UDS lokal, maksimal 64 in-flight, antrean 128 dengan batas tunggu 5 ms, request 32 KiB, jawaban 16 KiB, circuit terbuka 10 detik setelah 5 kegagalan beruntun yang dihitung. Default per binding: deadline 20 ms dan `failure_mode: closed`. Gateway membaca jawaban `Describe` dengan batas tetap 1 MiB, bukan `max_response_bytes`. Server berjalan sebagai unit systemd terpisah (`gateway-plugin.service`, user `gateway-plugin`, tanpa credential CP, DB atau admin); `gatewayd` tidak pernah memulai, menghentikan atau me-restart-nya. Server dan SDK ada di `python/plugin-server`.

Handler plugin berupa fungsi `async` dalam satu event loop; RPC deadline dan cancellation menghentikan pekerjaan kooperatif. Handler yang menahan CPU atau memblokir loop menghentikan ping watchdog systemd (`WatchdogSec=10`), sehingga proses dimatikan dan di-restart; selama itu semua panggilan ke server tersebut gagal (sekitar 10 detik). Pool worker process yang dapat diterminasi per deadline belum ada (C4e). Tidak ada subprocess per request.

Fail-closed adalah default; fail-open hanya untuk enrichment yang ditandai optional (`allow_reject: false` dan `owned_headers` tidak kosong, dipaksakan compiler) dan membuang header milik plugin dari request saat plugin dilewati. Hasil header tidak dapat mengubah route atau policy keamanan yang sudah dievaluasi. Node managed memakai plugin server yang sama: definisi server dan binding ikut snapshot, kode plugin dan konfigurasi server tidak pernah didistribusikan, dan `socket_path` harus berada di dalam `files.allowed_roots` bootstrap (`PATH_NOT_ALLOWED`).
```

Section 17, the table: replace the row `| Error internal atau plugin output invalid | 500; pesan publik generik, detail aman terikat request ID |` by these three rows:

```markdown
| Error internal atau output plugin tidak valid | 500 (`plugin_failed` untuk plugin); pesan publik generik, detail aman terikat request ID |
| Plugin Python tidak tersedia, melewati deadline atau penuh, pada binding fail-closed | 503 dengan kode `plugin_unavailable`, `plugin_timeout` atau `plugin_overloaded`; request tidak diteruskan ke upstream. Binding fail-open melewati plugin dan membuang header milik plugin |
| Snapshot managed menyebut plugin server di luar `files.allowed_roots`, server yang tidak dapat dihubungi, atau plugin yang tidak ada | NACK permanen `PATH_NOT_ALLOWED`, `PLUGIN_UNAVAILABLE` atau `PLUGIN_INVALID`; node tetap melayani snapshot sebelumnya dan rollout berhenti di canary |
```

- [ ] **Step 4: The decision record (`docs/adr/DECISIONS.md`, Indonesian)**

Three edits to ADR-020, then one new ADR at the end of the file.

1. Item 1: replace `Spec 9.2 diamandemen bersama C4d.` by `Spec 9.2 diamandemen oleh C4d (bagian Amendments pada spec).`
2. Item 12: append to the end of the item ` Penolakan ini dicabut oleh C4d (ADR-021).`
3. In **Consequences**, replace `node managed belum dapat memakai plugin server. Dokumen desain teknis (§12, §17) dan baris tabel E1 diperbarui bersama C4d.` by `node managed dapat memakai plugin server sejak C4d (ADR-021). Dokumen desain teknis (§12, §17) dan baris tabel E1 diperbarui oleh C4d.`
4. Append at the end of the file (after a blank line):

```markdown
## ADR-021 — plugin Python pada node managed: socket dikonfinasi, server dipasang operator

**Context:** spec C4 (`docs/design/specs/2026-12-16-python-plugin-c4-design.md`, §12, D9) menunda integrasi managed sampai `files.allowed_roots` (C3b) ada. C4b menolak snapshot managed dengan `plugin_servers` (`PLUGIN_MANAGED_UNSUPPORTED`) agar tidak ada node yang melayani socket yang tidak dikonfinasi. C4c menyediakan server dan installer untuk node standalone. C4d harus mencabut penolakan itu dan menetapkan sejumlah hal yang spec tidak atur atau atur berbeda dari kode. Keputusan di bawah adalah default pemilik untuk C4d.

**Decision:** node managed menerima `plugin_servers` bila setiap `socket_path` berada di dalam `files.allowed_roots`; handshake D7 tetap berjalan di prepare untuk snapshot pertama, cache dan snapshot berikutnya. Rincian:

1. **`PLUGIN_MANAGED_UNSUPPORTED` dihapus total**, tanpa alias. Kode itu belum ada dalam rilis bertag mana pun (satu-satunya tag adalah `v0.1.0`) dan tidak disebut di catatan rilis, jadi tidak ada node di lapangan yang mengirimnya.
2. **`PATH_NOT_ALLOWED` untuk `/spec/plugin_servers/N/socket_path`**, dan socket admin node ditolak walau berada di dalam root. Alasan: bootstrap memiliki socket admin; snapshot yang menamainya sebagai socket plugin tidak terlihat oleh `ADDRESS_CONFLICT` bila path admin snapshot berbeda (nilai itu diabaikan), dan akan membuat klien plugin node memanggil API admin-nya sendiri.
3. **`PLUGIN_UNAVAILABLE` dan `PLUGIN_INVALID` tetap NACK permanen** (tidak termasuk `RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`). Alasan: canary yang servernya tidak ada atau tidak punya plugin harus menghentikan rollout (C3), bukan menunggu. Akibatnya operator memasang plugin server pada semua node satu set sebelum snapshot yang menamainya dipublikasikan.
4. **Restart offline dengan server mati: node menunggu, bukan exit 3.** Cache yang gagal diterapkan mencatat `cache_apply_failed` (kode `PLUGIN_UNAVAILABLE`), node tetap hidup tanpa listener dan SIGHUP menerapkan cache setelah server kembali, sama seperti kegagalan cache lain (misalnya kunci TLS hilang). Spec §12 menulis "exit 3 dan retry systemd"; spec diamandemen. Alasan: mengikuti jalur cache yang sudah ada, dan loop restart menyembunyikan server yang hilang. Tidak ada retry otomatis, sehingga runbook meminta alert pada readiness `no_snapshot` yang berlangsung lebih dari lima menit dan menamai `systemctl reload gatewayd-managed` sebagai pemulihan; retry berkala yang dibatasi dapat ditambahkan kemudian bila pemilik menginginkannya.
5. **`RuntimeDirectoryPreserve=yes` pada `gateway-plugin.service`.** `/run/gateway-plugin` adalah root yang diizinkan pada node managed, dan `gatewayd check --managed` (dijalankan `ExecStartPre` sebelum tiap start node) menolak root yang tidak ada. Tanpa opsi ini, menghentikan atau gagal-startnya unit plugin menghapus direktori itu dan node tidak dapat start (exit 1, tidak di-restart). Perilaku ini dibuktikan pada systemd nyata oleh `deploy/tests/plugin-managed-smoke.sh`.
6. **Pemasangan:** `install.sh --managed --with-python-plugins` memasang unit plugin dan drop-in terpisah untuk `gatewayd-managed.service` (isi sama dengan drop-in standalone), membuat `/run/gateway-plugin` (0750, `gateway-plugin:gateway-plugin`) sebelum memeriksa file bootstrap agar bootstrap yang sudah menyebut root itu lolos `check --managed` pada instalasi pertama, `--no-start` dan instalasi ulang, me-restart server plugin sebelum unit managed, tidak menyentuh `gatewayd.service` dan tidak mengubah file bootstrap (dimiliki operator); installer mencetak petunjuk menambah `/run/gateway-plugin` ke `files.allowed_roots` hanya bila bootstrap belum menyebutnya. `uninstall.sh` kini juga menghapus `gatewayd-managed.service`, drop-in-nya dan `/run/gateway-plugin` (celah yang sudah ada sebelumnya; unit tidak menghapus direktori itu lagi saat berhenti).
7. **Profil latensi:** `tests/performance/plugin_profile.py` menilai tahap plugin dari `stage_ms.plugin` pada access log (tepat), bukan dari histogram `gatewayd_plugin_call_seconds` yang bucket-nya terlalu kasar untuk target 1,5 ms; batas bucket dilaporkan di sampingnya. Server plugin berjalan sebagai subprocess skrip, bukan lewat systemd; respons adalah respons upstream echo `baseline.py`. Jawaban penolakan pada skenario D diukur gateway (`duration_ms` di access log), bukan klien. Ambang skenario E yang tidak ditetapkan spec (margin pemulihan 2 detik, RSS proses gateway dalam 110 %, tambahan paling banyak 8 descriptor gateway, gateway yang tidak pernah pulih dinilai gagal) adalah pilihan skrip; memori dan descriptor plugin server yang baru di-restart hanya dilaporkan. Server upstream berjalan sebagai proses terpisah di host yang sama, atau di host lain lewat `--upstream`, dan penempatannya dicatat pada hasil.
8. **Bukti:** butir terakhir C4 dan FR-19 dinyatakan lengkap hanya setelah test Linux (`plugin-smoke.sh`, `plugin-managed-smoke.sh`, `test_linux_boundary.py`) lulus dan profil tercatat untuk amd64 dan arm64 di `docs/evidence/python-plugin-c4d/`, lulus atau gagal.

**Alternatives:** tetap menolak snapshot managed dengan plugin server membiarkan C4 tidak berguna untuk node managed; menerima socket tanpa konfinasi membuka node terhadap socket lokal yang dipilih publisher; membuat `PLUGIN_UNAVAILABLE` sementara membuat canary menunggu server yang mungkin tidak pernah datang dan menunda halt rollout; exit 3 pada restart offline mengubah jalur cache yang dipakai semua kegagalan apply cache lain dan menimbulkan loop restart; menyimpan `/run/gateway-plugin` dengan cara lain (root di tempat lain, `ExecStartPre` yang membuat direktori) memisahkan direktori dari unit yang memilikinya; menilai profil dari histogram saja tidak dapat membuktikan target 1,5 ms.

**Consequences:** satu set node harus memasang plugin server dan plugin yang sama sebelum publish, atau canary berhenti; root `/run/gateway-plugin` ada hingga reboot walau unit plugin berhenti; operator menambah root pada bootstrap dan me-restart node; node tanpa plugin server tidak terpengaruh. **Status bukti:** tes Rust, Python dan skrip shell dijalankan pada mesin pengembang dan di CI; `plugin-managed-smoke.sh`, `plugin-smoke.sh` dan test batas credential Linux lulus di CI pada commit `a1b38cc` (dicatat di `docs/evidence/python-plugin-c4d/`); profil per arsitektur dijalankan di VM lab dan hasilnya dicatat di folder yang sama.
```

- [ ] **Step 5: Project documents**

`docs/IMPLEMENTATION_PLAN.md` line 221 (Indonesian): delete the sentence `Node managed menolak `plugin_servers` dengan `PLUGIN_MANAGED_UNSUPPORTED` sampai C4d. ` and replace the tail `; C4d (integrasi managed, `PATH_NOT_ALLOWED`, profil latensi) dan C4e (pool worker) belum.` by `; C4d (integrasi managed, `PATH_NOT_ALLOWED`, profil latensi dan bukti Linux) ditulis menurut `docs/design/plans/2026-12-24-python-plugin-c4d.md`; C4e (pool worker) belum.` The two unchecked boxes of C4 stay unchecked; Task 7 decides them.

`docs/ACCEPTANCE_MATRIX.md` line 27 (FR-19): replace the last sentence `Profil latensi, soak dan managed menunggu C4d: bukti belum lengkap |` by `Managed (C4d): `tests/integration/test_python_plugin_managed.py` (fake control plane dan control plane nyata) dan `tests/integration/test_distribution.py` (`PATH_NOT_ALLOWED` untuk socket). Skrip profil `tests/performance/plugin_profile.py` ada tetapi belum dijalankan di VM lab; run Linux (`plugin-smoke.sh`, `plugin-managed-smoke.sh`, `test_linux_boundary.py`) dan profil per arsitektur belum tercatat di `docs/evidence/python-plugin-c4d/`, soak 24 jam belum ada: bukti belum lengkap |`

`docs/PROJECT_STRUCTURE.md` (Indonesian):
1. Lines 40 and 100: in each, replace `gatewayd.service.d/python-plugins.conf,plugin-server.json` by `gatewayd.service.d/python-plugins.conf,gatewayd-managed.service.d/python-plugins.conf,plugin-server.json`. On line 40 also replace the comment tail `gateway-plugin.service dan drop-in: C4c (install.sh --with-python-plugins)` by `gateway-plugin.service dan drop-in: C4c (install.sh --with-python-plugins); drop-in node managed: C4d (install.sh --managed --with-python-plugins)`. On line 100 (the table row) replace `opsi `--with-python-plugins` memasang plugin server dan hanya itu yang dihapus `uninstall.sh` (C4c, `docs/runbooks/python-plugins.md`)` by `opsi `--with-python-plugins` memasang plugin server dan hanya itu yang dihapus `uninstall.sh` (C4c, `docs/runbooks/python-plugins.md`); pada node managed dipasang bersama drop-in `gatewayd-managed.service.d` (C4d, bagian 8 runbook yang sama)`.
2. Line 46: replace `deploy/tests/{install-managed-dryrun.sh,plugin-smoke.sh}  # plugin-smoke.sh: uji host Linux untuk plugin server (C4c)` by `deploy/tests/{install-managed-dryrun.sh,plugin-smoke.sh,plugin-managed-smoke.sh}  # plugin-smoke.sh: uji host Linux untuk plugin server (C4c); plugin-managed-smoke.sh: node managed dengan plugin server (C4d)`.
3. After the line of `tests/integration/{real_plugin_server.py,...}` (line 45) insert the two lines
   `├── tests/integration/{test_python_plugin_managed.py,test_plugin_profile.py}  # C4d: skenario managed (fake control plane dan control plane nyata) dan uji helper profil`
   `├── tests/performance/plugin_profile.py  # C4d: profil latensi plugin Python, skenario A sampai E (spec C4 §16); dijalankan manual di VM lab`
4. After the line of `deploy/tests/...` insert `├── docs/evidence/python-plugin-c4d/  # C4d: hasil profil dan run Linux, per arsitektur`.

`examples/standalone/README.md` line 25 (Indonesian): replace `; mode managed menyusul pada C4d.` by `; node managed memakai plugin server yang sama bila `socket_path`-nya berada di dalam `files.allowed_roots` pada bootstrap (C4d, lihat `docs/runbooks/python-plugins.md`, bagian 8).`

`README.md` line 180: the status cell already says `latency profile and Linux evidence in progress` after Task 1; leave it. (Task 7 changes it once the evidence exists.)

`docs/DOCUMENTATION_CHANGELOG.md`: insert, directly above the heading `## C4c — 21 Desember 2026` (and below the title), this entry:

```markdown
## C4d — 24 Desember 2026

- Node managed memakai plugin Python (C4d): snapshot dengan `plugin_servers` kini diterima bila setiap `socket_path` berada di dalam `files.allowed_roots` (`PATH_NOT_ALLOWED` pada `/spec/plugin_servers/N/socket_path` bila tidak); socket admin node ditolak walau di dalam root. Kode sementara `PLUGIN_MANAGED_UNSUPPORTED` dihapus (tidak pernah dirilis). Handshake D7 berjalan pada snapshot pertama, cache dan snapshot berikutnya; `PLUGIN_UNAVAILABLE` dan `PLUGIN_INVALID` tetap NACK permanen sehingga canary tanpa server menghentikan rollout.
- Packaging: `install.sh --managed --with-python-plugins` memasang unit plugin dan drop-in `gatewayd-managed.service.d/python-plugins.conf`; `gateway-plugin.service` memakai `RuntimeDirectoryPreserve=yes`; `uninstall.sh` kini juga menghapus `gatewayd-managed.service` dan drop-in-nya.
- Test: `tests/integration/test_python_plugin_managed.py` (fake control plane dan satu rollout dengan control plane nyata), test `PATH_NOT_ALLOWED` di `test_distribution.py`, `deploy/tests/plugin-managed-smoke.sh` dan perluasan `install-managed-dryrun.sh`. Skrip `tests/performance/plugin_profile.py` (skenario A sampai E, spec C4 §16) dengan test helper `tests/integration/test_plugin_profile.py`.
- Diamandemen: spec C4 §9.2 (batas `Describe` 1 MiB), §11.1, §12 (restart offline menunggu dan SIGHUP, bukan exit 3), §16 dan bagian baru 23; baris 10 tabel E1; TECHNICAL_DESIGN §12 dan §17; ADR-020 dan ADR-021; OPERATIONS, runbook `python-plugins.md` (bagian 8) dan `managed.md`, README, PROJECT_STRUCTURE, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX (FR-19).
- Status bukti: lihat `docs/evidence/python-plugin-c4d/`. Sebelum ada run Linux dan profil per arsitektur di sana, FR-19 dan dua kotak terakhir C4 tetap belum lengkap.
```

Verify no stale text and that nothing contradicts the code:

```bash
grep -rIn 'PLUGIN_MANAGED_UNSUPPORTED' docs README.md | grep -v 'docs/design/plans/\|DOCUMENTATION_CHANGELOG\|docs/adr/DECISIONS.md\|2026-12-16-python-plugin-c4-design'
```

Expected: no output. (The plans, the changelog and the decision records keep the code as history; in the spec it appears only in the lines that say it is gone.)

- [ ] **Step 6: Commit**

```bash
git add docs/design/specs/2026-12-16-python-plugin-c4-design.md docs/design/specs/2026-12-15-edge-policies-e1-design.md docs/TECHNICAL_DESIGN.md \
  docs/IMPLEMENTATION_PLAN.md docs/ACCEPTANCE_MATRIX.md docs/PROJECT_STRUCTURE.md docs/DOCUMENTATION_CHANGELOG.md docs/adr/DECISIONS.md
git commit -m "docs: record the managed profile of the Python plugins and amend the C4 spec"
```

---
### Task 7: Linux and lab evidence

This task records what only a Linux host can show: the host smoke tests, the credential-boundary tests, and the first run of the latency profile on amd64 and arm64. It needs a lab VM per architecture (4 vCPU, 4 GiB, Ubuntu 24.04, systemd as PID 1, passwordless `sudo`, network access for `pip`) that is quiet during the profile. If no such host is available when Tasks 1 to 6 are merged, leave this task for later: FR-19 and the two unchecked C4 boxes keep their "bukti belum lengkap" wording and nothing else in this plan depends on it. Results are recorded as measured, pass or fail; a failed target is a finding for the owner, not something to hide or to quietly relax.

**Files:**
- Create: `docs/evidence/python-plugin-c4d/README.md`, `docs/evidence/python-plugin-c4d/plugin-profile-amd64.json`, `docs/evidence/python-plugin-c4d/plugin-profile-arm64.json`, and the cleaned text logs `host-tests-amd64.txt`, `host-tests-arm64.txt` (Step 2 explains when they are replaced by a summary)
- Modify: `docs/ACCEPTANCE_MATRIX.md` (FR-19), `docs/IMPLEMENTATION_PLAN.md` (the two unchecked boxes of C4), `README.md` (line 180), `docs/OPERATIONS.md` (the sentence Task 5 added to line 452), `docs/DOCUMENTATION_CHANGELOG.md` (the status line of the C4d entry)

**Interfaces:**
- Consumes: the merged work of Tasks 1 to 6; `deploy/package.sh`, `deploy/tests/{vm-smoke,plugin-smoke,plugin-managed-smoke}.sh`, `python/plugin-server/tests/test_linux_boundary.py`, `tests/integration/test_python_plugin_real.py`, `tests/performance/plugin_profile.py`.
- Produces: the evidence folder and the documents that cite it. Nothing in the code changes, except a fix to `plugin_profile.py` if the first real run shows it is wrong (a separate commit with its own message).

- [ ] **Step 1: Prepare each host (once per architecture)**

On the amd64 VM and on the arm64 VM, with the repository at the commit that contains Tasks 1 to 6 (`git rev-parse HEAD` goes into the evidence README):

```bash
sudo apt-get update && sudo apt-get install -y build-essential pkg-config python3-venv python3-pip git curl shellcheck
# Rust: the toolchain named in rust-toolchain.toml (rustup), then:
cargo build --release --locked -p gatewayd
python3 -m venv .venv-e2e
.venv-e2e/bin/python -m pip install --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
# the load tool, from its release page, checked against the checksum published there; `oha --version` must run
```

Record `uname -a`, `lscpu | head -20`, `free -h` and `oha --version` (they go into the README of Step 5). The profile conditions of spec section 16 ask for 4 vCPU and 4 GiB; if the VM differs, say so in the README.

- [ ] **Step 2: Host smoke tests and boundary tests**

```bash
set -o pipefail
arch="$(dpkg --print-architecture)"
version="$(sed -n '/^\[workspace.package\]/,/^\[/{s/^version = "\(.*\)"/\1/p}' Cargo.toml)"
tarball="dist/zaaf-gracia-$version-linux-$arch.tar.gz"
log="$(mktemp -d)/host-tests-$arch.txt"   # outside the repository: the raw log is reviewed before anything is committed
: > "$log"
deploy/package.sh "$version" "$arch" target/release/gatewayd dist
echo "== vm-smoke" | tee -a "$log";             deploy/tests/vm-smoke.sh "$tarball" 2>&1 | tee -a "$log"
echo "== plugin-smoke" | tee -a "$log";         deploy/tests/plugin-smoke.sh "$tarball" 2>&1 | tee -a "$log"
echo "== plugin-managed-smoke" | tee -a "$log"; deploy/tests/plugin-managed-smoke.sh "$tarball" 2>&1 | tee -a "$log"
echo "== credential boundary (plugin server)" | tee -a "$log"
(cd python/plugin-server && python3 -m venv .venv \
  && .venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock \
  && .venv/bin/python -m pip install --no-deps --no-build-isolation -e . \
  && chmod o+x "$HOME" \
  && sudo -E env ZAAF_REQUIRE_LINUX_BOUNDARY=1 PATH="$PATH" .venv/bin/python -m pytest -q -rs tests/test_linux_boundary.py) 2>&1 | tee -a "$log"
echo "== credential boundary (real server through the gateway)" | tee -a "$log"
sudo -E env ZAAF_REQUIRE_LINUX_BOUNDARY=1 PATH="$PATH" .venv-e2e/bin/python -m pytest -q -rs \
  tests/integration/test_python_plugin_real.py -k "owned_by_another_user or not_silently_skipped" 2>&1 | tee -a "$log"
```

Stop at the first failing command. The raw log is not committed as it is: it holds install output, journal lines and pip output from a real host.

**Review and clean the log.** Read the whole file. Remove or replace everything that identifies the host or a person: the host name (`hostname`), user names and home directories (`$USER`, `/home/...`), addresses (`grep -n -E '[0-9]{1,3}(\.[0-9]{1,3}){3}|[0-9a-f:]{6,}::' ...`), proxy or mirror URLs, anything that looks like a token or a key. Replace each with a neutral word (`<host>`, `<user>`, `<address>`); keep the lines that show results. Then run the same searches on the cleaned copy and read it once more. If the log cannot be cleaned with certainty (long pip transcripts, journal output with unexpected content), do not commit it: write the result of each script and test in the README of Step 5, with the last lines of each run, and commit no log. Only the cleaned copy goes to `docs/evidence/python-plugin-c4d/host-tests-$arch.txt` (decision P19). Expected from the run itself: every script ends with its "all steps passed" line and every pytest run ends with `passed` and no `skipped`. The first run of `plugin-smoke.sh` and `plugin-managed-smoke.sh` on real systemd is also the first check of `Type=notify`, `WatchdogSec`, the `InaccessiblePaths` order and `RuntimeDirectoryPreserve=yes` (decision P4). If one fails, stop: a failure in a unit file or the installer is a defect in Task 3 or in C4c to be fixed and re-reviewed, not a reason to edit the test. If the `[[ -d /run/gateway-plugin ]]` check of `plugin-managed-smoke.sh` fails, P4 does not hold on that systemd and the owner must decide (for example a different socket directory outside `/run`).

- [ ] **Step 3: The profile, per architecture**

Make the host quiet (no other load; `sudo uninstall.sh --purge` has run at the end of the smoke tests). Run with the spec's defaults, which take about 35 minutes (scenarios A, B and C each warm up 60 s and measure 300 s; D about 600 s, an idle run of the plugin-free control for 300 s and then 300 s of load; E a warm-up of 60 s and 300 s), inside `tmux` or `nohup`. The spec asks for the upstream on another machine: when a second VM is available, start any small HTTP server there that answers `GET` with 200 and pass `--upstream HOST:PORT`; otherwise leave the default (an echo server in a process of its own on the same host) and say so in the README (decision P16). `oha` runs on the profile host in both cases.

```bash
mkdir -p docs/evidence/python-plugin-c4d
nohup .venv-e2e/bin/python tests/performance/plugin_profile.py \
  --output "docs/evidence/python-plugin-c4d/plugin-profile-$(dpkg --print-architecture).json" > profile-run.log 2>&1 &
```

The tarball in `dist/` and `profile-run.log` are not committed. Expected: the log ends with the verdict table printed as JSON and the file exists; the exit status is 0 when no verdict is `fail`, 1 otherwise (both are valid outcomes). Before accepting a run, check in the JSON that for B, C and E `plugin_stage_ms.lines` is in the order of rate times duration (a much smaller number means the access log dropped lines: look at `access_log_dropped`), that `gateway_build_info` and `versions` are filled, that `placement` says what you ran, that D has `overloaded_answer_ms.count` greater than 0, and that scenario E has `recovery_from_kill_s` and two numbers in `gateway_rss_bytes_before_after`. Read the JSON for anything that identifies the host (a `--upstream` address, a path with a user name) and clean it the same way as the logs; `versions.os` and the build info are expected. A run that is wrong because of the script (not because of the gateway) is fixed in the script, committed on its own as `fix(performance): ...`, and run again; the earlier file is replaced, not kept.

- [ ] **Step 4: Read the results and settle the targets**

For each of the two files list, in the README of Step 5, every verdict with its measured value: `B_stage_p95_ms` and `B_stage_p99_ms` (limits 1.5 and 4), `B_end_to_end_p99_over_A_ms` (6), `C_stage_p99_ms` (10), the error-rate verdicts (0.1 %), the two verdicts of D, the five of E (`E_recovered`, `E_recovery_within_open_ms_plus_restart_time`, `E_no_gateway_rss_growth`, `E_no_gateway_fd_growth`, `E_queue_empty_after_recovery`). A target that passes on both architectures is confirmed. A target that fails is reported as failed with the number; the spec says the proposals are confirmed or revised by the first measured run, so propose a revised figure in the README (a sentence per target, with the reasoning) and leave the decision to the owner: do not edit `plugin_profile.py` or the spec to make a failing target pass.

- [ ] **Step 5: The evidence README (`docs/evidence/python-plugin-c4d/README.md`, English)**

Write it in the style of `docs/evidence/console-u3-managed/README.md`: a title (`Evidence: Python plugins on managed nodes and the latency profile, C4d`), then these sections, with the real values:

1. **What was run**: the commands of Steps 2 and 3, the commit (`git rev-parse HEAD`), the date, and the versions (gatewayd build info line, Python, `grpcio`, `protobuf`, `oha`, kernel, systemd version from `systemctl --version | head -1`).
2. **Hosts**: one row per architecture: provider and shape, vCPU, memory, kernel, `uname -m`.
3. **Host tests**: one line per script and per pytest run with its result (`passed`/`failed`), pointing at the `host-tests-*.txt` logs.
4. **Latency profile**: one table per architecture with the verdicts and the measured numbers (`plugin_stage_ms` p50, p95 and p99 with the histogram bucket bounds beside them, `oha` p99, error rate, the gateway's answers to refused requests in D, E's recovery time, the gateway's RSS and descriptors before and after), pass or fail as measured, and the paragraph of Step 4 on the targets.
5. **Deviations from spec section 16**: where the upstream and `oha` ran (the `placement` of each result; the spec asks for the upstream on another host, so say if it was a separate process on the same host); the plugin server runs as a subprocess of the script, not through systemd (the systemd restart and watchdog are covered by `plugin-smoke.sh`); the responses are the echo server's, not exactly 1 KiB; the VM shape if it differs.
6. **Not covered**: the 24-hour mixed soak with plugin failure (a later milestone), the review of a hostile plugin, the worker-process pool (C4e), Kubernetes.

- [ ] **Step 6: Update the documents (only for what the evidence shows)**

1. `docs/ACCEPTANCE_MATRIX.md`, FR-19 (line 27): replace the sentence that starts `Managed (C4d):` through `bukti belum lengkap |` by a sentence of this shape, true to the evidence: `Managed (C4d): `tests/integration/test_python_plugin_managed.py` dan `tests/integration/test_distribution.py`. Linux (<tanggal>, amd64 dan arm64): `deploy/tests/plugin-smoke.sh`, `deploy/tests/plugin-managed-smoke.sh`, `python/plugin-server/tests/test_linux_boundary.py` dan `tests/integration/test_python_plugin_real.py` (skenario root) lulus. Profil latensi per arsitektur tercatat di `docs/evidence/python-plugin-c4d/` (<ringkasan lulus/gagal per target>). Soak 24 jam belum ada |`. If a host test failed or only one architecture was run, say exactly that and keep `bukti belum lengkap`.
2. `docs/IMPLEMENTATION_PLAN.md`, C4: tick the box that begins `Plugin process tidak mendapat CP credential` (`- [ ]` to `- [x]`) only when `plugin-smoke.sh` and `test_linux_boundary.py` passed on a Linux host, and replace its tail `centang setelah kedua test itu lulus di runner atau VM Linux (lokal macOS hanya melewati)` by `lulus di VM Linux pada <tanggal>, lihat `docs/evidence/python-plugin-c4d/``. Tick the last box (`Jalankan E2E dan simpan p95/p99 profil plugin terpisah`) only when the profile is recorded for both architectures (pass or fail, as the box asks only for the record) and append ` Tercatat di `docs/evidence/python-plugin-c4d/`.`
3. `README.md` line 180, status cell: replace `latency profile and Linux evidence in progress` by `Linux and latency-profile evidence in `docs/evidence/python-plugin-c4d/``, or leave it when the evidence is incomplete.
4. `docs/OPERATIONS.md` line 452: replace the sentence Task 5 added (`The Python plugin latency profile ... revises them.`) by `The Python plugin latency profile (`tests/performance/plugin_profile.py`) was recorded on the lab VM on <date> for amd64 and arm64; the results, pass or fail as measured, are in `docs/evidence/python-plugin-c4d/`.`
5. `docs/DOCUMENTATION_CHANGELOG.md`: in the C4d entry replace the last bullet (`Status bukti: ...`) by the real status (what ran where, which verdicts failed).

- [ ] **Step 7: Commit**

```bash
git add docs/evidence/python-plugin-c4d docs/ACCEPTANCE_MATRIX.md docs/IMPLEMENTATION_PLAN.md README.md docs/OPERATIONS.md docs/DOCUMENTATION_CHANGELOG.md
git commit -m "docs: record the Linux and latency-profile evidence for Python plugins on managed nodes"
```

---
## Final check before the branch is offered for review

Run from the repository root once all tasks are done (Task 7 may follow later):

```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
python/plugin-server/.venv/bin/python -m pytest -q python/plugin-server/tests
python/control-plane/.venv/bin/python -m pytest -q python/control-plane/tests
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
  tests/integration/test_rollout.py tests/integration/test_cp_outage.py tests/integration/test_secret_bootstrap.py \
  tests/integration/test_python_plugin_managed.py
.venv-e2e/bin/python -m pytest tests/integration -q \
  --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py \
  --ignore=tests/integration/test_rollout.py --ignore=tests/integration/test_cp_outage.py --ignore=tests/integration/test_cp_outage_30min.py \
  --ignore=tests/integration/test_secret_bootstrap.py --ignore=tests/integration/test_python_plugin_managed.py
deploy/tests/install-managed-dryrun.sh | tail -1
shellcheck deploy/*.sh deploy/vm/*.sh deploy/tests/*.sh
grep -rIn 'PLUGIN_MANAGED_UNSUPPORTED' apps crates python tests contracts deploy README.md docs/OPERATIONS.md docs/runbooks
```

Expected: everything passes; the last command prints nothing; `shellcheck` prints nothing. The remaining checks are by reading: every statement in OPERATIONS, the runbooks, the README and the Indonesian documents about managed nodes and plugin servers matches the code; no document says a managed node refuses plugin servers; the decision record has ADR-021 and the follow-ups in ADR-020; no file contains a credential or a local user path.

---
## Plan decisions where the spec is silent

Each decision has the plan's default and a recommendation. Those that change behaviour are for the owner.

| # | Question | Default taken in this plan | Recommendation | Who decides |
|---|---|---|---|---|
| P1 | May a snapshot name the node's own admin socket as a plugin socket? The spec confines paths to `allowed_roots` but a node's admin socket often lies inside one (the test harness puts it in the node directory), and the compiler's `ADDRESS_CONFLICT` only compares with the snapshot's own admin path, which the bootstrap overrides | No: `PathPolicy::for_bootstrap` denies `bootstrap.admin_socket` (Task 1) | Keep. It is one line, closes the hole that spec D9 names, and costs nothing when the roots are well chosen | Owner (changes what a snapshot may do) |
| P2 | Offline restart with the plugin server down: the spec says "`PLUGIN_UNAVAILABLE` exit 3 and a systemd retry"; the code waits, logs `cache_apply_failed`, and a SIGHUP applies the cache | Keep the implemented behaviour and amend the spec (Task 2 test, Task 6 amendment), with a mitigation: a runbook row and an alert on readiness `no_snapshot` for more than five minutes that names `systemctl reload gatewayd-managed` as the recovery (Task 4) | Keep, with the mitigation. It is the path every cached apply failure already takes (a missing TLS key behaves the same), and an exit would turn a missing server into a restart loop. The unit ordering already starts the plugin server first. The cost: nothing retries on its own (P17). If the owner wants exit 3, it is a change to the cache path of `gateway-distribution`, not to C4d | Owner |
| P3 | `PLUGIN_UNAVAILABLE` and `PLUGIN_INVALID` as NACK codes | Permanent (not in `TEMPORARY`), so a canary without the plugin server halts the rollout | Keep: it is what spec section 12 says ("permanent NACK, so C3 halts the rollout"). The cost is that the plugin server must be installed on every node of a set before publishing, which the runbook says | Owner (already in the spec; confirm) |
| P4 | `RuntimeDirectoryPreserve=yes` on `gateway-plugin.service` | Yes, so the allowed root `/run/gateway-plugin` exists whenever `check --managed` runs | Keep, if `plugin-managed-smoke.sh` confirms it on Linux (Task 4, Task 7). It changes the standalone unit slightly: the directory stays until reboot after a stop | Owner (changes a unit file the spec lists) |
| P5 | One drop-in file or a shared one | A separate file for the managed unit with the same content as the standalone drop-in; a test keeps them equal | Keep: systemd drop-ins are per unit, and an equal-content test is cheaper than a generated file | Plan |
| P6 | What the installer does on a managed node | Installs the plugin unit and the managed drop-in, creates `/run/gateway-plugin` (P18), restarts the plugin server first, restarts the managed unit only when enabled, never edits the bootstrap file, prints the hint only when the bootstrap does not list the root | Keep: the bootstrap file is the operator's and holds an identity; editing JSON from shell is risky | Plan |
| P7 | `uninstall.sh` and the managed unit | Also removes `gatewayd-managed.service` and its drop-in | Keep: without it a managed host cannot be cleaned and the smoke test cannot end on a clean host. It fixes a gap that exists today | Plan |
| P8 | `PLUGIN_MANAGED_UNSUPPORTED` | Removed entirely, no alias | Keep: it is in no tagged release (the only tag is `v0.1.0`) and in no release note, so no node in the field sends it; recheck with `git tag` and `docs/releases` before merging if a release was cut meanwhile | Plan |
| P9 | How the profile judges the plugin stage | On the exact `stage_ms.plugin` of the access log, with the histogram bucket bounds reported beside it; the server runs as a subprocess of the script | Keep: the histogram's smallest buckets (0.5, 1, 2.5 ms) cannot resolve a 1.5 ms p95. Dropped access-log lines are counted and reported (`access_log_dropped`), so a run that lost lines is visible | Plan |
| P10 | Which evidence closes the last C4 box and FR-19 | Both architectures, host tests and boundary tests on Linux | Keep. If the owner accepts one architecture, say so in the README of the evidence and tick the box then | Owner |
| P11 | How the merged spec is corrected | In place, with a dated "Amendments" section (section 23) and the old text fixed where it is wrong | Keep: the spec is the document an operator is sent to; a separate errata file is easy to miss | Plan |
| P12 | A fail-open binding whose server is unreachable at a managed snapshot | Unchanged: the node ACKs, logs `plugin_server_unverified` and bypasses | Keep: it is spec D7 and D14 (optional enrichment must not block a rollout). The test pins it | Plan |
| P13 | Response size in the profile | The echo upstream's body (a few hundred bytes, as in `baseline.py`), not exactly 1 KiB | Keep for the first run so A, B and C are comparable with the existing baseline; the raw `oha` summary carries the real size. A fixed 1 KiB upstream is a small change to `plugin_profile.py` if the owner wants it | Owner |
| P14 | Scenario E thresholds the spec leaves open | 2 s margin on `open_ms + restart_delay`; the gateway process, not the restarted plugin server, at most 110 % of its RSS before the kill and at most 8 more descriptors after recovery; queue empty; a gateway that never answers 200 again is a `fail`; scenario E refuses a `--duration` too short to show this | Keep for the first run and revise from what it shows (Task 7, Step 4). The 2 s margin is acceptable because the restart overlaps the 10 s open window | Owner |
| P15 | Where the new managed test file runs | Only in `control-plane.yml` (it needs PostgreSQL and the control plane); `rust.yml` and `package.yml` ignore it, and two path filters are added to `control-plane.yml` so a change to the plugin server or the reference plugins starts it; `rust.yml` gets the path of `plugin_profile.py` so the helper tests start when the script changes | Keep | Plan |
| P16 | Where the upstream and the load generator run in the profile. The spec asks for the upstream on another host; the first version of the script ran the echo upstream in a thread of the script itself, on the host being measured | A separate process on the profile host by default, or an existing server given with `--upstream HOST:PORT`; `oha` always on the profile host; the `placement` of every run is written into the result and into the evidence README | Use a second VM for the upstream when one exists, as the spec says, and record it; the same-host default is for local runs and for labs with one VM. Not a reason to hold up Task 5 | Owner |
| P17 | Whether a managed node should retry a failed cache apply on `PLUGIN_UNAVAILABLE` by itself (P2 leaves it manual) | No automatic retry in C4d; runbook row and alert instead | Keep for C4d. A bounded periodic retry (for example every 30 s for ten minutes) is a small change to the cache path in `gateway-distribution` and removes the manual step; propose it as a follow-up once the first lab run shows how often the plugin server is late at a boot | Owner |
| P18 | Who creates `/run/gateway-plugin`, and when. The managed bootstrap check refuses an allowed root that does not exist, and a first install, a `--no-start` install or a reinstall after an uninstall can meet a bootstrap that already lists it | The installer creates it (0750, `gateway-plugin:gateway-plugin`) before the bootstrap check on managed installs; the unit creates it at boot and keeps it (P4); the uninstaller removes it | Keep. Without it the installer can abort a perfectly good upgrade at the bootstrap check. A standalone install does not create it (no allowed roots are checked) | Owner |
| P19 | What of the raw host logs may be committed to a public repository | Only a copy that was read and cleaned of host names, user names, home paths, addresses and tokens, or a summary written in the README | Keep. Prefer the summary whenever the cleaning cannot be done with certainty | Owner |

---
## Spec conflicts and open points

| # | Point | Resolution in this plan |
|---|---|---|
| S1 | Spec section 12 says the offline restart exits 3; the code waits | P2; spec amended in Task 6, test in Task 2 |
| S2 | Spec section 9.2 binds every answer to `max_response_bytes`; the merged client reads `Describe` under 1 MiB | Spec amended (ADR-020 item 1, Task 6) |
| S3 | Spec section 16 asks for 1 KiB responses and an upstream on another host | P13; recorded as deviations in the evidence README |
| S4 | The spec lists "`python_plugins` required and a node lacking it shown incompatible; a Python-only document does not require `lua_plugins`" as C4d tests; they already exist from C4a | Cited and re-run in Task 2 (Step 3), not duplicated |
| S5 | `uninstall.sh` never knew the managed unit | P7, fixed in Task 3 |
| S6 | The merged C4c documents say the TECHNICAL_DESIGN and E1 updates "move with C4d" | Done in Task 6 |
| S7 | Not run before the plan was written: all `cargo` commands, the new end-to-end file, `plugin-managed-smoke.sh`, `plugin_profile.py` against a gateway, `shellcheck`, every CI job | Each task says which of its checks whoever implements it must run; Task 7 carries the Linux ones |
| S9 | Spec section 12 and the spec's profile conditions do not say how a gateway that never recovers, or a restarted plugin server's small memory, are to be judged in scenario E | The profile judges the gateway process and fails a gateway that does not recover (P14); amended in section 23 of the spec |
| S8 | The systemd checks need a Linux host (spec section 15) | Task 7 runs them on a lab VM or a Linux CI runner |
