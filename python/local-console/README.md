# ZAAF Gracia local console (U2, apply mode U3a, live traffic U3c)

`zaaf-console` serves the web console (`apps/web-console`) and a small JSON API on one origin,
**on 127.0.0.1 only**. It keeps one draft of a native configuration and checks it with the real
Rust compiler by running `gatewayd check` and `gatewayd explain`. Without `--admin-socket` it never
changes the `--config` file and never talks to a running gateway. With `--admin-socket` it can also
apply the draft to a running gateway: see [Apply mode (U3)](#apply-mode-u3).

## Install

Python 3.12 or newer. Every dependency is pinned with hashes in `requirements.lock`.

```sh
cd python/local-console
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
```

## Run

```sh
cargo build --release --locked -p gatewayd          # from the repository root
(cd apps/web-console && pnpm install && pnpm build)
python/local-console/.venv/bin/zaaf-console \
  --config examples/standalone/gateway.json \
  --gatewayd target/release/gatewayd
# open http://127.0.0.1:8090/
```

| Option | Default |
|---|---|
| `--config FILE` | required; the base configuration (read-only, at most 4 MiB). With `--admin-socket` it is the file gatewayd serves, and it must be a regular file |
| `--gatewayd PATH` | `gatewayd` on `PATH` |
| `--state-dir DIR` | `$XDG_STATE_HOME/zaaf-console`, else `~/.local/state/zaaf-console` |
| `--port N` | `8090` |
| `--host` | only `127.0.0.1` is accepted; remote access needs TLS, which is not provided |
| `--static-dir DIR` | `apps/web-console/dist` in this repository |
| `--admin-socket PATH` | off; the admin socket of the gatewayd that serves `--config`. Enables apply mode |

Exit codes: 0 success, 1 unusable `--config`, 2 invalid arguments (including a non-loopback
`--host`, a missing `gatewayd`, or a `--config` that is not a regular file with `--admin-socket`),
3 I/O failure (in apply mode also another console already holding the state directory, an unreadable
live file or an untrusted `applied.json`).

## Sign-in

- One user, `admin`. On first start the password is `admin123` and **must be changed** before
  anything else works: every API except session, password change and logout answers 403
  `password_change_required`. The new password needs at least 12 characters and cannot be
  `admin123` or the current password.
- The password is stored as an argon2id hash in `STATE_DIR/auth.json` (mode 0600).
- Five failed sign-ins lock that username for 30 seconds.
- Sessions are server-side, in memory: cookie `zaaf_session` (HttpOnly, SameSite=Strict), 8 hours
  at most and 30 minutes idle. Restarting `zaaf-console` signs everyone out.
- Forgotten password: run
  `zaaf-console reset-password --state-dir DIR`; the next sign-in uses `admin123` and must change it.
  Browsers that are already signed in stay signed in, but can only change the password.

## Draft and API

The draft is `STATE_DIR/draft.json` (mode 0600, replaced atomically) with a version that is also
the ETag. `PUT /api/console/draft` needs `If-Match` (428 without it, 412 when stale) and accepts
at most 4 MiB.

The draft is kept across restarts. It is not replaced when `--config` changes: use **Reset to base**
in the console, or a separate `--state-dir` per configuration.

| Method and path | Result |
|---|---|
| `GET /api/auth/session` | `{user, must_change_password}` or 401 |
| `POST /api/auth/login` | `{username, password}` → session cookie; 401 or 429 `login_locked` |
| `POST /api/auth/logout` | 204 |
| `POST /api/auth/password` | `{current_password, new_password}` → new session cookie |
| `GET /api/console/context` | mode, source, `runtime_connected`, capabilities (`apply` is `{enabled, reason}`), user |
| `GET /api/console/draft` | `{version, draft, base}` and `ETag` |
| `PUT /api/console/draft` | `{version}` and `ETag` |
| `POST /api/console/validate` | `{version, valid, errors[]}` from `gatewayd check` |
| `POST /api/console/explain` | `{host, method, path, headers[], listener?}` → `{version, valid, ...}` from `gatewayd explain` |
| `GET /api/console/diff` | `{version, changes[]}`: JSON-pointer changes from base to draft (arrays by index); in apply mode also `restart_required[]` |
| `GET /api/runtime/traffic?window=1m\|5m\|15m` | live traffic (U3c, below): `{available: true, window_s, step_s, from_ms, to_ms, routes[], backends[]}`, or `{available: false, reason}`; 400 `invalid_window` |
| `GET /api/runtime/traffic/history[?route=ID]` | hourly history for the weekday and hour chart (below): `{available: true, days: 35, now_ms, hours[{t_ms, requests, r4xx, r5xx, covered_s}], routes[]}`, or `{available: false, reason}`; 400 `invalid_route` when `route` is empty or longer than 128 characters |

The apply endpoints (`/runtime`, `/apply`, `/rollback`, `/adopt-live`, `/history`, `/activity`) are
listed under [Apply mode](#apply-mode-u3). Without `--admin-socket`, `GET /api/console/runtime` answers
`{apply: {enabled: false, reason: "not_configured"}, runtime: null}` and the others answer 409
`apply_not_configured`.

Errors are Problem Details (`application/problem+json`) with a `code`.

### Live traffic (U3c)

`GET /api/runtime/traffic` reads gatewayd's Prometheus `/metrics` (V7) and answers req/s, p95 latency and
the 4xx and 5xx shares per route and per upstream, plus each upstream's failures (requests that got no
answer from it), totals for the window and a series per 5 s step. Rates come from two real scrapes only: a
step longer than 12.5 s is a gap (`null`), and a ratio is `null` when there were no requests.

- **Address.** `telemetry.metrics_address` of the configuration gatewayd runs, never from a request. Without
  `--admin-socket` that is the `--config` document. In apply mode it is the configuration gatewayd reports in
  `/v1/status` (by `config_sha256`, looked up in the live file and the kept revisions); a restart-pending
  change takes effect after the restart, as it does in gatewayd.
- **Only loopback.** An IP literal on loopback with a fixed port (no DNS); only `GET /metrics` is sent, with
  2 s for connect and answer and at most 4 MiB.
- **Only while someone looks.** Every 5 s while a request came in the last 2 minutes; 15 minutes are kept, and
  a changed address starts over.
- **Reasons** when `available` is false: `telemetry_disabled`, `metrics_not_loopback`, `metrics_port_unknown`
  (port 0), `metrics_unreachable`, `metrics_invalid`, `metrics_too_large`, `warming_up` (no two scrapes yet),
  and in apply mode `gateway_unreachable` (the admin socket did not answer, so the running configuration is
  not known) and `running_config_unknown` (gatewayd runs bytes that are neither the live file nor a kept
  revision). The console never guesses an address.

### Traffic history

The console records request counts per hour for the weekday and hour chart, whenever it runs. Every 60 s it
reads `gatewayd_requests_total` from the same loopback metrics address as the live traffic, and adds the
increase per route (all, 4xx and 5xx) to the UTC hour of the later scrape. A gap of more than 150 s between two
scrapes counts nothing. The file is `STATE_DIR/traffic-history.sqlite` (0600): route ids and counts only,
36 days kept, the chart reads 35, at most 1,000 route ids per hour (the rest go to `(other)`). A file that cannot
be written gives `history_unavailable` on the endpoint and one warning per hour in the log. The managed console
does not record or show it. Details: [Traffic history](../../docs/OPERATIONS.md#traffic-history-local-console) in `docs/OPERATIONS.md`.

## Apply mode (U3)

Apply mode is on only when **both** `--config FILE` (the file gatewayd serves) and `--admin-socket PATH`
are given. Neither path is ever accepted from an HTTP request. Apply writes the draft to `--config`,
asks the running gatewayd to reload it over its admin socket, and reports what the gateway says.
It never starts, stops or restarts gatewayd: a change that needs a restart is written only when you
acknowledge it, and then stays `restart_pending` until you restart the gateway yourself.

Use it for a single gateway that this console manages. If the configuration is owned by GitOps or a
config-management tool, **do not enable Apply**: it would write a file that tool also writes. Leave out
`--admin-socket` and the console stays a validator.

### Managed layout

Documented, not packaged (an installer option for it is a follow-up in V8):

| Path | Mode | Owner |
|---|---|---|
| `/etc/gateway/managed/` | `2750` | user `zaaf-console`, group `gateway` |
| `/etc/gateway/managed/gateway.json` | `0640` | `zaaf-console:gateway` |
| `/var/lib/zaaf-console/` (state dir) | `0700` | `zaaf-console` |

```sh
sudo install -d -m 2750 -o zaaf-console -g gateway /etc/gateway/managed
sudo install -m 0640 -o zaaf-console -g gateway gateway.json /etc/gateway/managed/gateway.json
sudo install -d -m 0700 -o zaaf-console -g zaaf-console /var/lib/zaaf-console
```

- `gatewayd serve --config=/etc/gateway/managed/gateway.json` points at that file. It must be a regular
  file, not a symlink: the console opens it with `O_NOFOLLOW`, and gatewayd resolves a symlink only once at
  start, so reloads would keep reading the old target.
- Apply replaces the file by writing a temporary file in the same directory and renaming it over the
  target, so the console user must be able to create files there (that is why it owns the directory). The
  new file gets the old file's mode and group; the group is set with `chown`, which only works when the
  console user is a member of that group.
- **The console user must be in group `gateway`.** gatewayd creates the admin socket with mode `0660` and
  the group of its own process, so run gatewayd with group `gateway` and add the console user to the same
  group. Without it the console reports `socket_permission_denied`.
- Under a sandbox such as `ProtectSystem=strict`, `ReadWritePaths` must cover the managed directory
  (otherwise `live_dir_unavailable`). A single-file bind mount of `gateway.json` cannot be replaced: mount
  its directory instead (`live_file_bind_mounted`).

### State directory

Everything is private (directory `0700`, files `0600`):

| File | Content |
|---|---|
| `applied.json` | `{seq, sha256, history_id, generation_seen, applied_at_ms, status}` for what the console last wrote; `status` is `ok`, `restart_pending` or `inconsistent` |
| `history/<13-digit ms>-<sha12>.json` | the revisions the console replaced, wrote or adopted, newest 20 kept (the applied one and the one a rollback needs are never pruned); Rollback restores one of them |
| `traffic-history.sqlite` | hourly request counts per route for the traffic chart: route ids and numbers only, 36 days kept; see [Traffic history](#traffic-history). Deleting it only empties the chart |
| `audit.jsonl`, `audit.jsonl.1` ... `.4` | append-only activity log, 10 MiB per file and 5 files; each line holds `prev_hash` and `hash` (SHA-256 of the line's canonical JSON without `hash`), so a removed or edited line breaks the chain. Lines hold shas, codes, generations and JSON pointers, never configuration bodies, passwords, session ids or messages. A line is written whole or not at all (a failed write is cut back). A partial last line left by a crash is dropped at the next start; any other damaged line is skipped by the console with a warning in its log, so Apply, Rollback, Adopt and Activity keep working; only the hash chain no longer verifies across it (`AuditLog.verify()` is false) |
| `apply.lock` | held with `flock` for the lifetime of the process; a second console on the same state directory exits 3 with `state_dir_in_use` |

### What the console checks, and what the gateway decides

Before the file is touched (a refusal here writes nothing): the draft passes `gatewayd check`; the file is a
regular file whose SHA-256 is the one the console last applied (otherwise 409 `live_config_drift`: someone
edited it, and **Adopt** takes it over as the new base); the gateway answers `/health/ready` and `/v1/status`,
and its `config_sha256` is the live file's (otherwise 409 `live_file_mismatch`: gatewayd runs other bytes, see
[Recovering](#recovering); or 409 `restart_pending` while an acknowledged restart is still outstanding); and
`restart_check.py`, an advisory copy of gatewayd's restart rules (listener count, id, address, protocol,
http2, HTTPS certificate and key paths, `admin.socket_path`, `telemetry.metrics_address`), finds nothing, or
you sent `acknowledge: "restart_pending"`. The gateway stays the authority: its own `RESTART_REQUIRED`
answer is the backstop.

The bytes that are checked, shown (as SHA-256), written and confirmed by the runtime are identical:
`json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)` as UTF-8 plus a newline, at most 4 MiB.
`/v1/status.config_sha256` is the SHA-256 of the raw file bytes, which is how the console confirms a reload.

### Outcomes

Once the file is written the HTTP status is 200 and `state` in the result is the truth:

| `state` | Meaning |
|---|---|
| `active` | `/v1/status` shows the SHA-256 of the written bytes **and** the generation the reload answered. This is the only success |
| `rejected` | The gateway refused (for example `CONFIG_INVALID`), or the reload never ran. The old bytes were put back (`file_reverted`) and the runtime still serves them |
| `restart_pending` | You acknowledged a change that needs a restart. The file holds the new bytes, the runtime still runs the old ones, and Apply stays disabled until the gateway restarts |
| `unverified` | The reload ran but status shows another SHA-256 or generation (another actor reloaded). Nothing is reverted and no success is claimed |
| `unknown` | The answer was lost and status did not settle it within 10 s. The file keeps the new bytes and the applied revision stays the old one, so Apply and Rollback are refused until you resolve it (see [Recovering](#recovering)) |
| `inconsistent` | The revert itself failed. Applies are refused until the file is restored (the result names the history revision to restore) and adopted |

An operation the console itself stopped in the middle (a crash or a kill) is closed later from evidence, with
`code: "interrupted"` and one of the states above.

A reload answered `reload_in_progress` or `busy` is retried 3 times, 2 s apart, before it is `rejected` with
code `busy`. A gateway that answers 500 after publishing the new generation is `unverified`, never reverted.
Refusals before the write (4xx or 5xx, `application/problem+json` with a `code` and `errors[]`) are not
stored: the same request is evaluated again when retried. A stored outcome is replayed for the same
`operation_id` (`GET /api/console/apply/{operation_id}` returns it, 409 `apply_in_progress` while it runs),
so a lost HTTP answer never applies twice.

### Re-authentication

Apply and Rollback ask for the password again when the last sign-in or re-authentication is older than
10 minutes. A missing password is 403 `reauth_required`, a wrong one 403 `reauth_failed` (never 401, so
the session stays). Failed attempts have their own lock-out, counted under the key `apply:<user>` with the
same limits as sign-in (429 `login_locked` with `Retry-After`). Adopt does not ask.

### API

All paths are under `/api/console`, need a session and `X-ZAAF-Console: 1` on `POST`. Bodies are at most 4 KiB,
unknown fields are refused, and `operation_id` is a lowercase UUID.

| Method and path | Needs | Result |
|---|---|---|
| `GET /runtime` | | `{apply: {enabled, reason}, runtime}`: reachability, readiness, the gateway status, `live_sha256`, the applied state and flags (`drift`, `file_ahead_of_runtime`, `restart_pending`, `inconsistent`, `in_sync`, `apply_in_progress`); cached for 2 s. `reason` is the first that applies of `gateway_unreachable`, `socket_permission_denied`, `gateway_not_ready`, `apply_in_progress`, `inconsistent`, `restart_pending`, `live_config_drift`, `live_file_mismatch` (`not_configured` without `--admin-socket`) |
| `POST /apply` | `If-Match: "<draft version>"`; body `{operation_id, draft_version, password?, acknowledge?}` | the result above |
| `GET /apply/{operation_id}` | | the stored result, 409 `apply_in_progress`, or 404 `operation_unknown` |
| `POST /rollback` | `If-Match: "<applied seq>"`; body `{operation_id, history_id, password?, acknowledge?}` | the same pipeline with an older revision as the draft; the result has `kind: "rollback"` |
| `POST /adopt-live` | `If-Match: "<applied seq>"`; body `{operation_id}` | makes the current live file the applied base without touching the gateway |
| `GET /history` | | `{applied_seq, entries[]}`, newest first |
| `GET /activity` | | `{records}` from the audit log (`limit` 1 to 200, `before`, `kind`, `state`) |

One apply, rollback or adopt runs at a time (409 `apply_in_progress`). `If-Match` is 428 when missing and 412
`version_conflict` when stale; a retry of a finished operation is answered with its stored result before
`If-Match` is looked at, so it is never 412. Rollback never downgrades a generation: it writes the old bytes as
a new reload.

An operation interrupted by a crash is closed from evidence (the live file and `/v1/status`), with
`code: "interrupted"`. The console tries at startup. When the evidence is not there yet (gatewayd does not
answer, or the interrupted reload could still finish: up to 45 s after it started), the operation stays in
flight: `GET /runtime` reports `flags.apply_in_progress` (never drift), Apply is disabled with reason
`apply_in_progress` (or `gateway_unreachable` while gatewayd is down), and `GET /apply/{operation_id}` answers
409. The console tries again on every POST, on `GET /apply/{operation_id}`, and on `GET /runtime` and
`GET /context` (at most every 2 s, and never while an operation runs). Once it settles, the outcome appears in
Activity and the diff base moves to the revision now applied. **Adopt** closes a pending one at once as
`unknown` and takes the live file as it is.

### Recovering

Look at **Runtime** first: `live_sha256` (the live file), `applied.sha256` (what the console last applied)
and `status.config_sha256` (what gatewayd runs). Previous revisions are in `STATE_DIR/history/`, named
`<ms>-<first 12 hex of the SHA-256>.json`; copy one back with the live file's mode and owner, for example
`sudo install -m 0640 -o zaaf-console -g gateway /var/lib/zaaf-console/history/<id>.json /etc/gateway/managed/gateway.json`.

- **`unknown`** (Apply and Rollback are refused with `live_config_drift`, Apply cannot simply be run again):
  check **Activity** for the record and **Runtime** for what gatewayd runs.
  - gatewayd runs the new bytes (the reload did happen): **Adopt live file**. Everything is in sync again.
  - gatewayd still runs the old bytes (the reload never ran): either copy the previous revision back into
    the live file (`previous_sha256` in the result names it), which needs nothing else; or **Adopt live file**
    and then run `gatewayd reload --socket /run/gateway/admin.sock` so gatewayd loads it (until then Apply
    is refused with `live_file_mismatch`). After either, apply a fresh draft as usual.
- **`unverified`**: another actor reloaded while you applied. The applied revision stays the old one, so
  Apply is refused with `live_config_drift`. When gatewayd runs the live file, **Adopt live file**. Otherwise
  run `gatewayd reload --socket /run/gateway/admin.sock` first so it does, then Adopt; or copy back the
  revision gatewayd runs (then Adopt if that is not the applied one).
- **`live_file_mismatch`**: the live file is the applied revision, but gatewayd runs other bytes (for example a
  reload that never ran, or gatewayd started on another file). **Adopt does not change this**: Adopt only
  records the live file and never touches the gateway. Run `gatewayd reload --socket /run/gateway/admin.sock`
  (or restart gatewayd) so it loads the live file. To keep what gatewayd runs instead, copy that revision
  back into the live file, then **Adopt live file** if it is not the applied one.
- **`inconsistent`**: copy the revision the result names (`restore_history_id`, also the `history_id` in
  `applied.json`) back into the live file, then **Adopt live file**.
- **`live_config_drift`** after an edit by hand: **Adopt live file** when gatewayd runs it (or after
  `gatewayd reload`), or copy the applied revision back.
- **`apply_in_progress`** with nothing running: an interrupted operation is waiting for evidence (see above).
  Start gatewayd if it is down; a poll settles it once the evidence is there. **Adopt live file** ends the
  wait at once.

### Example unit

```ini
[Unit]
Description=ZAAF Gracia local console (apply mode)
After=gatewayd.service

[Service]
User=zaaf-console
Group=zaaf-console
SupplementaryGroups=gateway
ExecStart=/opt/zaaf-console/.venv/bin/zaaf-console --config /etc/gateway/managed/gateway.json --admin-socket /run/gateway/admin.sock --state-dir /var/lib/zaaf-console
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/etc/gateway/managed /var/lib/zaaf-console
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
```

Pass `--gatewayd /usr/local/bin/gatewayd` too when it is not on the service's `PATH`. The console still
listens on `127.0.0.1` only; reach it from another machine through an SSH tunnel.

## Security

- `Host` must be `127.0.0.1:PORT` or `localhost:PORT`, and `Origin`, when sent, must match
  (DNS rebinding protection). Every `POST`/`PUT` to `/api/*` needs `X-ZAAF-Console: 1`.
- `gatewayd` runs with an argument list (no shell), every value passed as `--name=value`, a 5 s
  timeout, a 1 MiB cap on stdout and stderr, and the draft in a private temp directory (0700,
  file 0600) that is always removed. Explain input is checked for length and characters first.
- Validation is static (`gatewayd check`): certificate files, plugin loading and listener binding
  are not checked. In apply mode the running gateway has the last word: it reads those files when it
  reloads, and a failure there is a `rejected` outcome.
- In apply mode the console can write the live configuration and reload the gateway, so treat the console
  password and membership of the `gateway` group as administrative access to the gateway.

## Test

```sh
.venv/bin/python -m pytest          # uses target/release/gatewayd, or set ZAAF_GATEWAYD
```

`tests/test_apply_real_gateway.py` starts a real `gatewayd` (V6a or newer: it needs `gatewayd status`) with
an admin socket and applies, rejects, rolls back and refuses restart-only changes against it; it also
compares `restart_check.py` with the real reload. It is skipped when `$ZAAF_GATEWAYD` (or
`target/release/gatewayd`) is missing or older than V6a. A listener port cannot be 0, so the test picks a
free one and retries the start when that port is taken in between.

The browser end-to-end tests are in `apps/web-console` (`pnpm test:e2e:local`).

## Updating dependencies

Edit the pins in `pyproject.toml` (or `requirements-build.in` for setuptools), then regenerate
the lock with [uv](https://docs.astral.sh/uv/), choosing a cut-off date at least two weeks old:

```sh
uv pip compile pyproject.toml requirements-build.in --extra test --universal \
  --python-version 3.12 --generate-hashes --exclude-newer YYYY-MM-DD --output-file requirements.lock
```
