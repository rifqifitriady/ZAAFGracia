# Python plugin server, SDK and packaging (C4c) Implementation Plan

**How to use this plan:** execute the tasks in order, one at a time, and have each task reviewed before the next one starts. A task is done when its tests pass, its commit is made and the reviewer has no open finding. Each task can be rejected on its own.

**Goal:** an operator can install the optional Python plugin server next to `gatewayd`, run plugins written against a small SDK, and have the real server pass the same scenarios the C4b tests run against a fake: deadline and cancellation, queue saturation, malformed output, crash and recovery, fail-closed and fail-open, reject, reload, socket permissions and the credential boundary.

**Architecture:** `python/plugin-server` becomes a real package with two import names: `gateway_plugin_sdk` (what a plugin author imports: `Request`, `Continue`, `Reject`, `Mutation`, `@before_upstream`) and `gateway_plugin_server` (the process). The process is a `grpc.aio` server on a Unix socket created under `umask 0117` and verified with `lstat`. A `PluginServicer` answers `Describe` from the loaded manifests and `Execute` by calling the plugin's `async` handler under a deadline taken from `remaining_timeout_ms`; limits come from the server configuration; a watchdog pings systemd from the event loop. Plugins are loaded once at start by a loader that refuses links and writable files. Packaging adds the hardened unit `gateway-plugin.service`, a drop-in for `gatewayd.service`, `install.sh --with-python-plugins`, the runbook and CI jobs. The Rust client (C4b) and the configuration (C4a) are not changed.

**Tech Stack:** Python 3.12 or newer (`grpcio==1.85.4`, `protobuf==7.36.2`, `pytest==9.2.0`, `setuptools==84.2.1`, all from hash-checked lock files), systemd (`Type=notify`, `WatchdogSec`), bash and shellcheck for the installer, GitHub Actions. The standard library only: no new runtime dependency (the `sd_notify` datagram and the JSON Schema subset checks are written here).

**Source of truth:** `docs/design/specs/2026-12-16-python-plugin-c4-design.md` (the spec; section numbers below refer to it). This plan implements only **C4c** (spec section 18). C4a (contract, configuration, static tooling) and C4b (Rust client) are merged. C4d (managed integration, `PATH_NOT_ALLOWED`, the latency profile and its first recorded run) and C4e (worker-process pool) are separate and are not touched here.

**Verified on the authoring machine before this plan was written:** the Python modules, the SDK, the reference plugins, the systemd file test, the installer dry-run test and the helper of the end-to-end suite were written and run (Python 3.14, macOS): the Python tests in `python/plugin-server/tests` pass (120 passed, 6 of them from C4a, and 2 Linux-only tests skipped), and `deploy/tests/install-managed-dryrun.sh` passes. **Not run** (no release build of `gatewayd`, no Linux host): `tests/integration/test_python_plugin_real.py`, `deploy/tests/plugin-smoke.sh`, the Linux boundary tests, the CI jobs and the systemd behaviour. Those are marked "run on Linux" in the task that adds them.

## Global Constraints

Every task's requirements include this section. Values are copied from the spec; the section is in brackets.

- **Process model [5.1]:** `gatewayd` never starts, signals or restarts the plugin server. systemd starts it (unit `gateway-plugin.service`, `Type=notify`), restarts it on failure and kills it when its watchdog stops. The gateway unit orders itself after the plugin unit (`After=`, `Wants=`, never `Requires=`; a plugin server failure must not stop `gatewayd`).
- **Socket path and permissions [5.2]:** the plugin server owns the socket. Default `socket_path` `/run/gateway-plugin/<server-id>.sock`; the directory comes from `RuntimeDirectory=gateway-plugin` with `RuntimeDirectoryMode=0750`, owner and group `gateway-plugin`. Access is by group: `gatewayd.service` gets a drop-in `SupplementaryGroups=gateway-plugin`. The plugin user is not in group `gateway`, so it cannot read `/etc/gateway` (0750 root:gateway) or the identity key, the admin socket (0660 group gateway) or `/var/lib/gateway`. The server sets `umask 0117` before `bind`, so the socket is created 0660 and never exists with wider rights; it then verifies mode, owner and type with `lstat` and exits if they differ. It removes a stale socket only after a failed connect to it. `socket_path` is absolute, at most 100 bytes and has no NUL.
- **Supervision [5.3]:** `Restart=on-failure`, `RestartSec=1`, `StartLimitIntervalSec=60`, `StartLimitBurst=10`. `WatchdogSec=10`: the server pings `sd_notify` `WATCHDOG=1` from its event loop every 3 s. A handler that blocks the loop (CPU loop, blocking I/O) stops the ping and systemd kills and restarts the server. A normal stop (`SIGTERM`) drains in-flight calls for at most 2 s, then exits. A reload of the gateway does not restart the plugin server.
- **Unit hardening [5.4]:** `User=gateway-plugin`, `Group=gateway-plugin`, `NoNewPrivileges=yes`, `CapabilityBoundingSet=` (empty), `AmbientCapabilities=` (empty), `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectKernelTunables=yes`, `ProtectKernelModules=yes`, `ProtectControlGroups=yes`, `ProtectProc=invisible`, `ProcSubset=pid`, `RestrictSUIDSGID=yes`, `LockPersonality=yes`, `RestrictNamespaces=yes`, `SystemCallFilter=@system-service` with `~@privileged @resources`, `InaccessiblePaths=/etc/gateway /var/lib/gateway /run/gateway`, `RestrictAddressFamilies=AF_UNIX` and `IPAddressDeny=any` by default (an enrichment plugin that needs the network gets a documented drop-in adding `AF_INET AF_INET6` and `IPAddressAllow=`), `MemoryMax=512M`, `TasksMax=64`, `CPUQuota=200%`, `LimitNOFILE=4096`, `RuntimeDirectory=gateway-plugin`, `RuntimeDirectoryMode=0750`, `ConfigurationDirectory=gateway-plugin` (plugin config readable by the plugin user only), `WatchdogSec=10`. Credentials the plugin needs come from systemd `LoadCredential=` on this unit, never from the gateway config or the control plane. `MemoryDenyWriteExecute=yes` is attempted and kept only if the pinned `grpcio` works under it.
- **Install [5.4]:** `deploy/vm/install.sh` gains an opt-in `--with-python-plugins` that creates the user and group, installs the unit, the group drop-in for `gatewayd.service` and the server virtualenv; it is off by default and `uninstall.sh` removes only what it installed. The current `gatewayd.service` is unchanged.
- **Server and SDK [14]:** package `python/plugin-server` (`gateway-plugin-server`, `requires-python >=3.12`), dependencies pinned exactly as the control plane pins them (`grpcio==1.85.4`, `protobuf==7.36.2`), `codegen` extra with `grpcio-tools`. No database, HTTP client or control-plane code. `main` reads a JSON config (`/etc/gateway-plugin/server.json`: `socket_path`, `plugin_dir`, `max_in_flight`, `max_request_bytes`, `max_response_bytes`), sets `umask 0117`, binds, sends `READY=1`, starts the watchdog task. `limits` enforces the server side: `maximum_concurrent_rpcs`, receive and send message limits, the per-call deadline from `remaining_timeout_ms` (also the gRPC deadline), and a loop-lag monitor that stops the watchdog ping when the loop is stalled for more than 5 s. `loader` loads each `<plugin_dir>/<name>/manifest.json` and `plugin.py` at start (trusted code; no sandbox; symlinks and paths outside `plugin_dir` refused), validates the manifest against `contracts/config/python-plugin-v1.schema.json` modelled on `lua-plugin-v1.schema.json` (`id`, `version`, `sdk_version: "gateway.python/v1"`, `hooks: ["before_upstream"]`, `capabilities: ["request.headers.write"]`, `config_schema` limited to the same JSON Schema subset), and answers `Describe` from it. SDK, import `gateway_plugin_sdk`: `Request` (frozen: `method`, `path`, `route_id`, `request_id`, `headers` as a case-insensitive multi-map, `config`), `Continue(mutations)`, `Reject(status, body, headers)`, `Mutation.set/append/remove`, and the decorator `@before_upstream` on an `async def`. Handlers are `async`; a synchronous handler is refused at load (D6). Cancellation is `asyncio.CancelledError`; the SDK documents that a handler must not swallow it and must not block the loop.
- **Wire [8]:** service `gateway.plugin.v1.PluginService` with `Execute` and `Describe`; `Describe` answers `protocol_version` `gateway.plugin/v1`, `server_version`, and for each loaded plugin `name`, `version`, `sdk_version`, `config_schema_json` and `hooks`; `ExecuteRequest.sdk_version` is `gateway.python/v1`; `allowed_headers` holds only the binding's `input_headers`; `plugin_config_json` is the binding's `config`; `remaining_timeout_ms` is the RPC deadline less 1 ms; `RejectAction.http_status` 400-499, `body` at most 4096 bytes, `headers` at most 8, names in {`content-type` (value one of `text/plain; charset=utf-8`, `application/json`, `application/problem+json`), `retry-after`, `www-authenticate`}. Errors travel as gRPC status, never as a message body. The gateway never logs or forwards a gRPC status message from the plugin.
- **Status mapping the Rust client applies [11.1, C4b `map_status`]:** `DEADLINE_EXCEEDED` is `plugin_timeout` (counted by the circuit); `UNAVAILABLE` and any transport failure is `plugin_unavailable` (counted); `RESOURCE_EXHAUSTED` is `plugin_overloaded` (not counted); `UNKNOWN`, `INTERNAL`, `UNIMPLEMENTED` are `plugin_failed` / `grpc_unknown`, `grpc_internal`, `grpc_unimplemented` (counted); every other status is `plugin_failed` / `grpc_other` (not counted). The server therefore uses: `INTERNAL` for a handler exception, a wrong return type or an answer over `max_response_bytes`; `DEADLINE_EXCEEDED` when the call budget runs out; `RESOURCE_EXHAUSTED` only for the transport's own concurrency and size limits; `NOT_FOUND` for an unknown plugin and `INVALID_ARGUMENT` for a request it cannot decode (both `grpc_other`, never counted: they are not health signals).
- **Limits and defaults [6.1] (the server's bounds equal the gateway's):** `max_in_flight` default 64 (1-1024); `max_request_bytes` default 32768 (1024-1048576); `max_response_bytes` default 16384 (256-1048576). The gateway reads a `Describe` answer under its own 1 MiB limit.
- **Tests for C4c [15, 18]:** Python plugin server tests (loader: manifest, symlinks, sync handler refused; limits: concurrency, message size, deadline; cancellation reaches the handler; watchdog stops on a blocked loop; `Describe` content; reference plugin); end to end with the real server (faults 10-11 on Linux). Fault 10: socket mode, symlink and wrong-owner refusal (Linux). Fault 11: the plugin server process environment and readable paths contain no gateway key, identity file or admin socket access (a canary file `0640 root:gateway` is unreadable by the plugin user, Linux and root runners only); the C4b suite does not exercise it.
- **Verifiable only later [15]:** everything needing Linux (`SO_PEERCRED` semantics, systemd hardening, watchdog kill, `InaccessiblePaths`, `StartLimit`) runs on a Linux runner or lab VM; CI may be blocked by billing, so local macOS runs cover logic only and no production claim is made from them. The latency profile, the 24-hour soak, managed tests and the hostile-plugin review are C4d or later.
- **Out of scope for C4c [1, 18]:** managed integration and `PATH_NOT_ALLOWED` (C4d), the profile and chaos scenario E (C4d), the worker-process pool (C4e), request or response bodies, a resolved client IP or identity in the request, plugin code distribution through the control plane, plugin servers on another host.
- **Project rules:** no Python in the data plane; the Rust crates, `plugin.proto` and the native schema are not changed by this plan; plain English in code comments and docs (the existing Indonesian docs keep their language); no credentials or placeholder secrets anywhere; never log a header value, config or request body in the server; the commit-msg hook of the repository rejects tool or vendor terms and trailers, so commit messages are plain; no emojis.

## Decisions this plan takes by default (change before execution if you disagree)

The full list with reasons is in the last section. The ones that change code or tests are:

| # | Decision | Plan's default | Where it bites |
|---|---|---|---|
| O1 | A plugin that cannot be loaded | The server refuses to start (exit 78, not restarted) | Task 4, Task 7, Task 9 |
| O2 | Plugin code layout | One `plugin.py` per plugin directory, loaded once at start, no hot reload, no imports from sibling files; third-party libraries come from the server's virtualenv | Task 4 |
| O3 | Files the loader accepts | Not writable by group or others (a group-writable file is refused, even if the checkout was made under `umask 002`) | Task 4 |
| O4 | Reference plugins | Both `add-header` (spec) and `tier` (the C4a example binds it) | Task 8 |
| O5 | Python versions in CI | The runner's Python 3.12 only; 3.14 and 3.15 are run locally | Task 14 |
| O6 | Install source for the virtualenv | `pip` with the hash-checked runtime lock, network needed unless `PIP_NO_INDEX` and `PIP_FIND_LINKS` point at a wheelhouse | Task 10 |
| O7 | `--with-python-plugins` on a managed node | Refused until C4d | Task 10 |

## File structure

Created:

- `python/plugin-server/src/gateway_plugin_sdk/{__init__,types,hook}.py` - the SDK.
- `python/plugin-server/src/gateway_plugin_server/{config,limits,schema,manifest,loader,uds,server,watchdog,main}.py` - the process.
- `python/plugin-server/src/gateway_plugin_server/schemas/python-plugin-v1.schema.json` - packaged copy of the contract file.
- `python/plugin-server/{requirements-build.in,requirements.lock,requirements-dev.lock}` - hash-checked locks.
- `python/plugin-server/tests/{helpers,test_sdk,test_config,test_manifest,test_loader,test_server,test_uds,test_watchdog,test_main,test_reference_plugins,test_unit_files,test_linux_boundary}.py`.
- `contracts/config/python-plugin-v1.schema.json` - the manifest contract.
- `plugins/python/{add-header,tier}/{manifest.json,plugin.py}` - reference plugins.
- `deploy/vm/gateway-plugin.service`, `deploy/vm/gatewayd.service.d/python-plugins.conf`, `deploy/vm/plugin-server.json`.
- `deploy/tests/plugin-smoke.sh` - the Linux host test.
- `tests/integration/{real_plugin_server,test_real_plugin_server,test_python_plugin_real}.py` and `tests/integration/python_plugins/chaos/{manifest.json,plugin.py}`.
- `docs/runbooks/python-plugins.md`.

Modified: `python/plugin-server/{pyproject.toml,README.md}`, `deploy/vm/{install.sh,uninstall.sh}`, `deploy/package.sh`, `deploy/tests/install-managed-dryrun.sh`, `tests/integration/{requirements.txt,requirements.lock}`, `.github/workflows/{plugin-server,rust,package}.yml`, `examples/standalone/README.md`, `docs/{OPERATIONS,PROJECT_STRUCTURE,IMPLEMENTATION_PLAN,ACCEPTANCE_MATRIX,DOCUMENTATION_CHANGELOG}.md`, `docs/adr/DECISIONS.md`, `README.md`.

## Task index

1. Package metadata, hash-checked locks and the SDK.
2. Server configuration and server-side limits.
3. The manifest contract (`python-plugin-v1.schema.json`) and the schema helpers.
4. The loader.
5. The Unix socket: preparation, binding and verification.
6. The gRPC servicer and the server loop: `Describe`, `Execute`, the status mapping.
7. The watchdog and the process entry point.
8. Reference plugins.
9. The systemd unit, the gateway drop-in and their static test.
10. Installer: `install.sh --with-python-plugins`, `uninstall.sh`, `package.sh`, dry-run test.
11. End-to-end helper: the real server as a subprocess and the scripted `chaos` plugin.
12. End-to-end scenarios against the real gateway (C4b scenarios, real server).
13. Linux checks: the credential boundary test and the host smoke test.
14. CI: plugin-server, rust and package workflows.
15. Runbook and plugin-server README.
16. Documentation sweep and the ADR.

Working directory for every command is the repository root unless a `cd` is shown. The Python virtualenv is `python/plugin-server/.venv`; Task 1 creates it from the lock.

---
### Task 1: Package metadata, hash-checked locks and the SDK

**Files:**
- Modify: `python/plugin-server/pyproject.toml`
- Create: `python/plugin-server/requirements-build.in`, `python/plugin-server/requirements.lock`, `python/plugin-server/requirements-dev.lock`
- Create: `python/plugin-server/src/gateway_plugin_sdk/{__init__,types,hook}.py`
- Create: `python/plugin-server/tests/test_sdk.py`

**Interfaces:**
- Consumes: the generated wire tree of C4a (`gateway_plugin_server.proto`), unchanged.
- Produces (import name `gateway_plugin_sdk`):
  - `SDK_VERSION: str = "gateway.python/v1"`.
  - `Headers(items: Iterable[tuple[str, Iterable[str]]] = ())`: read-only `Mapping[str, tuple[str, ...]]`, case-insensitive; `first(name, default=None) -> str | None`.
  - `Request` (frozen dataclass): `method: str`, `path: str`, `route_id: str`, `request_id: str`, `headers: Headers`, `config: Mapping[str, Any]`.
  - `Mutation(op: Literal["set","append","remove"], name: str, values: tuple[str, ...] = ())` with classmethods `Mutation.set(name, *values)`, `Mutation.append(name, *values)`, `Mutation.remove(name)`.
  - `Continue(mutations: Sequence[Mutation] = ())` (stored as a tuple); `Reject(status: int, body: bytes | str = b"", headers: Iterable[tuple[str, str]] = ())` (checked against the wire limits; body stored as bytes).
  - `before_upstream(handler)`: decorator for an `async def (Request) -> Continue | Reject`; raises `TypeError` for a synchronous function.
  - `gateway_plugin_sdk.hook.hook_of(obj) -> str | None`, `HOOK_ATTRIBUTE`, `BEFORE_UPSTREAM`, `Handler` (used by the loader in Task 4).
  - The console script `gateway-plugin-server` (entry point `gateway_plugin_server.main:run`, written in Task 7) and package data `schemas/*.json` (used in Task 3).

- [ ] **Step 1: Replace `python/plugin-server/pyproject.toml`**

The version moves to 0.3.0 (the first release with a server), the console script and the packaged schema directory are declared, and the two import packages are found under `src`.

```toml
[build-system]
requires = ["setuptools==84.2.1"]
build-backend = "setuptools.build_meta"

[project]
name = "gateway-plugin-server"
version = "0.3.0"
description = "ZAAF Gracia optional external Python plugin server and SDK (UDS, BEFORE_UPSTREAM)"
readme = "README.md"
requires-python = ">=3.12"
license = "GPL-3.0-only"
dependencies = [
  "grpcio==1.85.4",
  "protobuf==7.36.2",
]

[project.optional-dependencies]
test = [
  "pytest==9.2.0",
]
# Only to regenerate src/gateway_plugin_server/proto (scripts/gen_proto.sh); never imported at runtime.
codegen = [
  "grpcio-tools==1.85.4",
]

[project.scripts]
gateway-plugin-server = "gateway_plugin_server.main:run"

[tool.setuptools.packages.find]
where = ["src"]

[tool.setuptools.package-data]
gateway_plugin_server = ["schemas/*.json"]

[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["src"]
filterwarnings = ["error"]
```

- [ ] **Step 2: Create the build requirement and generate the two locks**

`python/plugin-server/requirements-build.in`:

```text
# Build backend for the non-editable install (pip install --no-deps --no-build-isolation .).
setuptools==84.2.1
```

The runtime lock is what `install.sh` installs on a host; the dev lock adds pytest and grpcio-tools for CI and development. Same `uv` options and cut-off date as the control plane and the integration lock, so every Python lock in the repository resolves against the same index state.

```bash
cd python/plugin-server
uv pip compile pyproject.toml requirements-build.in --universal --python-version 3.12 --generate-hashes --exclude-newer 2026-11-30 --output-file requirements.lock
uv pip compile pyproject.toml requirements-build.in --extra test --extra codegen --universal --python-version 3.12 --generate-hashes --exclude-newer 2026-11-30 --output-file requirements-dev.lock
grep -n '^[a-z]' requirements.lock | cut -d' ' -f1
grep -n '^[a-z]' requirements-dev.lock | cut -d' ' -f1
```

Expected: `requirements.lock` pins exactly `grpcio==1.85.4`, `protobuf==7.36.2`, `setuptools==84.2.1` and `typing-extensions==4.16.0`; `requirements-dev.lock` additionally pins `colorama==0.4.6` (Windows only), `grpcio-tools==1.85.4`, `iniconfig==2.3.1`, `packaging==26.4`, `pluggy==1.7.0`, `pygments==2.21.0` and `pytest==9.2.0`. The first lines of each file name the exact command above. If a version differs, the index changed since 2026-11-30: stop and report it instead of editing the lock by hand.

- [ ] **Step 3: Create the virtualenv from the lock**

```bash
cd python/plugin-server
rm -rf .venv
python3 -m venv .venv
.venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements-dev.lock
.venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .
.venv/bin/python -m pytest -q
```

Expected: `6 passed` (the C4a contract tests). The directory `.venv` is ignored by git.

- [ ] **Step 4: Write the SDK tests first**

`python/plugin-server/tests/test_sdk.py`:

```python
"""The SDK a plugin author imports (C4 spec section 14)."""

from __future__ import annotations

import dataclasses

import pytest

from gateway_plugin_sdk import SDK_VERSION, Continue, Headers, Mutation, Reject, Request, before_upstream
from gateway_plugin_sdk.hook import hook_of


def test_the_sdk_version_is_the_one_the_gateway_checks() -> None:
    assert SDK_VERSION == "gateway.python/v1"


def test_headers_are_a_case_insensitive_read_only_multi_map() -> None:
    headers = Headers([("X-Forwarded", ["a", "b"]), ("x-forwarded", ["c"]), ("x-user", ["u1"])])
    assert headers["X-FORWARDED"] == ("a", "b", "c")
    assert headers.first("x-user") == "u1"
    assert headers.first("missing") is None
    assert headers.first("missing", "d") == "d"
    assert "X-User" in headers and "other" not in headers and 3 not in headers
    assert sorted(headers) == ["x-forwarded", "x-user"] and len(headers) == 2
    with pytest.raises(KeyError):
        headers["missing"]
    with pytest.raises(TypeError):
        headers["x-user"] = ("v",)  # type: ignore[index]


def test_a_repr_never_shows_a_header_value() -> None:
    headers = Headers([("x-user", ["header-sentinel"])])
    request = Request("GET", "/p", "r1", "id1", headers, {})
    assert "header-sentinel" not in repr(headers) and "header-sentinel" not in repr(request)


def test_a_request_is_frozen() -> None:
    request = Request("GET", "/p", "r1", "id1", Headers(), {"k": 1})
    with pytest.raises(dataclasses.FrozenInstanceError):
        request.path = "/other"  # type: ignore[misc]


def test_mutations_lowercase_the_name_and_keep_the_values() -> None:
    assert Mutation.set("X-Tier", "gold", "a") == Mutation("set", "x-tier", ("gold", "a"))
    assert Mutation.append("x-via", "p") == Mutation("append", "x-via", ("p",))
    assert Mutation.remove("X-Old") == Mutation("remove", "x-old", ())


@pytest.mark.parametrize("name", ["", " x", "x y", "x\n"])
def test_a_bad_header_name_is_refused(name: str) -> None:
    with pytest.raises(ValueError):
        Mutation.set(name, "v")


def test_set_and_append_need_a_string_value() -> None:
    with pytest.raises(ValueError):
        Mutation.set("x-a")
    with pytest.raises(ValueError):
        Mutation.append("x-a", 1)  # type: ignore[arg-type]


def test_continue_takes_a_list_and_stores_a_tuple() -> None:
    answer = Continue([Mutation.set("x-a", "1")])
    assert answer.mutations == (Mutation.set("x-a", "1"),)
    assert Continue().mutations == ()
    with pytest.raises(TypeError):
        Continue(["x-a"])  # type: ignore[list-item]


def test_a_reject_is_checked_against_the_wire_limits() -> None:
    ok = Reject(403, "no", [("Content-Type", "application/json"), ("retry-after", "5")])
    assert ok.body == b"no" and ok.headers == (("content-type", "application/json"), ("retry-after", "5"))
    for bad in (
        lambda: Reject(200),
        lambda: Reject(500),
        lambda: Reject(True),  # type: ignore[arg-type]
        lambda: Reject(400, b"x" * 4097),
        lambda: Reject(400, "", [("x-other", "v")]),
        lambda: Reject(400, "", [("content-type", "text/html")]),
        lambda: Reject(400, "", [("retry-after", "1")] * 9),
    ):
        with pytest.raises(ValueError):
            bad()


def test_the_decorator_marks_an_async_handler_and_refuses_a_sync_one() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    assert hook_of(handler) == "before_upstream"
    assert hook_of(len) is None

    with pytest.raises(TypeError):

        @before_upstream  # type: ignore[type-var]
        def sync(request: Request) -> Continue:
            return Continue()
```

- [ ] **Step 5: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_sdk.py
```

Expected: collection error `ModuleNotFoundError: No module named 'gateway_plugin_sdk'`.

- [ ] **Step 6: Create the SDK**

`python/plugin-server/src/gateway_plugin_sdk/types.py`:

```python
"""The types a plugin author works with (SDK `gateway.python/v1`).

A handler receives one frozen `Request` and returns `Continue` (optionally with
header mutations) or `Reject`. The gateway validates every answer again: a
header the binding does not own, a protected header or an out-of-range reject
is refused there, whatever this module allowed.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

SDK_VERSION = "gateway.python/v1"

# Limits of the wire contract (C4 spec section 8). They are repeated here only
# so a mistake fails in the plugin's own traceback instead of as a bare
# `invalid_reject` at the gateway.
MAX_REJECT_BODY_BYTES = 4096
MAX_REJECT_HEADERS = 8
REJECT_HEADER_NAMES = frozenset({"content-type", "retry-after", "www-authenticate"})
REJECT_CONTENT_TYPES = frozenset(
    {"text/plain; charset=utf-8", "application/json", "application/problem+json"}
)


class Headers(Mapping[str, tuple[str, ...]]):
    """Request headers: a read-only, case-insensitive multi-map.

    `headers["x-user"]` is the tuple of every value in the order received and
    raises `KeyError` when the header is absent; `headers.first("x-user")` is
    the first value or a default. Iteration yields lowercase names. Only the
    headers the binding lists in `input_headers` are ever present.
    """

    __slots__ = ("_items",)

    def __init__(self, items: Iterable[tuple[str, Iterable[str]]] = ()) -> None:
        merged: dict[str, list[str]] = {}
        for name, values in items:
            merged.setdefault(name.lower(), []).extend(values)
        self._items = {name: tuple(values) for name, values in merged.items()}

    def __getitem__(self, name: str) -> tuple[str, ...]:
        return self._items[name.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.lower() in self._items

    def first(self, name: str, default: str | None = None) -> str | None:
        values = self._items.get(name.lower())
        return values[0] if values else default

    def __repr__(self) -> str:
        # Names only: a value may be personal data and must not reach a log by accident.
        return f"Headers(names={sorted(self._items)!r})"


@dataclass(frozen=True, slots=True)
class Request:
    """What the gateway tells the plugin about one request.

    `path` is the effective path without the query string. `headers` holds only
    the binding's `input_headers`. `config` is the binding's `config`, deeply
    read-only (mappings and tuples). The request body, the query string,
    credentials and the client address are never present.
    """

    method: str
    path: str
    route_id: str
    request_id: str
    headers: Headers
    config: Mapping[str, Any]

    def __repr__(self) -> str:
        return f"Request(method={self.method!r}, route_id={self.route_id!r}, request_id={self.request_id!r})"


def _header_name(name: str) -> str:
    if not isinstance(name, str) or not name or name != name.strip() or any(c.isspace() for c in name):
        raise ValueError("a header name must be a non-empty string without whitespace")
    return name.lower()


@dataclass(frozen=True, slots=True)
class Mutation:
    """One change to a request header. Build it with `set`, `append` or `remove`.

    The gateway accepts only headers the binding lists in `owned_headers`; any
    other name makes the whole answer invalid.
    """

    op: Literal["set", "append", "remove"]
    name: str
    values: tuple[str, ...] = ()

    @classmethod
    def set(cls, name: str, *values: str) -> Mutation:
        """Replaces every value of the header with `values` (at least one)."""
        return cls("set", _header_name(name), _values(values))

    @classmethod
    def append(cls, name: str, *values: str) -> Mutation:
        """Adds `values` (at least one) after the values already present."""
        return cls("append", _header_name(name), _values(values))

    @classmethod
    def remove(cls, name: str) -> Mutation:
        """Removes the header."""
        return cls("remove", _header_name(name), ())


def _values(values: tuple[str, ...]) -> tuple[str, ...]:
    if not values or not all(isinstance(v, str) for v in values):
        raise ValueError("set and append need at least one string value")
    return values


@dataclass(frozen=True, slots=True)
class Continue:
    """Let the request go on, after applying `mutations` in order."""

    mutations: tuple[Mutation, ...] = ()

    def __post_init__(self) -> None:
        mutations = tuple(self.mutations)
        if not all(isinstance(m, Mutation) for m in mutations):
            raise TypeError("Continue(mutations=...) takes Mutation objects")
        object.__setattr__(self, "mutations", mutations)


@dataclass(frozen=True, slots=True)
class Reject:
    """Answer the request with a 4xx instead of forwarding it.

    Only a binding with `allow_reject: true` may do this. `status` is 400-499,
    `body` at most 4096 bytes, and at most 8 `headers` named `content-type`
    (`text/plain; charset=utf-8`, `application/json` or
    `application/problem+json`), `retry-after` or `www-authenticate`.
    """

    status: int
    body: bytes | str = b""
    headers: tuple[tuple[str, str], ...] = field(default=())

    def __post_init__(self) -> None:
        if isinstance(self.status, bool) or not isinstance(self.status, int) or not 400 <= self.status <= 499:
            raise ValueError("a reject status must be an integer from 400 to 499")
        body = self.body.encode() if isinstance(self.body, str) else bytes(self.body)
        if len(body) > MAX_REJECT_BODY_BYTES:
            raise ValueError(f"a reject body is at most {MAX_REJECT_BODY_BYTES} bytes")
        headers = tuple((_header_name(name), str(value)) for name, value in self.headers)
        if len(headers) > MAX_REJECT_HEADERS:
            raise ValueError(f"a reject has at most {MAX_REJECT_HEADERS} headers")
        for name, value in headers:
            if name not in REJECT_HEADER_NAMES:
                raise ValueError("a reject may only carry content-type, retry-after and www-authenticate")
            if name == "content-type" and value not in REJECT_CONTENT_TYPES:
                raise ValueError("a reject content-type is text/plain; charset=utf-8, application/json or application/problem+json")
        object.__setattr__(self, "body", body)
        object.__setattr__(self, "headers", headers)
```

`python/plugin-server/src/gateway_plugin_sdk/hook.py`:

```python
"""The decorator that marks a plugin's handler."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .types import Continue, Reject, Request

HOOK_ATTRIBUTE = "__gateway_hook__"
BEFORE_UPSTREAM = "before_upstream"

Handler = Callable[[Request], Awaitable[Continue | Reject]]
H = TypeVar("H", bound=Handler)


def before_upstream(handler: H) -> H:
    """Marks `handler` as the plugin's `before_upstream` hook.

    The handler must be an `async def` taking one `Request`. It runs on the
    server's event loop, so it must not block (no `time.sleep`, no blocking
    I/O, no long CPU loop: the watchdog restarts a server whose loop stalls)
    and it must not swallow `asyncio.CancelledError`, which is how the gateway
    stops a call that passed its deadline. A synchronous handler is refused.
    """
    if not inspect.iscoroutinefunction(handler):
        raise TypeError("a before_upstream handler must be an `async def`")
    setattr(handler, HOOK_ATTRIBUTE, BEFORE_UPSTREAM)
    return handler


def hook_of(obj: object) -> str | None:
    """The hook name a callable was marked with, or None."""
    value = getattr(obj, HOOK_ATTRIBUTE, None)
    return value if isinstance(value, str) else None
```

`python/plugin-server/src/gateway_plugin_sdk/__init__.py`:

```python
"""SDK `gateway.python/v1` for ZAAF Gracia Python plugins.

    from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream

    @before_upstream
    async def handle(request: Request) -> Continue:
        return Continue([Mutation.set("x-gateway", request.config["value"])])
"""

from .hook import before_upstream
from .types import SDK_VERSION, Continue, Headers, Mutation, Reject, Request

__all__ = ["SDK_VERSION", "Continue", "Headers", "Mutation", "Reject", "Request", "before_upstream"]
```

- [ ] **Step 7: Run the tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_sdk.py
```

Expected: `13 passed`.

- [ ] **Step 8: Commit**

```bash
git add python/plugin-server/pyproject.toml python/plugin-server/requirements-build.in python/plugin-server/requirements.lock python/plugin-server/requirements-dev.lock python/plugin-server/src/gateway_plugin_sdk python/plugin-server/tests/test_sdk.py
git commit -m "feat(plugin-server): add the plugin SDK, package metadata and hash-checked locks"
```

---

### Task 2: Server configuration and server-side limits

**Files:**
- Create: `python/plugin-server/src/gateway_plugin_server/config.py`, `python/plugin-server/src/gateway_plugin_server/limits.py`
- Create: `python/plugin-server/tests/test_config.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces:
  - `gateway_plugin_server.config`: `ConfigError(Exception)`; `ServerConfig(socket_path: str, plugin_dir: str, max_in_flight: int = 64, max_request_bytes: int = 32768, max_response_bytes: int = 16384)` (frozen); `parse_config(raw: object) -> ServerConfig`; `load_config(path: str | Path) -> ServerConfig`.
  - `gateway_plugin_server.limits`: `MAX_CALL_SECONDS = 1.0`; `MAX_DESCRIBE_BYTES = 1 << 20`; `call_budget(remaining_timeout_ms: int, grpc_remaining: float | None) -> float`; `grpc_options(config: ServerConfig) -> list[tuple[str, int]]`; `new_server(config: ServerConfig) -> grpc.aio.Server`.

The bounds are the gateway's (`plugin_servers[]`, spec 6.1), so any value the gateway accepts for the same field is accepted here. `call_budget` is the rule of spec section 14: the handler runs for the smallest of the request's `remaining_timeout_ms`, the gRPC deadline left and one second (a call with neither still stops after one second, which is the largest `deadline_ms` the gateway allows).

- [ ] **Step 1: Write the tests first**

`python/plugin-server/tests/test_config.py`:

```python
"""The server configuration and the server-side limits (C4 spec sections 6.1 and 14)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gateway_plugin_server.config import ConfigError, ServerConfig, load_config, parse_config
from gateway_plugin_server.limits import MAX_CALL_SECONDS, call_budget, grpc_options

MINIMAL = {"socket_path": "/run/gateway-plugin/enrich.sock", "plugin_dir": "/opt/plugins"}


def test_the_defaults_are_the_gateway_defaults() -> None:
    assert parse_config(MINIMAL) == ServerConfig(
        socket_path="/run/gateway-plugin/enrich.sock",
        plugin_dir="/opt/plugins",
        max_in_flight=64,
        max_request_bytes=32768,
        max_response_bytes=16384,
    )


def test_every_field_can_be_set_inside_its_bounds() -> None:
    config = parse_config({**MINIMAL, "max_in_flight": 1024, "max_request_bytes": 1024, "max_response_bytes": 1048576})
    assert (config.max_in_flight, config.max_request_bytes, config.max_response_bytes) == (1024, 1024, 1048576)


@pytest.mark.parametrize(
    "change",
    [
        {"socket_path": "relative.sock"},
        {"socket_path": "/" + "a" * 100},
        {"socket_path": "/run/a\0b"},
        {"socket_path": 7},
        {"plugin_dir": "plugins"},
        {"max_in_flight": 0},
        {"max_in_flight": 1025},
        {"max_in_flight": True},
        {"max_in_flight": "64"},
        {"max_request_bytes": 1023},
        {"max_request_bytes": 1048577},
        {"max_response_bytes": 255},
        {"unknown": 1},
    ],
)
def test_a_value_outside_the_bounds_is_refused(change: dict) -> None:
    with pytest.raises(ConfigError):
        parse_config({**MINIMAL, **change})


def test_missing_required_fields_and_non_objects_are_refused() -> None:
    for raw in ([], "x", {}, {"socket_path": "/a.sock"}, {"plugin_dir": "/p"}):
        with pytest.raises(ConfigError):
            parse_config(raw)


def test_a_file_is_read_and_its_problems_are_reported_without_values(tmp_path: Path) -> None:
    path = tmp_path / "server.json"
    path.write_text(json.dumps(MINIMAL))
    assert load_config(path).plugin_dir == "/opt/plugins"
    path.write_text("{")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)
    path.write_text(" " * 70000)
    with pytest.raises(ConfigError, match="larger than"):
        load_config(path)
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "missing.json")


def test_the_call_budget_is_the_smallest_known_bound() -> None:
    assert call_budget(0, None) == MAX_CALL_SECONDS
    assert call_budget(20, None) == 0.02
    assert call_budget(20, 0.5) == 0.02
    assert call_budget(500, 0.01) == 0.01
    assert call_budget(5000, None) == MAX_CALL_SECONDS
    assert call_budget(20, -1.0) == 0.0


def test_the_grpc_options_carry_the_message_limits() -> None:
    options = dict(grpc_options(ServerConfig("/a.sock", "/p", max_request_bytes=2048, max_response_bytes=512)))
    assert options["grpc.max_receive_message_length"] == 2048
    assert options["grpc.max_send_message_length"] >= 1 << 20  # a Describe answer must fit
    assert options["grpc.so_reuseport"] == 0
```

- [ ] **Step 2: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_config.py
```

Expected: `ModuleNotFoundError: No module named 'gateway_plugin_server.config'`.

- [ ] **Step 3: Create `config.py`**

```python
"""The plugin server's own configuration file (`/etc/gateway-plugin/server.json`)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

MAX_CONFIG_BYTES = 65536

# The bounds are the gateway's `plugin_servers[]` bounds (C4 spec section 6.1), so a
# value the gateway accepts is a value this server accepts.
MAX_IN_FLIGHT = (1, 1024)
MAX_REQUEST_BYTES = (1024, 1048576)
MAX_RESPONSE_BYTES = (256, 1048576)
MAX_SOCKET_PATH_BYTES = 100


class ConfigError(Exception):
    """The server configuration is unusable. The message names the field, never a value."""


@dataclass(frozen=True, slots=True)
class ServerConfig:
    socket_path: str
    plugin_dir: str
    max_in_flight: int = 64
    max_request_bytes: int = 32768
    max_response_bytes: int = 16384


def _absolute_path(raw: dict[str, object], key: str, max_bytes: int | None = None) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.startswith("/") or "\0" in value:
        raise ConfigError(f"{key} must be an absolute path")
    if max_bytes is not None and len(value.encode()) > max_bytes:
        raise ConfigError(f"{key} is at most {max_bytes} bytes")
    return value


def _bounded(raw: dict[str, object], key: str, default: int, bounds: tuple[int, int]) -> int:
    value = raw.get(key, default)
    low, high = bounds
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{key} must be an integer from {low} to {high}")
    return value


def parse_config(raw: object) -> ServerConfig:
    """Checks a decoded JSON document; unknown keys are refused."""
    if not isinstance(raw, dict):
        raise ConfigError("the configuration must be a JSON object")
    known = {"socket_path", "plugin_dir", "max_in_flight", "max_request_bytes", "max_response_bytes"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"unknown configuration key {unknown[0]!r}")
    return ServerConfig(
        socket_path=_absolute_path(raw, "socket_path", MAX_SOCKET_PATH_BYTES),
        plugin_dir=_absolute_path(raw, "plugin_dir"),
        max_in_flight=_bounded(raw, "max_in_flight", 64, MAX_IN_FLIGHT),
        max_request_bytes=_bounded(raw, "max_request_bytes", 32768, MAX_REQUEST_BYTES),
        max_response_bytes=_bounded(raw, "max_response_bytes", 16384, MAX_RESPONSE_BYTES),
    )


def load_config(path: str | Path) -> ServerConfig:
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as error:
        raise ConfigError(f"cannot read the configuration file: {error.strerror}") from error
    if len(data) > MAX_CONFIG_BYTES:
        raise ConfigError(f"the configuration file is larger than {MAX_CONFIG_BYTES} bytes")
    try:
        raw = json.loads(data)
    except ValueError as error:
        raise ConfigError("the configuration file is not valid JSON") from error
    return parse_config(raw)
```

- [ ] **Step 4: Create `limits.py`**

```python
"""Server-side limits (C4 spec section 14): concurrency, message sizes and the per-call deadline."""

from __future__ import annotations

import grpc

from .config import ServerConfig

# The gateway never asks for more than 1000 ms (`deadline_ms` maximum). A call with no
# usable deadline at all is still bounded by this.
MAX_CALL_SECONDS = 1.0

# The gateway reads a `Describe` answer under its own 1 MiB limit (not `max_response_bytes`), so the
# transport must be able to send that much; `Execute` answers are bounded by the servicer instead.
MAX_DESCRIBE_BYTES = 1 << 20


def call_budget(remaining_timeout_ms: int, grpc_remaining: float | None) -> float:
    """Seconds a handler may run: the smallest of the request's own
    `remaining_timeout_ms` (0 means not set), the time left on the gRPC deadline
    and `MAX_CALL_SECONDS`. A deadline already passed gives 0."""
    budgets = [MAX_CALL_SECONDS]
    if remaining_timeout_ms > 0:
        budgets.append(remaining_timeout_ms / 1000)
    if grpc_remaining is not None:
        budgets.append(max(grpc_remaining, 0.0))
    return min(budgets)


def grpc_options(config: ServerConfig) -> list[tuple[str, int]]:
    """Channel arguments of the server. A request over `max_request_bytes` is answered
    `RESOURCE_EXHAUSTED` by gRPC itself. The `Execute` response limit is enforced by the
    servicer (a larger answer is a plugin bug, not a capacity problem), so the transport's
    send limit only has to fit a `Describe` answer."""
    return [
        ("grpc.max_receive_message_length", config.max_request_bytes),
        ("grpc.max_send_message_length", MAX_DESCRIBE_BYTES + 1024),
        ("grpc.so_reuseport", 0),
    ]


def new_server(config: ServerConfig) -> grpc.aio.Server:
    """A `grpc.aio` server that admits at most `max_in_flight` calls at once; the next
    one is answered `RESOURCE_EXHAUSTED`, which the gateway reads as `plugin_overloaded`."""
    return grpc.aio.server(
        maximum_concurrent_rpcs=config.max_in_flight,
        options=grpc_options(config),
    )
```

- [ ] **Step 5: Run the tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_config.py
```

Expected: `19 passed`.

- [ ] **Step 6: Commit**

```bash
git add python/plugin-server/src/gateway_plugin_server/config.py python/plugin-server/src/gateway_plugin_server/limits.py python/plugin-server/tests/test_config.py
git commit -m "feat(plugin-server): add the server configuration and the call limits"
```

---

### Task 3: The manifest contract and the schema helpers

**Files:**
- Create: `contracts/config/python-plugin-v1.schema.json`, `python/plugin-server/src/gateway_plugin_server/schemas/python-plugin-v1.schema.json` (byte-identical copy)
- Create: `python/plugin-server/src/gateway_plugin_server/{schema,manifest}.py`
- Create: `python/plugin-server/tests/test_manifest.py`

**Interfaces:**
- Consumes: `package-data` of Task 1 (`schemas/*.json`).
- Produces:
  - `gateway_plugin_server.schema`: `validate_document(schema: dict, value: Any, pointer: str = "") -> str | None` (JSON pointer of the first mismatch, `""` for the root, `None` when valid; raises `NotImplementedError` for a keyword it does not know, so the contract cannot grow unnoticed); `check_config_schema(schema: Any, depth: int = 0) -> bool` (the subset of `crates/gateway-lua/src/schema.rs`).
  - `gateway_plugin_server.manifest`: `ManifestError(Exception)`; `Manifest(id: str, version: str, config_schema: dict)` (frozen); `manifest_schema() -> dict` (the packaged copy); `parse_manifest(data: bytes) -> Manifest`; `MAX_MANIFEST_BYTES = 65536`.
  - The contract file `contracts/config/python-plugin-v1.schema.json`.

The contract is modelled on `lua-plugin-v1.schema.json` with two differences, both on purpose: `sdk_version` is `gateway.python/v1` and `entrypoint` is `plugin.py`, and there is no `limits` object (a Python plugin's limits are the server's, set in `server.json`, not per plugin). The gateway reads `config_schema_json` from `Describe` and checks every binding's `config` against it during the handshake (C4b), so the subset check here makes a plugin whose schema the gateway would refuse fail at server start instead.

- [ ] **Step 1: Write the tests first**

`python/plugin-server/tests/test_manifest.py`:

```python
"""Manifest and JSON Schema helpers (C4 spec section 14)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from gateway_plugin_server.manifest import Manifest, ManifestError, manifest_schema, parse_manifest
from gateway_plugin_server.schema import check_config_schema, validate_document

REPO = Path(__file__).resolve().parents[3]
GOOD = {
    "id": "add-header",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object", "properties": {"value": {"type": "string", "minLength": 1}}, "required": ["value"]},
}


def encode(document: object) -> bytes:
    return json.dumps(document).encode()


def test_the_packaged_schema_is_the_contract_file() -> None:
    contract = (REPO / "contracts/config/python-plugin-v1.schema.json").read_text("utf-8")
    assert manifest_schema() == json.loads(contract)


def test_a_good_manifest_is_accepted() -> None:
    manifest = parse_manifest(encode(GOOD))
    assert manifest == Manifest("add-header", "0.1.0", GOOD["config_schema"])


@pytest.mark.parametrize(
    ("change", "pointer"),
    [
        (lambda m: m.pop("id"), "/id"),
        (lambda m: m.update(id="Bad_Id"), "/id"),
        (lambda m: m.update(version="1.0"), "/version"),
        (lambda m: m.update(sdk_version="gateway.lua/v1"), "/sdk_version"),
        (lambda m: m.update(entrypoint="main.py"), "/entrypoint"),
        (lambda m: m.update(hooks=[]), "/hooks"),
        (lambda m: m.update(hooks=["before_upstream", "before_upstream"]), "/hooks"),
        (lambda m: m.update(hooks=["after_response"]), "/hooks/0"),
        (lambda m: m.update(capabilities=["network"]), "/capabilities/0"),
        (lambda m: m.update(limits={}), "/limits"),
        (lambda m: m.update(config_schema=[]), "/config_schema"),
    ],
)
def test_a_manifest_that_breaks_the_schema_names_the_location(change, pointer: str) -> None:
    document = copy.deepcopy(GOOD)
    change(document)
    with pytest.raises(ManifestError, match=f"at {pointer}$"):
        parse_manifest(encode(document))


def test_a_manifest_that_is_not_json_or_too_large_is_refused() -> None:
    with pytest.raises(ManifestError, match="not valid JSON"):
        parse_manifest(b"{")
    with pytest.raises(ManifestError, match="larger than"):
        parse_manifest(b" " * 70000)


def test_a_config_schema_outside_the_subset_is_refused() -> None:
    for schema in ({"oneOf": []}, {"type": "null"}, {"properties": {"a": {"pattern": "x"}}}, {"additionalProperties": {}}):
        document = copy.deepcopy(GOOD)
        document["config_schema"] = schema
        with pytest.raises(ManifestError, match="unsupported JSON Schema feature"):
            parse_manifest(encode(document))


def test_the_subset_accepts_what_the_gateway_accepts() -> None:
    assert check_config_schema({})
    assert check_config_schema(
        {
            "type": "object",
            "title": "t",
            "properties": {"n": {"type": "integer", "minimum": 0, "maximum": 3}, "l": {"type": "array", "items": {"enum": [1]}, "maxItems": 2}},
            "required": ["n"],
            "additionalProperties": False,
        }
    )
    deep: dict = {}
    node = deep
    for _ in range(17):
        node["properties"] = {"a": {}}
        node = node["properties"]["a"]
    assert not check_config_schema(deep)


def test_the_document_validator_fails_loudly_on_a_keyword_it_does_not_know() -> None:
    with pytest.raises(NotImplementedError):
        validate_document({"oneOf": []}, 1)
    assert validate_document({"type": "integer"}, True) == ""
```

- [ ] **Step 2: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_manifest.py
```

Expected: `ModuleNotFoundError: No module named 'gateway_plugin_server.manifest'`.

- [ ] **Step 3: Create the contract and its packaged copy**

`contracts/config/python-plugin-v1.schema.json`:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://gateway.example.org/schemas/python-plugin-v1.schema.json",
  "title": "Python plugin SDK v1 manifest",
  "type": "object",
  "properties": {
    "id": {
      "type": "string",
      "pattern": "^[a-z][a-z0-9-]{0,62}$"
    },
    "version": {
      "type": "string",
      "pattern": "^[0-9]+\\.[0-9]+\\.[0-9]+$"
    },
    "sdk_version": {
      "const": "gateway.python/v1"
    },
    "entrypoint": {
      "const": "plugin.py"
    },
    "hooks": {
      "type": "array",
      "items": {
        "const": "before_upstream"
      },
      "minItems": 1,
      "maxItems": 1,
      "uniqueItems": true
    },
    "capabilities": {
      "type": "array",
      "items": {
        "const": "request.headers.write"
      },
      "minItems": 1,
      "maxItems": 1,
      "uniqueItems": true
    },
    "config_schema": {
      "type": "object"
    }
  },
  "required": [
    "id",
    "version",
    "sdk_version",
    "entrypoint",
    "hooks",
    "capabilities",
    "config_schema"
  ],
  "additionalProperties": false
}
```

```bash
mkdir -p python/plugin-server/src/gateway_plugin_server/schemas
cp contracts/config/python-plugin-v1.schema.json python/plugin-server/src/gateway_plugin_server/schemas/python-plugin-v1.schema.json
```

`test_the_packaged_schema_is_the_contract_file` fails whenever the two differ, so a change to the contract must be copied.

- [ ] **Step 4: Create `schema.py` and `manifest.py`**

`python/plugin-server/src/gateway_plugin_server/schema.py`:

```python
"""The two small JSON Schema tools the loader needs, without a dependency.

`validate_document` checks a decoded manifest against `python-plugin-v1.schema.json`
(it knows only the keywords that file uses and fails loudly on any other, so the
schema cannot change without this module noticing). `check_config_schema` checks that
a plugin's `config_schema` stays inside the subset the gateway understands, the same
rules as `crates/gateway-lua/src/schema.rs`.
"""

from __future__ import annotations

import re
from typing import Any

MAX_SCHEMA_DEPTH = 16
_ANNOTATIONS = {"$schema", "$id", "$comment", "title", "description"}
_JSON_TYPES = ("object", "string", "integer", "number", "boolean", "array")


def _is_type(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise NotImplementedError(f"JSON type {name!r}")


def validate_document(schema: dict[str, Any], value: Any, pointer: str = "") -> str | None:
    """None when `value` satisfies `schema`, else the JSON pointer of the first mismatch."""
    for key, rule in schema.items():
        if key in _ANNOTATIONS:
            continue
        if key == "type":
            if not _is_type(value, rule):
                return pointer
        elif key == "const":
            if value != rule or type(value) is not type(rule):
                return pointer
        elif key == "pattern":
            if not isinstance(value, str) or re.search(rule, value) is None:
                return pointer
        elif key in ("minItems", "maxItems"):
            if isinstance(value, list) and (len(value) < rule if key == "minItems" else len(value) > rule):
                return pointer
        elif key == "uniqueItems":
            if rule and isinstance(value, list):
                seen: list[Any] = []
                for item in value:
                    if item in seen:
                        return pointer
                    seen.append(item)
        elif key == "items":
            if isinstance(value, list):
                for index, item in enumerate(value):
                    bad = validate_document(rule, item, f"{pointer}/{index}")
                    if bad is not None:
                        return bad
        elif key == "properties":
            if isinstance(value, dict):
                for name, sub in rule.items():
                    if name in value:
                        bad = validate_document(sub, value[name], f"{pointer}/{name}")
                        if bad is not None:
                            return bad
        elif key == "required":
            if isinstance(value, dict):
                for name in rule:
                    if name not in value:
                        return f"{pointer}/{name}"
        elif key == "additionalProperties":
            if rule is False and isinstance(value, dict):
                for name in value:
                    if name not in schema.get("properties", {}):
                        return f"{pointer}/{name}"
            elif rule is not False:
                raise NotImplementedError("additionalProperties other than false")
        else:
            raise NotImplementedError(f"JSON Schema keyword {key!r}")
    return None


def check_config_schema(schema: Any, depth: int = 0) -> bool:
    """True when `schema` uses only what the gateway can check: `type`, `properties`,
    `required`, `additionalProperties` (boolean), `minLength`, `maxLength`, `minimum`,
    `maximum`, `enum`, `items`, `minItems`, `maxItems` and the annotations `title`,
    `description` and `$comment`, at most 16 levels deep."""
    if not isinstance(schema, dict) or depth > MAX_SCHEMA_DEPTH:
        return False
    for key, value in schema.items():
        if key == "type":
            ok = isinstance(value, str) and value in _JSON_TYPES
        elif key == "properties":
            ok = isinstance(value, dict) and all(check_config_schema(sub, depth + 1) for sub in value.values())
        elif key == "items":
            ok = check_config_schema(value, depth + 1)
        elif key == "required":
            ok = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif key == "additionalProperties":
            ok = isinstance(value, bool)
        elif key in ("minLength", "maxLength", "minItems", "maxItems"):
            ok = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        elif key in ("minimum", "maximum"):
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif key == "enum":
            ok = isinstance(value, list) and len(value) > 0
        elif key in ("title", "description", "$comment"):
            ok = isinstance(value, str)
        else:
            ok = False
        if not ok:
            return False
    return True
```

`python/plugin-server/src/gateway_plugin_server/manifest.py`:

```python
"""A plugin's `manifest.json`, checked against `python-plugin-v1.schema.json`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from importlib import resources
from typing import Any

from .schema import check_config_schema, validate_document

MAX_MANIFEST_BYTES = 65536


class ManifestError(Exception):
    """The manifest is not valid. The message names a location, never a value."""


@dataclass(frozen=True, slots=True)
class Manifest:
    id: str
    version: str
    config_schema: dict[str, Any]


def manifest_schema() -> dict[str, Any]:
    """The packaged copy of `contracts/config/python-plugin-v1.schema.json` (a test keeps
    the two identical)."""
    text = resources.files("gateway_plugin_server").joinpath("schemas/python-plugin-v1.schema.json").read_text("utf-8")
    return json.loads(text)


def parse_manifest(data: bytes) -> Manifest:
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError(f"manifest.json is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        raw = json.loads(data)
    except ValueError as error:
        raise ManifestError("manifest.json is not valid JSON") from error
    bad = validate_document(manifest_schema(), raw)
    if bad is not None:
        raise ManifestError(f"manifest.json does not match python-plugin-v1 at {bad or '/'}")
    if not check_config_schema(raw["config_schema"]):
        raise ManifestError("manifest.json config_schema uses an unsupported JSON Schema feature")
    return Manifest(id=raw["id"], version=raw["version"], config_schema=raw["config_schema"])
```

- [ ] **Step 5: Run the tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_manifest.py
```

Expected: `17 passed`.

- [ ] **Step 6: Commit**

```bash
git add contracts/config/python-plugin-v1.schema.json python/plugin-server/src/gateway_plugin_server/schemas python/plugin-server/src/gateway_plugin_server/schema.py python/plugin-server/src/gateway_plugin_server/manifest.py python/plugin-server/tests/test_manifest.py
git commit -m "feat(plugin-server): add the Python plugin manifest contract and its checks"
```

---

### Task 4: The loader

**Files:**
- Create: `python/plugin-server/src/gateway_plugin_server/loader.py`
- Create: `python/plugin-server/tests/test_loader.py`

**Interfaces:**
- Consumes: `Manifest`, `parse_manifest`, `ManifestError`, `MAX_MANIFEST_BYTES` (Task 3); `hook_of`, `BEFORE_UPSTREAM`, `Handler` (Task 1).
- Produces: `PluginLoadError(plugin: str, reason: str)`; `LoadedPlugin(manifest: Manifest, handler: Handler)` (frozen); `load_plugin(directory: str, name: str) -> LoadedPlugin`; `load_plugins(plugin_dir: str) -> dict[str, LoadedPlugin]` (sorted by name); `MAX_PLUGIN_BYTES = 1048576`.

Rules (spec section 14, decisions O1 to O3): `plugin_dir` is resolved with `realpath` once (it may be reached through the `current` release link); everything below it must be a real directory or a regular file, never a link, and not writable by group or others; a directory name is a lowercase identifier equal to the manifest `id`; `plugin.py` must define exactly one `@before_upstream` handler and it must be an `async def` (the decorator already refuses a synchronous function; the loader checks again for a handler marked by hand); an import error, `SystemExit` or syntax error is a load error that names the plugin and the exception type; a missing or non-directory `plugin_dir` is an error and an empty one only logs a warning. The code runs in the server process: it is trusted administrator code, and the loader's job is only to refuse a layout somebody else could have swapped.

- [ ] **Step 1: Write the tests first**

`python/plugin-server/tests/test_loader.py`:

```python
"""The plugin loader (C4 spec section 14)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gateway_plugin_server.loader import PluginLoadError, load_plugin, load_plugins

MANIFEST = {
    "id": "demo",
    "version": "1.2.3",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object"},
}
CODE = """
from gateway_plugin_sdk import Continue, before_upstream

@before_upstream
async def handle(request):
    return Continue()
"""


def make(root: Path, name: str = "demo", code: str = CODE, manifest: dict | None = None) -> Path:
    directory = root / name
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps(manifest or {**MANIFEST, "id": name}))
    (directory / "plugin.py").write_text(code)
    return directory


def test_a_plugin_is_loaded_with_its_manifest_and_handler(tmp_path: Path) -> None:
    make(tmp_path)
    loaded = load_plugins(str(tmp_path))
    assert list(loaded) == ["demo"]
    assert loaded["demo"].manifest.version == "1.2.3"
    assert loaded["demo"].handler.__name__ == "handle"


def test_the_plugin_dir_may_be_reached_through_a_link_but_nothing_below_it(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    make(real)
    link = tmp_path / "current"
    link.symlink_to(real)
    assert list(load_plugins(str(link))) == ["demo"]
    (real / "other").symlink_to(real / "demo")
    with pytest.raises(PluginLoadError, match="symbolic link"):
        load_plugins(str(link))


def test_hidden_entries_are_ignored_and_other_names_are_refused(tmp_path: Path) -> None:
    make(tmp_path)
    (tmp_path / ".git").mkdir()
    assert list(load_plugins(str(tmp_path))) == ["demo"]
    (tmp_path / "Bad_Name").mkdir()
    with pytest.raises(PluginLoadError, match="lowercase identifier"):
        load_plugins(str(tmp_path))


def test_an_empty_plugin_dir_starts_with_a_warning_and_a_missing_one_does_not(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert load_plugins(str(tmp_path)) == {}
    assert "holds no plugin" in caplog.text
    with pytest.raises(PluginLoadError, match="cannot be read"):
        load_plugins(str(tmp_path / "missing"))
    (tmp_path / "file").write_text("x")
    with pytest.raises(PluginLoadError, match="not a directory"):
        load_plugins(str(tmp_path / "file"))


@pytest.mark.parametrize("target", ["plugin.py", "manifest.json"])
def test_a_symlinked_file_is_refused(tmp_path: Path, target: str) -> None:
    directory = make(tmp_path)
    real = tmp_path / "elsewhere"
    real.write_text((directory / target).read_text())
    (directory / target).unlink()
    (directory / target).symlink_to(real)
    with pytest.raises(PluginLoadError, match="symbolic link"):
        load_plugin(str(tmp_path), "demo")


def test_a_file_or_directory_others_can_write_is_refused(tmp_path: Path) -> None:
    directory = make(tmp_path)
    os.chmod(directory / "plugin.py", 0o664)
    with pytest.raises(PluginLoadError, match="writable"):
        load_plugin(str(tmp_path), "demo")
    os.chmod(directory / "plugin.py", 0o644)
    os.chmod(directory, 0o775)
    with pytest.raises(PluginLoadError, match="writable"):
        load_plugin(str(tmp_path), "demo")
    os.chmod(directory, 0o755)
    os.chmod(tmp_path, 0o777)
    with pytest.raises(PluginLoadError, match="plugin_dir is writable"):
        load_plugins(str(tmp_path))
    os.chmod(tmp_path, 0o755)


def test_a_missing_file_or_a_directory_name_that_differs_from_the_id_is_refused(tmp_path: Path) -> None:
    directory = make(tmp_path)
    (directory / "plugin.py").unlink()
    with pytest.raises(PluginLoadError, match="cannot be read"):
        load_plugin(str(tmp_path), "demo")
    make(tmp_path, "other", manifest={**MANIFEST, "id": "demo"})
    with pytest.raises(PluginLoadError, match="must equal the manifest id"):
        load_plugin(str(tmp_path), "other")


def test_a_manifest_problem_is_reported_with_the_plugin_name(tmp_path: Path) -> None:
    make(tmp_path, manifest={**MANIFEST, "sdk_version": "gateway.lua/v1"})
    with pytest.raises(PluginLoadError, match=r"plugin 'demo'.*sdk_version"):
        load_plugin(str(tmp_path), "demo")


def test_a_synchronous_handler_is_refused_at_load(tmp_path: Path) -> None:
    code = "from gateway_plugin_sdk import Continue, before_upstream\n@before_upstream\ndef handle(request):\n    return Continue()\n"
    make(tmp_path, code=code)
    with pytest.raises(PluginLoadError, match="must be an `async def`"):
        load_plugin(str(tmp_path), "demo")


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("x = 1\n", "exactly one"),
        (CODE + CODE.replace("handle", "handle2"), "exactly one"),
        ("raise RuntimeError('boom')\n", r"failed to load \(RuntimeError: boom\)"),
        ("def broken(:\n", r"failed to load \(SyntaxError"),
        ("import sys\nsys.exit(3)\n", r"failed to load \(SystemExit"),
    ],
)
def test_a_plugin_that_does_not_define_one_handler_or_fails_on_import_is_refused(tmp_path: Path, code: str, message: str) -> None:
    make(tmp_path, code=code)
    with pytest.raises(PluginLoadError, match=message):
        load_plugin(str(tmp_path), "demo")


def test_one_handler_under_two_names_counts_once(tmp_path: Path) -> None:
    make(tmp_path, code=CODE + "alias = handle\n")
    assert load_plugin(str(tmp_path), "demo").handler.__name__ == "handle"


def test_a_plugin_that_is_too_large_is_refused(tmp_path: Path) -> None:
    make(tmp_path, code=CODE + "#" + "x" * 1048576)
    with pytest.raises(PluginLoadError, match="larger than"):
        load_plugin(str(tmp_path), "demo")
```

- [ ] **Step 2: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_loader.py
```

Expected: `ModuleNotFoundError: No module named 'gateway_plugin_server.loader'`.

- [ ] **Step 3: Create `loader.py`**

```python
"""Loads the plugins under `plugin_dir` once, at start (C4 spec section 14).

Each plugin is a directory `<plugin_dir>/<id>/` holding `manifest.json` and
`plugin.py`. The code is trusted administrator code and runs in this process
without a sandbox; what the loader refuses is a layout an attacker could use to
swap it: a symbolic link, a file that is not a plain file, a path another user
can write. A plugin that cannot be loaded stops the server (nothing is served
half-loaded), and a plugin is never reloaded while the server runs.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import stat
import types
from dataclasses import dataclass

from gateway_plugin_sdk.hook import BEFORE_UPSTREAM, Handler, hook_of

from .manifest import MAX_MANIFEST_BYTES, Manifest, ManifestError, parse_manifest

log = logging.getLogger("gateway_plugin_server.loader")

MAX_PLUGIN_BYTES = 1048576
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9-]{0,62}$")


class PluginLoadError(Exception):
    """A plugin cannot be loaded. The message names the plugin and the reason."""

    def __init__(self, plugin: str, reason: str) -> None:
        super().__init__(f"plugin {plugin!r}: {reason}")
        self.plugin = plugin
        self.reason = reason


@dataclass(frozen=True, slots=True)
class LoadedPlugin:
    manifest: Manifest
    handler: Handler


def _check_entry(path: str, label: str, plugin: str, want_dir: bool) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as error:
        raise PluginLoadError(plugin, f"{label} cannot be read ({error.strerror})") from error
    if stat.S_ISLNK(info.st_mode):
        raise PluginLoadError(plugin, f"{label} is a symbolic link")
    if not (stat.S_ISDIR(info.st_mode) if want_dir else stat.S_ISREG(info.st_mode)):
        raise PluginLoadError(plugin, f"{label} is not a {'directory' if want_dir else 'regular file'}")
    if info.st_mode & 0o022:
        raise PluginLoadError(plugin, f"{label} is writable by its group or by others")
    return info


def _read(path: str, label: str, plugin: str, limit: int) -> bytes:
    info = _check_entry(path, label, plugin, want_dir=False)
    if info.st_size > limit:
        raise PluginLoadError(plugin, f"{label} is larger than {limit} bytes")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        return handle.read(limit + 1)


def _handler_of(module: types.ModuleType, plugin: str) -> Handler:
    found: list[Handler] = []
    for value in vars(module).values():
        if callable(value) and hook_of(value) == BEFORE_UPSTREAM and not any(value is seen for seen in found):
            found.append(value)
    if len(found) != 1:
        raise PluginLoadError(plugin, f"plugin.py must define exactly one @before_upstream handler (found {len(found)})")
    if not inspect.iscoroutinefunction(found[0]):
        raise PluginLoadError(plugin, "the before_upstream handler must be an `async def`")
    return found[0]


def load_plugin(directory: str, name: str) -> LoadedPlugin:
    """Loads `<directory>/<name>`; `name` is the plugin's id."""
    root = os.path.join(directory, name)
    _check_entry(root, "the plugin directory", name, want_dir=True)
    try:
        manifest = parse_manifest(_read(os.path.join(root, "manifest.json"), "manifest.json", name, MAX_MANIFEST_BYTES))
    except ManifestError as error:
        raise PluginLoadError(name, str(error)) from error
    if manifest.id != name:
        raise PluginLoadError(name, "the directory name must equal the manifest id")
    path = os.path.join(root, "plugin.py")
    source = _read(path, "plugin.py", name, MAX_PLUGIN_BYTES)
    module = types.ModuleType("gateway_plugin_" + name.replace("-", "_"))
    module.__file__ = path
    try:
        exec(compile(source, path, "exec"), module.__dict__)  # trusted administrator code
    except (Exception, SystemExit) as error:
        raise PluginLoadError(name, f"plugin.py failed to load ({type(error).__name__}: {error})") from error
    return LoadedPlugin(manifest, _handler_of(module, name))


def load_plugins(plugin_dir: str) -> dict[str, LoadedPlugin]:
    """Loads every plugin directory. The directory path is resolved once (it may sit
    behind the `current` release link); nothing below it may be a link."""
    root = os.path.realpath(plugin_dir)
    try:
        info = os.stat(root)
    except OSError as error:
        raise PluginLoadError("-", f"plugin_dir cannot be read ({error.strerror})") from error
    if not stat.S_ISDIR(info.st_mode):
        raise PluginLoadError("-", "plugin_dir is not a directory")
    if info.st_mode & 0o022:
        raise PluginLoadError("-", "plugin_dir is writable by its group or by others")
    loaded: dict[str, LoadedPlugin] = {}
    for name in sorted(os.listdir(root)):
        if name.startswith("."):
            continue
        if not _IDENTIFIER.match(name):
            raise PluginLoadError(name, "a plugin directory name is a lowercase identifier")
        loaded[name] = load_plugin(root, name)
        log.info("plugin_loaded name=%s version=%s", name, loaded[name].manifest.version)
    if not loaded:
        log.warning("plugin_dir holds no plugin")
    return loaded
```

- [ ] **Step 4: Run the tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_loader.py
```

Expected: `17 passed`.

- [ ] **Step 5: Commit**

```bash
git add python/plugin-server/src/gateway_plugin_server/loader.py python/plugin-server/tests/test_loader.py
git commit -m "feat(plugin-server): add the plugin loader"
```

---

### Task 5: The Unix socket: preparation, binding and verification

**Files:**
- Create: `python/plugin-server/src/gateway_plugin_server/uds.py`
- Create: `python/plugin-server/tests/test_uds.py`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `SocketError(Exception)`; `SOCKET_MODE = 0o660`; `SOCKET_UMASK = 0o117`; `prepare_socket_path(path: str) -> None`; `verify_socket(path: str) -> None`; `bind(server: grpc.aio.Server, path: str) -> None`; `remove_socket(path: str) -> None`.

Rules (spec 5.2): the parent directory must be a real directory (not a link) that group and others cannot write; an existing file at `socket_path` must be a socket that nobody listens on (a failed connect proves it) and only then is it removed; a live server, or any file that is not a socket, stops the start and is never touched; the bind runs under `umask 0117` so the socket is created 0660, then the file is checked with `lstat` (type, exact mode, owner is this user). On a clean stop the server removes its own socket.

- [ ] **Step 1: Write the socket tests first**

`python/plugin-server/tests/test_uds.py`:

```python
"""Socket preparation and verification (C4 spec section 5.2)."""

from __future__ import annotations

import os
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from gateway_plugin_server import uds


def socket_dir() -> str:
    """A short private directory: Unix socket paths are limited to about 100 bytes."""
    return tempfile.mkdtemp(prefix="zp-", dir="/tmp")


@pytest.fixture
def directory():
    path = socket_dir()
    yield path
    for name in os.listdir(path):
        os.unlink(os.path.join(path, name))
    os.rmdir(path)


def listen(path: str) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(path)
    sock.listen()
    return sock


def test_a_missing_socket_needs_no_cleanup(directory: str) -> None:
    uds.prepare_socket_path(os.path.join(directory, "a.sock"))


def test_a_stale_socket_is_removed_after_a_failed_connect(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    sock = listen(path)
    sock.close()  # the file stays, nobody listens
    assert os.path.exists(path)
    uds.prepare_socket_path(path)
    assert not os.path.exists(path)


def test_a_socket_somebody_listens_on_is_never_removed(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    sock = listen(path)
    try:
        with pytest.raises(uds.SocketError, match="another process is listening"):
            uds.prepare_socket_path(path)
        assert os.path.exists(path)
    finally:
        sock.close()


def test_a_file_that_is_not_a_socket_is_never_removed(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    Path(path).write_text("data")
    with pytest.raises(uds.SocketError, match="not a socket"):
        uds.prepare_socket_path(path)
    assert os.path.exists(path)


def test_a_socket_directory_others_can_write_or_that_is_a_link_is_refused(directory: str) -> None:
    os.chmod(directory, 0o770)
    with pytest.raises(uds.SocketError, match="writable"):
        uds.prepare_socket_path(os.path.join(directory, "a.sock"))
    os.chmod(directory, 0o700)
    link = directory + "-link"
    os.symlink(directory, link)
    try:
        with pytest.raises(uds.SocketError, match="not a directory"):
            uds.prepare_socket_path(os.path.join(link, "a.sock"))
    finally:
        os.unlink(link)
    with pytest.raises(uds.SocketError, match="cannot be read"):
        uds.prepare_socket_path(os.path.join(directory, "missing", "a.sock"))


def test_verify_refuses_a_wrong_mode_or_a_non_socket(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    sock = listen(path)
    try:
        os.chmod(path, 0o666)
        with pytest.raises(uds.SocketError, match="mode is 0666"):
            uds.verify_socket(path)
        os.chmod(path, 0o660)
        uds.verify_socket(path)
        assert stat.S_IMODE(os.lstat(path).st_mode) == 0o660
    finally:
        sock.close()
    os.unlink(path)
    Path(path).write_text("x")
    with pytest.raises(uds.SocketError, match="not a socket"):
        uds.verify_socket(path)


def test_remove_socket_only_removes_sockets(directory: str) -> None:
    path = os.path.join(directory, "a.sock")
    uds.remove_socket(path)  # missing: fine
    Path(path).write_text("x")
    uds.remove_socket(path)
    assert os.path.exists(path)
```

- [ ] **Step 2: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_uds.py
```

Expected: `ImportError: cannot import name 'uds' from 'gateway_plugin_server'`.

- [ ] **Step 3: Create `uds.py`**

```python
"""The plugin server's Unix socket: created private, verified, never stolen (C4 spec section 5.2)."""

from __future__ import annotations

import os
import socket
import stat

import grpc

SOCKET_MODE = 0o660
SOCKET_UMASK = 0o117


class SocketError(Exception):
    """The socket cannot be made safely. The message names the problem, never a path."""


def prepare_socket_path(path: str) -> None:
    """Checks the parent directory and removes a stale socket.

    The parent must be a real directory that neither its group nor others can write.
    An existing file must be a socket nobody listens on (a failed connect proves it);
    anything else, including a live server, stops the start.
    """
    parent = os.path.dirname(path)
    try:
        info = os.lstat(parent)
    except OSError as error:
        raise SocketError(f"the socket directory cannot be read ({error.strerror})") from error
    if not stat.S_ISDIR(info.st_mode):
        raise SocketError("the socket directory is not a directory (or is a symbolic link)")
    if info.st_mode & 0o022:
        raise SocketError("the socket directory is writable by its group or by others")
    try:
        existing = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(existing.st_mode):
        raise SocketError("socket_path exists and is not a socket")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1.0)
    try:
        probe.connect(path)
    except (ConnectionRefusedError, FileNotFoundError):
        os.unlink(path)  # nobody is listening: a stale socket from a crash
    except OSError as error:
        raise SocketError(f"socket_path cannot be probed ({error.strerror})") from error
    else:
        raise SocketError("another process is listening on socket_path")
    finally:
        probe.close()


def verify_socket(path: str) -> None:
    """The socket the server just created is a socket, mode 0660 and owned by this user."""
    info = os.lstat(path)
    if not stat.S_ISSOCK(info.st_mode):
        raise SocketError("the created file is not a socket")
    if stat.S_IMODE(info.st_mode) != SOCKET_MODE:
        raise SocketError(f"the socket mode is {stat.S_IMODE(info.st_mode):04o}, not {SOCKET_MODE:04o}")
    if info.st_uid != os.geteuid():
        raise SocketError("the socket is not owned by the server's user")


def bind(server: grpc.aio.Server, path: str) -> None:
    """Binds `server` to `path` under `umask 0117`, so the socket never exists with wider rights."""
    previous = os.umask(SOCKET_UMASK)
    try:
        bound = server.add_insecure_port("unix:" + path)
    finally:
        os.umask(previous)
    if bound == 0:
        raise SocketError("the socket cannot be bound")
    verify_socket(path)


def remove_socket(path: str) -> None:
    try:
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            os.unlink(path)
    except FileNotFoundError:
        pass
```

- [ ] **Step 4: Run the tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_uds.py
```

Expected: `7 passed`.

- [ ] **Step 5: Commit**

```bash
git add python/plugin-server/src/gateway_plugin_server/uds.py python/plugin-server/tests/test_uds.py
git commit -m "feat(plugin-server): add the private socket preparation and checks"
```

---

### Task 6: The gRPC servicer and the server loop

**Files:**
- Create: `python/plugin-server/src/gateway_plugin_server/server.py`
- Create: `python/plugin-server/tests/helpers.py`, `python/plugin-server/tests/test_server.py`

**Interfaces:**
- Consumes: `ServerConfig` (Task 2); `call_budget`, `new_server`, `MAX_DESCRIBE_BYTES` (Task 2); `LoadedPlugin` (Task 4); `uds.prepare_socket_path`, `uds.bind`, `uds.remove_socket` (Task 5); the SDK (Task 1); the generated `plugin_pb2` and `plugin_pb2_grpc` (C4a).
- Produces: in `tests/helpers.py`: `make_plugin(handler, name="demo", schema=None) -> LoadedPlugin`, `socket_dir() -> str`, `execute_request(plugin="demo", **fields) -> pb.ExecuteRequest`, `running(plugins, **limits)` (async context manager that starts `serve` on a temporary socket and yields `Running(stub, config, socket)`), `run(coroutine)`. In the package: `PROTOCOL_VERSION = "gateway.plugin/v1"`; `DRAIN_SECONDS = 2.0`; `server_version() -> str`; `freeze(value) -> Any`; `describe_response(plugins) -> pb.DescribeResponse`; `check_describe_fits(plugins) -> None` (raises `ValueError`); `encode_answer(answer) -> pb.ExecuteResponse` (raises `TypeError` for anything but `Continue` or `Reject`); `PluginServicer(plugins, config)`; `async serve(config, plugins, stop: asyncio.Event, on_ready: Callable[[], None]) -> None`.

How a call is served (spec 8, 9 and 14; the status table is in Global Constraints):

1. A request whose `sdk_version` is not `gateway.python/v1` or whose phase is not `PHASE_BEFORE_UPSTREAM` is `INVALID_ARGUMENT`; an unknown `plugin_id` is `NOT_FOUND`; headers that are not ASCII or a config that is not a JSON object are `INVALID_ARGUMENT`. None of these is counted by the gateway's circuit.
2. The handler runs under `asyncio.timeout(call_budget(...))`. When the budget runs out the call is `DEADLINE_EXCEEDED`; a `TimeoutError` raised by the handler itself is a plugin error, not a deadline. A client cancel (`RST_STREAM`) arrives as `asyncio.CancelledError` inside the handler and is re-raised, which is how a call that passed its gateway deadline is stopped.
3. An exception, a result that is neither `Continue` nor `Reject`, or an answer larger than `max_response_bytes` is `INTERNAL` with a fixed message. The traceback goes to the server's own log (the plugin author's journal); the message sent to the gateway never carries it, and the server never logs a header value, config or body itself.
4. The plugin config is parsed once per distinct `(plugin, bytes)` and handed to every call as a deeply read-only structure (mappings and tuples), so one request cannot change what the next sees.
5. `Describe` answers from the loaded manifests, sorted by name, with `config_schema_json` as compact sorted JSON. `serve` refuses to start when that answer would exceed the 1 MiB the gateway accepts.

- [ ] **Step 1: Write the helpers and the tests first**

`python/plugin-server/tests/helpers.py` (also used by Tasks 7 and 8):

```python
"""Shared helpers: a real server on a temporary Unix socket and a client for it."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import grpc

from gateway_plugin_sdk import Request
from gateway_plugin_server.config import ServerConfig
from gateway_plugin_server.loader import LoadedPlugin
from gateway_plugin_server.manifest import Manifest
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc
from gateway_plugin_server.server import serve


def make_plugin(handler: Callable[[Request], Awaitable[Any]], name: str = "demo", schema: dict | None = None) -> LoadedPlugin:
    return LoadedPlugin(Manifest(name, "1.0.0", schema if schema is not None else {"type": "object"}), handler)


def socket_dir() -> str:
    """A short private directory: Unix socket paths are limited to about 100 bytes."""
    return tempfile.mkdtemp(prefix="zp-", dir="/tmp")


def execute_request(plugin: str = "demo", **fields: Any) -> pb.ExecuteRequest:
    base = {
        "sdk_version": "gateway.python/v1",
        "request_id": "req-1",
        "route_id": "api",
        "plugin_id": plugin,
        "phase": pb.PHASE_BEFORE_UPSTREAM,
        "method": "GET",
        "path": "/api/x",
        "plugin_config_json": b"{}",
        "remaining_timeout_ms": 500,
    }
    base.update(fields)
    return pb.ExecuteRequest(**base)


@dataclass
class Running:
    stub: rpc.PluginServiceStub
    config: ServerConfig
    socket: str


@contextlib.asynccontextmanager
async def running(plugins: dict[str, LoadedPlugin], **limits: int) -> AsyncIterator[Running]:
    directory = socket_dir()
    config = ServerConfig(socket_path=os.path.join(directory, "p.sock"), plugin_dir="/unused", **limits)
    stop, ready = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(serve(config, plugins, stop, ready.set))
    waiter = asyncio.create_task(ready.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=10)
        if task.done():
            task.result()  # a start-up failure surfaces here
        async with grpc.aio.insecure_channel("unix:" + config.socket_path) as channel:
            yield Running(rpc.PluginServiceStub(channel), config, config.socket_path)
    finally:
        waiter.cancel()
        stop.set()
        if not task.done():
            await task
        shutil.rmtree(directory, ignore_errors=True)


def run(coroutine: Awaitable[Any]) -> Any:
    return asyncio.run(coroutine)  # type: ignore[arg-type]
```

`python/plugin-server/tests/test_server.py`:

```python
"""The servicer and the server loop with a real gRPC client over a Unix socket (C4 spec sections 8, 9, 14)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time

import grpc
import pytest

from gateway_plugin_sdk import Continue, Mutation, Reject, Request, before_upstream
from gateway_plugin_server.config import ServerConfig
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server import server as server_module
from gateway_plugin_server.server import PROTOCOL_VERSION, serve

from helpers import execute_request, make_plugin, run, running


def code_of(error: grpc.aio.AioRpcError) -> grpc.StatusCode:
    return error.code()


async def expect_status(call, status: grpc.StatusCode) -> grpc.aio.AioRpcError:
    with pytest.raises(grpc.aio.AioRpcError) as caught:
        await call
    assert caught.value.code() == status, caught.value.details()
    return caught.value


def test_describe_lists_every_plugin_with_its_schema_and_hook() -> None:
    schema = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}

    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        plugins = {"b-plugin": make_plugin(handler, "b-plugin", schema), "a-plugin": make_plugin(handler, "a-plugin")}
        async with running(plugins) as server:
            info = await server.stub.Describe(pb.DescribeRequest())
        assert info.protocol_version == PROTOCOL_VERSION == "gateway.plugin/v1"
        assert info.server_version
        assert [p.name for p in info.plugins] == ["a-plugin", "b-plugin"]
        second = info.plugins[1]
        assert (second.version, second.sdk_version, list(second.hooks)) == ("1.0.0", "gateway.python/v1", [pb.PHASE_BEFORE_UPSTREAM])
        assert json.loads(second.config_schema_json) == schema

    run(scenario())


def test_execute_returns_the_mutations_in_order() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue([Mutation.set("x-tier", "gold"), Mutation.append("x-via", "a", "b"), Mutation.remove("x-old")])

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            response = await server.stub.Execute(execute_request())
        assert response.WhichOneof("action") == "continue_action"
        mutations = response.continue_action.request_header_mutations
        assert [(m.operation, m.name, list(m.values)) for m in mutations] == [
            (pb.MUTATION_OPERATION_SET, "x-tier", [b"gold"]),
            (pb.MUTATION_OPERATION_APPEND, "x-via", [b"a", b"b"]),
            (pb.MUTATION_OPERATION_REMOVE, "x-old", []),
        ]

    run(scenario())


def test_an_empty_continue_is_a_present_action() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            response = await server.stub.Execute(execute_request())
        assert response.WhichOneof("action") == "continue_action"

    run(scenario())


def test_the_handler_sees_the_request_headers_and_a_read_only_config() -> None:
    seen: list[Request] = []

    @before_upstream
    async def handler(request: Request) -> Continue:
        seen.append(request)
        return Continue()

    async def scenario() -> None:
        wire = execute_request(
            allowed_headers=[pb.Header(name="x-user", values=[b"u1", b"u2"]), pb.Header(name="x-tenant", values=[b"t"])],
            plugin_config_json=b'{"limits": {"n": 3}, "tags": ["a"]}',
        )
        async with running({"demo": make_plugin(handler)}) as server:
            await server.stub.Execute(wire)
            await server.stub.Execute(wire)
        first, second = seen
        assert (first.method, first.path, first.route_id, first.request_id) == ("GET", "/api/x", "api", "req-1")
        assert first.headers["X-User"] == ("u1", "u2") and first.headers.first("x-tenant") == "t"
        assert first.config["limits"]["n"] == 3 and first.config["tags"] == ("a",)
        assert first.config is second.config  # parsed once per distinct config
        with pytest.raises(TypeError):
            first.config["limits"]["n"] = 4  # type: ignore[index]

    run(scenario())


def test_a_reject_is_returned_with_its_headers() -> None:
    @before_upstream
    async def handler(request: Request) -> Reject:
        return Reject(429, "slow down", [("retry-after", "7"), ("content-type", "text/plain; charset=utf-8")])

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            response = await server.stub.Execute(execute_request())
        reject = response.reject_action
        assert (reject.http_status, reject.body) == (429, b"slow down")
        assert [(h.name, list(h.values)) for h in reject.headers] == [
            ("retry-after", [b"7"]),
            ("content-type", [b"text/plain; charset=utf-8"]),
        ]

    run(scenario())


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"plugin": "missing"}, grpc.StatusCode.NOT_FOUND),
        ({"sdk_version": "gateway.lua/v1"}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"phase": pb.PHASE_UNSPECIFIED}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"plugin_config_json": b"{"}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"plugin_config_json": b"[1]"}, grpc.StatusCode.INVALID_ARGUMENT),
        ({"allowed_headers": [pb.Header(name="x-a", values=["é".encode()])]}, grpc.StatusCode.INVALID_ARGUMENT),
    ],
)
def test_a_request_the_server_cannot_serve_gets_a_status_the_gateway_does_not_count(fields: dict, status: grpc.StatusCode) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(execute_request(**fields)), status)

    run(scenario())


def test_a_handler_error_is_internal_and_its_message_stays_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        raise RuntimeError("detail-sentinel")

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            error = await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.INTERNAL)
            assert "detail-sentinel" not in (error.details() or "")

    with caplog.at_level(logging.ERROR):
        run(scenario())
    assert "handler_error plugin=demo error=RuntimeError" in caplog.text


@pytest.mark.parametrize("answer", [None, {"a": 1}, "continue"])
def test_a_handler_that_returns_something_else_is_internal(answer: object) -> None:
    async def handler(request: Request) -> object:
        return answer

    handler.__gateway_hook__ = "before_upstream"  # type: ignore[attr-defined]

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:  # type: ignore[arg-type]
            await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.INTERNAL)

    run(scenario())


def test_a_slow_handler_is_stopped_at_the_request_budget() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        await asyncio.sleep(5)
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            started = time.monotonic()
            await expect_status(server.stub.Execute(execute_request(remaining_timeout_ms=50)), grpc.StatusCode.DEADLINE_EXCEEDED)
            assert time.monotonic() - started < 1.0

    run(scenario())


def test_a_timeout_inside_the_handler_is_a_plugin_error_not_a_deadline() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        await asyncio.wait_for(asyncio.sleep(1), 0.01)
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            await expect_status(server.stub.Execute(execute_request(remaining_timeout_ms=900)), grpc.StatusCode.INTERNAL)

    run(scenario())


def test_a_client_cancel_reaches_the_handler() -> None:
    async def scenario() -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()

        @before_upstream
        async def handler(request: Request) -> Continue:
            started.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return Continue()

        async with running({"demo": make_plugin(handler)}) as server:
            call = server.stub.Execute(execute_request(remaining_timeout_ms=1000))
            await asyncio.wait_for(started.wait(), 5)
            call.cancel()
            await asyncio.wait_for(cancelled.wait(), 5)

    run(scenario())


def test_calls_beyond_max_in_flight_are_answered_resource_exhausted() -> None:
    async def scenario() -> None:
        started = asyncio.Event()

        @before_upstream
        async def handler(request: Request) -> Continue:
            started.set()
            await asyncio.sleep(0.3)
            return Continue()

        async with running({"demo": make_plugin(handler)}, max_in_flight=1) as server:
            first = asyncio.ensure_future(server.stub.Execute(execute_request()))
            await asyncio.wait_for(started.wait(), 5)
            await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.RESOURCE_EXHAUSTED)
            assert (await first).WhichOneof("action") == "continue_action"

    run(scenario())


def test_a_request_over_max_request_bytes_is_refused_by_the_transport() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}, max_request_bytes=1024) as server:
            await expect_status(server.stub.Execute(execute_request(plugin_config_json=b'{"a": "' + b"x" * 2048 + b'"}')), grpc.StatusCode.RESOURCE_EXHAUSTED)

    run(scenario())


def test_an_answer_over_max_response_bytes_is_a_plugin_error_not_overload() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue([Mutation.set("x-big", "a" * 300)])

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}, max_response_bytes=256) as server:
            await expect_status(server.stub.Execute(execute_request()), grpc.StatusCode.INTERNAL)

    run(scenario())


def test_a_describe_answer_the_gateway_would_refuse_stops_the_start(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    plugin = make_plugin(handler, schema={"type": "object", "description": "d" * 400})
    monkeypatch.setattr(server_module, "MAX_DESCRIBE_BYTES", 256)

    async def scenario() -> None:
        config = ServerConfig(str(tmp_path / "p.sock"), "/unused")
        with pytest.raises(ValueError, match="Describe answer"):
            await serve(config, {"demo": plugin}, asyncio.Event())

    run(scenario())


def test_the_socket_is_private_and_removed_on_stop() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    async def scenario() -> None:
        async with running({"demo": make_plugin(handler)}) as server:
            info = os.lstat(server.socket)
            assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660 and info.st_uid == os.geteuid()
            path = server.socket
        assert not os.path.exists(path)

    run(scenario())
```

- [ ] **Step 2: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_server.py
```

Expected: `ModuleNotFoundError: No module named 'gateway_plugin_server.server'`.

- [ ] **Step 3: Create `server.py`**

```python
"""The gRPC servicer and the server loop (C4 spec sections 8, 9.2 and 14)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from importlib import metadata
from types import MappingProxyType
from typing import Any

import grpc

from gateway_plugin_sdk import SDK_VERSION, Continue, Headers, Mutation, Reject, Request

from . import uds
from .config import ServerConfig
from .limits import MAX_DESCRIBE_BYTES, call_budget, new_server
from .loader import LoadedPlugin
from .proto.gateway.plugin.v1 import plugin_pb2 as pb
from .proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc

log = logging.getLogger("gateway_plugin_server.server")

PROTOCOL_VERSION = "gateway.plugin/v1"
DRAIN_SECONDS = 2.0
_OPERATIONS = {
    "set": pb.MUTATION_OPERATION_SET,
    "append": pb.MUTATION_OPERATION_APPEND,
    "remove": pb.MUTATION_OPERATION_REMOVE,
}
_CONFIG_CACHE_LIMIT = 128


def server_version() -> str:
    try:
        return metadata.version("gateway-plugin-server")
    except metadata.PackageNotFoundError:
        return "unknown"


def freeze(value: Any) -> Any:
    """A JSON value made read-only: objects become mappings, arrays become tuples."""
    if isinstance(value, dict):
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(freeze(item) for item in value)
    return value


def describe_response(plugins: dict[str, LoadedPlugin]) -> pb.DescribeResponse:
    """What `Describe` answers: the protocol, the server version and every loaded plugin."""
    return pb.DescribeResponse(
        protocol_version=PROTOCOL_VERSION,
        server_version=server_version(),
        plugins=[
            pb.PluginInfo(
                name=name,
                version=plugin.manifest.version,
                sdk_version=SDK_VERSION,
                config_schema_json=json.dumps(plugin.manifest.config_schema, separators=(",", ":"), sort_keys=True).encode(),
                hooks=[pb.PHASE_BEFORE_UPSTREAM],
            )
            for name, plugin in sorted(plugins.items())
        ],
    )


def check_describe_fits(plugins: dict[str, LoadedPlugin]) -> None:
    """The gateway refuses a `Describe` answer over 1 MiB, which would make every handshake
    fail; better to stop at start-up than to be unreachable."""
    size = describe_response(plugins).ByteSize()
    if size > MAX_DESCRIBE_BYTES:
        raise ValueError(f"the Describe answer is {size} bytes, over the {MAX_DESCRIBE_BYTES} the gateway accepts; shrink config_schema")


def encode_answer(answer: object) -> pb.ExecuteResponse:
    """The SDK answer as the wire message; anything else is a plugin bug."""
    if isinstance(answer, Continue):
        return pb.ExecuteResponse(
            continue_action=pb.ContinueAction(
                request_header_mutations=[_mutation(m) for m in answer.mutations],
            )
        )
    if isinstance(answer, Reject):
        return pb.ExecuteResponse(
            reject_action=pb.RejectAction(
                http_status=answer.status,
                body=answer.body,
                headers=[pb.Header(name=name, values=[value.encode()]) for name, value in answer.headers],
            )
        )
    raise TypeError(f"a handler returns Continue or Reject, not {type(answer).__name__}")


def _mutation(mutation: Mutation) -> pb.HeaderMutation:
    return pb.HeaderMutation(
        operation=_OPERATIONS[mutation.op],
        name=mutation.name,
        values=[value.encode() for value in mutation.values],
    )


class PluginServicer(rpc.PluginServiceServicer):
    def __init__(self, plugins: dict[str, LoadedPlugin], config: ServerConfig) -> None:
        self._plugins = plugins
        self._config = config
        self._configs: dict[tuple[str, bytes], Any] = {}

    async def Describe(self, request: pb.DescribeRequest, context: grpc.aio.ServicerContext) -> pb.DescribeResponse:
        return describe_response(self._plugins)

    async def Execute(self, request: pb.ExecuteRequest, context: grpc.aio.ServicerContext) -> pb.ExecuteResponse:
        if request.sdk_version != SDK_VERSION or request.phase != pb.PHASE_BEFORE_UPSTREAM:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "unsupported sdk_version or phase")
        plugin = self._plugins.get(request.plugin_id)
        if plugin is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, "unknown plugin")
        try:
            sdk_request = self._request(request)
        except ValueError:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "malformed request")

        timeout = asyncio.timeout(call_budget(request.remaining_timeout_ms, context.time_remaining()))
        failure: tuple[grpc.StatusCode, str] | None = None
        answer: object = None
        try:
            async with timeout:
                answer = await plugin.handler(sdk_request)
        except asyncio.CancelledError:
            log.debug("call_cancelled plugin=%s", request.plugin_id)
            raise
        except Exception as error:
            if isinstance(error, TimeoutError) and timeout.expired():
                log.warning("handler_deadline plugin=%s", request.plugin_id)
                failure = (grpc.StatusCode.DEADLINE_EXCEEDED, "deadline exceeded")
            else:
                log.error("handler_error plugin=%s error=%s", request.plugin_id, type(error).__name__, exc_info=error)
                failure = (grpc.StatusCode.INTERNAL, "plugin failed")
        if failure is not None:
            await context.abort(*failure)

        try:
            response = encode_answer(answer)
        except (TypeError, ValueError) as error:
            log.error("bad_answer plugin=%s error=%s", request.plugin_id, type(error).__name__)
            await context.abort(grpc.StatusCode.INTERNAL, "plugin failed")
        if response.ByteSize() > self._config.max_response_bytes:
            log.error("answer_too_large plugin=%s", request.plugin_id)
            await context.abort(grpc.StatusCode.INTERNAL, "answer too large")
        return response

    def _request(self, wire: pb.ExecuteRequest) -> Request:
        headers = Headers((h.name, [v.decode("ascii") for v in h.values]) for h in wire.allowed_headers)
        return Request(
            method=wire.method,
            path=wire.path,
            route_id=wire.route_id,
            request_id=wire.request_id,
            headers=headers,
            config=self._parse_config(wire.plugin_id, wire.plugin_config_json),
        )

    def _parse_config(self, plugin: str, raw: bytes) -> Any:
        key = (plugin, raw)
        cached = self._configs.get(key)
        if cached is not None:
            return cached
        value = json.loads(raw) if raw else {}
        if not isinstance(value, dict):
            raise ValueError("the plugin config is not an object")
        frozen = freeze(value)
        if len(self._configs) >= _CONFIG_CACHE_LIMIT:
            self._configs.clear()
        self._configs[key] = frozen
        return frozen


async def serve(
    config: ServerConfig,
    plugins: dict[str, LoadedPlugin],
    stop: asyncio.Event,
    on_ready: Callable[[], None] = lambda: None,
) -> None:
    """Runs the server until `stop` is set, then drains for at most `DRAIN_SECONDS`."""
    check_describe_fits(plugins)
    uds.prepare_socket_path(config.socket_path)
    server = new_server(config)
    rpc.add_PluginServiceServicer_to_server(PluginServicer(plugins, config), server)
    uds.bind(server, config.socket_path)
    await server.start()
    log.info("listening plugins=%d", len(plugins))
    on_ready()
    try:
        await stop.wait()
    finally:
        await server.stop(DRAIN_SECONDS)
        uds.remove_socket(config.socket_path)
        log.info("stopped")
```

- [ ] **Step 4: Run the server and socket tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_server.py tests/test_uds.py
```

Expected: `30 passed` (23 plus 7). The 23 include one test that sends a request over `max_request_bytes` and one that sends an answer over `max_response_bytes`; both go through real gRPC on a temporary socket.

- [ ] **Step 5: Commit**

```bash
git add python/plugin-server/src/gateway_plugin_server/server.py python/plugin-server/tests/helpers.py python/plugin-server/tests/test_server.py
git commit -m "feat(plugin-server): add the gRPC servicer and the server loop"
```

---
### Task 7: The watchdog and the process entry point

**Files:**
- Create: `python/plugin-server/src/gateway_plugin_server/watchdog.py`, `python/plugin-server/src/gateway_plugin_server/main.py`
- Create: `python/plugin-server/tests/test_watchdog.py`, `python/plugin-server/tests/test_main.py`

**Interfaces:**
- Consumes: `load_config`, `ConfigError` (Task 2); `load_plugins`, `PluginLoadError` (Task 4); `uds.SocketError` (Task 5); `serve`, `check_describe_fits` (Task 6); `helpers.socket_dir`, `helpers.run` (Task 6).
- Produces:
  - `gateway_plugin_server.watchdog`: `notify(message: str, environ=os.environ) -> bool` (the `sd_notify` datagram; False without a usable `NOTIFY_SOCKET`); `Timings(interval, stall_after, tick)` with `Timings.from_environ(environ) -> Timings | None` (from `WATCHDOG_USEC`; `WatchdogSec=10` gives interval 3 s, stall 5 s); `LoopWatchdog(ping, timings, clock=time.monotonic)` with `async run()`, `stalled: bool`, `pings: int`.
  - `gateway_plugin_server.main`: `amain(config_path, check_only, plugin_dir=None) -> int`; `run(argv=None) -> None` (the console script `gateway-plugin-server` and `python -m gateway_plugin_server.main`); exit codes `0`, `1` (a socket that cannot be made safely) and `78` (bad configuration or plugin, `EX_CONFIG`); options `--config PATH` (default `/etc/gateway-plugin/server.json`), `--check`, `--plugin-dir DIR`.

Behaviour (spec 5.3 and 14): `--check` loads the configuration and every plugin, checks that `Describe` would fit, prints `ok: N plugin(s): names` and exits without binding (the unit runs it as `ExecStartPre`, and `install.sh` runs it with `--plugin-dir` on a release before that release becomes `current`). A normal start binds, then sends `READY=1`, then starts the loop watchdog; `SIGTERM` or `SIGINT` sends `STOPPING=1`, drains in-flight calls for at most 2 s, removes the socket and exits 0. The watchdog pings `WATCHDOG=1` from the event loop, so a handler that blocks the loop stops the pings by itself; it also notices a stall that ended before systemd reacted (the loop was away for more than half the watchdog time) and then stops pinging for good, so a server that has shown it can stall is restarted rather than trusted. Without `NOTIFY_SOCKET` (a development run) every `notify` is a no-op.

- [ ] **Step 1: Write the tests first**

`python/plugin-server/tests/test_watchdog.py`:

```python
"""systemd notification and the loop watchdog (C4 spec section 5.3)."""

from __future__ import annotations

import asyncio
import os
import socket
import time

from gateway_plugin_server.watchdog import LoopWatchdog, Timings, notify

from helpers import run, socket_dir


def test_notify_sends_the_datagram_to_the_notify_socket() -> None:
    directory = socket_dir()
    path = os.path.join(directory, "notify")
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        receiver.bind(path)
        receiver.settimeout(2)
        assert notify("READY=1", {"NOTIFY_SOCKET": path})
        assert receiver.recv(64) == b"READY=1"
    finally:
        receiver.close()
        os.unlink(path)
        os.rmdir(directory)


def test_notify_without_a_usable_socket_does_nothing() -> None:
    assert notify("READY=1", {}) is False
    assert notify("READY=1", {"NOTIFY_SOCKET": "relative"}) is False
    assert notify("READY=1", {"NOTIFY_SOCKET": "/nonexistent/notify"}) is False


def test_timings_follow_the_watchdog_time_systemd_gave() -> None:
    assert Timings.from_environ({"WATCHDOG_USEC": "10000000"}) == Timings(interval=3.0, stall_after=5.0, tick=0.25)
    assert Timings.from_environ({}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "0"}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "x"}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "10000000", "WATCHDOG_PID": "1"}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "10000000", "WATCHDOG_PID": str(os.getpid())}) is not None


def test_a_healthy_loop_keeps_pinging() -> None:
    async def scenario() -> None:
        pings: list[float] = []
        watchdog = LoopWatchdog(lambda: pings.append(time.monotonic()), Timings(interval=0.05, stall_after=0.3, tick=0.01))
        task = asyncio.create_task(watchdog.run())
        await asyncio.sleep(0.4)
        task.cancel()
        assert len(pings) >= 4 and not watchdog.stalled

    run(scenario())


def test_a_blocked_loop_stops_the_pings_for_good() -> None:
    async def scenario() -> None:
        watchdog = LoopWatchdog(lambda: None, Timings(interval=0.05, stall_after=0.15, tick=0.01))
        task = asyncio.create_task(watchdog.run())
        await asyncio.sleep(0.2)
        before = watchdog.pings
        assert before >= 2 and not watchdog.stalled
        time.sleep(0.4)  # a handler that blocks the event loop
        await asyncio.sleep(0.3)
        assert watchdog.stalled
        assert watchdog.pings == before  # none during the stall, none after it
        task.cancel()

    run(scenario())
```

`python/plugin-server/tests/test_main.py` (it starts the real process with `python -m gateway_plugin_server.main`, a datagram socket standing in for systemd's `NOTIFY_SOCKET`, and a plugin that can block the loop on request):

```python
"""The process: start-up, readiness, watchdog pings, signals and exit codes (C4 spec sections 5.3 and 14)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import grpc
import pytest

from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc

from helpers import socket_dir

SRC = str(Path(__file__).resolve().parents[1] / "src")
MANIFEST = {
    "id": "demo",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object"},
}
PLUGIN = """
import time
from gateway_plugin_sdk import Continue, Mutation, before_upstream

@before_upstream
async def handle(request):
    if request.config.get("block"):
        time.sleep(request.config["block"])
    return Continue([Mutation.set("x-demo", "1")])
"""


@pytest.fixture
def layout():
    base = socket_dir()
    plugin_dir = Path(base) / "plugins" / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "manifest.json").write_text(json.dumps(MANIFEST))
    (plugin_dir / "plugin.py").write_text(PLUGIN)
    config = Path(base) / "server.json"
    config.write_text(json.dumps({"socket_path": f"{base}/p.sock", "plugin_dir": f"{base}/plugins"}))
    yield base, config
    shutil.rmtree(base, ignore_errors=True)


def start(config: Path, *args: str, **env: str) -> subprocess.Popen:
    inherited = {k: v for k, v in os.environ.items() if k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")}
    environment = {**inherited, "PYTHONPATH": SRC, **env}
    return subprocess.Popen(
        [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(config), *args],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def listen_for_notifications(base: str) -> tuple[socket.socket, str]:
    path = f"{base}/notify.sock"
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind(path)
    receiver.settimeout(5)
    return receiver, path


def wait_for(receiver: socket.socket, text: str) -> list[str]:
    seen: list[str] = []
    end = time.monotonic() + 10
    while time.monotonic() < end:
        seen.append(receiver.recv(64).decode())
        if text in seen:
            return seen
    raise AssertionError(f"{text!r} not received, got {seen}")


def test_check_loads_the_configuration_and_the_plugins_and_exits(layout) -> None:
    _, config = layout
    with start(config, "--check") as process:
        out, _ = process.communicate(timeout=20)
        assert process.returncode == 0 and out.strip() == "ok: 1 plugin(s): demo"


def test_check_can_look_at_another_plugin_dir(layout) -> None:
    base, config = layout
    other = Path(base) / "other"
    other.mkdir()
    with start(config, "--check", "--plugin-dir", str(other)) as process:
        out, _ = process.communicate(timeout=20)
        assert process.returncode == 0 and out.strip() == "ok: 0 plugin(s): -"


def test_a_bad_configuration_or_plugin_exits_78_without_binding(layout) -> None:
    base, config = layout
    config.write_text("{")
    process = start(config)
    _, err = process.communicate(timeout=20)
    assert process.returncode == 78 and "configuration_error" in err
    config.write_text(json.dumps({"socket_path": f"{base}/p.sock", "plugin_dir": f"{base}/plugins"}))
    (Path(base) / "plugins" / "demo" / "plugin.py").write_text("x = 1\n")
    process = start(config)
    _, err = process.communicate(timeout=20)
    assert process.returncode == 78 and "exactly one @before_upstream handler" in err
    assert not os.path.exists(f"{base}/p.sock")


def test_a_live_socket_stops_the_start_with_exit_1(layout) -> None:
    base, config = layout
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.bind(f"{base}/p.sock")
    holder.listen()
    try:
        process = start(config)
        _, err = process.communicate(timeout=20)
        assert process.returncode == 1 and "another process is listening" in err
    finally:
        holder.close()


def test_the_server_reports_ready_serves_and_stops_on_sigterm(layout) -> None:
    base, config = layout
    receiver, notify_path = listen_for_notifications(base)
    with receiver, start(config, NOTIFY_SOCKET=notify_path) as process:
        try:
            wait_for(receiver, "READY=1")
            with grpc.insecure_channel(f"unix:{base}/p.sock") as channel:
                info = rpc.PluginServiceStub(channel).Describe(pb.DescribeRequest(), timeout=5)
            assert [p.name for p in info.plugins] == ["demo"]
            process.send_signal(signal.SIGTERM)
            wait_for(receiver, "STOPPING=1")
            assert process.wait(timeout=10) == 0
            assert not os.path.exists(f"{base}/p.sock")
        finally:
            process.kill()


def test_the_watchdog_pings_until_a_handler_blocks_the_loop(layout) -> None:
    base, config = layout
    receiver, notify_path = listen_for_notifications(base)
    # WATCHDOG_USEC 600000: ping every 0.18 s, stalled after 0.3 s.
    with receiver, start(config, NOTIFY_SOCKET=notify_path, WATCHDOG_USEC="600000") as process:
        try:
            wait_for(receiver, "WATCHDOG=1")
            with grpc.insecure_channel(f"unix:{base}/p.sock") as channel:
                call = rpc.PluginServiceStub(channel).Execute.future(
                    pb.ExecuteRequest(
                        sdk_version="gateway.python/v1",
                        plugin_id="demo",
                        phase=pb.PHASE_BEFORE_UPSTREAM,
                        plugin_config_json=b'{"block": 1.2}',
                        remaining_timeout_ms=1000,
                    ),
                    timeout=5,
                )
                time.sleep(0.3)  # the handler is now blocking the loop
                receiver.settimeout(0.3)
                while True:  # drain what was sent before the block
                    try:
                        receiver.recv(64)
                    except socket.timeout:
                        break
                time.sleep(1.5)  # the block ended at 1.2 s: the loop saw the stall and stays silent
                receiver.settimeout(0.5)
                with pytest.raises(socket.timeout):
                    receiver.recv(64)
                call.cancel()
        finally:
            process.kill()
```

- [ ] **Step 2: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_watchdog.py tests/test_main.py
```

Expected: `ModuleNotFoundError: No module named 'gateway_plugin_server.watchdog'`.

- [ ] **Step 3: Create `watchdog.py` and `main.py`**

`python/plugin-server/src/gateway_plugin_server/watchdog.py`:

```python
"""systemd readiness and the event-loop watchdog (C4 spec sections 5.3 and 14).

`notify` speaks the `sd_notify` datagram protocol with the standard library only.
`LoopWatchdog` pings systemd from the event loop, so a handler that blocks the
loop stops the pings by itself and systemd restarts the server after
`WatchdogSec`. It also notices a stall that ended before systemd reacted
(the loop was away for more than half the watchdog time) and stops pinging for
good, so a server that has shown it can stall is restarted rather than trusted.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

log = logging.getLogger("gateway_plugin_server.watchdog")


def notify(message: str, environ: Mapping[str, str] = os.environ) -> bool:
    """Sends `message` (for example `READY=1`) to `$NOTIFY_SOCKET`; False when there is no
    socket (the server was not started by systemd) or the send failed."""
    address = environ.get("NOTIFY_SOCKET", "")
    if address.startswith("@"):
        address = "\0" + address[1:]
    elif not address.startswith("/"):
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | getattr(socket, "SOCK_CLOEXEC", 0)) as sock:
        try:
            sock.connect(address)
            sock.sendall(message.encode())
        except OSError:
            return False
    return True


@dataclass(frozen=True, slots=True)
class Timings:
    interval: float  # seconds between pings
    stall_after: float  # a loop that was away this long is stalled
    tick: float  # how often the loop checks itself

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] = os.environ) -> Timings | None:
        """Timings for `WATCHDOG_USEC` (None when systemd asked for no watchdog, or asked
        another process). With `WatchdogSec=10`: ping every 3 s, stalled after 5 s."""
        raw = environ.get("WATCHDOG_USEC", "")
        pid = environ.get("WATCHDOG_PID")
        if not raw.isdigit() or int(raw) <= 0 or (pid is not None and pid != str(os.getpid())):
            return None
        seconds = int(raw) / 1_000_000
        return cls(interval=seconds * 0.3, stall_after=seconds * 0.5, tick=min(0.25, seconds * 0.3 / 4))


class LoopWatchdog:
    def __init__(
        self,
        ping: Callable[[], object],
        timings: Timings,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ping = ping
        self._timings = timings
        self._clock = clock
        self.stalled = False
        self.pings = 0

    async def run(self) -> None:
        """Pings until the loop is seen to stall; then only watches (and logs once)."""
        last_tick = last_ping = self._clock()
        self._send()
        while True:
            await asyncio.sleep(self._timings.tick)
            now = self._clock()
            gap, last_tick = now - last_tick, now
            if not self.stalled and gap > self._timings.stall_after:
                self.stalled = True
                log.error("loop_stalled seconds=%.1f: pings stop, systemd will restart the server", gap)
            if not self.stalled and now - last_ping >= self._timings.interval:
                last_ping = now
                self._send()

    def _send(self) -> None:
        self.pings += 1
        self._ping()
```

`python/plugin-server/src/gateway_plugin_server/main.py`:

```python
"""Entry point: `python -m gateway_plugin_server.main --config /etc/gateway-plugin/server.json`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Sequence
from dataclasses import replace

from . import uds
from .config import ConfigError, load_config
from .loader import PluginLoadError, load_plugins
from .server import check_describe_fits, serve
from .watchdog import LoopWatchdog, Timings, notify

log = logging.getLogger("gateway_plugin_server")

DEFAULT_CONFIG = "/etc/gateway-plugin/server.json"
EXIT_FAILURE = 1
EXIT_CONFIG = 78  # EX_CONFIG: waiting will not fix it, so the unit does not restart on it


async def amain(config_path: str, check_only: bool, plugin_dir: str | None = None) -> int:
    try:
        config = load_config(config_path)
        if plugin_dir is not None:
            config = replace(config, plugin_dir=plugin_dir)
        plugins = load_plugins(config.plugin_dir)
        check_describe_fits(plugins)
    except (ConfigError, PluginLoadError, ValueError) as error:
        log.error("configuration_error %s", error)
        if isinstance(error, PluginLoadError) and error.__cause__ is not None:
            log.debug("cause", exc_info=error.__cause__)
        return EXIT_CONFIG
    if check_only:
        print(f"ok: {len(plugins)} plugin(s): {', '.join(sorted(plugins)) or '-'}")
        return 0

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def request_stop() -> None:
        notify("STOPPING=1")
        stop.set()

    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, request_stop)

    watchdog_task: asyncio.Task[None] | None = None

    def ready() -> None:
        nonlocal watchdog_task
        notify("READY=1")
        timings = Timings.from_environ()
        if timings is not None:
            watchdog = LoopWatchdog(lambda: notify("WATCHDOG=1"), timings)
            watchdog_task = asyncio.create_task(watchdog.run())

    try:
        await serve(config, plugins, stop, ready)
    except uds.SocketError as error:
        log.error("socket_error %s", error)
        return EXIT_FAILURE
    finally:
        if watchdog_task is not None:
            watchdog_task.cancel()
    return 0


def run(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="gateway-plugin-server", description="ZAAF Gracia Python plugin server")
    parser.add_argument("--config", default=DEFAULT_CONFIG, help=f"server configuration file (default {DEFAULT_CONFIG})")
    parser.add_argument("--check", action="store_true", help="load the configuration and the plugins, print the result and exit")
    parser.add_argument("--plugin-dir", help="use this plugin_dir instead of the configured one (install.sh checks a release before it becomes current)")
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    sys.exit(asyncio.run(amain(args.config, args.check, args.plugin_dir)))


if __name__ == "__main__":
    run()
```

- [ ] **Step 4: Run the tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_watchdog.py tests/test_main.py
```

Expected: `11 passed` (5 plus 6). The watchdog test that blocks the loop and the process test with `WATCHDOG_USEC=600000` take about 2 s each.

- [ ] **Step 5: Run the whole suite**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q
```

Expected: `113 passed` (C4a's 6, then the SDK 13, configuration 19, manifest 17, loader 17, server 23, socket 7, watchdog 5 and process 6). Any failure here is a regression in an earlier task.

- [ ] **Step 6: Commit**

```bash
git add python/plugin-server/src/gateway_plugin_server/watchdog.py python/plugin-server/src/gateway_plugin_server/main.py python/plugin-server/tests/test_watchdog.py python/plugin-server/tests/test_main.py
git commit -m "feat(plugin-server): add the watchdog, readiness and the process entry point"
```

---

### Task 8: Reference plugins

**Files:**
- Create: `plugins/python/add-header/{manifest.json,plugin.py}`, `plugins/python/tier/{manifest.json,plugin.py}`
- Create: `python/plugin-server/tests/test_reference_plugins.py`
- Modify: `examples/standalone/README.md`

**Interfaces:**
- Consumes: the loader (Task 4), `helpers.running`, `helpers.execute_request` (Task 6), the SDK (Task 1).
- Produces: two plugins that the C4a example `examples/standalone/gateway-python.json` already binds by name: `add-header` (config `{"value": string 1..128}`, sets `x-gateway`; bound with `owned_headers: ["x-gateway"]`) and `tier` (config `{"default_tier": string 1..32, "tiers": object}`, reads `x-api-key-id`, sets `x-tier`; bound with `input_headers: ["x-api-key-id"]`, `owned_headers: ["x-tier"]`).

`add-header` mirrors `plugins/lua/add-header`. `tier` is the optional enrichment of the example and shows why the gateway strips an owned header whenever the plugin did not answer: the file's docstring says the backend must treat `x-tier` as gateway-set and never use it to authorize.

- [ ] **Step 1: Write the tests first**

`python/plugin-server/tests/test_reference_plugins.py` (the shipped plugins are copied to a temporary directory with normal modes, because a checkout made under `umask 002` would be group-writable and the loader refuses that):

```python
"""The plugins shipped under plugins/python, through the loader and a real server."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from gateway_plugin_server.loader import load_plugins
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb

from helpers import execute_request, run, running

SHIPPED = Path(__file__).resolve().parents[3] / "plugins" / "python"


@pytest.fixture
def plugins(tmp_path: Path):
    """A copy with normal modes: a checkout made under umask 002 would be group-writable,
    which the loader (rightly) refuses."""
    target = tmp_path / "plugins"
    shutil.copytree(SHIPPED, target)
    for path in [target, *target.rglob("*")]:
        os.chmod(path, 0o755 if path.is_dir() else 0o644)
    return load_plugins(str(target))


def mutations(response: pb.ExecuteResponse) -> list[tuple[str, list[str]]]:
    return [(m.name, [v.decode() for v in m.values]) for m in response.continue_action.request_header_mutations]


def test_both_reference_plugins_load_and_are_described(plugins) -> None:
    assert sorted(plugins) == ["add-header", "tier"]

    async def scenario() -> None:
        async with running(plugins) as server:
            info = await server.stub.Describe(pb.DescribeRequest())
        assert [p.name for p in info.plugins] == ["add-header", "tier"]
        assert json.loads(info.plugins[0].config_schema_json)["required"] == ["value"]

    run(scenario())


def test_add_header_sets_x_gateway_from_its_config(plugins) -> None:
    async def scenario() -> None:
        async with running(plugins) as server:
            response = await server.stub.Execute(execute_request("add-header", plugin_config_json=b'{"value": "gateway-mvp"}'))
        assert mutations(response) == [("x-gateway", ["gateway-mvp"])]

    run(scenario())


def test_tier_maps_a_key_id_and_falls_back_to_the_default(plugins) -> None:
    config = b'{"default_tier": "free", "tiers": {"k-gold": "gold"}}'

    async def tier_for(*headers: pb.Header) -> list[tuple[str, list[str]]]:
        async with running(plugins) as server:
            return mutations(await server.stub.Execute(execute_request("tier", plugin_config_json=config, allowed_headers=list(headers))))

    assert run(tier_for(pb.Header(name="x-api-key-id", values=[b"k-gold"]))) == [("x-tier", ["gold"])]
    assert run(tier_for(pb.Header(name="x-api-key-id", values=[b"unknown"]))) == [("x-tier", ["free"])]
    assert run(tier_for()) == [("x-tier", ["free"])]
```

- [ ] **Step 2: Run them and see them fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_reference_plugins.py
```

Expected: errors from `shutil.copytree` (`FileNotFoundError: ... plugins/python`).

- [ ] **Step 3: Create the plugins**

`plugins/python/add-header/manifest.json`:

```json
{
  "id": "add-header",
  "version": "0.1.0",
  "sdk_version": "gateway.python/v1",
  "entrypoint": "plugin.py",
  "hooks": ["before_upstream"],
  "capabilities": ["request.headers.write"],
  "config_schema": {
    "type": "object",
    "properties": {
      "value": { "type": "string", "minLength": 1, "maxLength": 128 }
    },
    "required": ["value"],
    "additionalProperties": false
  }
}
```

`plugins/python/add-header/plugin.py`:

```python
"""Sets the `x-gateway` request header to the configured value.

SDK gateway.python/v1: `request` holds method, path (no query), route_id,
request_id, the headers the binding lists in `input_headers`, and `config`, the
binding's `config` object. Bind it with `"owned_headers": ["x-gateway"]`.
"""

from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue:
    return Continue([Mutation.set("x-gateway", request.config["value"])])
```

`plugins/python/tier/manifest.json`:

```json
{
  "id": "tier",
  "version": "0.1.0",
  "sdk_version": "gateway.python/v1",
  "entrypoint": "plugin.py",
  "hooks": ["before_upstream"],
  "capabilities": ["request.headers.write"],
  "config_schema": {
    "type": "object",
    "properties": {
      "default_tier": { "type": "string", "minLength": 1, "maxLength": 32 },
      "tiers": { "type": "object" }
    },
    "required": ["default_tier"],
    "additionalProperties": false
  }
}
```

`plugins/python/tier/plugin.py`:

```python
"""Sets `x-tier` from the caller's key id, an optional enrichment.

Bind it with `"input_headers": ["x-api-key-id"]` and `"owned_headers": ["x-tier"]`.
`config.tiers` maps a key id to a tier name; any other key id, and a request
without the header, gets `config.default_tier`. Because the gateway removes `x-tier`
from a request whenever this plugin did not answer, a client cannot choose its own
tier by making the plugin fail; the backend must still treat `x-tier` as set by
the gateway and never use it to authorize.
"""

from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue:
    key_id = request.headers.first("x-api-key-id")
    tiers = request.config.get("tiers", {})
    tier = tiers.get(key_id, request.config["default_tier"]) if key_id else request.config["default_tier"]
    return Continue([Mutation.set("x-tier", str(tier))])
```

- [ ] **Step 4: Run the tests**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_reference_plugins.py
```

Expected: `3 passed`; the whole suite is now `116 passed`.

- [ ] **Step 5: Say where the example's plugins come from**

In `examples/standalone/README.md`, insert this paragraph immediately before the line that starts with `Reload (V6b):` (the README is in Indonesian; the new paragraph is too):

```text
Plugin `add-header` dan `tier` yang dipakai `gateway-python.json` ada di `plugins/python/` dan dijalankan oleh plugin server (`python/plugin-server`, C4c): `install.sh --with-python-plugins` memasangnya, mengisi `/etc/gateway-plugin/server.json` dengan `plugin_dir` ke `/opt/zaaf-gracia/current/plugins/python` dan menyalakan `gateway-plugin.service`. Socket `/run/gateway-plugin/enrich.sock` harus sama dengan `socket_path` pada `server.json`. Langkah lengkap ada di `docs/runbooks/python-plugins.md`.
```

- [ ] **Step 6: Check the example still parses**

```bash
cargo run -q -p gatewayd -- check --config examples/standalone/gateway-python.json
```

Expected: exit 0 (the example is only read, not served; no socket is opened). If the Rust toolchain is not available on this machine, skip this step and let the Rust workflow check it, it already does.

- [ ] **Step 7: Commit**

```bash
git add plugins/python python/plugin-server/tests/test_reference_plugins.py examples/standalone/README.md
git commit -m "feat(plugins): add the Python reference plugins add-header and tier"
```

---

### Task 9: The systemd unit, the gateway drop-in and their static test

**Files:**
- Create: `deploy/vm/gateway-plugin.service`, `deploy/vm/gatewayd.service.d/python-plugins.conf`
- Create: `python/plugin-server/tests/test_unit_files.py`

**Interfaces:**
- Consumes: the entry point and its `--check` option (Task 7).
- Produces: the unit `gateway-plugin.service` and the drop-in `python-plugins.conf` (installed by Task 10 to `/etc/systemd/system/gateway-plugin.service` and `/etc/systemd/system/gatewayd.service.d/python-plugins.conf`), and a test that fails when a directive of spec 5.1 to 5.4 changes.

Decisions in the unit that go beyond the spec's list (all marked in the file and in the final section): `ExecStartPre` runs `--check`, so a bad configuration or plugin fails the start before anything binds; `RestartPreventExitStatus=78` stops a restart loop on a configuration error (a crash, a kill and a watchdog restart still restart, up to the spec's 10 starts in 60 s); `ConfigurationDirectoryMode=0750` makes the configuration readable by the plugin user only; the interpreter is the release's own virtualenv through the `current` link and is run with `-I` (no environment variables, no current directory on the import path). `MemoryDenyWriteExecute=yes` is not in the file: spec section 21 asks to try it on the lab host first (Task 13 prints the evidence needed).

- [ ] **Step 1: Write the test first**

`python/plugin-server/tests/test_unit_files.py`:

```python
"""The systemd files match C4 spec sections 5.1 to 5.4 (static; the behaviour is checked on a Linux host)."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

VM = Path(__file__).resolve().parents[3] / "deploy" / "vm"


def parse(path: Path) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current = ""
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            current = line.strip("[]")
            sections[current] = defaultdict(list)
        else:
            key, _, value = line.partition("=")
            sections[current][key].append(value)
    return sections


def test_the_plugin_unit_has_the_hardening_of_the_spec() -> None:
    service = parse(VM / "gateway-plugin.service")["Service"]
    single = {
        "Type": "notify",
        "User": "gateway-plugin",
        "Group": "gateway-plugin",
        "NoNewPrivileges": "yes",
        "CapabilityBoundingSet": "",
        "AmbientCapabilities": "",
        "ProtectSystem": "strict",
        "ProtectHome": "yes",
        "PrivateTmp": "yes",
        "PrivateDevices": "yes",
        "ProtectKernelTunables": "yes",
        "ProtectKernelModules": "yes",
        "ProtectControlGroups": "yes",
        "ProtectProc": "invisible",
        "ProcSubset": "pid",
        "RestrictSUIDSGID": "yes",
        "LockPersonality": "yes",
        "RestrictNamespaces": "yes",
        "InaccessiblePaths": "/etc/gateway /var/lib/gateway /run/gateway",
        "RestrictAddressFamilies": "AF_UNIX",
        "IPAddressDeny": "any",
        "MemoryMax": "512M",
        "TasksMax": "64",
        "CPUQuota": "200%",
        "LimitNOFILE": "4096",
        "RuntimeDirectory": "gateway-plugin",
        "RuntimeDirectoryMode": "0750",
        "ConfigurationDirectory": "gateway-plugin",
        "ConfigurationDirectoryMode": "0750",
        "WatchdogSec": "10",
        "Restart": "on-failure",
        "RestartSec": "1",
    }
    for key, value in single.items():
        assert service[key] == [value], key
    assert service["SystemCallFilter"] == ["@system-service", "~@privileged @resources"]


def test_a_crash_loop_stops_after_ten_starts_in_a_minute() -> None:
    unit = parse(VM / "gateway-plugin.service")["Unit"]
    assert unit["StartLimitIntervalSec"] == ["60"] and unit["StartLimitBurst"] == ["10"]


def test_the_unit_runs_the_installed_server_and_checks_it_first() -> None:
    service = parse(VM / "gateway-plugin.service")["Service"]
    start = "/opt/zaaf-gracia/current/python/venv/bin/python -I -m gateway_plugin_server.main"
    assert service["ExecStart"] == [f"{start} --config /etc/gateway-plugin/server.json"]
    assert service["ExecStartPre"] == [f"{start} --check --config /etc/gateway-plugin/server.json"]
    assert service["RestartPreventExitStatus"] == ["78"]


def test_the_gateway_drop_in_orders_and_joins_the_group_without_requiring_the_plugin() -> None:
    sections = parse(VM / "gatewayd.service.d" / "python-plugins.conf")
    assert sections["Unit"]["After"] == ["gateway-plugin.service"]
    assert sections["Unit"]["Wants"] == ["gateway-plugin.service"]
    assert "Requires" not in sections["Unit"]
    assert sections["Service"]["SupplementaryGroups"] == ["gateway-plugin"]
```

- [ ] **Step 2: Run it and see it fail**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_unit_files.py
```

Expected: `FileNotFoundError: ... deploy/vm/gateway-plugin.service`.

- [ ] **Step 3: Create the unit**

`deploy/vm/gateway-plugin.service`:

```ini
# ZAAF Gracia Python plugin server: systemd unit for a VM install (deploy/vm/install.sh --with-python-plugins).
# Paths are fixed by the installer; change them only together with it. gatewayd never starts or stops this
# unit (C4 spec section 5.1); it only connects to the socket below.
[Unit]
Description=ZAAF Gracia Python plugin server
Documentation=https://github.com/rifqifitriady/ZAAFGracia/blob/main/docs/runbooks/python-plugins.md
After=network.target
# A crash loop must stay visible: after 10 starts in a minute the unit stays failed.
StartLimitIntervalSec=60
StartLimitBurst=10

[Service]
Type=notify
NotifyAccess=main
User=gateway-plugin
Group=gateway-plugin
ExecStartPre=/opt/zaaf-gracia/current/python/venv/bin/python -I -m gateway_plugin_server.main --check --config /etc/gateway-plugin/server.json
ExecStart=/opt/zaaf-gracia/current/python/venv/bin/python -I -m gateway_plugin_server.main --config /etc/gateway-plugin/server.json
KillSignal=SIGTERM
# SIGTERM drains in-flight calls for at most 2 s (DRAIN_SECONDS), then the server exits.
TimeoutStartSec=30
TimeoutStopSec=10
Restart=on-failure
RestartSec=1
# Exit 78 (bad configuration or plugin) will not fix itself on restart.
RestartPreventExitStatus=78
# The server pings sd_notify WATCHDOG=1 from its event loop every 3 s; a handler that blocks the loop
# stops the pings and systemd kills and restarts the server (spec 5.3, D6).
WatchdogSec=10
# /run/gateway-plugin holds the socket (0660, created under umask 0117). gatewayd.service joins the group
# gateway-plugin through a drop-in; the plugin user is not in group gateway.
RuntimeDirectory=gateway-plugin
RuntimeDirectoryMode=0750
ConfigurationDirectory=gateway-plugin
ConfigurationDirectoryMode=0750
LimitNOFILE=4096
MemoryMax=512M
TasksMax=64
CPUQuota=200%
NoNewPrivileges=yes
CapabilityBoundingSet=
AmbientCapabilities=
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
ProtectProc=invisible
ProcSubset=pid
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictNamespaces=yes
SystemCallFilter=@system-service
SystemCallFilter=~@privileged @resources
InaccessiblePaths=/etc/gateway /var/lib/gateway /run/gateway
# An enrichment plugin that needs the network gets the drop-in documented in docs/runbooks/python-plugins.md.
RestrictAddressFamilies=AF_UNIX
IPAddressDeny=any
# MemoryDenyWriteExecute=yes is attempted on the lab VM and added here only if the pinned grpcio works under it.

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 4: Create the drop-in for `gatewayd`**

`deploy/vm/gatewayd.service.d/python-plugins.conf`:

```ini
# Installed by install.sh --with-python-plugins as /etc/systemd/system/gatewayd.service.d/python-plugins.conf.
# gatewayd joins the group that owns the plugin socket directory and starts after the plugin server.
# Wants=, never Requires=: a plugin server failure must not stop gatewayd (C4 spec section 5.1).
[Unit]
After=gateway-plugin.service
Wants=gateway-plugin.service

[Service]
SupplementaryGroups=gateway-plugin
```

The group drop-in is for the standalone unit only. A managed node does not call plugin servers yet (C4d), so `gatewayd-managed.service` gets no drop-in in this plan.

- [ ] **Step 5: Run the test, then the whole suite**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q tests/test_unit_files.py && .venv/bin/python -m pytest -q
```

Expected: `4 passed`, then `120 passed` for the whole suite (Task 13 adds two Linux-only tests that are skipped elsewhere: `120 passed, 2 skipped`).

- [ ] **Step 6: Commit**

```bash
git add deploy/vm/gateway-plugin.service deploy/vm/gatewayd.service.d python/plugin-server/tests/test_unit_files.py
git commit -m "feat(deploy): add the hardened plugin server unit and the gatewayd drop-in"
```

---

### Task 10: Installer, uninstaller, packaging and the dry-run test

**Files:**
- Modify: `deploy/vm/install.sh`, `deploy/vm/uninstall.sh`, `deploy/package.sh`, `deploy/tests/install-managed-dryrun.sh`
- Create: `deploy/vm/plugin-server.json`

**Interfaces:**
- Consumes: the unit and drop-in (Task 9), `python-plugins` tree and locks (Tasks 1 and 8), `main --check --plugin-dir` (Task 7).
- Produces: `install.sh [--no-start] [--managed] [--with-python-plugins]`, with these effects only when the option is given or `/etc/systemd/system/gateway-plugin.service` already exists (an upgrade then refreshes the plugin server too): the system user and group `gateway-plugin` (no login, home `/nonexistent`); a virtualenv at `<release>/python/venv` built from the hash-checked `python/plugin-server/requirements.lock` and the server package (rebuilt only when the lock or the release changes, stamped in `.zaaf-stamp`); `/etc/gateway-plugin` (0750 `root:gateway-plugin`) with `server.json` (0640, seeded once from `deploy/vm/plugin-server.json`, never overwritten); a check of the new release's plugins as the plugin user before `current` moves (`--check --plugin-dir <release>/plugins/python`); the unit and the drop-in; `gateway-plugin.service` enabled and restarted before `gatewayd.service`. `uninstall.sh` removes the unit, the drop-in and `/opt/zaaf-gracia`; with `--purge` also `/etc/gateway-plugin` and the user and group. The tarball (`package.sh`) carries the unit, drop-in, seed configuration, server sources, the runtime lock and `plugins/python`.

Exit codes: `2` for a usage error, including `--managed` together with `--with-python-plugins` (decision O7); `3` when python3 is older than 3.12 or has no `venv` module, or the tarball has no plugin server files; `1` when the plugin check fails (`current` and the running services are not changed).

- [ ] **Step 1: Extend the dry-run test first**

The dry-run test needs neither root nor systemd (it runs the real `install.sh` with rewritten paths and stubs for `systemctl`, `runuser`, `useradd` and the rest). Apply this change to `deploy/tests/install-managed-dryrun.sh`; it adds a `python3` stub, a `sha256sum` stub for macOS, the plugin server files in the fake release, and the scenarios of this task:

```diff
--- a/deploy/tests/install-managed-dryrun.sh
+++ b/deploy/tests/install-managed-dryrun.sh
@@ -51,6 +51,23 @@
 fi
 exec /bin/mv "$@"
 STUB
+# python3 for --with-python-plugins: `-c` is the version probe (STUB_PY_OLD=1 makes it fail), `-m venv DIR` makes a
+# virtualenv whose python only logs its arguments; sha256sum is GNU coreutils, macOS has shasum.
+cat >"$sb/stubs/python3" <<'STUB'
+#!/bin/sh
+echo "python3 $*" >>"$CALLS"
+if [ "$1" = -c ]; then
+  [ "${STUB_PY_OLD:-0}" = 0 ]
+  exit $?
+fi
+if [ "$1" = -m ] && [ "$2" = venv ]; then
+  mkdir -p "$3/bin"
+  printf '#!/bin/sh\necho "venv-python $*" >>"$CALLS"\n' >"$3/bin/python"
+  chmod +x "$3/bin/python"
+fi
+exit 0
+STUB
+printf '#!/bin/sh\nshasum -a 256 "$@"\n' >"$sb/stubs/sha256sum"
 chmod +x "$sb/stubs/"*
 
 # A fake extracted release: the real install.sh and units, a stub binary that logs its arguments.
@@ -62,6 +79,11 @@
 printf '#!/bin/sh\necho "gatewayd $*" >>"$CALLS"\n' >"$release/bin/gatewayd"
 chmod +x "$release/bin/gatewayd"
 cp "$repo/deploy/vm/gatewayd.service" "$repo/deploy/vm/gatewayd-managed.service" "$release/deploy/vm/"
+cp "$repo/deploy/vm/gateway-plugin.service" "$repo/deploy/vm/plugin-server.json" "$release/deploy/vm/"
+mkdir -p "$release/deploy/vm/gatewayd.service.d" "$release/python/plugin-server" "$release/plugins/python/add-header"
+cp "$repo/deploy/vm/gatewayd.service.d/python-plugins.conf" "$release/deploy/vm/gatewayd.service.d/"
+printf 'grpcio==0\n' >"$release/python/plugin-server/requirements.lock"
+printf '[project]\n' >"$release/python/plugin-server/pyproject.toml"
 # shellcheck disable=SC2016  # \$EUID is install.sh's own text to match literally, not a variable here
 sed -e "s#/opt/zaaf-gracia#$sb/opt#g" -e "s#/etc/systemd/system#$sb/units#g" \
   -e "s#/etc/gateway#$sb/etc#g" -e "s#/var/lib/gateway#$sb/state#g" \
@@ -121,4 +143,48 @@
 echo "== managed upgrade with --no-start: unit refreshed, no restart"
 run managed-no-start --no-start
 ! grep -q 'restart' "$CALLS" || fail "--no-start: something was restarted"
+
+echo "== standalone without --with-python-plugins: no plugin user, venv, unit or drop-in"
+rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state"
+mkdir -p "$sb/units"
+run no-python
+[[ ! -e "$sb/units/gateway-plugin.service" && ! -e "$sb/etc-plugin" ]] || fail "plugin files appeared without the flag"
+! grep -q 'python3\|venv-python\|gateway-plugin' "$CALLS" || fail "the plugin server was touched without the flag"
+
+echo "== --with-python-plugins: venv, seeded server.json, check before the switch, units, plugin server restarted first"
+run python --with-python-plugins
+[[ -f "$sb/etc-plugin/server.json" ]] || fail "server.json was not seeded"
+[[ -f "$sb/units/gateway-plugin.service" ]] || fail "gateway-plugin.service was not installed"
+[[ -f "$sb/units/gatewayd.service.d/python-plugins.conf" ]] || fail "the gatewayd drop-in was not installed"
+called "python3 -m venv $sb/opt/releases/0.2.0/python/venv" || fail "no virtualenv was created"
+grep -q 'venv-python -m pip install .*--require-hashes --only-binary=:all: -r .*requirements.lock' "$CALLS" || fail "the lock was not installed hash-checked"
+grep -q 'venv-python -m pip install .*--no-deps --no-build-isolation' "$CALLS" || fail "the server package was not installed"
+grep -q "venv-python -I -m gateway_plugin_server.main --check --config $sb/etc-plugin/server.json --plugin-dir $sb/opt/releases/0.2.0/plugins/python" "$CALLS" || fail "the plugin check did not run against the new release"
+called "systemctl enable gateway-plugin.service" || fail "gateway-plugin.service not enabled"
+plugin_line="$(grep -nx 'systemctl restart gateway-plugin.service' "$CALLS" | cut -d: -f1)"
+gateway_line="$(grep -nx 'systemctl restart gatewayd.service' "$CALLS" | cut -d: -f1)"
+[[ -n "$plugin_line" && -n "$gateway_line" && "$plugin_line" -lt "$gateway_line" ]] || fail "the plugin server was not restarted before gatewayd"
+
+echo "== a second run of the same release keeps the venv and an edited server.json"
+printf '{"edited": true}\n' >"$sb/etc-plugin/server.json"
+run python-again --with-python-plugins
+! grep -q 'python3 -m venv' "$CALLS" || fail "the virtualenv was rebuilt for an unchanged release"
+grep -q edited "$sb/etc-plugin/server.json" || fail "server.json was overwritten"
+
+echo "== an existing gateway-plugin.service means the upgrade refreshes the plugin server without the flag"
+printf 'stale\n' >"$sb/units/gateway-plugin.service"
+run python-upgrade
+cmp -s "$release/deploy/vm/gateway-plugin.service" "$sb/units/gateway-plugin.service" || fail "the plugin unit was not refreshed"
+
+echo "== python3 older than 3.12 stops the install before anything moves"
+rm -rf "${sb:?}/etc" "${sb:?}/units" "${sb:?}/opt" "${sb:?}/state"
+mkdir -p "$sb/units"
+: >"$CALLS"
+if STUB_PY_OLD=1 PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --with-python-plugins >"$sb/out.log" 2>&1; then fail "installed with an old python3"; fi
+grep -q 'needs python3 >= 3.12' "$sb/out.log" || fail "no message about python3"
+[[ ! -e "$sb/opt/current" ]] || fail "current moved although python3 was too old"
+
+echo "== --managed with --with-python-plugins is refused"
+if PATH="$sb/stubs:$PATH" "$release/deploy/vm/install.sh" --managed --with-python-plugins >"$sb/out.log" 2>&1; then fail "managed plus python was accepted"; fi
+grep -q 'not supported on a managed node' "$sb/out.log" || fail "no message about managed"
 echo "install.sh dry-run: all checks passed"
```

- [ ] **Step 2: Run it and see it fail**

```bash
deploy/tests/install-managed-dryrun.sh
```

Expected: the first five scenarios pass; the new part fails at `cp: ...gateway-plugin.service: No such file` (the unit is from Task 9 and exists, but `deploy/vm/plugin-server.json` does not yet).

- [ ] **Step 3: Create the seed configuration**

`deploy/vm/plugin-server.json` (installed to `/etc/gateway-plugin/server.json` once; the socket path matches the one in `examples/standalone/gateway-python.json`):

```json
{
  "socket_path": "/run/gateway-plugin/enrich.sock",
  "plugin_dir": "/opt/zaaf-gracia/current/plugins/python",
  "max_in_flight": 64,
  "max_request_bytes": 32768,
  "max_response_bytes": 16384
}
```

- [ ] **Step 4: Replace `deploy/vm/install.sh`**

The whole file is below so that nothing depends on a patch; the standalone and managed paths are unchanged, the new parts are the Python plugin blocks.

```bash
#!/usr/bin/env bash
# Installs or upgrades ZAAF Gracia from an extracted release tarball.
# Usage: sudo ./deploy/vm/install.sh [--no-start] [--managed] [--with-python-plugins]
# Idempotent: re-running with the same release leaves files and `current` as
# they are, but without --no-start it restarts the service (a graceful drain,
# up to about 55 s). A new release is added next to the old ones and `current`
# is switched to it only after `gatewayd check` passes for the new binary.
#
# Managed node (docs/runbooks/managed.md): with --managed, or when
# /etc/systemd/system/gatewayd-managed.service already exists, the installer
# works on the managed unit and leaves the standalone one alone: it does not
# seed or check /etc/gateway/gateway.json, never enables or restarts
# gatewayd.service, refreshes gatewayd-managed.service from the release, and
# restarts it only when it is already enabled (the operator enables it after
# writing /etc/gateway/bootstrap.json). A standalone install is unchanged.
#
# Python plugin server (docs/runbooks/python-plugins.md): with --with-python-plugins, or when
# /etc/systemd/system/gateway-plugin.service already exists, the installer also creates the user and group
# gateway-plugin, builds a virtualenv for the release from the hash-checked python/plugin-server/requirements.lock
# (needs python3 >= 3.12 with venv, and network access unless PIP_NO_INDEX and PIP_FIND_LINKS point at a
# wheelhouse), seeds /etc/gateway-plugin/server.json, checks the plugins as gateway-plugin before `current` moves,
# installs gateway-plugin.service and the gatewayd.service drop-in, and restarts the plugin server before gatewayd.
# Off by default; not supported together with --managed until the managed profile (C4d).
set -euo pipefail

PREFIX=/opt/zaaf-gracia
CONF_DIR=/etc/gateway
CONF_FILE="$CONF_DIR/gateway.json"
STATE_DIR=/var/lib/gateway
UNIT=/etc/systemd/system/gatewayd.service
MANAGED_UNIT=/etc/systemd/system/gatewayd-managed.service
BOOTSTRAP_FILE="$CONF_DIR/bootstrap.json"
SERVICE_USER=gateway
PLUGIN_USER=gateway-plugin
PLUGIN_CONF_DIR=/etc/gateway-plugin
PLUGIN_CONF_FILE="$PLUGIN_CONF_DIR/server.json"
PLUGIN_UNIT=/etc/systemd/system/gateway-plugin.service
PLUGIN_DROPIN_DIR=/etc/systemd/system/gatewayd.service.d

start=1
managed=0
with_python=0
for arg in "$@"; do
  case "$arg" in
    --no-start) start=0 ;;
    --managed) managed=1 ;;
    --with-python-plugins) with_python=1 ;;
    -h | --help)
      echo "usage: $0 [--no-start] [--managed] [--with-python-plugins]"
      exit 0
      ;;
    *)
      echo "unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "install.sh must run as root" >&2
  exit 2
fi

# An existing managed unit means this host is a managed node: an upgrade must not bring the standalone unit back.
if [[ -e "$MANAGED_UNIT" ]]; then
  managed=1
fi
# An installed plugin server unit means this host runs plugins: an upgrade refreshes it too.
if [[ -e "$PLUGIN_UNIT" ]]; then
  with_python=1
fi
if [[ $managed -eq 1 && $with_python -eq 1 ]]; then
  echo "--with-python-plugins is not supported on a managed node until the managed profile (C4d)" >&2
  exit 2
fi

# The tarball root is two levels above this script (deploy/vm/install.sh).
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
binary="$root/bin/gatewayd"
if [[ ! -x "$binary" ]]; then
  echo "no executable bin/gatewayd under $root" >&2
  exit 3
fi
version="$(tr -d '[:space:]' <"$root/VERSION")"
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "VERSION file is missing or malformed" >&2
  exit 3
fi

if ! getent group "$SERVICE_USER" >/dev/null; then
  groupadd --system "$SERVICE_USER"
fi
if ! getent passwd "$SERVICE_USER" >/dev/null; then
  useradd --system --gid "$SERVICE_USER" --home-dir "$STATE_DIR" --no-create-home \
    --shell /usr/sbin/nologin "$SERVICE_USER"
fi

release="$PREFIX/releases/$version"
install -d -m 0755 "$PREFIX" "$PREFIX/releases" "$release"
install -m 0755 "$binary" "$release/gatewayd"
if [[ -d "$root/plugins" ]]; then
  rm -rf "$release/plugins"
  cp -R "$root/plugins" "$release/plugins"
  chmod -R u=rwX,go=rX "$release/plugins"
fi

# The Python plugin server: user, virtualenv of this release, configuration. Nothing here moves `current`.
if [[ $with_python -eq 1 ]]; then
  for file in python/plugin-server/requirements.lock python/plugin-server/pyproject.toml deploy/vm/gateway-plugin.service \
    deploy/vm/gatewayd.service.d/python-plugins.conf deploy/vm/plugin-server.json; do
    if [[ ! -e "$root/$file" ]]; then
      echo "this release has no $file; it was not built with the Python plugin server" >&2
      exit 3
    fi
  done
  if ! python3 -c 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    echo "--with-python-plugins needs python3 >= 3.12 with the venv module (Debian and Ubuntu: apt-get install python3-venv)" >&2
    exit 3
  fi
  if ! getent group "$PLUGIN_USER" >/dev/null; then
    groupadd --system "$PLUGIN_USER"
  fi
  if ! getent passwd "$PLUGIN_USER" >/dev/null; then
    useradd --system --gid "$PLUGIN_USER" --home-dir /nonexistent --no-create-home \
      --shell /usr/sbin/nologin "$PLUGIN_USER"
  fi
  venv="$release/python/venv"
  stamp="$(sha256sum "$root/python/plugin-server/requirements.lock" | cut -d' ' -f1)-$version"
  if [[ "$(cat "$venv/.zaaf-stamp" 2>/dev/null || true)" != "$stamp" ]]; then
    rm -rf "$release/python"
    install -d -m 0755 "$release/python"
    python3 -m venv "$venv"
    "$venv/bin/python" -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: \
      -r "$root/python/plugin-server/requirements.lock"
    # Built from a copy: the build writes build/ and *.egg-info next to the sources.
    source_copy="$(mktemp -d)"
    cp -R "$root/python/plugin-server/." "$source_copy/"
    "$venv/bin/python" -m pip install --disable-pip-version-check --no-deps --no-build-isolation "$source_copy"
    rm -rf "$source_copy"
    printf '%s\n' "$stamp" >"$venv/.zaaf-stamp"
    chmod -R u=rwX,go=rX "$release/python"
  fi
  install -d -m 0750 -o root -g "$PLUGIN_USER" "$PLUGIN_CONF_DIR"
  if [[ ! -e "$PLUGIN_CONF_FILE" ]]; then
    install -m 0640 -o root -g "$PLUGIN_USER" "$root/deploy/vm/plugin-server.json" "$PLUGIN_CONF_FILE"
    echo "seeded $PLUGIN_CONF_FILE from deploy/vm/plugin-server.json"
  fi
fi

install -d -m 0750 -o root -g "$SERVICE_USER" "$CONF_DIR"
if [[ $managed -eq 0 && ! -e "$CONF_FILE" ]]; then
  install -m 0640 -o root -g "$SERVICE_USER" "$root/examples/standalone/gateway-minimal.json" "$CONF_FILE"
  echo "seeded $CONF_FILE from examples/standalone/gateway-minimal.json"
fi
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE_DIR"

# Validate the NEW binary against the config, as the service user (the same
# way ExecStartPre does), BEFORE switching `current`. A failed check leaves
# `current` and the running service untouched (set -e stops the script here).
# A managed node is checked against its bootstrap file (when it exists yet);
# there is no gateway.json to check.
if [[ $managed -eq 1 ]]; then
  if [[ -e "$BOOTSTRAP_FILE" ]] && ! runuser -u "$SERVICE_USER" -- "$release/gatewayd" check --managed "$BOOTSTRAP_FILE"; then
    echo "bootstrap check failed for zaaf-gracia $version; 'current' and the running service were not changed" >&2
    exit 1
  fi
elif ! runuser -u "$SERVICE_USER" -- "$release/gatewayd" check --config "$CONF_FILE"; then
  echo "config check failed for zaaf-gracia $version; 'current' and the running service were not changed" >&2
  exit 1
fi

# The same for the plugin server: load the configuration and every plugin of the NEW release as the plugin
# user. `--plugin-dir` points the check at the new release, since `current` still names the old one.
if [[ $with_python -eq 1 ]] &&
  ! runuser -u "$PLUGIN_USER" -- "$release/python/venv/bin/python" -I -m gateway_plugin_server.main --check \
    --config "$PLUGIN_CONF_FILE" --plugin-dir "$release/plugins/python"; then
  echo "plugin server check failed for zaaf-gracia $version; 'current' and the running services were not changed" >&2
  exit 1
fi

ln -sfn "$release" "$PREFIX/current.new"
mv -T "$PREFIX/current.new" "$PREFIX/current"

if [[ $managed -eq 1 ]]; then
  install -m 0644 "$root/deploy/vm/gatewayd-managed.service" "$MANAGED_UNIT"
  systemctl daemon-reload
  if [[ $start -eq 1 ]]; then
    if systemctl is-enabled --quiet gatewayd-managed.service; then
      # restart (not start) so an upgrade switches to the new binary.
      systemctl restart gatewayd-managed.service
    else
      echo "gatewayd-managed.service is not enabled yet: write $BOOTSTRAP_FILE, then 'systemctl enable --now gatewayd-managed.service'"
    fi
  fi
  echo "installed zaaf-gracia $version (managed node; gatewayd.service untouched)"
  exit 0
fi

install -m 0644 "$root/deploy/vm/gatewayd.service" "$UNIT"
if [[ $with_python -eq 1 ]]; then
  install -m 0644 "$root/deploy/vm/gateway-plugin.service" "$PLUGIN_UNIT"
  install -d -m 0755 "$PLUGIN_DROPIN_DIR"
  install -m 0644 "$root/deploy/vm/gatewayd.service.d/python-plugins.conf" "$PLUGIN_DROPIN_DIR/python-plugins.conf"
fi
systemctl daemon-reload
if [[ $with_python -eq 1 ]]; then
  systemctl enable gateway-plugin.service
  if [[ $start -eq 1 ]]; then
    # The plugin server first, so gatewayd's handshake finds it (restart: an upgrade switches to the new code).
    systemctl restart gateway-plugin.service
  fi
fi
systemctl enable gatewayd.service
if [[ $start -eq 1 ]]; then
  # restart (not start) so an upgrade switches to the new binary.
  systemctl restart gatewayd.service
fi
echo "installed zaaf-gracia $version"
```

- [ ] **Step 5: Replace `deploy/vm/uninstall.sh`**

```bash
#!/usr/bin/env bash
# Removes ZAAF Gracia. Keeps configuration, state and the service user unless
# --purge is given. Usage: sudo ./deploy/vm/uninstall.sh [--purge]
set -euo pipefail

purge=0
for arg in "$@"; do
  case "$arg" in
    --purge) purge=1 ;;
    -h | --help)
      echo "usage: $0 [--purge]"
      exit 0
      ;;
    *)
      echo "unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "uninstall.sh must run as root" >&2
  exit 2
fi

if systemctl list-unit-files gatewayd.service >/dev/null 2>&1; then
  systemctl disable --now gatewayd.service || true
fi
if systemctl list-unit-files gateway-plugin.service >/dev/null 2>&1; then
  systemctl disable --now gateway-plugin.service || true
fi
rm -f /etc/systemd/system/gatewayd.service /etc/systemd/system/gateway-plugin.service
rm -f /etc/systemd/system/gatewayd.service.d/python-plugins.conf
rmdir /etc/systemd/system/gatewayd.service.d 2>/dev/null || true
systemctl daemon-reload
rm -rf /opt/zaaf-gracia

if [[ $purge -eq 1 ]]; then
  rm -rf /etc/gateway /var/lib/gateway /etc/gateway-plugin /etc/systemd/system/gatewayd.service.d
  systemctl daemon-reload
  if getent passwd gateway >/dev/null; then userdel gateway; fi
  if getent group gateway >/dev/null; then groupdel gateway; fi
  if getent passwd gateway-plugin >/dev/null; then userdel gateway-plugin; fi
  if getent group gateway-plugin >/dev/null; then groupdel gateway-plugin; fi
  echo "removed zaaf-gracia, its configuration, state and service users"
else
  echo "removed zaaf-gracia; kept /etc/gateway, /etc/gateway-plugin, /var/lib/gateway and the service users"
fi
```

- [ ] **Step 6: Put the plugin server into the tarball**

Apply this change to `deploy/package.sh`:

```diff
--- a/deploy/package.sh
+++ b/deploy/package.sh
@@ -26,11 +26,22 @@
 install -m 0755 "$binary" "$dir/bin/gatewayd"
 install -m 0755 "$repo/deploy/vm/install.sh" "$repo/deploy/vm/uninstall.sh" "$dir/deploy/vm/"
 install -m 0644 "$repo/deploy/vm/gatewayd.service" "$repo/deploy/vm/gatewayd-managed.service" "$dir/deploy/vm/"
+# The optional Python plugin server (C4c): unit, gatewayd drop-in, seed configuration, sources and the runtime lock.
+install -m 0644 "$repo/deploy/vm/gateway-plugin.service" "$repo/deploy/vm/plugin-server.json" "$dir/deploy/vm/"
+mkdir -p "$dir/deploy/vm/gatewayd.service.d" "$dir/python/plugin-server"
+install -m 0644 "$repo/deploy/vm/gatewayd.service.d/python-plugins.conf" "$dir/deploy/vm/gatewayd.service.d/"
+cp -R "$repo/python/plugin-server/src" "$dir/python/plugin-server/src"
+find "$dir/python/plugin-server/src" -name __pycache__ -prune -exec rm -rf {} +
+install -m 0644 "$repo/python/plugin-server/pyproject.toml" "$repo/python/plugin-server/README.md" \
+  "$repo/python/plugin-server/requirements.lock" "$dir/python/plugin-server/"
 cp -R "$repo/examples/standalone" "$dir/examples/standalone"
 cp -R "$repo/docs/runbooks" "$dir/docs/runbooks"
 [[ -d "$repo/plugins/lua/add-header" ]] || { echo "missing plugins/lua/add-header (V5)" >&2; exit 2; }
 mkdir -p "$dir/plugins/lua"
 cp -R "$repo/plugins/lua/add-header" "$dir/plugins/lua/add-header"
+[[ -d "$repo/plugins/python/add-header" && -d "$repo/plugins/python/tier" ]] || { echo "missing plugins/python (C4c)" >&2; exit 2; }
+mkdir -p "$dir/plugins/python"
+cp -R "$repo/plugins/python/add-header" "$repo/plugins/python/tier" "$dir/plugins/python/"
 install -m 0644 "$repo/LICENSE" "$dir/LICENSE"
 echo "$version" >"$dir/VERSION"
 
```

- [ ] **Step 7: Run the dry-run test and check the scripts**

```bash
deploy/tests/install-managed-dryrun.sh
bash -n deploy/vm/install.sh deploy/vm/uninstall.sh deploy/package.sh deploy/tests/install-managed-dryrun.sh
```

Expected: the last lines are `== --managed with --with-python-plugins is refused` and `install.sh dry-run: all checks passed`; `bash -n` prints nothing. Shellcheck runs in the Package workflow (`shellcheck deploy/*.sh deploy/vm/*.sh deploy/tests/*.sh`); if it is installed locally run the same command, it must print nothing. The `python3` stub in the test file needs no shellcheck directive beyond the ones in the diff.

- [ ] **Step 8: Commit**

```bash
git add deploy/vm/install.sh deploy/vm/uninstall.sh deploy/vm/plugin-server.json deploy/package.sh deploy/tests/install-managed-dryrun.sh
git commit -m "feat(deploy): add install.sh --with-python-plugins and package the plugin server"
```

---
### Task 11: End-to-end helper: the real server as a subprocess and the scripted `chaos` plugin

**Files:**
- Modify: `tests/integration/requirements.txt`, `tests/integration/requirements.lock`
- Create: `tests/integration/real_plugin_server.py`, `tests/integration/test_real_plugin_server.py`
- Create: `tests/integration/python_plugins/chaos/{manifest.json,plugin.py}`

**Interfaces:**
- Consumes: the whole server (Tasks 1 to 7) and the reference plugins (Task 8).
- Produces: `real_plugin_server.RealPlugin(max_in_flight: int | None = None, env: dict[str, str] | None = None)`, the counterpart of `FakePlugin` in `plugin_servers.py`: `socket: str`, `binding_config: dict` (the `config` of a `chaos` binding), `control(**state)` (rewrites the control file the next call follows), `events() -> list[dict]`, `wait_event(kind, timeout=5.0) -> dict` (the next not yet returned event), `drain() -> list[dict]`, `log() -> str` (the server's own log), `alive()`, `kill()` (a crash), `restart()` (a new process on the same socket path), `stop()`, context manager; `linux_root() -> bool`. The test-only plugin `chaos` (never shipped): control keys `mode` (`ok`, `slow`, `hang`, `raise`, `block`, `exit`), `ms`, `mutations`, `reject`; it appends one JSON line per call to the events file (`execute` with route, method, path and the input headers it received) and one `cancelled` line when a call is cancelled.

The real server is started with `python -m gateway_plugin_server.main` and `PYTHONPATH` set to the source tree, so the end-to-end virtualenv needs `grpcio` (already in `tests/integration/requirements.lock`) and now `protobuf` too. The directory is short and private (`/tmp/zaaf-rp-*`, mode 0700): Unix socket paths are limited to about 100 bytes. The plugins are copied with normal modes, because the loader refuses group- or world-writable files.

- [ ] **Step 1: Add `protobuf` to the end-to-end requirements and regenerate the lock**

Append this line to `tests/integration/requirements.txt` (after `grpcio==1.85.4`):

```text
protobuf==7.36.2
```

```bash
uv pip compile tests/integration/requirements.txt --universal --python-version 3.12 --generate-hashes --exclude-newer 2026-11-30 --output-file tests/integration/requirements.lock
git diff --stat tests/integration/requirements.lock
git diff tests/integration/requirements.lock | grep '^[+-][a-z]'
```

Expected: the only changed package line is `+protobuf==7.36.2` (the same pin as `python/plugin-server`, with its hashes); every other pin is unchanged.

- [ ] **Step 2: Create the end-to-end virtualenv**

```bash
python3 -m venv .venv-e2e
.venv-e2e/bin/pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
```

(`.venv-e2e` is ignored by git; the Rust workflow builds the same environment.)

- [ ] **Step 3: Write the helper's self-test first**

`tests/integration/test_real_plugin_server.py` talks to the server directly with gRPC and needs no gateway:

```python
"""The real plugin server and its test helper, without a gateway."""

from __future__ import annotations

import json
import os
import stat

import grpc
import pytest

from real_plugin_server import RealPlugin

EXECUTE = "/gateway.plugin.v1.PluginService/Execute"
DESCRIBE = "/gateway.plugin.v1.PluginService/Describe"


@pytest.fixture
def real():
    with RealPlugin() as plugin:
        yield plugin


def call(real: RealPlugin, method: str, payload: bytes = b"", timeout: float = 5):
    with grpc.insecure_channel("unix:" + real.socket) as channel:
        return channel.unary_unary(method)(payload, timeout=timeout)


def execute_payload(real: RealPlugin, plugin: str = "chaos") -> bytes:
    from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb

    return pb.ExecuteRequest(
        sdk_version="gateway.python/v1",
        plugin_id=plugin,
        phase=pb.PHASE_BEFORE_UPSTREAM,
        route_id="api",
        method="GET",
        path="/api/x",
        plugin_config_json=json.dumps(real.binding_config).encode(),
        remaining_timeout_ms=300,
    ).SerializeToString()


def test_describe_lists_the_three_plugins(real):
    reply = call(real, DESCRIBE)
    for name in (b"add-header", b"tier", b"chaos", b"gateway.plugin/v1"):
        assert name in reply


def test_the_socket_is_private(real):
    info = os.lstat(real.socket)
    assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660


def test_the_control_file_steers_the_answer_and_the_events_are_reported(real):
    real.control(mode="ok", mutations=[{"op": "set", "name": "x-tier", "values": ["gold"]}])
    assert b"x-tier" in call(real, EXECUTE, execute_payload(real))
    assert real.wait_event("execute")["route_id"] == "api"
    real.control(mode="raise")
    with pytest.raises(grpc.RpcError) as error:
        call(real, EXECUTE, execute_payload(real))
    assert error.value.code() == grpc.StatusCode.INTERNAL
    assert "canary-in-exception" not in (error.value.details() or "")


def test_a_deadline_cancels_the_handler_and_the_server_survives_a_restart(real):
    real.control(mode="hang")
    with pytest.raises(grpc.RpcError):
        call(real, EXECUTE, execute_payload(real), timeout=0.2)
    real.wait_event("cancelled")
    real.restart()
    real.control(mode="ok")
    assert call(real, EXECUTE, execute_payload(real))
```

```bash
.venv-e2e/bin/python -m pytest -q tests/integration/test_real_plugin_server.py
```

Expected: collection error `ModuleNotFoundError: No module named 'real_plugin_server'`.

- [ ] **Step 4: Create the `chaos` plugin**

`tests/integration/python_plugins/chaos/manifest.json`:

```json
{
  "id": "chaos",
  "version": "0.1.0",
  "sdk_version": "gateway.python/v1",
  "entrypoint": "plugin.py",
  "hooks": ["before_upstream"],
  "capabilities": ["request.headers.write"],
  "config_schema": {
    "type": "object",
    "properties": {
      "control": { "type": "string", "minLength": 1 },
      "events": { "type": "string", "minLength": 1 }
    },
    "required": ["control", "events"],
    "additionalProperties": false
  }
}
```

`tests/integration/python_plugins/chaos/plugin.py`:

```python
"""Test-only plugin for the end-to-end suite: its behaviour comes from a control file.

`config.control` is a JSON file the test rewrites between calls; `config.events` is a file
this plugin appends one JSON line per call to (and one when a call is cancelled). Control keys:
  mode      ok | slow | hang | raise | block | exit      (default ok)
  ms        milliseconds for slow and block
  mutations list of {"op", "name", "values"} answered as Continue (default none)
  reject    {"status", "body", "headers"} answered as Reject
Never shipped: it lives under tests/integration/python_plugins.
"""

import asyncio
import json
import os
import time

from gateway_plugin_sdk import Continue, Mutation, Reject, Request, before_upstream


def emit(target: str, **event: object) -> None:
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event) + "\n")


@before_upstream
async def handle(request: Request):
    control, events = request.config["control"], request.config["events"]
    with open(control, encoding="utf-8") as handle_file:
        state = json.load(handle_file)
    emit(
        events,
        event="execute",
        route_id=request.route_id,
        method=request.method,
        path=request.path,
        headers={name: list(values) for name, values in request.headers.items()},
        pid=os.getpid(),
    )
    mode = state.get("mode", "ok")
    try:
        if mode == "slow":
            await asyncio.sleep(state["ms"] / 1000)
        elif mode == "hang":
            await asyncio.sleep(3600)
        elif mode == "block":
            time.sleep(state["ms"] / 1000)  # blocks the event loop on purpose
        elif mode == "raise":
            raise RuntimeError("canary-in-exception")
        elif mode == "exit":
            os._exit(1)
    except asyncio.CancelledError:
        emit(events, event="cancelled")
        raise
    if state.get("reject"):
        reject = state["reject"]
        return Reject(reject["status"], reject.get("body", ""), [tuple(h) for h in reject.get("headers", [])])
    return Continue([Mutation(m["op"], m["name"], tuple(m.get("values", []))) for m in state.get("mutations", [])])
```

- [ ] **Step 5: Create the helper**

`tests/integration/real_plugin_server.py`:

```python
"""The real plugin server (python/plugin-server) as a subprocess, for the end-to-end tests.

`RealPlugin` is to the real server what `FakePlugin` (plugin_servers.py) is to the fake:
`socket`, `kill()`, `restart()`, `stop()`, `wait_event()` and `drain()`. The scripted
behaviour comes from the test-only `chaos` plugin, steered through a control file (`control`).
The reference plugins `add-header` and `tier` are installed beside it.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / "python" / "plugin-server" / "src"
PLUGIN_SOURCES = [REPO / "plugins" / "python" / "add-header", REPO / "plugins" / "python" / "tier", Path(__file__).parent / "python_plugins" / "chaos"]


def _install_plugin(source: Path, target: Path) -> None:
    shutil.copytree(source, target)
    for path in [target, *target.rglob("*")]:
        os.chmod(path, 0o755 if path.is_dir() else 0o644)  # the loader refuses group- or world-writable files


class RealPlugin:
    def __init__(self, max_in_flight: int | None = None, env: dict[str, str] | None = None) -> None:
        # Short, private directory: Unix socket paths are limited to about 100 bytes.
        self.directory = tempfile.mkdtemp(prefix="zaaf-rp-", dir="/tmp")
        root = Path(self.directory)
        self.socket = str(root / "enrich.sock")
        plugins = root / "plugins"
        plugins.mkdir()
        os.chmod(plugins, 0o755)
        for source in PLUGIN_SOURCES:
            _install_plugin(source, plugins / source.name)
        self._control = root / "control.json"
        self._events = root / "events.jsonl"
        self._events.touch()
        self.control(mode="ok")
        settings = {"socket_path": self.socket, "plugin_dir": str(plugins)}
        if max_in_flight:
            settings["max_in_flight"] = max_in_flight
        self._config = root / "server.json"
        self._config.write_text(json.dumps(settings))
        self._env = {**os.environ, "PYTHONPATH": str(SOURCE), **(env or {})}
        self._log_path = root / "server.log"
        self._seen = 0
        self.proc: subprocess.Popen | None = None
        self._spawn()

    @property
    def binding_config(self) -> dict:
        """The `config` of a `chaos` binding."""
        return {"control": str(self._control), "events": str(self._events)}

    def _spawn(self) -> None:
        log = open(self._log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(self._config)],
            env=self._env,
            stdout=log,
            stderr=log,
        )
        log.close()
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"plugin server exited {self.proc.returncode}:\n{self._log_path.read_text()}")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(self.socket)
                return
            except OSError:
                time.sleep(0.05)
            finally:
                probe.close()
        raise RuntimeError(f"plugin server did not listen within 15 s:\n{self._log_path.read_text()}")

    def control(self, **state: object) -> None:
        """Replaces the chaos plugin's control file (atomically): the next call follows it."""
        tmp = self._control.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, self._control)

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self._events.read_text().splitlines() if line]

    def wait_event(self, kind: str, timeout: float = 5.0) -> dict:
        """The next event of `kind` not returned before."""
        end = time.monotonic() + timeout
        while True:
            events = self.events()
            for index in range(self._seen, len(events)):
                if events[index]["event"] == kind:
                    self._seen = index + 1
                    return events[index]
            if time.monotonic() >= end:
                raise AssertionError(f"no {kind} event within {timeout}s; got {events[self._seen:]}")
            time.sleep(0.02)

    def drain(self) -> list[dict]:
        events = self.events()[self._seen :]
        self._seen += len(events)
        return events

    def log(self) -> str:
        return self._log_path.read_text()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def kill(self) -> None:
        """Ends the server without a goodbye (a crash)."""
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()

    def restart(self) -> None:
        """A new server process on the same socket path (the stale socket is removed by the server)."""
        self.kill()
        self._spawn()

    def stop(self) -> None:
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        shutil.rmtree(self.directory, ignore_errors=True)

    def __enter__(self) -> RealPlugin:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


def linux_root() -> bool:
    return sys.platform == "linux" and os.geteuid() == 0
```

- [ ] **Step 6: Run the self-test**

```bash
.venv-e2e/bin/python -m pytest -q tests/integration/test_real_plugin_server.py
```

Expected: `4 passed` in about a second. (On macOS the server logs one `Failed getpeername` line per raw connection probe; it is gRPC's own noise for a Unix socket peer, harmless, and does not occur for the gateway's connections.)

- [ ] **Step 7: Commit**

```bash
git add tests/integration/requirements.txt tests/integration/requirements.lock tests/integration/real_plugin_server.py tests/integration/test_real_plugin_server.py tests/integration/python_plugins
git commit -m "test(integration): run the real plugin server as a subprocess with a scripted test plugin"
```

---

### Task 12: End-to-end scenarios against the real gateway

**Files:**
- Create: `tests/integration/test_python_plugin_real.py`

**Interfaces:**
- Consumes: `RealPlugin`, `linux_root` (Task 11); from `tests/integration/test_python_plugin.py` (C4b, unchanged) the helpers `serve`, `python_plugin`, `with_python`, `get`, `upstream_values`, `metric`, `until`, `reload_ok`, `last_access`, `gatewayd`, `run_serve`, `write_config` and the constants `CANARY` and `REJECT`; `make_config`, `backend`, the `start_gateway`, `echo` and `port` fixtures of `conftest.py`; the release `gatewayd` built with `cargo build --release --locked -p gatewayd`.
- Produces: the C4b scenarios of spec section 15 (items 1 to 10) run against the real server, plus the scenarios only a real server can show: the server's own concurrency limit as `plugin_overloaded`, a handler exception as a leak-free 500, a handler that blocks the event loop, cancellation of the handler on the server, the shipped plugins through the whole stack, and the handshake against the real `Describe`.

Why a second file instead of parametrizing the first: the fake can be told to send garbage bytes, an empty answer or an arbitrary gRPC status, which a real server never does, so those C4b scenarios stay with the fake; the scenarios here are the ones whose meaning is the same for both servers, driven by the `chaos` plugin's control file. `test_python_plugin.py` is imported for its helpers and is not edited.

Mapping to the spec's end-to-end list (section 15): 1 deadline (`test_a_slow_real_handler_times_out...`, `...blocks_the_event_loop...`); 2 queue saturation (`test_the_servers_concurrency_limit...`); 3 malformed output, protected and not-owned header, invalid reject (`test_an_answer_the_gateway_refuses...`, `test_a_reject_is_answered_only_when...`, `test_a_handler_exception...`); 4 crash and restart, kill during a call; 5 cancelled work (`cancelled` event on the server); 6 fail-closed default, fail-open bypass, owned header spoof; 7 reject; 8 reload; 9 `check --probe-plugins`; 10 permissions (mode 0660 here; symlink and world-accessible refusals stay in `test_python_plugin.py`; wrong owner on Linux as root). Item 11 (credential boundary) is Task 13.

- [ ] **Step 1: Write the scenarios**

```python
"""The C4b end-to-end scenarios again, with the real plugin server instead of the fake (C4 spec section 15).

The gateway is the real `gatewayd`; the plugin server is `python/plugin-server` in a subprocess
(`real_plugin_server.RealPlugin`). The scripted behaviour comes from the test-only `chaos` plugin, steered by a
control file, and the reference plugins `add-header` and `tier` are used as shipped. Helpers are the ones
test_python_plugin.py defines for the fake. Items that need Linux and root are skipped elsewhere, or fail when
ZAAF_REQUIRE_LINUX_BOUNDARY=1 (CI sets it on its Linux root step).
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from conftest import backend, make_config
from real_plugin_server import RealPlugin, linux_root
from test_python_plugin import (
    CANARY,
    REJECT,
    get,
    gatewayd,
    last_access,
    metric,
    python_plugin,
    reload_ok,
    run_serve,
    serve,
    until,
    upstream_values,
    with_python,
    write_config,
)

SET_TIER = [{"op": "set", "name": "x-tier", "values": ["gold"]}]


@pytest.fixture
def real():
    """Starts real plugin servers and stops them after the test."""
    started: list[RealPlugin] = []

    def make(**kwargs) -> RealPlugin:
        plugin = RealPlugin(**kwargs)
        started.append(plugin)
        return plugin

    yield make
    for plugin in started:
        plugin.stop()


def chaos(plugin: RealPlugin, plugin_id: str = "p", **extra) -> dict:
    """A binding of the scripted test plugin."""
    return python_plugin(plugin_id, plugin="chaos", config=plugin.binding_config, **extra)


# ---- 1. mutation, owned headers and the shipped plugins ------------------------
def test_a_real_plugin_sets_its_owned_header_and_a_spoofed_value_never_reaches_the_upstream(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])

    r = get(gw, **{"x-tier": "admin", "x-user": "u1", "authorization": "Bearer t"})
    assert r.status_code == 200
    assert upstream_values(r, "x-tier") == ["gold"]
    assert ["authorization", "Bearer t"] in r.json()["headers"]  # reaches the upstream, never the plugin
    seen = plugin.wait_event("execute")
    assert seen["headers"] == {"x-user": ["u1"]}
    assert (seen["route_id"], seen["path"], seen["method"]) == ("api", "/api/x", "GET")

    plugin.control(mode="ok", mutations=[])
    assert upstream_values(get(gw, **{"x-tier": "admin"}), "x-tier") == []
    assert upstream_values(get(gw, "/plain", **{"x-tier": "free"}), "x-tier") == ["free"]


def test_the_shipped_plugins_work_through_the_gateway(start_gateway, echo, port, real):
    plugin = real()
    plugins = [
        python_plugin("gw", plugin="add-header", config={"value": "gateway-mvp"}, input_headers=[], owned_headers=["x-gateway"]),
        python_plugin(
            "tier",
            plugin="tier",
            config={"default_tier": "free", "tiers": {"k1": "gold"}},
            input_headers=["x-api-key-id"],
            owned_headers=["x-tier"],
            failure_mode="open",
        ),
    ]
    gw, _ = serve(start_gateway, echo, port, plugin, plugins)

    r = get(gw, **{"x-api-key-id": "k1", "x-gateway": "spoof", "x-tier": "admin"})
    assert r.status_code == 200
    assert upstream_values(r, "x-gateway") == ["gateway-mvp"]
    assert upstream_values(r, "x-tier") == ["gold"]
    assert upstream_values(get(gw, **{"x-api-key-id": "other"}), "x-tier") == ["free"]
    assert upstream_values(get(gw), "x-tier") == ["free"]


def test_a_config_the_plugins_schema_refuses_stops_the_start(echo, port, real, tmp_path):
    plugin = real()
    plugins = [python_plugin("gw", plugin="add-header", config={}, input_headers=[], owned_headers=["x-gateway"])]
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket, plugins)
    result = run_serve(config, tmp_path)
    assert result.returncode == 1, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert error["code"] == "PLUGIN_INVALID" and error["pointer"].startswith("/spec/plugins/0/config")


# ---- 2. deadline and cancellation ----------------------------------------------
def test_a_slow_real_handler_times_out_and_is_cancelled_on_the_server(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="slow", ms=600)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=50)])

    started = time.monotonic()
    r = get(gw, **{"x-user": "u1"})
    assert r.status_code == 503 and r.json()["code"] == "plugin_timeout", r.text
    assert time.monotonic() - started < 0.4
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert (entry["plugin_id"], entry["plugin_error"]) == ("p", "timeout")
    plugin.wait_event("cancelled", 5)  # the gateway's RST_STREAM reached the handler
    assert get(gw, "/plain").status_code == 200


def test_a_handler_that_blocks_the_event_loop_still_times_out_at_the_gateway(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="block", ms=400)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=100)])
    started = time.monotonic()
    r = get(gw)
    assert r.status_code == 503 and r.json()["code"] == "plugin_timeout", r.text
    assert time.monotonic() - started < 0.35
    assert get(gw, "/plain").status_code == 200


def test_a_fail_open_binding_is_bypassed_and_the_owned_header_is_stripped(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="slow", ms=600)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, failure_mode="open", deadline_ms=50)])
    r = get(gw, **{"x-tier": "admin"})
    assert r.status_code == 200 and upstream_values(r, "x-tier") == []
    entry = last_access(gw, lambda e: e.get("plugin") == "bypassed")
    assert (entry["plugin_id"], entry["plugin_error"]) == ("p", "timeout")


# ---- 3. the server's own limits and errors -------------------------------------
def test_the_servers_concurrency_limit_is_plugin_overloaded_and_does_not_open_the_circuit(start_gateway, echo, port, real):
    plugin = real(max_in_flight=1)  # the server admits one call; the gateway's own limits are 8 and 8
    plugin.control(mode="slow", ms=700)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=1000)])
    first: dict = {}
    thread = threading.Thread(target=lambda: first.setdefault("r", get(gw)))
    thread.start()
    try:
        plugin.wait_event("execute", 5)
        r = get(gw)
        assert r.status_code == 503 and r.json()["code"] == "plugin_overloaded", r.text
        assert get(gw, "/plain").status_code == 200
    finally:
        thread.join()
    assert first["r"].status_code == 200
    entry = last_access(gw, lambda e: e.get("plugin_error") == "overloaded")
    assert (entry["plugin"], entry["error"]) == ("failed", "plugin_overloaded")
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0


def test_a_handler_exception_is_a_500_that_leaks_nothing(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="raise")
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed", r.text
    entry = last_access(gw, lambda e: e.get("plugin") == "failed")
    assert (entry["plugin_error"], entry["backend_id"]) == ("grpc_internal", None)
    assert "canary-in-exception" not in r.text + gw.log_path.read_text() + gw.metrics()
    assert "handler_error plugin=chaos error=RuntimeError" in plugin.log()  # the author sees it in the journal


@pytest.mark.parametrize(
    "mutations, error",
    [
        ([{"op": "set", "name": "host", "values": ["evil.example"]}], "protected_header"),
        ([{"op": "set", "name": "x-other", "values": [CANARY]}], "not_owned"),
    ],
    ids=["protected", "not-owned"],
)
def test_an_answer_the_gateway_refuses_fails_closed_and_leaks_nothing(start_gateway, echo, port, real, mutations, error):
    plugin = real()
    plugin.control(mode="ok", mutations=mutations)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed", r.text
    assert CANARY not in r.text + gw.log_path.read_text() + gw.metrics() and "evil.example" not in r.text
    assert last_access(gw, lambda e: e.get("plugin") == "failed")["plugin_error"] == error


def test_a_reject_is_answered_only_when_the_binding_allows_it(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", reject=REJECT)
    gw, config = serve(start_gateway, echo, port, plugin, [chaos(plugin, allow_reject=True)])
    r = get(gw)
    assert r.status_code == 403 and r.text == "denied" and r.headers["retry-after"] == "7"
    config["spec"]["plugins"][0]["allow_reject"] = False
    gw.write_config(config)
    reload_ok(gw, 2)
    r = get(gw)
    assert r.status_code == 500 and r.json()["code"] == "plugin_failed"
    assert last_access(gw, lambda e: e.get("plugin_error") == "invalid_reject")["plugin"] == "failed"


# ---- 4. crash and recovery -----------------------------------------------------
def test_a_killed_real_server_opens_the_circuit_and_it_closes_after_a_restart(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    assert get(gw).status_code == 200

    plugin.kill()
    codes = [get(gw) for _ in range(6)]
    assert {r.status_code for r in codes} == {503} and {r.json()["code"] for r in codes} == {"plugin_unavailable"}
    until(lambda: metric(gw, "plugin_circuit_state", server="enrich") == 2)
    started = time.monotonic()
    assert get(gw).status_code == 503 and time.monotonic() - started < 0.5
    assert get(gw, "/plain").status_code == 200

    plugin.restart()  # a new process; the server removes the stale socket itself
    until(lambda: get(gw).status_code == 200, 20)
    assert metric(gw, "plugin_circuit_state", server="enrich") == 0
    assert metric(gw, "plugin_server_up", server="enrich") == 1


def test_a_server_killed_during_a_call_fails_that_call_as_unavailable(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="exit")  # the handler ends the whole process
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin, deadline_ms=1000)])
    r = get(gw)
    assert r.status_code == 503 and r.json()["code"] == "plugin_unavailable", r.text
    plugin.control(mode="ok", mutations=SET_TIER)
    plugin.restart()
    until(lambda: get(gw).status_code == 200, 20)


# ---- 5. reload, check and the handshake -----------------------------------------
def test_a_reload_naming_a_plugin_the_real_server_does_not_have_is_refused(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, config = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    config["spec"]["plugins"][0]["plugin"] = "absent"
    gw.write_config(config)
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 422, problem
    error = problem["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_INVALID", "/spec/plugins/0/plugin")
    assert upstream_values(get(gw), "x-tier") == ["gold"]


def test_a_reload_with_the_real_server_down_succeeds_when_nothing_about_it_changed(start_gateway, echo, port, real):
    plugin = real()
    plugin.control(mode="ok", mutations=SET_TIER)
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    assert get(gw).status_code == 200
    plugin.kill()
    reload_ok(gw, 2)
    plugin.restart()
    until(lambda: get(gw).status_code == 200, 20)


def test_check_probes_the_real_server(echo, port, real, tmp_path):
    plugin = real()
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket, [chaos(plugin)])
    path = write_config(config, tmp_path)
    out = gatewayd("check", "--config", str(path), "--probe-plugins", "--output", "json")
    body = json.loads(out.stdout)
    assert out.returncode == 0, out.stdout
    assert (body["validation_scope"], body["plugin_servers_probed"]) == ("static+plugin_servers", 1)


# ---- 6. socket permissions (spec section 15, item 10) ----------------------------
def test_the_real_servers_socket_is_private_and_the_gateway_accepts_it(start_gateway, echo, port, real):
    import stat

    plugin = real()
    info = os.lstat(plugin.socket)
    assert stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660
    gw, _ = serve(start_gateway, echo, port, plugin, [chaos(plugin)])
    [row] = gw.admin("GET", "/v1/status")[1]["python_plugins"]
    assert (row["state"], row["circuit"]) == ("connected", "closed")


@pytest.mark.skipif(not linux_root(), reason="needs Linux and root (CI runs it with sudo and ZAAF_REQUIRE_LINUX_BOUNDARY=1)")
def test_a_socket_owned_by_another_user_is_refused(echo, port, real, tmp_path):
    plugin = real()
    os.chown(plugin.socket, 65534, 65534)  # the file now has another owner than the process behind it
    config = with_python(make_config(port, [backend("echo", echo().address)]), plugin.socket, [chaos(plugin)])
    result = run_serve(config, tmp_path)
    assert result.returncode == 3, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("PLUGIN_UNAVAILABLE", "/spec/plugin_servers/0/socket_path")
    assert plugin.socket not in error["message"]


def test_the_linux_root_tests_are_not_silently_skipped_in_ci():
    if os.environ.get("ZAAF_REQUIRE_LINUX_BOUNDARY") == "1":
        assert linux_root(), "ZAAF_REQUIRE_LINUX_BOUNDARY=1 but this run is not Linux root"
```

- [ ] **Step 2: Build the gateway and run the file**

```bash
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest -q tests/integration/test_python_plugin_real.py
```

Run this on a machine that can build `gatewayd`. Expected on macOS or as a normal Linux user: `18 passed, 1 skipped` (the skipped test is `test_a_socket_owned_by_another_user_is_refused`, which needs Linux and root). If a scenario fails, read `plugin.log()` (the server's journal) and the gateway log (`gw.log_path`) before changing a test; a failure that points at the gateway is a C4b finding, report it and do not patch the Rust client in this plan.

- [ ] **Step 3: Run the Linux-root scenario where one is available**

```bash
sudo -E env ZAAF_REQUIRE_LINUX_BOUNDARY=1 PATH="$PATH" .venv-e2e/bin/python -m pytest -q tests/integration/test_python_plugin_real.py -k "owned_by_another_user or not_silently_skipped"
```

Expected on Linux as root: `2 passed`. On a machine that is not Linux root the second test fails on purpose with `ZAAF_REQUIRE_LINUX_BOUNDARY=1 but this run is not Linux root`: that is how CI proves the privileged step ran.

- [ ] **Step 4: Run the whole integration folder once, to see nothing else moved**

```bash
.venv-e2e/bin/python -m pytest -q tests/integration --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py --ignore=tests/integration/test_rollout.py --ignore=tests/integration/test_cp_outage.py --ignore=tests/integration/test_cp_outage_30min.py --ignore=tests/integration/test_secret_bootstrap.py
```

Expected: no failure (the ignored files are the managed-mode files that need PostgreSQL and the control plane, exactly as in `rust.yml`).

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_python_plugin_real.py
git commit -m "test(integration): run the Python plugin scenarios against the real plugin server"
```

---

### Task 13: Linux checks: the credential boundary and the host smoke test

**Files:**
- Create: `python/plugin-server/tests/test_linux_boundary.py`
- Create: `deploy/tests/plugin-smoke.sh`

**Interfaces:**
- Consumes: the server (Tasks 1 to 7), the installer and the unit (Tasks 9 and 10), the release tarball from `deploy/package.sh`.
- Produces: spec section 15 item 11 as a test (`ZAAF_REQUIRE_LINUX_BOUNDARY=1` turns a skip into a failure) and a script that checks, on a disposable Linux host with systemd, what no macOS run can: the installed unit runs as `gateway-plugin`, the socket is `0660 gateway-plugin:gateway-plugin` in a `0750` directory, the plugin group reaches it and an unrelated user does not, `gatewayd` has the drop-in, `gateway-plugin` is not in group `gateway` and cannot read `/etc/gateway/gateway.json`, `/etc/gateway` is not visible in the unit's mount namespace, a stopped event loop (`SIGSTOP`) is killed and restarted by `WatchdogSec=10`, a bad configuration is not restarted (exit 78), a killed plugin server does not stop `gatewayd`, and `uninstall.sh` and `--purge` remove only what was installed.

The boundary test starts the server as user 65534 (`nobody`) with a minimal environment, in a directory whose canary file is `0640 root:root` and whose "admin socket" is `0660 root:root`, then calls a probe plugin through the socket (as root, the way the gateway side would). The probe tries to read the canary, connect to the admin socket and look for `GATEWAY*` or `ZAAF*` variables; the test expects `denied,denied,env-clean,uid-65534` and, from `/proc`, that the server's own environment holds no such variable. The spec's canary is `0640 root:gateway`; with no `gateway` user on a test runner the group is root, and the check is the same (the plugin user is in neither the owner nor the group class).

- [ ] **Step 1: Create the boundary test**

```python
"""The credential boundary of C4 spec section 15, item 11 (Linux, root only).

The server runs as an unprivileged user that is in none of the groups of the files below, the way
`gateway-plugin` is not in group `gateway`. A plugin that tries to read a gateway-owned canary file,
connect to a gateway-owned socket or find a gateway variable in its environment must fail. This is a
check of the process boundary, not of systemd hardening (that is checked on a lab host, see the runbook).
Set ZAAF_REQUIRE_LINUX_BOUNDARY=1 (CI does) to turn a skip into a failure.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import grpc
import pytest

from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc

SRC = str(Path(__file__).resolve().parents[1] / "src")
UNPRIVILEGED = 65534  # nobody / nogroup
MANIFEST = {
    "id": "probe",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object"},
}
PROBE = '''
import os
import socket
from gateway_plugin_sdk import Continue, Mutation, before_upstream

def can_read(path):
    try:
        open(path, "rb").close()
        return "readable"
    except PermissionError:
        return "denied"
    except OSError as error:
        return "error-" + type(error).__name__

def can_connect(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
        return "connected"
    except PermissionError:
        return "denied"
    except OSError as error:
        return "error-" + type(error).__name__
    finally:
        sock.close()

@before_upstream
async def handle(request):
    config = request.config
    answer = [can_read(config["canary_file"]), can_connect(config["admin_socket"])]
    answer.append("env-clean" if not [k for k in os.environ if k.startswith(("GATEWAY", "ZAAF"))] else "env-leak")
    answer.append("uid-%d" % os.geteuid())
    return Continue([Mutation.set("x-probe", ",".join(answer))])
'''


def require(reason: str) -> None:
    if os.environ.get("ZAAF_REQUIRE_LINUX_BOUNDARY") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


@pytest.fixture
def boundary():
    if sys.platform != "linux" or os.geteuid() != 0:
        require("needs Linux and root")
    base = tempfile.mkdtemp(prefix="zp-b-", dir="/tmp")
    os.chmod(base, 0o755)
    try:
        # Gateway-owned things: root-only canary file and a root-only socket.
        canary = Path(base) / "canary"
        canary.write_text("not for plugins")
        os.chmod(canary, 0o640)
        admin = os.path.join(base, "admin.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(admin)
        os.chmod(admin, 0o660)
        listener.listen()
        # The plugin side, readable by the unprivileged user.
        plugins = Path(base) / "plugins" / "probe"
        plugins.mkdir(parents=True)
        (plugins / "manifest.json").write_text(json.dumps(MANIFEST))
        (plugins / "plugin.py").write_text(PROBE)
        for path in [plugins.parent, plugins, *plugins.iterdir()]:
            os.chmod(path, 0o755 if path.is_dir() else 0o644)
        runtime = Path(base) / "run"
        runtime.mkdir()
        os.chown(runtime, UNPRIVILEGED, UNPRIVILEGED)
        os.chmod(runtime, 0o750)
        config = Path(base) / "server.json"
        config.write_text(json.dumps({"socket_path": f"{runtime}/p.sock", "plugin_dir": str(plugins.parent)}))
        os.chmod(config, 0o644)
        # The interpreter and the sources must be usable by the unprivileged user.
        try:
            subprocess.run([sys.executable, "-c", "import grpc"], user=UNPRIVILEGED, group=UNPRIVILEGED, check=True, env={"PYTHONPATH": SRC}, capture_output=True)
        except subprocess.CalledProcessError:
            require("the unprivileged user cannot run this interpreter or read the sources")
        # A minimal environment: nothing of the gateway's (or of this test's) is inherited.
        environment = {"PATH": "/usr/bin:/bin", "PYTHONPATH": SRC, "HOME": "/nonexistent"}
        process = subprocess.Popen(
            [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(config)],
            user=UNPRIVILEGED,
            group=UNPRIVILEGED,
            extra_groups=[],
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            end = time.monotonic() + 15
            while not os.path.exists(f"{runtime}/p.sock"):
                assert process.poll() is None, process.stderr.read().decode()
                assert time.monotonic() < end, "the server did not start"
                time.sleep(0.05)
            yield {"socket": f"{runtime}/p.sock", "canary": str(canary), "admin": admin, "pid": process.pid}
        finally:
            process.terminate()
            process.wait(timeout=10)
            process.stderr.close()
            listener.close()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_a_plugin_cannot_read_the_gateways_canary_or_reach_its_admin_socket(boundary) -> None:
    config = json.dumps({"canary_file": boundary["canary"], "admin_socket": boundary["admin"]}).encode()
    request = pb.ExecuteRequest(
        sdk_version="gateway.python/v1",
        plugin_id="probe",
        phase=pb.PHASE_BEFORE_UPSTREAM,
        plugin_config_json=config,
        remaining_timeout_ms=500,
    )
    with grpc.insecure_channel("unix:" + boundary["socket"]) as channel:
        # root may connect to the 0660 socket: the test client is the gateway side of the boundary.
        reply = rpc.PluginServiceStub(channel).Execute(request, timeout=5)
    [mutation] = reply.continue_action.request_header_mutations
    assert mutation.values[0].decode() == f"denied,denied,env-clean,uid-{UNPRIVILEGED}"


def test_the_server_environment_holds_no_gateway_variable(boundary) -> None:
    names = Path(f"/proc/{boundary['pid']}/environ").read_bytes().split(b"\0")
    assert not [n for n in names if n.startswith((b"GATEWAY", b"ZAAF"))]
```

- [ ] **Step 2: Run it where it must skip, and where it must run**

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q -rs tests/test_linux_boundary.py
```

Expected on macOS or as a normal user: `2 skipped` with the reason `needs Linux and root`. On a Linux host as root:

```bash
cd python/plugin-server && sudo -E env ZAAF_REQUIRE_LINUX_BOUNDARY=1 .venv/bin/python -m pytest -q -rs tests/test_linux_boundary.py
```

Expected: `2 passed`. If the first test reports that the unprivileged user cannot run the interpreter or read the sources, make the checkout and the virtualenv traversable by others (`chmod o+x` on every parent directory of the checkout, as the CI step does for `$HOME`); do not weaken the test.

- [ ] **Step 3: Create the host smoke test**

`deploy/tests/plugin-smoke.sh` (it installs from a release tarball with `--with-python-plugins`, so it needs python3 3.12 or newer with `venv`, network access for `pip`, and passwordless `sudo`; never run it on a host you care about):

```bash
#!/usr/bin/env bash
# Scripted VM test of the Python plugin server install (C4 spec sections 5.1 to 5.4 and 15, items 10-11).
# Runs on a disposable Linux host with systemd as PID 1, python3 >= 3.12 with venv, network access for pip and
# passwordless sudo (GitHub ubuntu-24.04 runners). Never run it on a host you care about.
# Usage: deploy/tests/plugin-smoke.sh path/to/zaaf-gracia-X.Y.Z-linux-ARCH.tar.gz
set -eEuo pipefail

tarball="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
fail() { echo "FAIL: $*" >&2; sudo journalctl -u gateway-plugin -u gatewayd --no-pager -n 60 >&2 || true; exit 1; }
step() { echo "== $*"; }
trap 'fail "unexpected failure at line $LINENO"' ERR

plugin_pid() { systemctl show -p MainPID --value gateway-plugin; }
socket=/run/gateway-plugin/enrich.sock

tar -xzf "$tarball" -C "$work"
release="$(find "$work" -mindepth 1 -maxdepth 1 -type d | head -1)"
version="$(cat "$release/VERSION")"

step "install with --with-python-plugins"
sudo "$release/deploy/vm/install.sh" --with-python-plugins
systemctl is-active --quiet gateway-plugin || fail "gateway-plugin is not active"
systemctl is-active --quiet gatewayd || fail "gatewayd is not active"
[[ "$(ps -o user= -p "$(plugin_pid)")" == gateway-plugin ]] || fail "not running as gateway-plugin"
[[ "$(sudo stat -c '%a %U:%G' /etc/gateway-plugin)" == "750 root:gateway-plugin" ]] || fail "/etc/gateway-plugin mode"
[[ "$(sudo stat -c '%a %U:%G' /etc/gateway-plugin/server.json)" == "640 root:gateway-plugin" ]] || fail "server.json mode"

step "the socket is private and only the plugin group reaches it"
[[ "$(sudo stat -c '%a %U:%G' /run/gateway-plugin)" == "750 gateway-plugin:gateway-plugin" ]] || fail "/run/gateway-plugin mode"
[[ "$(sudo stat -c '%a %U:%G' "$socket")" == "660 gateway-plugin:gateway-plugin" ]] || fail "socket mode"
sudo -u gateway -g gateway-plugin python3 -c 'import socket, sys; s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1])' "$socket" || fail "the plugin group cannot reach the socket"
# gatewayd.service joins the group through the drop-in; an unrelated user must not reach the socket.
if sudo -u nobody python3 -c 'import socket, sys; s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1])' "$socket" 2>/dev/null; then fail "an unrelated user reached the socket"; fi
systemctl show gatewayd -p After -p Wants -p SupplementaryGroups | grep -q gateway-plugin || fail "the gatewayd drop-in is not in effect"
if id -nG gateway-plugin | tr ' ' '\n' | grep -qx gateway; then fail "gateway-plugin is in group gateway"; fi

step "the plugin user cannot read gateway files, and the unit hides them"
if sudo -u gateway-plugin cat /etc/gateway/gateway.json 2>/dev/null; then fail "gateway-plugin read /etc/gateway/gateway.json"; fi
sudo nsenter -t "$(plugin_pid)" -m ls /etc/gateway 2>&1 | grep -qi 'no such file\|cannot access\|denied' || fail "/etc/gateway is visible inside the unit"
systemd-analyze security gateway-plugin.service --no-pager | tail -3 || true # reported, not asserted: the score is a lab figure

step "a stopped event loop is killed and restarted by the watchdog (WatchdogSec=10)"
before="$(plugin_pid)"
sudo kill -STOP "$before"
for _ in $(seq 1 40); do
  [[ "$(plugin_pid)" != "$before" && "$(plugin_pid)" != 0 ]] && break
  sleep 1
done
[[ "$(plugin_pid)" != "$before" ]] || fail "the stopped server was not restarted within 40 s"
systemctl is-active --quiet gateway-plugin || fail "not active after the watchdog restart"

step "a bad plugin configuration is not restarted (exit 78)"
sudo cp /etc/gateway-plugin/server.json "$work/good.json"
echo '{' | sudo tee /etc/gateway-plugin/server.json >/dev/null
if sudo systemctl restart gateway-plugin; then fail "started with an invalid configuration"; fi
sudo cp "$work/good.json" /etc/gateway-plugin/server.json
sudo systemctl reset-failed gateway-plugin
sudo systemctl start gateway-plugin
systemctl is-active --quiet gateway-plugin || fail "not active after the repair"

step "a plugin server crash does not stop gatewayd"
sudo kill -KILL "$(plugin_pid)"
sleep 3
systemctl is-active --quiet gatewayd || fail "gatewayd stopped with the plugin server"
systemctl is-active --quiet gateway-plugin || fail "the plugin server was not restarted after a crash"

step "uninstall removes the plugin unit and drop-in, purge removes the user"
sudo "$release/deploy/vm/uninstall.sh"
[[ ! -e /etc/systemd/system/gateway-plugin.service && ! -e /etc/systemd/system/gatewayd.service.d/python-plugins.conf ]] || fail "unit or drop-in left"
getent passwd gateway-plugin >/dev/null || fail "uninstall removed the plugin user"
sudo "$release/deploy/vm/install.sh" --with-python-plugins --no-start
sudo "$release/deploy/vm/uninstall.sh" --purge
[[ ! -e /etc/gateway-plugin ]] || fail "purge left /etc/gateway-plugin"
if getent passwd gateway-plugin >/dev/null; then fail "purge left the plugin user"; fi

echo "plugin-smoke: all steps passed for $version"
```

- [ ] **Step 4: Check it parses; run it on a lab host**

```bash
bash -n deploy/tests/plugin-smoke.sh
chmod +x deploy/tests/plugin-smoke.sh
```

On a disposable Ubuntu 24.04 host (amd64 and arm64 each), with a tarball built by `deploy/package.sh`:

```bash
deploy/tests/plugin-smoke.sh dist/zaaf-gracia-<version>-linux-<arch>.tar.gz
```

Expected: one `== ...` line per step and the final line `plugin-smoke: all steps passed for <version>`. The step "a stopped event loop is killed and restarted" takes up to 40 s. `systemd-analyze security` output is printed, not asserted; record it in the PR description.

Evidence to collect on the lab host for the runbook (spec section 21): add `MemoryDenyWriteExecute=yes` through `sudo systemctl edit gateway-plugin`, restart, and call `Describe` and a plugin through a gateway; if the server starts and answers, ask the owner whether to add the directive to the unit (and to `test_unit_files.py`); if it fails, leave the unit as it is and keep the sentence in the runbook that says why.

- [ ] **Step 5: Commit**

```bash
git add python/plugin-server/tests/test_linux_boundary.py deploy/tests/plugin-smoke.sh
git commit -m "test(plugin-server): add the credential boundary test and the host smoke test"
```

---
### Task 14: CI: plugin-server, rust and package workflows

**Files:**
- Modify: `.github/workflows/plugin-server.yml` (replace the file)
- Modify: `.github/workflows/rust.yml`
- Modify: `.github/workflows/package.yml`

**Interfaces:**
- Consumes: the locks (Task 1), the tests (Tasks 1 to 9, 13), `tests/integration/test_python_plugin_real.py` (Task 12), `deploy/tests/plugin-smoke.sh` (Task 13).
- Produces: path filters that start the right workflow when the server, the plugins, the unit or the contract change; the plugin-server workflow installs from the hash-checked dev lock, runs the unprivileged tests and then, as root, the credential-boundary test with `ZAAF_REQUIRE_LINUX_BOUNDARY=1`; the Rust workflow runs the new end-to-end file (it is already part of the `tests/integration` run) and a separate privileged step for the two Linux-root tests; the package workflow runs the host test of the installed plugin server after the VM install test. No action pin is added or changed: the existing pinned `actions/checkout` and `actions/upload-artifact` lines stay as they are, and no `setup-python` step is introduced, so the plugin tests run on the Python 3.12 that `ubuntu-24.04` provides (decision O5). Python 3.14 and 3.15 stay local checks until the owner supplies a pinned `setup-python` revision.

The `ubuntu-24.04` runner has passwordless `sudo`. The unprivileged boundary user (`nobody`) must be able to traverse the checkout, so the plugin-server job runs `chmod o+x "$HOME"` before the privileged step; this changes only the runner's home directory.

- [ ] **Step 1: Replace `.github/workflows/plugin-server.yml`**

The file becomes (compared with C4a: wider path filters, the dev lock instead of an unpinned install, and the privileged step):

```yaml
name: plugin-server

on:
  push:
    branches: [main]
    paths:
      - "python/plugin-server/**"
      - "plugins/python/**"
      - "contracts/proto/**"
      - "contracts/config/python-plugin-v1.schema.json"
      - "deploy/vm/gateway-plugin.service"
      - "deploy/vm/gatewayd.service.d/**"
      - ".github/workflows/plugin-server.yml"
  pull_request:
    paths:
      - "python/plugin-server/**"
      - "plugins/python/**"
      - "contracts/proto/**"
      - "contracts/config/python-plugin-v1.schema.json"
      - "deploy/vm/gateway-plugin.service"
      - "deploy/vm/gatewayd.service.d/**"
      - ".github/workflows/plugin-server.yml"
  workflow_dispatch:

concurrency:
  group: plugin-server-${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  plugin-server:
    name: Plugin server (Linux amd64)
    runs-on: ubuntu-24.04
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Install python3-venv
        run: |
          sudo apt-get update
          sudo apt-get install --no-install-recommends -y python3-venv
      # The hash-checked dev lock pins grpcio, protobuf, grpcio-tools, pytest and the build backend.
      # The runtime-only lock (requirements.lock) is what install.sh uses on a host.
      - name: Install the pinned toolchain (hash-checked)
        run: |
          python3 -m venv python/plugin-server/.venv
          python/plugin-server/.venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r python/plugin-server/requirements-dev.lock
          python/plugin-server/.venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e python/plugin-server
      - name: Generated Python proto code is current
        working-directory: python/plugin-server
        run: |
          scripts/gen_proto.sh .venv/bin/python
          git diff --exit-code -- src/gateway_plugin_server/proto
          # `git diff` ignores untracked files: a regeneration that adds a file must fail too.
          drift="$(git status --porcelain --untracked-files=all -- src/gateway_plugin_server/proto)"
          if [ -n "$drift" ]; then
            echo "$drift"
            echo "::error::src/gateway_plugin_server/proto differs from a fresh regeneration"
            exit 1
          fi
      - name: Tests
        working-directory: python/plugin-server
        run: .venv/bin/python -m pytest -q
      # The unprivileged-user checks of spec section 15 item 11. They need root; the step fails (does not skip)
      # when they cannot run. The runner's home must be traversable by the unprivileged user that runs the server.
      - name: Credential boundary (Linux, root)
        working-directory: python/plugin-server
        env:
          ZAAF_REQUIRE_LINUX_BOUNDARY: "1"
        run: |
          chmod o+x "$HOME"
          sudo -E .venv/bin/python -m pytest -q -rs tests/test_linux_boundary.py
```

- [ ] **Step 2: Add the plugin paths to `.github/workflows/rust.yml`**

In both `paths:` lists (`push` and `pull_request`), add these two lines after `- "tests/integration/**"`:

```yaml
      - "python/plugin-server/**"
      - "plugins/python/**"
```

(The end-to-end tests start the real server from `python/plugin-server/src` and the reference plugins, so a change to either must run them.)

- [ ] **Step 3: Add the Linux-root step to `.github/workflows/rust.yml`**

Append this step at the end of the job, after the existing `End-to-end proxy tests` step (same indentation as that step). The first step already runs the whole of `tests/integration`, including `test_python_plugin_real.py`, where the Linux-root test is skipped for a non-root user; this step runs exactly the two tests that need root, and fails if root is not there:

```yaml
      - name: Real plugin server, Linux root scenarios
        run: |
          sudo -E env ZAAF_REQUIRE_LINUX_BOUNDARY=1 PATH="$PATH" .venv-e2e/bin/python -m pytest -q -rs \
            tests/integration/test_python_plugin_real.py -k "owned_by_another_user or not_silently_skipped"
```

- [ ] **Step 4: Add the server paths and the host test to `.github/workflows/package.yml`**

In both `paths:` lists (`pull_request` and `push`), add one line after `- "plugins/**"`:

```yaml
      - "python/plugin-server/**"
```

Then add this step directly after the existing `VM install test` step:

```yaml
      - name: Python plugin server host test
        run: deploy/tests/plugin-smoke.sh "dist/zaaf-gracia-$VERSION-linux-${{ matrix.arch }}.tar.gz"
```

`vm-smoke.sh` ends with `uninstall.sh --purge`, so the host is clean when this step starts. The `shellcheck` step already covers `deploy/tests/*.sh`, so the new script is linted. `python3-venv` is already installed by the job's dependency step.

- [ ] **Step 5: Check the YAML and the shell**

```bash
python3 - <<'PY'
import sys
try:
    import yaml
except ImportError:
    sys.exit("PyYAML is not installed: run `pip install pyyaml` in a throwaway environment, or rely on the workflow run")
for name in ("plugin-server", "rust", "package"):
    yaml.safe_load(open(f".github/workflows/{name}.yml"))
    print(name, "parses")
PY
git diff --stat -- .github/workflows
```

Expected: `plugin-server parses`, `rust parses`, `package parses`, and a diff that touches only the three workflow files. The CI result itself is the real check: push the branch for review (the owner decides when) and read the runs of the three workflows. A billing block on the hosted runners (the project's known situation) is not a failure of this task; record it in the pull request.

- [ ] **Step 6: Commit**

```bash
git add .github/workflows/plugin-server.yml .github/workflows/rust.yml .github/workflows/package.yml
git commit -m "ci: run the plugin server tests, the Linux boundary checks and the host install test"
```

---

### Task 15: The runbook and the plugin-server README

**Files:**
- Create: `docs/runbooks/python-plugins.md`
- Modify: `python/plugin-server/README.md` (replace the file)
- Modify: `docs/runbooks/vm.md` (one bullet)

**Interfaces:**
- Consumes: everything above; the facts in the runbook are the ones the code and the unit implement (paths, modes, bounds, exit codes).
- Produces: the operator's page (install, configure, write a plugin, operate, crash loop, CPU-heavy plugin, network drop-in, security notes, uninstall) and the author's page (SDK use, configuration, what the server enforces, development).

- [ ] **Step 1: Create the runbook**

`docs/runbooks/python-plugins.md`:

````markdown
# Runbook: Python plugin server

The Python plugin server is optional. It is a separate process, started by systemd, that runs plugins you write with a small SDK. `gatewayd` calls it over a Unix socket at one point of the request path (before the upstream is chosen), sees only the request headers the route lists, and may add, change or remove only the headers the route says the plugin owns. `gatewayd` never starts, stops or restarts it. If the server is down, the route's `failure_mode` decides what happens (`closed`: 503 or 500; `open`: the request goes on without the plugin's headers).

Supported: Ubuntu 24.04 LTS with systemd and `python3` 3.12 or newer with the `venv` module (`sudo apt-get install python3-venv`), amd64 or arm64. A managed node cannot use it yet (see [managed.md](managed.md)).

## 1. Install

Install from the release tarball as for the plain gateway ([vm.md](vm.md)), with one more option:

```bash
sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/install.sh --with-python-plugins
```

What it does on top of the normal install:

- creates the system user and group `gateway-plugin` (no login, no home);
- builds a virtualenv for the release at `/opt/zaaf-gracia/releases/<version>/python/venv` from the hash-checked `python/plugin-server/requirements.lock` (`grpcio`, `protobuf`, `setuptools`, `typing-extensions`) and installs the server into it; this needs network access to the package index, or a wheelhouse: set `PIP_NO_INDEX=1` and `PIP_FIND_LINKS=/path/to/wheels` for `sudo` (`sudo --preserve-env=PIP_NO_INDEX,PIP_FIND_LINKS ...`);
- creates `/etc/gateway-plugin` (0750 `root:gateway-plugin`) and seeds `/etc/gateway-plugin/server.json` (0640) if it does not exist;
- runs the server's `--check` as `gateway-plugin` against the new release before `current` moves: a plugin that fails to load stops the install and leaves the running services untouched;
- installs `gateway-plugin.service` and a drop-in for `gatewayd.service` (`/etc/systemd/system/gatewayd.service.d/python-plugins.conf`: `SupplementaryGroups=gateway-plugin`, `After=` and `Wants=gateway-plugin.service`);
- enables the plugin unit and restarts it before `gatewayd`.

Running the installer again for a newer release keeps the plugin configuration, builds the new virtualenv and restarts both units. Once `gateway-plugin.service` exists, an upgrade refreshes it even without the option. The option is refused together with `--managed`, and with a `python3` older than 3.12 (exit 3) before anything is changed.

Check: `systemctl status gateway-plugin` shows `active (running)`; `journalctl -u gateway-plugin` has no error lines; `ls -l /run/gateway-plugin` shows the socket `srw-rw---- gateway-plugin gateway-plugin`.

## 2. Configure

The server reads `/etc/gateway-plugin/server.json`. Unknown keys are refused.

| Key | Default | Bounds | Meaning |
|---|---|---|---|
| `socket_path` | none (required) | absolute, at most 100 bytes | The Unix socket the server creates. It must be the `socket_path` of the `plugin_servers` entry in `gateway.json`; the server has no server id and does not read the gateway configuration. |
| `plugin_dir` | none (required) | absolute | Directory with one sub-directory per plugin. The seeded file points at the release's `plugins/python` (`add-header` and `tier`). Put your own plugins in a directory of your own, so an upgrade does not replace them. |
| `max_in_flight` | 64 | 1 to 1024 | Calls handled at once; more are refused with `RESOURCE_EXHAUSTED` (the gateway counts them as `plugin_overloaded`). Keep it at the gateway's value. |
| `max_request_bytes` | 32768 | 1024 to 1048576 | Largest request the server accepts. |
| `max_response_bytes` | 16384 | 256 to 1048576 | Largest answer a plugin may return; a larger one is an error (`INTERNAL`). |

The gateway side (see `examples/standalone/gateway-python.json`): a `plugin_servers` entry whose `socket_path` equals the one above, and a `plugins` entry with `"kind": "python"`, `"server"`, `"plugin"` (the plugin directory name), `owned_headers`, optional `input_headers`, `deadline_ms` (at most 1000) and `failure_mode`. Set `peer_uid` to the numeric id of `gateway-plugin` (`id -u gateway-plugin`): without it the gateway accepts a peer that owns the socket file but does not check who owns the directory. Check the result before reload:

```bash
sudo -u gateway /opt/zaaf-gracia/current/gatewayd check --config /etc/gateway/gateway.json --probe-plugins
```

Exit 0 means every plugin server answered the handshake and offers the plugins the routes bind; 3 is `PLUGIN_UNAVAILABLE` (not reachable, wrong permissions, wrong owner); 1 is `PLUGIN_INVALID` (a plugin missing or its configuration rejected).

Restart the plugin server after you change `server.json` or a plugin: `sudo systemctl restart gateway-plugin`. Plugins are loaded once at start and are not reloaded while it runs. A reload of `gatewayd` does not touch the plugin server; its connection and circuit state carry over when the server definition did not change.

## 3. Write a plugin

A plugin is a directory `<plugin_dir>/<name>/` with two files, owned by root and not writable by group or others (the server refuses a link, or a file writable by anyone but its owner):

- `manifest.json`: `id` (equal to the directory name), `version`, `sdk_version` (`gateway.python/v1`), `entrypoint` (`plugin.py`), `hooks` (`["before_upstream"]`), `capabilities` (`["request.headers.write"]`) and `config_schema` (a JSON Schema using the same small subset as Lua plugins: `type`, `properties`, `required`, `additionalProperties`, `items`, `enum`, `const`, `pattern`, `minLength`, `maxLength`, `minItems`, `maxItems`, `minimum`, `maximum`). The contract is `contracts/config/python-plugin-v1.schema.json`.
- `plugin.py`: one `async def` decorated with `@before_upstream`. A plain `def` is refused at start. The file is one module; it cannot import its siblings. Libraries must be in the server's virtualenv.

```python
from gateway_plugin_sdk import Continue, Mutation, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue:
    return Continue([Mutation.set("x-gateway", request.config["value"])])
```

Rules the SDK documents and the gateway enforces:

- Never block the event loop (no `time.sleep`, no synchronous HTTP client, no CPU loops). Use `await` for waiting and `asyncio.to_thread` for a short blocking call. Do not swallow `asyncio.CancelledError`: the server cancels the handler when the call's deadline passes or the gateway stops waiting.
- A plugin sets only headers named in the binding's `owned_headers`; the gateway drops the whole answer if it names any other header or a protected one, and removes an owned header from the request whenever the plugin did not answer for it, so a client cannot choose its value by making the plugin fail.
- `Reject(status, body, headers)` is honoured only when the binding has `allow_reject: true`: status 400 to 499, body at most 4096 bytes, at most 8 headers from `content-type` (`text/plain; charset=utf-8`, `application/json` or `application/problem+json`), `retry-after`, `www-authenticate`.
- An exception in a handler, a wrong return type or an answer over `max_response_bytes` is answered `INTERNAL`. The gateway counts that as a plugin failure for the circuit breaker; the log line carries no exception text and never a header value.

## 4. Operate

- Logs: `journalctl -u gateway-plugin`. The server logs start, load results, the reason it exits and unexpected handler errors, never a header, a body or a plugin configuration.
- State from the gateway: `gatewayd status --output json` (`python_plugins`: `state`, `circuit`, `in_flight`, `queue_depth`, `last_error_code`), and the metrics `gatewayd_plugin_server_up`, `gatewayd_plugin_circuit_state`, `gatewayd_plugin_failures_total`, `gatewayd_plugin_call_seconds`.
- Check a configuration and the plugins without starting a server: `sudo -u gateway-plugin /opt/zaaf-gracia/current/python/venv/bin/python -I -m gateway_plugin_server.main --check --config /etc/gateway-plugin/server.json`. It prints `ok: <n> plugin(s): <names>` and exits 0, or logs the reason and exits 78.
- Stop: `systemctl stop gateway-plugin` drains running calls for at most 2 s. Routes bound to it then fail as their `failure_mode` says.

### The server will not stay up

systemd restarts the server after a failure (`Restart=on-failure`, one second apart) and stops trying after 10 starts in 60 seconds (`start-limit-hit`). Exit status 78 (bad configuration or a plugin that does not load) is never restarted: read `journalctl -u gateway-plugin -n 50`, fix the file, then `sudo systemctl reset-failed gateway-plugin && sudo systemctl restart gateway-plugin`. A server that was killed by the watchdog shows `watchdog` in `systemctl status`.

### A plugin burns CPU or blocks

The server pings systemd every 3 seconds from its event loop, and the unit has `WatchdogSec=10`. A handler that blocks the loop stops the pings, so systemd kills the process and restarts it. Until then, every call on that server times out (the gateway counts `plugin_timeout`, opens its circuit after the configured failures and fails or bypasses as `failure_mode` says). The server also stops pinging by itself when it sees the loop stalled for about five seconds, so a kill does not depend on the loop recovering. Fix the plugin; do not raise `WatchdogSec`. The unit limits the server to `CPUQuota=200%`, `MemoryMax=512M` and `TasksMax=64`.

## 5. Network access for a plugin that needs it

The unit allows only Unix sockets and denies all IP traffic (`RestrictAddressFamilies=AF_UNIX`, `IPAddressDeny=any`). A plugin that must call a service on the network gets a drop-in, with the smallest address range that works:

```bash
sudo systemctl edit gateway-plugin
```

```ini
[Service]
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
IPAddressAllow=192.0.2.10/32
```

then `sudo systemctl restart gateway-plugin`. Credentials the plugin needs come from systemd `LoadCredential=` in the same drop-in; they appear for the plugin user under `$CREDENTIALS_DIRECTORY`. Never put them in `gateway.json`, the plugin directory or `server.json`.

## 6. Security notes

- The plugin user is not in group `gateway` and the unit makes `/etc/gateway`, `/var/lib/gateway` and `/run/gateway` inaccessible. The server has no credential of the gateway, the identity key or the control plane. Do not add `gateway-plugin` to the group `gateway`, and do not run the server as root.
- `gatewayd` joins group `gateway-plugin` to reach the socket (mode 0660, directory 0750). Anyone else in that group can talk to the server: keep it to the gateway user.
- Plugin code is trusted code. There is no sandbox inside the server. A plugin can read what `gateway-plugin` can read and can use the network only if you open it (section 5). Review plugin code like any code that runs on the host.
- The gateway trusts the answer to be well-formed, not correct: a plugin with `allow_reject` can deny every request of its route, and a `failure_mode: open` entry is bypassed by making the plugin fail. An owned header a client sends is removed when the plugin did not answer, but the backend must still treat them as set by the gateway and never use one alone to authorize.
- `MemoryDenyWriteExecute=yes` is not in the unit. It is to be tried on a lab host with the pinned `grpcio` (add it with `systemctl edit`, restart, and call a plugin); keep it only if everything still works.

## 7. Uninstall

`sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/uninstall.sh` (from the extracted tarball) removes the unit and the drop-in and keeps `/etc/gateway-plugin` and the user. `--purge` also removes `/etc/gateway-plugin`, the user `gateway-plugin` and its group. A `gatewayd` configuration that still binds a Python plugin then fails its checks until you remove the binding.
````

- [ ] **Step 2: Replace the plugin-server README**

`python/plugin-server/README.md`:

````markdown
# gateway-plugin-server

Optional external Python plugins for ZAAF Gracia (milestone C4, spec `docs/design/specs/2026-12-16-python-plugin-c4-design.md`). A plugin runs in this separate, local process; `gatewayd` calls it over a Unix domain socket at one point of the request path (before the upstream is chosen) and never starts it. Operations are in [docs/runbooks/python-plugins.md](../../docs/runbooks/python-plugins.md).

Two import names:

- `gateway_plugin_sdk` is what a plugin author imports.
- `gateway_plugin_server` is the process (`python -m gateway_plugin_server.main`, also installed as `gateway-plugin-server`).

Status: C4c. The server, the loader, the limits, the watchdog, the SDK, the hardened systemd unit and the installer option exist. The managed profile (C4d) and the worker-process pool (C4e) do not.

## Writing a plugin

```python
from gateway_plugin_sdk import Continue, Mutation, Reject, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue | Reject:
    tier = request.headers.first("x-api-key-id")
    return Continue([Mutation.set("x-tier", request.config["default_tier"])])
```

- `Request` is frozen: `method`, `path` (no query), `route_id`, `request_id`, `headers` and `config`. `headers` is a read-only, case-insensitive multi-map that holds only the headers the route binding lists in `input_headers`; `headers.first(name, default)` returns the first value. `config` is the binding's `config` object, already checked against the plugin's `config_schema`.
- `Continue(mutations)` with `Mutation.set(name, *values)`, `Mutation.append(name, *values)` and `Mutation.remove(name)`. The gateway accepts only headers named in the binding's `owned_headers`.
- `Reject(status, body, headers)` is accepted only when the binding has `allow_reject`: status 400 to 499, body at most 4096 bytes, at most 8 headers (`content-type` with `text/plain; charset=utf-8`, `application/json` or `application/problem+json`; `retry-after`; `www-authenticate`). The class checks these bounds when it is built.
- `@before_upstream` refuses a plain function: the handler must be `async def`. Never block the event loop and never swallow `asyncio.CancelledError`.

A plugin directory holds `manifest.json` (contract: `contracts/config/python-plugin-v1.schema.json`) and `plugin.py`. Reference plugins are in `plugins/python/{add-header,tier}`.

## Server configuration

`/etc/gateway-plugin/server.json`: `socket_path` (absolute, at most 100 bytes), `plugin_dir` (absolute), `max_in_flight` (1 to 1024, default 64), `max_request_bytes` (1024 to 1048576, default 32768), `max_response_bytes` (256 to 1048576, default 16384). Unknown keys are refused.

Command line: `--config PATH`, `--check` (load the configuration and the plugins, print `ok: ...` and exit), `--plugin-dir PATH` (override `plugin_dir`; the installer checks a release before it becomes current).

Exit codes: 0 after a normal stop or a successful check, 1 when the socket cannot be created or verified, 78 when the configuration or a plugin is unusable (systemd does not restart on 78).

## What the server enforces

- The socket is created under `umask 0117` (mode 0660) and verified with `lstat` (a socket, mode 0660, owned by the server's user); a stale socket is removed only after a failed connect to it.
- `Describe` answers from the loaded manifests. The server refuses to start when the answer would exceed the gateway's 1 MiB read limit.
- `Execute` runs the handler under a budget: the smallest of `remaining_timeout_ms`, the time left on the gRPC deadline and 1 second. When it runs out the call is cancelled and answered `DEADLINE_EXCEEDED`.
- Status mapping: `INTERNAL` for a handler exception, a wrong return type or an answer over `max_response_bytes`; `NOT_FOUND` for an unknown plugin; `INVALID_ARGUMENT` for a request it cannot decode; `RESOURCE_EXHAUSTED` from the transport when `max_in_flight` or `max_request_bytes` is exceeded.
- The event loop pings systemd (`WATCHDOG=1`, every 3 s). A stalled loop stops the pings.

## Development

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python -m pytest -q
```

`requirements.lock` (what a host installs) and `requirements-dev.lock` (also `grpcio-tools` and `pytest`) are produced with `uv pip compile --universal --python-version 3.12 --generate-hashes --exclude-newer 2026-11-30`; the exact commands are in the C4c plan. Regenerate the wire contract after changing `plugin.proto` (needs the dev environment):

```sh
scripts/gen_proto.sh .venv/bin/python
.venv/bin/python -m pytest -q
```

The credential-boundary test (`tests/test_linux_boundary.py`) needs Linux and root; run it as `sudo -E ZAAF_REQUIRE_LINUX_BOUNDARY=1 .venv/bin/python -m pytest -q tests/test_linux_boundary.py`.
````

- [ ] **Step 3: Point the VM runbook at it**

In `docs/runbooks/vm.md`, under `## Configure`, insert this bullet directly before the line that starts `- Ports below 1024 need a capability.`:

```markdown
- Optional Python plugins: install with `--with-python-plugins` and follow [python-plugins.md](python-plugins.md). The plugin server is a separate unit (`gateway-plugin.service`, user `gateway-plugin`); `gatewayd` does not start it and a failure of it does not stop `gatewayd`.
```

- [ ] **Step 4: Check the claims against the code**

Every number and path in the runbook comes from a file of this plan; check the ones that are easy to get wrong:

```bash
grep -n "WatchdogSec=10\|CPUQuota=200%\|MemoryMax=512M\|TasksMax=64\|RestartPreventExitStatus=78\|StartLimitBurst=10" deploy/vm/gateway-plugin.service
grep -n "DRAIN_SECONDS = 2.0" python/plugin-server/src/gateway_plugin_server/server.py
grep -n "MAX_IN_FLIGHT\|MAX_REQUEST_BYTES\|MAX_RESPONSE_BYTES\|MAX_SOCKET_PATH_BYTES" python/plugin-server/src/gateway_plugin_server/config.py | head -4
grep -rn "/Users/\|/home/" docs/runbooks/python-plugins.md python/plugin-server/README.md || echo "no local paths"
```

Expected: the unit values, `DRAIN_SECONDS = 2.0`, the four bounds and `no local paths`.

- [ ] **Step 5: Commit**

```bash
git add docs/runbooks/python-plugins.md docs/runbooks/vm.md python/plugin-server/README.md
git commit -m "docs: add the Python plugin server runbook and rewrite the plugin-server README"
```

---

### Task 16: Documentation sweep and the decision record

**Files:**
- Modify: `docs/OPERATIONS.md` (English), `README.md` (English)
- Modify: `docs/PROJECT_STRUCTURE.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `docs/adr/DECISIONS.md` (Indonesian, like the rest of each file)

**Interfaces:**
- Consumes: the finished server, packaging and runbook.
- Produces: the documents describe what exists. Statements that C4d or C4e will add are kept as plans, not as facts. The technical design document sections 12 and 17 and the E1 table row that the spec mentions are not edited here: they describe the managed integration and move with C4d (see the decisions section).

Do this task last, after Tasks 12 and 13 have been run, so each sentence below is true when it is committed. Where a check could not run on the machine at hand (the Linux tests), say so in the sentence instead of ticking a box.

- [ ] **Step 1: `docs/OPERATIONS.md`**

(a) In the bullet that begins `- Python plugins (C4a format, C4b runtime client):` change that opening to:

```markdown
- Python plugins (C4a format, C4b runtime client, C4c server and SDK):
```

(b) Insert this section directly before `## Known limitations`:

````markdown
## Python plugin server (C4c)

The server that the plugin client calls ships in the release (`python/plugin-server`) and is optional. Install it with `deploy/vm/install.sh --with-python-plugins`; the steps, the configuration file and the operating notes are in [docs/runbooks/python-plugins.md](runbooks/python-plugins.md).

- **Process model.** `gateway-plugin.service` (`Type=notify`, user `gateway-plugin`, no gateway group) runs one Python process with one event loop. `gatewayd` never starts, signals or restarts it; `gatewayd.service` gets a drop-in with `After=` and `Wants=` (never `Requires=`) so a plugin server failure does not stop the gateway. systemd restarts the server after a failure (one second apart, at most 10 starts in 60 seconds) and does not restart it after exit status 78 (an unusable configuration or plugin).
- **Socket.** `/run/gateway-plugin/<name>.sock`, created under `umask 0117` (mode 0660) in a 0750 directory owned by `gateway-plugin`; the server verifies type, mode and owner with `lstat` after `bind` and exits if they differ, and removes a stale socket only after a failed connect to it. `gatewayd` reaches it through `SupplementaryGroups=gateway-plugin`.
- **Limits.** `max_in_flight`, `max_request_bytes` and `max_response_bytes` in `/etc/gateway-plugin/server.json` use the gateway's bounds and should equal the `plugin_servers[]` values. A call is bounded by the smallest of the request's `remaining_timeout_ms`, the gRPC deadline and one second; on expiry the handler is cancelled and the answer is `DEADLINE_EXCEEDED` (`plugin_timeout`). A handler error, a wrong return type or an answer over `max_response_bytes` is `INTERNAL` (`plugin_failed`, counted by the circuit).
- **Watchdog.** The server pings systemd every 3 s from its event loop and the unit has `WatchdogSec=10`: a plugin that blocks the loop stops the pings and systemd kills and restarts the server. Every call on that server times out meanwhile, so a CPU-heavy plugin is a fault of the plugin, not a load the server absorbs.
- **Hardening.** The unit drops all capabilities, makes the system read-only (`ProtectSystem=strict`), hides `/etc/gateway`, `/var/lib/gateway` and `/run/gateway` (`InaccessiblePaths`), allows only `AF_UNIX` and no IP traffic by default, and limits memory (512 MiB), tasks (64) and CPU (200%). A plugin that needs the network gets the drop-in in the runbook.
- **Trust.** Plugin code is trusted; the loader refuses links and files that are writable by group or others, but there is no sandbox. See the Known limitations below for what a plugin can still do.

````

(c) Append this bullet at the end of the `## Known limitations` list (after the line that begins `- The `plugin_call_seconds{plugin}` series`):

```markdown
- The plugin server (C4c) runs every plugin on one event loop in one process. A plugin that blocks the loop stalls all calls to that server until the watchdog kills and restarts it (up to about 10 s); a worker-process pool that isolates this is a later milestone (C4e). Plugins are loaded once at start and are not reloaded: a change needs `systemctl restart gateway-plugin`. The installer needs `python3` 3.12 or newer and, unless a wheelhouse is configured, network access to the package index; a managed node cannot use `--with-python-plugins` until C4d.
```

- [ ] **Step 2: `README.md`**

(a) In the Python plugin servers row, replace the sentence

`The plugin server and SDK packages are C4c, the managed profile is C4d: a managed snapshot with `plugin_servers` is NACKed `PLUGIN_MANAGED_UNSUPPORTED` until then. See [Python plugins](docs/OPERATIONS.md)`

with

`The plugin server and SDK (C4c) ship in the release and install with `deploy/vm/install.sh --with-python-plugins` (hardened systemd unit, runbook: [Python plugins](docs/runbooks/python-plugins.md)); the managed profile is C4d: a managed snapshot with `plugin_servers` is NACKed `PLUGIN_MANAGED_UNSUPPORTED` until then. See [Python plugins](docs/OPERATIONS.md)`

and replace the status cell `Implemented (C4b); server and SDK (C4c) and managed profile (C4d) not yet` with `Implemented (C4b client, C4c server and SDK); managed profile (C4d) not yet`.

(b) In the repository layout table, add this row directly after the `python/control-plane/` row:

```markdown
| `python/plugin-server/` | `gateway-plugin-server`: the optional Python plugin server (`gateway_plugin_server`) and the plugin SDK (`gateway_plugin_sdk`), run by `gateway-plugin.service` |
```

(c) Replace the row `` `plugins/lua/` | Example Lua plugin bundles (`add-header`) `` with:

```markdown
| `plugins/lua/`, `plugins/python/` | Example Lua plugin bundles (`add-header`) and reference Python plugins (`add-header`, `tier`) |
```

- [ ] **Step 3: `docs/PROJECT_STRUCTURE.md`**

(a) Replace the `plugin-server` line in the tree:

```text
│   └── plugin-server/{pyproject.toml,requirements.lock,requirements-dev.lock,src/{gateway_plugin_sdk/,gateway_plugin_server/},scripts/gen_proto.sh,tests/,README.md}  # C4a: kontrak; C4c: server, SDK, loader, limits, watchdog
```

(b) After the line `│   ├── config/lua-plugin-v1.schema.json` add `│   ├── config/python-plugin-v1.schema.json`.

(c) Replace the line `├── plugins/lua/add-header/{manifest.json,plugin.lua}` with:

```text
├── plugins/lua/add-header/{manifest.json,plugin.lua}
├── plugins/python/{add-header,tier}/{manifest.json,plugin.py}  # C4c: plugin referensi
```

(d) Replace the `deploy/vm` line with:

```text
├── deploy/vm/{gatewayd.service,gatewayd-managed.service,gateway-plugin.service,gatewayd.service.d/python-plugins.conf,plugin-server.json,install.sh,uninstall.sh}  # gatewayd-managed.service: C3; gateway-plugin.service dan drop-in: C4c (install.sh --with-python-plugins)
```

(e) After the `tests/integration/{plugin_servers.py,...}` line add:

```text
├── tests/integration/{real_plugin_server.py,test_real_plugin_server.py,test_python_plugin_real.py,python_plugins/chaos/}  # C4c: server nyata sebagai subprocess dan skenario E2E-nya
├── deploy/tests/{install-managed-dryrun.sh,plugin-smoke.sh}  # plugin-smoke.sh: uji host Linux untuk plugin server (C4c)
```

(f) In the table, replace the `Plugin server` row with:

```markdown
| Plugin server | `python/plugin-server/pyproject.toml`, `python/plugin-server/src/gateway_plugin_server/{main,config,limits,schema,manifest,loader,uds,server,watchdog}.py`, `python/plugin-server/src/gateway_plugin_sdk/{types,hook}.py`, `contracts/config/python-plugin-v1.schema.json` | Runtime plugin terpisah (C4c), tanpa DB/admin credential; satu proses, satu event loop; plugin dimuat sekali saat start |
```

(g) In the `Linux packaging` row, replace `deploy/vm/{gatewayd.service,gatewayd-managed.service,install.sh,uninstall.sh}` with `deploy/vm/{gatewayd.service,gatewayd-managed.service,gateway-plugin.service,gatewayd.service.d/python-plugins.conf,plugin-server.json,install.sh,uninstall.sh}` and append to the last cell: `; opsi `--with-python-plugins` memasang plugin server dan hanya itu yang dihapus `uninstall.sh` (C4c, `docs/runbooks/python-plugins.md`)`.

- [ ] **Step 4: `docs/IMPLEMENTATION_PLAN.md`** (C4 section)

(a) In the paragraph that begins `**Dekomposisi`, after the sentence that ends `sampai C4d.` add: ` C4c (plugin server, SDK, loader, limits, watchdog, unit systemd, `install.sh --with-python-plugins`, runbook, E2E dengan server nyata) ditulis menurut `docs/design/plans/2026-12-21-python-plugin-c4c.md`; C4d (integrasi managed, `PATH_NOT_ALLOWED`, profil latensi) dan C4e (pool worker) belum.`

(b) Replace the two unchecked boxes and note the state honestly:

```markdown
- [ ] Plugin process tidak mendapat CP credential: user `gateway-plugin` terpisah, unit ber-hardening (`InaccessiblePaths`, tanpa capability, `AF_UNIX` saja) dan test batas credential (`python/plugin-server/tests/test_linux_boundary.py`, `deploy/tests/plugin-smoke.sh`) ada pada C4c; centang setelah kedua test itu lulus di runner atau VM Linux (lokal macOS hanya melewati).
- [x] Uji fail-open hanya untuk optional enrichment; default fail-closed; CPU-heavy process termination terdokumentasi (`docs/runbooks/python-plugins.md`: watchdog 10 s membunuh dan me-restart server yang loop-nya terblokir).
```

Leave the last box (p95/p99 profile and the final breakpoint) unchecked: it belongs to C4d.

- [ ] **Step 5: `docs/ACCEPTANCE_MATRIX.md`**

Replace the FR-19 row with:

```markdown
| FR-19 | C4 | UDS, deadline/cancel, bounded queue, process crash dan fail-open restrictions. Bukti: klien (C4b) `crates/gateway-runtime/tests/python_plugin.rs` dan `tests/integration/test_python_plugin.py` dengan fake server; server nyata (C4c) `python/plugin-server/tests/`, `tests/integration/test_python_plugin_real.py`, `python/plugin-server/tests/test_linux_boundary.py` dan `deploy/tests/plugin-smoke.sh` (dua yang terakhir butuh Linux). Profil latensi, soak dan managed menunggu C4d: bukti belum lengkap |
```

- [ ] **Step 6: `docs/DOCUMENTATION_CHANGELOG.md`**

Insert directly under the title (above the `## U3-managed, bagian a` entry):

```markdown
## C4c — 21 Desember 2026

- Plugin server Python (C4c): paket `python/plugin-server` kini berisi server gRPC (`gateway_plugin_server`: konfigurasi, limits, loader dengan validasi manifest, socket Unix 0660 yang diverifikasi, `Describe` dan `Execute`, watchdog `sd_notify`) dan SDK `gateway_plugin_sdk` (`Request`, `Continue`, `Reject`, `Mutation`, `@before_upstream`). Handler wajib `async`; plugin dimuat sekali saat start dan ditolak bila berupa symlink atau dapat ditulis grup/others.
- Kontrak baru `contracts/config/python-plugin-v1.schema.json`; plugin referensi `plugins/python/{add-header,tier}`.
- Packaging: unit `gateway-plugin.service` ber-hardening (`Type=notify`, `WatchdogSec=10`, tanpa capability, `AF_UNIX` saja), drop-in `gatewayd.service.d/python-plugins.conf`, opsi `install.sh --with-python-plugins` (venv per rilis dari lock ber-hash, pemeriksaan plugin sebelum `current` berpindah), `uninstall.sh` yang hanya menghapus yang dipasangnya, dan runbook `docs/runbooks/python-plugins.md`. Node managed menolak opsi ini sampai C4d.
- Test: `tests/integration/test_python_plugin_real.py` menjalankan skenario C4b terhadap server nyata (fault 10 dan 11 hanya di Linux root), `deploy/tests/plugin-smoke.sh` menguji instalasi di host Linux, dan CI (`plugin-server.yml`, `rust.yml`, `package.yml`) diperluas.
- Diselaraskan: OPERATIONS, README, PROJECT_STRUCTURE, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX (FR-19, bukti belum lengkap sampai C4d), README `examples/standalone`, ADR-020.

```

- [ ] **Step 7: `docs/adr/DECISIONS.md`**

Append at the end of the file:

```markdown

## ADR-020 — plugin server Python: satu proses systemd, handler async, gagal cepat

**Context:** spec C4 (`docs/design/specs/2026-12-16-python-plugin-c4-design.md`) menetapkan plugin Python sebagai proses terpisah dan opsional. C4c harus memilih model proses, cara menghentikan plugin yang menahan CPU, dan perilaku saat plugin tidak dapat dimuat.

**Decision:** satu proses Python di bawah systemd (`gateway-plugin.service`, `Type=notify`) dengan satu event loop `grpc.aio`; handler wajib `async def` dan `@before_upstream` menolak fungsi biasa (D6). Plugin yang memblokir loop menghentikan ping `WATCHDOG=1` dan systemd (`WatchdogSec=10`) mematikan dan me-restart proses (D3); tidak ada pool worker pada C4c. Plugin dimuat sekali saat start dari file tepercaya (bukan symlink, tidak dapat ditulis grup/others); plugin yang tidak dapat dimuat membuat server keluar dengan status 78 dan unit tidak me-restart pada status itu (`RestartPreventExitStatus=78`). `gatewayd` tidak pernah memulai atau menghentikan server (`Wants=`, bukan `Requires=`).

**Alternatives:** thread atau pool proses per panggilan menambah kompleksitas dan memori sebelum ada ukuran beban (C4e); melewati plugin yang rusak dan tetap berjalan menyembunyikan konfigurasi yang salah di balik `failure_mode: open`; sandbox dalam proses tidak memberi jaminan nyata di Python.

**Consequences:** satu plugin yang menahan CPU menghentikan semua panggilan ke server itu sampai watchdog memulai ulang (sekitar 10 detik); isolasi antarplugin hanya lewat user, unit dan batas sumber daya, bukan sandbox; perubahan plugin memerlukan `systemctl restart gateway-plugin`. Dokumen desain teknis (§12, §17) dan baris tabel E1 diperbarui bersama C4d.
```

- [ ] **Step 8: Check the documents**

```bash
git diff --stat
grep -rn "/Users/" README.md docs/OPERATIONS.md docs/runbooks python/plugin-server/README.md || echo "no local paths"
```

Expected: only documentation files changed in this task and `no local paths`. Read the changed README row and the OPERATIONS section once in a rendered view: the four-backtick block in Step 1(b) must end up as ordinary markdown in the file (the fence lines themselves are not inserted).

- [ ] **Step 9: Commit**

```bash
git add README.md docs/OPERATIONS.md docs/PROJECT_STRUCTURE.md docs/IMPLEMENTATION_PLAN.md docs/ACCEPTANCE_MATRIX.md docs/DOCUMENTATION_CHANGELOG.md docs/adr/DECISIONS.md
git commit -m "docs: describe the Python plugin server, its install and its decision record"
```

---

## Final check before the branch is offered for review

```bash
cd python/plugin-server && .venv/bin/python -m pytest -q          # 120 passed, 2 skipped (without Linux root)
cd ../.. && bash -n deploy/vm/install.sh deploy/vm/uninstall.sh deploy/package.sh deploy/tests/plugin-smoke.sh
deploy/tests/install-managed-dryrun.sh
.venv-e2e/bin/python -m pytest -q tests/integration/test_real_plugin_server.py tests/integration/test_python_plugin_real.py
git log --oneline 9681adf..HEAD
git status --short
```

Expected: the numbers in the comments, a dry-run test that ends without `FAIL`, `22 passed, 1 skipped` for the two end-to-end files (4 and 18 passed, 1 skipped), the sixteen task commits, and a clean tree. Then run, on a Linux host as root, `sudo -E env ZAAF_REQUIRE_LINUX_BOUNDARY=1 python/plugin-server/.venv/bin/python -m pytest -q python/plugin-server/tests/test_linux_boundary.py` and `deploy/tests/plugin-smoke.sh <tarball>` (Task 13), and record both results in the pull request. Nothing in this plan pushes or merges; that is the owner's step.

## Spec conflicts and decisions for the owner

Each item says what the plan does by default and what I recommend. Nothing here was decided silently; the defaults are the cheapest to change before execution.

1. **Describe size limit (spec 9.2 versus the merged client).** The spec bounds answers by `max_response_bytes`, but the C4b client reads `Describe` under its own fixed 1 MiB limit (`MAX_DESCRIBE_BYTES`). The plan limits `Describe` to 1 MiB (the server refuses to start above it) and `Execute` answers to `max_response_bytes`. Recommendation: keep; amend spec 9.2 with C4d.
2. **Fail fast on a plugin that does not load (O1).** The spec does not say. Default: exit 78 and no restart, `install.sh` checks first. Alternative: skip the bad plugin and run. Recommendation: fail fast; a skipped plugin hides itself behind `failure_mode: open`.
3. **`RestartPreventExitStatus=78` is not in spec 5.3.** Added so a bad configuration does not burn the start limit. Recommendation: keep.
4. **Single-file plugins, loaded once, no hot reload (O2).** The spec says the loader loads `manifest.json` and `plugin.py` at start; it is silent on sibling imports and on reload. Default: one module, no siblings, restart to change. Recommendation: keep for C4c; revisit with C4e.
5. **Group-writable files are refused (O3).** Hosts with `umask 002` (some distributions give each user a private group) produce group-writable checkouts. Recommendation: keep the strict rule and say so in the runbook; relaxing it later is easy, tightening is not.
6. **Manifest `limits` and `entrypoint`.** The spec's manifest list has no `limits`; the Lua manifest keeps `entrypoint`. The plan follows the Lua shape (with `entrypoint`, without `limits`). Recommendation: keep.
7. **Both reference plugins (O4).** The spec names `add-header`; the C4a example also binds `tier`, so shipping only one would leave the example unusable. Recommendation: ship both.
8. **Handler exceptions map to `INTERNAL`, which the circuit counts.** A buggy plugin therefore opens its own circuit, which is the safer behaviour for a plugin that fails every call. Alternative: `UNKNOWN` (also counted) or a non-counted status. Recommendation: keep.
9. **Watchdog thresholds are derived from `WATCHDOG_USEC`.** Ping interval is 0.3 of it (3 s for `WatchdogSec=10`) and the stall latch is 0.5 of it (5 s, as the spec says). Once latched, the server does not resume pinging, so the kill does not depend on the loop recovering. Recommendation: keep.
10. **`ConfigurationDirectory` ownership.** Spec 5.4 says plugin config is readable by the plugin user only. The installer creates `/etc/gateway-plugin` as `root:gateway-plugin` 0750 and `server.json` 0640, so the plugin user can read but not change it. Recommendation: keep (a compromised plugin cannot rewrite its own limits).
11. **Install needs Python 3.12 or newer and the package index (O6).** Ubuntu 24.04 has 3.12; older hosts must use another route. Offline installs use `PIP_NO_INDEX` and `PIP_FIND_LINKS`. Recommendation: keep; consider shipping a wheelhouse in the tarball later (it adds per-architecture size).
12. **Seeded `plugin_dir` points into the release (`/opt/zaaf-gracia/current/plugins/python`).** Operators' own plugins must live elsewhere or an upgrade would not carry them. Recommendation: keep, documented in the runbook; a separate `/etc/gateway-plugin/plugins` could be the default instead.
13. **`--with-python-plugins` with `--managed` is refused (O7).** Reason: C4d owns the managed path rules. Recommendation: keep.
14. **`MemoryDenyWriteExecute=yes` is not in the unit.** The spec says to try it; it cannot be proven without a Linux host with the pinned `grpcio`. Task 13 gives the lab procedure; the owner decides afterwards.
15. **CI Python versions (O5).** The runner's 3.12 only, because no pinned `setup-python` revision is available and none was invented. Recommendation: the owner supplies a reviewed pin if 3.14 and 3.15 coverage in CI is wanted.
16. **The privileged CI step.** It uses `sudo` and `chmod o+x "$HOME"` on the hosted runner. If hosted runners stay blocked by billing, this evidence is produced only on a lab VM. Recommendation: accept; record the lab result.
17. **The boundary canary is `root:root` 0640, not `root:gateway`.** A runner has no `gateway` user. The unprivileged user is in neither the owner nor the group class either way. Recommendation: keep; `plugin-smoke.sh` checks the real `gateway` ownership on an installed host.
18. **Two lock files.** `requirements.lock` (runtime, what `install.sh` installs) and `requirements-dev.lock` (tests and codegen). The C4a spec text mentions one pinned set. Recommendation: keep two, so a host never installs `grpcio-tools` or `pytest`.
19. **Version bump 0.2.0 to 0.3.0** of `gateway-plugin-server`. Recommendation: keep; the version is reported by `Describe`.
20. **A manual lock-drift check was dropped.** `uv` is not pinned in CI, so a "lock is current" step would drift with the tool. Recommendation: regenerate by hand with the commands in Task 1 whenever a dependency changes; add a pinned-tool check later.
21. **FR-19 evidence stays partial until C4d.** The matrix row now cites C4c evidence and says the latency profile, soak and managed tests are missing. Recommendation: keep it honest; do not tick the final C4 box in IMPLEMENTATION_PLAN.
22. **Technical design sections 12 and 17 and the E1 table row** (named in spec 22) are not edited in C4c, because they describe the managed integration. An ADR (ADR-020) is written now instead. Recommendation: update them in C4d.
23. **The socket path must match the gateway.** The server config has no server id (spec 14), so `socket_path` in `server.json` and in the `plugin_servers` entry must be kept equal by hand. Recommendation: keep; `gatewayd check --probe-plugins` catches a mismatch.
24. **Spec 5.2 says the plugin user is not in group `gateway`;** the installer therefore never adds it, and a host test checks it. Operators who add it by hand defeat the boundary; the runbook says so.
