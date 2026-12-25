# Runbook: Python plugin server

The Python plugin server is optional. It is a separate process, started by systemd, that runs plugins you write with a small SDK. `gatewayd` calls it over a Unix socket at one point of the request path (before the upstream is chosen), sees only the request headers the route lists, and may add, change or remove only the headers the route says the plugin owns. The gateway process never starts, stops or restarts the plugin server; only systemd does. `gatewayd.service` has `Wants=` and `After=` on the plugin unit, not `Requires=`, so a plugin server that fails does not stop `gatewayd`. If the server is down, the route's `failure_mode` decides what happens (`closed`: the request is answered 503 or 500; `open`: the request goes on without the plugin's headers).

Targeted: Ubuntu 24.04 LTS with systemd and `python3` 3.12 or newer with the `venv` module (`sudo apt-get install python3-venv`), amd64 or arm64. A managed node uses the same server (section 8).

The gateway side of the protocol (limits, socket checks, circuit breaker, events, metrics) is described in [OPERATIONS.md](../OPERATIONS.md). This page covers the plugin server.

## 1. Install

Install from the release tarball as for the plain gateway ([vm.md](vm.md)), with one more option:

```bash
sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/install.sh --with-python-plugins
```

What it does on top of the normal install:

- creates the system user and group `gateway-plugin` (no login, no home);
- builds a virtualenv for the release at `/opt/zaaf-gracia/releases/<version>/python/venv` from the hash-checked `python/plugin-server/requirements.lock` (`grpcio`, `protobuf`, `setuptools`, `typing-extensions`) and installs the server into it. This needs network access to the package index, or a wheelhouse of binary wheels: set `PIP_NO_INDEX=1` and `PIP_FIND_LINKS=/path/to/wheels` and keep them for `sudo` (`sudo --preserve-env=PIP_NO_INDEX,PIP_FIND_LINKS ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/install.sh --with-python-plugins`);
- creates `/etc/gateway-plugin` (0750 `root:gateway-plugin`) and seeds `/etc/gateway-plugin/server.json` (0640 `root:gateway-plugin`) if it does not exist;
- runs the server's `--check` as `gateway-plugin` against the new release (its bundled plugins, with your `server.json`) before `current` moves: a configuration or plugin that fails to load stops the install and leaves `current` and the running services untouched. Plugins in a directory of your own are not part of that check; they are checked when the unit starts (see section 4 to check them earlier);
- installs `gateway-plugin.service` and a drop-in for `gatewayd.service` (`/etc/systemd/system/gatewayd.service.d/python-plugins.conf`: `SupplementaryGroups=gateway-plugin`, `After=` and `Wants=gateway-plugin.service`);
- enables the plugin unit and restarts it before `gatewayd` (`--no-start` skips the restarts).

Running the installer again for a newer release keeps the plugin configuration, builds the new virtualenv and restarts both units. Once `gateway-plugin.service` exists, an upgrade refreshes it even without the option.

With `--managed` the installer does the same for a managed node, but installs the drop-in for `gatewayd-managed.service` (`/etc/systemd/system/gatewayd-managed.service.d/python-plugins.conf`, the same three settings) and never touches `gatewayd.service`; it does not write the bootstrap file. Section 8 lists what the operator adds.

The installer refuses, before it changes anything:

| Exit | Cause |
|---|---|
| 3 | `python3` older than 3.12 or without `venv`/`ensurepip`; a `python3` under `/root`, `/home` or `/run/user` (the unit cannot read it), or one the user `gateway-plugin` cannot run; an existing `gateway-plugin` user that is in group `gateway`; a tarball without the Python plugin server files |
| 4 | the release is the running one (`current` points at it) and its plugin tree, Python lock, server sources or `python3` version differ from what is installed |

Exit 4 means a same-version rerun that would rebuild the release the plugin server is running from. The running release is never rebuilt in place (the server would lose its interpreter). Bump `VERSION` and install the new release, or, if you must reuse the version, stop both units, remove `/opt/zaaf-gracia/releases/<version>` and run the installer again. Nothing was changed when it exits 4.

Check: `systemctl status gateway-plugin` shows `active (running)`; `journalctl -u gateway-plugin` has no error lines; `ls -l /run/gateway-plugin` shows the socket `srw-rw---- gateway-plugin gateway-plugin`.

## 2. Configure

The server reads `/etc/gateway-plugin/server.json`. Unknown keys are refused, and so is a duplicate key.

| Key | Default | Bounds | Meaning |
|---|---|---|---|
| `socket_path` | none (required) | absolute, at most 100 bytes | The Unix socket the server creates. It must be the `socket_path` of the `plugin_servers` entry in `gateway.json`; the server has no server id and does not read the gateway configuration. Keep it inside `/run/gateway-plugin`: the unit makes the rest of the file system read-only, and the server refuses a socket directory that is not owned by `gateway-plugin` or is writable by its group or others. |
| `plugin_dir` | none (required) | absolute | Directory with one sub-directory per plugin. The seeded file points at the release's `plugins/python` (`add-header` and `tier`) through the `current` link. Put your own plugins in a directory of your own, so an upgrade does not replace them. |
| `max_in_flight` | 64 | 1 to 1024 | Calls handled at once. More are refused with `RESOURCE_EXHAUSTED` (the gateway counts them as `plugin_overloaded`). `Describe` calls (the gateway's handshake and circuit probes) count toward this limit like any other call. Keep it at the gateway's value for the server. |
| `max_request_bytes` | 32768 | 1024 to 1048576 | Largest request the server accepts. A larger one is refused with `RESOURCE_EXHAUSTED`. |
| `max_response_bytes` | 16384 | 256 to 1048576 | Largest answer a plugin may return; a larger one is an error (`OUT_OF_RANGE`, which the gateway reports as `plugin_failed` and does not count toward its circuit). |

The gateway side (see `examples/standalone/gateway-python.json`): a `plugin_servers` entry whose `socket_path` equals the one above, and a `plugins` entry with `"kind": "python"`, `"server"` (the entry's `id`), `"plugin"` (the plugin directory name), `owned_headers`, optional `input_headers`, `config`, `deadline_ms` (at most 1000) and `failure_mode`. Set `peer_uid` on the `plugin_servers` entry to the numeric id of `gateway-plugin` (`id -u gateway-plugin`): without it the gateway accepts a peer that owns the socket file but does not check who owns the directory. Check the result before a reload:

```bash
sudo -u gateway /opt/zaaf-gracia/current/gatewayd check --config /etc/gateway/gateway.json --probe-plugins
```

Exit 0 means every plugin server answered the handshake and offers the plugins the routes bind; 3 is `PLUGIN_UNAVAILABLE` (not reachable, wrong permissions, wrong owner); 1 is `PLUGIN_INVALID` (a plugin missing or its configuration rejected). A server that only fail-open entries bind and that fails the probe is listed as unverified and does not fail the check.

Restart the plugin server after you change `server.json` or a plugin: `sudo systemctl restart gateway-plugin`. Plugins are loaded once at start and are not reloaded while it runs. A reload of `gatewayd` does not touch the plugin server; its connection and circuit state carry over when the server definition did not change.

### Limits that matter to the operator

- `max_in_flight` bounds all calls at once, `Describe` included. The gateway's own queue sits in front of it (`queue_capacity`, `queue_timeout_ms` on the `plugin_servers` entry); see [OPERATIONS.md](../OPERATIONS.md).
- The server never lets a handler run longer than one second, whatever the route asks. The budget of a call is the smallest of the gateway's `remaining_timeout_ms`, the time left on the call's deadline and 1 s; when it runs out the handler is cancelled and the call is answered `DEADLINE_EXCEEDED`.
- `Describe` lists every plugin with its `config_schema`. The server refuses to start when that answer would exceed the 1 MiB the gateway reads.
- The unit limits the process to `MemoryMax=512M`, `TasksMax=64`, `CPUQuota=200%` and `LimitNOFILE=4096`.

## 3. Write a plugin

A plugin is a directory `<plugin_dir>/<name>/` (`name`: lowercase letters, digits and `-`, starting with a letter) with two files. The whole plugin tree must be owned by root and must not be writable by its group or by others: `plugin_dir`, each plugin directory, `manifest.json` and `plugin.py`. The loader refuses a symbolic link, anything that is not a plain file or directory, an owner other than root (or the server user) and any group or other write bit, and the server then does not start. `/etc/gateway-plugin` itself is 0750 `root:gateway-plugin` and stays that way. `plugin_dir` may hold plugin directories only; a stray file (a `README`, `lost+found`) stops the start, a name starting with a dot is skipped.

```bash
sudo install -d -m 0755 -o root -g root /etc/gateway-plugin/plugins/my-plugin
sudo install -m 0644 -o root -g root manifest.json plugin.py /etc/gateway-plugin/plugins/my-plugin/
```

(then set `plugin_dir` to `/etc/gateway-plugin/plugins`).

- `manifest.json`: `id` (equal to the directory name), `version` (`1.2.3` form), `sdk_version` (`gateway.python/v1`), `entrypoint` (`plugin.py`), `hooks` (`["before_upstream"]`), `capabilities` (`["request.headers.write"]`) and `config_schema` (a JSON Schema using the same small subset as Lua plugins: `type`, `properties`, `required`, `additionalProperties` (true or false), `items`, `enum`, `minLength`, `maxLength`, `minItems`, `maxItems`, `minimum`, `maximum`, and the notes `title`, `description`, `$comment`; at most 16 levels deep; `pattern`, `const` and `$ref` are not accepted). The contract is `contracts/config/python-plugin-v1.schema.json`. The gateway checks each binding's `config` against `config_schema` at start and reload.
- `plugin.py`: one `async def` decorated with `@before_upstream`, and no other handler. A plain `def` is refused at start. The file is one module (at most 1 MiB); it cannot import its siblings. Libraries must be in the server's virtualenv.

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
- An exception in a handler or a wrong return type is answered `INTERNAL`, which the gateway counts as a plugin failure for its circuit breaker. An answer over `max_response_bytes` is answered `OUT_OF_RANGE` (a failed call, not counted by the circuit). The log line carries the plugin id, exception class names and the file, line and function of the traceback frames; never the exception text, a header value or the plugin configuration.

### When a plugin does not load

The server logs one line and exits 78. A plugin that fails while it is loaded shows the exception class and the line in `plugin.py`, never the plugin's own exception text, for example:

```
ERROR gateway_plugin_server plugin_error plugin 'tier': plugin.py failed to load (ValueError at line 12)
```

The texts shown are the module name of an `ImportError`, the message and line of a `SyntaxError` (both cut to printable ASCII; plugin code is trusted, and a plugin that builds such a message from its own data would show that data), and the SDK's own message when the handler is not an `async def` (`HandlerError: a before_upstream handler must be an `async def` ...`). To see more, run the plugin's top level code yourself on a development machine. Ownership and mode problems say so (`the plugin tree must be owned by root ... and must not be writable by its group or by others`).

## 4. Operate

- Logs: `journalctl -u gateway-plugin`. The server logs start (`plugin_loaded`, `listening`), the reason it exits, `handler_error`, `handler_deadline`, `bad_answer` and `answer_too_large` per failed call, and `loop_stalled`. It never logs a header, a body or a plugin configuration. If sending a notification to systemd fails, the server logs `notify_failed message=<kind> reason=<ExceptionClass>` once and does not repeat it.
- State from the gateway: `gatewayd status --output json` (`python_plugins`: `state`, `circuit`, `in_flight`, `queue_depth`, `last_error_code`), for example `sudo -u gateway /opt/zaaf-gracia/current/gatewayd status --socket /run/gateway/admin.sock --output json`; and the metrics `gatewayd_plugin_server_up`, `gatewayd_plugin_circuit_state`, `gatewayd_plugin_failures_total`, `gatewayd_plugin_call_seconds`.
- Check a configuration and the plugins without starting a server: `sudo -u gateway-plugin /opt/zaaf-gracia/current/python/venv/bin/python -I -m gateway_plugin_server.main --check --config /etc/gateway-plugin/server.json`. It prints `ok: <n> plugin(s): <names>` and exits 0, or logs the reason and exits 78. Add `--plugin-dir PATH` to check another plugin directory (for example one you are about to switch to) with the same configuration.
- Stop: `systemctl stop gateway-plugin` drains running calls for at most 2 s, removes the socket and exits. Routes bound to it then fail as their `failure_mode` says. The directory `/run/gateway-plugin` stays until reboot (`RuntimeDirectoryPreserve=yes`), so a managed node that lists it in `files.allowed_roots` still passes `gatewayd check --managed`.
- Upgrade and rollback: the unit runs the interpreter at `/opt/zaaf-gracia/current/python/venv`, so after switching `current` to an older release (see [rollback.md](rollback.md)) also run `sudo systemctl restart gateway-plugin`; the older release must have been installed with `--with-python-plugins`, or the plugin server cannot start.

### Exit codes of the server

| Code | Meaning | systemd |
|---|---|---|
| 0 | clean stop, or a good `--check` | not restarted |
| 78 | unusable configuration (`configuration_error`), a plugin that does not load (`plugin_error`, `startup_error`), or an unusable socket directory (`socket_error`: missing, not a plain directory, a link, owned by another user, writable by group or others) | not restarted (`RestartPreventExitStatus=78`) |
| 1 | a live server already holds the socket, the socket probe or bind failed, or the server could not start (`server_error`) | restarted, one second apart |
| 130 | interrupted before start-up finished | restarted |

### The server will not stay up

systemd restarts the server after a failure (`Restart=on-failure`, one second apart) and stops trying after 10 starts in 60 seconds (`start-limit-hit`). Exit status 78 of the main process is never restarted: read `journalctl -u gateway-plugin -n 50`, fix the file, then `sudo systemctl reset-failed gateway-plugin && sudo systemctl restart gateway-plugin`. The unit also runs `--check` before every start (`ExecStartPre`); a bad configuration found there is retried until the start limit is hit (about 10 seconds), then the unit stays failed with the same reset procedure. A server that was killed by the watchdog shows `watchdog` in `systemctl status`. A server that exits 1 with `socket_error another process is listening on socket_path` means another process (for example a copy started by hand) is listening on the socket; stop that process, the unit then starts on its next try.

### A plugin burns CPU or blocks

The server pings systemd every 3 seconds from its event loop, and the unit has `WatchdogSec=10`. A handler that blocks the loop stops the pings, so systemd kills the process and restarts it. Until then, every call on that server times out (the gateway counts `plugin_timeout`, opens its circuit after the configured failures and fails or bypasses as `failure_mode` says). The server also stops pinging by itself when it sees that the loop was away for more than five seconds (and logs `loop_stalled`), so a stall that ends before systemd reacts still ends in a restart. Fix the plugin; do not raise `WatchdogSec`. The unit limits the server to `CPUQuota=200%`, `MemoryMax=512M` and `TasksMax=64`.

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

then `sudo systemctl restart gateway-plugin`. Credentials the plugin needs come from systemd `LoadCredential=` in the same drop-in; they appear for the plugin user under `$CREDENTIALS_DIRECTORY`. Never put them in `gateway.json`, the plugin directory or `server.json`. The drop-in lives in `/etc/systemd/system/gateway-plugin.service.d/`; the installer never touches it and `uninstall.sh --purge` removes it.

## 6. Security notes

- The plugin user is not in group `gateway` and the unit makes `/etc/gateway` and `/var/lib/gateway` inaccessible (and `/run/gateway` when it exists at the start of the plugin server: the path is listed with a `-` prefix and the plugin unit usually starts before `gatewayd` creates it). The admin socket is protected by its mode and group (0660, group `gateway`, in a 0750 `gateway:gateway` directory) and by the plugin user not being in group `gateway`. The server has no credential of the gateway, the identity key or the control plane. Do not add `gateway-plugin` to the group `gateway` (the installer refuses an existing user that is in it), and do not run the server as root.
- `gatewayd` (on a managed node `gatewayd-managed`) joins group `gateway-plugin` to reach the socket (mode 0660, directory 0750). Anyone else in that group can talk to the server and read `/etc/gateway-plugin/server.json`: keep it to the gateway user.
- Plugin code is trusted code. There is no sandbox inside the server. A plugin can read what `gateway-plugin` can read and can use the network only if you open it (section 5). Review plugin code like any code that runs on the host. Keep the plugin tree root-owned and not writable by group or others, so the plugin user cannot rewrite its own code and a restart never loads code someone else could write.
- The gateway trusts the answer to be well-formed, not correct: a plugin with `allow_reject` can deny every request of its route, and a `failure_mode: open` entry is bypassed by making the plugin fail. An owned header a client sends is removed when the plugin did not answer, but the backend must still treat them as set by the gateway and never use one alone to authorize.
- `MemoryDenyWriteExecute=yes` is not in the unit. It is to be tried on a lab host with the pinned `grpcio` (add it with `systemctl edit`, restart, and call a plugin); keep it only if everything still works.

## 7. Uninstall

`sudo ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/uninstall.sh` (from the extracted tarball) removes the units and the drop-ins (for a managed node `gatewayd-managed.service` and its drop-in too) and keeps `/etc/gateway-plugin` and the user. `--purge` also removes `/etc/gateway-plugin`, the network drop-in, the user `gateway-plugin` and its group. A `gatewayd` configuration that still binds a Python plugin then fails its checks until you remove the binding. `uninstall.sh` also removes `/run/gateway-plugin`, and a managed bootstrap that is kept may still list it in `files.allowed_roots`: a later `install.sh --managed` without `--with-python-plugins` then stops at its bootstrap check (`check --managed` refuses a root that does not exist) before it installs anything. Remove the root from the bootstrap file, or reinstall with `--with-python-plugins`, which creates the directory.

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

Without it, a snapshot that names the plugin socket is refused with `PATH_NOT_ALLOWED` (pointer `/spec/plugin_servers/N/socket_path`); the default root is the directory of the bootstrap file. A root must exist when the node starts (`gatewayd check --managed` refuses a missing one). The installer creates `/run/gateway-plugin` (0750, `gateway-plugin:gateway-plugin`) before it checks the bootstrap file, so a bootstrap that lists the directory passes on a first install, after `--no-start` and after a reinstall; the plugin unit creates it again at every boot and keeps it when the server stops or fails to start, and the managed unit starts after the plugin unit. The one case it does not cover is a plugin unit that fails before systemd creates its runtime directory (for example exit status 217/USER after the user was removed, a removed unit file whose drop-in remains, or `start-limit-hit`): when the directory is missing, a bootstrap that lists the root makes `check --managed` fail and the node does not start. Fix or restart the plugin unit (after `systemctl reset-failed gateway-plugin` for `start-limit-hit`), or create the directory with the unit's owner and mode (`sudo install -d -m 0750 -o gateway-plugin -g gateway-plugin /run/gateway-plugin`), then start the node. The socket must also be the same path in the snapshot's `plugin_servers[].socket_path` and in `/etc/gateway-plugin/server.json` on each node.

**What the root authorizes.** `files.allowed_roots` is one list for every path a snapshot names: plugin sockets, `plugin_root`, listener certificate and key files and the upstream CA file. `/run/gateway-plugin` is owned by the plugin user (`gateway-plugin`, mode 0750), so a compromised plugin server can create files in it, and the node accepts every path inside a listed root that a publisher names. With the root listed, a publisher who also controls what is in that directory could name a `plugin_root`, a certificate or a CA file under it. Keep nothing in `/run/gateway-plugin` except the sockets, and do not let a snapshot name another path under it.

**Roll out in the right order.** Install the plugin server (and the plugins the snapshot binds) on every node before you publish a snapshot that names it. A node without the server answers `PLUGIN_UNAVAILABLE`, one whose server lacks the plugin or the hook answers `PLUGIN_INVALID`; both are permanent NACKs, so the rollout halts at the canary and the node keeps serving its previous snapshot. Fix the node and follow section 5 of the managed runbook. A fail-open binding does not NACK: the node starts with that route in bypass and logs `plugin_server_unverified`.

**Restart without the control plane.** A node that restarts while the control plane is down applies its cached snapshot, and that runs the same handshake. If the plugin server is not up at that moment the apply fails (`cache_apply_failed`, error code `PLUGIN_UNAVAILABLE`), the node stays up without a listener and keeps waiting; after the plugin server is back run `sudo systemctl reload gatewayd-managed` (SIGHUP) and the cache is applied. Starting the plugin server before the node (the drop-in orders it) avoids the wait. Nothing retries on its own, so watch for it: alert on readiness (`/health/ready` answering 503 with the reason `no_snapshot`) that lasts longer than five minutes after a node start, and answer it with `sudo systemctl reload gatewayd-managed` once the plugin server is up. The installer prints the same step when the plugin server fails to restart during an install.

**Later snapshots do not check the server again.** The handshake runs when a snapshot introduces a server or a Python entry that the active generation does not have, or changes an entry's plugin, config, server or failure mode. A later snapshot that leaves them unchanged (for example one that only changes a deadline) skips it and is ACKed even while the plugin server is down, and a fail-closed route then answers 503 until the server is back. An ACK therefore does not prove the plugin server is reachable now; watch `gatewayd_plugin_server_up` and the plugin servers in `/v1/status`.

**A rollout halted by a plugin NACK.** `PLUGIN_UNAVAILABLE` and `PLUGIN_INVALID` are permanent, so a plugin server that is restarted at the moment a snapshot is published can halt a rollout at the canary. A node that had no snapshot yet stays `no_snapshot` and serves nothing until it gets one. After the server is back, resume the rollout as section 5 of the managed runbook says; a node that still shows `no_snapshot` after that gets its snapshot on a new stream: `sudo systemctl reload gatewayd-managed`. Avoid publishing while a plugin server is being restarted.

**Independence.** A stale node (control plane unreachable for longer than the set's limit) answers 503 `config_stale` and calls no plugin. A control-plane outage does not change plugin calls, and a plugin server outage does not change the stream to the control plane or the node's readiness; the bound fail-closed routes answer 503 and the other routes serve. `/v1/status` and the node inventory show server ids and states only, never the socket path.
