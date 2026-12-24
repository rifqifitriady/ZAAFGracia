# ZAAF Gracia managed console server

`zaaf-console-managed` is the browser-facing server of the managed console (U3-managed). It is a
backend-for-frontend: it serves the built web console on one origin, signs administrators in with the
organisation's OIDC identity provider, keeps their tokens in memory, sets an opaque session cookie and
forwards a fixed allow-list of calls to the control plane (`gateway-control`) with the signed-in user's
own access token. It has no database, no `gatewayd`, no credential of its own and writes no file.

```text
Browser (SPA, same origin)  ->  zaaf-console-managed  ->  gateway-control (Bearer, the user's token)
        cookie + CSRF               OIDC code flow + PKCE          verifies the same token, RBAC, audit
```

The control plane is not exposed to browsers. Put the console server behind your TLS terminator, or give it
a certificate (`listen.tls_cert_file`, `listen.tls_key_file`); a non-loopback listener without one exits 2.

## Install

Python 3.12 or newer. Every dependency is pinned with hashes in `requirements.lock`.

```sh
cd python/managed-console
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
```

Build the web console once (`cd apps/web-console && pnpm install --frozen-lockfile && pnpm build`); the
server serves `apps/web-console/dist` unless `static_dir` says otherwise.

## Run

```sh
.venv/bin/zaaf-console-managed serve --config /etc/zaaf-console-managed/console.json
```

Exit codes: 0 ok, 2 invalid config or arguments, 3 an unusable file, certificate or static directory.
Logs are JSON lines on stderr with a fixed set of fields (`ts`, `level`, `event`, `request_id`,
`upstream_request_id`, `method`, `route`, `status`, `duration_ms`, `subject`, `set_id`, `code`, `reason`);
no token, cookie, authorization code, `state`, client secret or body can reach them. The access log is off.
Health: `GET /health/live` and `GET /health/ready` (503 with `reasons` `idp_unavailable` and
`control_plane_unreachable`; the control plane probe is shared and cached for 3 s); both answer on any `Host`.

## Configuration

One JSON file, read once. Unknown keys are rejected.

| Key | Meaning |
|---|---|
| `listen.address` | Default `127.0.0.1:8480`. A non-loopback address needs `listen.tls_cert_file` and `listen.tls_key_file`. |
| `public_origin` | Required. The origin users type (`https://console.example.com`); `https` unless the host is loopback. The only accepted `Host` and `Origin`; cookies and CSRF follow it, not the listener. |
| `control_plane.url` | Required. An origin, `https` unless loopback; the only upstream the server calls. `control_plane.ca_file` optional. |
| `oidc.issuer`, `oidc.client_id` | Required. The issuer must equal the control plane's `oidc.issuer`. |
| `oidc.client_secret_file` | Optional, mode 0600 or 0400. Present: a confidential client (HTTP Basic at the token endpoint). Absent: a public client with PKCE only. |
| `oidc.scopes` | Default `["openid"]`. Add what your IdP needs to put the control plane's audience and a refresh token into the access token (for example `offline_access`). |
| `oidc.extra_authorize_params` | Extra authorization parameters, for example `{"audience": "gateway-control"}`. The parameters the server sets itself cannot be overridden. |
| `oidc.ca_file`, `oidc.algorithms` | A private CA for the IdP; `RS256` and `ES256` by default. |
| `session.absolute_seconds` (28800), `session.idle_seconds` (1800), `session.max_sessions` (1000) | Session limits. |
| `static_dir` | The built SPA; `apps/web-console/dist` by default. |

The limits in "Limits and slow clients" below are not configuration: they are constants of the program.

### Keycloak example

Create a client `zaaf-console` in the realm that the control plane trusts: standard flow on, PKCE method
`S256`, valid redirect URI `https://console.example.com/auth/callback`, valid post-logout redirect URI
`https://console.example.com/`. Add an audience mapper so that access tokens carry `gateway-control` in `aud`
(the control plane's `oidc.audience`) and the roles claim the control plane reads (its `oidc.role_claim`).

```json
{
  "listen": {"address": "127.0.0.1:8480"},
  "public_origin": "https://console.example.com",
  "control_plane": {"url": "https://control.internal:8470", "ca_file": "/etc/zaaf-console-managed/internal-ca.pem"},
  "oidc": {
    "issuer": "https://keycloak.example.com/realms/zaaf",
    "client_id": "zaaf-console",
    "client_secret_file": "/etc/zaaf-console-managed/client-secret",
    "scopes": ["openid", "offline_access"]
  }
}
```

## Deployment

One instance, one process. The sessions are in that process: a restart signs everyone out (a held draft
lives on the control plane, not here), a second instance behind a load balancer would sign users out at
random, and the server runs `workers=1` without reload for that reason.

A complete systemd unit, as an example (`/etc/systemd/system/zaaf-console-managed.service`). **The unit and the
proxy configuration below are examples that were not executed in CI or on a service manager; check them
(`systemd-analyze verify`, `nginx -t`) before relying on them.**

```ini
[Unit]
Description=ZAAF Gracia managed console server
After=network-online.target
Wants=network-online.target

[Service]
User=zaaf-console
ExecStart=/opt/zaaf-console-managed/.venv/bin/zaaf-console-managed serve --config /etc/zaaf-console-managed/console.json
Restart=on-failure
TimeoutStopSec=30
LimitNOFILE=4096
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

The service user `zaaf-console` must own the files it reads: the configuration, the certificate key (if the
listener has one) and `oidc.client_secret_file`, which must be mode 0400 or 0600 and owned by that user (the
server accepts only those two modes and exits 3 otherwise).

- **Stop time.** On SIGTERM the server stops listening, closes idle connections and waits up to 25 s for
  requests in flight (the slowest forwarded call has a 20 s deadline), then cancels them, closes its
  control-plane client and exits. Allow 30 s: `TimeoutStopSec=30`, or a Kubernetes
  `terminationGracePeriodSeconds` of 30 (its default). Without a limit uvicorn would wait for open
  connections for ever; this server never does.
- **Descriptors.** The connection limit is 256 and the server holds at most 64 sockets to the control plane
  besides; allow at least 1024 open files. The unit above says 4096 to leave room (a service manager's default is
  often 1024 for the soft limit, 524288 for the hard one).
- **TLS.** Either terminate it in front (a loopback listener, `public_origin` with `https`; the server ignores
  `X-Forwarded-*` and `Forwarded`, so the origin comes from the configuration only) or give the listener a
  certificate. A listener with a certificate accepts TLS 1.2 and newer (TLS 1.0 and 1.1 are refused; the
  floor comes from Python's `ssl` server context and a test pins it), uses Python's default cipher list and
  asks for no client certificate.
- **Reverse proxy.** If one sits in front, give it the jobs this server cannot do (next section), and pass
  the original `Host` header: the server compares it with `public_origin`, and a proxy that sends its
  upstream's address as `Host` (nginx does by default) gets a 403 `forbidden_host` for every request except
  health probes. In nginx: `proxy_set_header Host $http_host;` (`$http_host`, not `$host`, when `public_origin`
  has a port that is not 80 or 443, because `$host` drops the port).
- **Behind a proxy, all users share one address.** The server sees the proxy's address, not the user's, so the
  sign-in rate limit below is one bucket for everybody: whoever can reach the proxy can use up all of it and
  keep every other user from starting a sign-in (sessions already open are not affected). The operator must
  rate limit per real client at the proxy; the in-process limit only protects the store of pending sign-ins.

## Limits and slow clients

The server runs uvicorn (h11, one process) with these settings. They are constants in `cli.py`; a test pins
each value and the real server is started with them in `tests/test_serve_real.py`.

| Setting | Value | Why |
|---|---|---|
| `workers`, `reload` | 1, off | The sessions are in this process. |
| `timeout_keep_alive` | 5 s | An idle connection is closed after 5 s. Keep it in single digits: after a 408 or a 400 for an unfinished body the connection stays open until this fires. |
| `limit_concurrency` | 256 | Counts open connections as well as requests. Well above the 64 forwarder calls plus health probes, static files and idle connections; below a common 1024 descriptor limit. Past it uvicorn answers a plain-text 503. |
| `h11_max_incomplete_event_size` | 16 KiB | A soft limit: a request line plus headers that is still unfinished after a read and over 16 KiB gets a plain-text 400 and the connection is closed. A block that arrives whole in one read is served (about 60 KB and more were). See the note below. |
| `timeout_graceful_shutdown` | 25 s | Below the 30 s stop time the unit asks for. |
| `backlog` | 128 | Pending connections the kernel queues. A queue of thousands (uvicorn's default is 2048) only delays the refusal of a flood this server cannot serve. |
| TLS | 1.2 or newer | See Deployment. |
| Request body | 4 MiB, within 30 s | A larger body is a 413; a body that does not arrive within 30 s is a 408 (the read holds one of the session's 6 slots until then). |
| Response from the control plane | 8 MiB | A larger answer is a 502. |
| In flight | 6 per session, 64 in all | Past it: 429 `console_busy` with `Retry-After: 1`. |
| `GET /auth/login` | 20 in a burst, then 30 a minute, per client address | 429 `console_busy` with `Retry-After`; see the next paragraph. |

**Sign-in rate limit.** A pending sign-in is created before the identity provider is asked, and the store holds
1000 of them (the oldest is dropped first), so a client that loops on `/auth/login` would push out the
sign-ins of people in the middle of theirs. Each client address gets a token bucket: a burst of 20, refilled at
one start every 2 s. Over the 10 minutes a pending sign-in lives one address can start at most 20 + 300 = 320,
so it cannot evict a genuine one. The address is the TCP peer (never `X-Forwarded-For`); an IPv6 client counts
as its /64. Behind a reverse proxy every user shares the proxy's address and therefore one bucket: 30 sign-in
starts a minute is far above what a console for administrators needs, but the proxy should also rate limit
per real client. The table is bounded (4096 addresses) and per process.

**Slow clients are not handled here.** uvicorn has no timer for reading the request line and headers, and
`limit_concurrency` counts connections. A client that opens connections and sends a few bytes, or nothing,
is never timed out by this server (a test shows it), and enough of them fill the limit, after which everyone
else gets uvicorn's plain-text 503. The same holds for the size of a header block: the 16 KiB limit applies to
a block that is still unfinished after a read; a block that arrives whole in one read (one read of the transport is up
to 256 KiB) is parsed. This server does not defend against slowloris. Run it behind a reverse proxy or a
firewall that does, and have that layer set:

- a timeout for reading the request headers and for reading the body, and a hard header size limit;
- a limit on connections and on request rate per client address;
- an idle timeout for keep-alive connections, and a timeout for the upstream of at least 60 s so that the
  server's own 20 s deadlines are what users see.

An nginx example of these (not executed in CI; `nginx -t` it). The zones go in the `http` block, the rest in
the `server` block of `console.example.com`:

```nginx
# http { ... }
limit_conn_zone $binary_remote_addr zone=console_conn:10m;
limit_req_zone  $binary_remote_addr zone=console_req:10m rate=10r/s;

# server { ... }
client_header_timeout 10s;
client_body_timeout   30s;                 # per read, not for the whole body; nginx buffers the body first
client_max_body_size  4m;                  # the server's own cap
large_client_header_buffers 2 8k;          # 2 buffers of 8k: at most 16 KiB of request line and headers
keepalive_timeout     15s;
limit_conn console_conn 20;
limit_req  zone=console_req burst=40 nodelay;

location / {
    proxy_pass http://127.0.0.1:8480;
    proxy_set_header Host $http_host;      # the server compares Host with public_origin
    proxy_read_timeout 60s;
}
```

(`large_client_header_buffers 4 8k` is nginx's default and allows 32 KiB; the example sets what it documents.)

## What the server does and refuses

- **Sign-in.** Authorization code with PKCE (S256). A random `state`, `nonce` and verifier per attempt, single
  use, 10 minutes, bound to the browser by a `__Host-zaaf_login` cookie (`HttpOnly; Secure; SameSite=Lax`).
  The ID token is checked for signature, `iss`, `aud`, `azp`, `nonce`, `exp`, `iat` and `sub`. Every failure
  redirects to `/signin?error=<fixed code>` (`state_invalid`, `idp_unavailable`, `login_cancelled`,
  `access_denied`, `login_failed`, `too_many_sessions`); IdP text is never echoed. `return` is a same-origin
  path only. Each failure also writes one `sign_in_failed` line to the log with a fixed `reason` (the check that
  failed, such as `login_cookie_mismatch` or `id_token_nonce_mismatch`, or `IdpRejected` for a token endpoint that
  said no), which is where to look when every user lands on `login_failed`. Never a token, code or state.
- **Sign-out.** `POST /api/auth/logout` ends the session and answers with the IdP's logout URL, which carries the
  ID token as `id_token_hint` (the IdP needs it to end its own session). It is the one response that holds a token,
  and it goes only to the user whose session it was. `GET /api/auth/session` also reports `step_up_until`; nothing
  uses it until step-up exists (U3m-c).
- **Session.** 256-bit id in `__Host-zaaf_session` (`HttpOnly; Secure; SameSite=Strict; Path=/`, no `Domain`;
  a loopback `http` origin uses `zaaf_session` without `Secure`). In memory: a restart signs everyone out and
  there is no sharing between instances (E9). The access token is refreshed 60 s before it ends, one refresh at
  a time. The session ends when the IdP rejects the refresh token, when there is no refresh token and the access
  token has expired, after 30 minutes without use (`session.idle_seconds`) or after 8 hours
  (`session.absolute_seconds`). An unreachable IdP does not end it.
- **Mutations** need `X-ZAAF-Console: 1`, `X-CSRF-Token` equal to the token from `GET /api/auth/session`, an
  `Origin` equal to `public_origin`, and no `Sec-Fetch-Site: cross-site`. CORS is never enabled; `OPTIONS` is 405.
- **Forwarding** is an allow-list (`zaaf_console_managed/forward.py`): validated path and query parameters, the
  user's own `Authorization`, the browser's `If-Match` and JSON body, no redirects, 4 MiB in and 8 MiB out,
  timeouts, 6 calls in flight per session and 64 in total. Writes (set creation, `PUT` draft, validate, publish) have a 20-second deadline once the body has arrived (30 seconds at most), are never retried, and a publish body that carries any `rollout` key (even `null`) is refused with 403 `step_up_required` until step-up exists (U3m-c). Everything else is 404.
- **Headers.** `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, HSTS on https,
  `Cache-Control: no-store` on `/api/*`, `/auth/*`, `/health/*` and the SPA shell, and the CSP
  `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self';
  connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`.

## What the SPA must do (the contract of this server)

- **Background reads carry `X-ZAAF-Poll: 1`.** Every GET the SPA sends on a timer, to `/api/managed/*` and to
  `GET /api/auth/session`, sets `X-ZAAF-Poll: 1` (exactly that value). Such a request does not count as
  activity: it does not restart the 30-minute idle timer, so a tab left open and polling does not keep a
  session alive for the whole 8 hours. The user's own calls (and every mutation, whatever it carries) never
  carry the mark and do restart the timer. A poll still needs a live session: after the idle limit the next poll
  is 401 `session_expired`. The header is never forwarded to the control plane and never logged.
- **`idle_expires_at` is not a countdown.** It moves only with the user's own calls, and a request that counts
  as activity always sees a full idle window ahead of it. Show it as "signed out after 30 minutes without use",
  never as a ticking clock, and do not read `GET /api/auth/session` on a timer without the poll mark.
- **503 `idp_unavailable` means retry.** The identity provider cannot be reached to refresh the access token.
  The session is not ended, the refresh token and the user's held draft survive, and `Retry-After: 5` says when
  to try again. It is not "signed out", and it does not count as activity.
- **Sign-out states.** 401 `unauthenticated` (no cookie) and 401 `session_expired` (the session ended; the cookie
  is kept, so every later call answers the same) are the only answers that mean sign in again; 403 never ends
  the session.
- **Other codes that mean wait.** 429 `console_busy` (`Retry-After`), 408 (the body did not arrive in 30 s),
  502 and 504 from the control plane, 503 from the control plane (`validator_busy` and others, passed through).
- **A write is sent once.** The SPA sends `PUT draft`, validate and publish without retrying them. When a publish gets no answer, it reads the newest revisions twice, 3 seconds apart, and reports a new generation only when it is `expected + 1`, was published by the same user and carries the reviewed content hash. Two reads that find nothing mean "no new generation has appeared yet", not "none was created": the control plane can still commit a slow publish afterwards, so the person is told to check Revisions before publishing again (a second publish is refused with 412 `generation_conflict` if the first one landed). It sends the CSRF token of `GET /api/auth/session` with every write and never keeps it outside memory.
- **The held draft.** When a session ends while the browser holds edits the control plane does not have, the SPA stores the draft in `sessionStorage` of that tab (8 hours at most) and offers it back after sign-in. The entry holds the configuration document only.

## Risks to know about

- **R1** A compromised console server exposes the tokens of live sessions. It has no database, no `gatewayd` and
  needs no writable filesystem: run it read-only, as an unprivileged user, with short sessions.
- **R2** A user's access token also works directly against the control plane, so anything the console server
  adds on top of the control plane's own RBAC (such as the step-up of U3m-c) does not stop a token thief. Keep
  access-token lifetimes short at the IdP. The control plane still enforces roles and audits every action.
- **R4** IdPs differ (audience, refresh tokens, `auth_time`, `max_age`, end-session). Without a refresh token a
  session lasts as long as the access token. Sign-ins and sign-outs are in the IdP's log, not in the control
  plane's audit log.
- **R14** A draft kept in `sessionStorage` after a session ends is readable by any script of the same origin until the user restores or discards it. The CSP allows only the console's own scripts, and the entry never holds a token.

## Tests

```sh
.venv/bin/python -W error -m pytest -q                          # unit and integration, fake IdP and fake control plane;
                                                                # includes the real uvicorn server on a loopback port
# against the real control plane: PostgreSQL 17 (initdb), a gatewayd binary, the control plane's requirements
# (once `cargo build --release --locked -p gatewayd` has built the binary and PostgreSQL 17 is installed)
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r ../control-plane/requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../control-plane
ZAAF_MANAGED_REAL=1 ZAAF_GATEWAYD=../../target/release/gatewayd PG_BIN=/opt/homebrew/bin .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py
```

Without `ZAAF_MANAGED_REAL=1` the real-control-plane file is skipped (4 tests); with it, a missing PostgreSQL
or `gatewayd` is a failure, never a skip. `GATEWAY_CONTROL_TEST_DSN` points the harness at an existing
PostgreSQL 17 instead of an `initdb` cluster. `tests/real_stack.py` is the harness (PostgreSQL, the real
`gateway_control`, a real `gatewayd` for validation, the fake IdP) and is reused by the Playwright server
script of `apps/web-console`.
