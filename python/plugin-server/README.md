# gateway-plugin-server

Optional external Python plugins for ZAAF Gracia (milestone C4, spec `docs/design/specs/2026-12-16-python-plugin-c4-design.md`). A plugin runs in this separate, local process; `gatewayd` calls it over a Unix domain socket at one point of the request path (before the upstream is chosen) and never starts it. Operations are in [docs/runbooks/python-plugins.md](../../docs/runbooks/python-plugins.md).

Two import names:

- `gateway_plugin_sdk` is what a plugin author imports.
- `gateway_plugin_server` is the process (`python -m gateway_plugin_server.main`, also installed as `gateway-plugin-server`).

Status: C4d. The server, the loader, the limits, the watchdog, the SDK, the hardened systemd unit and the installer option exist, for a standalone node and for a managed node (see `docs/runbooks/python-plugins.md`, section 8). The worker-process pool (C4e) does not.

## Writing a plugin

```python
from gateway_plugin_sdk import Continue, Mutation, Reject, Request, before_upstream


@before_upstream
async def handle(request: Request) -> Continue | Reject:
    tier = request.headers.first("x-api-key-id")
    return Continue([Mutation.set("x-tier", request.config["default_tier"])])
```

- `Request` is frozen: `method`, `path` (no query), `route_id`, `request_id`, `headers` and `config`. `headers` is a read-only, case-insensitive multi-map that holds only the headers the route binding lists in `input_headers`; `headers.first(name, default)` returns the first value. `config` is the binding's `config` object, already checked against the plugin's `config_schema`, and read-only all the way down.
- `Continue(mutations)` with `Mutation.set(name, *values)`, `Mutation.append(name, *values)` and `Mutation.remove(name)`. At most 32 mutations and 16 KiB of header names and values in one `Continue`. The gateway accepts only headers named in the binding's `owned_headers`.
- `Reject(status, body, headers)` is accepted only when the binding has `allow_reject`: status 400 to 499, body at most 4096 bytes, at most 8 headers (`content-type` with `text/plain; charset=utf-8`, `application/json` or `application/problem+json`; `retry-after`; `www-authenticate`). The class checks these bounds when it is built.
- `@before_upstream` refuses a plain function: the handler must be `async def`. Never block the event loop and never swallow `asyncio.CancelledError`.

A plugin directory holds `manifest.json` (contract: `contracts/config/python-plugin-v1.schema.json`) and `plugin.py`, owned by root and not writable by group or others. Reference plugins are in `plugins/python/{add-header,tier}`.

## Server configuration

`/etc/gateway-plugin/server.json`: `socket_path` (absolute, at most 100 bytes), `plugin_dir` (absolute), `max_in_flight` (1 to 1024, default 64), `max_request_bytes` (1024 to 1048576, default 32768), `max_response_bytes` (256 to 1048576, default 16384). Unknown and duplicate keys are refused.

Command line: `--config PATH`, `--check` (load the configuration and the plugins, print `ok: ...` and exit), `--plugin-dir PATH` (override `plugin_dir`; the installer checks a release before it becomes current).

Exit codes: 0 after a normal stop or a successful check; 78 when the configuration or a plugin is unusable, or the socket directory is unusable (wrong owner or mode, missing, not a directory); systemd does not restart on 78. 1 when a live server holds the socket, or the socket probe, bind or server start fails; systemd restarts on 1. 130 for an interrupt during start-up.

## What the server enforces

- The socket directory is a real directory owned by the server's user that neither its group nor others can write. The socket is created under `umask 0117` (mode 0660) and verified with `lstat` (a socket, mode 0660, owned by the server's user); a stale socket is removed only after a failed connect to it, and a live one is never taken over.
- The plugin tree (`plugin_dir`, each plugin directory, `manifest.json`, `plugin.py`) is owned by root (or the server's user), is not a link and is not writable by its group or others; anything else stops the start. One plugin that fails to load stops the whole server, and the load error names the exception class and the line in `plugin.py`, never the plugin's exception text.
- `Describe` answers from the loaded manifests. The server refuses to start when the answer would exceed the gateway's 1 MiB read limit. `Describe` counts toward `max_in_flight` like `Execute`.
- `Execute` runs the handler under a budget: the smallest of `remaining_timeout_ms`, the time left on the gRPC deadline and 1 second. When it runs out the call is cancelled and answered `DEADLINE_EXCEEDED`.
- Status mapping: `INTERNAL` for a handler exception or a wrong return type; `OUT_OF_RANGE` for an answer over `max_response_bytes`; `NOT_FOUND` for an unknown plugin; `INVALID_ARGUMENT` for a request it cannot decode; `RESOURCE_EXHAUSTED` from the transport when `max_in_flight` or `max_request_bytes` is exceeded.
- The log has the plugin id, exception class names and traceback frames, never an exception message, a header value or a configuration value.
- The event loop pings systemd (`WATCHDOG=1`, every 3 s with `WatchdogSec=10`). A stalled loop stops the pings. A failing notification to systemd is logged once as `notify_failed message=<kind> reason=<ExceptionClass>`.

## Development

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-dev.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python -m pytest -q
```

`requirements.lock` (what a host installs) and `requirements-dev.lock` (also `grpcio-tools` and `pytest`) are produced by `uv pip compile --universal --python-version 3.12 --generate-hashes --exclude-newer 2026-11-30`; the exact commands are in the header of each file. Regenerate the wire contract after changing `plugin.proto` (needs the dev environment):

```sh
scripts/gen_proto.sh .venv/bin/python
.venv/bin/python -m pytest -q
```

The credential-boundary test (`tests/test_linux_boundary.py`) needs Linux and root; run it as `sudo -E ZAAF_REQUIRE_LINUX_BOUNDARY=1 .venv/bin/python -m pytest -q tests/test_linux_boundary.py`.
