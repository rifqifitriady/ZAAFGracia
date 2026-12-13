# ZAAF Gracia local console (U2)

`zaaf-console` serves the web console (`apps/web-console`) and a small JSON API on one origin,
**on 127.0.0.1 only**. It keeps one draft of a native configuration and checks it with the real
Rust compiler by running `gatewayd check` and `gatewayd explain`. It never changes the `--config`
file and never talks to a running gateway (apply is U3).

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
| `--config FILE` | required; the base configuration (read-only, at most 4 MiB) |
| `--gatewayd PATH` | `gatewayd` on `PATH` |
| `--state-dir DIR` | `$XDG_STATE_HOME/zaaf-console`, else `~/.local/state/zaaf-console` |
| `--port N` | `8090` |
| `--host` | only `127.0.0.1` is accepted; remote access needs TLS, which is not provided |
| `--static-dir DIR` | `apps/web-console/dist` in this repository |

Exit codes: 0 success, 1 unusable `--config`, 2 invalid arguments (including a non-loopback
`--host` or a missing `gatewayd`), 3 I/O failure.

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
| `GET /api/console/context` | mode, source, `runtime_connected: false`, capabilities, user |
| `GET /api/console/draft` | `{version, draft, base}` and `ETag` |
| `PUT /api/console/draft` | `{version}` and `ETag` |
| `POST /api/console/validate` | `{version, valid, errors[]}` from `gatewayd check` |
| `POST /api/console/explain` | `{host, method, path, headers[], listener?}` → `{version, valid, ...}` from `gatewayd explain` |
| `GET /api/console/diff` | `{version, changes[]}`: JSON-pointer changes from base to draft (arrays by index) |

Errors are Problem Details (`application/problem+json`) with a `code`.

## Security

- `Host` must be `127.0.0.1:PORT` or `localhost:PORT`, and `Origin`, when sent, must match
  (DNS rebinding protection). Every `POST`/`PUT` to `/api/*` needs `X-ZAAF-Console: 1`.
- `gatewayd` runs with an argument list (no shell), every value passed as `--name=value`, a 5 s
  timeout, a 1 MiB cap on stdout and stderr, and the draft in a private temp directory (0700,
  file 0600) that is always removed. Explain input is checked for length and characters first.
- Validation is static (`gatewayd check`): certificate files, plugin loading and listener binding
  are not checked.

## Test

```sh
.venv/bin/python -m pytest          # uses target/release/gatewayd, or set ZAAF_GATEWAYD
```

The browser end-to-end tests are in `apps/web-console` (`pnpm test:e2e:local`).

## Updating dependencies

Edit the pins in `pyproject.toml` (or `requirements-build.in` for setuptools), then regenerate
the lock with [uv](https://docs.astral.sh/uv/), choosing a cut-off date at least two weeks old:

```sh
uv pip compile pyproject.toml requirements-build.in --extra test --universal \
  --python-version 3.12 --generate-hashes --exclude-newer YYYY-MM-DD --output-file requirements.lock
```
