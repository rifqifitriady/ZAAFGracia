# Console U3-managed, part a (U3m-a): managed console server and read-only managed console — Implementation Plan

**Goal:** A viewer of any role can sign in to the managed control plane through the organisation's identity provider and see the truth about a deployment set: its revisions, its rollouts, its policy, its nodes and the derived fleet state (Active only when the nodes report it), and the audit trail. Nothing in U3m-a changes the control plane; nothing publishes.

**Architecture:** A new Python service, the managed console server (`python/managed-console`, a backend-for-frontend), serves the built SPA on one origin, runs the OIDC authorization code flow with PKCE, keeps the tokens in memory behind a `__Host-` cookie, enforces CSRF and the Host and Origin checks, and forwards a fixed allow-list of control-plane reads with the user's own Bearer token. The existing React SPA discovers the managed mode from `GET /api/auth/session`, mounts a separate managed route tree under the router basename `/sets/<name>` (a lazy chunk), and renders everything the control plane says through a typed `ManagedApi`, a pure `deriveFleetState` and a polling hook. The `ConsoleApi`/draft side of the SPA is not touched in this part. Browser tests run against a scripted fake stack (four widths, axe, CSP gate, screenshots) and a real-stack smoke (PostgreSQL 17, the real control plane, a real `gatewayd`).

**Tech Stack:** Python ≥ 3.12 with FastAPI, uvicorn, `httpx2` (the HTTP client the control plane and the local console already pin), PyJWT and `cryptography`, hash-pinned; pytest with `-W error`. TypeScript 6, React 19, react-router 8, react-aria-components, Vite 8, Vitest 5, Testing Library, Playwright 1.65 with `@axe-core/playwright`, all as already pinned in `apps/web-console` (this part adds no npm dependency). PostgreSQL 17 and a `gatewayd` release build for the real-stack tests.

## Global Constraints

The values below are copied from `docs/design/specs/2026-12-16-console-u3-managed-design.md` (the spec governs; the section is in brackets). Every task's requirements implicitly include this section.

**Naming and packaging [§5.1, D1]**
- New service `python/managed-console`, package `zaaf_console_managed`, command `zaaf-console-managed serve --config FILE`. Python ≥ 3.12. Dependencies pinned with hashes in `requirements.lock`, installed with `--require-hashes --only-binary=:all:`. No database, no `gatewayd`, no filesystem writes (the process can run read-only).
- Exit codes: 0 ok, 2 invalid config or arguments, 3 an unusable file, certificate or static directory. The JSON config is read once; unknown keys are rejected (exit 2).
- Config keys: `listen.address` (default `127.0.0.1:8480`; non-loopback needs `listen.tls_cert_file` and `listen.tls_key_file`), `public_origin` (required; `https` unless loopback; the only accepted `Origin` and `Host`), `control_plane.url` (required; `https` unless loopback; the only upstream the server will ever call) and `control_plane.ca_file`, `oidc.issuer`, `oidc.client_id`, `oidc.client_secret_file` (optional, mode 0600/0400), `oidc.scopes` (default `["openid"]`), `oidc.extra_authorize_params`, `oidc.ca_file`, `oidc.algorithms`, `session.absolute_seconds` (28800), `session.idle_seconds` (1800), `session.max_sessions` (1000), `static_dir` (the built SPA, `apps/web-console/dist` by default). `step_up.*` belongs to U3m-c (plan decision 1).
- Health, unauthenticated: `GET /health/live`, `GET /health/ready` (503 with `reasons[]` from `idp_unavailable` and `control_plane_unreachable`).
- Ports of the end-to-end suites: 8094 (`e2e-managed-fake`, `ZAAF_E2E_MANAGED_FAKE=1`) and 8095 (`e2e-managed`, `ZAAF_E2E_MANAGED=1`). Existing suites use 8091, 8092 and 8093.

**Sign-in, session and cookies [§5.2, §6, D2, D3, D4]**
- OIDC authorization code with PKCE (S256) at the same IdP the control plane trusts; the access token (a JWT whose `aud` contains the control plane's `oidc.audience`) goes to the control plane; the ID token is used only at sign-in and logout. No local passwords.
- Sessions are server-side, in memory, keyed by a 256-bit random id: 8 hours absolute, 30 minutes idle, at most 1000 sessions. The access token is refreshed 60 s before `exp` with a per-session single-flight; a refresh failure ends the session with 401 `session_expired`. A restart signs everyone out.
- `__Host-zaaf_session`: `HttpOnly; Secure; SameSite=Strict; Path=/`, no `Domain`; `Secure` follows `public_origin` being `https` (a loopback `http` development origin uses the name `zaaf_session` without the prefix). `__Host-zaaf_login` (`HttpOnly; Secure; SameSite=Lax`, 10 minutes) binds the login state to the browser.
- Mutations (every non-`GET` request) need all of: `X-ZAAF-Console: 1`, `X-CSRF-Token` equal (constant time) to the per-session token returned by `GET /api/auth/session`, `Origin` exactly equal to `public_origin`, and `Sec-Fetch-Site` not `cross-site` when sent. `Host` must equal the `public_origin` host.
- `GET /auth/login?return=PATH`: `return` must be a same-origin absolute path beginning with a single `/` (no `//`, no scheme, no backslash, at most 512 characters, no control characters), else it is ignored. `GET /auth/callback`: any failure is a 302 to `/signin?error=<fixed code>`; IdP text is never echoed. `GET /api/auth/session`: signed in `{subject, display, csrf_token, expires_at, idle_expires_at, step_up_until}`; signed out 401 `unauthenticated` with `mode: "managed"` and `login_url`. `POST /api/auth/logout` returns `{logout_url}`.
- Sign-in error codes: `state_invalid`, `idp_unavailable`, `login_cancelled`, `access_denied`.

**Forwarding [§5.3, D6]**
- The entire browser-reachable surface under `/api/managed` is the allow-list; anything else is 404. In this part, only `GET`: `/me`, `/sets`, `/sets/{id}`, `/sets/{id}/revisions` (`before`, `limit`), `/sets/{id}/revisions/{generation}`, `/sets/{id}/rollouts` (`before`, `limit`), `/sets/{id}/rollouts/{rollout_id}`, `/sets/{id}/policy`, `/sets/{id}/nodes` (`after`, `limit`), `/audit` (`set_id`, `action`, `actor`, `result`, `before`, `limit`), mapped to `/api/v1/me`, `/api/v1/deployment-sets…` and `/api/v1/audit`. Path parameters are validated before use (UUID for set and rollout ids, positive integers up to 2^63−1 for generations); query strings are rebuilt from the permitted parameters only.
- The server adds `Authorization: Bearer <access token>` (refreshing first if needed) and forwards only `If-Match`, `Content-Type: application/json` and `Accept`. It returns the control plane's status, body and the headers `ETag`, `Retry-After` and `Content-Type`; it drops `Location`, `Set-Cookie`, `WWW-Authenticate` and everything else. The console server adds `X-Console-Request-ID`.
- Request body at most 4 MiB and JSON; response at most 8 MiB; control-plane timeouts 10 s for reads and 20 s for writes; at most 6 in-flight control-plane calls per session and 64 in total, else 429 `console_busy` with `Retry-After`.
- A control-plane 401 (`authentication_required`, `invalid_token`) triggers one refresh and one retry of a GET; a mutation is never retried automatically; if it persists the session ends (401 `session_expired`). A control-plane 403 never ends the session. Redirects are not followed.
- Console problems use the control plane's Problem Details shape. Codes: `unauthenticated`, `session_expired`, `csrf_invalid`, `forbidden_origin`, `forbidden_host`, `step_up_required`, `control_plane_unreachable` (502), `control_plane_timeout` (504), `control_plane_bad_response` (502), `idp_unavailable` (503), `console_busy` (429), `too_many_sessions` (503), `not_found`, `request_invalid`.

**Headers, secrets and untrusted text [§17.2 to §17.4, D21]**
- Every response: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`; `Strict-Transport-Security` when `public_origin` is https; `/api/*`, `/auth/*` and the SPA shell carry `Cache-Control: no-store`; hashed static assets may be cached.
- CSP on the SPA and the sign-in pages, exactly: `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`. The Playwright suite fails on any CSP violation report.
- No token, refresh token, client secret, cookie value, authorization code, `state` or request body appears in any log line, response, error card, URL or test artifact; the log has the fields `ts`, `level`, `event`, `request_id`, `method`, `route` template, `status`, `duration_ms`, `subject`, `set_id`, `code`; the access log is disabled. The client secret is read from a 0600/0400 file.
- Values under keys matching `secret`, `token`, `password`, `passwd`, `api_key`, `apikey`, `key`, `credential`, `authorization` or `private` (case-insensitive, any depth) are masked in the diff, the revision viewer and the audit detail drawer, with a "masked" marker and no reveal control; this is a heuristic and the README says so.
- Strings that did not come from the signed-in user are rendered as React text children in `<span>`/`<code>` only, never as HTML, Markdown or links: node-reported `last_result.errors[].message`, `runtime_version`, `capabilities`, `missing_capabilities`, certificate serial, admin-written node `description`, audit `actor`, `display`, problem `title` and `errors[].message`, and `halt_reason` codes. They are cut at 512 characters with an expander, control and bidirectional-override characters are replaced with U+FFFD, and no node-supplied value is used in a URL, an `href`, an `id` or a CSS value. Tests include `<img src=x onerror=…>`, `javascript:` strings, very long and RTL strings in every field above.

**SPA behaviour [§7, §8, §10, §14, §15, §16, D7, D8, D11, D14]**
- Roles `viewer < editor < publisher < admin`, per set or global. The UI uses the role only to pre-disable controls with a reason, never to skip a request, and always shows the server's refusal. A control the user cannot use is shown, not hidden, with `aria-disabled="true"` (so it stays focusable) and `aria-describedby` pointing at visible text: "Requires publisher role. Your role on this set: editor." The sidebar never says a section is "planned" when the real reason is permission. The four editor families are disabled navigation entries for a viewer, with the reason "Requires editor role".
- The URL carries the set: `/sets/<name>/...` is the router `basename`; `/` is the Deployment sets page. Names are `^[a-z0-9][a-z0-9-]{0,62}$`.
- A signed-in user with no role anywhere gets: "Your account has no access to any deployment set. Ask an administrator to grant a role in your identity provider." `GET /audit` answers 403 `forbidden` for such a user, which the SPA treats as no access, not as an error. `/me` is refetched on a 403, on window focus after 5 minutes and when the user presses "Refresh my access".
- Success is a derived state (§10, first matching row wins, 13 rows), never the response to a click. "Active" is the only success state; it needs the newest rollout `promoted`, every registered node connected, every node's `active` equal to the target `(epoch, generation, content_sha256)` and no NACK, and it carries "(reported by the nodes)". A NACK whose codes are all temporary (`RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`) is Pending with "retrying". Colour is never the only signal: every state has text and an icon.
- Polling, no push: the open rollout every 5 s, nodes and set summary every 10 s, revisions and audit on open and on demand; all paused while the tab is hidden, stopped on 401, backed off ×2 up to 60 s on failure, with a visible "Updated N s ago". Two missed polls (or any `control_plane_unreachable`) raise a page-level `role="status"` banner "Status may be out of date. Retrying…" and mark the data "as of T"; the data stays on screen.
- State transitions of a badge are announced once through a polite `role="status"` region; the polling tick, "Updated N s ago" and the soak countdown are not live regions. A poll never moves focus or scroll; rows are keyed by node or generation id.
- Accessibility (NFR-11, WCAG 2.2 AA): real tables with `scope`, a caption or region name and a focusable, labelled scroll region at narrow widths; React Aria for tabs, menus and dialogs; targets at least 24 CSS px; focus always visible; reduced motion removes transitions. Layouts are verified at 1440, 1024, 768 and 390 px with no horizontal page scroll.
- English only; all strings in `src/i18n/managed.ts` (merged into `strings`). The managed console says Publish, Roll back, Halt, Promote, Rollout, Deployment set, Generation, Node; it does not say Apply, Runtime or Gateway-restart. Times show local time with UTC in the title.
- Local and example mode keep passing their present tests unchanged; the existing files change additively.

**Evidence and process [§18, D22]**
- Real screenshots and run logs go to `docs/evidence/console-u3-managed/`, never into `docs/ui/concepts/`; the README there lists what produced them. GitHub Actions is blocked by billing at the time of writing, so the CI definitions are added but no CI result is claimed.
- Commits: conventional message. A local commit is the unit of done; nothing is pushed by this plan.

## Pre-coding verification (spec §24)

Run these before Task 11 (the first task that depends on the C3a shapes) and record the answers in the pull request. The plan was written and replayed against what is on `main` for C1 and C2 and against the C3 spec text (`docs/design/specs/2026-12-15-managed-rollout-c3-design.md`, on branch `feat/managed-rollout-c3a`, not merged) for the rollout, policy and node-extension shapes.

1. **C3a merged, and its shapes.** `GET …/nodes` carries `canary`, `cohort`, `desired`, `stale_after` per node, `summary.cohort`, `summary.generations[]` and the top-level `rollout`; `node_identities.canary` exists; rollout detail, rollout list, policy GET, revisions with `kind`, `rollback_of`, `max_stale_seconds`, and `GET /deployment-sets/{id}` have the fields of `apps/web-console/src/managed/types.ts`. Check: `grep -n "canary\|cohort\|stale_after\|generations" python/control-plane/src/gateway_control/nodes.py` and the response builders in `rollouts.py` and `set_policy.py`; compare with `types.ts` (`FleetNode`, `NodesResponse`, `RolloutDetail`, `RolloutSummary`, `RolloutPolicy`, `RevisionSummary`). Where a field differs, fix `types.ts`, `fleet.ts` (`deriveFleetState` degrades to "Unknown", never to success, when an optional field is absent) and the builders in `src/test/fakeManagedApi.ts` and `tests/e2e-managed-fake/helpers.ts` first. Tasks 1 to 10 and 12 need only C1 and C2.
2. **The real IdP of the C1 example** (Keycloak) issues a JWT access token with the control plane's audience and a refresh token, and honours RP-initiated logout (`end_session_endpoint` with `id_token_hint` and `post_logout_redirect_uri`). `auth_time`, `prompt=login` and `max_age=0` matter only for U3m-c's step-up. A missing refresh token limits sessions to the access token's lifetime (README risk R4).
3. **The Vite production build under the CSP, in a real browser.** Task 16 does this against the fake IdP and found four defects (plan decision 8). Repeat with the real IdP's redirects once, and on iOS Safari (react-aria's modal scroll lock injects a style element the policy blocks; plan decision 8).
4. **React Router `basename` for every managed route, including the lazy ones and the existing `/gateways` redirect.** Covered by `bootstrap.test.tsx`, `ManagedRoot.test.tsx` and the deep links in the Task 16 suite.
5. **`GET /audit` for a caller with only set-level roles** returns what §13 assumes. Covered by Task 7 (`vera` is a viewer on the set only) and the Task 17 smoke.
6. Not needed by U3m-a, listed so nobody looks for them here: `LocalSyncProvider` over an adapter whose `putDraft` accepts a first write at version 0 (U3m-b); the C2 managed-node harness started from an e2e script (U3m-b/c); the IdP's `auth_time` behaviour (U3m-c).
7. Tools on the machine that runs this plan: Python 3.12+, Node 24 with pnpm (version from `apps/web-console/package.json`), Chromium for Playwright (`pnpm exec playwright install chromium`), PostgreSQL 17 binaries (`brew install postgresql@17`, or set `PG_BIN`), `cargo build --release --locked -p gatewayd` once, and `uvx` for the YAML check in Task 17.

## Plan decisions where the spec is silent or this plan differs from it

Numbered so the review can accept or overrule each.

1. **Step-up is not in this part.** `Session.authenticated_at` is recorded at sign-in (so U3m-c can compute `step_up_until` as sign-in time plus the 600 s window), `GET /api/auth/session` returns `step_up_until` as sign-in time plus the constant 600 s, and there is no `step_up.*` config key and no `/auth/step-up` endpoint. U3m-c adds both and the `step_up_required` refusals.
2. **Session cap.** When the store is full, expired sessions are purged first; then the longest-idle session is evicted only if it has been idle for at least 300 s (`EVICTABLE_IDLE_SECONDS`); otherwise 503 `too_many_sessions`. The spec's "oldest idle evicted, then 503" is ambiguous; this is the reading that never signs out an active user for a newcomer.
3. **Health endpoints are exempt from the Host check only.** They still get every security header.
4. **Mutation 401.** A control-plane 401 on a mutation forces a token refresh, is never retried, and ends the session (the user re-reads and decides); a 401 on a GET refreshes and retries once. An unavailable IdP at a due refresh keeps a still-valid access token.
5. **Strict routing.** An unmatched or malformed path parameter is 404 `not_found`; an unknown, duplicate or malformed query parameter is 400 `request_invalid`; a trailing slash does not match.
6. **Confidential clients authenticate with HTTP Basic** (`client_secret_basic`); a public client sends PKCE only.
7. **The allow-list is a table** (`ALLOW_LIST`, a tuple of `Route`s) and the forwarder accepts `routes=` so U3m-b and U3m-c append rows and the mutation, body and `If-Match` path is generic; it is tested here with test-only routes.
8. **Findings of the first browser run under the CSP (Task 16), each fixed with the smallest change.** (a) `src/schema/schemaCheck.ts` compiled its Ajv validator when the module loaded, and Ajv builds validators with `new Function`, which `script-src 'self'` forbids: it now compiles on first use. **U3m-b validates drafts in the managed console, so it must replace this with a precompiled standalone validator (`ajv/dist/standalone`) or the CSP must change; this is a design input for U3m-b, not a footnote.** (b) react-aria's press handling adds a `<style>` element at first use, which `style-src 'self'` blocks: `index.html` claims the id it checks (`react-aria-pressable-style`) and `global.css` holds the same rule. Its `usePreventScroll` (iOS Safari, under a modal) injects another style element that is still blocked: the effect is only that iOS scroll containment is skipped. (c) The `TabPanel` kept the DOM id of the first tab, so `aria-controls` pointed at a missing id: it is keyed by the selected tab. (d) At 390 px the visually hidden text inside a table escaped its scroll region and a grid column grew with a wide child: `.region` is positioned and `.stack` is a `minmax(0, 1fr)` column.
9. **Real-stack control plane runs in a thread** (uvicorn on a free port, as the control plane's own tests do), not as a subprocess. The real-stack pytest is gated by `ZAAF_MANAGED_REAL=1`. Real-stack tests that need C3a (rollouts, policy, node detail) are not written here; the fake-stack suite covers those screens until C3a is merged.
10. **What U3m-a leaves to U3m-b.** The pointer-level TypeScript diff with golden fixtures shared with `python/local-console/src/zaaf_console/diff.py` (D10, R7): the revision viewer uses the existing resource-level `diffDraft`. The Overview and the Traffic map from a draft or a revision (the spec lists them with U3m-b): the set overview is a facts-and-fleet page. The editor-family navigation entries are disabled for every role (viewer: "Requires editor role…"; editor and above: "Editing in the console is not available for managed deployment sets yet."). Explain has no managed navigation entry. The Publish button is always disabled with its reason; "New deployment set" is disabled for everyone ("not available yet" for a global admin). Pointers in errors are shown as text; links into editors need the editors (U3m-b).
11. **Deviations from spec §5.4's file plan.** Managed pages have their own route tables (`rootRoutes()`, `setRoutes(name)`) chosen by `bootstrap.tsx` after one discovery call, instead of `routes.tsx` and `nav.ts` switching on `useManagedSession()`; `ConsoleContext.mode`/`source` and `ConsoleRole` are not changed (the managed session has its own context), so local and example mode cannot regress. `AppShell` gains optional `ShellParts` (sidebar, header, banners), `NavItem` gains `disabled`, `AuthLayout` gains `note`. The Deployment sets table is a new table with a search box (no column chooser), not the Gateways table component. The Event, AI and Networks sample pages are reused; the API Gateway page is replaced by the managed page.
12. **Fleet-state edge rules.** A set with no rollout row is treated as promoted at the nodes response's desired generation (published before rollouts existed). Rollout polling stops once the rollout is superseded, halted, or promoted with every node on target. When the first 100-node page is partial, the fleet state uses the nodes `summary` (refused, generations histogram). Per-row fleet reads in the sets table go through a limiter of two, to respect the six-calls-per-session limit.
13. **Spec conflicts found.** (a) §17.3 says no token or code appears in "any response or URL", but the logout response must carry the IdP's `logout_url` (it contains `id_token_hint`) and the sign-in redirects carry `state`; the tests forbid access and refresh tokens, the client secret, cookie values and the code, and allow exactly these two. (b) §5.2 puts `step_up_until` in the session response while step-up is U3m-c (decision 1). (c) §6.4 says the unsaved draft survives the "session ended" panel and autosave replays after sign-in, but IdP sign-in is a full-page redirect, which discards in-memory state: **U3m-b needs an in-page re-authentication (a popup or a same-origin iframe-free return) or must persist the draft before the redirect**; U3m-a keeps the loaded page behind the panel and has no draft. (d) The spec's "managed runbook" does not exist (C3b owns it): the pointer is in `docs/OPERATIONS.md` and the `python/control-plane` README. (e) The spec says `httpx`; the repository pins `httpx2` for both existing Python projects, so this one does too.
14. **A flaky test that predates this work.** `src/local/RuntimeUi.test.tsx` "greys a stale badge and says the status is unavailable when polling fails" fails now and then under a loaded machine in the full run; it fails the same way on the commit before Task 1 and passes alone. Rerun it alone before blaming a task.
15. **Evidence is committed.** The 132 screenshots (about 10 MB) are committed with the README so the evidence survives the run; they are regenerated by the command in the README.

## File structure

| Path | Responsibility | Task |
|---|---|---|
| `python/managed-console/pyproject.toml`, `requirements-build.in`, `requirements.lock` | Package, pins, hash-checked install | 1 |
| `python/managed-console/src/zaaf_console_managed/settings.py` | Strict JSON config, file checks | 1 |
| `…/problems.py`, `…/logs.py` | Problem Details, JSON log with an allow-listed field set | 1 |
| `…/oidc.py` | Discovery, authorization URL, code exchange, ID token and JWKS checks, refresh, end-session | 2 |
| `…/sessions.py` | In-memory sessions, login state, return-path allow-list | 3 |
| `…/security.py`, `…/static.py` | Host/Origin/CSRF refusals, headers, CSP, SPA files | 4 |
| `…/forward.py` | Allow-list table, validation, header rules, limits, refresh and retry | 5 |
| `…/app.py`, `…/cli.py`, `…/__main__.py` | Endpoints, wiring, `serve` | 6 |
| `python/managed-console/tests/{pki,fake_idp,fake_control_plane,conftest,real_stack}.py`, `test_*.py` | Fakes, real stack, tests | 2 to 7 |
| `python/managed-console/README.md` | Install, config, Keycloak example, behaviours, risks | 1, 7 |
| `apps/web-console/src/managed/{types,ManagedApi,managedErrors,roles,untrusted,discovery}.ts(x)`, `src/i18n/managed.ts` | Pure layer | 8 |
| `…/managed/{fleet,usePolled,useNow}.ts` | Derived fleet state, polling, clock | 9 |
| `…/bootstrap.tsx`, `…/managed/{ManagedContext,guard,DisabledWithReason,managedNav,ManagedRoot,managedRoutes}.tsx` | Mode discovery, session lifecycle, shell, navigation | 10 |
| `…/managed/{limiter,useSetFleet,usePaged,ui,managedPaths}.ts(x)` | Fleet loading, shared UI pieces | 11 |
| `…/pages/managed/*` | Pages: sets, overview, Configuration tabs, revisions, rollouts, policy, nodes, API Gateway, Activity, My access | 10 to 15 |
| `apps/web-console/scripts/managed-{fake,real}-stack.py`, `playwright.managed{-fake,}.config.ts`, `tests/e2e-managed{-fake,}/` | Browser suites | 16, 17 |
| `.github/workflows/managed-console.yml` | CI definition | 17 |
| `docs/evidence/console-u3-managed/` | README and screenshots | 16 |


---

### Task 1: Console server scaffold: settings, problems and logs

Spec §5.1 and §17.3. Creates `python/managed-console` (package `zaaf_console_managed`, command `zaaf-console-managed`): the hash-pinned install, the strict JSON configuration (unknown keys exit 2, the C1 rule that a non-loopback listener needs a certificate, `https` public origin unless loopback), the Problem Details shape of the control plane, and the JSON log whose fields never include a token, cookie or body.

**Files:**
- Create: `python/managed-console/README.md`, `python/managed-console/pyproject.toml`, `python/managed-console/requirements-build.in`, `python/managed-console/requirements.lock`, `python/managed-console/src/zaaf_console_managed/__init__.py`, `python/managed-console/src/zaaf_console_managed/logs.py`, `python/managed-console/src/zaaf_console_managed/problems.py`, `python/managed-console/src/zaaf_console_managed/settings.py`, `python/managed-console/tests/test_logs.py`, `python/managed-console/tests/test_settings.py`

**Interfaces:**
- Consumes: Nothing from earlier tasks. Python 3.12 or newer and network access to PyPI for the hash-checked install.
- Produces:
  - `settings.py`: `Settings(host, port, tls_cert_file, tls_key_file, public_origin, control_plane_url, control_plane_ca, oidc: OidcSettings, session: SessionSettings, static_dir)` with `.secure`, `.public_host`, `.redirect_uri` and `.read_client_secret() -> str | None`; `OidcSettings(issuer, client_id, client_secret_file, scopes, extra_authorize_params, ca_file, algorithms)`; `SessionSettings(absolute_seconds=28800, idle_seconds=1800, max_sessions=1000)`; `load_settings(path) -> Settings`, `parse_settings(document) -> Settings`, `check_files(settings)`, `ConfigError` (exit 2), `FileUnusable` (exit 3), `is_loopback(host) -> bool`, `DEFAULT_LISTEN = "127.0.0.1:8480"`.
  - `problems.py`: `Problem(status, code, title, *, headers=None, **extra)`, `PROBLEM_MEDIA_TYPE`, `problem_response(state, problem) -> JSONResponse`, `install_problem_handlers(app)`.
  - `logs.py`: `FIELDS` (the only keys a line may carry besides `ts`, `level` and `event`: `request_id, upstream_request_id, method, route, status, duration_ms, subject, set_id, code, reason`), `log(event, *, level="info", **fields)` (raises `TypeError` for any other key), `library_logs_as_json()` (a context manager that turns uvicorn and httpx logging into the same JSON lines without URLs or bodies).

- [ ] **Step 1: Create the package and install it**

Create `python/managed-console/README.md`:

```markdown
# ZAAF Gracia managed console server
```

Create `python/managed-console/pyproject.toml`:

```toml
[build-system]
requires = ["setuptools==84.2.1"]
build-backend = "setuptools.build_meta"

[project]
name = "zaaf-console-managed"
version = "0.1.0"
description = "ZAAF Gracia managed console server: OIDC sign-in, sessions and an allow-list forwarder to the control plane"
readme = "README.md"
requires-python = ">=3.12"
license = "GPL-3.0-only"
dependencies = [
  "cryptography==50.0.2",
  "fastapi==0.165.0",
  "httpx2==2.16.2",
  "PyJWT==2.15.1",
  "uvicorn==0.55.0",
]

[project.optional-dependencies]
test = [
  "pytest==9.2.0",
]

[project.scripts]
zaaf-console-managed = "zaaf_console_managed.cli:main"

[tool.setuptools.packages.find]
where = ["src"]

[tool.pytest.ini_options]
testpaths = ["tests"]
filterwarnings = ["error"]
```

Create `python/managed-console/requirements-build.in`:

```text
# Build backend for the editable install (pip install --no-build-isolation -e .).
setuptools==84.2.1
```

Create `python/managed-console/requirements.lock`:

```text
# This file was autogenerated by uv via the following command:
#    uv pip compile pyproject.toml requirements-build.in --extra test --universal --python-version 3.12 --generate-hashes --exclude-newer 2026-11-30 --output-file requirements.lock
annotated-doc==0.0.7 \
    --hash=sha256:0a30ef8f5322a4173720ae6712dc9a5e58f5a19868f3f167b4b5778db066c2b5 \
    --hash=sha256:6bc31bbbec6dfaaedc1676dbc11dbda96fe22a2b5c400e9ebad113fec44a9dc6
    # via fastapi
annotated-types==0.8.0 \
    --hash=sha256:13b2beaad985e05e2d6407ee4c4f35590b11f8d693a258a561055cac8f64cab7 \
    --hash=sha256:f072f4d804ea359e4eaf198b1af7a8b0943881a87f31bb764f8bf219bb9419e0
    # via pydantic
anyio==4.16.0 \
    --hash=sha256:59bb03251907983d1603d27c3087ddb1e93299ea2163adcdba37899a4fb12ffb \
    --hash=sha256:c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026
    # via
    #   fastapi
    #   httpx2
    #   starlette
cffi==2.1.1 ; platform_python_implementation != 'PyPy' \
    --hash=sha256:046bfc24911b37851ee1b51aab8bffe713d89c68c6a057b09484ce9fd5f69b4e \
    --hash=sha256:06c72bb76605a4b0cd0aad6930b69d4baf7dd5d806cfc409b824191099700e66 \
    --hash=sha256:0beceaabe56af686895136a2de78db54ecd8e4046b236b8fd6d6cb61389e9bf2 \
    --hash=sha256:154852545011f779917b11c78db2358d095da62a9a172b78ad0a583ee5adc0d0 \
    --hash=sha256:194cffa889098ced9976c3fc6340305e43f6303657d298da55366907c05c22d6 \
    --hash=sha256:19ee6127ee34de7d83ce3d371ebc5ed91addbdcc39f9ab15ce4eb35a4e534971 \
    --hash=sha256:1a18a57b58cfb21fc28d72e876acf10eaed67a1ed96226f92af4df681d571c4c \
    --hash=sha256:1aa5645c30469b09530c4ebca77ebf8f17618293c58f8549cb1a543a50236e7d \
    --hash=sha256:1dea0e4d7d4f11f619fe8c1d76caf49e24405b4b5743c0e3be16a500ecd930c9 \
    --hash=sha256:208f941bb9d18e768138677f0a6d2ce01f590df56043dda1df1535ac57c88517 \
    --hash=sha256:210019b6c7cf07f081b4c54635c8cf744377001350e29cc0f81c4377b4797735 \
    --hash=sha256:246fa40ce8645a614ff682e0b70f37134e460eaf93a775e0cbe3cca585a67a80 \
    --hash=sha256:25792eac27877609e7bb06d42ff88278a6624fff2ba9bbb523c09616b117e80f \
    --hash=sha256:27350daa11d4f10c540e6e89dada4c54feb7256ad03e9a4dc075ebad7ba360d1 \
    --hash=sha256:28907ab9bfb6aa13184cfc17c6b8e1023c5ab6fd7076d8c20a35e59fe04f8f29 \
    --hash=sha256:2ae64be792b8966f2c69538199728b290e34726562896df1e5dc8ffd8d8188e8 \
    --hash=sha256:31348097ff5bbe827ccc41795d4dd099d9f0625e7def00ee653c137a490c2a6c \
    --hash=sha256:3143d81e29e1e20a9ce10901ec369012947876596f75a222235965f2b7ae832e \
    --hash=sha256:3222ba5d678f80a030e6afbcc33dc1ae5cb45facabb61cee2c7016b8432fde48 \
    --hash=sha256:3311ed60d36f83378794e1009ac6258bafbf81f7888b4caa7b35a521e3f95813 \
    --hash=sha256:334644fbac4eff73d985a17a91226df55d0f394160c4cfb880e084c8f7161cac \
    --hash=sha256:34e261f78cb6ceaaa36f42f2613f4380d94d9c759a9c73c769ee6e0247364632 \
    --hash=sha256:363e05fa78e15116c3c32c210ee36884fd6b9afa6d440e47112c3bd511d64cb6 \
    --hash=sha256:398aff33cee2767e3e781d2554c54bd0dff386bb437581e0d8011fde1a942ec1 \
    --hash=sha256:3d22a20b1fb1632cc72c22f95f7b0d2961c3e1c235f245ba4c606c4771035659 \
    --hash=sha256:42a494cee34437f05546455144f2b5d9ac09b1face62bcfce597d2e521066688 \
    --hash=sha256:42e2f76b9455f5a9a844f770bf3e200ed3da0e15f5df3db9c31fe80b04b3d004 \
    --hash=sha256:42f6930c31dc7f50732c9ae793c2786c7b6b044195967bbdde40bb9be81c4cc0 \
    --hash=sha256:456a61fa52d579ebf9df2e9552ead5129855dbaff6c1e5a9b1bc408809bdc062 \
    --hash=sha256:471cee653ae88de62096552e6d24ccb4a5adb8c8c9f10b5054d0122c15bf2779 \
    --hash=sha256:49cbc70e6542d4ccccb936558d1064a8012541e78f821f955cff24e357776c94 \
    --hash=sha256:4a7c934f7360e8cd64fe9efadcbd10c7c6364f531e432b9a4bf5ccbc9e0e8b50 \
    --hash=sha256:4be96343e422f2dfcd12ab5c9f5aebe03f82f737c6bffeca6830b3875cb44aab \
    --hash=sha256:4f42141fc14250de6dde5ee7ea4432be017252d91f19c5ad043c084cea629cac \
    --hash=sha256:507a24c282e0f42f8ed737cf048572cbf580468da5555764a8331735e9c736b6 \
    --hash=sha256:51b31d1c98274844cfd7838ce00bfc27c7423a4dc00fc0772fc3331c2cc90676 \
    --hash=sha256:58acb8ab8e295e6c5ea12f888cbb13cf21511ef2a3303a23f4325c29d17fe5c1 \
    --hash=sha256:5a59cc1c4442bc3d5c703bf720b51138d0bfc173618807c9ee2490a7541dd3d9 \
    --hash=sha256:5bb4e7ea95dcd6a014a6fef62e62467d67d8e582326443f3d68e71d6320a9fcf \
    --hash=sha256:5c58fe613dc5e5336357eff555824a314d8e43282600435c8d1cb6a7a2fedd13 \
    --hash=sha256:5e7cecbaadb83884793e05828cee59b210b24583b9c7425d0ba6a754fe22eb4e \
    --hash=sha256:616f097f2fe415bc92a247f02e11f634e1f9e9a83d327e3c915c15089c87869e \
    --hash=sha256:63bbfd5ded17c4840ac07cd8f1c21ba9d9708141f840b324f422f41b207e3973 \
    --hash=sha256:64faea20f4e2613363a1a9b9c7dd73058f3ecd00133a511e72ad7c511658f527 \
    --hash=sha256:661c298b4821edebead0c91edd2b00374d67ad7c5a1f7a91d4442633b79d6a72 \
    --hash=sha256:68e62fe11f30d5ca8289242866f0a5291402d8529ca2178ab8afc5c9694ae890 \
    --hash=sha256:6a8dddef476fab96d066d578fc88526767b836ab5ab21754e1d5bf3879c31c7c \
    --hash=sha256:6e192623c49c94421616a5778fba35cf0d5a8d000650c1967ef4448ee5cdd990 \
    --hash=sha256:7225e4514edb64eb6740324353e0da0711954fd8d7da4576755b1c6e09b697cd \
    --hash=sha256:75f80557d1389eddbd0de2681f6a390a0c5338c31ddaa821381c203fc3fd50d9 \
    --hash=sha256:770de9db11e84213beec501cfcaa013b019820ca881e03344dea5844f7876d94 \
    --hash=sha256:7750c6449dff7864bb9bb27ddfb0267756189201a3afc911d82b3caacd70dfc3 \
    --hash=sha256:7bde5e4cc5c10140859842b9d383af292b22639a4dffb725314baf45968cef80 \
    --hash=sha256:7ce713ace7c0e4520535b42b77eaa742c16dab813978064913e5a3cf82973b41 \
    --hash=sha256:7da0c5eff80f0197f3b3d1232ec5a682a9325f4ae9016a78f5f5ca35f9ced1f5 \
    --hash=sha256:7dbb61fe3a7699468030f71bbe5f8a0e326a151daa91beb11a6fc1f980c55e1c \
    --hash=sha256:811bd1e21d32de12efca32393a0ab3f5133b54fce9bd44b8bd77ab07da14bf6a \
    --hash=sha256:8ef53b2de9bcb9197d31854256575d59dbac0cba72ac627bb291ef5eceb74be4 \
    --hash=sha256:937c0052c05a31ca1daf18de3158eed4dbfcb9cc107adbea227728d647be701e \
    --hash=sha256:9d2055050ea716bd38b7f7f1579c275386646b4894c155a3e2f3cd62ed41b7c6 \
    --hash=sha256:9f8d177621de5cb38ee3e731eda45d421db093ec0739f46a5594babda7987a98 \
    --hash=sha256:a2d7755bef5a12ed488f4ef1f1b69ee9191d7396083b755a5d2295f6edb4768b \
    --hash=sha256:a48d62ab9d6f4f98c983223a547af44be6ca3691074c31cecced6facd3ba2dc1 \
    --hash=sha256:a4f00aa42f75d6e4595e8866e748cc1705adc0cddfeb2ca86d0d03993d63ba03 \
    --hash=sha256:a6e721d4b0e45d5b65e87534470e67b18dcd092c83f68fba09f152b9cbc061af \
    --hash=sha256:a730a083190634c65cca36ba5f489531576ebd79bcd5c8e172130f6453127231 \
    --hash=sha256:a931079504ecc49efed7744c476a5c343a92fabf66dec2db95edb1b2fdc770e2 \
    --hash=sha256:aa9511c62d14da7aacc9b4bf51f3f697a621e83b2d6919008243c3aad168eea3 \
    --hash=sha256:ab36d55f9ed2d067327667c2fea18dda018eb628dd6347aa01dda6cf1f5d3836 \
    --hash=sha256:ad2c86c495b899d862ea0f4b42891b8713a3bd45dd4105c7fd51c2a72f39f3a5 \
    --hash=sha256:aeae0e330c9f6acd681f647d46cefd30c29f93e3392882e792e82080c9691399 \
    --hash=sha256:b0431303acaea1089ad4b3e9ce4e6518193def1118d4073ca848635ee4ea2e96 \
    --hash=sha256:b5bdfd1c873d4e093aabc0ca84c4ca6dbc4f752afb5c86f146d9742580c9da2e \
    --hash=sha256:baed1e86cc735622097354b9d1281406caf42ff42a886d29faa8e8d1630333be \
    --hash=sha256:c1453022f490d2459a11819d83ad1d586e9ff65a12ac3e705ffebd46d3685dcf \
    --hash=sha256:c26608d2222fb1e94487e4a387d85f13eb55d5ed725cb25a0c589ac4ee60e7bc \
    --hash=sha256:c7659f22557c5a0bc4855cd635f55edec690cc008a40768527762cb9fb263455 \
    --hash=sha256:c8c69575568085ba0b1b10c0249d779a214aea6f6522e949a0fc9fb0fcb449d0 \
    --hash=sha256:c8d2c9fd1f2d16f780d15127abb050d13d1a76c03a4bd87d7e4980e45e511e12 \
    --hash=sha256:ca82be1a1d406ecfe1d25dc16cb33488e5a16bf4438c9fb590484ea29d92478b \
    --hash=sha256:cc572dace3f60ef98d7b12ff411d20f5362feb31a0439eab0085bbfd349982d7 \
    --hash=sha256:d18e5ac0f2f03f4f518d3e23db0f0cad7faa1da8620e9c09461d443bbf6e6692 \
    --hash=sha256:d28630f5854ab07ab1fd4aba756de52326c82e6be15d414b12793f1975048b54 \
    --hash=sha256:d9c275eaacd24aa73f94ffd6de08fc3f932424d8b6c376f4bed7cde376fe7bc3 \
    --hash=sha256:da0e573f9f97159390c89d9f1a9e41908b66d408cc5b58d08cf3847d844c531b \
    --hash=sha256:dd31f52ea1086513bb9df30f8fcee9b8918323ae067a3d5b78bc826a000712be \
    --hash=sha256:dddad92b554513a31f272570678ba307fb9f618f05e3d4a5eacafff9eae03e1d \
    --hash=sha256:df423d40ee8654634421812bc3b196da3f9bd7d32929da813f8394c4348a5358 \
    --hash=sha256:df913725b79db7bcf03448f36b7bf8815363417d5b58deecf9305e3e30f0f21a \
    --hash=sha256:e0bcb7e0f677f543555d2adff3bf19c05f66cdb4796e5ff602442ab2fe3c4ef7 \
    --hash=sha256:e2d65b31f36619cda3999b78b2aa9632e76b78448e7a56fc4240824200e7c4fc \
    --hash=sha256:e6e8cff14d6fb0be70a09c0bdc58096f501952d04624ebf867e0e56da2df8960 \
    --hash=sha256:f16c709686a78c727bbbf059f92b0bf41c6fc60deec706d2dc19f529175a6125 \
    --hash=sha256:f24fb43132a4c6b4cb4eb029492919b2db645be6808d738f244fd146c03c32cb \
    --hash=sha256:f53e442b08449d42821fa4a4fba000095af9f62742a500f978a9f557ec44339a \
    --hash=sha256:f5cfbc5fe74540d335175b656c725d74d90e3730c626d92575eea35029d9afaa \
    --hash=sha256:f81b3b8f3d4e343550fa4baa0e479bba9f2d29ce9c2e9b51d1ce1718d7442fcf \
    --hash=sha256:f8ec5e643a9a937f64e1999eb9f75d072263751912dc5cd06d3c85f8f44be7c3 \
    --hash=sha256:fb92203a88b3d3053034db775110081c49d28be6551923805e039924093761e4 \
    --hash=sha256:fcd22650c908d7b7da162bbfaab594a1227a15d1643a98c68b122ac642fa2264
    # via cryptography
click==8.5.1 \
    --hash=sha256:8bb5376d2006950386f8c6427613334a2acadc5f559cb80e638d00b4df957e37 \
    --hash=sha256:9bbfada76703fd1d784b83eea012e3e8c6a001a876543ef104fa56aaaeb072b4
    # via uvicorn
colorama==0.4.6 ; sys_platform == 'win32' \
    --hash=sha256:08695f5cb7ed6e0531a20572697297273c47b8cae5a63ffc6d6ed5c201be6e44 \
    --hash=sha256:4f1d9991f5acc0ca119f9d443620b77f9d6b33703e51011c16baf57afb285fc6
    # via pytest
cryptography==50.0.2 \
    --hash=sha256:0ddc924c04591c2811ca024d62ecad4f7f6f08af8939c211438f48a16bd23602 \
    --hash=sha256:0ec5f09541743261e66e291b4a0cbf0fb2997aeaab6d9e9c740b9dba1b58d1c2 \
    --hash=sha256:0ecbc5652bdb6fc9eaf89a7d196e20941adfe812f43bc4ca05d9150496821047 \
    --hash=sha256:1981f1db4630889b9ef7803fadef12b056f428cb6b85c27ba57b774793b6093c \
    --hash=sha256:1ba34f04897fcdaa73f74145c25f3ec146fbd56593853e88adc2e811303c5f42 \
    --hash=sha256:241449bf940a5d27309bd317e6f9a2af6932113818bb2b8f5c59ddc7ef16da18 \
    --hash=sha256:25784ce8b9621c90c643efb9e1e2162ab3b0224cae446ad5e70e7fcb1ce18b51 \
    --hash=sha256:3dc4fd8058cea1644971207d530e1a03a184a805ffc8ebdddf0599d78a331b81 \
    --hash=sha256:4061c0079120205fb760c58acab6443e217307dcf05e3702cf970e0689972856 \
    --hash=sha256:4a20ce1e5cb4284a86692fdcba7cb8754185c6b2e5c56fcef3751cf451d3cdc2 \
    --hash=sha256:4e81d95e5bafc2d6e34e4bed780e53e4d5b9a2f928573428aa4d35fbec1eb0de \
    --hash=sha256:58a0c478eeca76fe5e07993c5a0703def34a6dc6a0cda4f5564639b33112ffe7 \
    --hash=sha256:58ddb5a8e3179d12f19e4ea34d2d32e9d63a4baa142c875c1eb59f41b7243acd \
    --hash=sha256:630ebfea3bf689d075f82316324ff7433dc447fe6bc1bfc76524b74b4a9567d2 \
    --hash=sha256:6f8700550aa1474a91e5dc07049c46f98b423b5b1ddd0483e0b51362eeeaf5be \
    --hash=sha256:78198641e5be9521beea5aa782bb551a58068d10e6eb04c9c680c1b69f2e7d45 \
    --hash=sha256:79def8d059362e7831389ed3be0ecdf58a89386e1271e35dd9f5af84e81bffd0 \
    --hash=sha256:7a8701d6b584d76e909e3d305b7d126b41439876a5aaf76cddc67fc230eafa2e \
    --hash=sha256:7afa5a6602a9f29af1f3a2965f831bae7c9d5d597b7cbb716d41ab3b7d89879c \
    --hash=sha256:7b46165bb56eb4704e2eaaf86f3c940d19154535d9b0ca7d6d590b04060e00d5 \
    --hash=sha256:7b75de3c8b3be1cdb1052747c929440c3eea46c1bc2cb8a6e3a48388e9b7b452 \
    --hash=sha256:7c6d0330c472d96f6a6afe24d80dfdf15176c33096f0a4397ae4c60f3dd3be48 \
    --hash=sha256:828d49b0ff5a0e3975865571c5d91dbbdd0d38d8289b249a163e9425413a5e05 \
    --hash=sha256:84f964e537f916e2cc85199e5a88742e964939b575ac8598b3f9d6cc416cdaf1 \
    --hash=sha256:85d0d9a31b9098e98534226d5686b47264b95e62ce459dc2e62fdfc809f9fe93 \
    --hash=sha256:87e9ce85beb6b328ba370cc6e6aea483c92617b4c95b1d33a49297eb662bfb04 \
    --hash=sha256:8c71ba2cd31fc93748c38e1b613200ff1c2665cbfd5341fe3a61cfde35a1430e \
    --hash=sha256:92e665960f25fcdc73725b9cec7a3824f279ba97a98653afe9ffac2e43668f67 \
    --hash=sha256:94e5e9f108ee10471288214d3d233fbfbb492840a8457eb85178d643ddeb32c7 \
    --hash=sha256:9c8402a82ea0dc4ceeab793db05f0fafa8ca139ca34fcde5df0f596103c74107 \
    --hash=sha256:9dab55f57c74c3cad24c323bacbbd04be4705ba6eb0d92e920b1fc4837ed5079 \
    --hash=sha256:a582ab2ae1d34f67112cadc86702774c9ea4374df6bca6afe672817203c99134 \
    --hash=sha256:a6557e5f38e065ca9fbdaf7cfc7435ecb1d113aa81a022d1b51921ee7432e227 \
    --hash=sha256:a9f7355e6fab51f6c369b86fb7571cffa05edee2c2121e0380a37fb9ac1cd5c1 \
    --hash=sha256:ab50ee449bf968271e820086f10a33d101dd060370abc10bcd22279be2656539 \
    --hash=sha256:ac9ed99d81760c62fe89d5f0815cdfa1ba9a35141cf30f1c2d044f04b4803d2e \
    --hash=sha256:b13478603dcd0a2479ff8e87e2c19a7d525734686fe3c49542472293a204212d \
    --hash=sha256:c423ab384a46c4dff7217b2ea5ba2e11cffdeab6441acd04cf65a369caf0366c \
    --hash=sha256:c5e67125c7dca78d199ec4e116aa93dbb83494808ecbb8211a2cb09b1bf41dbd \
    --hash=sha256:c71be1cbfa5cd9a41ee452acf1eccd82b2c05950358b106ec8ceb83411d1a020 \
    --hash=sha256:cbc8738fd8526d80f35cb3a40d41f41a2e7030bb3b18b09a6778ef63d291c2fd \
    --hash=sha256:ce47f66801c20ec6c6632453bb5960fe38939e9306970b48b3a5a26de7745d94 \
    --hash=sha256:d370b8d1dfcdf7130178137f6fbee6140774a1acc6cacefc4b42643ec11d0a3a \
    --hash=sha256:d38cdff612d06fa6a32840d5e1b1f7a27cee4a349aa9085d94a67789d6bfd408 \
    --hash=sha256:d8947001be83df1394050758ce0e745dd74fb134eef0a4b5124208dfc3a68c37 \
    --hash=sha256:deb9fde5c60e437ee4821bc9bc39ff31b42135c27e1dc61ef0a629389c1de62e \
    --hash=sha256:dfe9763530994147d9af1def057a5b9658b00e8f8fe8743d144d1e0911c2e454 \
    --hash=sha256:e105ab60406787da31fccc883fc0f733af1efd78f0136a4599692c4083a73d0c \
    --hash=sha256:e275096ea1e60cc595cda2836fd4a6c725d1125108b868be17f53684d164e2cc \
    --hash=sha256:edc3342adf8f697fc5f59c887a304356f147b397809440ed64e2fa6af2f50f37 \
    --hash=sha256:ee247f5c245c9a2fe7c8e2214e295918838e44e00a45a6718451e4004219e767 \
    --hash=sha256:eef4c2f3423810b3070ab391f85436d2f8bbfcb286ac15cbc73190b3563b1f1a \
    --hash=sha256:f21e8a22c8605750c7af886bab299a363721264061b4ac0a30efb73cfd58efc5 \
    --hash=sha256:f265528741e048bce55c3463ed721fb0aa45a5888d8add8cfeccb3035451bbdc \
    --hash=sha256:f2f9bd7f90c64fe89253f0a2c05e3c4856072660429ce8831b4235bf29403a67 \
    --hash=sha256:f785f6161f202ab04d8ca194158968798e480ca058943907972da5f12e2881e8 \
    --hash=sha256:f9f6143a8c75945eb960d9eb98905a441394abfa24afaae239d514ffb2586480 \
    --hash=sha256:fa8f5efb344d6908a1ce62f4a24e2e5780f825d6f53f5f50ec5ffacac72936cb \
    --hash=sha256:fdd28f912fccfec1846a94e2e1e8f9b0012f557f0c46fe4f3eb0d7a87afcf90b
    # via zaaf-console-managed (pyproject.toml)
fastapi==0.165.0 \
    --hash=sha256:896f48462042bb4f162147eb8fac7e858753dc1f486765709baf105d70e4fc5b \
    --hash=sha256:dd94d4128319c1e1d50535ab023ab698f850a4d2822f0e181747b46f4ff3c0ab
    # via zaaf-console-managed (pyproject.toml)
h11==0.16.0 \
    --hash=sha256:4e35b956cf45792e4caa5885e69fba00bdbc6ffafbfa020300e549b208ee5ff1 \
    --hash=sha256:63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86
    # via
    #   httpcore2
    #   uvicorn
httpcore2==2.16.2 ; sys_platform != 'emscripten' \
    --hash=sha256:16051ae2a42f776007543f32de9349a317b23d2cbb4e1456b4bac0e88b87419a \
    --hash=sha256:6c519d0f7b44f7269fa9bbb4d2763db395a4a2370f046d8e8e0a4b38227815d2
    # via httpx2
httpx2==2.16.2 \
    --hash=sha256:748b615678f07d8e3b183efe81ad13b655ca88bfc56ce4589219b2d442860574 \
    --hash=sha256:f05c13aade4c45dbf1c9060647a1058f0acad62398fad96e741269edb33d46f5
    # via zaaf-console-managed (pyproject.toml)
httpx2-jsfetch==1.0 ; sys_platform == 'emscripten' \
    --hash=sha256:70a0e3eabfef7cce5ad9c629f7d01ca05e418f586646f4ddf14782e4c1454c60 \
    --hash=sha256:cb916b707601e69a07721aabc8f3f6659be3a6893bc1ff5c6f9e02241df2da32
    # via httpx2
idna==3.20 \
    --hash=sha256:a7db850025b95ded1eae8a46181a1a6c56c92c96f0e2b005d9ff8dc0210cab44 \
    --hash=sha256:ab7ae7122974553370f0bdb919e1a960b2cd1bc1ef0276416d896db81c14582c
    # via
    #   anyio
    #   httpx2
iniconfig==2.3.1 \
    --hash=sha256:67f4b9c50da0dedf52af349e7749a80a9057a5031199791b906c3bb3ae878960 \
    --hash=sha256:9121e2c1fdb355232495be3194c8dfe87ccc2d5dee45947b78e68f499790d7a7
    # via pytest
opentelemetry-api==1.45.2 \
    --hash=sha256:2cbd737377e710ee740d261c94e93fa0f08e6d037c18f17513cc0a2d94479a34 \
    --hash=sha256:d7b0008e21e5fd61cbe7a7f34ca3b6905a78ab677d9bc395e299359c75cda6b4
    # via fastapi
packaging==26.4 \
    --hash=sha256:81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2 \
    --hash=sha256:c4b671c41ddb9bf26e543c37723610d28fb6bf7affc4da17cf048d419d2c062a
    # via pytest
pluggy==1.7.0 \
    --hash=sha256:7dd7b0d8832ba3cb632c306926ded123429211b83641b35dc5c41ad2d34f9bec \
    --hash=sha256:d1eaa46ebb595891b860ab086b4d09c8588af65ebd4361b8e8f4bb8920b90ba8
    # via pytest
pycparser==3.12 ; implementation_name != 'PyPy' and platform_python_implementation != 'PyPy' \
    --hash=sha256:a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e \
    --hash=sha256:f03387877eab82ce01bbdfd0ba7252ee55a90b1c708d5129e2ce915475cf1db6
    # via cffi
pydantic==2.14.4 \
    --hash=sha256:653a2ad9f6d8858529c77c72717d0ea991d6c6837fe683246b2f4b2bbfc3fadc \
    --hash=sha256:7c19f1d46f8accf55a4617a6116e1ade64840870f397b846a2c53fb9019414ba
    # via fastapi
pydantic-core==2.50.5 \
    --hash=sha256:004c784d4642bd1112a9fa9a022543aa17793fd32004f7e903ee97df2086bad4 \
    --hash=sha256:00598ae680c6e4a17cda01910e49c0da8ce15610505e6c57cec3f15d83daef88 \
    --hash=sha256:008de9d97f2b0c8e596fb5d93d49b63be158e8be5ac35856903b338cbcfd21f3 \
    --hash=sha256:041f4730fa7a8bf975e88436d439bdc72f3f16e584a470ffbe47392628d99de6 \
    --hash=sha256:05815bbe2c7bec58d1ce456cc0a98f368e6ef9345b1d9311f42b814d34ad7086 \
    --hash=sha256:07a62d44515d674d750cfd86b7ce1dd93111be870f378d7c27b37aeb78d0cb4a \
    --hash=sha256:09c732c097816c89d46ddb70f89d72e853e3a1bbac6475961c60a88aad9fe612 \
    --hash=sha256:0a7d599d0c5afbab98c0e4441f5b76163c6fcfd2ecf73dd6418e468a7ac452b8 \
    --hash=sha256:0c9f0002e4ec37db931e4ee8b7dafab2c7288ef66354e74fe16484e60eac6616 \
    --hash=sha256:0d4edc3350e21e0ef773ef9395227ca072832f05e484cadcf4d8663b63a231c0 \
    --hash=sha256:0d6e614776c8c99495dcfc6ce8f826277fb4388a5e5cbee23c199cbe39e6dcb3 \
    --hash=sha256:0dd037d96e98f6db8b69a44ab7d5c20a07fb0a2051775746a9e1b5fc8f52867f \
    --hash=sha256:11806d9b4888f1645d74fc24237f21dad559b42fb8930481b3df414997be6ee5 \
    --hash=sha256:12178e58af383bd4c32b2fe141188bc7e540c5eb33ad550856fa5863b4c31bd5 \
    --hash=sha256:15124b48e0acb6d24664690e052d50be51901286886bc124090960f1df869f30 \
    --hash=sha256:159f6bc1b616e0ca0938eb568d87ca03c633d6f06306ac47b9c3e5dd8c14d39a \
    --hash=sha256:1793ec63c8f247131aa4dfc8c4da645b9c5872cf26b53ce240f143f59ad116e4 \
    --hash=sha256:1d53befcfd415bd9212e685372c825e62f29b83820db78512c9d3659f13d29e9 \
    --hash=sha256:1deb966176b1b66be4281c83f10a0b6b1cecedeb25f53ee894bf27b22376facd \
    --hash=sha256:1e740886083ff95530d694e6a3f09ed914bcf92a496d16acd307c6c3484fc36d \
    --hash=sha256:1f22c36d952f33bac936273ca0be115693a1d7c1c9496ca7d699e6a338656d6e \
    --hash=sha256:20337f547d79911457cd4739bb6699213a53089f946af87633a48fad3f74f5e1 \
    --hash=sha256:22f5f0c37251611191a55e801a5150aa21f348fa10eac8eac9fa43c29937a7b1 \
    --hash=sha256:24d23de96195ff9637e5940a7fbde3bea6a355b26fb5f491737dd803aa5d5a93 \
    --hash=sha256:252ce30d79b47954cc3a49f8a0d812ac24a356627391fcec90a68733c755707e \
    --hash=sha256:27bc22dc8d50335bc62296261a7dc4c2572149910ba7c274ef0f945b5be0d570 \
    --hash=sha256:2cb80e0323b31d4669c4d72a466d99c885e13deb06205aa079ea6594e7ad1ef8 \
    --hash=sha256:2d785ae9ff0ac485567f27f4fc53712268916e04be4a590160e5bf55b096225a \
    --hash=sha256:2f0a86887c644247eff4cc7b9e609042a49833dcd72f84574e7b8beea89729ab \
    --hash=sha256:2f5f29ff80ce0cf93102198cddebdbb3411881de177359c770e5c9c99495a6b3 \
    --hash=sha256:2f6a8c9b8647378c0dc128805e6b98da39d36019a0e7cac134badeaedb14f849 \
    --hash=sha256:302517f9f5589e07ead02d38fbb443947a211461b39b18f46948b20941fa8d98 \
    --hash=sha256:30988977d38909df645183a9869a9d12211485639ac4757de18585f0ccb6f3dc \
    --hash=sha256:3129b52ee2861d0270db8bd140fc9b53ee9821247ca47fda2613a899ce9a1ea3 \
    --hash=sha256:372f4ab3e67b2387871950cfa27d94d644c3475e650836ea52e25c2e4fbd7975 \
    --hash=sha256:3cf575867ecaf89aca440e5a4253d2facf1ca37bab30a4e8c205ec611228126a \
    --hash=sha256:3f800fc0f304f3b0e09d07d4287f9f0bc9bfe5319d1d7cabeaf265737c516083 \
    --hash=sha256:40d5da89a632e6c6c938f93fdf54c534882d258a80f51ccfe1650cdedc12e82c \
    --hash=sha256:43917f090dfda561575a72f75814f76a0680964b70d7b44c84e44d217bdeade7 \
    --hash=sha256:43a6eaee9eeac4a54f2ff6567e1b0ec51651b37a40d862cab2e6fd16109e6528 \
    --hash=sha256:44e6c35bf3a9b6785db0c083df8a6929343f9c8fc27186991d21653242c77c19 \
    --hash=sha256:470bbc2495367f60d3ca849a8039e4c164701d10637e7743f4427d92651bdb6d \
    --hash=sha256:47f4d79fe4876feace216a5b2263c40d792476b4a6508c38d66a2facd3f1f4cc \
    --hash=sha256:488319076ec92908b91fc6265ce761f1d78748f69f85518564fd16bf333e1b70 \
    --hash=sha256:4888829471cd8d85c096ef0e1f41a066c7d76e88309a4fbff4069f70d07673be \
    --hash=sha256:48b5deaaee4f1b99603173cd291127523e43ee9f51db58c7ff98d16dc5c6fc93 \
    --hash=sha256:4ac243e358837f62d085f07b98625fa3831abdb28e8f77196934345bbff0fb0b \
    --hash=sha256:4ae5c9f84dfa43643d10328a212f709c7602c5e70df376d217ae5770d374ccd9 \
    --hash=sha256:4dcf7b2cdfb9c59c1d377de318f3c8462121f32db939299999484ea0b1eadf18 \
    --hash=sha256:5027c263fbceb821cfb4b385d36d485e19efca1d9adcc4e5bec69c04ca3cdc83 \
    --hash=sha256:50d12ba7cab98b355ba65d65655e969f66934ab7a3d2d0c8abd61ae2282efce5 \
    --hash=sha256:5274f8314ce3be1df07ae8ebceeb97a73b8409d842fd7677c5d0a85a68793ec1 \
    --hash=sha256:55e0d60384a9b14641749d2ba6721f82409248288f066b95d555c6dd484273d2 \
    --hash=sha256:568e928322f0b6b94671fc1a4dbc867627af74695b0c060ac6d4f25b6a7425d8 \
    --hash=sha256:57b79401d870c9df395799c596d81875b647ecf3030129d86659a54f6bfcc0db \
    --hash=sha256:57d4350167130c9c136b7efa35e6e7ee9539779698755b01007834d32c7a1f7d \
    --hash=sha256:5da0e7da9d7cdc39df85d1b927b77d40218cf40acbfc523048c95ce44d33abb9 \
    --hash=sha256:5eafde2cd1d97b7f60efc423d8504b22defd9d2fb9c4a358ffd1230e5fe65311 \
    --hash=sha256:5ec2e8caf5eadea7be683fc7025d60563e920f1f52fe18ae46c49558e67b8cd0 \
    --hash=sha256:5f33c92da4aa5714fb6fcb086358274598e8ff62b6607afd132a38657aa64f02 \
    --hash=sha256:639a51931869c0594d8723b2f529c547db1aa33dc9571d001dc205d896170c08 \
    --hash=sha256:63a0ba0d7ccf37c8c724bb7ed13c3aa0aa4c743f4f5f376c92c47e584844c7b1 \
    --hash=sha256:655d0cc2ddbc3fb1f4f8a8e3724552ee2ba6b8561289e9e6e06186982b27bceb \
    --hash=sha256:65b0f52abcd06dbb53961db9cc3610929f4f6518c3726d965a9babdaf7bd79c9 \
    --hash=sha256:679f15dd3bd2a82bde350ec8c94c0f8f05f05dba39fb3464cd4136a724da9844 \
    --hash=sha256:68334f281460fb2a85bbb9e2545438bf2fd2c9a166823a60b84541a3c8f2d2e0 \
    --hash=sha256:6a069ceeca397bd8da2e8ef6383595c63ea17de37d5f2d5cde729bdc0dfe6774 \
    --hash=sha256:6e01a2033691ea2cbd91e499d6b6573f446dc926ccdfc670ed576991cef85cdb \
    --hash=sha256:706c75cd9f8bd1798367f463ea81df52eff5fb2e4c4ef83997dd4ae538adc109 \
    --hash=sha256:71633f82d51d4796a48026bd6eca5ec83e4a0edbe6187d59bbc45ace1111ebae \
    --hash=sha256:736782cfbca37b4d81e6f3c7a3414de25db045dcdb7a05e55b64191a33c5ac45 \
    --hash=sha256:7c3faea08d44b4a7b57b30f1113e6404e6aa62a4f3489a22359fb27d6003d8b1 \
    --hash=sha256:7dfc0431e94659ae8449303ca4fb1588dc1e00282d6636d00d72bb4bd6459b4d \
    --hash=sha256:851a78a30265bb203186fd0e19712c1a4431083eb5a1e1715f758a029cd8aa6e \
    --hash=sha256:86bd5aad5ccbaced98139d08b4314f253c086897830f4bcf9c1d1f02f740683d \
    --hash=sha256:887424ba7c2145e97f131bc2cc73383a8c464d7bcd56eb98bbd941afb6868b95 \
    --hash=sha256:88b543705849d0c59343f97c38296dbf59eb7b3c9565bd4fe1ed638ba38da5ed \
    --hash=sha256:8ba2dcbeea0ab8836e804c54e905075125c702cf78e592d998eecf2764b64144 \
    --hash=sha256:8bbe282e79dc71b24ba7be284eacf27c8ddff8f26911e2030a0dd123c6aed326 \
    --hash=sha256:8c7244134b93ce028e9166c1b5d3e4537349307ccf3e65d746b4c6b1bbed8c89 \
    --hash=sha256:90dabbf4f38f37de1663ce932d37c6f694a005f6470ae2f0d97755d9e3f90ffd \
    --hash=sha256:90ff55049623eccbfa997332e2b91358dc2c4c30ca6e664b45438723cbe181df \
    --hash=sha256:922455cc5baddb0f2c82b7ba649e57e89183442b32fe512670db6ebb9b66b251 \
    --hash=sha256:92c0ebab606f982730aaaa741a30cd5e0f68dc7c005a5baa9b332fc182232c61 \
    --hash=sha256:93a10c0b967c0dc6c2253d3a82b9117d2a841b8e344c637edc0a14220852b115 \
    --hash=sha256:93ee3b4f9c64fb1c39892413c4196d0a84790a7e0e5d72b463882c432c1ffafe \
    --hash=sha256:98b92dad690e6578cc0b504eda53d53adaa4f34bd09c97a547a957e419544eb7 \
    --hash=sha256:9e255e7c32d9c2f396d3daa833e7d8d701eec7bf8e13ca092b4b83ce7d9487fd \
    --hash=sha256:9f2bf218dbc93363fe3e31cc53d36db8d6ff4122179406bec05f33bb79c0e2c1 \
    --hash=sha256:a5f6622451fa3cd71c8ff15df24307cb3f8b5dc35a723de281646c34872d7179 \
    --hash=sha256:a9bcf23628860d5a90cacdc188ee3b7d0547a38eb985214f03e7002a6ca0e558 \
    --hash=sha256:aa69eaeed433cfe5de809fb84c95536a5aed991b28290d0db059fe6766c69274 \
    --hash=sha256:ad0e0221deec2a2385300d76b9259da7036c0ed784502c154ae237dafd67605f \
    --hash=sha256:af453c0c20372ca8acf3c46de2a89b242491853dc61d0171ba24608d33310e09 \
    --hash=sha256:b2910ec0fa5aeb9bef70156f2b79f4783978fdcfaa7b2f1b5d1814458d2e79a1 \
    --hash=sha256:b2b64d3204f9c33f03ed3111eb754902ea76ca5aa61ab4b2bdf9f767a4a1f279 \
    --hash=sha256:b43115385de7db83bd2fe7a08dea8580bce3acc3f54200c4f4fe32a4a49688d4 \
    --hash=sha256:b66f2434c895652ac21c030d5a3a92c7811f0f9b98af41bf35be899c2d34aa4c \
    --hash=sha256:b6f48c4bf1c77ace644b125f168418438fbc9b8e4c3b290915cc7d055d83c8b1 \
    --hash=sha256:b7e6a76b77513cd633a08addfda8409623ad884a4d91ee3664fb05cf094b2c35 \
    --hash=sha256:b9348cfd798b8199d34da5258becf2fc8f5e4e7a3b51da30c34b81b996a07b34 \
    --hash=sha256:ba2b34529984a8e3cb1bc62a7687617722695a2cb4e57958de32a0eba128a07a \
    --hash=sha256:baa107902f8e38011a5f79836d905eb6bfaac1d4b0bd09fc86509b711d0b09c8 \
    --hash=sha256:bb103c150e1a0f1b8b2710a66ce1f741c7922b22ef07a290aea0e6cf702d8bbf \
    --hash=sha256:bcc830e4f48499fd30a870f07c30752273ae2ddccce34d65d51c9fc880c380ab \
    --hash=sha256:bcd9d9b38e61dfd43e00f621ce00da2ffed35047fad532c4afcadf4f9ca0d672 \
    --hash=sha256:bdafd6b05bf012772b7d7325a98d26f19b7918e21dabdd5970c885262245aae3 \
    --hash=sha256:be4615d4b5f90c65dce2295dcf32eff7f05ea5d0d3a82421c03c572785cb9bf8 \
    --hash=sha256:c334b8759496f9e597b68e1309b2fb3d824fd24a29e562afa86b61005eb9d54d \
    --hash=sha256:c415a8da7c89a3dd32d988a9117bf0a52371769b77b0943bcfd50b281ecefb8d \
    --hash=sha256:c4c4313dc66f45822b3d7f39aa74e59e7987cf7572b3309005b26d956a0098a9 \
    --hash=sha256:c69eb2e09d2830949e6e8f395d4eb8c714ba083213ccff64932ded681fe69a4e \
    --hash=sha256:cbec4aad328be58961c738b83fc2c7bd993242d2366f949d914e8c09266dee0e \
    --hash=sha256:cbfde3ad127786f1dea1a6cd89a5eb824a16203f24743ad2b4e07506f43bc844 \
    --hash=sha256:d16cb794449c2bc0e5cb0ab0022813419bf5283266f2a7ff1fc54e5c6e27dcee \
    --hash=sha256:d34c0d4dd4a318f2be788a60a972c3a1ed5da0155a7c06d6dd810dc5d60ad704 \
    --hash=sha256:d3ada66d0601feeeba504a6daac73e47ed164357e46930366f135c4121594d53 \
    --hash=sha256:d4ebf349b1b60049e80df5d9ea6725b1b7e434a7d006474b0f664fa72a6b3c75 \
    --hash=sha256:d7826407ed74ff8e6cc6e6df7ffbf180e9b449ab1516f28eb5f6e2a489bc5129 \
    --hash=sha256:d84b427c6badf48adc2586be1dc5c8677fc2f22a09da50e5d3f342d3daf3b2b4 \
    --hash=sha256:dac78f91e263c4c9a4d587b9d97b3b5b2561293b33247452cc3cfe5b500e8cfb \
    --hash=sha256:dc5717ed8981efdbbafc15a2533a690703cf80e96b886a158c61c9ec9bafcc28 \
    --hash=sha256:e0a7ae307b4e1eff195cd23a757da07f70a115e45175039caf5f3979a20c7edb \
    --hash=sha256:e5d5d77a9446f44688a5ef420d92c9facac0865ef5565215db54be184ab7906f \
    --hash=sha256:e65f78eb3d930ac30ff3557fc74a0771300096fb002f588a6fe8d946e83f14ad \
    --hash=sha256:e7dd59f498ef42077f22db607571249db41997227018cb84644ba0059f8b5719 \
    --hash=sha256:e8faa73de2e9231f604cfa44c471d0986e7e9c45129d7888839a34196e46a7df \
    --hash=sha256:e8fe516a4b3b06e4ff83b9adee4a786d28a617e5fb5fe90bda49fb6f52a5ac19 \
    --hash=sha256:e93587aaa5660536b9188686e8fe0544b577ec57d896d424b5b2118b151a6845 \
    --hash=sha256:ea215f7f5d2df866e3b5448c0bbb4a35285086ac6ab18687796704cbd5f2c5a3 \
    --hash=sha256:ea7429e3adb2f2fd81e2d6e8942e5c1cd760a6e6be5b7574d2ee5499b5e19e67 \
    --hash=sha256:ed4a01922af0d41b2a3b9433818cbb73b6b28e8dea344c90917c1fdcceb9960f \
    --hash=sha256:ef461e9299ae665fab67c6f054847178b8fd510da10b4ef745a074b922efbf0a \
    --hash=sha256:f20c692c599ebac7f04f3a0102b969f3f9d6667ffe1e72629fc7fbf8b6375234 \
    --hash=sha256:f33be114a0ee27870cffd31057ed60bf5a0cd522dcbdc1dda0bdad70f8302cb0 \
    --hash=sha256:f7509c6f8a0f9d9eac58340dd567f0eb71ce2f762df09f0d51280e30da3fe687 \
    --hash=sha256:f8dc2008577c5e02eaa1eb3fbfa8fe0eba9af27ff6a740e9f1dae6661e88efcb \
    --hash=sha256:f8fd7e9c44bb4c9214d41c3bef79cba5a513b29c3bcbfdaaf0440ca6f5fb65ea \
    --hash=sha256:fa66340c6d3e08a276803812e7665312dfc75dd24eedfa8e09f18a0f8e3e0e8f \
    --hash=sha256:feb8c87dbc4684777ddafbf37c922d9e2748272ba61e362ebf85db73ebda6234
    # via pydantic
pygments==2.21.0 \
    --hash=sha256:2363c69b61c4a97c838da3b130dcd6468f4848992b21a82f2a63ec34377137d9 \
    --hash=sha256:610ca751c9bc2492b38eb9a38a7fbc93edbbb2d7182edaf34e66ae493dee5c8c
    # via pytest
pyjwt==2.15.1 \
    --hash=sha256:42d59d631f7768a1028a64c7ff581a9bf7519804daf91fc5b6c56e30eec5e193 \
    --hash=sha256:4f259e80cdfb6b3fc18a7de51fd1ef9ec79652f25019bae68975ca2468a34df8
    # via zaaf-console-managed (pyproject.toml)
pytest==9.2.0 \
    --hash=sha256:07acdcf88ec174f907dc01af70bf52d49b014bbab03faeeade31c96b18c2e588 \
    --hash=sha256:97c4f3b1f3c7414aa36465e09b8220f1d03627993bd51b1282e193753c80557b
    # via zaaf-console-managed (pyproject.toml)
setuptools==84.2.1 \
    --hash=sha256:3ff8b3b5492a0aa66960f4419365a86b84e013070d4313e4d4a6894f5d64d6bc \
    --hash=sha256:ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2
    # via -r requirements-build.in
starlette==1.10.0 \
    --hash=sha256:478c0ab3b4ced6e82719849c118fa406f0278a3499c1a898cd15cd31bdc38ce4 \
    --hash=sha256:b8399098d4c1e3522734f7235dc79b1fc967f96cf139c81e0fa30479e0685f9b
    # via fastapi
truststore==0.10.5 ; sys_platform != 'emscripten' \
    --hash=sha256:30d36967ccaded5cbb38d602c433f53600036c79d502f4533a49b60a03bbefcd \
    --hash=sha256:9aaaedaefaf06d8b206278cf8b5012bc897f485a874503501e12d776df78951c
    # via
    #   httpcore2
    #   httpx2
typing-extensions==4.16.0 \
    --hash=sha256:481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8 \
    --hash=sha256:dc983d19a509c94dba722ee6abd33940f7c05a89e243c47e907eb4db6f1a43e5
    # via
    #   anyio
    #   fastapi
    #   httpx2
    #   opentelemetry-api
    #   pydantic
    #   pydantic-core
    #   starlette
    #   typing-inspection
typing-inspection==0.4.5 \
    --hash=sha256:7f16c411e7930dc79596d42ab44672a3fe5f60eb34b781a1647e7872363120c7 \
    --hash=sha256:bc210535442b39e1bf2805e0c7a17dfd6a4ace760c84c7f7d16245d23a6b1c39
    # via
    #   fastapi
    #   pydantic
uvicorn==0.55.0 \
    --hash=sha256:b65ae5f0f30cdcbc26a104b93d7d19723aa5f46fec3915a6c247d5795449331c \
    --hash=sha256:bee604c5af6e15fb0584913c632b222c09db1048c26fc05053203207c4b9e37d
    # via zaaf-console-managed (pyproject.toml)
```

Create `python/managed-console/src/zaaf_console_managed/__init__.py`:

```python

```

```bash
(cd python/managed-console && python3 -m venv .venv && .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements.lock)
```

Expected:

```text
 cached setuptools-84.2.1-py3-none-any.whl (876 kB)
Collecting starlette==1.10.0 (from -r requirements.lock (line 399))
  Using cached starlette-1.10.0-py3-none-any.whl (80 kB)
Collecting truststore==0.10.5 (from -r requirements.lock (line 403))
  Using cached truststore-0.10.5-py3-none-any.whl (19 kB)
Collecting typing-extensions==4.16.0 (from -r requirements.lock (line 409))
  Using cached typing_extensions-4.16.0-py3-none-any.whl (45 kB)
Collecting typing-inspection==0.4.5 (from -r requirements.lock (line 421))
  Using cached typing_inspection-0.4.5-py3-none-any.whl (14 kB)
Collecting uvicorn==0.55.0 (from -r requirements.lock (line 427))
  Using cached uvicorn-0.55.0-py3-none-any.whl (87 kB)
Installing collected packages: typing-extensions, truststore, setuptools, pyjwt, pygments, pycparser, pluggy, packaging, iniconfig, idna, h11, click, annotated-types, annotated-doc, uvicorn, typing-inspection, pytest, pydantic-core, opentelemetry-api, httpcore2, cffi, anyio, starlette, pydantic, httpx2, cryptography, fastapi
Successfully installed annotated-doc-0.0.7 annotated-types-0.8.0 anyio-4.16.0 cffi-2.1.1 click-8.5.1 cryptography-50.0.2 fastapi-0.165.0 h11-0.16.0 httpcore2-2.16.2 httpx2-2.16.2 idna-3.20 iniconfig-2.3.1 opentelemetry-api-1.45.2 packaging-26.4 pluggy-1.7.0 pycparser-3.12 pydantic-2.14.4 pydantic-core-2.50.5 pygments-2.21.0 pyjwt-2.15.1 pytest-9.2.0 setuptools-84.2.1 starlette-1.10.0 truststore-0.10.5 typing-extensions-4.16.0 typing-inspection-0.4.5 uvicorn-0.55.0
```

```bash
(cd python/managed-console && .venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .)
```

Expected:

```text
Obtaining file://<repo>/python/managed-console
  Checking if build backend supports build_editable: started
  Checking if build backend supports build_editable: finished with status 'done'
  Preparing editable metadata (pyproject.toml): started
  Preparing editable metadata (pyproject.toml): finished with status 'done'
Building wheels for collected packages: zaaf-console-managed
  Building editable for zaaf-console-managed (pyproject.toml): started
  Building editable for zaaf-console-managed (pyproject.toml): finished with status 'done'
  Created wheel for zaaf-console-managed: filename=zaaf_console_managed-0.1.0-0.editable-py3-none-any.whl size=1970 sha256=832ec4276853834f6516076fdc42455ff7ac70108e12c23eb39d782d960c9b9e
  Stored in directory: /private/var/folders/6r/l0dwgqs13njfgbs3yxs12r300000gn/T/pip-ephem-wheel-cache-h1sz8psv/wheels/af/d5/5e/61ade02e630a1182f10e17db3e87f4db5d38edefba454ab368
Successfully built zaaf-console-managed
Installing collected packages: zaaf-console-managed
Successfully installed zaaf-console-managed-0.1.0
```

- [ ] **Step 2: Write the failing tests**

Create `python/managed-console/tests/test_logs.py`:

```python
from __future__ import annotations

import json

import pytest

from zaaf_console_managed.logs import log


def test_log_writes_allowed_fields_only(capsys: pytest.CaptureFixture[str]) -> None:
    log("request", request_id="r1", method="GET", status=200, duration_ms=1.5, subject="alice", code=None)
    record = json.loads(capsys.readouterr().err)
    assert record["event"] == "request"
    assert record["level"] == "info"
    assert record["request_id"] == "r1"
    assert record["status"] == 200
    assert "code" not in record
    assert record["ts"].endswith("Z")


def test_log_refuses_a_field_that_could_hold_a_secret() -> None:
    for field in ("token", "cookie", "body", "authorization", "state", "code_verifier"):
        with pytest.raises(TypeError, match="not allowed"):
            log("request", **{field: "x"})
```

Create `python/managed-console/tests/test_settings.py`:

```python
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from zaaf_console_managed.settings import ConfigError, FileUnusable, load_settings, parse_settings


def document(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "public_origin": "https://console.example.com",
        "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": "https://idp.example.com/realms/zaaf", "client_id": "zaaf-console"},
    }
    base.update(overrides)
    return base


def test_defaults() -> None:
    settings = parse_settings(document())
    assert (settings.host, settings.port) == ("127.0.0.1", 8480)
    assert settings.public_origin == "https://console.example.com"
    assert settings.control_plane_url == "https://control.internal:8470"
    assert settings.secure is True
    assert settings.public_host == "console.example.com"
    assert settings.redirect_uri == "https://console.example.com/auth/callback"
    assert settings.oidc.scopes == ("openid",)
    assert settings.oidc.algorithms == ("RS256", "ES256")
    assert (settings.session.absolute_seconds, settings.session.idle_seconds, settings.session.max_sessions) == (28800, 1800, 1000)


def test_origins_are_normalised() -> None:
    settings = parse_settings(document(public_origin="HTTPS://Console.Example.com:8443/"))
    assert settings.public_origin == "https://console.example.com:8443"


def test_loopback_http_origin_is_allowed_and_not_secure() -> None:
    settings = parse_settings(document(public_origin="http://127.0.0.1:8480", control_plane={"url": "http://localhost:8470"}))
    assert settings.secure is False
    assert settings.public_host == "127.0.0.1:8480"


@pytest.mark.parametrize(
    "bad",
    [
        {"public_origin": "http://console.example.com"},
        {"public_origin": "https://console.example.com/app"},
        {"public_origin": "https://console.example.com?x=1"},
        {"public_origin": "https://user:pw@console.example.com"},
        {"public_origin": "ftp://console.example.com"},
        {"public_origin": "https://console.example.com:0"},
        {"public_origin": "console.example.com"},
        {"control_plane": {"url": "http://control.internal:8470"}},
        {"control_plane": {"url": "https://control.internal/api"}},
        {"control_plane": {"url": "https://control.internal", "extra": 1}},
        {"unknown_key": 1},
        {"listen": {"address": "0.0.0.0:8480"}},
        {"listen": {"address": "127.0.0.1:99999"}},
        {"listen": {"address": "127.0.0.1:8480", "tls_cert_file": "/x"}},
        {"session": {"idle_seconds": 90000}},
        {"session": {"absolute_seconds": 100, "idle_seconds": 200}},
        {"session": {"max_sessions": 0}},
        {"session": {"max_sessions": True}},
    ],
)
def test_bad_values_are_exit_2(bad: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        parse_settings(document(**bad))


@pytest.mark.parametrize(
    "oidc",
    [
        {"issuer": "http://idp.example.com", "client_id": "c"},
        {"issuer": "https://idp.example.com/?x=1", "client_id": "c"},
        {"issuer": "https://idp.example.com", "client_id": ""},
        {"issuer": "https://idp.example.com", "client_id": "c", "scopes": ["profile"]},
        {"issuer": "https://idp.example.com", "client_id": "c", "scopes": ["openid", "openid"]},
        {"issuer": "https://idp.example.com", "client_id": "c", "algorithms": ["HS256"]},
        {"issuer": "https://idp.example.com", "client_id": "c", "algorithms": []},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"state": "x"}},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"audience": 1}},
        {"issuer": "https://idp.example.com", "client_id": "c", "extra_authorize_params": {"audience": "a\nb"}},
        {"issuer": "https://idp.example.com", "client_id": "c", "surprise": True},
        {"issuer": "https://idp.example.com"},
    ],
)
def test_bad_oidc_is_exit_2(oidc: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        parse_settings(document(oidc=oidc))


def test_oidc_extras_are_kept() -> None:
    settings = parse_settings(
        document(oidc={"issuer": "https://idp.example.com", "client_id": "c", "scopes": ["openid", "offline_access"],
                       "extra_authorize_params": {"audience": "gateway-control"}, "algorithms": ["ES256"]})
    )
    assert settings.oidc.scopes == ("openid", "offline_access")
    assert settings.oidc.extra_authorize_params == {"audience": "gateway-control"}
    assert settings.oidc.algorithms == ("ES256",)


def test_non_dict_config_and_wrong_types_are_exit_2() -> None:
    for bad in ([], "x", None, {"public_origin": 5, "control_plane": {"url": "x"}, "oidc": {}}):
        with pytest.raises(ConfigError):
            parse_settings(bad)


def write_config(tmp_path: Path, static: bool = True, **overrides: Any) -> Path:
    static_dir = tmp_path / "dist"
    static_dir.mkdir(exist_ok=True)
    if static:
        (static_dir / "index.html").write_text("<!doctype html>")
    path = tmp_path / "console.json"
    path.write_text(json.dumps(document(static_dir=str(static_dir), **overrides)))
    return path


def test_load_settings_ok(tmp_path: Path) -> None:
    settings = load_settings(write_config(tmp_path))
    assert settings.static_dir == tmp_path / "dist"


def test_unreadable_or_invalid_config_is_exit_2(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{nope")
    with pytest.raises(ConfigError):
        load_settings(broken)


def test_missing_static_index_is_exit_3(tmp_path: Path) -> None:
    with pytest.raises(FileUnusable, match="static_dir"):
        load_settings(write_config(tmp_path, static=False))


def test_client_secret_file_rules(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s3cret\n")
    oidc = {"issuer": "https://idp.example.com", "client_id": "c", "client_secret_file": str(secret)}
    secret.chmod(0o644)
    with pytest.raises(FileUnusable, match="mode must be 0600 or 0400"):
        load_settings(write_config(tmp_path, oidc=oidc))
    secret.chmod(0o600)
    settings = load_settings(write_config(tmp_path, oidc=oidc))
    assert settings.read_client_secret() == "s3cret"
    assert "s3cret" not in repr(settings)
    secret.write_text("   \n")
    with pytest.raises(FileUnusable, match="is empty"):
        load_settings(write_config(tmp_path, oidc=oidc))
    oidc["client_secret_file"] = str(tmp_path / "nope")
    with pytest.raises(FileUnusable, match="cannot be read"):
        load_settings(write_config(tmp_path, oidc=oidc))


def test_bad_ca_and_tls_files_are_exit_3(tmp_path: Path) -> None:
    junk = tmp_path / "junk.pem"
    junk.write_text("not a certificate")
    with pytest.raises(FileUnusable, match="control_plane.ca_file"):
        load_settings(write_config(tmp_path, control_plane={"url": "https://c.internal", "ca_file": str(junk)}))
    with pytest.raises(FileUnusable, match="oidc.ca_file"):
        load_settings(write_config(tmp_path, oidc={"issuer": "https://idp.example.com", "client_id": "c", "ca_file": str(junk)}))
    with pytest.raises(FileUnusable, match="listen.tls_cert_file"):
        load_settings(write_config(tmp_path, listen={"address": "0.0.0.0:8480", "tls_cert_file": str(junk), "tls_key_file": str(junk)}))
    with pytest.raises(FileUnusable, match="control_plane.ca_file"):
        load_settings(write_config(tmp_path, control_plane={"url": "https://c.internal", "ca_file": str(tmp_path / "absent.pem")}))
```

- [ ] **Step 3: Run them and watch them fail**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_settings.py tests/test_logs.py)
```

Expected:

```text
ERROR tests/test_settings.py
ERROR tests/test_logs.py
2 errors in <time>
```

- [ ] **Step 4: Implement**

Create `python/managed-console/src/zaaf_console_managed/logs.py`:

```python
"""JSON-line logs on stderr. Only the fields in `FIELDS` can be written, so a token, a cookie, an
authorization code, a `state`, a client secret or a request or response body can never reach the log
by accident (spec §17.3). The access log is off: the `request` event is the only request log.

`library_logs_as_json()` routes the `logging` records of libraries (uvicorn, asyncio, Python
warnings) through `log()` while the server runs. A record's message is always dropped: it may carry
addresses, URLs or tracebacks.
"""

from __future__ import annotations

import json
import logging
import sys
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

FIELDS = (
    "request_id",
    "upstream_request_id",
    "method",
    "route",
    "status",
    "duration_ms",
    "subject",
    "set_id",
    "code",
    "reason",
)


def log(event: str, *, level: str = "info", **fields: Any) -> None:
    unknown = sorted(set(fields) - set(FIELDS))
    if unknown:
        raise TypeError(f"log field not allowed: {unknown[0]}")
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "level": level,
        "event": event,
    }
    for name in FIELDS:
        value = fields.get(name)
        if value is not None:
            record[name] = value if isinstance(value, (bool, int, float)) else str(value)
    sys.stderr.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stderr.flush()


LIBRARY_EVENTS: tuple[tuple[str, str, str], ...] = (
    ("uvicorn.error", "Started server process", "server_started"),
    ("uvicorn.error", "Application startup complete", "startup_complete"),
    ("uvicorn.error", "Uvicorn running on", "listening"),
    ("uvicorn.error", "Shutting down", "shutting_down"),
    ("uvicorn.error", "Finished server process", "server_stopped"),
)


def _level(levelno: int) -> str:
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warn"
    return "info" if levelno >= logging.INFO else "debug"


class _LibraryHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        template = record.msg if isinstance(record.msg, str) else ""
        event = next(
            (event for name, prefix, event in LIBRARY_EVENTS if record.name == name and template.startswith(prefix)),
            "library_log",
        )
        error = record.exc_info[1] if record.exc_info else None
        reason = f"{record.name}:{type(error).__name__}" if error is not None else record.name
        try:
            log(event, level=_level(record.levelno), reason=reason)
        except Exception:  # noqa: BLE001 - a log line must never take the server down
            pass


@contextmanager
def library_logs_as_json() -> Iterator[None]:
    root, server = logging.getLogger(), logging.getLogger("uvicorn.error")
    handler = _LibraryHandler(logging.INFO)
    saved = (root.level, server.level, warnings.showwarning)
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    server.setLevel(logging.INFO)
    logging.captureWarnings(True)
    try:
        yield
    finally:
        logging.captureWarnings(False)
        warnings.showwarning = saved[2]
        server.setLevel(saved[1])
        root.setLevel(saved[0])
        root.removeHandler(handler)
```

Create `python/managed-console/src/zaaf_console_managed/problems.py`:

```python
"""RFC 9457 Problem Details in the control plane's shape: `code` and `request_id` on every error.

The console server never echoes IdP or control-plane text: every title is fixed here.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

PROBLEM_MEDIA_TYPE = "application/problem+json"


class Problem(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        title: str,
        *,
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.title = title
        self.headers = headers or {}
        self.extra = extra


def problem_response(state: dict[str, Any], problem: Problem) -> JSONResponse:
    """`state` is the ASGI scope's "state" dict: the request id is read from it and the code stored
    in it for the request log."""
    state["problem_code"] = problem.code
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": problem.title,
        "status": problem.status,
        "code": problem.code,
        "request_id": str(state.get("request_id", "")),
    }
    body.update(problem.extra)
    return JSONResponse(body, status_code=problem.status, headers=problem.headers, media_type=PROBLEM_MEDIA_TYPE)


def install_problem_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def on_problem(request: Request, problem: Problem) -> JSONResponse:
        return problem_response(request.scope.setdefault("state", {}), problem)

    @app.exception_handler(RequestValidationError)
    async def on_invalid(request: Request, _: RequestValidationError) -> JSONResponse:
        problem = Problem(400, "request_invalid", "The request is not valid.")
        return problem_response(request.scope.setdefault("state", {}), problem)

    @app.exception_handler(StarletteHTTPException)
    async def on_http_error(request: Request, error: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "http_error")
        title = {404: "Not found.", 405: "Method not allowed."}.get(error.status_code, "HTTP error.")
        headers = dict(error.headers) if error.headers else None
        return problem_response(request.scope.setdefault("state", {}), Problem(error.status_code, code, title, headers=headers))
```

Create `python/managed-console/src/zaaf_console_managed/settings.py`:

```python
"""The console server's config file (spec §5.1): JSON, read once, unknown keys rejected.

`ConfigError` is a bad shape or value (exit 2). `FileUnusable` is a file, certificate or directory
that cannot be used (exit 3). Messages name the key, never the value, so a secret file's path or a
client secret is not echoed.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import ssl
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_LISTEN = "127.0.0.1:8480"
ALGORITHMS = ("RS256", "ES256")
# Parameters the console server sets itself; `oidc.extra_authorize_params` may not override them.
RESERVED_AUTHORIZE_PARAMS = frozenset(
    {"response_type", "client_id", "redirect_uri", "scope", "state", "nonce", "code_challenge",
     "code_challenge_method", "prompt", "max_age", "login_hint", "id_token_hint", "response_mode"}
)


class ConfigError(Exception):
    """The config file has a bad shape or value (exit 2)."""


class FileUnusable(Exception):
    """A file, certificate or directory named by the config cannot be used (exit 3)."""


def default_static_dir() -> Path:
    # python/managed-console/src/zaaf_console_managed/settings.py -> the repository root is parents[4]
    return Path(__file__).resolve().parents[4] / "apps" / "web-console" / "dist"


@dataclass(frozen=True)
class OidcSettings:
    issuer: str
    client_id: str
    client_secret_file: Path | None
    scopes: tuple[str, ...]
    extra_authorize_params: dict[str, str]
    ca_file: Path | None
    algorithms: tuple[str, ...]


@dataclass(frozen=True)
class SessionSettings:
    absolute_seconds: int = 28800
    idle_seconds: int = 1800
    max_sessions: int = 1000


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    tls_cert_file: Path | None
    tls_key_file: Path | None
    public_origin: str
    control_plane_url: str
    control_plane_ca: Path | None
    oidc: OidcSettings
    session: SessionSettings
    static_dir: Path = field(default_factory=default_static_dir)

    @property
    def secure(self) -> bool:
        """Cookies and HSTS follow `public_origin`, not the listener (spec D20)."""
        return self.public_origin.startswith("https://")

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_origin).netloc

    @property
    def redirect_uri(self) -> str:
        return f"{self.public_origin}/auth/callback"

    def read_client_secret(self) -> str | None:
        if self.oidc.client_secret_file is None:
            return None
        try:
            secret = self.oidc.client_secret_file.read_text("utf-8").strip()
        except (OSError, UnicodeDecodeError) as error:
            raise FileUnusable("oidc.client_secret_file: cannot be read") from error
        if not secret:
            raise FileUnusable("oidc.client_secret_file: is empty")
        return secret


def load_settings(path: Path) -> Settings:
    """Parses the file and checks every file it names. Raises ConfigError or FileUnusable."""
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ConfigError("config file cannot be read") from error
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError) as error:
        raise ConfigError("config file is not valid JSON") from error
    settings = parse_settings(document)
    check_files(settings)
    return settings


def parse_settings(document: Any) -> Settings:
    try:
        return _parse(document)
    except (TypeError, ValueError, RecursionError) as error:  # a check below missed a case: still exit 2
        raise ConfigError("config contains a value of the wrong type or form") from error


def _parse(document: Any) -> Settings:
    top = _object(
        document, "config", {"listen", "public_origin", "control_plane", "oidc", "session", "static_dir"},
        {"public_origin", "control_plane", "oidc"},
    )
    listen = _object(top.get("listen", {}), "listen", {"address", "tls_cert_file", "tls_key_file"})
    host, port = _listen_address(_string(listen.get("address", DEFAULT_LISTEN), "listen.address"))
    cert = _optional_path(listen.get("tls_cert_file"), "listen.tls_cert_file")
    key = _optional_path(listen.get("tls_key_file"), "listen.tls_key_file")
    if (cert is None) != (key is None):
        raise ConfigError("listen: tls_cert_file and tls_key_file must be set together")
    if not is_loopback(host) and cert is None:
        raise ConfigError("listen.address: a non-loopback address needs listen.tls_cert_file and listen.tls_key_file")
    public_origin = _origin(top["public_origin"], "public_origin")
    control_plane = _object(top["control_plane"], "control_plane", {"url", "ca_file"}, {"url"})
    control_plane_url = _origin(control_plane["url"], "control_plane.url")
    return Settings(
        host=host,
        port=port,
        tls_cert_file=cert,
        tls_key_file=key,
        public_origin=public_origin,
        control_plane_url=control_plane_url,
        control_plane_ca=_optional_path(control_plane.get("ca_file"), "control_plane.ca_file"),
        oidc=_oidc(top["oidc"]),
        session=_session(top.get("session", {})),
        static_dir=Path(_string(top["static_dir"], "static_dir")) if "static_dir" in top else default_static_dir(),
    )


def _oidc(value: Any) -> OidcSettings:
    oidc = _object(
        value, "oidc",
        {"issuer", "client_id", "client_secret_file", "scopes", "extra_authorize_params", "ca_file", "algorithms"},
        {"issuer", "client_id"},
    )
    issuer = _string(oidc["issuer"], "oidc.issuer")
    parts = urlsplit(issuer)
    if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError("oidc.issuer: must be an https:// URL without query, fragment or credentials")
    scopes = oidc.get("scopes", ["openid"])
    if (
        not isinstance(scopes, list)
        or "openid" not in scopes
        or not all(isinstance(s, str) and re.fullmatch(r"[\x21\x23-\x5b\x5d-\x7e]+", s) for s in scopes)
        or len(set(scopes)) != len(scopes)
    ):
        raise ConfigError('oidc.scopes: must be a list of scope names that includes "openid"')
    extra = _object(oidc.get("extra_authorize_params", {}), "oidc.extra_authorize_params", None)
    for name, param in extra.items():
        if name in RESERVED_AUTHORIZE_PARAMS:
            raise ConfigError("oidc.extra_authorize_params: a parameter the console sets itself cannot be overridden")
        if not isinstance(param, str) or _has_control(name) or _has_control(param) or not name:
            raise ConfigError("oidc.extra_authorize_params: names and values must be clean strings")
    algorithms = oidc.get("algorithms", list(ALGORITHMS))
    if (
        not isinstance(algorithms, list)
        or not algorithms
        or not all(isinstance(a, str) and a in ALGORITHMS for a in algorithms)
        or len(set(algorithms)) != len(algorithms)
    ):
        raise ConfigError('oidc.algorithms: must be a non-empty subset of ["RS256", "ES256"]')
    client_id = _string(oidc["client_id"], "oidc.client_id")
    if _has_control(client_id):
        raise ConfigError("oidc.client_id: must not contain control characters")
    return OidcSettings(
        issuer=issuer,
        client_id=client_id,
        client_secret_file=_optional_path(oidc.get("client_secret_file"), "oidc.client_secret_file"),
        scopes=tuple(scopes),
        extra_authorize_params=dict(extra),
        ca_file=_optional_path(oidc.get("ca_file"), "oidc.ca_file"),
        algorithms=tuple(algorithms),
    )


def _session(value: Any) -> SessionSettings:
    section = _object(value, "session", {"absolute_seconds", "idle_seconds", "max_sessions"})
    defaults = SessionSettings()
    absolute = _integer(section.get("absolute_seconds", defaults.absolute_seconds), "session.absolute_seconds", 60, 604800)
    idle = _integer(section.get("idle_seconds", defaults.idle_seconds), "session.idle_seconds", 60, 86400)
    if idle > absolute:
        raise ConfigError("session.idle_seconds: must not exceed session.absolute_seconds")
    return SessionSettings(absolute, idle, _integer(section.get("max_sessions", defaults.max_sessions), "session.max_sessions", 1, 100000))


def check_files(settings: Settings) -> None:
    """Every file the config names must be usable now (exit 3)."""
    for key, path in (("listen.tls_cert_file", settings.tls_cert_file), ("control_plane.ca_file", settings.control_plane_ca),
                      ("oidc.ca_file", settings.oidc.ca_file)):
        if path is not None and not (path.is_file() and os.access(path, os.R_OK)):
            raise FileUnusable(f"{key}: must be a readable file")
    for key, ca in (("control_plane.ca_file", settings.control_plane_ca), ("oidc.ca_file", settings.oidc.ca_file)):
        if ca is not None:
            try:
                ssl.create_default_context(cafile=str(ca))
            except (ssl.SSLError, OSError, ValueError) as error:
                raise FileUnusable(f"{key}: must be a PEM certificate bundle") from error
    if settings.tls_cert_file is not None and settings.tls_key_file is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            context.load_cert_chain(str(settings.tls_cert_file), str(settings.tls_key_file), password=lambda: b"")
        except (ssl.SSLError, OSError, ValueError) as error:
            raise FileUnusable("listen.tls_cert_file and listen.tls_key_file: must be a PEM certificate and its private key") from error
    secret_file = settings.oidc.client_secret_file
    if secret_file is not None:
        try:
            info = secret_file.stat()
        except OSError as error:
            raise FileUnusable("oidc.client_secret_file: cannot be read") from error
        if not stat.S_ISREG(info.st_mode):
            raise FileUnusable("oidc.client_secret_file: must be a regular file")
        if stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
            raise FileUnusable("oidc.client_secret_file: mode must be 0600 or 0400")
        settings.read_client_secret()
    if not (settings.static_dir / "index.html").is_file():
        raise FileUnusable("static_dir: must hold the built web console (index.html)")


# --- helpers ---------------------------------------------------------------------------------------


def _object(value: Any, key: str, allowed: set[str] | None, required: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{key}: must be an object")
    if allowed is not None:
        unknown = sorted(set(value) - allowed)
        if unknown:
            raise ConfigError(f"{key}: unknown key {unknown[0]!r}")
    missing = sorted((required or set()) - set(value))
    if missing:
        raise ConfigError(f"{key}: missing key {missing[0]!r}")
    return value


def _string(value: Any, key: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{key}: must be a non-empty string")
    return value


def _integer(value: Any, key: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{key}: must be an integer from {low} to {high}")
    return value


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _optional_path(value: Any, key: str) -> Path | None:
    return None if value is None else Path(_string(value, key))


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _listen_address(address: str) -> tuple[str, int]:
    host, sep, port_text = address.rpartition(":")
    if not sep or not port_text.isascii() or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise ConfigError("listen.address: must be HOST:PORT with a port from 1 to 65535")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host or _has_control(host) or " " in host:
        raise ConfigError("listen.address: must be HOST:PORT with a port from 1 to 65535")
    return host, int(port_text)


def _origin(value: Any, key: str) -> str:
    """`scheme://host[:port]` only; https unless the host is loopback. Returned lowercase, no slash."""
    text = _string(value, key)
    if _has_control(text) or " " in text:
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com")
    parts = urlsplit(text)
    try:
        port = parts.port
    except ValueError:
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com") from None
    host = parts.hostname
    if (
        parts.scheme not in ("http", "https")
        or not host
        or parts.query
        or parts.fragment
        or parts.username
        or parts.password
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com")
    if parts.path not in ("", "/"):
        raise ConfigError(f"{key}: must be an origin such as https://console.example.com")
    if parts.scheme == "http" and not is_loopback(host):
        raise ConfigError(f"{key}: must be https unless the host is loopback")
    netloc = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{netloc}" + (f":{port}" if port is not None else "")
```

- [ ] **Step 5: Run the tests and the whole suite**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_settings.py tests/test_logs.py)
```

Expected:

```text
42 passed in <time>
```

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
42 passed in <time>
```

- [ ] **Step 6: Commit**

```bash
git add python/managed-console/README.md \
  python/managed-console/pyproject.toml \
  python/managed-console/requirements-build.in \
  python/managed-console/requirements.lock \
  python/managed-console/src/zaaf_console_managed/__init__.py \
  python/managed-console/src/zaaf_console_managed/logs.py \
  python/managed-console/src/zaaf_console_managed/problems.py \
  python/managed-console/src/zaaf_console_managed/settings.py \
  python/managed-console/tests/test_logs.py \
  python/managed-console/tests/test_settings.py && git commit -m "feat(console-managed): scaffold the managed console server (settings, problems, logs)"
```

---

### Task 2: OIDC client: discovery, PKCE, ID token verification, refresh

Spec §5.2 callback rules, D2 and the tamper list of §18. `OidcClient` talks to the IdP only: discovery (capped, cached, re-fetched on a schedule), the authorization URL (S256, the parameters the server sets itself cannot be overridden), the code exchange with HTTP Basic client authentication when a secret is configured, strict ID token verification (signature from the JWKS with `kid` rotation and a fetch rate limit, `iss`, `aud`, `azp`, `nonce`, `exp`, `iat`, `sub`, 30 s skew, `alg` allow-list so `none` and HS256 are refused), refresh and the end-session URL. The test support (`pki.py`, `fake_idp.py`, `conftest.py`) is the C1 pattern: an HTTPS issuer on `127.0.0.1` with a runtime test CA.

**Files:**
- Create: `python/managed-console/src/zaaf_console_managed/oidc.py`, `python/managed-console/tests/conftest.py`, `python/managed-console/tests/fake_idp.py`, `python/managed-console/tests/pki.py`, `python/managed-console/tests/test_oidc.py`

**Interfaces:**
- Consumes: Task 1's `OidcSettings`, `Settings`.
- Produces:
  - `oidc.py`: `OidcClient(settings: OidcSettings, *, redirect_uri, post_logout_redirect_uri, client_secret=None, clock=time.time)` with `async authorization_url(*, state, nonce, challenge) -> str`, `async exchange_code(code, verifier, nonce) -> tuple[Tokens, Identity]`, `async verify_id_token(token, nonce) -> Identity`, `async refresh(refresh_token) -> Tokens`, `async end_session_url(id_token) -> str | None`, `async ensure_ready() -> bool`, `keys_usable() -> bool`.
  - `Tokens(access_token, refresh_token, id_token, access_expires_at)`, `Identity(subject, display, auth_time)`, `Discovery(...)`, `pkce_challenge(verifier) -> str`, `clean_display(text) -> str`; exceptions `IdpUnavailable`, `IdpRejected`, `IdTokenInvalid`.
  - Test support: `tests/pki.py` `TestCa(directory)`; `tests/fake_idp.py` `FakeIdp(ca, key, *, secret=None, end_session=True)` with `.issuer`, `.ca_file`, `.groups`, `.authorize(url, *, sub, auth_time, **claims) -> {code, state}`, `.mint_access(sub) -> str`, `.stop()`, `SigningKey(kid, alg="RS256")`, `CLIENT_ID`, `AUDIENCE`; `tests/conftest.py` fixtures `clock` (`FakeClock.advance`), `test_ca`, `rsa_key`, `idp`, `static_dir`.

- [ ] **Step 1: Write the failing tests**

Create `python/managed-console/tests/conftest.py`:

```python
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fake_idp import FakeIdp, SigningKey
from pki import TestCa


class FakeClock:
    """A wall clock the tests move by hand; starts at 1 700 000 000 s."""

    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(scope="session")
def test_ca(tmp_path_factory: pytest.TempPathFactory) -> TestCa:
    return TestCa(tmp_path_factory.mktemp("pki"))


@pytest.fixture(scope="session")
def rsa_key() -> SigningKey:
    return SigningKey("rsa-1", "RS256")


@pytest.fixture
def idp(test_ca: TestCa, rsa_key: SigningKey) -> Iterator[FakeIdp]:
    server = FakeIdp(test_ca, rsa_key)
    yield server
    server.stop()


@pytest.fixture
def static_dir(tmp_path: Path) -> Path:
    path = tmp_path / "dist"
    (path / "assets").mkdir(parents=True)
    (path / "index.html").write_text("<!doctype html><title>console</title>")
    (path / "assets" / "app.js").write_text("console.log('app')")
    return path
```

Create `python/managed-console/tests/fake_idp.py`:

```python
"""A fake OIDC identity provider for the tests: discovery, JWKS, the token endpoint (authorization
code with PKCE, refresh with rotation) and `authorize()`, which plays the user's browser at the IdP.

It speaks HTTPS on 127.0.0.1 with a certificate from the test CA. Keys are generated at test time.
Every tamper the spec lists (§18) is a switch here: `id_overrides`, `id_header`, `available`,
`fail_refresh`, `delay`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import ssl
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from pki import TestCa

CLIENT_ID = "zaaf-console"
AUDIENCE = "gateway-control"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _uint(value: int, length: int | None = None) -> str:
    return b64url(value.to_bytes(length or (value.bit_length() + 7) // 8, "big"))


class SigningKey:
    def __init__(self, kid: str, alg: str = "RS256") -> None:
        self.kid, self.alg = kid, alg
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048) if alg == "RS256" else ec.generate_private_key(ec.SECP256R1())

    def jwk(self) -> dict[str, Any]:
        numbers = self.private.public_key().public_numbers()
        if self.alg == "RS256":
            return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid, "n": _uint(numbers.n), "e": _uint(numbers.e)}
        return {"kty": "EC", "use": "sig", "alg": "ES256", "kid": self.kid, "crv": "P-256", "x": _uint(numbers.x, 32), "y": _uint(numbers.y, 32)}

    def sign(self, signing_input: bytes) -> bytes:
        if self.alg == "RS256":
            return self.private.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        r, s = decode_dss_signature(self.private.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def sign_token(header: dict[str, Any], claims: dict[str, Any], key: SigningKey) -> str:
    signing_input = f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}".encode()
    signature = b"" if header.get("alg") in ("none", "HS256") else key.sign(signing_input)
    return f"{signing_input.decode()}.{b64url(signature)}"


class FakeIdp:
    """Serves on https://127.0.0.1:<port>. `secret` makes it a confidential client (HTTP Basic)."""

    def __init__(self, ca: TestCa, key: SigningKey, *, secret: str | None = None, end_session: bool = True) -> None:
        self.key = key
        self.secret = secret
        self.end_session = end_session
        self.available = True
        self.delay = 0.0
        self.fail_refresh = False
        self.rotate_refresh = True
        self.access_expires_in = 3600
        self.id_overrides: dict[str, Any] = {}  # claim -> value for the next ID tokens; None removes the claim
        self.id_header: dict[str, Any] = {}
        self.access_claims: dict[str, Any] = {}
        self.requests: Counter[str] = Counter()
        self.token_calls: list[dict[str, str]] = []
        self._codes: dict[str, dict[str, Any]] = {}
        self._refresh: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: dict[str, Any] | bytes) -> None:
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                idp.requests[self.path] += 1
                if idp.delay:
                    time.sleep(idp.delay)
                if not idp.available:
                    return self._send(503, {})
                if self.path == "/.well-known/openid-configuration":
                    doc = {"issuer": idp.issuer, "authorization_endpoint": idp.issuer + "/authorize",
                           "token_endpoint": idp.issuer + "/token", "jwks_uri": idp.issuer + "/jwks"}
                    if idp.end_session:
                        doc["end_session_endpoint"] = idp.issuer + "/logout"
                    return self._send(200, doc)
                if self.path == "/jwks":
                    return self._send(200, {"keys": [idp.key.jwk()]})
                self._send(404, {})

            def do_POST(self) -> None:
                idp.requests[self.path] += 1
                if idp.delay:
                    time.sleep(idp.delay)
                length = int(self.headers.get("content-length", "0"))
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                if not idp.available:
                    return self._send(503, {})
                if self.path != "/token":
                    return self._send(404, {})
                status, body = idp.token(form, self.headers.get("authorization"))
                self._send(status, body)

        issued = ca.issue("fake-idp", ["127.0.0.1"])
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(issued.cert_file, issued.key_file)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.httpd.daemon_threads = True
        self.issuer = f"https://127.0.0.1:{self.httpd.server_address[1]}"
        self.ca_file = ca.ca_file
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # --- the user's browser at the IdP ------------------------------------------------------------

    def authorize(self, url: str, *, sub: str = "alice", auth_time: int | None = None, **claims: Any) -> dict[str, str]:
        """Plays sign-in: validates the authorization request and returns the callback query
        (`code`, `state`). Extra keyword arguments become ID token claims."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == self.issuer + "/authorize", url
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        assert query["response_type"] == "code" and query["code_challenge_method"] == "S256", query
        assert query["client_id"] == CLIENT_ID and {"state", "nonce", "code_challenge", "redirect_uri", "scope"} <= query.keys()
        code = secrets.token_urlsafe(16)
        with self._lock:
            self._codes[code] = {
                "challenge": query["code_challenge"], "nonce": query["nonce"], "redirect_uri": query["redirect_uri"], "sub": sub,
                "auth_time": auth_time if auth_time is not None else int(time.time()), "claims": claims, "query": query,
            }
        return {"code": code, "state": query["state"]}

    # --- the token endpoint -------------------------------------------------------------------------

    def _client_ok(self, form: dict[str, str], authorization: str | None) -> bool:
        if self.secret is None:
            return form.get("client_id") == CLIENT_ID
        if not authorization or not authorization.startswith("Basic "):
            return False
        return base64.b64decode(authorization[6:]).decode() == f"{CLIENT_ID}:{self.secret}"

    def _mint(self, kind: str, sub: str, nonce: str | None, auth_time: int, claims: dict[str, Any]) -> str:
        now = int(time.time())
        if kind == "id":
            body: dict[str, Any] = {"iss": self.issuer, "aud": CLIENT_ID, "sub": sub, "iat": now, "exp": now + 300,
                                    "nonce": nonce, "auth_time": auth_time, **claims, **self.id_overrides}
        else:
            body = {"iss": self.issuer, "aud": AUDIENCE, "sub": sub, "iat": now, "exp": now + self.access_expires_in,
                    "jti": secrets.token_hex(8), **self.access_claims}
        header = {"alg": self.key.alg, "typ": "JWT", "kid": self.key.kid, **(self.id_header if kind == "id" else {})}
        return sign_token({k: v for k, v in header.items() if v is not None}, {k: v for k, v in body.items() if v is not None}, self.key)

    def token(self, form: dict[str, str], authorization: str | None) -> tuple[int, dict[str, Any]]:
        self.token_calls.append(dict(form))
        if not self._client_ok(form, authorization):
            return 401, {"error": "invalid_client"}
        with self._lock:
            if form.get("grant_type") == "authorization_code":
                grant = self._codes.pop(form.get("code", ""), None)
                challenge = b64url(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
                if grant is None or grant["challenge"] != challenge or grant["redirect_uri"] != form.get("redirect_uri"):
                    return 400, {"error": "invalid_grant"}
            elif form.get("grant_type") == "refresh_token":
                if self.fail_refresh:
                    return 400, {"error": "invalid_grant"}
                grant = self._refresh.pop(form.get("refresh_token", ""), None) if self.rotate_refresh else self._refresh.get(form.get("refresh_token", ""))
                if grant is None:
                    return 400, {"error": "invalid_grant"}
            else:
                return 400, {"error": "unsupported_grant_type"}
            refresh = secrets.token_urlsafe(24)
            self._refresh[refresh] = grant
        response: dict[str, Any] = {
            "token_type": "Bearer", "expires_in": self.access_expires_in, "refresh_token": refresh,
            "access_token": self._mint("access", grant["sub"], None, grant["auth_time"], {}),
        }
        if form["grant_type"] == "authorization_code":
            response["id_token"] = self._mint("id", grant["sub"], grant["nonce"], grant["auth_time"], grant["claims"])
        return 200, response
```

Create `python/managed-console/tests/pki.py`:

```python
"""A throwaway CA that issues server certificates for the test servers. Generated per test session in
pytest's temporary directory; nothing here is committed or reused outside the tests."""

from __future__ import annotations

import datetime as dt
import ipaddress
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


@dataclass
class Issued:
    cert_file: Path
    key_file: Path


class TestCa:
    __test__ = False  # not a pytest test class

    def __init__(self, directory: Path, name: str = "ZAAF Gracia console test CA") -> None:
        self.directory = directory
        self.key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        self.cert = (
            x509.CertificateBuilder()
            .subject_name(_name(name))
            .issuer_name(_name(name))
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
                    key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False)
            .sign(self.key, hashes.SHA256())
        )
        self.ca_file = directory / "test-ca.pem"
        self.ca_file.write_bytes(self.cert.public_bytes(serialization.Encoding.PEM))

    def issue(self, label: str, hostnames: list[str]) -> Issued:
        """A server certificate for `hostnames` (DNS names or IP literals)."""
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        sans: list[x509.GeneralName] = []
        for host in hostnames:
            try:
                sans.append(x509.IPAddress(ipaddress.ip_address(host)))
            except ValueError:
                sans.append(x509.DNSName(host))
        cert = (
            x509.CertificateBuilder()
            .subject_name(_name(hostnames[0]))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            # Python 3.13+ verifies strictly (VERIFY_X509_STRICT) and requires these.
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
            .sign(self.key, hashes.SHA256())
        )
        issued = Issued(self.directory / f"{label}.crt", self.directory / f"{label}.key")
        issued.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        issued.key_file.write_bytes(
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )
        return issued
```

Create `python/managed-console/tests/test_oidc.py`:

```python
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable
from typing import Any, TypeVar
from urllib.parse import parse_qs, urlsplit

import pytest
from fake_idp import CLIENT_ID, FakeIdp, SigningKey, sign_token

from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, IdTokenInvalid, OidcClient, pkce_challenge
from zaaf_console_managed.settings import OidcSettings

T = TypeVar("T")
REDIRECT = "https://console.example.com/auth/callback"
VERIFIER = "v" * 64


def run(coro: Awaitable[T]) -> T:
    return asyncio.run(coro)  # type: ignore[arg-type]


def make(idp: FakeIdp, *, secret: str | None = None, **overrides: Any) -> OidcClient:
    settings = OidcSettings(
        issuer=idp.issuer, client_id=CLIENT_ID, client_secret_file=None, scopes=("openid", "offline_access"),
        extra_authorize_params=overrides.pop("extra", {}), ca_file=idp.ca_file, algorithms=("RS256", "ES256"),
    )
    return OidcClient(settings, redirect_uri=REDIRECT, post_logout_redirect_uri="https://console.example.com/", client_secret=secret)


async def sign_in(client: OidcClient, idp: FakeIdp, **claims: Any):  # noqa: ANN201
    url = await client.authorization_url(state="st", nonce="nn", challenge=pkce_challenge(VERIFIER))
    callback = idp.authorize(url, **claims)
    return await client.exchange_code(callback["code"], VERIFIER, "nn")


def test_authorization_url_carries_pkce_and_extras(idp: FakeIdp) -> None:
    client = make(idp, extra={"audience": "gateway-control"})
    url = run(client.authorization_url(state="st", nonce="nn", challenge="ch"))
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == idp.issuer + "/authorize"
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert query == {
        "audience": "gateway-control", "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
        "scope": "openid offline_access", "state": "st", "nonce": "nn", "code_challenge": "ch", "code_challenge_method": "S256",
    }


def test_public_client_sign_in(idp: FakeIdp) -> None:
    tokens, identity = run(sign_in(make(idp), idp, sub="alice", preferred_username="Alice A", email="a@example.com"))
    assert (identity.subject, identity.display) == ("alice", "Alice A")
    assert tokens.refresh_token and tokens.id_token and tokens.access_token
    assert "client_id" in idp.token_calls[0] and "code_verifier" in idp.token_calls[0]
    assert tokens.access_expires_at > time.time() + 3000
    assert tokens.access_token not in repr(tokens) and (tokens.refresh_token or "") not in repr(tokens)


def test_confidential_client_uses_basic_authentication(test_ca, rsa_key) -> None:  # noqa: ANN001
    idp = FakeIdp(test_ca, rsa_key, secret="s3cret")
    try:
        _, identity = run(sign_in(make(idp, secret="s3cret"), idp))
        assert identity.subject == "alice"
        assert "client_id" not in idp.token_calls[0]
        with pytest.raises(IdpRejected):
            run(sign_in(make(idp, secret="wrong"), idp))
    finally:
        idp.stop()


def test_display_falls_back_and_is_cleaned(idp: FakeIdp) -> None:
    client = make(idp)
    assert run(sign_in(client, idp, sub="bob", email="bob@example.com"))[1].display == "bob@example.com"
    assert run(sign_in(client, idp, sub="carol"))[1].display == "carol"
    hostile = "a\x00b‮c" + "x" * 300
    display = run(sign_in(client, idp, sub="dave", preferred_username=hostile))[1].display
    assert display.startswith("a�b�c") and len(display) == 128


def test_auth_time_is_read_when_it_is_an_integer(idp: FakeIdp) -> None:
    assert run(sign_in(make(idp), idp, auth_time=1234))[1].auth_time == 1234
    idp.id_overrides = {"auth_time": "soon"}
    assert run(sign_in(make(idp), idp))[1].auth_time is None


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"nonce": "other"}, "nonce_mismatch"),
        ({"nonce": None}, "nonce_mismatch"),
        ({"iss": "https://evil.example.com"}, "InvalidIssuerError"),
        ({"aud": "someone-else"}, "InvalidAudienceError"),
        ({"aud": [CLIENT_ID, "other"]}, "azp_mismatch"),
        ({"exp": 1}, "ExpiredSignatureError"),
        ({"sub": None}, "MissingRequiredClaimError"),
        ({"iat": None}, "MissingRequiredClaimError"),
        ({"iat": int(time.time()) + 3600}, "ImmatureSignatureError"),
    ],
)
def test_id_token_tampering_is_refused(idp: FakeIdp, overrides: dict[str, Any], reason: str) -> None:
    idp.id_overrides = overrides
    with pytest.raises(IdTokenInvalid) as caught:
        run(sign_in(make(idp), idp))
    assert caught.value.reason == reason


def test_azp_is_accepted_when_it_names_the_client(idp: FakeIdp) -> None:
    idp.id_overrides = {"aud": [CLIENT_ID, "other"], "azp": CLIENT_ID}
    assert run(sign_in(make(idp), idp))[1].subject == "alice"


@pytest.mark.parametrize("header", [{"alg": "none"}, {"alg": "HS256"}, {"kid": None}, {"crit": ["x"]}, {"kid": "unknown"}])
def test_id_token_header_tampering_is_refused(idp: FakeIdp, header: dict[str, Any]) -> None:
    idp.id_header = header
    with pytest.raises(IdTokenInvalid):
        run(sign_in(make(idp), idp))


def test_id_token_signed_by_another_key_is_refused(idp: FakeIdp) -> None:
    client = make(idp)
    now = int(time.time())
    forged = sign_token(
        {"alg": "RS256", "kid": "rsa-1", "typ": "JWT"},
        {"iss": idp.issuer, "aud": CLIENT_ID, "sub": "mallory", "iat": now, "exp": now + 300, "nonce": "nn"},
        SigningKey("rsa-1", "RS256"),
    )
    with pytest.raises(IdTokenInvalid) as caught:
        run(client.verify_id_token(forged, "nn"))
    assert caught.value.reason == "InvalidSignatureError"


def test_a_rotated_key_is_picked_up_on_an_unknown_kid(idp: FakeIdp) -> None:
    client = make(idp)
    run(sign_in(client, idp))
    idp.key = SigningKey("rsa-2", "RS256")
    client._last_attempt = None  # noqa: SLF001 - the 30 s fetch limit is not what this test is about
    assert run(sign_in(client, idp))[1].subject == "alice"


def test_wrong_verifier_and_replayed_code_are_rejected(idp: FakeIdp) -> None:
    client = make(idp)
    url = run(client.authorization_url(state="st", nonce="nn", challenge=pkce_challenge(VERIFIER)))
    code = idp.authorize(url)["code"]
    with pytest.raises(IdpRejected):
        run(client.exchange_code(code, "w" * 64, "nn"))
    code = idp.authorize(url)["code"]
    run(client.exchange_code(code, VERIFIER, "nn"))
    with pytest.raises(IdpRejected):
        run(client.exchange_code(code, VERIFIER, "nn"))


def test_refresh_rotates_and_rejection_is_reported(idp: FakeIdp) -> None:
    client = make(idp)
    tokens, _ = run(sign_in(client, idp))
    assert tokens.refresh_token is not None
    renewed = run(client.refresh(tokens.refresh_token))
    assert renewed.refresh_token not in (None, tokens.refresh_token)
    assert renewed.id_token is None
    with pytest.raises(IdpRejected):
        run(client.refresh(tokens.refresh_token))  # the old one was used
    idp.fail_refresh = True
    with pytest.raises(IdpRejected):
        run(client.refresh(renewed.refresh_token or ""))


def test_unavailable_idp_is_reported_not_rejected(idp: FakeIdp) -> None:
    client = make(idp)
    idp.available = False
    with pytest.raises(IdpUnavailable):
        run(client.authorization_url(state="s", nonce="n", challenge="c"))
    assert run(client.ensure_ready()) is False
    fetched = idp.requests["/.well-known/openid-configuration"]
    idp.available = True
    assert run(client.ensure_ready()) is False  # at most one fetch per 30 s
    assert idp.requests["/.well-known/openid-configuration"] == fetched
    client._last_attempt = None  # noqa: SLF001 - skip the 30 s wait
    assert run(client.ensure_ready()) is True


def test_discovery_with_the_wrong_issuer_is_unusable(idp: FakeIdp) -> None:
    client = make(idp)
    client._settings = OidcSettings(**{**client._settings.__dict__, "issuer": idp.issuer + "/other"})  # noqa: SLF001
    with pytest.raises(IdpUnavailable):
        run(client.discovery())


def test_end_session_url(idp: FakeIdp) -> None:
    url = run(make(idp).end_session_url("the.id.token"))
    assert url is not None
    parts = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    assert parts.path == "/logout"
    assert query == {"post_logout_redirect_uri": "https://console.example.com/", "client_id": CLIENT_ID, "id_token_hint": "the.id.token"}
    idp.end_session = False
    assert run(make(idp).end_session_url("x")) is None
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_oidc.py)
```

Expected:

```text
ERROR tests/test_oidc.py
1 error in <time>
```

- [ ] **Step 3: Implement**

Create `python/managed-console/src/zaaf_console_managed/oidc.py`:

```python
"""The OIDC relying party (spec D2, §5.2): discovery, the authorization URL (code flow with PKCE
S256), the code exchange, ID token checks, refresh and the end-session URL.

The access token is opaque here: it goes to the control plane, which verifies it. The ID token is
checked at sign-in and kept only to hint the IdP's logout. IdP text is never echoed: a failure is
one of the exception classes below and the caller maps it to a fixed code.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx2
import jwt

from zaaf_console_managed.logs import log
from zaaf_console_managed.settings import OidcSettings

FETCH_TIMEOUT_SECONDS = 5.0
DISCOVERY_CAP_BYTES = 64 * 1024
JWKS_CAP_BYTES = 256 * 1024
TOKEN_CAP_BYTES = 128 * 1024
MAX_ACCESS_TOKEN_BYTES = 8192  # the control plane refuses anything larger
CLOCK_SKEW_SECONDS = 30
DISCOVERY_REFRESH_SECONDS = 3600.0
JWKS_REFRESH_SECONDS = 300.0
JWKS_MAX_STALE_SECONDS = 900.0
MIN_FETCH_INTERVAL_SECONDS = 30.0
DEFAULT_EXPIRES_IN = 300
KEY_TYPES = {"RS256": "RSA", "ES256": "EC"}
PRIVATE_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth"})
BASE64URL_RE = re.compile(r"[A-Za-z0-9_-]+")


class IdpUnavailable(Exception):
    """The IdP did not answer usefully (network, TLS, 5xx, bad JSON, no usable keys)."""


class IdpRejected(Exception):
    """The IdP answered and said no (an invalid or used code, a revoked refresh token)."""


class IdTokenInvalid(Exception):
    """The ID token failed a check. `reason` is for the log only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    id_token: str | None = field(repr=False)
    access_expires_at: float


@dataclass(frozen=True)
class Identity:
    subject: str
    display: str
    auth_time: int | None


@dataclass(frozen=True)
class Discovery:
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    end_session_endpoint: str | None


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def clean_display(text: str) -> str:
    """Untrusted text kept short and free of control characters (the SPA renders it as text only)."""
    cleaned = "".join("�" if ord(c) < 32 or ord(c) == 127 or 0x202A <= ord(c) <= 0x202E or 0x2066 <= ord(c) <= 0x2069 else c for c in text)
    return cleaned[:128]


def _https(url: Any) -> str:
    if not isinstance(url, str):
        raise IdpUnavailable("discovery_invalid")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.fragment or any(ord(c) < 32 or ord(c) == 127 or c == " " for c in url):
        raise IdpUnavailable("discovery_invalid")
    return url


def _base64url_int(value: Any) -> int | None:
    if not isinstance(value, str) or not BASE64URL_RE.fullmatch(value):
        return None
    try:
        return int.from_bytes(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)), "big")
    except ValueError:
        return None


def parse_jwks(document: dict[str, Any]) -> dict[tuple[str, str], Any]:
    """Usable public keys by (kid, alg): RSA 2048 to 8192 bits for RS256, EC P-256 for ES256."""
    entries = document.get("keys")
    if not isinstance(entries, list):
        raise IdpUnavailable("jwks_invalid")
    keys: dict[tuple[str, str], Any] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kid = entry.get("kid")
        if not isinstance(kid, str) or not kid or entry.get("use", "sig") != "sig" or PRIVATE_MEMBERS & entry.keys():
            continue
        for alg, kty in KEY_TYPES.items():
            if entry.get("kty") != kty or entry.get("alg", alg) != alg:
                continue
            if kty == "EC" and entry.get("crv") != "P-256":
                continue
            if kty == "RSA":
                n, e = _base64url_int(entry.get("n")), _base64url_int(entry.get("e"))
                if n is None or e is None or e % 2 == 0 or e < 65537 or not 2048 <= n.bit_length() <= 8192:
                    continue
            try:
                keys[(kid, alg)] = jwt.PyJWK(entry, algorithm=alg).key
            except (jwt.PyJWTError, ValueError, TypeError, KeyError):
                continue
    return keys


class OidcClient:
    def __init__(
        self,
        settings: OidcSettings,
        *,
        redirect_uri: str,
        post_logout_redirect_uri: str,
        client_secret: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._redirect_uri = redirect_uri
        self._post_logout = post_logout_redirect_uri
        self._secret = client_secret
        self._clock = clock
        self._verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(settings.ca_file)) if settings.ca_file is not None else True
        )
        self._discovery: Discovery | None = None
        self._discovered_at = 0.0
        self._keys: dict[tuple[str, str], Any] = {}
        self._keys_at: float | None = None
        self._last_attempt: float | None = None
        self._lock = asyncio.Lock()
        self._monotonic = time.monotonic

    # --- HTTP ---------------------------------------------------------------------------------

    def _client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(verify=self._verify, follow_redirects=False, timeout=FETCH_TIMEOUT_SECONDS, trust_env=False)

    async def _read(self, method: str, url: str, cap: int, **kwargs: Any) -> tuple[int, bytes]:
        async def run() -> tuple[int, bytes]:
            async with self._client() as client:
                async with client.stream(method, url, **kwargs) as response:
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > cap:
                            raise IdpUnavailable("too_large")
                    return response.status_code, bytes(body)

        try:
            return await asyncio.wait_for(run(), FETCH_TIMEOUT_SECONDS)
        except IdpUnavailable:
            raise
        except Exception as error:  # noqa: BLE001 - httpx2 errors, TLS, OSError, timeouts and anyio's ExceptionGroup alike
            raise IdpUnavailable("unreachable") from error

    @staticmethod
    def _json_object(body: bytes) -> dict[str, Any]:
        try:
            value = json.loads(body)
        except Exception as error:  # noqa: BLE001 - invalid UTF-8, invalid JSON, nesting too deep
            raise IdpUnavailable("not_json") from error
        if not isinstance(value, dict):
            raise IdpUnavailable("not_json")
        return value

    # --- discovery and keys ---------------------------------------------------------------------

    async def discovery(self) -> Discovery:
        if self._discovery is not None and self._monotonic() - self._discovered_at < DISCOVERY_REFRESH_SECONDS:
            return self._discovery
        url = self._settings.issuer.rstrip("/") + "/.well-known/openid-configuration"
        status, body = await self._read("GET", url, DISCOVERY_CAP_BYTES, headers={"Accept": "application/json"})
        if status != 200:
            raise IdpUnavailable("status")
        document = self._json_object(body)
        if document.get("issuer") != self._settings.issuer:
            log("oidc_discovery_invalid", level="warn", reason="issuer_mismatch")
            raise IdpUnavailable("discovery_invalid")
        end_session = document.get("end_session_endpoint")
        self._discovery = Discovery(
            authorization_endpoint=_https(document.get("authorization_endpoint")),
            token_endpoint=_https(document.get("token_endpoint")),
            jwks_uri=_https(document.get("jwks_uri")),
            end_session_endpoint=_https(end_session) if end_session is not None else None,
        )
        self._discovered_at = self._monotonic()
        return self._discovery

    def keys_usable(self) -> bool:
        return self._keys_at is not None and self._monotonic() - self._keys_at <= JWKS_MAX_STALE_SECONDS

    async def _refresh_keys(self) -> None:
        self._last_attempt = self._monotonic()
        discovery = await self.discovery()
        status, body = await self._read("GET", discovery.jwks_uri, JWKS_CAP_BYTES, headers={"Accept": "application/json"})
        if status != 200:
            raise IdpUnavailable("status")
        self._keys = parse_jwks(self._json_object(body))
        self._keys_at = self._monotonic()

    async def ensure_ready(self) -> bool:
        """For readiness: fetch discovery and keys when due (at most once per 30 s); report usability."""
        async with self._lock:
            now = self._monotonic()
            due = self._keys_at is None or now - self._keys_at >= JWKS_REFRESH_SECONDS
            if due and (self._last_attempt is None or now - self._last_attempt >= MIN_FETCH_INTERVAL_SECONDS):
                try:
                    await self._refresh_keys()
                except IdpUnavailable as error:
                    log("oidc_fetch_failed", level="warn", reason=str(error))
        return self.keys_usable()

    async def _key_for(self, kid: str, alg: str) -> Any:
        await self.ensure_ready()
        if not self.keys_usable():
            raise IdpUnavailable("no_keys")
        key = self._keys.get((kid, alg))
        if key is None:
            async with self._lock:
                if self._last_attempt is None or self._monotonic() - self._last_attempt >= MIN_FETCH_INTERVAL_SECONDS:
                    await self._refresh_keys()
                key = self._keys.get((kid, alg))
        if key is None:
            raise IdTokenInvalid("unknown_kid")
        return key

    # --- sign-in ---------------------------------------------------------------------------------

    async def authorization_url(self, *, state: str, nonce: str, challenge: str) -> str:
        discovery = await self.discovery()
        params: dict[str, str] = {
            **self._settings.extra_authorize_params,
            "response_type": "code",
            "client_id": self._settings.client_id,
            "redirect_uri": self._redirect_uri,
            "scope": " ".join(self._settings.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        separator = "&" if urlsplit(discovery.authorization_endpoint).query else "?"
        return discovery.authorization_endpoint + separator + urlencode(params)

    def _client_auth(self) -> tuple[dict[str, str], dict[str, str]]:
        """(form fields, headers): a confidential client uses HTTP Basic, a public client sends its id."""
        if self._secret is None:
            return {"client_id": self._settings.client_id}, {}
        credentials = f"{quote_plus(self._settings.client_id)}:{quote_plus(self._secret)}"
        return {}, {"Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()}

    async def _token_request(self, form: dict[str, str]) -> dict[str, Any]:
        discovery = await self.discovery()
        auth_form, headers = self._client_auth()
        status, body = await self._read(
            "POST", discovery.token_endpoint, TOKEN_CAP_BYTES,
            data={**form, **auth_form}, headers={"Accept": "application/json", **headers},
        )
        if status in (400, 401):
            raise IdpRejected()
        if status != 200:
            raise IdpUnavailable("status")
        return self._json_object(body)

    def _tokens(self, response: dict[str, Any], previous_refresh: str | None = None) -> Tokens:
        access = response.get("access_token")
        token_type = response.get("token_type")
        if (
            not isinstance(access, str)
            or not access
            or len(access.encode()) > MAX_ACCESS_TOKEN_BYTES
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
        ):
            raise IdpRejected()
        expires_in = response.get("expires_in", DEFAULT_EXPIRES_IN)
        if isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in < 1:
            expires_in = DEFAULT_EXPIRES_IN
        refresh = response.get("refresh_token")
        id_token = response.get("id_token")
        return Tokens(
            access_token=access,
            refresh_token=refresh if isinstance(refresh, str) and refresh else previous_refresh,
            id_token=id_token if isinstance(id_token, str) and id_token else None,
            access_expires_at=self._clock() + min(expires_in, 86400),
        )

    async def exchange_code(self, code: str, verifier: str, nonce: str) -> tuple[Tokens, Identity]:
        response = await self._token_request(
            {"grant_type": "authorization_code", "code": code, "redirect_uri": self._redirect_uri, "code_verifier": verifier}
        )
        tokens = self._tokens(response)
        if tokens.id_token is None:
            raise IdTokenInvalid("missing_id_token")
        return tokens, await self.verify_id_token(tokens.id_token, nonce)

    async def verify_id_token(self, token: str, nonce: str) -> Identity:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as error:
            raise IdTokenInvalid("malformed") from error
        alg, kid = header.get("alg"), header.get("kid")
        if alg not in self._settings.algorithms or not isinstance(kid, str) or not kid or "crit" in header:
            raise IdTokenInvalid("alg_not_allowed")
        key = await self._key_for(kid, alg)
        try:
            claims = jwt.decode(
                token, key=key, algorithms=[alg], audience=self._settings.client_id, issuer=self._settings.issuer,
                leeway=CLOCK_SKEW_SECONDS, options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as error:
            raise IdTokenInvalid(type(error).__name__) from error
        audience = claims.get("aud")
        if isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != self._settings.client_id:
            raise IdTokenInvalid("azp_mismatch")
        found = claims.get("nonce")
        if not isinstance(found, str) or not hmac.compare_digest(found.encode(), nonce.encode()):
            raise IdTokenInvalid("nonce_mismatch")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not 1 <= len(subject) <= 255:
            raise IdTokenInvalid("missing_claim")
        shown = next((claims[k] for k in ("preferred_username", "email") if isinstance(claims.get(k), str) and claims[k]), subject)
        auth_time = claims.get("auth_time")
        return Identity(subject, clean_display(shown), auth_time if isinstance(auth_time, int) and not isinstance(auth_time, bool) else None)

    # --- session lifetime -------------------------------------------------------------------------

    async def refresh(self, refresh_token: str) -> Tokens:
        response = await self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
        return self._tokens(response, previous_refresh=refresh_token)

    async def end_session_url(self, id_token: str | None) -> str | None:
        """The IdP's logout URL with `id_token_hint` and `post_logout_redirect_uri`, or None."""
        try:
            discovery = await self.discovery()
        except IdpUnavailable:
            return None
        if discovery.end_session_endpoint is None:
            return None
        params = {"post_logout_redirect_uri": self._post_logout, "client_id": self._settings.client_id}
        if id_token is not None:
            params["id_token_hint"] = id_token
        separator = "&" if urlsplit(discovery.end_session_endpoint).query else "?"
        return discovery.end_session_endpoint + separator + urlencode(params)
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_oidc.py)
```

Expected:

```text
27 passed in <time>
```

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
69 passed in <time>
```

- [ ] **Step 5: Commit**

```bash
git add python/managed-console/src/zaaf_console_managed/oidc.py \
  python/managed-console/tests/conftest.py \
  python/managed-console/tests/fake_idp.py \
  python/managed-console/tests/pki.py \
  python/managed-console/tests/test_oidc.py && git commit -m "feat(console-managed): OIDC client with PKCE, ID token checks and refresh"
```

---

### Task 3: Sessions and login state

Spec D3, §5.2 (`return`), §17.1. Server-side sessions keyed by 256-bit ids (8 h absolute, 30 min idle, at most 1000), a fresh id at every sign-in, single-use login state with a 10 minute TTL, and the `return` allow-list that rejects open redirects.

**Files:**
- Create: `python/managed-console/src/zaaf_console_managed/sessions.py`, `python/managed-console/tests/test_sessions.py`

**Interfaces:**
- Consumes: Task 2's `Tokens`, `Identity`; Task 1's `SessionSettings`.
- Produces:
  - `sessions.py`: `Session(id, subject, display, csrf_token, created_at, last_seen, authenticated_at, access_token, refresh_token, id_token, access_expires_at, refresh_lock, in_flight)` with `apply(tokens)`; `SessionStore(settings: SessionSettings, clock=time.time)` with `create(identity, tokens) -> Session` (raises `TooManySessions` when full of sessions idle for less than `EVICTABLE_IDLE_SECONDS = 300`), `get(session_id) -> Session | None` (touches `last_seen`; an expired session is deleted), `delete(session_id)`.
  - `LoginState(state, nonce, verifier, return_path, created_at)`, `LoginStore(clock)` with `create(return_path) -> LoginState`, `take(state) -> LoginState | None` (single use, `LOGIN_TTL_SECONDS = 600`, `MAX_PENDING_LOGINS = 1000`); `safe_return_path(value) -> str` (a single leading `/`, at most `RETURN_PATH_MAX = 512`, no `//`, scheme, backslash or control character, else `/`).

- [ ] **Step 1: Write the failing tests**

Create `python/managed-console/tests/test_sessions.py`:

```python
from __future__ import annotations

import pytest
from conftest import FakeClock

from zaaf_console_managed.oidc import Identity, Tokens
from zaaf_console_managed.sessions import (
    EVICTABLE_IDLE_SECONDS,
    LOGIN_TTL_SECONDS,
    MAX_PENDING_LOGINS,
    LoginStore,
    SessionStore,
    TooManySessions,
    safe_return_path,
)
from zaaf_console_managed.settings import SessionSettings

IDENTITY = Identity("alice", "Alice", None)


def tokens(clock: FakeClock) -> Tokens:
    return Tokens("AT-secret", "RT-secret", "IT-secret", clock() + 3600)


def store(clock: FakeClock, **kwargs: int) -> SessionStore:
    return SessionStore(SessionSettings(**kwargs), clock)


def test_create_gives_unique_unguessable_ids_and_csrf_tokens(clock: FakeClock) -> None:
    sessions = store(clock)
    a, b = sessions.create(IDENTITY, tokens(clock)), sessions.create(IDENTITY, tokens(clock))
    assert a.id != b.id and a.csrf_token != b.csrf_token and a.csrf_token != a.id
    assert len(a.id) >= 43  # 256 bits, URL-safe base64
    assert (a.subject, a.display, a.authenticated_at) == ("alice", "Alice", clock())
    assert "AT-secret" not in repr(a) and "RT-secret" not in repr(a) and "IT-secret" not in repr(a)


def test_idle_and_absolute_expiry(clock: FakeClock) -> None:
    sessions = store(clock)
    session = sessions.create(IDENTITY, tokens(clock))
    clock.advance(1799)
    assert sessions.get(session.id) is session  # touching it restarts the idle timer
    clock.advance(1799)
    assert sessions.get(session.id) is session
    clock.advance(1800)
    assert sessions.get(session.id) is None
    assert len(sessions) == 0

    keep = sessions.create(IDENTITY, tokens(clock))
    for _ in range(16):
        clock.advance(1700)
        assert sessions.get(keep.id) is not None
    clock.advance(1700)
    assert sessions.get(keep.id) is None  # 8 hours since creation, however active


def test_unknown_id_and_delete(clock: FakeClock) -> None:
    sessions = store(clock)
    assert sessions.get("nope") is None
    session = sessions.create(IDENTITY, tokens(clock))
    sessions.delete(session.id)
    sessions.delete(session.id)
    assert sessions.get(session.id) is None


def test_cap_evicts_only_a_long_idle_session(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=2)
    first = sessions.create(IDENTITY, tokens(clock))
    clock.advance(10)
    sessions.create(IDENTITY, tokens(clock))
    with pytest.raises(TooManySessions):
        sessions.create(IDENTITY, tokens(clock))
    clock.advance(EVICTABLE_IDLE_SECONDS)
    newest = sessions.create(IDENTITY, tokens(clock))
    assert sessions.get(first.id) is None and sessions.get(newest.id) is newest
    assert len(sessions) == 2


def test_cap_frees_expired_sessions_first(clock: FakeClock) -> None:
    sessions = store(clock, max_sessions=1, idle_seconds=60)
    sessions.create(IDENTITY, tokens(clock))
    clock.advance(61)
    assert sessions.create(IDENTITY, tokens(clock)) is not None


def test_apply_replaces_the_tokens(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock))
    session.apply(Tokens("a2", "r2", None, clock() + 99))
    assert (session.access_token, session.refresh_token, session.access_expires_at) == ("a2", "r2", clock() + 99)
    assert session.id_token == "IT-secret"  # the ID token only changes at sign-in


def test_login_state_is_single_use_and_expires(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    login = logins.create("/sets/prod/")
    assert len({login.state, login.nonce, login.verifier, login.binder}) == 4
    assert logins.take(login.state) == login
    assert logins.take(login.state) is None
    expired = logins.create(None)
    clock.advance(LOGIN_TTL_SECONDS)
    assert logins.take(expired.state) is None
    assert logins.take("unknown") is None


def test_pending_logins_are_capped(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    first = logins.create(None)
    for _ in range(MAX_PENDING_LOGINS):
        logins.create(None)
    assert logins.take(first.state) is None


@pytest.mark.parametrize(
    "value, expected",
    [
        ("/", "/"),
        ("/sets/prod/configuration", "/sets/prod/configuration"),
        ("/sets/prod/?tab=1", "/sets/prod/?tab=1"),
        (None, "/"),
        ("", "/"),
        ("sets/prod", "/"),
        ("//evil.example.com", "/"),
        ("/\\evil.example.com", "/"),
        ("https://evil.example.com/", "/"),
        ("javascript:alert(1)", "/"),
        ("/a\nb", "/"),
        ("/a\x00b", "/"),
        ("/" + "a" * 512, "/"),
        ("/" + "a" * 511, "/" + "a" * 511),
        ("/api/managed/me", "/"),
        ("/auth/login", "/"),
        ("/apiary", "/apiary"),
    ],
)
def test_return_path_allow_list(value: str | None, expected: str) -> None:
    assert safe_return_path(value) == expected
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_sessions.py)
```

Expected:

```text
ERROR tests/test_sessions.py
1 error in <time>
```

- [ ] **Step 3: Implement**

Create `python/managed-console/src/zaaf_console_managed/sessions.py`:

```python
"""Server-side sessions and pending sign-ins, in memory (spec D3).

A session id is 256 random bits. The session holds the user's tokens, which never leave this
process. Wall clock on purpose: a monotonic clock stops during suspend and would let a session
outlive its 8 h and 30 min limits.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from zaaf_console_managed.oidc import Identity, Tokens
from zaaf_console_managed.settings import SessionSettings

LOGIN_TTL_SECONDS = 600
MAX_PENDING_LOGINS = 1000
# At the session cap, the longest-idle session is evicted only when it has been idle this long.
EVICTABLE_IDLE_SECONDS = 300
RETURN_PATH_MAX = 512


class TooManySessions(Exception):
    """The session cap is reached and nothing can be evicted (503 `too_many_sessions`)."""


@dataclass(eq=False)
class Session:
    id: str
    subject: str
    display: str
    csrf_token: str
    created_at: float
    last_seen: float
    # Sign-in time. Dangerous actions (U3m-c) need a sign-in or step-up within the last 10 minutes.
    authenticated_at: float
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    id_token: str | None = field(repr=False)
    access_expires_at: float = 0.0
    refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    in_flight: int = 0

    def apply(self, tokens: Tokens) -> None:
        self.access_token = tokens.access_token
        self.refresh_token = tokens.refresh_token
        self.access_expires_at = tokens.access_expires_at


class SessionStore:
    def __init__(self, settings: SessionSettings, clock: Callable[[], float] = time.time) -> None:
        self._settings = settings
        self._clock = clock
        self._sessions: dict[str, Session] = {}

    def _expired(self, session: Session, now: float) -> bool:
        return (
            now - session.created_at >= self._settings.absolute_seconds
            or now - session.last_seen >= self._settings.idle_seconds
        )

    def create(self, identity: Identity, tokens: Tokens) -> Session:
        """A new session with a new id (never a previous one: no fixation)."""
        now = self._clock()
        for stale in [sid for sid, s in self._sessions.items() if self._expired(s, now)]:
            del self._sessions[stale]
        if len(self._sessions) >= self._settings.max_sessions:
            oldest = min(self._sessions.values(), key=lambda s: s.last_seen)
            if now - oldest.last_seen < EVICTABLE_IDLE_SECONDS:
                raise TooManySessions()
            del self._sessions[oldest.id]
        session = Session(
            id=secrets.token_urlsafe(32), subject=identity.subject, display=identity.display,
            csrf_token=secrets.token_urlsafe(32), created_at=now, last_seen=now, authenticated_at=now,
            access_token=tokens.access_token, refresh_token=tokens.refresh_token, id_token=tokens.id_token,
            access_expires_at=tokens.access_expires_at,
        )
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        """The live session, marked as used; an expired one is removed and None returned."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        now = self._clock()
        if self._expired(session, now):
            del self._sessions[session_id]
            return None
        session.last_seen = now
        return session

    def delete(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def __len__(self) -> int:
        return len(self._sessions)


def safe_return_path(value: str | None) -> str:
    """A same-origin absolute path with a single leading slash, else "/". The SPA's own routes only:
    API and auth paths are not a place to land."""
    if (
        value is None
        or not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or len(value) > RETURN_PATH_MAX
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or value == "/api" or value.startswith("/api/")
        or value == "/auth" or value.startswith("/auth/")
    ):
        return "/"
    return value


@dataclass(frozen=True)
class LoginState:
    state: str
    nonce: str
    verifier: str
    binder: str  # the value of the login cookie that ties this state to one browser
    return_path: str
    created_at: float


class LoginStore:
    """Pending sign-ins: single use, 10 minute TTL, at most 1000 (the oldest are dropped)."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._pending: dict[str, LoginState] = {}

    def create(self, return_path: str | None) -> LoginState:
        now = self._clock()
        for stale in [k for k, v in self._pending.items() if now - v.created_at >= LOGIN_TTL_SECONDS]:
            del self._pending[stale]
        while len(self._pending) >= MAX_PENDING_LOGINS:
            del self._pending[next(iter(self._pending))]
        login = LoginState(
            state=secrets.token_urlsafe(32), nonce=secrets.token_urlsafe(32), verifier=secrets.token_urlsafe(48),
            binder=secrets.token_urlsafe(32), return_path=safe_return_path(return_path), created_at=now,
        )
        self._pending[login.state] = login
        return login

    def take(self, state: str) -> LoginState | None:
        """Removes and returns the pending sign-in, or None when unknown, used or expired."""
        login = self._pending.pop(state, None)
        if login is None or self._clock() - login.created_at >= LOGIN_TTL_SECONDS:
            return None
        return login
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_sessions.py)
```

Expected:

```text
25 passed in <time>
```

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
94 passed in <time>
```

- [ ] **Step 5: Commit**

```bash
git add python/managed-console/src/zaaf_console_managed/sessions.py \
  python/managed-console/tests/test_sessions.py && git commit -m "feat(console-managed): in-memory sessions and single-use login state"
```

---

### Task 4: Security middleware, headers, CSP and static files

Spec D4, §17.2, D20. One ASGI middleware sets the response headers on every response class, assigns the request id, writes the one log line, refuses a wrong `Host` (health endpoints exempt) and refuses every non-GET request without the custom header, the exact `Origin` and a non-cross-site `Sec-Fetch-Site`; the CSRF token comparison belongs to the app (Task 6). `static.py` serves the built SPA with a fallback for `/` and `/sets/*` that never answers `/api/*`, `/auth/*` or `/health/*`.

**Files:**
- Create: `python/managed-console/src/zaaf_console_managed/security.py`, `python/managed-console/src/zaaf_console_managed/static.py`, `python/managed-console/tests/test_security.py`

**Interfaces:**
- Consumes: Task 1's `Settings`, `log`, `Problem`, `problem_response`.
- Produces:
  - `security.py`: `CSP` (the exact string of spec §17.2), `CSRF_HEADER = "x-zaaf-console"`, `MAX_BODY_BYTES = 4_194_304`, `NO_STORE_PREFIXES`, `is_unprotected_host(path) -> bool`, `ConsoleSecurity(app, settings)` (sets `request.state.request_id`; adds `X-Console-Request-ID`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Content-Security-Policy`, HSTS when `public_origin` is https, `Cache-Control: no-store` under `/api/`, `/auth/`, `/health/`).
  - `static.py`: `mount_static(app, static_dir)`; hashed assets get `Cache-Control: public, max-age=31536000, immutable`, the shell `no-store`.

- [ ] **Step 1: Write the failing tests**

Create `python/managed-console/tests/test_security.py`:

```python
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from zaaf_console_managed.problems import Problem, install_problem_handlers
from zaaf_console_managed.security import CSP, ConsoleSecurity
from zaaf_console_managed.settings import Settings, parse_settings
from zaaf_console_managed.static import mount_static

ORIGIN = "https://console.example.com"
CSRF = {"X-ZAAF-Console": "1", "Origin": ORIGIN}


def make_settings(origin: str = ORIGIN) -> Settings:
    return parse_settings({
        "public_origin": origin,
        "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": "https://idp.example.com", "client_id": "c"},
    })


def make_app(static_dir: Path, settings: Settings | None = None) -> FastAPI:
    settings = settings or make_settings()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install_problem_handlers(app)
    app.add_middleware(ConsoleSecurity, settings=settings)

    @app.get("/api/ping")
    async def ping(request: Request) -> dict[str, Any]:
        return {"ok": True, "request_id": request.state.request_id}

    @app.post("/api/echo")
    async def echo(request: Request) -> dict[str, Any]:
        return {"length": len(await request.body())}

    @app.get("/api/boom")
    async def boom() -> None:
        raise RuntimeError("internal detail that must not leak")

    @app.get("/api/problem")
    async def problem() -> None:
        raise Problem(409, "demo", "A demo.")

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "live"}

    mount_static(app, static_dir)
    return app


@pytest.fixture
def client(static_dir: Path) -> TestClient:
    return TestClient(make_app(static_dir), base_url=ORIGIN)


def problem_code(response: Any) -> str:
    assert response.headers["content-type"].startswith("application/problem+json")
    return response.json()["code"]


def test_every_response_carries_the_security_headers(client: TestClient) -> None:
    for path in ("/api/ping", "/api/missing", "/", "/sets/prod/", "/health/live"):
        response = client.get(path)
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["content-security-policy"] == CSP
        assert response.headers["strict-transport-security"] == "max-age=31536000"
        assert response.headers["x-console-request-id"]
    assert "frame-ancestors 'none'" in CSP and "script-src 'self'" in CSP and "default-src 'none'" in CSP


def test_no_hsts_on_a_loopback_http_origin(static_dir: Path) -> None:
    settings = make_settings("http://127.0.0.1:8480")
    client = TestClient(make_app(static_dir, settings), base_url="http://127.0.0.1:8480")
    assert "strict-transport-security" not in client.get("/api/ping").headers


def test_no_store_on_api_and_health_and_the_spa_shell(client: TestClient) -> None:
    assert client.get("/api/ping").headers["cache-control"] == "no-store"
    assert client.get("/health/live").headers["cache-control"] == "no-store"
    assert client.get("/api/problem").headers["cache-control"] == "no-store"
    assert client.get("/").headers["cache-control"] == "no-store"
    assert client.get("/sets/prod/configuration").headers["cache-control"] == "no-store"
    assert "immutable" in client.get("/assets/app.js").headers["cache-control"]


def test_the_request_id_is_the_problem_request_id(client: TestClient) -> None:
    response = client.get("/api/problem")
    assert response.status_code == 409
    assert response.json()["request_id"] == response.headers["x-console-request-id"]
    assert response.json() == {"type": "about:blank", "title": "A demo.", "status": 409, "code": "demo",
                               "request_id": response.headers["x-console-request-id"]}


def test_host_must_be_the_public_host(static_dir: Path) -> None:
    for host in ("evil.example.com", "console.example.com:8443", "127.0.0.1"):
        evil = TestClient(make_app(static_dir), base_url=f"https://{host}")
        response = evil.get("/api/ping")
        assert response.status_code == 403 and problem_code(response) == "forbidden_host"
        assert evil.get("/").status_code == 403
    assert TestClient(make_app(static_dir), base_url=ORIGIN).get("/api/ping").status_code == 200


def test_health_answers_on_any_host(static_dir: Path) -> None:
    probe = TestClient(make_app(static_dir), base_url="https://10.1.2.3:8480")
    assert probe.get("/health/live").status_code == 200
    assert probe.get("/api/ping").status_code == 403


def test_origin_when_sent_must_match(client: TestClient) -> None:
    assert client.get("/api/ping", headers={"Origin": ORIGIN}).status_code == 200
    for origin in ("https://evil.example.com", "null", "http://console.example.com", ORIGIN + "/"):
        response = client.get("/api/ping", headers={"Origin": origin})
        assert response.status_code == 403 and problem_code(response) == "forbidden_origin"


def test_a_mutation_needs_origin_header_and_a_non_cross_site_fetch(client: TestClient) -> None:
    assert client.post("/api/echo", content=b"abc", headers=CSRF).json() == {"length": 3}
    assert client.post("/api/echo", content=b"abc", headers={**CSRF, "Sec-Fetch-Site": "same-origin"}).status_code == 200
    missing_origin = client.post("/api/echo", content=b"abc", headers={"X-ZAAF-Console": "1"})
    assert missing_origin.status_code == 403 and problem_code(missing_origin) == "forbidden_origin"
    cross = client.post("/api/echo", content=b"abc", headers={**CSRF, "Sec-Fetch-Site": "cross-site"})
    assert cross.status_code == 403 and problem_code(cross) == "forbidden_origin"
    no_header = client.post("/api/echo", content=b"abc", headers={"Origin": ORIGIN})
    assert no_header.status_code == 403 and problem_code(no_header) == "csrf_invalid"
    wrong_value = client.post("/api/echo", content=b"abc", headers={"Origin": ORIGIN, "X-ZAAF-Console": "true"})
    assert wrong_value.status_code == 403 and problem_code(wrong_value) == "csrf_invalid"
    for method in ("PUT", "PATCH", "DELETE"):
        refused = client.request(method, "/api/echo", headers={"Origin": ORIGIN})
        assert refused.status_code == 403 and problem_code(refused) == "csrf_invalid"


def test_options_is_refused_and_cors_is_never_enabled(client: TestClient) -> None:
    response = client.options("/api/ping", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET"})
    assert response.status_code == 405 and problem_code(response) == "method_not_allowed"
    assert not [h for h in response.headers if h.lower().startswith("access-control-")]
    assert not [h for h in client.get("/api/ping", headers={"Origin": ORIGIN}).headers if h.lower().startswith("access-control-")]


def test_an_oversized_declared_body_is_refused(client: TestClient) -> None:
    response = client.post("/api/echo", content=b"x" * (4 * 1024 * 1024 + 1), headers=CSRF)
    assert response.status_code == 413 and problem_code(response) == "request_invalid"


def test_an_unhandled_error_is_a_generic_500_with_the_headers(client: TestClient) -> None:
    quiet = TestClient(client.app, base_url=ORIGIN, raise_server_exceptions=False)
    response = quiet.get("/api/boom")
    assert response.status_code == 500 and problem_code(response) == "internal"
    assert "internal detail" not in response.text
    assert response.headers["content-security-policy"] == CSP


def test_the_request_log_has_only_the_allowed_fields(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    client.get("/api/ping", headers={"Cookie": "__Host-zaaf_session=SECRETVALUE", "Authorization": "Bearer TOKENVALUE"})
    record = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert record["event"] == "request" and record["route"] == "/api/ping" and record["status"] == 200
    assert "SECRETVALUE" not in json.dumps(record) and "TOKENVALUE" not in json.dumps(record)


def test_static_serving(client: TestClient, static_dir: Path) -> None:
    assert client.get("/").text == (static_dir / "index.html").read_text()
    assert client.get("/sets/prod/configuration/rollouts/abc").text == (static_dir / "index.html").read_text()
    assert client.get("/assets/app.js").text == "console.log('app')"
    assert client.get("/index.html").headers["cache-control"] == "no-store"
    for path in ("/api/nothing", "/auth/nothing", "/health/nothing", "/api"):
        response = client.get(path)
        assert response.status_code == 404 and problem_code(response) == "not_found"
    assert client.get("/%2e%2e/%2e%2e/etc/passwd").text == (static_dir / "index.html").read_text()
    assert client.get("/assets/%00x").status_code in (200, 404)
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_security.py)
```

Expected:

```text
ERROR tests/test_security.py
1 error in <time>
```

- [ ] **Step 3: Implement**

Create `python/managed-console/src/zaaf_console_managed/security.py`:

```python
"""Browser-facing protections as one ASGI middleware (spec D4, §17.2): the request id and the
request log, Host and Origin checks, the CSRF header rules, `OPTIONS` refused (CORS is never enabled),
the security headers and the Content Security Policy.

The per-session CSRF token needs the session, so it is checked where the session is loaded
(`app.require_session`). Everything that needs no session is decided here.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from zaaf_console_managed.logs import log
from zaaf_console_managed.problems import Problem, problem_response
from zaaf_console_managed.settings import Settings

CSRF_HEADER = "x-zaaf-console"
SAFE_METHODS = frozenset({"GET", "HEAD"})
MAX_BODY_BYTES = 4_194_304  # the control plane's own cap
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
NO_STORE_PREFIXES = ("/api/", "/auth/", "/health/")


def is_unprotected_host(path: str) -> bool:
    """Health probes address the pod, not the public name, so only they skip the Host check."""
    return path.startswith("/health/")


class ConsoleSecurity:
    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self._host = settings.public_host.lower()
        self._origin = settings.public_origin
        self._hsts = settings.secure

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state: dict[str, Any] = scope.setdefault("state", {})
        state["request_id"] = str(uuid.uuid4())
        started = time.monotonic()
        response: dict[str, Any] = {"status": 500, "started": False}
        path: str = scope["path"]

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                response["status"], response["started"] = message["status"], True
                headers = MutableHeaders(scope=message)
                headers["X-Console-Request-ID"] = state["request_id"]
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
                headers["Content-Security-Policy"] = CSP
                if self._hsts:
                    headers["Strict-Transport-Security"] = "max-age=31536000"
                if path.startswith(NO_STORE_PREFIXES):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        try:
            refusal = self._refusal(scope, path)
            if refusal is not None:
                await problem_response(state, refusal)(scope, receive, send_with_headers)
            else:
                await self.app(scope, receive, send_with_headers)
        except Exception as error:
            log("unhandled_exception", level="error", request_id=state["request_id"], reason=type(error).__qualname__)
            if not response["started"]:
                problem = Problem(500, "internal", "Internal server error.")
                await problem_response(state, problem)(scope, receive, send_with_headers)
        finally:
            route = scope.get("route")
            log(
                "request",
                request_id=state["request_id"],
                upstream_request_id=state.get("upstream_request_id"),
                method=scope["method"],
                route=getattr(route, "path", None),
                status=response["status"],
                duration_ms=round((time.monotonic() - started) * 1000, 1),
                subject=state.get("subject"),
                set_id=state.get("set_id"),
                code=state.get("problem_code"),
            )

    def _refusal(self, scope: Scope, path: str) -> Problem | None:
        headers = Headers(scope=scope)
        method: str = scope["method"]
        if not is_unprotected_host(path) and headers.get("host", "").lower() != self._host:
            return Problem(403, "forbidden_host", "This console does not answer on that host name.")
        if method == "OPTIONS":
            return Problem(405, "method_not_allowed", "Method not allowed.")
        origin = headers.get("origin")
        if origin is not None and origin != self._origin:
            return Problem(403, "forbidden_origin", "Requests from other origins are not allowed.")
        if method not in SAFE_METHODS:
            if origin is None:
                return Problem(403, "forbidden_origin", "Changes need the console's own Origin.")
            if headers.get("sec-fetch-site", "same-origin") == "cross-site":
                return Problem(403, "forbidden_origin", "Requests from other sites are not allowed.")
            if headers.get(CSRF_HEADER) != "1":
                return Problem(403, "csrf_invalid", "Changes need the X-ZAAF-Console: 1 header.")
        declared = headers.get("content-length")
        if declared is not None and declared.isascii() and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return Problem(413, "request_invalid", "The request body is larger than 4 MiB.")
        return None
```

Create `python/managed-console/src/zaaf_console_managed/static.py`:

```python
"""Serves the built SPA on the same origin. Unknown paths get `index.html` (the SPA routes `/` and
`/sets/*` itself); `/api/*`, `/auth/*` and `/health/*` never fall back to it."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from zaaf_console_managed.problems import Problem

NOT_SPA_PREFIXES = ("api", "auth", "health")
NO_STORE = {"Cache-Control": "no-store"}
IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}


def mount_static(app: FastAPI, static_dir: Path) -> None:
    root = static_dir.resolve()
    index = root / "index.html"

    @app.get("/{path:path}", include_in_schema=False)
    async def console(path: str) -> FileResponse:
        first = path.split("/", 1)[0]
        if first in NOT_SPA_PREFIXES:
            raise Problem(404, "not_found", "Not found.")
        try:
            candidate = (root / path).resolve()
            if path and candidate.is_relative_to(root) and candidate.is_file() and candidate != index:
                # Vite names files under assets/ by content hash, so they can be cached for good.
                return FileResponse(candidate, headers=IMMUTABLE if candidate.is_relative_to(root / "assets") else None)
        except (OSError, ValueError):  # a NUL byte or an over-long name is not a file, so the SPA answers
            pass
        return FileResponse(index, headers=NO_STORE)
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_security.py)
```

Expected:

```text
13 passed in <time>
```

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
107 passed in <time>
```

- [ ] **Step 5: Commit**

```bash
git add python/managed-console/src/zaaf_console_managed/security.py \
  python/managed-console/src/zaaf_console_managed/static.py \
  python/managed-console/tests/test_security.py && git commit -m "feat(console-managed): host, origin and CSRF checks, security headers and static serving"
```

---

### Task 5: Forwarder and the read-only allow-list

Spec D6 and §5.3. `ALLOW_LIST` is a table of routes; path parameters are validated by type before use (UUID, positive integer up to 2^63−1) and the query string is rebuilt from the permitted parameters only. The forwarder adds the user's Bearer token (refreshing first, single-flight), passes `If-Match`, `Content-Type` and `Accept` and nothing else, returns the control plane's status, body, `ETag`, `Retry-After` and `Content-Type`, caps bodies, applies timeouts and concurrency limits, and maps every failure to a console problem. The mutation, body and `If-Match` path is generic and tested with test-only routes, so U3m-b and U3m-c only append rows.

**Files:**
- Create: `python/managed-console/src/zaaf_console_managed/forward.py`, `python/managed-console/tests/fake_control_plane.py`, `python/managed-console/tests/test_forward.py`

**Interfaces:**
- Consumes: Task 2's `OidcClient`, `IdpUnavailable`, `IdpRejected`; Task 3's `Session`; Task 1's `Settings`, `Problem`.
- Produces:
  - `forward.py`: `QueryParam(name, kind, max_len=0)` (kinds `int`, `limit` 1..200, `uuid`, `node`, `text`), `Route(method, path, target, query=(), timeout=READ_TIMEOUT_SECONDS)`, `ALLOW_LIST: tuple[Route, ...]` (the ten GET rows of phase a: `/me`, `/sets`, `/sets/{set}`, `/sets/{set}/revisions`, `/sets/{set}/revisions/{generation}`, `/sets/{set}/rollouts`, `/sets/{set}/rollouts/{rollout}`, `/sets/{set}/policy`, `/sets/{set}/nodes`, `/audit`), `match(routes, method, path)`, `rebuild_query(route, request)`.
  - `ControlPlane(settings, oidc, *, routes=ALLOW_LIST, transport=None, clock=time.time)` with `async handle(request, session, path, on_session_end) -> Response`, `async reachable() -> bool`, `async close()`; constants `API_PREFIX`, `READ_TIMEOUT_SECONDS = 10.0`, `WRITE_TIMEOUT_SECONDS = 20.0`, `MAX_REQUEST_BYTES`, `MAX_RESPONSE_BYTES = 8_388_608`, `PER_SESSION_LIMIT = 6`, `GLOBAL_LIMIT = 64`, `REFRESH_BEFORE_EXPIRY_SECONDS = 60.0`.
  - Test support: `tests/fake_control_plane.py` `FakeControlPlane` (an httpx transport scripted per test: `.on(method, path, status, body, headers)`, `.on_call(method, path, handler)`, `.calls`).

- [ ] **Step 1: Write the failing tests**

Create `python/managed-console/tests/fake_control_plane.py`:

```python
"""A scripted ASGI stand-in for gateway_control. It records every call it receives, so a test can
prove what reached the control plane (and what did not)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

Reply = tuple[int, Any, dict[str, str]]


@dataclass
class Call:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def params(self) -> dict[str, str]:
        return dict(parse_qsl(self.query))


@dataclass
class FakeControlPlane:
    calls: list[Call] = field(default_factory=list)
    scripted: dict[tuple[str, str], Callable[[Call], Reply] | Reply] = field(default_factory=dict)
    # The token the control plane accepts; None accepts any. A different token gets 401 invalid_token.
    accepted_token: str | None = None
    delay: float = 0.0

    def on(self, method: str, path: str, status: int = 200, body: Any = None, headers: dict[str, str] | None = None) -> None:
        self.scripted[(method, path)] = (status, {} if body is None else body, headers or {})

    def on_call(self, method: str, path: str, handler: Callable[[Call], Reply]) -> None:
        self.scripted[(method, path)] = handler

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        assert scope["type"] == "http"
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        call = Call(scope["method"], scope["path"], scope["query_string"].decode(), headers, body)
        self.calls.append(call)
        if self.delay:
            import asyncio

            await asyncio.sleep(self.delay)
        scripted = self.scripted.get((call.method, call.path))
        if self.accepted_token is not None and headers.get("authorization") != f"Bearer {self.accepted_token}":
            status, payload, extra = 401, {"code": "invalid_token", "status": 401, "title": "The access token is not valid."}, {}
        elif scripted is None:
            status, payload, extra = 404, {"code": "not_found", "status": 404, "title": "Not found."}, {}
        else:
            status, payload, extra = scripted(call) if callable(scripted) else scripted
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        out = {"content-type": "application/problem+json" if status >= 400 else "application/json", "x-request-id": "cp-req-1", **extra}
        await send({"type": "http.response.start", "status": status, "headers": [(k.encode(), v.encode()) for k, v in out.items()]})
        await send({"type": "http.response.body", "body": raw})
```

Create `python/managed-console/tests/test_forward.py`:

```python
from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from conftest import FakeClock
from fake_control_plane import Call, FakeControlPlane
from fake_idp import CLIENT_ID, FakeIdp
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from zaaf_console_managed import forward
from zaaf_console_managed.forward import ALLOW_LIST, ControlPlane, QueryParam, Route
from zaaf_console_managed.oidc import OidcClient, pkce_challenge
from zaaf_console_managed.problems import install_problem_handlers
from zaaf_console_managed.security import ConsoleSecurity
from zaaf_console_managed.sessions import Session, SessionStore
from zaaf_console_managed.settings import OidcSettings, SessionSettings, parse_settings

ORIGIN = "https://console.example.com"
SET = "0b0f4a4e-2d63-4c52-9d7e-6a1f0c0e9a11"
ROLLOUT = "7c2a64f0-0e1c-4c59-8f55-4f6d1c1f2b33"
POST_ROUTE = Route("POST", "/sets/{set}/echo", "/deployment-sets/{set}/echo", timeout=20.0)
PUT_ROUTE = Route("PUT", "/sets/{set}/draft", "/deployment-sets/{set}/draft")
HEADERS = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json"}


@dataclass
class Stack:
    client: TestClient
    app: FastAPI
    cp: FakeControlPlane
    idp: FakeIdp
    clock: FakeClock
    sessions: SessionStore
    session: Session
    ended: list[str]
    plane: ControlPlane


def make_stack(idp: FakeIdp, clock: FakeClock, *, routes: tuple[Route, ...] = ALLOW_LIST, transport: Any = None) -> Iterator[Stack]:
    settings = parse_settings({
        "public_origin": ORIGIN, "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(idp.ca_file)},
    })
    oidc = OidcClient(settings.oidc, redirect_uri=settings.redirect_uri, post_logout_redirect_uri=ORIGIN + "/", clock=clock)

    async def sign_in() -> tuple[Any, Any]:
        url = await oidc.authorization_url(state="s", nonce="n", challenge=pkce_challenge("v" * 64))
        return await oidc.exchange_code(idp.authorize(url)["code"], "v" * 64, "n")

    tokens, identity = asyncio.run(sign_in())
    clock.now = tokens.access_expires_at - 3600  # the IdP stamps real time; the fake clock follows it
    tokens.access_expires_at = clock() + 3600
    sessions = SessionStore(SessionSettings(), clock)
    session = sessions.create(identity, tokens)
    cp = FakeControlPlane()
    plane = ControlPlane(settings, oidc, routes=routes, transport=transport or httpx2.ASGITransport(app=cp), clock=clock)
    ended: list[str] = []

    def on_end(s: Session) -> None:
        ended.append(s.id)
        sessions.delete(s.id)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    install_problem_handlers(app)
    app.add_middleware(ConsoleSecurity, settings=settings)

    @app.api_route("/api/managed/{path:path}", methods=["GET", "POST", "PUT"])
    async def managed(request: Request, path: str):  # noqa: ANN202
        return await plane.handle(request, session, path, on_end)

    with TestClient(app, base_url=ORIGIN) as client:
        yield Stack(client, app, cp, idp, clock, sessions, session, ended, plane)


@pytest.fixture
def stack(idp: FakeIdp, clock: FakeClock) -> Iterator[Stack]:
    yield from make_stack(idp, clock, routes=(*ALLOW_LIST, POST_ROUTE, PUT_ROUTE))


def code_of(response: httpx2.Response) -> str:
    return response.json()["code"]


# --- the allow-list ----------------------------------------------------------------------------------

GOOD = [
    ("/me", "/api/v1/me", ""),
    ("/sets", "/api/v1/deployment-sets", ""),
    (f"/sets/{SET}", f"/api/v1/deployment-sets/{SET}", ""),
    (f"/sets/{SET}/revisions?before=7&limit=50", f"/api/v1/deployment-sets/{SET}/revisions", "before=7&limit=50"),
    (f"/sets/{SET}/revisions/12", f"/api/v1/deployment-sets/{SET}/revisions/12", ""),
    (f"/sets/{SET}/rollouts?limit=5", f"/api/v1/deployment-sets/{SET}/rollouts", "limit=5"),
    (f"/sets/{SET}/rollouts/{ROLLOUT}", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}", ""),
    (f"/sets/{SET}/policy", f"/api/v1/deployment-sets/{SET}/policy", ""),
    (f"/sets/{SET}/nodes?after=node-1&limit=100", f"/api/v1/deployment-sets/{SET}/nodes", "after=node-1&limit=100"),
    (f"/audit?set_id={SET}&action=revision.publish&actor=alice&result=ok&before=9&limit=50", "/api/v1/audit",
     f"set_id={SET}&action=revision.publish&actor=alice&result=ok&before=9&limit=50"),
]


@pytest.mark.parametrize("browser, target, query", GOOD)
def test_every_get_route_forwards_with_the_users_token(stack: Stack, browser: str, target: str, query: str) -> None:
    stack.cp.on("GET", target, 200, {"ok": True}, {"ETag": '"3"', "Set-Cookie": "evil=1", "Location": "/x", "WWW-Authenticate": "Bearer", "X-Evil": "1"})
    response = stack.client.get("/api/managed" + browser, headers={"Cookie": "__Host-zaaf_session=abc", "Authorization": "Bearer browser-token", "X-Other": "1"})
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert response.headers["etag"] == '"3"' and response.headers["content-type"] == "application/json"
    for dropped in ("set-cookie", "location", "www-authenticate", "x-evil"):
        assert dropped not in response.headers
    (call,) = stack.cp.calls
    assert (call.path, call.query) == (target, query)
    assert call.headers["authorization"] == f"Bearer {stack.session.access_token}"
    assert call.headers["accept"] == "application/json"
    assert not {"cookie", "x-other", "origin"} & call.headers.keys()
    assert call.headers["host"] != "console.example.com"


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/nothing"), ("GET", ""), ("GET", "/sets/"), ("GET", f"/sets/{SET}/draft"), ("GET", f"/sets/{SET}/extra"),
        ("GET", f"/sets/{SET}/revisions/1/extra"), ("GET", f"/sets/%2e%2e/{SET}"), ("GET", f"/sets/{SET}%2f..%2fme"),
        ("GET", "/sets/not-a-uuid"), ("GET", f"/sets/{SET.upper()}"), ("GET", f"/sets/{SET.replace('-', '')}"),
        ("GET", f"/sets/{SET}/revisions/0"), ("GET", f"/sets/{SET}/revisions/01"), ("GET", f"/sets/{SET}/revisions/+1"),
        ("GET", f"/sets/{SET}/revisions/1_0"), ("GET", f"/sets/{SET}/revisions/9223372036854775808"), ("GET", f"/sets/{SET}/revisions/x"),
        ("GET", f"/sets/{SET}/rollouts/not-a-uuid"), ("GET", "/node-identities"), ("GET", "/me/"),
        ("POST", "/sets"), ("PUT", f"/sets/{SET}/policy"), ("POST", f"/sets/{SET}/publish"),
    ],
)
def test_everything_else_is_404_and_never_reaches_the_control_plane(stack: Stack, method: str, path: str) -> None:
    response = stack.client.request(method, "/api/managed" + path, headers=HEADERS, content=b"{}")
    assert response.status_code == 404 and code_of(response) == "not_found"
    assert stack.cp.calls == []


REVISIONS = f"/sets/{SET}/revisions"
BAD_QUERIES = [
    (REVISIONS, "evil=1"), (REVISIONS, "limit=0"), (REVISIONS, "limit=201"), (REVISIONS, "limit=abc"), (REVISIONS, "limit=1&limit=2"),
    (REVISIONS, "before=0"), (REVISIONS, "before=-1"), (REVISIONS, "before=1.5"), (REVISIONS, "limit=%20"),
    (REVISIONS, "before=9223372036854775808"), (f"/sets/{SET}/nodes", "after=Node"), (f"/sets/{SET}/nodes", "after=-x"),
    ("/audit", "set_id=nope"), ("/audit", "action="), ("/audit", "action=" + "a" * 65), ("/audit", "actor=" + "a" * 256),
    ("/audit", "result=" + "a" * 17), ("/audit", "action=a%0ab"), ("/audit", "actor=%00"),
]


@pytest.mark.parametrize("path, query", BAD_QUERIES)
def test_bad_query_parameters_are_400_locally(stack: Stack, path: str, query: str) -> None:
    response = stack.client.get(f"/api/managed{path}?{query}")
    assert response.status_code == 400 and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


def test_an_unknown_query_parameter_is_never_forwarded(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/deployment-sets", 200, {"items": []})
    assert stack.client.get("/api/managed/sets?x=1").status_code == 400
    assert stack.cp.calls == []


# --- bodies and If-Match (the mutating routes that U3m-b and U3m-c add use this path) -------------


def test_a_mutation_forwards_the_body_if_match_and_nothing_else(stack: Stack) -> None:
    stack.cp.on_call("POST", f"/api/v1/deployment-sets/{SET}/echo", lambda call: (201, {"echo": call.json()}, {"ETag": '"4"', "Location": "/x"}))
    response = stack.client.post(f"/api/managed/sets/{SET}/echo", content=json.dumps({"a": 1}), headers={**HEADERS, "If-Match": '"3"', "X-Evil": "1"})
    assert response.status_code == 201 and response.json() == {"echo": {"a": 1}} and "location" not in response.headers
    (call,) = stack.cp.calls
    assert call.headers["if-match"] == '"3"' and call.headers["content-type"] == "application/json" and "x-evil" not in call.headers


def test_content_type_and_if_match_are_checked_locally(stack: Stack) -> None:
    url = f"/api/managed/sets/{SET}/echo"
    wrong_type = stack.client.post(url, content=b"x", headers={**HEADERS, "Content-Type": "text/plain"})
    assert wrong_type.status_code == 415 and code_of(wrong_type) == "request_invalid"
    for if_match in ("x" * 65, "\x7f"):
        assert stack.client.post(url, content=b"{}", headers={**HEADERS, "If-Match": if_match}).status_code in (400, 422)
    assert stack.cp.calls == []


def test_the_request_body_is_capped_while_streaming(stack: Stack) -> None:
    def chunks() -> Iterator[bytes]:
        for _ in range(5):
            yield b"x" * (1024 * 1024)

    response = stack.client.post(f"/api/managed/sets/{SET}/echo", content=chunks(), headers=HEADERS)
    assert response.status_code == 413 and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


# --- the control plane's answers ---------------------------------------------------------------------


def test_the_control_planes_problem_is_passed_through_and_ids_are_logged(stack: Stack, capsys: pytest.CaptureFixture[str]) -> None:
    body = {"type": "about:blank", "title": "Set busy.", "status": 503, "code": "set_busy", "request_id": "cp-req-1"}
    stack.cp.on("GET", f"/api/v1/deployment-sets/{SET}", 503, body, {"Retry-After": "2"})
    response = stack.client.get(f"/api/managed/sets/{SET}")
    assert response.status_code == 503 and response.json() == body
    assert response.headers["retry-after"] == "2" and response.headers["content-type"].startswith("application/problem+json")
    log = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert log["upstream_request_id"] == "cp-req-1" and log["request_id"] == response.headers["x-console-request-id"] and log["set_id"] == SET


def test_a_403_never_ends_the_session(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/audit", 403, {"code": "forbidden", "status": 403, "title": "Forbidden."})
    response = stack.client.get("/api/managed/audit")
    assert response.status_code == 403 and code_of(response) == "forbidden"
    assert stack.ended == [] and stack.sessions.get(stack.session.id) is stack.session


@pytest.mark.parametrize(
    "answer",
    [
        httpx2.Response(200, content=b"<html>", headers={"content-type": "text/html"}),
        httpx2.Response(200, content=b"{nope", headers={"content-type": "application/json"}),
        httpx2.Response(302, content=b"{}", headers={"content-type": "application/json", "location": "https://evil.example.com/"}),
        httpx2.Response(200, content=b"x" * (forward.MAX_RESPONSE_BYTES + 1), headers={"content-type": "application/json"}),
    ],
    ids=["html", "invalid-json", "redirect", "too-large"],
)
def test_unusable_answers_are_502(idp: FakeIdp, clock: FakeClock, answer: httpx2.Response) -> None:
    (stack,) = list(_one(make_stack(idp, clock, transport=httpx2.MockTransport(lambda request: answer))))
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 502 and code_of(response) == "control_plane_bad_response"
    assert "evil.example.com" not in response.text and "location" not in response.headers


def test_unreachable_and_timeout_are_distinguished(idp: FakeIdp, clock: FakeClock) -> None:
    for error, status, code in ((httpx2.ConnectError("refused"), 502, "control_plane_unreachable"), (httpx2.ReadTimeout("slow"), 504, "control_plane_timeout")):
        def refuse(request: httpx2.Request, error: Exception = error) -> httpx2.Response:
            raise error

        (stack,) = list(_one(make_stack(idp, clock, transport=httpx2.MockTransport(refuse))))
        response = stack.client.get("/api/managed/me")
        assert response.status_code == status and code_of(response) == code
        assert "refused" not in response.text and "slow" not in response.text


def _one(generator: Iterator[Stack]) -> Iterator[Stack]:
    stack = next(generator)
    yield stack
    generator.close()


def test_a_204_has_no_body(stack: Stack) -> None:
    stack.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/draft", 204, b"", {"ETag": '"9"'})
    response = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers={**HEADERS, "If-Match": '"8"'})
    assert response.status_code == 204 and response.content == b"" and response.headers["etag"] == '"9"'


# --- tokens: refresh, 401 handling, the IdP down -----------------------------------------------------


def refresh_grants(idp: FakeIdp) -> int:
    return sum(1 for call in idp.token_calls if call["grant_type"] == "refresh_token")


def test_a_token_near_expiry_is_refreshed_once_for_concurrent_requests(stack: Stack) -> None:
    old = stack.session.access_token
    stack.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    stack.clock.advance(3600 - 30)  # 30 s left: inside the 60 s window

    async def burst() -> list[int]:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=stack.app), base_url=ORIGIN) as client:
            replies = await asyncio.gather(*(client.get("/api/managed/me") for _ in range(5)))
            return [r.status_code for r in replies]

    assert asyncio.run(burst()) == [200] * 5
    assert refresh_grants(stack.idp) == 1
    assert stack.session.access_token != old
    assert {call.headers["authorization"] for call in stack.cp.calls} == {f"Bearer {stack.session.access_token}"}


def test_a_refresh_the_idp_rejects_ends_the_session(stack: Stack) -> None:
    stack.idp.fail_refresh = True
    stack.clock.advance(3600 - 30)
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "session_expired"
    assert stack.ended == [stack.session.id] and stack.cp.calls == []


def test_idp_down_keeps_a_still_valid_token_working_then_ends_the_session(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    stack.idp.available = False
    stack.clock.advance(3600 - 30)
    assert stack.client.get("/api/managed/me").status_code == 200  # 30 s of access left
    stack.clock.advance(31)
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "session_expired" and stack.ended == [stack.session.id]


def test_a_control_plane_401_on_a_get_refreshes_and_retries_once(stack: Stack) -> None:
    first = stack.session.access_token

    def flaky(call: Call) -> tuple[int, Any, dict[str, str]]:
        if len(stack.cp.calls) == 1:
            return 401, {"code": "invalid_token", "status": 401, "title": "The access token is not valid."}, {}
        return 200, {"ok": True}, {}

    stack.cp.on_call("GET", "/api/v1/me", flaky)
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert [c.headers["authorization"] for c in stack.cp.calls] == [f"Bearer {first}", f"Bearer {stack.session.access_token}"]
    assert stack.session.access_token != first and refresh_grants(stack.idp) == 1 and stack.ended == []


def test_a_persistent_401_ends_the_session(stack: Stack) -> None:
    stack.cp.accepted_token = "nobody"
    response = stack.client.get("/api/managed/me")
    assert response.status_code == 401 and code_of(response) == "session_expired"
    assert len(stack.cp.calls) == 2 and stack.ended == [stack.session.id]


def test_a_mutation_is_never_retried_after_a_401(stack: Stack) -> None:
    stack.cp.accepted_token = "nobody"
    response = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers={**HEADERS, "If-Match": '"1"'})
    assert response.status_code == 401 and code_of(response) == "session_expired"
    assert len(stack.cp.calls) == 1 and stack.ended == [stack.session.id]


# --- concurrency -------------------------------------------------------------------------------------


def test_at_most_six_calls_per_session_are_in_flight(stack: Stack) -> None:
    stack.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    stack.cp.delay = 0.3

    async def burst() -> list[httpx2.Response]:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=stack.app), base_url=ORIGIN) as client:
            return list(await asyncio.gather(*(client.get("/api/managed/me") for _ in range(8))))

    replies = asyncio.run(burst())
    assert sorted(r.status_code for r in replies) == [200] * 6 + [429] * 2
    busy = next(r for r in replies if r.status_code == 429)
    assert code_of(busy) == "console_busy" and busy.headers["retry-after"] == "1"
    assert stack.session.in_flight == 0 and stack.plane._in_flight == 0  # noqa: SLF001


def test_the_global_limit_applies_across_sessions(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forward, "GLOBAL_LIMIT", 3)
    stack.cp.on("GET", "/api/v1/me", 200, {"ok": True})
    stack.cp.delay = 0.3

    async def burst() -> list[int]:
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=stack.app), base_url=ORIGIN) as client:
            return [r.status_code for r in await asyncio.gather(*(client.get("/api/managed/me") for _ in range(5)))]

    assert sorted(asyncio.run(burst())) == [200] * 3 + [429] * 2


def test_route_table_is_well_formed() -> None:
    assert all(route.method == "GET" for route in ALLOW_LIST)
    assert len({(r.method, r.path) for r in ALLOW_LIST}) == len(ALLOW_LIST)
    assert all(isinstance(q, QueryParam) for route in ALLOW_LIST for q in route.query)
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_forward.py)
```

Expected:

```text
ERROR tests/test_forward.py
1 error in <time>
```

- [ ] **Step 3: Implement**

Create `python/managed-console/src/zaaf_console_managed/forward.py`:

```python
"""The allow-list forwarder (spec D6, §5.3).

The browser may reach only the routes in `ALLOW_LIST`. Path parameters and query parameters are
validated by type before use and the control-plane URL is rebuilt from the route's own template, so
a request cannot reach another control-plane path. The call carries the signed-in user's own access
token; the browser's `Cookie`, `Authorization` and `Host` are never forwarded, and only `ETag`,
`Retry-After` and `Content-Type` come back. Redirects are not followed.

Later parts of U3-managed (U3m-b, U3m-c) add routes to `ALLOW_LIST`; nothing else here changes.
"""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import quote, urlencode
from uuid import UUID

import httpx2
from starlette.requests import Request
from starlette.responses import Response

from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, OidcClient
from zaaf_console_managed.problems import Problem
from zaaf_console_managed.sessions import Session
from zaaf_console_managed.settings import Settings

API_PREFIX = "/api/v1"
READ_TIMEOUT_SECONDS = 10.0
WRITE_TIMEOUT_SECONDS = 20.0
MAX_REQUEST_BYTES = 4_194_304
MAX_RESPONSE_BYTES = 8_388_608
PER_SESSION_LIMIT = 6
GLOBAL_LIMIT = 64
REFRESH_BEFORE_EXPIRY_SECONDS = 60.0
BIGINT_MAX = 2**63 - 1
RETRY_AFTER_SECONDS = "1"
NODE_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
DECIMAL_RE = re.compile(r"[1-9][0-9]{0,18}")
JSON_TYPES = ("application/json", "application/problem+json")
SESSION_ENDING_CODES = frozenset({"authentication_required", "invalid_token"})
BODY_METHODS = frozenset({"POST", "PUT"})


@dataclass(frozen=True)
class QueryParam:
    name: str
    kind: str  # "int" (1 to 2^63-1), "limit" (1 to 200), "uuid", "node" (a node id), "text" (clean, at most `max_len`)
    max_len: int = 0


@dataclass(frozen=True)
class Route:
    method: str
    path: str  # under /api/managed; `{set}` and `{rollout}` are UUIDs, `{generation}` a positive integer
    target: str  # under /api/v1, with the same placeholders
    query: tuple[QueryParam, ...] = ()
    timeout: float = READ_TIMEOUT_SECONDS


PAGING = (QueryParam("before", "int"), QueryParam("limit", "limit"))
SET = "/sets/{set}"
CP_SET = "/deployment-sets/{set}"

# Phase a (read-only). U3m-b and U3m-c append their entries here.
ALLOW_LIST: tuple[Route, ...] = (
    Route("GET", "/me", "/me"),
    Route("GET", "/sets", "/deployment-sets"),
    Route("GET", SET, CP_SET),
    Route("GET", SET + "/revisions", CP_SET + "/revisions", PAGING),
    Route("GET", SET + "/revisions/{generation}", CP_SET + "/revisions/{generation}"),
    Route("GET", SET + "/rollouts", CP_SET + "/rollouts", PAGING),
    Route("GET", SET + "/rollouts/{rollout}", CP_SET + "/rollouts/{rollout}"),
    Route("GET", SET + "/policy", CP_SET + "/policy"),
    Route("GET", SET + "/nodes", CP_SET + "/nodes", (QueryParam("after", "node"), QueryParam("limit", "limit"))),
    Route(
        "GET", "/audit", "/audit",
        (QueryParam("set_id", "uuid"), QueryParam("action", "text", 64), QueryParam("actor", "text", 255),
         QueryParam("result", "text", 16), QueryParam("before", "int"), QueryParam("limit", "limit")),
    ),
)


def _canonical_uuid(value: str) -> str | None:
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == value else None


def _path_value(kind: str, value: str) -> str | None:
    if kind == "generation":
        return value if DECIMAL_RE.fullmatch(value) and int(value) <= BIGINT_MAX else None
    return _canonical_uuid(value)  # "set" and "rollout"


def _query_value(param: QueryParam, value: str) -> str | None:
    if param.kind == "int":
        return value if DECIMAL_RE.fullmatch(value) and int(value) <= BIGINT_MAX else None
    if param.kind == "limit":
        return value if DECIMAL_RE.fullmatch(value) and int(value) <= 200 else None
    if param.kind == "uuid":
        return _canonical_uuid(value)
    if param.kind == "node":
        return value if NODE_ID_RE.fullmatch(value) else None
    clean = 0 < len(value) <= param.max_len and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
    return value if clean else None


def match(routes: Sequence[Route], method: str, path: str) -> tuple[Route, dict[str, str]] | None:
    """The route and its validated path parameters, or None (404): unknown path (a trailing slash
    included), wrong method or a malformed id (which names no resource). `path` starts with "/"."""
    segments = path[1:].split("/") if path.startswith("/") else []
    for route in routes:
        pattern = route.path[1:].split("/")
        if route.method != method or len(pattern) != len(segments):
            continue
        params: dict[str, str] = {}
        for expected, actual in zip(pattern, segments, strict=True):
            if expected.startswith("{"):
                value = _path_value(expected[1:-1], actual)
                if value is None:
                    break
                params[expected[1:-1]] = value
            elif expected != actual:
                break
        else:
            return route, params
    return None


def rebuild_query(route: Route, request: Request) -> str:
    """The permitted query parameters only; an unknown, repeated or malformed one is 400."""
    allowed = {param.name: param for param in route.query}
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, value in request.query_params.multi_items():
        param = allowed.get(name)
        checked = _query_value(param, value) if param is not None else None
        if param is None or checked is None or name in seen:
            raise Problem(400, "request_invalid", "The request is not valid.")
        seen.add(name)
        pairs.append((name, checked))
    return urlencode(pairs)


class ControlPlane:
    def __init__(
        self,
        settings: Settings,
        oidc: OidcClient,
        *,
        routes: Sequence[Route] = ALLOW_LIST,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._base = settings.control_plane_url
        self._oidc = oidc
        self._routes = routes
        self._clock = clock
        verify: ssl.SSLContext | bool = (
            ssl.create_default_context(cafile=str(settings.control_plane_ca)) if settings.control_plane_ca else True
        )
        self._http = httpx2.AsyncClient(
            verify=verify, follow_redirects=False, trust_env=False, transport=transport,
            timeout=httpx2.Timeout(WRITE_TIMEOUT_SECONDS), limits=httpx2.Limits(max_connections=GLOBAL_LIMIT),
        )
        self._in_flight = 0

    async def close(self) -> None:
        await self._http.aclose()

    # --- the one entry point -----------------------------------------------------------------------

    async def handle(self, request: Request, session: Session, path: str, on_session_end: Callable[[Session], None]) -> Response:
        found = match(self._routes, request.method, "/" + path)
        if found is None:
            raise Problem(404, "not_found", "Not found.")
        route, params = found
        target = API_PREFIX + route.target.format(**{k: quote(v, safe="") for k, v in params.items()})
        query = rebuild_query(route, request)
        if "set" in params:
            request.state.set_id = params["set"]
        headers = {"Accept": "application/json"}
        if_match = request.headers.getlist("if-match")
        if if_match:
            value = ", ".join(if_match)
            if len(value) > 64 or not all(0x20 <= ord(c) <= 0x7E for c in value):
                raise Problem(400, "request_invalid", "The request is not valid.")
            headers["If-Match"] = value
        body = await self._read_body(request) if route.method in BODY_METHODS else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self._in_flight >= GLOBAL_LIMIT or session.in_flight >= PER_SESSION_LIMIT:
            raise Problem(429, "console_busy", "The console is busy. Try again in a moment.", headers={"Retry-After": RETRY_AFTER_SECONDS})
        self._in_flight += 1
        session.in_flight += 1
        try:
            return await self._call(request, session, route, target, query, headers, body, on_session_end)
        finally:
            self._in_flight -= 1
            session.in_flight -= 1

    @staticmethod
    async def _read_body(request: Request) -> bytes:
        media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise Problem(415, "request_invalid", "The request body must be application/json.")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_REQUEST_BYTES:
                raise Problem(413, "request_invalid", "The request body is larger than 4 MiB.")
        return bytes(body)

    # --- tokens --------------------------------------------------------------------------------------

    async def _token(self, session: Session, on_session_end: Callable[[Session], None], *, force: bool = False) -> str:
        """The session's access token, refreshed first when it ends within 60 s (one refresh at a time)."""
        due = lambda: self._clock() >= session.access_expires_at - REFRESH_BEFORE_EXPIRY_SECONDS  # noqa: E731
        if not force and not due():
            return session.access_token
        async with session.refresh_lock:
            if not force and not due():  # another request refreshed while this one waited
                return session.access_token
            expired = self._clock() >= session.access_expires_at
            try:
                if session.refresh_token is None:
                    raise IdpRejected()
                session.apply(await self._oidc.refresh(session.refresh_token))
            except IdpRejected:
                on_session_end(session)
                raise Problem(401, "session_expired", "Your session ended. Sign in again.") from None
            except IdpUnavailable:
                if expired or force:
                    on_session_end(session)
                    raise Problem(401, "session_expired", "Your session ended. Sign in again.") from None
        return session.access_token

    # --- the call ------------------------------------------------------------------------------------

    async def _call(
        self, request: Request, session: Session, route: Route, target: str, query: str,
        headers: dict[str, str], body: bytes | None, on_session_end: Callable[[Session], None],
    ) -> Response:
        url = self._base + target + (f"?{query}" if query else "")
        token = await self._token(session, on_session_end)
        status, response_headers, content = await self._send(route, url, headers, body, token)
        if status == 401 and self._session_ending(content):
            if route.method == "GET":
                token = await self._token(session, on_session_end, force=True)
                status, response_headers, content = await self._send(route, url, headers, body, token)
                ended = status == 401 and self._session_ending(content)
            else:
                await self._token(session, on_session_end, force=True)  # a mutation is never retried
                ended = True
            if ended:
                on_session_end(session)
                raise Problem(401, "session_expired", "Your session ended. Sign in again.")
        request_id = response_headers.get("x-request-id", "")
        if 0 < len(request_id) <= 64 and request_id.isprintable():
            request.state.upstream_request_id = request_id
        out = {name: response_headers[name] for name in ("etag", "retry-after") if name in response_headers}
        if status == 204:
            return Response(status_code=204, headers=out)
        out["content-type"] = response_headers["content-type"]
        return Response(content, status_code=status, headers=out)

    @staticmethod
    def _session_ending(content: bytes) -> bool:
        try:
            return json.loads(content).get("code") in SESSION_ENDING_CODES
        except (ValueError, AttributeError):
            return False

    async def _send(
        self, route: Route, url: str, headers: dict[str, str], body: bytes | None, token: str
    ) -> tuple[int, dict[str, str], bytes]:
        try:
            async with self._http.stream(
                route.method, url, headers={**headers, "Authorization": f"Bearer {token}"}, content=body,
                timeout=httpx2.Timeout(route.timeout),
            ) as response:
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content += chunk
                    if len(content) > MAX_RESPONSE_BYTES:
                        raise Problem(502, "control_plane_bad_response", "The control plane sent an answer the console cannot use.")
                status = response.status_code
                response_headers = {name.lower(): value for name, value in response.headers.items()}
        except Problem:
            raise
        except (httpx2.TimeoutException, asyncio.TimeoutError):
            raise Problem(504, "control_plane_timeout", "The control plane did not answer in time.") from None
        except Exception:  # noqa: BLE001 - connection refused, TLS failure, reset: all "not reachable"
            raise Problem(502, "control_plane_unreachable", "The control plane is not reachable.") from None
        if status == 204 and not content:
            return status, response_headers, b""
        media_type = response_headers.get("content-type", "").split(";", 1)[0].strip().lower()
        try:
            valid = 200 <= status < 300 or 400 <= status < 600
            if not valid or media_type not in JSON_TYPES:
                raise ValueError
            json.loads(content)
        except ValueError:
            raise Problem(502, "control_plane_bad_response", "The control plane sent an answer the console cannot use.") from None
        response_headers["content-type"] = media_type
        return status, response_headers, bytes(content)
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_forward.py)
```

Expected:

```text
73 passed in <time>
```

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
180 passed in <time>
```

- [ ] **Step 5: Commit**

```bash
git add python/managed-console/src/zaaf_console_managed/forward.py \
  python/managed-console/tests/fake_control_plane.py \
  python/managed-console/tests/test_forward.py && git commit -m "feat(console-managed): forward the read-only allow-list to the control plane"
```

---

### Task 6: Application: sign-in, session, logout, health and the CLI

Spec §5.1, §5.2, §6, D19. `create_app` wires the pieces: `GET /auth/login`, `GET /auth/callback` (every failure is a 302 to `/signin?error=<fixed code>`), `GET /api/auth/session` (with `mode` and `login_url` on the 401), `POST /api/auth/logout` (CSRF token compared in constant time), health, `/api/managed/*` through the forwarder and the static SPA. `zaaf-console-managed serve --config FILE` returns 0, 2 or 3. The test that checks every response for token, cookie and code leaks (the no-secrets canary of §18) is in `test_app.py`.

**Files:**
- Create: `python/managed-console/src/zaaf_console_managed/__main__.py`, `python/managed-console/src/zaaf_console_managed/app.py`, `python/managed-console/src/zaaf_console_managed/cli.py`, `python/managed-console/tests/test_app.py`, `python/managed-console/tests/test_cli.py`
- Modify: `python/managed-console/src/zaaf_console_managed/forward.py`, `python/managed-console/tests/test_forward.py`

**Interfaces:**
- Consumes: Tasks 1 to 5.
- Produces:
  - `app.py`: `create_app(settings, *, clock=time.time, routes=ALLOW_LIST, plane_transport=None) -> FastAPI`; `Services` holds `settings, oidc, sessions, logins, plane` and the cookie names (`__Host-zaaf_session` and `__Host-zaaf_login` when `settings.secure`, else `zaaf_session` and `zaaf_login`); `LOGIN_URL = "/auth/login"`, `SIGNIN_ERRORS`.
  - Endpoints: `GET /auth/login?return=`, `GET /auth/callback`, `GET /api/auth/session` → `{subject, display, csrf_token, expires_at, idle_expires_at, step_up_until}` or 401 `unauthenticated` with `mode: "managed"`, `login_url`; `POST /api/auth/logout` → `{logout_url}`; `GET /health/live`; `GET /health/ready` (503 with `reasons[]` `idp_unavailable`, `control_plane_unreachable`); `/api/managed/{path}` (any method; the forwarder answers 404 `not_found` for anything not on the list).
  - `cli.py`: `main(argv=None) -> int` (`serve --config FILE`), `run_serve(settings) -> int`; `python -m zaaf_console_managed`; console script `zaaf-console-managed`.

- [ ] **Step 1: Write the failing tests**

Create `python/managed-console/tests/test_app.py`:

```python
from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from conftest import FakeClock
from fake_control_plane import FakeControlPlane
from fake_idp import CLIENT_ID, FakeIdp
from fastapi.testclient import TestClient

from zaaf_console_managed.app import create_app
from zaaf_console_managed.forward import ALLOW_LIST, Route
from zaaf_console_managed.settings import Settings, parse_settings

ORIGIN = "https://console.example.com"
SESSION_COOKIE = "__Host-zaaf_session"
LOGIN_COOKIE = "__Host-zaaf_login"
SET = "0b0f4a4e-2d63-4c52-9d7e-6a1f0c0e9a11"
POST_ROUTE = Route("POST", "/sets/{set}/echo", "/deployment-sets/{set}/echo", timeout=20.0)


def settings_for(idp: FakeIdp, static_dir: Path, *, origin: str = ORIGIN, **overrides: Any) -> Settings:
    document: dict[str, Any] = {
        "public_origin": origin,
        "control_plane": {"url": "https://control.internal:8470"},
        "oidc": {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(idp.ca_file), "scopes": ["openid", "offline_access"]},
        "static_dir": str(static_dir),
    }
    document.update(overrides)
    return parse_settings(document)


@dataclass
class Console:
    client: TestClient
    idp: FakeIdp
    cp: FakeControlPlane
    clock: FakeClock
    settings: Settings

    def sign_in(self, *, return_path: str | None = None, **claims: Any) -> httpx2.Response:
        """Plays the whole browser round trip and returns the callback's answer."""
        url = "/auth/login" + (f"?return={return_path}" if return_path is not None else "")
        login = self.client.get(url, follow_redirects=False)
        assert login.status_code == 302, login.text
        callback = self.idp.authorize(login.headers["location"], **claims)
        return self.client.get("/auth/callback", params=callback, follow_redirects=False)

    def session(self) -> dict[str, Any]:
        response = self.client.get("/api/auth/session")
        assert response.status_code == 200, response.text
        return response.json()


@contextmanager
def build(idp: FakeIdp, clock: FakeClock, static_dir: Path, **kwargs: Any) -> Iterator[Console]:
    settings = kwargs.pop("settings", None) or settings_for(idp, static_dir)
    cp = FakeControlPlane()
    app = create_app(settings, clock=clock, plane_transport=httpx2.ASGITransport(app=cp), **kwargs)
    with TestClient(app, base_url=settings.public_origin) as client:
        yield Console(client, idp, cp, clock, settings)


@pytest.fixture
def console(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> Iterator[Console]:
    with build(idp, clock, static_dir, routes=(*ALLOW_LIST, POST_ROUTE)) as running:
        yield running


def cookie_headers(response: httpx2.Response) -> dict[str, str]:
    """Set-Cookie lines by cookie name."""
    return {line.split("=", 1)[0]: line for line in response.headers.get_list("set-cookie")}


def location_error(response: httpx2.Response) -> str:
    assert response.status_code == 302
    parts = urlsplit(response.headers["location"])
    assert parts.path == "/signin" and not parts.netloc
    return parse_qs(parts.query)["error"][0]


# --- sign-in -----------------------------------------------------------------------------------------


def test_login_redirects_to_the_idp_with_pkce_and_binds_the_browser(console: Console) -> None:
    response = console.client.get("/auth/login?return=/sets/prod/", follow_redirects=False)
    assert response.status_code == 302
    query = {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}
    assert query["response_type"] == "code" and query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == ORIGIN + "/auth/callback" and query["scope"] == "openid offline_access"
    assert "prompt" not in query and "max_age" not in query
    line = cookie_headers(response)[LOGIN_COOKIE]
    attributes = {part.strip().lower() for part in line.split(";")[1:]}
    assert {"httponly", "secure", "samesite=lax", "path=/", "max-age=600"} <= attributes
    assert not any(a.startswith("domain") for a in attributes)
    assert "no-store" in response.headers["cache-control"]


def test_the_whole_sign_in_sets_a_strict_host_cookie_and_reveals_no_token(console: Console) -> None:
    response = console.sign_in(return_path="/sets/prod/configuration", sub="alice", preferred_username="Alice A")
    assert response.status_code == 302 and response.headers["location"] == "/sets/prod/configuration"
    cookies = cookie_headers(response)
    attributes = {part.strip().lower() for part in cookies[SESSION_COOKIE].split(";")[1:]}
    assert {"httponly", "secure", "samesite=strict", "path=/", "max-age=28800"} <= attributes
    assert not any(a.startswith("domain") for a in attributes)
    assert "max-age=0" in cookies[LOGIN_COOKIE].lower() or "expires=" in cookies[LOGIN_COOKIE].lower()
    info = console.session()
    assert (info["subject"], info["display"]) == ("alice", "Alice A")
    assert set(info) == {"subject", "display", "csrf_token", "expires_at", "idle_expires_at", "step_up_until"}
    assert info["csrf_token"] and info["csrf_token"] != console.client.cookies.get(SESSION_COOKIE)
    stored = next(iter(console.client.app.state.services.sessions._sessions.values()))  # noqa: SLF001
    everything = json.dumps(info) + str(response.headers) + console.client.get("/api/auth/session").text
    for secret in (stored.access_token, stored.refresh_token, stored.id_token):
        assert secret and secret not in everything


def test_loopback_http_uses_plain_cookie_names_without_secure(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, origin="http://127.0.0.1:8480")
    with build(idp, clock, static_dir, settings=settings) as console:
        response = console.sign_in()
        cookies = cookie_headers(response)
        assert "zaaf_session" in cookies and "__Host-zaaf_session" not in cookies
        assert "secure" not in cookies["zaaf_session"].lower() and "samesite=strict" in cookies["zaaf_session"].lower()
        assert console.session()["subject"] == "alice"


def test_session_endpoint_when_signed_out_names_the_mode(console: Console) -> None:
    response = console.client.get("/api/auth/session")
    assert response.status_code == 401
    assert response.json() == {"type": "about:blank", "title": "Sign in to continue.", "status": 401, "code": "unauthenticated",
                               "request_id": response.headers["x-console-request-id"], "mode": "managed", "login_url": "/auth/login"}


def test_a_dead_session_is_session_expired_with_the_same_hints(console: Console) -> None:
    console.sign_in()
    console.clock.advance(1800)
    response = console.client.get("/api/auth/session")
    assert response.status_code == 401 and response.json()["code"] == "session_expired" and response.json()["mode"] == "managed"
    other = console.client.get("/api/managed/me")
    assert other.status_code == 401 and other.json()["code"] == "session_expired" and "mode" not in other.json()


def test_idle_and_absolute_limits_follow_the_clock(console: Console) -> None:
    console.sign_in()
    first = console.session()
    console.clock.advance(1000)
    second = console.session()
    assert second["idle_expires_at"] > first["idle_expires_at"] and second["expires_at"] == first["expires_at"]


@pytest.mark.parametrize("value", ["//evil.example.com", "https://evil.example.com/", "/\\evil.example.com", "javascript:alert(1)", "/api/managed/me", "x"])
def test_open_redirect_values_land_on_the_root(console: Console, value: str) -> None:
    assert console.sign_in(return_path=value).headers["location"] == "/"


def test_a_second_sign_in_replaces_the_session_id(console: Console) -> None:
    console.sign_in()
    first = console.client.cookies.get(SESSION_COOKIE)
    console.sign_in(sub="bob")
    assert console.client.cookies.get(SESSION_COOKIE) != first
    assert console.session()["subject"] == "bob"
    assert len(console.client.app.state.services.sessions) == 1  # the old one was removed, not left behind


# --- tampering with the callback ----------------------------------------------------------------------


def start(console: Console) -> tuple[dict[str, str], str]:
    login = console.client.get("/auth/login", follow_redirects=False)
    return console.idp.authorize(login.headers["location"]), console.client.cookies.get(LOGIN_COOKIE) or ""


def test_callback_without_the_login_cookie_or_with_a_foreign_one(console: Console) -> None:
    callback, _ = start(console)
    console.client.cookies.delete(LOGIN_COOKIE)
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    callback, _ = start(console)
    console.client.cookies.set(LOGIN_COOKIE, "someone-elses-binder", domain="console.example.com")
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    assert SESSION_COOKIE not in console.client.cookies


@pytest.mark.parametrize("params", [{"state": "unknown"}, {"state": ""}, {}, {"code": ""}])
def test_callback_with_a_wrong_or_missing_state_or_code(console: Console, params: dict[str, str]) -> None:
    callback, _ = start(console)
    response = console.client.get("/auth/callback", params={**callback, **params} if params != {} else {}, follow_redirects=False)
    assert location_error(response) == "state_invalid" and SESSION_COOKIE not in console.client.cookies


def test_state_is_single_use_and_a_replayed_code_is_refused(console: Console) -> None:
    callback, _ = start(console)
    assert console.client.get("/auth/callback", params=callback, follow_redirects=False).status_code == 302
    assert SESSION_COOKIE in console.client.cookies
    console.client.cookies.clear()
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"


def test_an_iss_parameter_that_is_not_the_issuer_is_refused(console: Console) -> None:
    callback, _ = start(console)
    response = console.client.get("/auth/callback", params={**callback, "iss": "https://evil.example.com"}, follow_redirects=False)
    assert location_error(response) == "state_invalid" and SESSION_COOKIE not in console.client.cookies
    callback, _ = start(console)
    assert console.client.get("/auth/callback", params={**callback, "iss": console.idp.issuer}, follow_redirects=False).status_code == 302


def test_idp_errors_become_fixed_codes_and_no_idp_text(console: Console) -> None:
    start(console)
    denied = console.client.get("/auth/callback", params={"error": "access_denied", "error_description": "<script>alert(1)</script>"}, follow_redirects=False)
    assert location_error(denied) == "access_denied" and "script" not in denied.headers["location"]
    start(console)
    other = console.client.get("/auth/callback", params={"error": "interaction_required"}, follow_redirects=False)
    assert location_error(other) == "login_cancelled"


@pytest.mark.parametrize(
    "overrides",
    [{"nonce": "other"}, {"iss": "https://evil.example.com"}, {"aud": "someone-else"}, {"exp": 1}, {"sub": None}],
)
def test_a_bad_id_token_is_login_failed(console: Console, overrides: dict[str, Any]) -> None:
    console.idp.id_overrides = overrides
    assert location_error(console.sign_in()) == "login_failed" and SESSION_COOKIE not in console.client.cookies


def test_alg_none_is_login_failed(console: Console) -> None:
    console.idp.id_header = {"alg": "none"}
    assert location_error(console.sign_in()) == "login_failed"


def test_idp_down_at_the_token_call(console: Console) -> None:
    callback, _ = start(console)
    console.idp.available = False
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "idp_unavailable"
    assert SESSION_COOKIE not in console.client.cookies


def test_idp_down_before_the_first_login(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    idp.available = False
    with build(idp, clock, static_dir) as console:
        assert location_error(console.client.get("/auth/login", follow_redirects=False)) == "idp_unavailable"


def test_a_full_session_store_is_a_fixed_error(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, session={"max_sessions": 1})
    with build(idp, clock, static_dir, settings=settings) as console:
        assert console.sign_in().status_code == 302
        console.client.cookies.clear()
        assert location_error(console.sign_in(sub="bob")) == "too_many_sessions"


# --- sign-out, CSRF and the allow-list ---------------------------------------------------------------


def logout(console: Console, token: str | None) -> httpx2.Response:
    headers = {"Origin": ORIGIN, "X-ZAAF-Console": "1", **({"X-CSRF-Token": token} if token is not None else {})}
    return console.client.post("/api/auth/logout", headers=headers)


def test_logout_needs_the_csrf_token_and_returns_the_idp_logout_url(console: Console) -> None:
    console.sign_in()
    token = console.session()["csrf_token"]
    for bad in (None, "wrong", token[:-1]):
        refused = logout(console, bad)
        assert refused.status_code == 403 and refused.json()["code"] == "csrf_invalid"
    assert console.client.get("/api/auth/session").status_code == 200
    response = logout(console, token)
    assert response.status_code == 200
    url = urlsplit(response.json()["logout_url"])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert url.path == "/logout" and query["post_logout_redirect_uri"] == ORIGIN + "/" and query["id_token_hint"].count(".") == 2
    assert "max-age=0" in cookie_headers(response)[SESSION_COOKIE].lower()
    assert console.client.get("/api/auth/session").json()["code"] == "unauthenticated"


def test_logout_is_idempotent_and_the_missing_end_session_endpoint_is_null(console: Console) -> None:
    again = logout(console, None)
    assert again.status_code == 200 and again.json() == {"logout_url": None}
    console.idp.end_session = False
    console.client.app.state.services.oidc._discovery = None  # noqa: SLF001
    console.sign_in()
    assert logout(console, console.session()["csrf_token"]).json() == {"logout_url": None}


def test_logout_without_the_custom_headers_never_reaches_the_session(console: Console) -> None:
    console.sign_in()
    assert console.client.post("/api/auth/logout").status_code == 403
    assert console.client.post("/api/auth/logout", headers={"Origin": "https://evil.example.com", "X-ZAAF-Console": "1"}).status_code == 403
    assert console.client.get("/api/auth/session").status_code == 200


def test_managed_calls_need_a_session_before_anything_else(console: Console) -> None:
    for path in ("/api/managed/me", "/api/managed/nothing"):
        response = console.client.get(path)
        assert response.status_code == 401 and response.json()["code"] == "unauthenticated"
    assert console.cp.calls == []


def test_managed_get_forwards_the_users_token_and_unknown_paths_are_404(console: Console) -> None:
    console.cp.on("GET", "/api/v1/me", 200, {"subject": "alice"})
    console.sign_in()
    assert console.client.get("/api/managed/me").json() == {"subject": "alice"}
    stored = next(iter(console.client.app.state.services.sessions._sessions.values()))  # noqa: SLF001
    assert console.cp.calls[0].headers["authorization"] == f"Bearer {stored.access_token}"
    assert console.client.get("/api/managed/nothing").status_code == 404
    assert len(console.cp.calls) == 1


def test_a_managed_mutation_needs_the_session_csrf_token(console: Console) -> None:
    console.cp.on("POST", f"/api/v1/deployment-sets/{SET}/echo", 201, {"ok": True})
    console.sign_in()
    url = f"/api/managed/sets/{SET}/echo"
    base = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json"}
    for headers in (base, {**base, "X-CSRF-Token": "wrong"}):
        response = console.client.post(url, content=b"{}", headers=headers)
        assert response.status_code == 403 and response.json()["code"] == "csrf_invalid"
    assert console.cp.calls == []
    ok = console.client.post(url, content=b"{}", headers={**base, "X-CSRF-Token": console.session()["csrf_token"]})
    assert ok.status_code == 201 and len(console.cp.calls) == 1


def test_a_refresh_failure_signs_the_user_out_through_the_app(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    idp.access_expires_in = 120
    with build(idp, clock, static_dir) as console:
        console.cp.on("GET", "/api/v1/me", 200, {"ok": True})
        console.sign_in()
        assert console.client.get("/api/managed/me").status_code == 200
        idp.fail_refresh = True
        console.clock.advance(70)  # 50 s of access left: a refresh is due
        response = console.client.get("/api/managed/me")
        assert response.status_code == 401 and response.json()["code"] == "session_expired"
        assert console.client.get("/api/auth/session").json()["code"] == "session_expired"
        assert len(console.cp.calls) == 1


# --- health ------------------------------------------------------------------------------------------


def test_health(console: Console) -> None:
    probe = TestClient(console.client.app, base_url="https://10.0.0.5:8480")
    assert probe.get("/health/live").json() == {"status": "live"}
    console.cp.on("GET", "/health/live", 200, {"status": "live"})
    ready = probe.get("/health/ready")
    assert ready.status_code == 200 and ready.json() == {"status": "ready"}
    console.idp.available = False
    console.client.app.state.services.oidc._keys_at = None  # noqa: SLF001
    console.client.app.state.services.oidc._last_attempt = None  # noqa: SLF001
    down = probe.get("/health/ready")
    assert down.status_code == 503 and down.json() == {"status": "not_ready", "reasons": ["idp_unavailable"]}
    console.cp.scripted.clear()
    both = probe.get("/health/ready")
    assert both.status_code == 503 and "control_plane_unreachable" in both.json()["reasons"]


# --- no secret anywhere ------------------------------------------------------------------------------


def test_no_secret_value_reaches_a_log_a_response_or_a_problem(idp: FakeIdp, clock: FakeClock, static_dir: Path, tmp_path: Path, capfd: pytest.CaptureFixture[str]) -> None:
    secret_file = tmp_path / "client-secret"
    secret_file.write_text("CANARY-CLIENT-SECRET\n")
    secret_file.chmod(0o600)
    idp.secret = "CANARY-CLIENT-SECRET"
    settings = settings_for(idp, static_dir)
    settings = parse_settings({
        "public_origin": ORIGIN, "control_plane": {"url": "https://control.internal:8470"}, "static_dir": str(static_dir),
        "oidc": {"issuer": idp.issuer, "client_id": CLIENT_ID, "ca_file": str(idp.ca_file), "client_secret_file": str(secret_file)},
    })
    idp.access_claims = {"canary": "CANARY-IN-ACCESS-TOKEN"}
    with build(idp, clock, static_dir, settings=settings, routes=(*ALLOW_LIST, POST_ROUTE)) as console:
        seen: list[str] = []

        def keep(response: httpx2.Response) -> httpx2.Response:
            seen.append(response.text + "".join(v for k, v in response.headers.items() if k.lower() != "set-cookie"))
            return response

        login = keep(console.client.get("/auth/login", follow_redirects=False))
        callback = console.idp.authorize(login.headers["location"])
        keep(console.client.get("/auth/callback", params=callback, follow_redirects=False))
        stored = next(iter(console.client.app.state.services.sessions._sessions.values()))  # noqa: SLF001
        cookie = console.client.cookies.get(SESSION_COOKIE)
        csrf = keep(console.client.get("/api/auth/session")).json()["csrf_token"]
        console.cp.scripted.clear()
        keep(console.client.get("/api/managed/me"))  # the control plane answers 404: the problem must not echo anything
        body = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json", "X-CSRF-Token": csrf}
        keep(console.client.post(f"/api/managed/sets/{SET}/echo", content=b'{"canary": "CANARY-REQUEST-BODY"}', headers=body))
        keep(console.client.get("/api/managed/sets/not-a-uuid"))
        # The IdP's logout URL carries the ID token as `id_token_hint` by design (spec §5.2): it is the one
        # response allowed to hold it, so it is not collected.
        assert console.client.post("/api/auth/logout", headers={**body}).json()["logout_url"]
        logs = capfd.readouterr().err
        canaries = ["CANARY-CLIENT-SECRET", "CANARY-IN-ACCESS-TOKEN", "CANARY-REQUEST-BODY", stored.access_token, stored.refresh_token,
                    stored.id_token, cookie, csrf, callback["code"], callback["state"], "code_verifier"]
        # The CSRF token and the `state` are meant for the browser (the session body, the IdP redirect).
        browser_values = {csrf, callback["state"]}
        for value in canaries:
            assert value
            assert value not in logs, f"{value[:12]} reached the log"
            if value not in browser_values:
                assert all(value not in text for text in seen), f"{value[:12]} reached a response"
        assert json.loads(logs.strip().splitlines()[0])["event"] == "request"
        assert all(json.loads(line)["event"] for line in logs.strip().splitlines())
```

Create `python/managed-console/tests/test_cli.py`:

```python
from __future__ import annotations

import json
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from zaaf_console_managed import cli
from zaaf_console_managed.cli import main


def write_config(tmp_path: Path, **overrides: Any) -> Path:
    static = tmp_path / "dist"
    static.mkdir(exist_ok=True)
    (static / "index.html").write_text("<!doctype html><title>console</title>")
    document: dict[str, Any] = {
        "listen": {"address": "127.0.0.1:18480"},
        "public_origin": "http://127.0.0.1:18480",
        "control_plane": {"url": "http://127.0.0.1:9"},
        "oidc": {"issuer": "https://idp.invalid/realms/zaaf", "client_id": "zaaf-console"},
        "static_dir": str(static),
    }
    document.update(overrides)
    path = tmp_path / "console.json"
    path.write_text(json.dumps(document))
    return path


def test_help_is_exit_0_and_missing_or_wrong_arguments_are_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    assert main([]) == 2
    assert main(["serve"]) == 2
    assert main(["serve", "--config", "x", "--bogus"]) == 2
    assert main(["start", "--config", "x"]) == 2
    capsys.readouterr()


def test_config_problems_are_exit_2_and_never_echo_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["serve", "--config", str(tmp_path / "missing.json")]) == 2
    path = write_config(tmp_path, public_origin="http://console.example.com:SECRETISH")
    assert main(["serve", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert "zaaf-console-managed: error:" in err and "SECRETISH" not in err


def test_an_unusable_file_is_exit_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_config(tmp_path, static_dir=str(tmp_path / "nothing-here"))
    assert main(["serve", "--config", str(path)]) == 3
    assert "static_dir" in capsys.readouterr().err


def test_serve_hands_the_settings_to_uvicorn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: seen.update(app=app, **kwargs))
    assert main(["serve", "--config", str(write_config(tmp_path))]) == 0
    assert (seen["host"], seen["port"]) == ("127.0.0.1", 18480)
    assert seen["log_config"] is None and seen["access_log"] is False and seen["proxy_headers"] is False and seen["server_header"] is False
    assert seen["ssl_certfile"] is None and seen["ws"] == "none"
    assert cli.EXIT_OK == 0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_the_real_process_serves_health_and_the_spa_and_stops_on_sigterm(tmp_path: Path) -> None:
    port = free_port()
    config = write_config(
        tmp_path, listen={"address": f"127.0.0.1:{port}"}, public_origin=f"http://127.0.0.1:{port}"
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "zaaf_console_managed", "serve", "--config", str(config)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health/live", timeout=2) as reply:
                    assert json.load(reply) == {"status": "live"}
                    break
            except OSError:
                assert process.poll() is None and time.monotonic() < deadline, "the server did not start"
                time.sleep(0.1)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/sets/prod/", timeout=2) as reply:
            assert b"<title>console</title>" in reply.read()
            assert reply.headers["Content-Security-Policy"].startswith("default-src 'none'")
            assert reply.headers.get("Server") is None
    finally:
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=20)
    # uvicorn finishes a graceful shutdown and then re-raises the signal it caught, so the status is
    # "killed by SIGTERM" (-15) on a clean stop; what proves the stop was graceful is the shutdown events.
    assert process.returncode in (0, -signal.SIGTERM)
    lines = [json.loads(line) for line in stderr.strip().splitlines()]  # every line is JSON, none is plain text
    assert {"server_started", "startup_complete", "request", "shutting_down", "server_stopped"} <= {line["event"] for line in lines}
    assert all(set(line) <= {"ts", "level", "event", "request_id", "upstream_request_id", "method", "route", "status", "duration_ms",
                              "subject", "set_id", "code", "reason"} for line in lines)
```

Patch `python/managed-console/tests/test_forward.py` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/python/managed-console/tests/test_forward.py b/python/managed-console/tests/test_forward.py
index 871c9f6..2f95c7c 100644
--- a/python/managed-console/tests/test_forward.py
+++ b/python/managed-console/tests/test_forward.py
@@ -3,6 +3,7 @@ from __future__ import annotations
 import asyncio
 import json
 from collections.abc import Iterator
+from contextlib import contextmanager
 from dataclasses import dataclass
 from typing import Any
 
@@ -43,6 +44,7 @@ class Stack:
     plane: ControlPlane
 
 
+@contextmanager
 def make_stack(idp: FakeIdp, clock: FakeClock, *, routes: tuple[Route, ...] = ALLOW_LIST, transport: Any = None) -> Iterator[Stack]:
     settings = parse_settings({
         "public_origin": ORIGIN, "control_plane": {"url": "https://control.internal:8470"},
@@ -81,7 +83,8 @@ def make_stack(idp: FakeIdp, clock: FakeClock, *, routes: tuple[Route, ...] = AL
 
 @pytest.fixture
 def stack(idp: FakeIdp, clock: FakeClock) -> Iterator[Stack]:
-    yield from make_stack(idp, clock, routes=(*ALLOW_LIST, POST_ROUTE, PUT_ROUTE))
+    with make_stack(idp, clock, routes=(*ALLOW_LIST, POST_ROUTE, PUT_ROUTE)) as running:
+        yield running
 
 
 def code_of(response: httpx2.Response) -> str:
@@ -223,8 +226,8 @@ def test_a_403_never_ends_the_session(stack: Stack) -> None:
     ids=["html", "invalid-json", "redirect", "too-large"],
 )
 def test_unusable_answers_are_502(idp: FakeIdp, clock: FakeClock, answer: httpx2.Response) -> None:
-    (stack,) = list(_one(make_stack(idp, clock, transport=httpx2.MockTransport(lambda request: answer))))
-    response = stack.client.get("/api/managed/me")
+    with make_stack(idp, clock, transport=httpx2.MockTransport(lambda request: answer)) as stack:
+        response = stack.client.get("/api/managed/me")
     assert response.status_code == 502 and code_of(response) == "control_plane_bad_response"
     assert "evil.example.com" not in response.text and "location" not in response.headers
 
@@ -234,18 +237,12 @@ def test_unreachable_and_timeout_are_distinguished(idp: FakeIdp, clock: FakeCloc
         def refuse(request: httpx2.Request, error: Exception = error) -> httpx2.Response:
             raise error
 
-        (stack,) = list(_one(make_stack(idp, clock, transport=httpx2.MockTransport(refuse))))
-        response = stack.client.get("/api/managed/me")
+        with make_stack(idp, clock, transport=httpx2.MockTransport(refuse)) as stack:
+            response = stack.client.get("/api/managed/me")
         assert response.status_code == status and code_of(response) == code
         assert "refused" not in response.text and "slow" not in response.text
 
 
-def _one(generator: Iterator[Stack]) -> Iterator[Stack]:
-    stack = next(generator)
-    yield stack
-    generator.close()
-
-
 def test_a_204_has_no_body(stack: Stack) -> None:
     stack.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/draft", 204, b"", {"ETag": '"9"'})
     response = stack.client.put(f"/api/managed/sets/{SET}/draft", content=b"{}", headers={**HEADERS, "If-Match": '"8"'})
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_app.py tests/test_cli.py tests/test_forward.py)
```

Expected:

```text
ERROR tests/test_app.py
ERROR tests/test_cli.py
2 errors in <time>
```

- [ ] **Step 3: Implement**

Create `python/managed-console/src/zaaf_console_managed/__main__.py`:

```python
import sys

from zaaf_console_managed.cli import main

sys.exit(main())
```

Create `python/managed-console/src/zaaf_console_managed/app.py`:

```python
"""The FastAPI application: sign-in and sign-out, the session endpoint, health, the allow-list
forwarder and the built SPA, all on one origin (spec §5)."""

from __future__ import annotations

import hmac
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx2
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from zaaf_console_managed.forward import ALLOW_LIST, ControlPlane, Route
from zaaf_console_managed.oidc import IdpRejected, IdpUnavailable, IdTokenInvalid, OidcClient, pkce_challenge
from zaaf_console_managed.problems import Problem, install_problem_handlers
from zaaf_console_managed.security import ConsoleSecurity
from zaaf_console_managed.sessions import LoginStore, Session, SessionStore, TooManySessions, safe_return_path
from zaaf_console_managed.settings import Settings
from zaaf_console_managed.static import mount_static

LOGIN_URL = "/auth/login"
LOGIN_COOKIE_SECONDS = 600
# U3m-c turns this into `step_up.window_seconds`; until then it is only reported.
STEP_UP_WINDOW_SECONDS = 600
SAFE_METHODS = frozenset({"GET"})
MANAGED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
# The fixed codes of `/signin?error=` (the SPA has the copy; IdP text is never echoed).
SIGNIN_ERRORS = ("state_invalid", "idp_unavailable", "login_cancelled", "access_denied", "login_failed", "too_many_sessions")


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class Services:
    def __init__(self, settings: Settings, oidc: OidcClient, sessions: SessionStore, logins: LoginStore, plane: ControlPlane) -> None:
        self.settings = settings
        self.oidc = oidc
        self.sessions = sessions
        self.logins = logins
        self.plane = plane
        prefix = "__Host-" if settings.secure else ""
        self.session_cookie = f"{prefix}zaaf_session"
        self.login_cookie = f"{prefix}zaaf_login"


def create_app(
    settings: Settings,
    *,
    clock: Callable[[], float] = time.time,
    routes: Sequence[Route] = ALLOW_LIST,
    plane_transport: httpx2.AsyncBaseTransport | None = None,
) -> FastAPI:
    oidc = OidcClient(
        settings.oidc,
        redirect_uri=settings.redirect_uri,
        post_logout_redirect_uri=settings.public_origin + "/",
        client_secret=settings.read_client_secret(),
        clock=clock,
    )
    services = Services(
        settings, oidc, SessionStore(settings.session, clock), LoginStore(clock),
        ControlPlane(settings, oidc, routes=routes, transport=plane_transport, clock=clock),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await services.plane.close()

    app = FastAPI(title="ZAAF Gracia managed console", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.services = services
    install_problem_handlers(app)
    app.add_middleware(ConsoleSecurity, settings=settings)

    def signed_in(request: Request, *, mutating: bool, with_mode: bool = False) -> Session:
        """The live session for this request. A mutation also needs the session's CSRF token."""
        extras: dict[str, Any] = {"mode": "managed", "login_url": LOGIN_URL} if with_mode else {}
        cookie = request.cookies.get(services.session_cookie)
        if cookie is None:
            raise Problem(401, "unauthenticated", "Sign in to continue.", **extras)
        session = services.sessions.get(cookie)
        if session is None:
            raise Problem(401, "session_expired", "Your session ended. Sign in again.", **extras)
        if mutating and not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode(), session.csrf_token.encode()):
            raise Problem(403, "csrf_invalid", "The CSRF token is missing or wrong. Reload the page.")
        request.state.subject = session.subject
        return session

    def clear(response: Response, name: str, *, samesite: str) -> None:
        response.delete_cookie(name, path="/", secure=settings.secure, httponly=True, samesite=samesite)  # type: ignore[arg-type]

    def sign_in_failed(code: str) -> Response:
        response = RedirectResponse(f"/signin?error={code}", status_code=302)
        clear(response, services.login_cookie, samesite="lax")
        return response

    # --- sign-in -----------------------------------------------------------------------------------

    @app.get("/auth/login", include_in_schema=False)
    async def login(request: Request) -> Response:
        pending = services.logins.create(safe_return_path(request.query_params.get("return")))
        try:
            url = await oidc.authorization_url(state=pending.state, nonce=pending.nonce, challenge=pkce_challenge(pending.verifier))
        except IdpUnavailable:
            return sign_in_failed("idp_unavailable")
        response = RedirectResponse(url, status_code=302)
        response.set_cookie(
            services.login_cookie, pending.binder, max_age=LOGIN_COOKIE_SECONDS, path="/", secure=settings.secure,
            httponly=True, samesite="lax",
        )
        return response

    @app.get("/auth/callback", include_in_schema=False)
    async def callback(request: Request) -> Response:
        query = request.query_params
        binder = request.cookies.get(services.login_cookie)
        state = query.get("state", "")
        pending = services.logins.take(state) if state else None
        if "error" in query:
            return sign_in_failed("access_denied" if query["error"] == "access_denied" else "login_cancelled")
        if (
            pending is None
            or binder is None
            or not hmac.compare_digest(binder.encode(), pending.binder.encode())
            or ("iss" in query and query["iss"] != settings.oidc.issuer)
            or not query.get("code")
        ):
            return sign_in_failed("state_invalid")
        try:
            tokens, identity = await oidc.exchange_code(query["code"], pending.verifier, pending.nonce)
        except IdpUnavailable:
            return sign_in_failed("idp_unavailable")
        except (IdpRejected, IdTokenInvalid):
            return sign_in_failed("login_failed")
        previous = request.cookies.get(services.session_cookie)
        if previous is not None:
            services.sessions.delete(previous)  # a new sign-in never reuses, or leaves behind, a session id
        try:
            session = services.sessions.create(identity, tokens)
        except TooManySessions:
            return sign_in_failed("too_many_sessions")
        response = RedirectResponse(pending.return_path, status_code=302)
        response.set_cookie(
            services.session_cookie, session.id, max_age=settings.session.absolute_seconds, path="/", secure=settings.secure,
            httponly=True, samesite="strict",
        )
        clear(response, services.login_cookie, samesite="lax")
        return response

    # --- the session --------------------------------------------------------------------------------

    @app.get("/api/auth/session", include_in_schema=False)
    async def get_session(request: Request) -> dict[str, Any]:
        session = signed_in(request, mutating=False, with_mode=True)
        return {
            "subject": session.subject,
            "display": session.display,
            "csrf_token": session.csrf_token,
            "expires_at": _iso(session.created_at + settings.session.absolute_seconds),
            "idle_expires_at": _iso(min(session.last_seen + settings.session.idle_seconds, session.created_at + settings.session.absolute_seconds)),
            "step_up_until": _iso(session.authenticated_at + STEP_UP_WINDOW_SECONDS),
        }

    @app.post("/api/auth/logout", include_in_schema=False)
    async def logout(request: Request) -> Response:
        cookie = request.cookies.get(services.session_cookie)
        session = services.sessions.get(cookie) if cookie else None
        logout_url: str | None = None
        if session is not None:
            signed_in(request, mutating=True)
            logout_url = await oidc.end_session_url(session.id_token)
            services.sessions.delete(session.id)
        response = JSONResponse({"logout_url": logout_url})
        clear(response, services.session_cookie, samesite="strict")
        return response

    # --- health -------------------------------------------------------------------------------------

    @app.get("/health/live", include_in_schema=False)
    async def health_live() -> dict[str, str]:
        return {"status": "live"}

    @app.get("/health/ready", include_in_schema=False)
    async def health_ready() -> JSONResponse:
        reasons = []
        if not await oidc.ensure_ready():
            reasons.append("idp_unavailable")
        if not await services.plane.reachable():
            reasons.append("control_plane_unreachable")
        if reasons:
            return JSONResponse({"status": "not_ready", "reasons": reasons}, status_code=503)
        return JSONResponse({"status": "ready"})

    # --- the allow-list -----------------------------------------------------------------------------

    @app.api_route("/api/managed/{path:path}", methods=MANAGED_METHODS, include_in_schema=False)
    async def managed(request: Request, path: str) -> Response:
        session = signed_in(request, mutating=request.method not in SAFE_METHODS)
        return await services.plane.handle(request, session, path, lambda s: services.sessions.delete(s.id))

    mount_static(app, settings.static_dir)
    return app
```

Create `python/managed-console/src/zaaf_console_managed/cli.py`:

```python
"""`zaaf-console-managed serve --config FILE`.

Exit codes mirror `gateway-control`: 0 ok, 2 invalid config or arguments, 3 an unusable file,
certificate or static directory.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from zaaf_console_managed.logs import library_logs_as_json
from zaaf_console_managed.settings import ConfigError, FileUnusable, Settings, load_settings

EXIT_OK, EXIT_USAGE, EXIT_UNUSABLE = 0, 2, 3


def _error(message: str) -> None:
    print(f"zaaf-console-managed: error: {message}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zaaf-console-managed", description="ZAAF Gracia managed console server")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="serve the managed console")
    serve.add_argument("--config", required=True, type=Path)
    return parser


def run_serve(settings: Settings) -> int:
    import uvicorn

    from zaaf_console_managed.app import create_app

    # log_config=None: uvicorn installs no plain-text handlers, so its records go through
    # library_logs_as_json(). access_log=False: the app's `request` event is the only request log.
    with library_logs_as_json():
        uvicorn.run(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            ssl_certfile=str(settings.tls_cert_file) if settings.tls_cert_file else None,
            ssl_keyfile=str(settings.tls_key_file) if settings.tls_key_file else None,
            log_config=None,
            access_log=False,
            server_header=False,
            proxy_headers=False,
            http="h11",
            ws="none",
            lifespan="on",
        )
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exit_:
        return EXIT_OK if exit_.code == 0 else EXIT_USAGE
    try:
        settings = load_settings(args.config)
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    except FileUnusable as error:
        _error(str(error))
        return EXIT_UNUSABLE
    return run_serve(settings)


if __name__ == "__main__":
    sys.exit(main())
```

Patch `python/managed-console/src/zaaf_console_managed/forward.py` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/python/managed-console/src/zaaf_console_managed/forward.py b/python/managed-console/src/zaaf_console_managed/forward.py
index 6cd9f9d..89adfe2 100644
--- a/python/managed-console/src/zaaf_console_managed/forward.py
+++ b/python/managed-console/src/zaaf_console_managed/forward.py
@@ -176,6 +176,14 @@ class ControlPlane:
     async def close(self) -> None:
         await self._http.aclose()
 
+    async def reachable(self) -> bool:
+        """For readiness: the control plane's liveness answers within 3 s."""
+        try:
+            response = await self._http.get(self._base + "/health/live", timeout=httpx2.Timeout(3.0))
+        except Exception:  # noqa: BLE001 - any failure means "not reachable"
+            return False
+        return response.status_code == 200
+
     # --- the one entry point -----------------------------------------------------------------------
 
     async def handle(self, request: Request, session: Session, path: str, on_session_end: Callable[[Session], None]) -> Response:
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_app.py tests/test_cli.py tests/test_forward.py)
```

Expected:

```text
117 passed in <time>
```

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
224 passed in <time>
```

- [ ] **Step 5: Commit**

```bash
git add python/managed-console/src/zaaf_console_managed/__main__.py \
  python/managed-console/src/zaaf_console_managed/app.py \
  python/managed-console/src/zaaf_console_managed/cli.py \
  python/managed-console/src/zaaf_console_managed/forward.py \
  python/managed-console/tests/test_app.py \
  python/managed-console/tests/test_cli.py \
  python/managed-console/tests/test_forward.py && git commit -m "feat(console-managed): the application, its endpoints and the serve command"
```

---

### Task 7: Real-control-plane tests and the README

Spec §18 (console server against the real control plane) and §25 (README). The harness starts PostgreSQL 17 (`initdb` or `GATEWAY_CONTROL_TEST_DSN`), the real `gateway_control` application on a free loopback port with a real `gatewayd` for validation, publishes two generations through the real API and signs a user per role in through the fake IdP. The four tests go through the console server: a viewer reads the set, its revisions and the audit trail; the control plane's own refusals (403 for a user with no role) pass through and keep the session; a missing revision and the `ETag` come from the control plane; every role sees the same read surface. The tests skip unless `ZAAF_MANAGED_REAL=1`, so the unit run stays fast and the README documents the command.

**Files:**
- Create: `python/managed-console/tests/real_stack.py`, `python/managed-console/tests/test_real_control_plane.py`
- Modify: `python/managed-console/README.md`, `python/managed-console/tests/fake_idp.py`

**Interfaces:**
- Consumes: Tasks 1 to 6; the C1/C2 control plane in `python/control-plane` (installed into the same virtual environment); `target/release/gatewayd`; PostgreSQL 17 binaries.
- Produces:
  - `tests/real_stack.py`: `real_stack(directory, idp, *, pg=None, publishes=2)` (a context manager yielding `RealStack(idp, url, dsn, set_id)` with `.call(method, path, sub="root", **kw)`, `.publish(document, generation, draft_version)`), `USERS` (`root`, `vera` viewer, `ed` editor, `pub` publisher, `adm` admin, `nobody`), `ROLE_MAPPING`, `SET_NAME = "payments"`, `variant(n)`, `gatewayd_binary()`, `free_port()`.
  - `tests/fake_idp.py` gains the browser endpoints used by Playwright: `FakeIdp.login_as`, `.deny`, `GET /authorize` (signs `login_as` in and redirects with a code, or redirects with `error`) and `GET /logout`.
  - `README.md` of `python/managed-console`: install, run, the configuration table, the Keycloak example, behaviours, the risks R1, R2 and R4 and the test commands.

- [ ] **Step 1: Install the control plane into the same virtual environment**

The real-stack tests import `gateway_control`, `psycopg` and `uvicorn`. They also need a `gatewayd` binary and PostgreSQL 17 binaries: `cargo build --release --locked -p gatewayd` once (the others of this repository already do), and `brew install postgresql@17` or any PostgreSQL 17 `bin` directory in `PG_BIN`.

```bash
(cd python/managed-console && .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r ../control-plane/requirements.lock)
```

Expected:

```text
uirements.lock (line 599)) (2.21.0)
Requirement already satisfied: pyjwt==2.15.1 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 603)) (2.15.1)
Requirement already satisfied: pytest==9.2.0 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 607)) (9.2.0)
Requirement already satisfied: setuptools==84.2.1 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 611)) (84.2.1)
Requirement already satisfied: starlette==1.10.0 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 617)) (1.10.0)
Requirement already satisfied: truststore==0.10.5 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 621)) (0.10.5)
Requirement already satisfied: typing-extensions==4.16.0 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 627)) (4.16.0)
Requirement already satisfied: typing-inspection==0.4.5 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 642)) (0.4.5)
Requirement already satisfied: uvicorn==0.55.0 in ./.venv/lib/python3.15/site-packages (from -r ../control-plane/requirements.lock (line 652)) (0.55.0)
Installing collected packages: psycopg-pool, psycopg-binary, psycopg, protobuf, grpcio, grpcio-tools
Successfully installed grpcio-1.85.4 grpcio-tools-1.85.4 protobuf-7.36.2 psycopg-3.3.9 psycopg-binary-3.3.9 psycopg-pool-3.3.3
```

```bash
(cd python/managed-console && .venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e ../control-plane)
```

Expected:

```text
Obtaining file://<repo>/python/control-plane
  Checking if build backend supports build_editable: started
  Checking if build backend supports build_editable: finished with status 'done'
  Preparing editable metadata (pyproject.toml): started
  Preparing editable metadata (pyproject.toml): finished with status 'done'
Building wheels for collected packages: gateway-control
  Building editable for gateway-control (pyproject.toml): started
  Building editable for gateway-control (pyproject.toml): finished with status 'done'
  Created wheel for gateway-control: filename=gateway_control-0.2.0-0.editable-py3-none-any.whl size=12819 sha256=2aa01e18282b0a3a46efe30d09b04c691276a29c241c49ab90746186c3139826
  Stored in directory: /private/var/folders/6r/l0dwgqs13njfgbs3yxs12r300000gn/T/pip-ephem-wheel-cache-k2gjbe39/wheels/d1/c8/b4/78e1429335c953c17e40e7b15d0d1088df1d238d5e48c55a59
Successfully built gateway-control
Installing collected packages: gateway-control
Successfully installed gateway-control-0.2.0
```

- [ ] **Step 2: Write the tests and the harness**

Patch `python/managed-console/tests/fake_idp.py` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/python/managed-console/tests/fake_idp.py b/python/managed-console/tests/fake_idp.py
index 49d6a25..9c5fa34 100644
--- a/python/managed-console/tests/fake_idp.py
+++ b/python/managed-console/tests/fake_idp.py
@@ -76,6 +76,7 @@ class FakeIdp:
         self.id_overrides: dict[str, Any] = {}  # claim -> value for the next ID tokens; None removes the claim
         self.id_header: dict[str, Any] = {}
         self.access_claims: dict[str, Any] = {}
+        self.groups: dict[str, list[str]] = {}  # sub -> the `groups` claim of that user's access tokens
         self.requests: Counter[str] = Counter()
         self.token_calls: list[dict[str, str]] = []
         self._codes: dict[str, dict[str, Any]] = {}
@@ -157,6 +158,10 @@ class FakeIdp:
             }
         return {"code": code, "state": query["state"]}
 
+    def mint_access(self, sub: str) -> str:
+        """An access token for `sub` without a sign-in, for tests that call the control plane directly."""
+        return self._mint("access", sub, None, int(time.time()), {})
+
     # --- the token endpoint -------------------------------------------------------------------------
 
     def _client_ok(self, form: dict[str, str], authorization: str | None) -> bool:
@@ -173,7 +178,7 @@ class FakeIdp:
                                     "nonce": nonce, "auth_time": auth_time, **claims, **self.id_overrides}
         else:
             body = {"iss": self.issuer, "aud": AUDIENCE, "sub": sub, "iat": now, "exp": now + self.access_expires_in,
-                    "jti": secrets.token_hex(8), **self.access_claims}
+                    "jti": secrets.token_hex(8), "groups": self.groups.get(sub, []), **self.access_claims}
         header = {"alg": self.key.alg, "typ": "JWT", "kid": self.key.kid, **(self.id_header if kind == "id" else {})}
         return sign_token({k: v for k, v in header.items() if v is not None}, {k: v for k, v in body.items() if v is not None}, self.key)
 
```

Create `python/managed-console/tests/real_stack.py`:

```python
"""The real stack behind the console server's end-to-end tests: PostgreSQL 17 (a throwaway `initdb`
cluster), the real `gateway_control` application served over HTTP on loopback, a real `gatewayd` for
validation, and the fake IdP. The control plane is the C1/C2 code in `python/control-plane`
(installed into the same environment); nothing in it is faked.

Used by `test_real_control_plane.py` and by the Playwright server script of `apps/web-console`.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import uvicorn
from fake_idp import AUDIENCE, FakeIdp

REPO_ROOT = Path(__file__).resolve().parents[3]
# Appended, not prepended: the control plane tests have a `pki.py` of their own that must not shadow ours.
sys.path.append(str(REPO_ROOT / "python" / "control-plane" / "tests"))
from pgcluster import PgServer, create_database, drop_database, postgres_17  # noqa: E402

from gateway_control.app import create_app  # noqa: E402
from gateway_control.settings import load_settings  # noqa: E402
from gateway_control.store.migrate import load_migrations, migrate  # noqa: E402

EXAMPLE_CONFIG = REPO_ROOT / "examples" / "standalone" / "gateway.json"
SET_NAME = "payments"
ROLE_MAPPING: dict[str, Any] = {
    "global": {"gc-viewers": "viewer", "gc-editors": "editor", "gc-publishers": "publisher", "gc-admins": "admin"},
    "sets": {SET_NAME: {"pay-viewers": "viewer", "pay-editors": "editor", "pay-publishers": "publisher", "pay-admins": "admin"}},
}
# sub -> groups. `nobody` has no role anywhere.
USERS: dict[str, list[str]] = {
    "root": ["gc-admins"],
    "vera": ["pay-viewers"],
    "ed": ["pay-editors"],
    "pub": ["pay-publishers"],
    "adm": ["pay-admins"],
    "nobody": [],
}


def gatewayd_binary() -> Path:
    path = Path(os.environ.get("ZAAF_GATEWAYD", REPO_ROOT / "target" / "release" / "gatewayd"))
    if not path.is_file():
        raise FileNotFoundError(f"gatewayd not found at {path}; run `cargo build --release --locked -p gatewayd` or set ZAAF_GATEWAYD")
    return path


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class RealStack:
    idp: FakeIdp
    url: str
    dsn: str
    set_id: str

    def headers(self, sub: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.idp.mint_access(sub)}"}

    def call(self, method: str, path: str, sub: str = "root", **kwargs: Any) -> httpx2.Response:
        headers = {**self.headers(sub), **kwargs.pop("headers", {})}
        return httpx2.request(method, self.url + "/api/v1" + path, headers=headers, timeout=30, **kwargs)

    def publish(self, document: dict[str, Any], generation: int, draft_version: int) -> httpx2.Response:
        """PUT the draft, validate it with the real gatewayd, publish it as the next generation."""
        base = f"/deployment-sets/{self.set_id}"
        put = self.call("PUT", base + "/draft", "ed", json={"document": document}, headers={"If-Match": f'"{draft_version}"'})
        assert put.status_code == 200, put.text
        checked = self.call("POST", base + "/draft/validate", "ed")
        assert checked.status_code == 200 and checked.json()["valid"] is True, checked.text
        published = self.call("POST", base + "/publish", "pub", json={"draft_version": put.json()["version"]},
                              headers={"If-Match": f'"{generation}"'})
        assert published.status_code == 201, published.text
        return published


def variant(n: int) -> dict[str, Any]:
    document = json.loads(EXAMPLE_CONFIG.read_text())
    document["metadata"]["name"] = f"variant-{n}"
    return document


@contextlib.contextmanager
def real_stack(directory: Path, idp: FakeIdp, *, pg: PgServer | None = None, publishes: int = 2) -> Iterator[RealStack]:
    """Starts the control plane on a free loopback port with `payments` created and `publishes`
    generations published (through the real API, with the real validator)."""
    idp.groups = dict(USERS)
    with contextlib.ExitStack() as cleanup:
        server = pg or cleanup.enter_context(postgres_17())
        name = create_database(server, "template0")
        cleanup.callback(drop_database, server, name)
        dsn = server.dsn(name)
        with psycopg.connect(dsn, autocommit=True) as conn:
            migrate(conn, load_migrations())
        dsn_file = directory / "dsn"
        dsn_file.write_text(dsn)
        dsn_file.chmod(0o600)
        port = free_port()
        config = directory / "control-plane.json"
        config.write_text(json.dumps({
            "listen": {"address": f"127.0.0.1:{port}"},
            "database": {"dsn_file": str(dsn_file)},
            "gatewayd": {"binary": str(gatewayd_binary())},
            "oidc": {"issuer": idp.issuer, "audience": AUDIENCE, "role_claim": ["groups"], "ca_file": str(idp.ca_file)},
            "role_mapping": ROLE_MAPPING,
        }))
        uvicorn_server = uvicorn.Server(uvicorn.Config(
            create_app(load_settings(config)), host="127.0.0.1", port=port, log_config=None, access_log=False,
            lifespan="on", ws="none", http="h11",
        ))
        thread = threading.Thread(target=uvicorn_server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 30
        while not uvicorn_server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the control plane did not start"
            time.sleep(0.05)
        cleanup.callback(thread.join, 30)
        cleanup.callback(setattr, uvicorn_server, "should_exit", True)
        stack = RealStack(idp, f"http://127.0.0.1:{port}", dsn, "")
        created = stack.call("POST", "/deployment-sets", "root", json={"name": SET_NAME})
        assert created.status_code == 201, created.text
        stack.set_id = created.json()["id"]
        draft_version = 0
        for generation in range(publishes):
            stack.publish(variant(generation + 1), generation, draft_version)
            draft_version += 1
        yield stack
```

Create `python/managed-console/tests/test_real_control_plane.py`:

```python
"""The console server against the real control plane (spec §18): PostgreSQL 17, the real
`gateway_control`, the real `gatewayd` validator and the fake IdP. Runs only when
ZAAF_MANAGED_REAL=1 (it needs PostgreSQL 17 and a gatewayd binary); with the flag set, a missing
dependency is a failure, never a skip."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("ZAAF_MANAGED_REAL") != "1", reason="set ZAAF_MANAGED_REAL=1 to run against the real control plane")

if os.environ.get("ZAAF_MANAGED_REAL") == "1":
    from fake_idp import CLIENT_ID, FakeIdp, SigningKey
    from fastapi.testclient import TestClient
    from pki import TestCa
    from real_stack import SET_NAME, PgServer, RealStack, postgres_17, real_stack

    from zaaf_console_managed.app import create_app
    from zaaf_console_managed.settings import parse_settings

ORIGIN = "https://console.example.com"


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture(scope="module")
def stack(pg: PgServer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealStack]:
    directory = tmp_path_factory.mktemp("real")
    idp = FakeIdp(TestCa(directory), SigningKey("rsa-1", "RS256"))
    try:
        with real_stack(directory, idp, pg=pg) as running:
            yield running
    finally:
        idp.stop()


def console_for(stack: RealStack, static_dir: Path, sub: str) -> TestClient:
    settings = parse_settings({
        "public_origin": ORIGIN, "control_plane": {"url": stack.url}, "static_dir": str(static_dir),
        "oidc": {"issuer": stack.idp.issuer, "client_id": CLIENT_ID, "ca_file": str(stack.idp.ca_file)},
    })
    client = TestClient(create_app(settings), base_url=ORIGIN)
    client.__enter__()
    login = client.get("/auth/login", follow_redirects=False)
    callback = stack.idp.authorize(login.headers["location"], sub=sub)
    assert client.get("/auth/callback", params=callback, follow_redirects=False).headers["location"] == "/"
    return client


@pytest.fixture
def as_user(stack: RealStack, static_dir: Path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def make(sub: str) -> TestClient:
        clients.append(console_for(stack, static_dir, sub))
        return clients[-1]

    yield make
    for client in clients:
        client.__exit__(None, None, None)


def test_a_viewer_reads_the_set_its_revisions_and_the_audit_trail(stack: RealStack, as_user: Any) -> None:
    client = as_user("vera")
    me = client.get("/api/managed/me").json()
    assert me["subject"] == "vera"  # the control plane saw the user's own token
    assert {"set_id": stack.set_id, "name": SET_NAME, "role": "viewer"} in me["set_roles"]

    sets = client.get("/api/managed/sets").json()["items"]
    assert [(s["name"], s["generation"]) for s in sets] == [(SET_NAME, 2)]
    assert client.get(f"/api/managed/sets/{stack.set_id}").json()["id"] == stack.set_id

    revisions = client.get(f"/api/managed/sets/{stack.set_id}/revisions")
    assert revisions.status_code == 200 and revisions.headers["etag"] == '"2"'
    assert [r["generation"] for r in revisions.json()["items"]] == [2, 1]
    paged = client.get(f"/api/managed/sets/{stack.set_id}/revisions?limit=1").json()
    assert len(paged["items"]) == 1 and paged["next_before"] == 2
    revision = client.get(f"/api/managed/sets/{stack.set_id}/revisions/1").json()
    assert revision["document"]["metadata"]["name"] == "variant-1" and revision["published_by"] == "pub"

    audit = client.get(f"/api/managed/audit?set_id={stack.set_id}&action=revision.publish").json()
    assert [row["actor"] for row in audit["items"]] == ["pub", "pub"] and all(row["result"] == "ok" for row in audit["items"])
    nodes = client.get(f"/api/managed/sets/{stack.set_id}/nodes").json()
    assert nodes["items"] == [] and nodes["desired"]["generation"] == 2


def test_the_control_planes_refusals_pass_through_and_keep_the_session(stack: RealStack, as_user: Any) -> None:
    client = as_user("nobody")
    assert client.get("/api/managed/sets").json() == {"items": []}
    denied = client.get("/api/managed/audit")  # a caller with no role anywhere: 403 (spec X14)
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
    assert denied.json()["request_id"] != denied.headers["x-console-request-id"]  # the control plane's own id is kept
    blocked = client.get(f"/api/managed/sets/{stack.set_id}/revisions")
    assert blocked.status_code == 403 and blocked.json()["code"] == "forbidden"
    assert client.get("/api/auth/session").status_code == 200
    assert client.get(f"/api/managed/sets/{stack.set_id}/revisions/99").json()["code"] == "forbidden"


def test_a_missing_revision_and_the_etag_come_from_the_control_plane(stack: RealStack, as_user: Any) -> None:
    client = as_user("vera")
    missing = client.get(f"/api/managed/sets/{stack.set_id}/revisions/99")
    assert missing.status_code == 404 and missing.json()["code"] == "revision_not_found"
    unknown_set = client.get("/api/managed/sets/00000000-0000-4000-8000-000000000000")
    assert unknown_set.status_code in (403, 404) and "code" in unknown_set.json()


def test_every_role_sees_the_same_read_surface(stack: RealStack, as_user: Any) -> None:
    for sub in ("vera", "ed", "pub", "adm", "root"):
        client = as_user(sub)
        for path in ("/me", "/sets", f"/sets/{stack.set_id}", f"/sets/{stack.set_id}/revisions", f"/sets/{stack.set_id}/revisions/2",
                     f"/sets/{stack.set_id}/nodes", "/audit"):
            response = client.get("/api/managed" + path)
            assert response.status_code == 200, (sub, path, response.text)
```

- [ ] **Step 3: Run them without the flag and with it**

Without `ZAAF_MANAGED_REAL=1` the file is skipped, so the normal run stays fast and needs no database:

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py)
```

Expected:

```text
4 skipped in <time>
```

With it, the whole stack starts (PostgreSQL 17, the real control plane, a real `gatewayd` for validation) and the four tests pass at once, because Tasks 1 to 6 already implement everything they exercise; a failure here is a defect in an earlier task, to be fixed there:

```bash
(cd python/managed-console && ZAAF_MANAGED_REAL=1 ZAAF_GATEWAYD="$PWD/../../target/release/gatewayd" PG_BIN="$(brew --prefix postgresql@17)/bin" .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py)
```

Expected:

```text
4 passed in <time>
```

- [ ] **Step 4: Document the server**

Patch `python/managed-console/README.md` (save as a file and apply with `git apply`, or make the same edit):

````diff
diff --git a/python/managed-console/README.md b/python/managed-console/README.md
index c282c8b..eae9b8c 100644
--- a/python/managed-console/README.md
+++ b/python/managed-console/README.md
@@ -1 +1,121 @@
 # ZAAF Gracia managed console server
+
+`zaaf-console-managed` is the browser-facing server of the managed console (U3-managed). It is a
+backend-for-frontend: it serves the built web console on one origin, signs administrators in with the
+organisation's OIDC identity provider, keeps their tokens in memory, sets an opaque session cookie and
+forwards a fixed allow-list of calls to the control plane (`gateway-control`) with the signed-in user's
+own access token. It has no database, no `gatewayd`, no credential of its own and writes no file.
+
+```text
+Browser (SPA, same origin)  ->  zaaf-console-managed  ->  gateway-control (Bearer, the user's token)
+        cookie + CSRF               OIDC code flow + PKCE          verifies the same token, RBAC, audit
+```
+
+The control plane is not exposed to browsers. Put the console server behind your TLS terminator, or give it
+a certificate (`listen.tls_cert_file`, `listen.tls_key_file`); a non-loopback listener without one exits 2.
+
+## Install
+
+Python 3.12 or newer. Every dependency is pinned with hashes in `requirements.lock`.
+
+```sh
+cd python/managed-console
+python3 -m venv .venv
+.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
+.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
+```
+
+Build the web console once (`cd apps/web-console && pnpm install --frozen-lockfile && pnpm build`); the
+server serves `apps/web-console/dist` unless `static_dir` says otherwise.
+
+## Run
+
+```sh
+.venv/bin/zaaf-console-managed serve --config /etc/zaaf-console-managed/console.json
+```
+
+Exit codes: 0 ok, 2 invalid config or arguments, 3 an unusable file, certificate or static directory.
+Logs are JSON lines on stderr with a fixed set of fields (`ts`, `level`, `event`, `request_id`,
+`upstream_request_id`, `method`, `route`, `status`, `duration_ms`, `subject`, `set_id`, `code`, `reason`);
+no token, cookie, authorization code, `state`, client secret or body can reach them. The access log is off.
+Health: `GET /health/live` and `GET /health/ready` (503 with `reasons` `idp_unavailable` and
+`control_plane_unreachable`); both answer on any `Host`.
+
+## Configuration
+
+One JSON file, read once. Unknown keys are rejected.
+
+| Key | Meaning |
+|---|---|
+| `listen.address` | Default `127.0.0.1:8480`. A non-loopback address needs `listen.tls_cert_file` and `listen.tls_key_file`. |
+| `public_origin` | Required. The origin users type (`https://console.example.com`); `https` unless the host is loopback. The only accepted `Host` and `Origin`; cookies and CSRF follow it, not the listener. |
+| `control_plane.url` | Required. An origin, `https` unless loopback; the only upstream the server calls. `control_plane.ca_file` optional. |
+| `oidc.issuer`, `oidc.client_id` | Required. The issuer must equal the control plane's `oidc.issuer`. |
+| `oidc.client_secret_file` | Optional, mode 0600 or 0400. Present: a confidential client (HTTP Basic at the token endpoint). Absent: a public client with PKCE only. |
+| `oidc.scopes` | Default `["openid"]`. Add what your IdP needs to put the control plane's audience and a refresh token into the access token (for example `offline_access`). |
+| `oidc.extra_authorize_params` | Extra authorization parameters, for example `{"audience": "gateway-control"}`. The parameters the server sets itself cannot be overridden. |
+| `oidc.ca_file`, `oidc.algorithms` | A private CA for the IdP; `RS256` and `ES256` by default. |
+| `session.absolute_seconds` (28800), `session.idle_seconds` (1800), `session.max_sessions` (1000) | Session limits. |
+| `static_dir` | The built SPA; `apps/web-console/dist` by default. |
+
+### Keycloak example
+
+Create a client `zaaf-console` in the realm that the control plane trusts: standard flow on, PKCE method
+`S256`, valid redirect URI `https://console.example.com/auth/callback`, valid post-logout redirect URI
+`https://console.example.com/`. Add an audience mapper so that access tokens carry `gateway-control` in `aud`
+(the control plane's `oidc.audience`) and the roles claim the control plane reads (its `oidc.role_claim`).
+
+```json
+{
+  "listen": {"address": "127.0.0.1:8480"},
+  "public_origin": "https://console.example.com",
+  "control_plane": {"url": "https://control.internal:8470", "ca_file": "/etc/zaaf-console-managed/internal-ca.pem"},
+  "oidc": {
+    "issuer": "https://keycloak.example.com/realms/zaaf",
+    "client_id": "zaaf-console",
+    "client_secret_file": "/etc/zaaf-console-managed/client-secret",
+    "scopes": ["openid", "offline_access"]
+  }
+}
+```
+
+## What the server does and refuses
+
+- **Sign-in.** Authorization code with PKCE (S256). A random `state`, `nonce` and verifier per attempt, single
+  use, 10 minutes, bound to the browser by a `__Host-zaaf_login` cookie (`HttpOnly; Secure; SameSite=Lax`).
+  The ID token is checked for signature, `iss`, `aud`, `azp`, `nonce`, `exp`, `iat` and `sub`. Every failure
+  redirects to `/signin?error=<fixed code>`; IdP text is never echoed. `return` is a same-origin path only.
+- **Session.** 256-bit id in `__Host-zaaf_session` (`HttpOnly; Secure; SameSite=Strict; Path=/`, no `Domain`;
+  a loopback `http` origin uses `zaaf_session` without `Secure`). In memory: a restart signs everyone out and
+  there is no sharing between instances (E9). The access token is refreshed 60 s before it ends, one refresh at
+  a time; a failed refresh ends the session.
+- **Mutations** need `X-ZAAF-Console: 1`, `X-CSRF-Token` equal to the token from `GET /api/auth/session`, an
+  `Origin` equal to `public_origin`, and no `Sec-Fetch-Site: cross-site`. CORS is never enabled; `OPTIONS` is 405.
+- **Forwarding** is an allow-list (`zaaf_console_managed/forward.py`): validated path and query parameters, the
+  user's own `Authorization`, the browser's `If-Match` and JSON body, no redirects, 4 MiB in and 8 MiB out,
+  timeouts, 6 calls in flight per session and 64 in total. Everything else is 404.
+- **Headers.** `X-Content-Type-Options`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, HSTS on https,
+  `Cache-Control: no-store` on `/api/*`, `/auth/*`, `/health/*` and the SPA shell, and the CSP
+  `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self';
+  connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`.
+
+## Risks to know about
+
+- **R1** A compromised console server exposes the tokens of live sessions. It has no database, no `gatewayd` and
+  needs no writable filesystem: run it read-only, as an unprivileged user, with short sessions.
+- **R2** A user's access token also works directly against the control plane, so anything the console server
+  adds on top of the control plane's own RBAC (such as the step-up of U3m-c) does not stop a token thief. Keep
+  access-token lifetimes short at the IdP. The control plane still enforces roles and audits every action.
+- **R4** IdPs differ (audience, refresh tokens, `auth_time`, `max_age`, end-session). Without a refresh token a
+  session lasts as long as the access token. Sign-ins and sign-outs are in the IdP's log, not in the control
+  plane's audit log.
+
+## Tests
+
+```sh
+.venv/bin/python -W error -m pytest -q                          # unit and integration, fake IdP and fake control plane
+# against the real control plane: PostgreSQL 17 (initdb), a gatewayd binary, the control plane's requirements
+.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r ../control-plane/requirements.lock
+.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../control-plane
+ZAAF_MANAGED_REAL=1 ZAAF_GATEWAYD=../../target/release/gatewayd PG_BIN=/opt/homebrew/bin .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py
+```
````

- [ ] **Step 5: Run the whole suite**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
224 passed, 4 skipped in <time>
```

- [ ] **Step 6: Commit**

```bash
git add python/managed-console/README.md \
  python/managed-console/tests/fake_idp.py \
  python/managed-console/tests/real_stack.py \
  python/managed-console/tests/test_real_control_plane.py && git commit -m "test(console-managed): run the console server against the real control plane; document it"
```

---

### Task 8: SPA foundation: types, API client, errors, roles, untrusted text, discovery

Spec §5.4, §7, §16, §17.4, D19, D21. The pure layer every managed page stands on: the response types read from the control plane, `createManagedHttpApi` (deadlines, ETag and `Date` handling, the console server's problem shape), the problem-code copy (an unknown code gets a neutral sentence plus code and request id, the server's `title` is never relied on), the role order and capability table, the untrusted-text component (control and bidirectional characters replaced with U+FFFD, 512 characters with an expander, text children only) with key-name masking, and mode discovery. English strings live in `src/i18n/managed.ts`, merged into `strings`.

**Files:**
- Create: `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/managed/Managed.module.css`, `apps/web-console/src/managed/ManagedApi.test.ts`, `apps/web-console/src/managed/ManagedApi.ts`, `apps/web-console/src/managed/discovery.test.ts`, `apps/web-console/src/managed/discovery.ts`, `apps/web-console/src/managed/managedErrors.test.ts`, `apps/web-console/src/managed/managedErrors.ts`, `apps/web-console/src/managed/roles.test.ts`, `apps/web-console/src/managed/roles.ts`, `apps/web-console/src/managed/types.ts`, `apps/web-console/src/managed/untrusted.test.tsx`, `apps/web-console/src/managed/untrusted.tsx`
- Modify: `apps/web-console/src/i18n/strings.ts`

**Interfaces:**
- Consumes: `src/api/client.ts` (`ApiError(status, code, title, body)`), `src/i18n/strings.ts`, `src/ui/Badge` (`BadgeTone`), existing design tokens.
- Produces:
  - `managed/types.ts`: `ManagedRole`, `ManagedSession`, `Me`, `SetSummary`, `Page<T>`, `RevisionSummary`, `Revision`, `RolloutState`, `RolloutMode`, `RolloutSummary`, `RolloutDetail`, `CohortEntry`, `NodeError`, `RolloutPolicy`, `FleetNode`, `NodesResponse`, `AuditItem`, `AuditQuery`, `AuditResult`.
  - `managed/ManagedApi.ts`: `ManagedApi` (`getSession`, `logout(csrf) -> string | null`, `getMe`, `listSets`, `getSet`, `listRevisions(setId, paging?)`, `getRevision`, `listRollouts`, `getRollout -> RolloutRead{rollout, etag, serverNow}`, `getPolicy`, `listNodes(setId, {after, limit})`, `listAudit(query)`), `createManagedHttpApi(fetchImpl?) -> ManagedApi`, `READ_TIMEOUT_MS = 10_000`.
  - `managed/managedErrors.ts`: `problemText(code, requiredRole)`, `describeProblem(error) -> ProblemView`, `isSessionEnded(error)`, `isUnreachable(error)`. `managed/roles.ts`: `ROLE_ORDER`, `canAtLeast(role, required)`, `CAPABILITY_ROLE`, `allowed(role, capability)`. `managed/untrusted.tsx`: `cleanText(value)`, `UntrustedText({value, code?})`, `maskSecrets(value, key?)`, `MASKED`, `MAX_UNTRUSTED = 512`. `managed/discovery.ts`: `discoverMode(fetchImpl?) -> {mode: 'managed' | 'local' | 'example' | 'unreachable', ...}`, `basenameFor(pathname)`, `setNameOf(basename)`.
  - `i18n/managed.ts`: `managedStrings` (also `strings.managed`); `managed/Managed.module.css` (the layout classes the managed pages share).

- [ ] **Step 1: Install the web console's dependencies**

The lockfile is unchanged: this task adds no dependency.

```bash
(cd apps/web-console && pnpm install --frozen-lockfile)
```

Expected:

```text
✓ Lockfile passes supply-chain policies (verified 3d ago)
Lockfile is up to date, resolution step is skipped
Progress: resolved 238, reused 238, downloaded 0, added 223
Packages: +263
++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++
Progress: resolved 263, reused 263, downloaded 0, added 263, done
dependencies:
+ ajv 8.20.0
+ lucide-react 1.82.0
+ react 19.3.1
+ react-aria-components 1.22.1
+ react-dom 19.3.1
+ react-router 8.5.3
devDependencies:
+ @axe-core/playwright 4.14.1
+ @eslint/js 10.0.1
+ @playwright/test 1.65.1
+ @testing-library/dom 10.4.2
+ @testing-library/jest-dom 8.0.0
+ @testing-library/react 16.3.3
+ @testing-library/user-event 14.6.13
+ @types/node 24.19.5
+ @types/react 19.3.3
+ @types/react-dom 19.3.0
+ @vitejs/plugin-react 6.3.0
+ eslint 10.16.0
+ eslint-plugin-react-hooks 7.1.1
+ globals 17.14.0
+ jsdom 31.0.1
+ json-schema-to-typescript 16.0.0
+ typescript 6.0.3
+ typescript-eslint 8.74.0
+ vite 8.4.0
+ vitest 5.1.2
Done in <time> using pnpm v12.14.0
```

- [ ] **Step 2: Write the failing tests**

Create `apps/web-console/src/managed/ManagedApi.test.ts`:

```ts
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer, TimedOut } from '../api/client';
import { createManagedHttpApi, READ_TIMEOUT_MS } from './ManagedApi';

const json = (body: unknown, init: ResponseInit = {}, type = 'application/json') =>
  new Response(JSON.stringify(body), { status: 200, ...init, headers: { 'content-type': type, ...(init.headers as Record<string, string>) } });

function recorder(answer: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: { url: string; init: RequestInit }[] = [];
  const fetchImpl = (async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return answer(url, init);
  }) as unknown as typeof fetch;
  return { calls, api: createManagedHttpApi(fetchImpl) };
}

afterEach(() => vi.useRealTimers());

describe('createManagedHttpApi', () => {
  it('calls the allow-listed paths with same-origin credentials and no custom headers on reads', async () => {
    const { api, calls } = recorder(() => json({ items: [], next_before: null }));
    await api.getSession();
    await api.getMe();
    await api.listSets();
    await api.getSet('a b');
    await api.listRevisions('S', { before: 9, limit: 50 });
    await api.getRevision('S', 3);
    await api.listRollouts('S');
    await api.getRollout('S', 'R');
    await api.getPolicy('S');
    await api.listNodes('S', { after: 'n1', limit: 100 });
    await api.listAudit({ set_id: 'S', action: 'revision.publish', before: 7, limit: 50 });
    expect(calls.map((c) => c.url)).toEqual([
      '/api/auth/session',
      '/api/managed/me',
      '/api/managed/sets',
      '/api/managed/sets/a%20b',
      '/api/managed/sets/S/revisions?before=9&limit=50',
      '/api/managed/sets/S/revisions/3',
      '/api/managed/sets/S/rollouts',
      '/api/managed/sets/S/rollouts/R',
      '/api/managed/sets/S/policy',
      '/api/managed/sets/S/nodes?after=n1&limit=100',
      '/api/managed/audit?set_id=S&action=revision.publish&before=7&limit=50',
    ]);
    for (const call of calls) {
      expect(call.init.credentials).toBe('same-origin');
      expect(call.init.method).toBe('GET');
      expect(call.init.headers).toEqual({});
    }
  });

  it('reads the ETag and the Date header of a rollout', async () => {
    const { api } = recorder(() => json({ id: 'R', version: 4 }, { headers: { etag: '"4"', date: 'Tue, 15 Dec 2026 10:00:00 GMT' } }));
    const read = await api.getRollout('S', 'R');
    expect(read.etag).toBe('"4"');
    expect(read.serverNow).toBe(Date.UTC(2026, 11, 15, 10, 0, 0));
    expect(read.rollout.id).toBe('R');
  });

  it('logs out with the CSRF token and the console marker, and returns the logout URL', async () => {
    const { api, calls } = recorder(() => json({ logout_url: 'https://idp.example/logout?x=1' }));
    expect(await api.logout('tok')).toBe('https://idp.example/logout?x=1');
    expect(calls[0]!.init.method).toBe('POST');
    expect(calls[0]!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'tok' });
    const none = recorder(() => json({}));
    expect(await none.api.logout('tok')).toBeNull();
  });

  it('maps problem+json to ApiError with the code, status and body', async () => {
    const { api } = recorder(() =>
      json({ code: 'forbidden', required_role: 'admin', request_id: 'r1' }, { status: 403 }, 'application/problem+json'),
    );
    await expect(api.getPolicy('S')).rejects.toMatchObject({ status: 403, code: 'forbidden', body: { required_role: 'admin', request_id: 'r1' } });
  });

  it('maps a non-JSON 5xx to http_error and any other non-JSON answer to BackendUnavailable', async () => {
    const down = recorder(() => new Response('<html>bad gateway</html>', { status: 502, headers: { 'content-type': 'text/html' } }));
    await expect(down.api.getMe()).rejects.toMatchObject({ status: 502, code: 'http_error' });
    const page = recorder(() => new Response('<html></html>', { status: 200, headers: { 'content-type': 'text/html' } }));
    await expect(page.api.getMe()).rejects.toMatchObject({ name: 'BackendUnavailable' });
  });

  it('reports a failed fetch and a broken body as no answer', async () => {
    const refused = createManagedHttpApi((() => Promise.reject(new TypeError('refused'))) as unknown as typeof fetch);
    await expect(refused.getMe()).rejects.toBeInstanceOf(NoAnswer);
    const broken = recorder(() => new Response('{"a":', { status: 200, headers: { 'content-type': 'application/json' } }));
    await expect(broken.api.getMe()).rejects.toBeInstanceOf(NoAnswer);
  });

  it('gives up after the read deadline and aborts the fetch', async () => {
    vi.useFakeTimers();
    let signal: AbortSignal | undefined;
    const { api } = recorder((_url, init) => {
      signal = init.signal as AbortSignal;
      return new Promise<Response>(() => undefined);
    });
    const pending = api.getMe();
    const assertion = expect(pending).rejects.toBeInstanceOf(TimedOut);
    await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS + 1);
    await assertion;
    expect(signal?.aborted).toBe(true);
  });

  it('keeps a 401 an ApiError so the guard can end the session', async () => {
    const { api } = recorder(() => json({ code: 'session_expired' }, { status: 401 }, 'application/problem+json'));
    const error = await api.getMe().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(401);
  });
});
```

Create `apps/web-console/src/managed/discovery.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { basenameFor, discoverMode, setNameOf } from './discovery';

const answer = (body: string, status: number, type: string) => (async () => new Response(body, { status, headers: { 'content-type': type } })) as unknown as typeof fetch;

describe('discoverMode', () => {
  it('recognises the managed console server by a 401 with mode managed or a 200 with a csrf token', async () => {
    expect(await discoverMode(answer('{"mode":"managed","login_url":"/auth/login"}', 401, 'application/problem+json'))).toEqual({ mode: 'managed' });
    expect(await discoverMode(answer('{"csrf_token":"t","subject":"s"}', 200, 'application/json'))).toEqual({ mode: 'managed' });
  });

  it('recognises the local console and example mode', async () => {
    expect(await discoverMode(answer('{"user":"admin"}', 200, 'application/json'))).toEqual({ mode: 'local' });
    expect(await discoverMode(answer('{"code":"unauthenticated"}', 401, 'application/problem+json'))).toEqual({ mode: 'local' });
    expect(await discoverMode(answer('<html></html>', 200, 'text/html'))).toEqual({ mode: 'example' });
  });

  it('never falls back to example mode when nothing answers or the server fails', async () => {
    expect(await discoverMode((() => Promise.reject(new TypeError('x'))) as unknown as typeof fetch)).toEqual({ mode: 'unreachable' });
    expect(await discoverMode(answer('oops', 502, 'text/html'))).toEqual({ mode: 'unreachable' });
    expect(await discoverMode(answer('{"a":', 200, 'application/json'))).toEqual({ mode: 'unreachable' });
  });
});

describe('set basename', () => {
  it('is /sets/<name> inside a set and empty elsewhere', () => {
    expect(basenameFor('/sets/payments/configuration/rollouts')).toBe('/sets/payments');
    expect(basenameFor('/sets/payments')).toBe('/sets/payments');
    expect(basenameFor('/sets/pay%20x/')).toBe('/sets/pay%20x');
    expect(basenameFor('/')).toBe('');
    expect(basenameFor('/settings')).toBe('');
    expect(basenameFor('/sets')).toBe('');
  });

  it('decodes the set name', () => {
    expect(setNameOf('/sets/payments')).toBe('payments');
    expect(setNameOf('/sets/a%20b')).toBe('a b');
    expect(setNameOf('/sets/%E0%A4%A')).toBeNull();
    expect(setNameOf('')).toBeNull();
  });
});
```

Create `apps/web-console/src/managed/managedErrors.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { ApiError, NoAnswer, TimedOut } from '../api/client';
import { describeProblem, isSessionEnded, isUnreachable, problemText } from './managedErrors';

const problem = (status: number, code: string, extra: Record<string, unknown> = {}) =>
  new ApiError(status, code, 'server title', { code, request_id: 'req-1', ...extra });

describe('describeProblem', () => {
  it('uses our own sentence, never the server title, and carries the request id', () => {
    const view = describeProblem(problem(404, 'revision_not_found'));
    expect(view).toMatchObject({ code: 'revision_not_found', text: 'That revision does not exist.', requestId: 'req-1', status: 404 });
    expect(view.text).not.toContain('server title');
  });

  it('shows the role a 403 needs', () => {
    const view = describeProblem(problem(403, 'forbidden', { required_role: 'publisher' }));
    expect(view.text).toBe('Your role does not allow this. It needs the publisher role.');
    expect(view.requiredRole).toBe('publisher');
  });

  it('names an unknown code neutrally and cleans hostile text', () => {
    expect(problemText('weird_code')).toBe('The request failed (code weird_code).');
    expect(describeProblem(problem(500, 'bad‮code')).code).toBe('bad�code');
  });

  it('describes a missing answer and an unexpected error', () => {
    expect(describeProblem(new TimedOut()).code).toBe('no_answer');
    expect(describeProblem(new Error('boom')).code).toBe('unexpected');
  });
});

describe('classification', () => {
  it('ends the session only for a 401', () => {
    expect(isSessionEnded(problem(401, 'session_expired'))).toBe(true);
    expect(isSessionEnded(problem(403, 'forbidden'))).toBe(false);
    expect(isSessionEnded(new NoAnswer())).toBe(false);
  });

  it('treats an unreachable control plane and a missing answer as stale data', () => {
    expect(isUnreachable(problem(502, 'control_plane_unreachable'))).toBe(true);
    expect(isUnreachable(problem(504, 'control_plane_timeout'))).toBe(true);
    expect(isUnreachable(new NoAnswer())).toBe(true);
    expect(isUnreachable(problem(404, 'not_found'))).toBe(false);
  });
});
```

Create `apps/web-console/src/managed/roles.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { allowed, canAtLeast, CAPABILITY_ROLE, type Capability } from './roles';
import type { ManagedRole } from './types';

const ROLES: (ManagedRole | null)[] = [null, 'viewer', 'editor', 'publisher', 'admin'];

/** Section 7 of the spec, row by row: the lowest role that may do each thing. */
const MATRIX: Record<Capability, ManagedRole> = {
  readDraft: 'editor',
  editDraft: 'editor',
  publish: 'publisher',
  haltRollout: 'publisher',
  skipCanary: 'admin',
  rollback: 'admin',
  forcePromote: 'admin',
  editPolicy: 'admin',
};

describe('role gates', () => {
  it('has the lowest role of section 7 for every capability', () => {
    expect(CAPABILITY_ROLE).toEqual(MATRIX);
  });

  it.each(Object.entries(MATRIX) as [Capability, ManagedRole][])('%s needs %s and everything above', (capability, lowest) => {
    for (const role of ROLES) {
      const expected = role !== null && ['viewer', 'editor', 'publisher', 'admin'].indexOf(role) >= ['viewer', 'editor', 'publisher', 'admin'].indexOf(lowest);
      expect(allowed(role, capability)).toBe(expected);
    }
  });

  it('never lets a missing role through', () => {
    expect(canAtLeast(null, 'viewer')).toBe(false);
    expect(canAtLeast(undefined, 'viewer')).toBe(false);
    expect(canAtLeast('viewer', 'viewer')).toBe(true);
  });
});
```

Create `apps/web-console/src/managed/untrusted.test.tsx`:

```tsx
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { cleanText, MASKED, maskSecrets, MAX_UNTRUSTED, UntrustedText } from './untrusted';

describe('cleanText', () => {
  it('replaces controls and bidirectional overrides and keeps newlines and tabs', () => {
    expect(cleanText('a\u0000b\u001bc‮d⁦e‏f')).toBe('a�b�c�d�e�f');
    expect(cleanText('a\nb\tc')).toBe('a\nb\tc');
    expect(cleanText(null)).toBe('');
  });
});

describe('UntrustedText', () => {
  it('renders markup, javascript: strings and RTL text as plain text, never as elements or links', () => {
    const hostile = '<img src=x onerror="window.pwned=1"> javascript:alert(1) ‮gnp.exe';
    const { container } = render(<UntrustedText value={hostile} />);
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('a')).toBeNull();
    expect(container.textContent).toBe(cleanText(hostile));
    expect((window as unknown as { pwned?: number }).pwned).toBeUndefined();
  });

  it('cuts a very long value at 512 characters and expands on request', async () => {
    const long = 'x'.repeat(MAX_UNTRUSTED + 100);
    render(<UntrustedText value={long} />);
    expect(screen.getByText(`${'x'.repeat(MAX_UNTRUSTED)}…`)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Show all' }));
    expect(screen.getByText(long)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Show less' }));
    expect(screen.getByRole('button', { name: 'Show all' })).toHaveAttribute('aria-expanded', 'false');
  });

  it('can render as code, and a short value has no expander', () => {
    const { container } = render(<UntrustedText value="1.4.2" code />);
    expect(container.querySelector('code')?.textContent).toBe('1.4.2');
    expect(screen.queryByRole('button')).toBeNull();
  });
});

describe('maskSecrets', () => {
  it('masks values under secret-looking keys at any depth, case-insensitively, and copies the rest', () => {
    const input = {
      name: 'a',
      Password: 'p',
      nested: { api_key: 'k', apiKey: 'k2', list: [{ Authorization: 'Bearer x', ok: 1 }], tokenTtl: 5 },
      plain: [1, 'two'],
      nothing: null,
    };
    expect(maskSecrets(input)).toEqual({
      name: 'a',
      Password: MASKED,
      nested: { api_key: MASKED, apiKey: MASKED, list: [{ Authorization: MASKED, ok: 1 }], tokenTtl: MASKED },
      plain: [1, 'two'],
      nothing: null,
    });
    expect(input.Password).toBe('p');
  });
});
```

- [ ] **Step 3: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/managed src/i18n)
```

Expected:

```text
 ❯ src/managed/discovery.test.ts (0 test)
 ❯ src/managed/ManagedApi.test.ts (0 test)
 ❯ src/managed/roles.test.ts (0 test)
 ❯ src/managed/managedErrors.test.ts (0 test)
 ❯ src/managed/untrusted.test.tsx (0 test)
 FAIL  src/managed/ManagedApi.test.ts [ src/managed/ManagedApi.test.ts ]
...
 Test Files  5 failed (5)
      Tests  no tests
```

- [ ] **Step 4: Implement**

Create `apps/web-console/src/i18n/managed.ts`:

```ts
/**
 * Copy of the managed console (English only; spec section 16). Merged into `strings` as `strings.managed`,
 * the same way `gatewaysMenu.ts` is, so a later translation touches no component.
 * Words: Publish, Roll back, Halt, Promote, Rollout, Deployment set, Generation, Node. Never Apply or Runtime.
 */
export const managedStrings = {
  untrusted: { showMore: 'Show all', showLess: 'Show less' },

  roles: {
    viewer: 'Viewer',
    editor: 'Editor',
    publisher: 'Publisher',
    admin: 'Admin',
    none: 'No role',
    globalAdmin: 'Global admin',
    /** "Requires publisher role. Your role on this set: editor." */
    requires: (required: string, current: string) => `Requires ${required} role. Your role on this set: ${current}.`,
    requiresGlobalAdmin: 'Requires the global admin role.',
  },

  problems: {
    unauthenticated: 'You are not signed in.',
    session_expired: 'Your session ended. Sign in again.',
    forbidden: (required: string | null) =>
      required ? `Your role does not allow this. It needs the ${required} role.` : 'Your role does not allow this.',
    not_found: 'That does not exist, or you cannot see it.',
    deployment_set_not_found: 'That deployment set does not exist, or you cannot see it.',
    revision_not_found: 'That revision does not exist.',
    rollout_not_found: 'That rollout does not exist.',
    request_invalid: 'The control plane refused the request as invalid.',
    control_plane_unreachable: 'The control plane is not reachable.',
    control_plane_timeout: 'The control plane did not answer in time.',
    control_plane_bad_response: 'The control plane sent an answer the console cannot read.',
    console_busy: 'The console is busy. Try again in a moment.',
    idp_unavailable: 'Your identity provider is not reachable. You stay signed in until your access expires.',
    database_unavailable: 'The control plane database is not available.',
    internal: 'The control plane failed on its own. Try again.',
    unknown: (code: string) => `The request failed (code ${code}).`,
    requestId: 'Request id',
    tryAgain: 'Try again',
    noAnswer: 'The console server did not answer.',
  },
} as const;
```

Patch `apps/web-console/src/i18n/strings.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/strings.ts b/apps/web-console/src/i18n/strings.ts
index 1ba81e7..ab3d3b1 100644
--- a/apps/web-console/src/i18n/strings.ts
+++ b/apps/web-console/src/i18n/strings.ts
@@ -3,6 +3,7 @@
  * later without touching components. Strings marked VERBATIM come from the spec/design docs.
  */
 import { gatewaysMenu } from './gatewaysMenu';
+import { managedStrings } from './managed';
 
 /** `new` is part of the console's own create URLs (see src/paths.ts). */
 const RESERVED_ID = 'The ID "new" is reserved by the console. Choose another ID.';
@@ -845,6 +846,7 @@ export const strings = {
   },
 
   gatewaysMenu,
+  managed: managedStrings,
 
   notFound: 'Page not found.',
 } as const;
```

Create `apps/web-console/src/managed/Managed.module.css`:

```css
/* Shared by the managed pages. Colours, spacing and radii come from tokens.css. */
.linkButton {
  background: none;
  border: 0;
  padding: 0;
  color: var(--color-primary);
  text-decoration: underline;
  cursor: pointer;
  font: inherit;
  min-height: 24px;
}
.stack {
  display: grid;
  gap: var(--space-4);
}
.row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-3);
}
.muted {
  color: var(--color-muted);
  font-size: 14px;
}
.banner {
  display: flex;
  align-items: flex-start;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border-radius: var(--radius-control);
  background: var(--color-warning-tint);
  color: var(--color-warning);
  margin-bottom: var(--space-4);
}
.problem {
  padding: var(--space-4);
  border-radius: var(--radius-control);
  background: var(--color-danger-tint);
  color: var(--color-danger);
}
.problem p {
  margin: 0 0 var(--space-2);
}
.region {
  overflow-x: auto;
  max-width: 100%;
}
.region:focus-visible {
  outline: 2px solid var(--color-primary);
  outline-offset: 2px;
}
.table {
  width: 100%;
  border-collapse: collapse;
  font-size: 14px;
}
.table caption {
  text-align: left;
  font-weight: 600;
  padding-bottom: var(--space-2);
}
.table th,
.table td {
  text-align: left;
  padding: var(--space-2) var(--space-3);
  border-bottom: 1px solid var(--color-border);
  vertical-align: top;
}
.table th {
  white-space: nowrap;
  color: var(--color-muted);
  font-weight: 600;
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 13px;
}
.disabledReason {
  display: block;
  color: var(--color-muted);
  font-size: 13px;
}
.disabledLink {
  opacity: 0.7;
  cursor: not-allowed;
}
.strip {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  list-style: none;
  padding: 0;
  margin: 0;
}
.strip li {
  padding: var(--space-1) var(--space-3);
  border-radius: var(--radius-pill);
  background: var(--color-surface-subtle);
}
.strip [aria-current='step'] {
  background: var(--color-selection);
  font-weight: 600;
}
.threeCols {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-4);
}
@media (max-width: 767px) {
  .threeCols {
    grid-template-columns: minmax(0, 1fr);
  }
}
.bar {
  display: flex;
  height: 12px;
  border-radius: var(--radius-pill);
  overflow: hidden;
  background: var(--color-surface-subtle);
}
.barOn {
  background: var(--color-success);
}
.barBase {
  background: var(--color-primary);
}
.barOther {
  background: var(--color-warning);
}
.field {
  display: grid;
  gap: var(--space-1);
}
```

Create `apps/web-console/src/managed/ManagedApi.ts`:

```ts
import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { strings } from '../i18n/strings';
import type {
  AuditItem,
  AuditQuery,
  FleetNode,
  ManagedSession,
  Me,
  NodesResponse,
  Page,
  Revision,
  RevisionSummary,
  RolloutDetail,
  RolloutPolicy,
  RolloutSummary,
  SetSummary,
} from './types';

/** Reads get 10 s, as the console server's own deadline (writes, 20 s, arrive with U3m-b). */
export const READ_TIMEOUT_MS = 10_000;

export interface Paging {
  before?: number;
  limit?: number;
}

/** A rollout read with what the page needs besides the body: the ETag value and the server's clock. */
export interface RolloutRead {
  rollout: RolloutDetail;
  etag: string | null;
  /** The response's `Date` header in epoch ms, to absorb clock skew in the soak countdown; null when absent. */
  serverNow: number | null;
}

/** Everything the managed pages ask the console server for. Tests pass a fake implementation. */
export interface ManagedApi {
  getSession(): Promise<ManagedSession>;
  /** Ends the session; resolves with the identity provider's logout URL when it gave one. */
  logout(csrfToken: string): Promise<string | null>;
  getMe(): Promise<Me>;
  listSets(): Promise<{ items: SetSummary[] }>;
  getSet(setId: string): Promise<SetSummary>;
  listRevisions(setId: string, paging?: Paging): Promise<Page<RevisionSummary>>;
  getRevision(setId: string, generation: number): Promise<Revision>;
  listRollouts(setId: string, paging?: Paging): Promise<Page<RolloutSummary>>;
  getRollout(setId: string, rolloutId: string): Promise<RolloutRead>;
  getPolicy(setId: string): Promise<RolloutPolicy>;
  listNodes(setId: string, paging?: { after?: string; limit?: number }): Promise<NodesResponse>;
  listAudit(query?: AuditQuery): Promise<Page<AuditItem>>;
}

const JSON_TYPE = /^application\/(problem\+)?json\b/i;

type Fetch = typeof fetch;

const query = (params: Record<string, string | number | undefined>) => {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== '') search.set(key, String(value));
  // Not `params.size`: older browsers lack it.
  const text = search.toString();
  return text ? `?${text}` : '';
};

const seg = encodeURIComponent;

export type { FleetNode };

export function createManagedHttpApi(fetchImpl: Fetch = (...args) => fetch(...args)): ManagedApi {
  async function exchange(method: string, path: string, headers: Record<string, string>, signal: AbortSignal): Promise<Response> {
    try {
      return await fetchImpl(path, {
        method,
        credentials: 'same-origin',
        headers: { ...(method === 'GET' ? {} : { 'X-ZAAF-Console': '1' }), ...headers },
        signal,
      });
    } catch {
      throw new NoAnswer();
    }
  }

  /** One request with a deadline over the whole exchange; on the deadline the fetch is aborted. */
  async function call(method: string, path: string, headers: Record<string, string> = {}): Promise<{ data: unknown; response: Response }> {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new TimedOut());
      }, READ_TIMEOUT_MS);
    });
    try {
      return await Promise.race([read(method, path, headers, controller.signal), deadline]);
    } finally {
      clearTimeout(timer);
    }
  }

  async function read(method: string, path: string, headers: Record<string, string>, signal: AbortSignal) {
    const response = await exchange(method, path, headers, signal);
    if (response.status === 204) return { data: undefined, response };
    const retryAfter = /^\s*\d+\s*$/.test(response.headers.get('retry-after') ?? '') ? Number(response.headers.get('retry-after')) : null;
    if (!JSON_TYPE.test(response.headers.get('content-type') ?? '')) {
      if (response.status >= 500) throw new ApiError(response.status, 'http_error', strings.api.httpError(response.status), {}, retryAfter);
      throw new BackendUnavailable();
    }
    let data: Record<string, unknown>;
    try {
      data = (await response.json()) as Record<string, unknown>;
    } catch {
      throw new NoAnswer();
    }
    if (!response.ok) {
      throw new ApiError(response.status, String(data.code ?? 'http_error'), String(data.title ?? strings.api.httpError(response.status)), data, retryAfter);
    }
    return { data, response };
  }

  const get = async <T>(path: string): Promise<T> => (await call('GET', path)).data as T;
  const managed = (path: string) => `/api/managed${path}`;
  const set = (id: string) => managed(`/sets/${seg(id)}`);

  return {
    getSession: () => get<ManagedSession>('/api/auth/session'),
    logout: async (csrfToken) => {
      const { data } = await call('POST', '/api/auth/logout', { 'X-CSRF-Token': csrfToken });
      const url = (data as { logout_url?: unknown } | undefined)?.logout_url;
      return typeof url === 'string' ? url : null;
    },
    getMe: () => get<Me>(managed('/me')),
    listSets: () => get<{ items: SetSummary[] }>(managed('/sets')),
    getSet: (id) => get<SetSummary>(set(id)),
    listRevisions: (id, paging = {}) => get<Page<RevisionSummary>>(`${set(id)}/revisions${query({ ...paging })}`),
    getRevision: (id, generation) => get<Revision>(`${set(id)}/revisions/${seg(String(generation))}`),
    listRollouts: (id, paging = {}) => get<Page<RolloutSummary>>(`${set(id)}/rollouts${query({ ...paging })}`),
    getRollout: async (id, rolloutId) => {
      const { data, response } = await call('GET', `${set(id)}/rollouts/${seg(rolloutId)}`);
      const date = Date.parse(response.headers.get('date') ?? '');
      return { rollout: data as RolloutDetail, etag: response.headers.get('etag'), serverNow: Number.isNaN(date) ? null : date };
    },
    getPolicy: (id) => get<RolloutPolicy>(`${set(id)}/policy`),
    listNodes: (id, paging = {}) => get<NodesResponse>(`${set(id)}/nodes${query({ ...paging })}`),
    listAudit: (q = {}) => get<Page<AuditItem>>(managed(`/audit${query({ ...q })}`)),
  };
}
```

Create `apps/web-console/src/managed/discovery.ts`:

```ts
/**
 * Which console is behind this origin? The managed console server answers `GET /api/auth/session` with
 * 200 and a `csrf_token`, or with 401 and `mode: "managed"`. Anything else is the local console or, with no
 * JSON answer at all (`pnpm dev` alone), example mode. A network failure is reported as `unreachable`
 * so the page can offer Try again instead of silently falling back to example mode.
 */
export type Discovered = { mode: 'managed' | 'local' | 'example' | 'unreachable' };

export async function discoverMode(fetchImpl: typeof fetch = (...args) => fetch(...args)): Promise<Discovered> {
  let response: Response;
  try {
    response = await fetchImpl('/api/auth/session', { credentials: 'same-origin', headers: { Accept: 'application/json' } });
  } catch {
    return { mode: 'unreachable' };
  }
  if (!/^application\/(problem\+)?json\b/i.test(response.headers.get('content-type') ?? '')) {
    return { mode: response.status >= 500 ? 'unreachable' : 'example' };
  }
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    return { mode: 'unreachable' };
  }
  const record = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};
  if (record.mode === 'managed' || typeof record.csrf_token === 'string') return { mode: 'managed' };
  return { mode: 'local' };
}

/** `/sets/<name>/...` is a deployment set's console; the router's basename is `/sets/<name>`. */
export function basenameFor(pathname: string): string {
  const match = /^\/sets\/([^/]+)(?:\/|$)/.exec(pathname);
  return match ? `/sets/${match[1]}` : '';
}

/** The set name in a basename, decoded; null at the root. */
export function setNameOf(basename: string): string | null {
  const match = /^\/sets\/([^/]+)$/.exec(basename);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]!);
  } catch {
    return null;
  }
}
```

Create `apps/web-console/src/managed/managedErrors.ts`:

```ts
import { ApiError, NoAnswer } from '../api/client';
import { managedStrings } from '../i18n/managed';
import { cleanText } from './untrusted';

const p = managedStrings.problems;

export interface ProblemView {
  code: string;
  /** Our own sentence for the code; a server `title` is never relied on. */
  text: string;
  requestId: string | null;
  status: number | null;
  requiredRole: string | null;
}

const requiredRoleOf = (body: Record<string, unknown>) =>
  typeof body.required_role === 'string' ? cleanText(body.required_role) : null;

const requestIdOf = (body: Record<string, unknown>) =>
  typeof body.request_id === 'string' ? cleanText(body.request_id) : null;

/** Copy for a problem code; an unknown code gets a neutral sentence that names the code. */
export function problemText(code: string, requiredRole: string | null = null): string {
  switch (code) {
    case 'forbidden':
      return p.forbidden(requiredRole);
    case 'unauthenticated':
    case 'session_expired':
    case 'not_found':
    case 'deployment_set_not_found':
    case 'revision_not_found':
    case 'rollout_not_found':
    case 'request_invalid':
    case 'control_plane_unreachable':
    case 'control_plane_timeout':
    case 'control_plane_bad_response':
    case 'console_busy':
    case 'idp_unavailable':
    case 'database_unavailable':
    case 'internal':
      return p[code];
    default:
      return p.unknown(cleanText(code));
  }
}

/** What an error card shows: our text, the code and the request id (the same id the audit view lists). */
export function describeProblem(error: unknown): ProblemView {
  if (error instanceof ApiError) {
    const requiredRole = requiredRoleOf(error.body);
    return {
      code: cleanText(error.code),
      text: problemText(error.code, requiredRole),
      requestId: requestIdOf(error.body),
      status: error.status,
      requiredRole,
    };
  }
  if (error instanceof NoAnswer) {
    return { code: 'no_answer', text: p.noAnswer, requestId: null, status: null, requiredRole: null };
  }
  return { code: 'unexpected', text: p.unknown('unexpected'), requestId: null, status: null, requiredRole: null };
}

/** The console server ended this session (401), as opposed to a 403 from the control plane, which never does. */
export function isSessionEnded(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401;
}

/** The control plane could not be reached or did not answer: the view is stale, not wrong. */
export function isUnreachable(error: unknown): boolean {
  if (error instanceof NoAnswer) return true;
  return error instanceof ApiError && ['control_plane_unreachable', 'control_plane_timeout', 'control_plane_bad_response'].includes(error.code);
}
```

Create `apps/web-console/src/managed/roles.ts`:

```ts
import type { ManagedRole } from './types';

export const ROLE_ORDER: readonly ManagedRole[] = ['viewer', 'editor', 'publisher', 'admin'];

/** True when `role` is at least `required`. A missing role (no access) is never enough. */
export function canAtLeast(role: ManagedRole | null | undefined, required: ManagedRole): boolean {
  if (!role) return false;
  return ROLE_ORDER.indexOf(role) >= ROLE_ORDER.indexOf(required);
}

/** What each capability needs on the set (spec section 7). The server is the authority; this only pre-disables. */
export const CAPABILITY_ROLE = {
  readDraft: 'editor',
  editDraft: 'editor',
  publish: 'publisher',
  haltRollout: 'publisher',
  skipCanary: 'admin',
  rollback: 'admin',
  forcePromote: 'admin',
  editPolicy: 'admin',
} as const satisfies Record<string, ManagedRole>;

export type Capability = keyof typeof CAPABILITY_ROLE;

export function allowed(role: ManagedRole | null | undefined, capability: Capability): boolean {
  return canAtLeast(role, CAPABILITY_ROLE[capability]);
}
```

Create `apps/web-console/src/managed/types.ts`:

```ts
/** Shapes of the managed console server and, through its allow-list, of the control plane (C1 to C3). */

export type ManagedRole = 'viewer' | 'editor' | 'publisher' | 'admin';

/** `GET /api/auth/session` (200). `csrf_token` is the only secret-like value the browser ever holds. */
export interface ManagedSession {
  subject: string;
  display: string;
  csrf_token: string;
  expires_at: string;
  idle_expires_at: string;
  step_up_until: string;
}

/** `GET /api/managed/me`. `role` is already folded from the global role, claim mappings and overrides. */
export interface Me {
  issuer: string;
  subject: string;
  global_role: ManagedRole | null;
  set_roles: { set_id: string; name: string; role: ManagedRole | null }[];
}

export interface SetSummary {
  id: string;
  name: string;
  created_at: string;
  generation: number;
  draft_version: number;
}

export interface Page<T> {
  items: T[];
  next_before: number | null;
}

export interface RevisionSummary {
  set_id: string;
  generation: number;
  content_sha256: string;
  draft_version: number;
  published_by: string;
  published_at: string;
  kind?: 'publish' | 'rollback';
  rollback_of?: number | null;
  max_stale_seconds?: number | null;
}

/** A revision with its document (`GET .../revisions/{generation}`); the document is the native configuration. */
export interface Revision extends RevisionSummary {
  document?: unknown;
}

export type RolloutState = 'canary' | 'blocked' | 'halted' | 'promoted' | 'superseded';
export type RolloutMode = 'canary' | 'immediate';

export interface RolloutSummary {
  id: string;
  state: RolloutState;
  mode: RolloutMode;
  target_generation: number;
  baseline_generation: number | null;
  cohort_size: number;
  created_by: string;
  created_at: string;
  promoted_at: string | null;
  ended_at: string | null;
}

export interface NodeError {
  code: string;
  pointer?: string;
  message?: string;
}

export interface CohortEntry {
  node_id: string;
  registered: boolean;
  connected: boolean;
  active: { epoch: number; generation: number; content_sha256: string } | null;
  on_target: boolean;
  last_result: { status: 'ack' | 'nack'; generation: number | null; at: string | null; errors: NodeError[] } | null;
}

export interface RolloutDetail {
  id: string;
  set_id: string;
  state: RolloutState;
  mode: RolloutMode;
  /** The ETag value: every action sends it back in If-Match. */
  version: number;
  target: { generation: number; content_sha256: string; kind: 'publish' | 'rollback'; rollback_of: number | null };
  baseline: { generation: number; content_sha256: string } | null;
  soak_seconds: number;
  gate_since: string | null;
  promote_after: string | null;
  created_by: string;
  created_at: string;
  promoted_by: string | null;
  promoted_at: string | null;
  halted_by: string | null;
  ended_at: string | null;
  halt_reason: { node_id: string | null; code: string; pointer?: string | null }[];
  cohort: CohortEntry[];
  counts: { on_target: number; on_baseline: number; other: number; none: number };
}

export interface RolloutPolicy {
  set_id: string;
  canary_soak_seconds: number;
  max_stale_seconds: number | null;
  version: number;
  updated_by: string | null;
  updated_at: string | null;
}

export interface FleetNode {
  node_id: string;
  description: string | null;
  canary: boolean;
  cohort: boolean;
  connected: boolean;
  connected_at: string | null;
  last_seen_at: string | null;
  runtime_version: string | null;
  capabilities: string[];
  compatibility: 'compatible' | 'incompatible' | 'unknown';
  missing_capabilities: string[];
  certificate: { serial: string | null; not_after: string | null };
  active: { epoch: number; generation: number; content_sha256: string } | null;
  desired: { epoch: number; generation: number; content_sha256: string | null } | null;
  converged: boolean;
  stale_after: string | null;
  last_result: { status: 'ack' | 'nack'; epoch: number | null; generation: number | null; at: string | null; errors: NodeError[] } | null;
}

export interface NodesResponse {
  desired: { set_id: string; epoch: number; generation: number; content_sha256: string | null };
  rollout: { id: string; state: RolloutState; mode: RolloutMode; target_generation: number; baseline_generation: number | null } | null;
  summary: {
    registered: number;
    connected: number;
    converged: number;
    refused?: number;
    cohort?: number;
    generations?: { generation: number | null; nodes: number }[];
  };
  items: FleetNode[];
  next_after: string | null;
}

export type AuditResult = 'ok' | 'denied' | 'conflict' | 'invalid' | 'error';

export interface AuditItem {
  id: number;
  ts: string;
  actor: string;
  role: string | null;
  action: string;
  set_id: string | null;
  result: AuditResult | string;
  request_id: string;
  details: Record<string, unknown>;
}

export interface AuditQuery {
  set_id?: string;
  action?: string;
  actor?: string;
  result?: string;
  before?: number;
  limit?: number;
}
```

Create `apps/web-console/src/managed/untrusted.tsx`:

```tsx
import { useState } from 'react';
import { managedStrings } from '../i18n/managed';
import styles from './Managed.module.css';

/** Characters that never belong in a displayed value: C0/C1 controls, bidirectional overrides and isolates. */
// eslint-disable-next-line no-control-regex
const UNSAFE = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u200e\u200f\u202a-\u202e\u2066-\u2069]/g;

export const MAX_UNTRUSTED = 512;

/** Replaces control and bidirectional-override characters with U+FFFD. Tabs and newlines are kept. */
export function cleanText(value: unknown): string {
  return String(value ?? '').replace(UNSAFE, '�');
}

/**
 * Text that did not come from the signed-in user (node messages, descriptions, actors, versions,
 * problem titles). It is always a React text child, cut at 512 characters with an expander, and never
 * an href, an id or a CSS value.
 */
export function UntrustedText({ value, code = false }: { value: unknown; code?: boolean }) {
  const [open, setOpen] = useState(false);
  const text = cleanText(value);
  const chars = [...text];
  const long = chars.length > MAX_UNTRUSTED;
  const shown = long && !open ? `${chars.slice(0, MAX_UNTRUSTED).join('')}…` : text;
  const body = code ? <code>{shown}</code> : <span>{shown}</span>;
  return (
    <>
      <bdi>{body}</bdi>
      {long && (
        <>
          {' '}
          <button type="button" className={styles.linkButton} onClick={() => setOpen(!open)} aria-expanded={open}>
            {open ? managedStrings.untrusted.showLess : managedStrings.untrusted.showMore}
          </button>
        </>
      )}
    </>
  );
}

const SECRET_KEY = /secret|token|password|passwd|api_?key|key|credential|authorization|private/i;

/** Marker that replaces a masked value; there is no reveal control (D21). */
export const MASKED = '••• masked';

/** A deep copy in which every value under a key that looks secret is replaced by MASKED. A heuristic. */
export function maskSecrets(value: unknown, key = ''): unknown {
  if (key && SECRET_KEY.test(key) && value !== null && value !== undefined) return MASKED;
  if (Array.isArray(value)) return value.map((entry) => maskSecrets(entry, ''));
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, maskSecrets(v, k)]));
  }
  return value;
}
```

- [ ] **Step 5: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/managed src/i18n)
```

Expected:

```text
 Test Files  5 passed (5)
      Tests  34 passed (34)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  60 passed (60)
      Tests  738 passed (738)
```

- [ ] **Step 6: Commit**

```bash
git add apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/i18n/strings.ts \
  apps/web-console/src/managed/Managed.module.css \
  apps/web-console/src/managed/ManagedApi.test.ts \
  apps/web-console/src/managed/ManagedApi.ts \
  apps/web-console/src/managed/discovery.test.ts \
  apps/web-console/src/managed/discovery.ts \
  apps/web-console/src/managed/managedErrors.test.ts \
  apps/web-console/src/managed/managedErrors.ts \
  apps/web-console/src/managed/roles.test.ts \
  apps/web-console/src/managed/roles.ts \
  apps/web-console/src/managed/types.ts \
  apps/web-console/src/managed/untrusted.test.tsx \
  apps/web-console/src/managed/untrusted.tsx && git commit -m "feat(console): managed console foundation (API client, problem copy, roles, untrusted text)"
```

---

### Task 9: Derived fleet state and the polling hook

Spec §10, D11, D14, §14. `deriveFleetState` is a pure function of what the control plane said (13 rows, first match wins; Active needs a promoted rollout, every registered node connected, `active` equal to the target and no refusal, and it says the nodes reported it; a NACK whose codes are all temporary is Pending with `retrying`). `usePolled` loads now and every N seconds, pauses while the tab is hidden, backs off ×2 up to 60 s after a failure, keeps the last good data on screen, marks the data stale after two missed polls, never moves focus and stops on a 401.

**Files:**
- Create: `apps/web-console/src/managed/fleet.test.ts`, `apps/web-console/src/managed/fleet.ts`, `apps/web-console/src/managed/usePolled.test.tsx`, `apps/web-console/src/managed/usePolled.ts`
- Modify: `apps/web-console/src/i18n/managed.ts`

**Interfaces:**
- Consumes: Task 8's types, `describeProblem`, `isSessionEnded`, `isUnreachable`, `managedStrings`.
- Produces:
  - `managed/fleet.ts`: `FleetStateKey` (13 keys), `FleetInput{generation, rollout, gateSince?, promoteAfter?, nodes, failed?, now, formatTime?}`, `FleetState{key, tone, label, detail, retrying, success}`, `TEMPORARY_CODES = ['RELOAD_BUSY', 'PREPARE_TIMEOUT', 'NOT_READY']`, `deriveFleetState(input) -> FleetState`.
  - `managed/usePolled.ts`: `usePolled<T>(fetcher, key, {intervalMs, enabled?, done?, now?}) -> Polled<T>{data, error, loading, updatedAt, failures, stale, ended, refresh}`, `MAX_BACKOFF_MS = 60_000`, `STALE_AFTER_FAILURES = 2`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/fleet.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { deriveFleetState, type FleetInput, type FleetStateKey } from './fleet';
import type { FleetNode, NodesResponse } from './types';

const SHA = 'a'.repeat(64);
const NOW = Date.parse('2026-12-16T12:00:00Z');

function node(id: string, over: Partial<FleetNode> = {}): FleetNode {
  return {
    node_id: id,
    description: null,
    canary: false,
    cohort: false,
    connected: true,
    connected_at: '2026-12-16T10:00:00Z',
    last_seen_at: '2026-12-16T11:59:30Z',
    runtime_version: '1.0.0',
    capabilities: ['managed_staleness'],
    compatibility: 'compatible',
    missing_capabilities: [],
    certificate: { serial: '01', not_after: '2027-12-16T00:00:00Z' },
    active: { epoch: 1, generation: 5, content_sha256: SHA },
    desired: { epoch: 1, generation: 5, content_sha256: SHA },
    converged: true,
    stale_after: null,
    last_result: { status: 'ack', epoch: 1, generation: 5, at: '2026-12-16T11:00:00Z', errors: [] },
    ...over,
  };
}

function nodes(items: FleetNode[], over: Partial<NodesResponse['summary']> = {}, generations?: NodesResponse['summary']['generations']): NodesResponse {
  const connected = items.filter((n) => n.connected).length;
  return {
    desired: { set_id: 's', epoch: 1, generation: 5, content_sha256: SHA },
    rollout: null,
    summary: { registered: items.length, connected, converged: items.filter((n) => n.converged).length, ...(generations ? { generations } : {}), ...over },
    items,
    next_after: null,
  };
}

const promoted = { state: 'promoted', mode: 'canary', target_generation: 5 } as const;
const base = (over: Partial<FleetInput>): FleetInput => ({ generation: 5, rollout: promoted, nodes: nodes([node('a'), node('b')]), now: NOW, ...over });

const nack = (code: string, generation = 5): Partial<FleetNode> => ({
  active: { epoch: 1, generation: 4, content_sha256: SHA },
  converged: false,
  last_result: { status: 'nack', epoch: 1, generation, at: null, errors: [{ code }] },
});

const CASES: [string, FleetStateKey, FleetInput][] = [
  ['1 the last fetch failed and nothing was loaded', 'unknown', base({ nodes: null, failed: true })],
  ['2 generation 0', 'unpublished', base({ generation: 0, rollout: null, nodes: nodes([]) })],
  ['3 newest rollout halted', 'halted', base({ rollout: { ...promoted, state: 'halted' } })],
  ['4 newest rollout blocked', 'blocked', base({ rollout: { ...promoted, state: 'blocked' } })],
  ['5 a node refused its desired revision permanently', 'refused', base({ nodes: nodes([node('a'), node('b', nack('SCHEMA_INVALID'))]) })],
  ['6 a node is incompatible', 'incompatible', base({ nodes: nodes([node('a'), node('b', { compatibility: 'incompatible', missing_capabilities: ['managed_staleness'], active: null, converged: false })]) })],
  ['7 no node is registered', 'noNodes', base({ nodes: nodes([]) })],
  ['8 canary with the gate open', 'canarySoak', base({ rollout: { ...promoted, state: 'canary' }, gateSince: '2026-12-16T11:50:00Z', nodes: nodes([node('a', { canary: true, cohort: true }), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA } })]) })],
  ['9 canary with the gate closed', 'canaryGateClosed', base({ rollout: { ...promoted, state: 'canary' }, gateSince: null, nodes: nodes([node('a', { canary: true, cohort: true, connected: false })]) })],
  ['10 promoted, some nodes on the target', 'partial', base({ nodes: nodes([node('a'), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA }, converged: false })]) })],
  ['11 promoted, no node on the target yet', 'pending', base({ nodes: nodes([node('a', { active: null, converged: false }), node('b', { active: null, converged: false })]) })],
  ['12 everyone on the target but one node is not connected', 'stale', base({ nodes: nodes([node('a'), node('b', { connected: false })]) })],
  ['13 promoted, all connected, on target, no refusal', 'active', base({})],
];

describe('deriveFleetState (spec section 10)', () => {
  it.each(CASES)('row %s', (_name, key, input) => {
    const state = deriveFleetState(input);
    expect(state.key).toBe(key);
    expect(state.label.length).toBeGreaterThan(0);
    expect(state.detail.length).toBeGreaterThan(0);
  });

  it('covers all thirteen states exactly once', () => {
    expect(new Set(CASES.map((c) => c[1])).size).toBe(13);
  });

  it('is success only for Active, and Active says the nodes reported it', () => {
    for (const [, key, input] of CASES) expect(deriveFleetState(input).success).toBe(key === 'active');
    expect(deriveFleetState(base({})).detail).toBe('Active on 2 of 2 nodes (reported by the nodes).');
  });

  it('never shows Active when a node is not connected, one is behind, or one refused', () => {
    expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', { connected: false })]) })).success).toBe(false);
    expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', nack('X'))]) })).success).toBe(false);
    expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', { active: null })]) })).success).toBe(false);
  });

  it('shows a refusal whose codes are all temporary as Pending with retrying, not as Refused', () => {
    const state = deriveFleetState(base({ nodes: nodes([node('a', nack('RELOAD_BUSY')), node('b', nack('NOT_READY'))]) }));
    expect(state).toMatchObject({ key: 'pending', retrying: true, tone: 'primary' });
    const mixed = deriveFleetState(base({ nodes: nodes([node('a', nack('RELOAD_BUSY')), node('b', nack('SCHEMA_INVALID'))]) }));
    expect(mixed.key).toBe('refused');
    expect(mixed.detail).toBe('Refused by 1 node: RELOAD_BUSY, SCHEMA_INVALID.');
  });

  it('ignores a refusal of an older revision', () => {
    const old = node('b', { last_result: { status: 'nack', epoch: 1, generation: 4, at: null, errors: [{ code: 'X' }] } });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), old]) })).key).toBe('active');
  });

  it('falls back to the summary when the page of nodes shows no refusal', () => {
    expect(deriveFleetState(base({ nodes: nodes([node('a')], { refused: 2, registered: 3 }) })).key).toBe('refused');
  });

  it('uses the generations histogram for the whole set when the page is partial', () => {
    const state = deriveFleetState(base({ nodes: nodes([node('a')], { registered: 4, connected: 4 }, [{ generation: 5, nodes: 3 }, { generation: 4, nodes: 1 }]) }));
    expect(state).toMatchObject({ key: 'partial', detail: '3 of 4 nodes run generation 5.' });
  });

  it('turns a promoted set stale when a node passed its stale_after estimate', () => {
    const lapsed = node('b', { stale_after: '2026-12-16T11:00:00Z' });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), lapsed]) })).key).toBe('stale');
  });

  it('treats a set with no rollout as promoted at the desired generation', () => {
    expect(deriveFleetState(base({ rollout: null })).key).toBe('active');
  });

  it('words the canary rows with the gate time and the nodes it waits for', () => {
    const soak = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: '2026-12-16T11:50:00Z', promoteAfter: '2026-12-16T12:20:00Z', nodes: nodes([node('a', { cohort: true })]) }));
    expect(soak.detail).toBe('Canary gate open since 2026-12-16T11:50:00Z; promotes after 2026-12-16T12:20:00Z if it holds.');
    const closed = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: null, nodes: nodes([node('a', { cohort: true })], { cohort: 2 }) }));
    expect(closed.detail).toBe('Waiting for 2 canary nodes to be connected and on generation 5.');
  });

  it('derives the gate from the nodes when the rollout detail is not known', () => {
    const canary = { ...promoted, state: 'canary' } as const;
    expect(deriveFleetState(base({ rollout: canary, nodes: nodes([node('a', { cohort: true })]) })).key).toBe('canarySoak');
    expect(deriveFleetState(base({ rollout: canary, nodes: nodes([node('a', { cohort: true, connected: false })]) })).key).toBe('canaryGateClosed');
  });

  it('cleans node-supplied codes and capability names', () => {
    const state = deriveFleetState(base({ nodes: nodes([node('a', { compatibility: 'incompatible', missing_capabilities: ['x‮y'] })]) }));
    expect(state.detail).toBe('1 node cannot run this revision; missing x�y.');
  });
});
```

Create `apps/web-console/src/managed/usePolled.test.tsx`:

```tsx
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import { usePolled } from './usePolled';

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

describe('usePolled', () => {
  it('loads at once, then every interval, and reports when it updated', async () => {
    let n = 0;
    const fetcher = vi.fn(async () => ++n);
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000, now: () => 42 }));
    expect(result.current.loading).toBe(true);
    await tick(0);
    expect(result.current).toMatchObject({ data: 1, loading: false, updatedAt: 42, stale: false });
    await tick(5000);
    expect(result.current.data).toBe(2);
    await tick(5000);
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it('backs off by two up to 60 s, keeps the last data and turns stale after two misses', async () => {
    let fail = false;
    const fetcher = vi.fn(async () => {
      if (fail) throw new NoAnswer();
      return 'ok';
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    fail = true;
    await tick(5000);
    expect(result.current).toMatchObject({ data: 'ok', failures: 1 });
    await tick(10_000);
    expect(result.current).toMatchObject({ data: 'ok', failures: 2, stale: true });
    const calls = fetcher.mock.calls.length;
    await tick(19_999);
    expect(fetcher.mock.calls.length).toBe(calls);
    await tick(1);
    expect(fetcher.mock.calls.length).toBe(calls + 1);
    fail = false;
    for (let i = 0; i < 10; i++) await tick(60_000);
    expect(result.current).toMatchObject({ failures: 0, stale: false });
  });

  it('never waits longer than 60 s between attempts', async () => {
    const fetcher = vi.fn(async () => {
      throw new NoAnswer();
    });
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    await tick(5000 + 10_000 + 20_000 + 40_000);
    const calls = fetcher.mock.calls.length;
    await tick(60_000);
    expect(fetcher.mock.calls.length).toBe(calls + 1);
  });

  it('pauses while the tab is hidden and refreshes when it is shown again', async () => {
    const fetcher = vi.fn(async () => 1);
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    await tick(20_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('stops on a 401 and says the session ended', async () => {
    const fetcher = vi.fn(async () => {
      throw new ApiError(401, 'session_expired', 'x', {});
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    expect(result.current.ended).toBe(true);
    await tick(60_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('stops once the answer is done (a terminal rollout) and polls again after refresh', async () => {
    const fetcher = vi.fn(async () => 'promoted');
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000, done: (s) => s === 'promoted' }));
    await tick(0);
    await tick(30_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => void (await result.current.refresh()));
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('does nothing while disabled and forgets old data when the key changes', async () => {
    const fetcher = vi.fn(async () => 1);
    const { result, rerender } = renderHook(({ enabled, k }) => usePolled(fetcher, k, { intervalMs: 5000, enabled }), { initialProps: { enabled: false, k: 'a' } });
    await tick(10_000);
    expect(fetcher).not.toHaveBeenCalled();
    rerender({ enabled: true, k: 'a' });
    await tick(0);
    expect(result.current.data).toBe(1);
    rerender({ enabled: true, k: 'b' });
    expect(result.current.data).toBeNull();
    await tick(0);
    expect(result.current.data).toBe(1);
  });

  it('marks the view stale at once when the control plane says it is unreachable', async () => {
    const fetcher = vi.fn(async () => {
      throw new ApiError(502, 'control_plane_unreachable', 'x', {});
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    expect(result.current.stale).toBe(true);
  });
});
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/managed/fleet.test.ts src/managed/usePolled.test.tsx)
```

Expected:

```text
 ❯ src/managed/usePolled.test.tsx (0 test)
 ❯ src/managed/fleet.test.ts (0 test)
 FAIL  src/managed/fleet.test.ts [ src/managed/fleet.test.ts ]
 ❯ TransformPluginContext._formatLog node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8993:39
 ❯ TransformPluginContext.error node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8990:14
 ❯ resolveId node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:27938:18
...
 Test Files  2 failed (2)
      Tests  no tests
```

- [ ] **Step 3: Implement**

Patch `apps/web-console/src/i18n/managed.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/managed.ts b/apps/web-console/src/i18n/managed.ts
index 574555d..0c7336d 100644
--- a/apps/web-console/src/i18n/managed.ts
+++ b/apps/web-console/src/i18n/managed.ts
@@ -18,6 +18,54 @@ export const managedStrings = {
     requiresGlobalAdmin: 'Requires the global admin role.',
   },
 
+  fleet: {
+    heading: 'Fleet state',
+    reportedByNodes: '(reported by the nodes)',
+    unknown: { label: 'Status unavailable', detail: () => 'The control plane could not be read and the console has no earlier data.' },
+    unpublished: { label: 'Nothing published', detail: () => 'No revision has been published for this deployment set.' },
+    halted: { label: 'Held', detail: () => 'A canary node refused it or a publisher halted it. Nothing was reverted.' },
+    blocked: { label: 'Blocked', detail: () => 'Waiting for a node restart (restart-required change).' },
+    refused: {
+      label: 'Refused (NACK)',
+      detail: (count: number, codes: string) => `Refused by ${count} node${count === 1 ? '' : 's'}${codes ? `: ${codes}` : ''}.`,
+    },
+    incompatible: {
+      label: 'Incompatible',
+      detail: (count: number, missing: string) =>
+        `${count} node${count === 1 ? '' : 's'} cannot run this revision${missing ? `; missing ${missing}` : ''}.`,
+    },
+    noNodes: { label: 'No nodes', detail: () => 'Published, but no node is registered to run it.' },
+    canarySoak: {
+      label: 'Canary soak',
+      detail: (since: string | null, after: string | null) =>
+        since
+          ? `Canary gate open since ${since}${after ? `; promotes after ${after} if it holds` : ''}.`
+          : 'Canary gate open; promotes after the soak if it holds.',
+    },
+    canaryGateClosed: {
+      label: 'Canary gate closed',
+      detail: (nodes: number, generation: number) => `Waiting for ${nodes} canary node${nodes === 1 ? '' : 's'} to be connected and on generation ${generation}.`,
+    },
+    partial: {
+      label: 'Partial',
+      detail: (on: number, of: number, generation: number) => `${on} of ${of} nodes run generation ${generation}.`,
+    },
+    pending: { label: 'Pending', detail: () => 'Waiting for nodes.', retrying: 'Waiting for nodes; a node refused temporarily and the control plane is retrying.' },
+    stale: {
+      label: 'Stale',
+      detail: (count: number, since: string | null) =>
+        `Last known state; ${count} node${count === 1 ? '' : 's'} not connected${since ? ` since ${since}` : ''}.`,
+    },
+    active: { label: 'Active', detail: (n: number) => `Active on ${n} of ${n} nodes (reported by the nodes).` },
+    asOf: (time: string) => `as of ${time}`,
+  },
+
+  polling: {
+    updatedAgo: (seconds: number) => (seconds < 5 ? 'Updated just now' : `Updated ${seconds} s ago`),
+    mayBeOutOfDate: 'Status may be out of date. Retrying…',
+    unreachableBlock: 'The control plane is not reachable. Configuration changes are not live.',
+  },
+
   problems: {
     unauthenticated: 'You are not signed in.',
     session_expired: 'Your session ended. Sign in again.',
```

Create `apps/web-console/src/managed/fleet.ts`:

```ts
import { managedStrings } from '../i18n/managed';
import type { BadgeTone } from '../ui/Badge';
import type { NodesResponse, RolloutMode, RolloutState } from './types';
import { cleanText } from './untrusted';

const f = managedStrings.fleet;

export type FleetStateKey =
  | 'unknown'
  | 'unpublished'
  | 'halted'
  | 'blocked'
  | 'refused'
  | 'incompatible'
  | 'noNodes'
  | 'canarySoak'
  | 'canaryGateClosed'
  | 'partial'
  | 'pending'
  | 'stale'
  | 'active';

export interface FleetInput {
  /** The set's newest generation (from the set summary); 0 means nothing is published. */
  generation: number;
  /** The newest rollout, or null when the set has none (published before rollouts existed). */
  rollout: { state: RolloutState; mode: RolloutMode; target_generation: number } | null;
  /** `gate_since` from the rollout detail when it is known. Undefined: derived from the nodes. */
  gateSince?: string | null;
  promoteAfter?: string | null;
  nodes: NodesResponse | null;
  /** The last fetch failed (with `nodes` null this is row 1, Unknown). */
  failed?: boolean;
  /** Epoch ms of the time of the last successful fetch; used for `stale_after`. */
  now: number;
  /** Formats an ISO time for display (local time in the app, UTC in tests). */
  formatTime?: (iso: string) => string;
}

export interface FleetState {
  key: FleetStateKey;
  tone: BadgeTone;
  label: string;
  detail: string;
  /** Row 5 downgraded to Pending because every refusal was temporary. */
  retrying: boolean;
  /** Only Active is a success state. */
  success: boolean;
}

/** Codes the control plane retries by itself (C3 section 3): never a refusal. */
export const TEMPORARY_CODES: readonly string[] = ['RELOAD_BUSY', 'PREPARE_TIMEOUT', 'NOT_READY'];

const isoTime = (iso: string) => iso;

/**
 * The derived fleet state of a deployment set (spec section 10; the first matching row wins). A pure
 * function of what the control plane said. "Active" needs a promoted rollout, every registered node
 * connected, every node's `active` equal to the target and no refusal, and it says the nodes reported it.
 */
export function deriveFleetState(input: FleetInput): FleetState {
  const time = input.formatTime ?? isoTime;
  const make = (key: FleetStateKey, tone: BadgeTone, detail: string, retrying = false): FleetState => ({
    key,
    tone,
    label: f[key].label,
    detail,
    retrying,
    success: key === 'active',
  });
  const { nodes, rollout } = input;
  if (!nodes) return make('unknown', 'neutral', f.unknown.detail());
  if (input.generation === 0) return make('unpublished', 'neutral', f.unpublished.detail());

  const state = rollout?.state ?? 'promoted';
  const target = rollout?.target_generation ?? nodes.desired.generation;
  if (state === 'halted') return make('halted', 'danger', f.halted.detail());
  if (state === 'blocked') return make('blocked', 'warning', f.blocked.detail());

  const registered = nodes.summary.registered;
  const desiredGeneration = (node: NodesResponse['items'][number]) => node.desired?.generation ?? nodes.desired.generation;
  const refusals = nodes.items.filter((node) => node.last_result?.status === 'nack' && node.last_result.generation === desiredGeneration(node));
  const codes = [...new Set(refusals.flatMap((node) => node.last_result?.errors.map((e) => cleanText(e.code)) ?? []))];
  const permanent = refusals.filter((node) => (node.last_result?.errors ?? []).some((e) => !TEMPORARY_CODES.includes(e.code)));
  // The page of nodes is what shows the codes; without a refusal in it the summary count (the whole set) decides.
  const refusedCount = refusals.length > 0 ? permanent.length : (nodes.summary.refused ?? 0);
  const onlyTemporary = refusals.length > 0 && permanent.length === 0;
  if (refusedCount > 0) {
    return make('refused', 'danger', f.refused.detail(refusedCount, codes.join(', ')));
  }

  const incompatible = nodes.items.filter((node) => node.compatibility === 'incompatible');
  if (incompatible.length > 0) {
    const missing = [...new Set(incompatible.flatMap((node) => node.missing_capabilities.map(cleanText)))].join(', ');
    return make('incompatible', 'warning', f.incompatible.detail(incompatible.length, missing));
  }
  if (registered === 0) return make('noNodes', 'warning', f.noNodes.detail());

  const onTargetCount =
    nodes.summary.generations?.find((entry) => entry.generation === target)?.nodes ??
    nodes.items.filter((node) => node.active?.generation === target).length;

  if (state === 'canary') {
    const cohort = nodes.items.filter((node) => node.cohort);
    const derivedOpen = cohort.length > 0 && cohort.every((node) => node.connected && node.active?.generation === target);
    const open = input.gateSince !== undefined ? input.gateSince !== null : derivedOpen;
    if (open) {
      return make('canarySoak', 'primary', f.canarySoak.detail(input.gateSince ? time(input.gateSince) : null, input.promoteAfter ? time(input.promoteAfter) : null));
    }
    return make('canaryGateClosed', 'warning', f.canaryGateClosed.detail(nodes.summary.cohort ?? cohort.length, target));
  }

  if (onlyTemporary && onTargetCount === 0) return make('pending', 'primary', f.pending.retrying, true);
  if (onTargetCount === 0) return make('pending', 'primary', f.pending.detail());
  if (onTargetCount < registered) return make('partial', 'warning', f.partial.detail(onTargetCount, registered, target));

  const notConnected = registered - nodes.summary.connected;
  const lapsed = nodes.items.filter((node) => node.stale_after !== null && Date.parse(node.stale_after) <= input.now).length;
  if (notConnected > 0 || lapsed > 0) {
    const since = nodes.items
      .filter((node) => !node.connected)
      .map((node) => node.last_seen_at)
      .filter((value): value is string => value !== null)
      .sort()[0];
    return make('stale', 'warning', f.stale.detail(Math.max(notConnected, lapsed), since ? time(since) : null));
  }
  return make('active', 'success', f.active.detail(registered));
}
```

Create `apps/web-console/src/managed/usePolled.ts`:

```ts
import { useCallback, useEffect, useRef, useState } from 'react';
import { isSessionEnded, isUnreachable } from './managedErrors';

export const MAX_BACKOFF_MS = 60_000;
/** Two missed polls make a view stale (spec section 14). */
export const STALE_AFTER_FAILURES = 2;

export interface Polled<T> {
  data: T | null;
  error: unknown;
  /** True until the first answer or failure. */
  loading: boolean;
  /** Epoch ms of the last successful fetch. */
  updatedAt: number | null;
  failures: number;
  /** Two missed polls, or the control plane said it is unreachable: show the data "as of T" and block actions. */
  stale: boolean;
  /** The console server ended the session: polling stopped. */
  ended: boolean;
  refresh: () => Promise<void>;
}

export interface PolledOptions<T> {
  intervalMs: number;
  /** False pauses everything (a page that is not shown). */
  enabled?: boolean;
  /** Stop polling once the answer satisfies this (a terminal rollout). */
  done?: (data: T) => boolean;
  now?: () => number;
}

/**
 * Loads `fetcher` now and then every `intervalMs`. It pauses while the tab is hidden, backs off by x2 up to
 * 60 s after a failure, keeps the last good data on screen, never moves focus, and stops on a 401.
 * `fetcher` is read through a ref: pass a new function when its inputs change and use `key` to restart.
 */
export function usePolled<T>(fetcher: () => Promise<T>, key: string, options: PolledOptions<T>): Polled<T> {
  const { intervalMs, enabled = true } = options;
  const [state, setState] = useState<Omit<Polled<T>, 'refresh' | 'stale'>>({
    data: null,
    error: null,
    loading: true,
    updatedAt: null,
    failures: 0,
    ended: false,
  });
  const latest = useRef({ fetcher, done: options.done, now: options.now });
  useEffect(() => {
    latest.current = { fetcher, done: options.done, now: options.now };
  });
  const runner = useRef<() => Promise<void>>(() => Promise.resolve());

  useEffect(() => {
    // A new key is a new subject: forget the old data instead of showing it under the new heading.
    setState({ data: null, error: null, loading: true, updatedAt: null, failures: 0, ended: false });
  }, [key]);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    let finished = false;
    let inFlight = false;

    const schedule = () => {
      clearTimeout(timer);
      if (!alive || finished) return;
      const delay = Math.min(intervalMs * 2 ** failures, MAX_BACKOFF_MS);
      timer = setTimeout(() => void run(), delay);
    };

    const run = async () => {
      if (!alive || finished || inFlight) return;
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        schedule();
        return;
      }
      inFlight = true;
      try {
        const data = await latest.current.fetcher();
        if (!alive) return;
        failures = 0;
        const at = (latest.current.now ?? Date.now)();
        setState({ data, error: null, loading: false, updatedAt: at, failures: 0, ended: false });
        if (latest.current.done?.(data)) finished = true;
      } catch (error) {
        if (!alive) return;
        if (isSessionEnded(error)) {
          finished = true;
          setState((s) => ({ ...s, error, loading: false, ended: true }));
          return;
        }
        failures += 1;
        setState((s) => ({ ...s, error, loading: false, failures }));
      } finally {
        inFlight = false;
      }
      schedule();
    };

    runner.current = async () => {
      failures = 0;
      finished = false;
      clearTimeout(timer);
      await run();
    };
    const onVisible = () => {
      if (document.visibilityState === 'visible') void run();
    };
    document.addEventListener('visibilitychange', onVisible);
    void run();
    return () => {
      alive = false;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [key, intervalMs, enabled]);

  const refresh = useCallback(() => runner.current(), []);
  const stale = state.failures >= STALE_AFTER_FAILURES || (state.error !== null && isUnreachable(state.error));
  return { ...state, stale, refresh };
}
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/managed/fleet.test.ts src/managed/usePolled.test.tsx)
```

Expected:

```text
 Test Files  2 passed (2)
      Tests  33 passed (33)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  62 passed (62)
      Tests  771 passed (771)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/managed/fleet.test.ts \
  apps/web-console/src/managed/fleet.ts \
  apps/web-console/src/managed/usePolled.test.tsx \
  apps/web-console/src/managed/usePolled.ts && git commit -m "feat(console): derived fleet state and a polling hook with backoff"
```

---

### Task 10: Managed root: sign-in, session lifecycle, set context, shell and navigation

Spec §6, §7, §8, D7, D8, D19, §5.4. `bootstrap.tsx` asks `GET /api/auth/session` once: a managed answer mounts the managed root with the router `basename` `/sets/<name>` (a lazy chunk, so the local console's bundle does not grow), anything else mounts the existing app. `ManagedRoot` shows the sign-in page (fixed error text by code), keeps the loaded page behind a "session ended" panel on a 401, refetches `/me` after a 403 (throttled), on focus after 5 minutes and from "Refresh my access", and renders the shell with a set switcher, the role badge, a disabled Publish with its reason and the account menu. Editor-family navigation entries are disabled with the reason of D8 ("Requires editor role. Your role on this set: viewer."; for editors and above, "Editing in the console is not available for managed deployment sets yet."), never hidden. The shell gains only optional parts: `NavItem.disabled`, `AppShell` `ShellParts`, `AuthLayout.note`.

**Files:**
- Create: `apps/web-console/src/bootstrap.test.tsx`, `apps/web-console/src/bootstrap.tsx`, `apps/web-console/src/managed/DisabledWithReason.tsx`, `apps/web-console/src/managed/ManagedContext.tsx`, `apps/web-console/src/managed/ManagedRoot.test.tsx`, `apps/web-console/src/managed/ManagedRoot.tsx`, `apps/web-console/src/managed/guard.test.ts`, `apps/web-console/src/managed/guard.ts`, `apps/web-console/src/managed/managedNav.test.tsx`, `apps/web-console/src/managed/managedNav.ts`, `apps/web-console/src/managed/managedRoutes.tsx`, `apps/web-console/src/pages/managed/DeploymentSetsPage.test.tsx`, `apps/web-console/src/pages/managed/DeploymentSetsPage.tsx`, `apps/web-console/src/pages/managed/SetOverviewPage.tsx`, `apps/web-console/src/pages/managed/Time.tsx`, `apps/web-console/src/pages/managed/format.ts`, `apps/web-console/src/pages/managed/roleLabel.ts`, `apps/web-console/src/test/fakeManagedApi.ts`, `apps/web-console/src/test/renderManaged.tsx`
- Modify: `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/local/AuthLayout.tsx`, `apps/web-console/src/main.tsx`, `apps/web-console/src/managed/Managed.module.css`, `apps/web-console/src/shell/AppShell.tsx`, `apps/web-console/src/shell/Sidebar.module.css`, `apps/web-console/src/shell/Sidebar.tsx`, `apps/web-console/src/shell/nav.ts`

**Interfaces:**
- Consumes: Tasks 8 and 9; `src/shell/AppShell.tsx`, `Sidebar.tsx`, `nav.ts`, `src/local/AuthLayout.tsx`, `src/main.tsx` (edited additively).
- Produces:
  - `bootstrap.tsx`: `mountConsole(root, deps?: {fetch, pathname, assign})`; `main.tsx` calls it.
  - `managed/ManagedContext.tsx`: `ManagedEnv{api, assign}`, `ManagedEnvProvider`, `useManagedEnv()`, `ManagedSessionValue{api, subject, display, me, sets, set, role, isGlobalAdmin, refreshAccess, accessError, assign, logout, canAtLeast}`, `useManagedSession()`, `useRequiredManaged()`, `useManagedSet() -> {session, set}`, `roleOn(me, setId)`, `makeCanAtLeast(role)`.
  - `managed/guard.ts`: `guardManaged(api, {onSessionEnded, onForbidden}) -> ManagedApi`. `managed/DisabledWithReason.tsx` (`aria-disabled`, `aria-describedby` to visible text). `managed/managedNav.ts`: `setNavigation(role)`, `rootNavigation`, `editReason(role)`. `managed/ManagedRoot.tsx`: `ManagedRoot({env, setName})`, `ACCESS_REFETCH_AFTER_MS`, `loginHref(loginUrl, location)`. `managed/managedRoutes.tsx`: `rootRoutes()`, `setRoutes(setName)`.
  - `pages/managed/DeploymentSetsPage.tsx`, `SetOverviewPage.tsx`, `Time.tsx`, `format.ts` (`localTime`, `utcTime`, `humanDuration`), `roleLabel.ts`; test support `src/test/fakeManagedApi.ts` (`fakeManagedApi(over, role)`, builders `session`, `setSummary`, `meWith`, `node`, `nodesResponse`, `revision`, `rolloutSummary`, `rolloutDetail`, `policy`, `auditItem`, constants `SET_ID`, `OTHER_SET_ID`, `SHA`) and `src/test/renderManaged.tsx` (`renderManaged(path, api, assign?)`).

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/bootstrap.test.tsx`:

```tsx
import { screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { mountConsole } from './bootstrap';

const managedFetch = (async (url: string) => {
  if (url === '/api/auth/session') {
    return new Response(JSON.stringify({ mode: 'managed', login_url: '/auth/login' }), {
      status: 401,
      headers: { 'content-type': 'application/problem+json' },
    });
  }
  throw new Error(`unexpected ${url}`);
}) as unknown as typeof fetch;

afterEach(() => {
  document.body.innerHTML = '';
  window.history.pushState({}, '', '/');
});

describe('mountConsole', () => {
  it('mounts the managed console at the root when the console server answers', async () => {
    const root = document.body.appendChild(document.createElement('div'));
    await mountConsole(root, { fetch: managedFetch, pathname: '/' });
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toHaveAttribute('href', '/auth/login?return=%2F');
  });

  it('uses /sets/<name> as the router basename inside a set', async () => {
    window.history.pushState({}, '', '/sets/payments/configuration');
    const root = document.body.appendChild(document.createElement('div'));
    await mountConsole(root, { fetch: managedFetch, pathname: '/sets/payments/configuration' });
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toHaveAttribute(
      'href',
      '/auth/login?return=%2Fsets%2Fpayments%2Fconfiguration',
    );
  });
});
```

Create `apps/web-console/src/managed/ManagedRoot.test.tsx`:

```tsx
import { act, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { fakeManagedApi, meWith, session } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';
import { ACCESS_REFETCH_AFTER_MS, loginHref } from './ManagedRoot';

const unauthenticated = () => new ApiError(401, 'unauthenticated', 'x', { mode: 'managed', login_url: '/auth/login' });

afterEach(() => {
  window.history.pushState({}, '', '/');
  vi.restoreAllMocks();
});

describe('loginHref', () => {
  it('sends the user back to the page they were on, without a previous error', () => {
    expect(loginHref('/auth/login', { pathname: '/sets/pay/configuration', search: '?tab=x&error=access_denied' })).toBe(
      '/auth/login?return=%2Fsets%2Fpay%2Fconfiguration%3Ftab%3Dx',
    );
    expect(loginHref('/auth/login', { pathname: '/', search: '' })).toBe('/auth/login?return=%2F');
  });
});

describe('sign-in', () => {
  it('shows a sign-in page for a 401 and links to the console server login with the current path', async () => {
    window.history.pushState({}, '', '/sets/payments/');
    renderManaged('/sets/payments/', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated()) }));
    expect(screen.getByRole('status')).toHaveTextContent('Loading the console…');
    const link = await screen.findByRole('link', { name: 'Sign in with your organisation account' });
    expect(link).toHaveAttribute('href', '/auth/login?return=%2Fsets%2Fpayments%2F');
    expect(screen.getByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
  });

  it.each([
    ['state_invalid', 'The sign-in attempt expired or did not match this browser. Try again.'],
    ['idp_unavailable', 'Your identity provider is not reachable. Try again in a moment.'],
    ['login_cancelled', 'Sign-in was cancelled.'],
    ['access_denied', 'Your identity provider did not grant access.'],
  ])('shows fixed text for the callback error %s', async (code, text) => {
    window.history.pushState({}, '', `/?error=${code}`);
    renderManaged('/', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated()) }));
    expect(await screen.findByRole('alert')).toHaveTextContent(text);
  });

  it('never echoes an unknown error code', async () => {
    window.history.pushState({}, '', '/?error=%3Cimg%20src%3Dx%3E');
    const { container } = renderManaged('/', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated()) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Sign-in failed. Try again.');
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.textContent).not.toContain('<img');
  });

  it('shows a failure with Try again that loads the console once the server answers', async () => {
    let down = true;
    const api = fakeManagedApi({
      getSession: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return session();
      },
    });
    const { user } = renderManaged('/', api);
    expect(await screen.findByRole('alert')).toHaveTextContent('The console could not load: The control plane is not reachable.');
    down = false;
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('heading', { name: 'Deployment sets' })).toBeInTheDocument();
  });
});

describe('signed in', () => {
  it('shows who is signed in, the role on the set and the set switcher', async () => {
    const assign = vi.fn();
    const { user } = renderManaged('/sets/payments/', fakeManagedApi({}, 'editor'), assign);
    expect(await screen.findByRole('heading', { name: 'payments' })).toBeInTheDocument();
    expect(screen.getByText('Your role: Editor')).toBeInTheDocument();
    expect(within(screen.getByRole('banner')).getByText('Vera Viewer')).toBeInTheDocument();
    const switcher = screen.getByRole('combobox', { name: 'Deployment set' });
    expect(switcher).toHaveValue('payments');
    await user.selectOptions(switcher, 'search');
    expect(assign).toHaveBeenCalledWith('/sets/search/');
  });

  it('shows a page for a set that is not visible, without leaking whether it exists', async () => {
    renderManaged('/sets/nope/', fakeManagedApi());
    expect(await screen.findByRole('heading', { name: 'Deployment set not found' })).toBeInTheDocument();
    expect(screen.getByText('There is no deployment set named "nope" that you can see.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Back to deployment sets' })).toHaveAttribute('href', '/');
  });

  it('shows the global role at the root', async () => {
    const api = fakeManagedApi({ getMe: async () => meWith('viewer', { global_role: 'admin' }) });
    renderManaged('/', api);
    expect(await screen.findByText('Your role: Admin')).toBeInTheDocument();
  });

  it('always shows Publish disabled with a reason that names the role it needs', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({}, 'editor'));
    const publish = await screen.findByRole('button', { name: 'Publish' });
    expect(publish).toHaveAttribute('aria-disabled', 'true');
    expect(publish).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');
  });

  it('signs out with the CSRF token and goes to the identity provider logout page', async () => {
    const assign = vi.fn();
    const api = fakeManagedApi({ logout: async () => 'https://idp.example/logout?x=1' });
    const { user } = renderManaged('/', api, assign);
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://idp.example/logout?x=1'));
    expect(api.logout).toHaveBeenCalledWith('csrf-1');
  });

  it('goes to the sign-in page when sign-out fails because the session is already gone', async () => {
    const assign = vi.fn();
    const api = fakeManagedApi({ logout: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})) });
    const { user } = renderManaged('/', api, assign);
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/'));
  });
});

describe('session lifecycle', () => {
  const blurAndFocusAfter = (ms: number) => {
    const now = Date.now();
    const clock = vi.spyOn(Date, 'now');
    clock.mockReturnValue(now);
    act(() => void window.dispatchEvent(new Event('blur')));
    clock.mockReturnValue(now + ms);
    act(() => void window.dispatchEvent(new Event('focus')));
  };

  it('keeps the loaded page mounted behind a session-ended panel when the session ends', async () => {
    let expired = false;
    const api = fakeManagedApi({
      getMe: async () => {
        if (expired) throw new ApiError(401, 'session_expired', 'x', { code: 'session_expired' });
        return meWith('viewer');
      },
    });
    renderManaged('/', api);
    const heading = await screen.findByRole('heading', { name: 'Deployment sets' });
    expired = true;
    blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    expect(await screen.findByRole('heading', { name: 'Your session ended' })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('Your session ended. Sign in again.');
    expect(screen.getByRole('link', { name: 'Sign in again' })).toHaveAttribute('href', '/auth/login?return=%2F');
    // Still mounted, only hidden: nothing the user has open is lost.
    expect(heading).toBeInTheDocument();
    expect(heading.closest('[style*="display: none"]')).not.toBeNull();
  });

  it('keeps the page when the roles refresh fails for another reason', async () => {
    let down = false;
    const api = fakeManagedApi({
      getMe: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    renderManaged('/', api);
    await screen.findByRole('heading', { name: 'Deployment sets' });
    down = true;
    blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    await waitFor(() => expect(api.getMe).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole('heading', { name: 'Your session ended' })).toBeNull();
    expect(screen.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
  });

  it('refetches the roles when the window regains focus after five minutes, not before', async () => {
    const api = fakeManagedApi();
    renderManaged('/', api);
    await screen.findByRole('heading', { name: 'Deployment sets' });
    blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS - 1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    await waitFor(() => expect(api.getMe).toHaveBeenCalledTimes(2));
    expect(within(document.body).getByRole('heading', { name: 'Deployment sets' })).toBeInTheDocument();
  });
});
```

Create `apps/web-console/src/managed/guard.test.ts`:

```ts
import { describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import { fakeManagedApi } from '../test/fakeManagedApi';
import { guardManaged } from './guard';

const hooks = () => ({ onSessionEnded: vi.fn(), onForbidden: vi.fn() });

describe('guardManaged', () => {
  it('ends the session only on a 401 and always rethrows', async () => {
    const h = hooks();
    const api = guardManaged(fakeManagedApi({ getMe: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})) }), h);
    await expect(api.getMe()).rejects.toMatchObject({ status: 401 });
    expect(h.onSessionEnded).toHaveBeenCalledTimes(1);
    expect(h.onForbidden).not.toHaveBeenCalled();
  });

  it('refetches the roles on a 403 and keeps the session', async () => {
    const h = hooks();
    const api = guardManaged(fakeManagedApi({ getPolicy: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', {})) }), h);
    await expect(api.getPolicy('s')).rejects.toMatchObject({ status: 403 });
    expect(h.onForbidden).toHaveBeenCalledTimes(1);
    expect(h.onSessionEnded).not.toHaveBeenCalled();
  });

  it('does nothing for other failures, and passes arguments and results through', async () => {
    const h = hooks();
    const base = fakeManagedApi({ listNodes: async () => Promise.reject(new NoAnswer()) });
    const api = guardManaged(base, h);
    await expect(api.listNodes('s', { after: 'n1' })).rejects.toBeInstanceOf(NoAnswer);
    expect(base.listNodes).toHaveBeenCalledWith('s', { after: 'n1' });
    expect(h).toEqual({ onSessionEnded: expect.any(Function), onForbidden: expect.any(Function) });
    expect(h.onSessionEnded).not.toHaveBeenCalled();
    expect(h.onForbidden).not.toHaveBeenCalled();
    expect((await api.listAudit({ limit: 5 })).items.length).toBe(2);
  });

  it('leaves getSession and logout unguarded: the first is the check, the second ends it on purpose', async () => {
    const h = hooks();
    const api = guardManaged(
      fakeManagedApi({
        getSession: async () => Promise.reject(new ApiError(401, 'unauthenticated', 'x', {})),
        logout: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})),
      }),
      h,
    );
    await expect(api.getSession()).rejects.toBeDefined();
    await expect(api.logout('t')).rejects.toBeDefined();
    expect(h.onSessionEnded).not.toHaveBeenCalled();
  });
});
```

Create `apps/web-console/src/managed/managedNav.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { fakeManagedApi } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';
import { editReason, rootNavigation, setNavigation } from './managedNav';
import { isGroup } from '../shell/nav';

const flat = (role: Parameters<typeof setNavigation>[0]) =>
  setNavigation(role).flatMap((e) => (isGroup(e) ? e.children : [e]));

describe('setNavigation', () => {
  it('disables the editor families for a viewer with the role reason, and for an editor with the not-yet reason', () => {
    for (const path of ['/routes', '/upstreams', '/policies', '/reverse-proxy/entrypoints']) {
      expect(flat('viewer').find((i) => i.path === path)?.disabled).toBe('Requires editor role. Your role on this set: viewer.');
      expect(flat('editor').find((i) => i.path === path)?.disabled).toBe('Editing in the console is not available for managed deployment sets yet.');
    }
    expect(editReason(null)).toBe('Requires editor role. Your role on this set: none.');
  });

  it('disables the traffic map and keeps the rest', () => {
    const items = flat('admin');
    expect(items.find((i) => i.path === '/traffic')?.disabled).toMatch(/traffic map needs the draft view/);
    for (const path of ['/', '/configuration', '/activity', '/gateways/api-gateway', '/gateways/event-gateway', '/gateways/ai-gateway', '/gateways/networks']) {
      expect(items.find((i) => i.path === path)?.disabled).toBeUndefined();
    }
  });

  it('does not call Settings planned: it has a real page', () => {
    const settings = flat('viewer').find((i) => i.path === '/settings');
    expect(settings?.planned).toBeUndefined();
    expect(rootNavigation.map((e) => e.label)).toEqual(['Deployment sets', 'Activity', 'Settings']);
  });
});

describe('the managed sidebar', () => {
  it('shows disabled entries focusable, described by visible text, and never as a link or as planned', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({}, 'viewer'));
    const nav = await screen.findByRole('navigation', { name: 'Main navigation' });
    const routes = within(nav).getByRole('link', { name: /API Routes/ });
    expect(routes).toHaveAttribute('aria-disabled', 'true');
    expect(routes).toHaveAttribute('tabindex', '0');
    expect(routes).not.toHaveAttribute('href');
    expect(routes).toHaveAccessibleDescription('Requires editor role. Your role on this set: viewer.');
    expect(within(nav).getByRole('link', { name: 'Configuration' })).toHaveAttribute('href', '/sets/payments/configuration');
    // Plugins stays planned; the editor entries say permission, not planned.
    expect(within(nav).getAllByText('Planned').length).toBeGreaterThan(0);
    expect(within(routes).queryByText('Planned')).toBeNull();
  });
});
```

Create `apps/web-console/src/pages/managed/DeploymentSetsPage.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { fakeManagedApi, meWith, OTHER_SET_ID, SET_ID, setSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

describe('DeploymentSetsPage', () => {
  it('lists the visible sets with generation, draft version and the role on each', async () => {
    renderManaged('/', fakeManagedApi({}, 'publisher'));
    const table = await screen.findByRole('table', { name: 'Deployment sets you can see' });
    const rows = within(table).getAllByRole('row');
    expect(rows).toHaveLength(3);
    const first = within(rows[1]!);
    expect(first.getByRole('link', { name: 'payments' })).toHaveAttribute('href', '/sets/payments/');
    expect(first.getByText(SET_ID)).toBeInTheDocument();
    expect(first.getByText('Publisher')).toBeInTheDocument();
    expect(first.getByText('5')).toBeInTheDocument();
    const second = within(rows[2]!);
    expect(second.getByText('Nothing published')).toBeInTheDocument();
    expect(second.getByText('Viewer')).toBeInTheDocument();
  });

  it('puts the table in a labelled, focusable scroll region', async () => {
    renderManaged('/', fakeManagedApi());
    expect(await screen.findByRole('region', { name: 'Deployment sets you can see' })).toHaveAttribute('tabindex', '0');
  });

  it('filters by name or id and says when nothing matches', async () => {
    const { user } = renderManaged('/', fakeManagedApi());
    await screen.findByRole('table');
    await user.type(screen.getByRole('searchbox', { name: 'Search deployment sets' }), 'sea');
    expect(screen.queryByRole('link', { name: 'payments' })).toBeNull();
    expect(screen.getByRole('link', { name: 'search' })).toBeInTheDocument();
    await user.clear(screen.getByRole('searchbox'));
    await user.type(screen.getByRole('searchbox'), OTHER_SET_ID.slice(0, 8));
    expect(screen.getByRole('link', { name: 'search' })).toBeInTheDocument();
    await user.clear(screen.getByRole('searchbox'));
    await user.type(screen.getByRole('searchbox'), 'zzz');
    expect(screen.getByRole('status')).toHaveTextContent('No deployment set matches the search.');
  });

  it('renders a hostile set name as text, and encodes it in the link', async () => {
    const hostile = '<img src=x onerror=1>/..';
    const api = fakeManagedApi({
      listSets: async () => ({ items: [setSummary({ name: hostile })] }),
      getMe: async () => meWith('viewer', { set_roles: [{ set_id: SET_ID, name: hostile, role: 'viewer' }] }),
    });
    const { container } = renderManaged('/', api);
    const link = await screen.findByRole('link', { name: hostile });
    expect(link).toHaveAttribute('href', `/sets/${encodeURIComponent(hostile)}/`);
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.querySelector('img[onerror]')).toBeNull();
  });

  it('says plainly that the account has no access when the list is empty', async () => {
    renderManaged('/', fakeManagedApi({ listSets: async () => ({ items: [] }), getMe: async () => meWith(null, { set_roles: [] }) }));
    expect(await screen.findByText(/Your account has no access to any deployment set/)).toBeInTheDocument();
    expect(screen.queryByText(/Create the first deployment set/)).toBeNull();
  });

  it('adds the create-first hint for a global admin', async () => {
    renderManaged('/', fakeManagedApi({ listSets: async () => ({ items: [] }), getMe: async () => meWith(null, { global_role: 'admin', set_roles: [] }) }));
    expect(await screen.findByText(/Create the first deployment set/)).toBeInTheDocument();
  });

  it('disables New with the role it needs; for a global admin it says it is not available yet', async () => {
    const view = renderManaged('/', fakeManagedApi());
    const viewerButton = await screen.findByRole('button', { name: 'New deployment set' });
    expect(viewerButton).toHaveAttribute('aria-disabled', 'true');
    expect(viewerButton).toHaveAccessibleDescription('Requires the global admin role.');
    view.unmount();
    renderManaged('/', fakeManagedApi({ getMe: async () => meWith('viewer', { global_role: 'admin' }) }));
    const adminButton = await screen.findByRole('button', { name: 'New deployment set' });
    expect(adminButton).toHaveAccessibleDescription('Creating a deployment set from the console is not available yet.');
  });
});
```

Create `apps/web-console/src/test/fakeManagedApi.ts`:

```ts
import { vi } from 'vitest';
import type { ManagedApi } from '../managed/ManagedApi';
import type { AuditItem, FleetNode, ManagedRole, ManagedSession, Me, NodesResponse, RevisionSummary, RolloutDetail, RolloutPolicy, RolloutSummary, SetSummary } from '../managed/types';

export const SET_ID = '11111111-1111-4111-8111-111111111111';
export const OTHER_SET_ID = '22222222-2222-4222-8222-222222222222';
export const SHA = 'ab'.repeat(32);

export const session = (over: Partial<ManagedSession> = {}): ManagedSession => ({
  subject: 'user-1',
  display: 'Vera Viewer',
  csrf_token: 'csrf-1',
  expires_at: '2026-12-16T20:00:00Z',
  idle_expires_at: '2026-12-16T12:30:00Z',
  step_up_until: '2026-12-16T12:10:00Z',
  ...over,
});

export const setSummary = (over: Partial<SetSummary> = {}): SetSummary => ({
  id: SET_ID,
  name: 'payments',
  created_at: '2026-12-01T09:00:00Z',
  generation: 5,
  draft_version: 3,
  ...over,
});

export const meWith = (role: ManagedRole | null, over: Partial<Me> = {}): Me => ({
  issuer: 'https://idp.example',
  subject: 'user-1',
  global_role: null,
  set_roles: [
    { set_id: SET_ID, name: 'payments', role },
    { set_id: OTHER_SET_ID, name: 'search', role: 'viewer' },
  ],
  ...over,
});

export const node = (id: string, over: Partial<FleetNode> = {}): FleetNode => ({
  node_id: id,
  description: null,
  canary: false,
  cohort: false,
  connected: true,
  connected_at: '2026-12-16T10:00:00Z',
  last_seen_at: '2026-12-16T11:59:30Z',
  runtime_version: '1.0.0',
  capabilities: ['managed_staleness'],
  compatibility: 'compatible',
  missing_capabilities: [],
  certificate: { serial: '01', not_after: '2027-12-16T00:00:00Z' },
  active: { epoch: 1, generation: 5, content_sha256: SHA },
  desired: { epoch: 1, generation: 5, content_sha256: SHA },
  converged: true,
  stale_after: null,
  last_result: { status: 'ack', epoch: 1, generation: 5, at: '2026-12-16T11:00:00Z', errors: [] },
  ...over,
});

export const nodesResponse = (items: FleetNode[] = [node('a'), node('b')], over: Partial<NodesResponse> = {}): NodesResponse => ({
  desired: { set_id: SET_ID, epoch: 1, generation: 5, content_sha256: SHA },
  rollout: null,
  summary: { registered: items.length, connected: items.filter((n) => n.connected).length, converged: items.filter((n) => n.converged).length, refused: 0 },
  items,
  next_after: null,
  ...over,
});

export const revision = (generation: number, over: Partial<RevisionSummary> = {}): RevisionSummary => ({
  set_id: SET_ID,
  generation,
  content_sha256: `${generation}`.padStart(2, '0').repeat(32),
  draft_version: generation,
  published_by: 'pat-publisher',
  published_at: `2026-12-1${generation}T10:00:00Z`,
  kind: 'publish',
  rollback_of: null,
  max_stale_seconds: null,
  ...over,
});

export const rolloutSummary = (over: Partial<RolloutSummary> = {}): RolloutSummary => ({
  id: '33333333-3333-4333-8333-333333333333',
  state: 'promoted',
  mode: 'canary',
  target_generation: 5,
  baseline_generation: 4,
  cohort_size: 1,
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_at: '2026-12-16T09:30:00Z',
  ended_at: null,
  ...over,
});

export const rolloutDetail = (over: Partial<RolloutDetail> = {}): RolloutDetail => ({
  id: '33333333-3333-4333-8333-333333333333',
  set_id: SET_ID,
  state: 'promoted',
  mode: 'canary',
  version: 4,
  target: { generation: 5, content_sha256: SHA, kind: 'publish', rollback_of: null },
  baseline: { generation: 4, content_sha256: 'cd'.repeat(32) },
  soak_seconds: 600,
  gate_since: '2026-12-16T09:10:00Z',
  promote_after: '2026-12-16T09:20:00Z',
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_by: 'system:distributor',
  promoted_at: '2026-12-16T09:30:00Z',
  halted_by: null,
  ended_at: null,
  halt_reason: [],
  cohort: [],
  counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 },
  ...over,
});

export const policy = (over: Partial<RolloutPolicy> = {}): RolloutPolicy => ({
  set_id: SET_ID,
  canary_soak_seconds: 600,
  max_stale_seconds: null,
  version: 2,
  updated_by: 'ada-admin',
  updated_at: '2026-12-10T08:00:00Z',
  ...over,
});

export const auditItem = (id: number, over: Partial<AuditItem> = {}): AuditItem => ({
  id,
  ts: '2026-12-16T09:00:00Z',
  actor: 'pat-publisher',
  role: 'publisher',
  action: 'revision.publish',
  set_id: SET_ID,
  result: 'ok',
  request_id: '44444444-4444-4444-8444-444444444444',
  details: { generation: 5 },
  ...over,
});

/** A ManagedApi of `vi.fn`s with the data above; a test overrides what it cares about. */
export function fakeManagedApi(over: Partial<ManagedApi> = {}, role: ManagedRole | null = 'viewer'): { [K in keyof ManagedApi]: ReturnType<typeof vi.fn> & ManagedApi[K] } {
  const api: ManagedApi = {
    getSession: async () => session(),
    logout: async () => null,
    getMe: async () => meWith(role),
    listSets: async () => ({ items: [setSummary(), setSummary({ id: OTHER_SET_ID, name: 'search', generation: 0, draft_version: 0 })] }),
    getSet: async () => setSummary(),
    listRevisions: async () => ({ items: [revision(5), revision(4)], next_before: null }),
    getRevision: async (_id, generation) => ({ ...revision(generation), document: { version: 1 } }),
    listRollouts: async () => ({ items: [rolloutSummary()], next_before: null }),
    getRollout: async () => ({ rollout: rolloutDetail(), etag: '"4"', serverNow: Date.parse('2026-12-16T12:00:00Z') }),
    getPolicy: async () => policy(),
    listNodes: async () => nodesResponse(),
    listAudit: async () => ({ items: [auditItem(2), auditItem(1, { action: 'draft.update' })], next_before: null }),
    ...over,
  };
  return Object.fromEntries(Object.entries(api).map(([k, fn]) => [k, vi.fn(fn as (...a: never[]) => unknown)])) as never;
}
```

Create `apps/web-console/src/test/renderManaged.tsx`:

```tsx
import { render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { ManagedEnvProvider } from '../managed/ManagedContext';
import type { ManagedApi } from '../managed/ManagedApi';
import { rootRoutes, setRoutes } from '../managed/managedRoutes';

/**
 * Renders the managed console at `path` (a full URL: `/sets/payments/configuration` is inside the set
 * "payments", `/` is the set list) with a memory router that has the same basename main.tsx derives.
 */
export function renderManaged(path: string, api: ManagedApi, assign: (url: string) => void = () => undefined) {
  const match = /^\/sets\/([^/]+)/.exec(path);
  const basename = match ? `/sets/${match[1]}` : '';
  const setName = match ? decodeURIComponent(match[1]!) : null;
  const router = createMemoryRouter(setName === null ? rootRoutes() : setRoutes(setName), { initialEntries: [path], basename });
  const user = userEvent.setup();
  const utils = render(
    <ManagedEnvProvider env={{ api, assign }}>
      <RouterProvider router={router} />
    </ManagedEnvProvider>,
  );
  return { ...utils, router, user };
}
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/bootstrap.test.tsx src/managed src/pages/managed)
```

Expected:

```text
 ❯ src/managed/managedNav.test.tsx (0 test)
 ❯ src/managed/guard.test.ts (0 test)
 ❯ src/managed/ManagedRoot.test.tsx (0 test)
 ❯ src/pages/managed/DeploymentSetsPage.test.tsx (0 test)
 ❯ src/bootstrap.test.tsx (0 test)
 FAIL  src/bootstrap.test.tsx [ src/bootstrap.test.tsx ]
...
 Test Files  5 failed | 7 passed (12)
      Tests  67 passed (67)
```

- [ ] **Step 3: Implement**

Create `apps/web-console/src/bootstrap.tsx`:

```tsx
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router';
import { ApiProvider } from './api/ApiContext';
import { createHttpConsoleApi } from './api/client';
import { basenameFor, discoverMode, setNameOf } from './managed/discovery';
import { appRoutes } from './routes';

export interface BootDeps {
  fetch?: typeof fetch;
  pathname?: string;
  assign?: (url: string) => void;
}

/**
 * Starts the console. One look at `GET /api/auth/session` says whether the managed console server is behind
 * this origin; if so the router gets `/sets/<name>` as its basename and the managed routes. Otherwise it is
 * the local console or example mode, exactly as before.
 */
export async function mountConsole(root: HTMLElement, deps: BootDeps = {}) {
  const found = await discoverMode(deps.fetch);
  if (found.mode === 'managed') {
    // The managed console is its own chunk: local and example mode never download it.
    const [{ createManagedHttpApi }, { ManagedEnvProvider }, { rootRoutes, setRoutes }] = await Promise.all([
      import('./managed/ManagedApi'),
      import('./managed/ManagedContext'),
      import('./managed/managedRoutes'),
    ]);
    const basename = basenameFor(deps.pathname ?? window.location.pathname);
    const name = setNameOf(basename);
    const router = createBrowserRouter(name === null ? rootRoutes() : setRoutes(name), { basename });
    const env = { api: createManagedHttpApi(deps.fetch), assign: deps.assign ?? ((url: string) => window.location.assign(url)) };
    return createRoot(root).render(
      <StrictMode>
        <ManagedEnvProvider env={env}>
          <RouterProvider router={router} />
        </ManagedEnvProvider>
      </StrictMode>,
    );
  }
  return createRoot(root).render(
    <StrictMode>
      <ApiProvider api={createHttpConsoleApi()}>
        <RouterProvider router={createBrowserRouter(appRoutes)} />
      </ApiProvider>
    </StrictMode>,
  );
}
```

Patch `apps/web-console/src/i18n/managed.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/managed.ts b/apps/web-console/src/i18n/managed.ts
index 0c7336d..20204ec 100644
--- a/apps/web-console/src/i18n/managed.ts
+++ b/apps/web-console/src/i18n/managed.ts
@@ -66,6 +66,77 @@ export const managedStrings = {
     unreachableBlock: 'The control plane is not reachable. Configuration changes are not live.',
   },
 
+  signIn: {
+    title: 'Sign in',
+    intro: 'Sign in with your organisation account to manage deployment sets.',
+    button: 'Sign in with your organisation account',
+    panelNote: 'Managed console, signed in through your identity provider',
+    checking: 'Loading the console…',
+    failedTitle: 'The console could not load',
+    loadFailed: (message: string) => `The console could not load: ${message}`,
+    retry: 'Try again',
+    errors: {
+      state_invalid: 'The sign-in attempt expired or did not match this browser. Try again.',
+      idp_unavailable: 'Your identity provider is not reachable. Try again in a moment.',
+      login_cancelled: 'Sign-in was cancelled.',
+      access_denied: 'Your identity provider did not grant access.',
+      login_failed: 'Sign-in failed. Try again, or ask an administrator.',
+      too_many_sessions: 'The console has too many sessions open. Try again in a few minutes.',
+    } as Record<string, string>,
+    unknownError: 'Sign-in failed. Try again.',
+    sessionEndedTitle: 'Your session ended',
+    sessionEnded: 'Your session ended. Sign in again.',
+    signInAgain: 'Sign in again',
+    signOut: 'Sign out',
+    signingOut: 'Signing out…',
+  },
+
+  shell: {
+    workspace: 'Managed console',
+    setSwitcher: 'Deployment set',
+    allSets: 'All deployment sets',
+    roleOnSet: (role: string) => `Your role: ${role}`,
+    publish: 'Publish',
+    publishUnavailable: 'Publishing from the console is not available yet.',
+    userMenu: 'Account',
+    myAccess: 'My access',
+    loadingPage: 'Loading the page…',
+    noAccess: 'Your account has no access to any deployment set. Ask an administrator to grant a role in your identity provider.',
+    setNotFoundTitle: 'Deployment set not found',
+    setNotFound: (name: string) => `There is no deployment set named "${name}" that you can see.`,
+    backToSets: 'Back to deployment sets',
+  },
+
+  nav: {
+    editNeedsEditor: (role: string) => `Requires editor role. Your role on this set: ${role}.`,
+    editNotYet: 'Editing in the console is not available for managed deployment sets yet.',
+    trafficNotYet: 'The traffic map needs the draft view, which is not available for managed deployment sets yet.',
+    explain: 'Explain is not available for managed deployment sets yet.',
+    overview: 'Overview',
+  },
+
+  sets: {
+    title: 'Deployment sets',
+    new: 'New deployment set',
+    newNotYet: 'Creating a deployment set from the console is not available yet.',
+    createFirst: 'Create the first deployment set through the control-plane API.',
+    search: 'Search deployment sets',
+    tableLabel: 'Deployment sets you can see',
+    noMatch: 'No deployment set matches the search.',
+    nothingPublished: 'Nothing published',
+    columns: { name: 'Name', id: 'ID', role: 'Your role', generation: 'Generation', draft: 'Draft version' },
+  },
+
+  overview: {
+    facts: 'Deployment set',
+    id: 'ID',
+    generation: 'Generation',
+    draftVersion: 'Draft version',
+    created: 'Created',
+    yourRole: 'Your role on this set',
+    signedInAs: 'Signed in as',
+  },
+
   problems: {
     unauthenticated: 'You are not signed in.',
     session_expired: 'Your session ended. Sign in again.',
```

Patch `apps/web-console/src/local/AuthLayout.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/local/AuthLayout.tsx b/apps/web-console/src/local/AuthLayout.tsx
index b8b552b..73d2cc6 100644
--- a/apps/web-console/src/local/AuthLayout.tsx
+++ b/apps/web-console/src/local/AuthLayout.tsx
@@ -4,7 +4,7 @@ import { strings } from '../i18n/strings';
 import styles from './AuthPage.module.css';
 
 /** The pages before the console opens: a purple brand panel beside the card that holds the form. */
-export function AuthLayout({ children }: { children: ReactNode }) {
+export function AuthLayout({ children, note = strings.auth.panelNote }: { children: ReactNode; note?: string }) {
   return (
     <main className={styles.page}>
       <div className={styles.frame}>
@@ -12,7 +12,7 @@ export function AuthLayout({ children }: { children: ReactNode }) {
           <img src={mark} alt="" width={56} height={56} className={styles.logo} />
           <p className={styles.product}>{strings.product}</p>
           <p className={styles.subtitle}>{strings.productSubtitle}</p>
-          <p className={styles.panelNote}>{strings.auth.panelNote}</p>
+          <p className={styles.panelNote}>{note}</p>
         </div>
         {children}
       </div>
```

Patch `apps/web-console/src/main.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/main.tsx b/apps/web-console/src/main.tsx
index 27a170f..ff74b44 100644
--- a/apps/web-console/src/main.tsx
+++ b/apps/web-console/src/main.tsx
@@ -1,18 +1,7 @@
-import { StrictMode } from 'react';
-import { createRoot } from 'react-dom/client';
-import { createBrowserRouter, RouterProvider } from 'react-router';
-import { ApiProvider } from './api/ApiContext';
-import { createHttpConsoleApi } from './api/client';
-import { appRoutes } from './routes';
+import { mountConsole } from './bootstrap';
 import './styles/global.css';
 
 const root = document.getElementById('root');
 if (!root) throw new Error('#root element missing from index.html');
 
-createRoot(root).render(
-  <StrictMode>
-    <ApiProvider api={createHttpConsoleApi()}>
-      <RouterProvider router={createBrowserRouter(appRoutes)} />
-    </ApiProvider>
-  </StrictMode>,
-);
+void mountConsole(root);
```

Create `apps/web-console/src/managed/DisabledWithReason.tsx`:

```tsx
import { useId, type ReactNode } from 'react';
import buttons from '../ui/Button.module.css';
import styles from './Managed.module.css';

/**
 * A control the role cannot use, shown rather than hidden (spec section 7). It stays focusable
 * (`aria-disabled`, not `disabled`), does nothing when pressed and points at visible text that says why.
 */
export function DisabledWithReason({
  children,
  reason,
  variant = 'secondary',
}: {
  children: ReactNode;
  reason: string;
  variant?: 'primary' | 'secondary' | 'quiet' | 'danger';
}) {
  const id = useId();
  return (
    <span className={styles.disabledWrap}>
      <button
        type="button"
        aria-disabled="true"
        aria-describedby={id}
        className={`${buttons.button} ${buttons[variant]} ${styles.disabledControl}`}
        onClick={(event) => event.preventDefault()}
      >
        {children}
      </button>
      <span id={id} className={styles.disabledReason}>
        {reason}
      </span>
    </span>
  );
}
```

Patch `apps/web-console/src/managed/Managed.module.css` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/Managed.module.css b/apps/web-console/src/managed/Managed.module.css
index 8edd9c2..6eb533e 100644
--- a/apps/web-console/src/managed/Managed.module.css
+++ b/apps/web-console/src/managed/Managed.module.css
@@ -132,3 +132,40 @@
   display: grid;
   gap: var(--space-1);
 }
+.disabledWrap {
+  display: inline-flex;
+  flex-direction: column;
+  align-items: flex-start;
+  gap: var(--space-1);
+}
+.disabledControl {
+  opacity: 0.6;
+  cursor: not-allowed;
+}
+.signInLink {
+  display: inline-flex;
+  align-items: center;
+  justify-content: center;
+  min-height: var(--control-height);
+  padding: 0 var(--space-6);
+  border-radius: var(--radius-pill);
+  background: var(--color-primary);
+  color: var(--color-on-dark);
+  font-weight: 600;
+  text-decoration: none;
+}
+.signInLink:hover {
+  background: var(--color-primary-hover);
+}
+.signInLink:focus-visible {
+  outline: 3px solid var(--color-ink);
+  outline-offset: 2px;
+}
+.switcher select {
+  min-height: 32px;
+  border: 1px solid var(--color-control-border);
+  border-radius: var(--radius-control);
+  background: var(--color-surface);
+  color: var(--color-ink);
+  padding: 0 var(--space-3);
+}
```

Create `apps/web-console/src/managed/ManagedContext.tsx`:

```tsx
import { createContext, useContext, type ReactNode } from 'react';
import type { ManagedApi } from './ManagedApi';
import { canAtLeast } from './roles';
import type { ManagedRole, Me, SetSummary } from './types';

/** What the page needs from the outside: the API, and how to leave the single-page app (full navigation). */
export interface ManagedEnv {
  api: ManagedApi;
  assign: (url: string) => void;
}

const EnvContext = createContext<ManagedEnv | null>(null);

/** Null means this is not the managed console (local or example mode): `ConsoleRoot` checks it first. */
export function ManagedEnvProvider({ env, children }: { env: ManagedEnv | null; children: ReactNode }) {
  return <EnvContext.Provider value={env}>{children}</EnvContext.Provider>;
}

export function useManagedEnv(): ManagedEnv | null {
  return useContext(EnvContext);
}

/** The signed-in managed session (the `useLocalSession` pattern): null outside managed mode. */
export interface ManagedSessionValue {
  /** Calls through the guard: a 401 ends the session, a 403 refreshes the roles. */
  api: ManagedApi;
  subject: string;
  display: string;
  me: Me;
  sets: SetSummary[];
  /** The deployment set of the URL (`/sets/<name>`); null on the pages outside a set. */
  set: SetSummary | null;
  /** The role on the selected set; at the root, the global role. Null: no role. */
  role: ManagedRole | null;
  isGlobalAdmin: boolean;
  /** Refetches `/me` and the set list (after a 403, on focus after 5 minutes, "Refresh my access"). */
  refreshAccess: () => Promise<void>;
  /** The data of the last access refresh failed: shown as stale. */
  accessError: unknown;
  assign: (url: string) => void;
  logout: () => Promise<void>;
  canAtLeast: (required: ManagedRole) => boolean;
}

export const ManagedSessionContext = createContext<ManagedSessionValue | null>(null);

export function useManagedSession(): ManagedSessionValue | null {
  return useContext(ManagedSessionContext);
}

/** For managed pages, which only render inside the managed root. */
export function useRequiredManaged(): ManagedSessionValue {
  const value = useContext(ManagedSessionContext);
  if (!value) throw new Error('This page must be inside the managed console');
  return value;
}

/** The selected set; the pages inside a set only render when one is selected. */
export function useManagedSet(): { session: ManagedSessionValue; set: SetSummary } {
  const session = useRequiredManaged();
  if (!session.set) throw new Error('This page needs a selected deployment set');
  return { session, set: session.set };
}

export const roleOn = (me: Me, setId: string): ManagedRole | null => me.set_roles.find((entry) => entry.set_id === setId)?.role ?? null;

export const makeCanAtLeast = (role: ManagedRole | null) => (required: ManagedRole) => canAtLeast(role, required);
```

Create `apps/web-console/src/managed/ManagedRoot.tsx`:

```tsx
import { ChevronDown, LogOut, Menu as MenuIcon, UserRound } from 'lucide-react';
import { Activity, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button as AriaButton, Menu, MenuItem, MenuTrigger, Popover, type Key } from 'react-aria-components';
import { ApiError } from '../api/client';
import { managedStrings } from '../i18n/managed';
import { strings } from '../i18n/strings';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { AppShell } from '../shell/AppShell';
import { Sidebar } from '../shell/Sidebar';
import { Avatar } from '../shell/UserMenu';
import headerStyles from '../shell/Header.module.css';
import userStyles from '../shell/UserMenu.module.css';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { DisabledWithReason } from './DisabledWithReason';
import { guardManaged } from './guard';
import { ManagedSessionContext, makeCanAtLeast, roleOn, type ManagedEnv, type ManagedSessionValue } from './ManagedContext';
import { describeProblem, isSessionEnded } from './managedErrors';
import { rootNavigation, setNavigation } from './managedNav';
import { UntrustedText } from './untrusted';
import type { ManagedRole, ManagedSession, Me, SetSummary } from './types';
import styles from './Managed.module.css';

const t = managedStrings;

/** The roles are refetched on focus after this long (spec section 6.3). */
export const ACCESS_REFETCH_AFTER_MS = 5 * 60_000;
/** A burst of 403s refetches the roles once. */
const FORBIDDEN_REFETCH_GAP_MS = 30_000;

type Mode =
  | { kind: 'checking' }
  | { kind: 'signedOut'; loginUrl: string; error: string | null }
  | { kind: 'failed'; message: string }
  | { kind: 'ready'; session: ManagedSession; me: Me; sets: SetSummary[] };

/** The sign-in link: the console server's `login_url` with `return` set to the page the user was on. */
export function loginHref(loginUrl: string, location: Pick<Location, 'pathname' | 'search'>): string {
  const params = new URLSearchParams(location.search);
  params.delete('error');
  const rest = params.toString();
  const back = `${location.pathname}${rest ? `?${rest}` : ''}`;
  return `${loginUrl}?${new URLSearchParams({ return: back }).toString()}`;
}

function createCell() {
  let value = 0;
  return { get: () => value, set: (next: number) => void (value = next) };
}

async function loadAccess(env: ManagedEnv) {
  const [me, sets] = await Promise.all([env.api.getMe(), env.api.listSets()]);
  return { me, sets: sets.items };
}

/** The route element of every managed page: sign-in, the session lifecycle, and the shell around the outlet. */
export function ManagedRoot({ env, setName }: { env: ManagedEnv; setName: string | null }) {
  const [mode, setMode] = useState<Mode>({ kind: 'checking' });
  const [ended, setEnded] = useState(false);
  const [accessError, setAccessError] = useState<unknown>(null);
  const [signingOut, setSigningOut] = useState(false);
  // When the roles were last refreshed: a closure cell, like the local console's flags.
  const [lastRefetch] = useState(createCell);
  const blurredAt = useRef<number | null>(null);
  const modeRef = useRef(mode);
  useEffect(() => {
    modeRef.current = mode;
  });

  const load = useCallback(async (): Promise<Mode> => {
    try {
      const session = await env.api.getSession();
      const access = await loadAccess(env);
      return { kind: 'ready', session, ...access };
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        const code = new URLSearchParams(window.location.search).get('error');
        const loginUrl = typeof error.body.login_url === 'string' ? error.body.login_url : '/auth/login';
        return { kind: 'signedOut', loginUrl, error: code };
      }
      return { kind: 'failed', message: describeProblem(error).text };
    }
  }, [env]);
  const retry = useCallback(async () => {
    setMode({ kind: 'checking' });
    setMode(await load());
  }, [load]);

  useEffect(() => {
    let active = true;
    void load().then((next) => {
      if (active) setMode(next);
    });
    return () => {
      active = false;
    };
  }, [load]);

  const refreshAccess = useCallback(async () => {
    lastRefetch.set(Date.now());
    try {
      const access = await loadAccess(env);
      setAccessError(null);
      setMode((m) => (m.kind === 'ready' ? { ...m, ...access } : m));
    } catch (error) {
      if (isSessionEnded(error)) setEnded(true);
      else setAccessError(error);
    }
  }, [env, lastRefetch]);

  const onForbidden = useCallback(() => {
    if (Date.now() - lastRefetch.get() > FORBIDDEN_REFETCH_GAP_MS) void refreshAccess();
  }, [refreshAccess, lastRefetch]);
  const onSessionEnded = useCallback(() => setEnded(true), []);
  const guarded = useMemo(() => guardManaged(env.api, { onSessionEnded, onForbidden }), [env.api, onSessionEnded, onForbidden]);

  // Roles are refetched when the window gets focus after five minutes.
  useEffect(() => {
    const onBlur = () => void (blurredAt.current = Date.now());
    const onFocus = () => {
      const away = blurredAt.current;
      blurredAt.current = null;
      if (away !== null && Date.now() - away >= ACCESS_REFETCH_AFTER_MS && modeRef.current.kind === 'ready') void refreshAccess();
    };
    window.addEventListener('blur', onBlur);
    window.addEventListener('focus', onFocus);
    return () => {
      window.removeEventListener('blur', onBlur);
      window.removeEventListener('focus', onFocus);
    };
  }, [refreshAccess]);

  const csrf = mode.kind === 'ready' ? mode.session.csrf_token : '';
  const logout = useCallback(async () => {
    setSigningOut(true);
    let url: string | null = null;
    try {
      url = await env.api.logout(csrf);
    } catch {
      // The session may already be gone; either way the next page is the sign-in page.
    }
    env.assign(url ?? '/');
  }, [env, csrf]);

  if (mode.kind === 'checking') {
    return (
      <AuthLayout note={t.signIn.panelNote}>
        <div className={authStyles.card} aria-busy="true">
          <h1 className={authStyles.title}>{strings.local.checkingTitle}</h1>
          <p role="status" className={authStyles.intro}>
            {t.signIn.checking}
          </p>
        </div>
      </AuthLayout>
    );
  }
  if (mode.kind === 'signedOut') return <SignInPage loginUrl={mode.loginUrl} error={mode.error} />;
  if (mode.kind === 'failed') return <FailedPage message={mode.message} onRetry={retry} />;

  const selected = setName === null ? null : (mode.sets.find((s) => s.name === setName) ?? null);
  if (setName !== null && !selected) return <SetNotFoundPage name={setName} />;
  const role: ManagedRole | null = selected ? roleOn(mode.me, selected.id) : mode.me.global_role;

  const value: ManagedSessionValue = {
    api: guarded,
    subject: mode.session.subject,
    display: mode.session.display,
    me: mode.me,
    sets: mode.sets,
    set: selected,
    role,
    isGlobalAdmin: mode.me.global_role === 'admin',
    refreshAccess,
    accessError,
    assign: env.assign,
    logout,
    canAtLeast: makeCanAtLeast(role),
  };
  const entries = selected ? setNavigation(role) : rootNavigation;

  return (
    <>
      {ended && <SessionEndedPanel />}
      <Activity mode={ended ? 'hidden' : 'visible'}>
        <ManagedSessionContext.Provider value={value}>
          <AppShell
            sidebar={(variant, onNavigate) => <Sidebar entries={entries} variant={variant} onNavigate={onNavigate} />}
            header={(onOpenMenu) => <ManagedHeader value={value} onOpenMenu={onOpenMenu} signingOut={signingOut} />}
            banners={null}
          />
        </ManagedSessionContext.Provider>
      </Activity>
    </>
  );
}

function SignInPage({ loginUrl, error }: { loginUrl: string; error: string | null }) {
  const message = error ? (Object.hasOwn(t.signIn.errors, error) ? t.signIn.errors[error]! : t.signIn.unknownError) : null;
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.title}</h1>
        <p className={authStyles.intro}>{t.signIn.intro}</p>
        {message && (
          <p role="alert" className={authStyles.error}>
            {message}
          </p>
        )}
        <a className={styles.signInLink} href={loginHref(loginUrl, window.location)}>
          {t.signIn.button}
        </a>
      </div>
    </AuthLayout>
  );
}

function SessionEndedPanel() {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.sessionEndedTitle}</h1>
        <p role="alert" className={authStyles.notice}>
          {t.signIn.sessionEnded}
        </p>
        <a className={styles.signInLink} href={loginHref('/auth/login', window.location)}>
          {t.signIn.signInAgain}
        </a>
      </div>
    </AuthLayout>
  );
}

function FailedPage({ message, onRetry }: { message: string; onRetry: () => Promise<void> }) {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.failedTitle}</h1>
        <p role="alert" className={authStyles.error}>
          {t.signIn.loadFailed(message)}
        </p>
        <Button variant="primary" onPress={() => void onRetry()}>
          {t.signIn.retry}
        </Button>
      </div>
    </AuthLayout>
  );
}

function SetNotFoundPage({ name }: { name: string }) {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.shell.setNotFoundTitle}</h1>
        <p className={authStyles.intro}>{t.shell.setNotFound(name)}</p>
        <a className={styles.signInLink} href="/">
          {t.shell.backToSets}
        </a>
      </div>
    </AuthLayout>
  );
}

function ManagedHeader({ value, onOpenMenu, signingOut }: { value: ManagedSessionValue; onOpenMenu: () => void; signingOut: boolean }) {
  const roleText = value.role ? t.roles[value.role] : t.roles.none;
  const onAction = (key: Key) => {
    if (key === 'access') value.assign(value.set ? `/sets/${encodeURIComponent(value.set.name)}/settings` : '/settings');
    if (key === 'logout') void value.logout();
  };
  return (
    <header className={headerStyles.header}>
      <div className={headerStyles.topBar}>
        <button type="button" className={headerStyles.menuButton} onClick={onOpenMenu}>
          <MenuIcon aria-hidden="true" />
          <span className="visually-hidden">{strings.nav.openMenu}</span>
        </button>
        <div className={headerStyles.context}>
          <p className={headerStyles.workspace}>{t.shell.workspace}</p>
          <div className={headerStyles.badges}>
            <label className={styles.switcher}>
              <span className="visually-hidden">{t.shell.setSwitcher}</span>
              <select
                value={value.set?.name ?? ''}
                onChange={(event) => value.assign(event.target.value ? `/sets/${encodeURIComponent(event.target.value)}/` : '/')}
              >
                <option value="">{t.shell.allSets}</option>
                {value.sets.map((s) => (
                  <option key={s.id} value={s.name}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>
            <Badge tone="primary">{t.shell.roleOnSet(roleText)}</Badge>
          </div>
        </div>
        <div className={headerStyles.user}>
          <MenuTrigger>
            <AriaButton className={userStyles.trigger} isDisabled={signingOut}>
              <Avatar name={value.display} />
              <span className={userStyles.text}>
                <span className={userStyles.name}>
                  <span className="visually-hidden">{strings.shell.signedInAs}</span> <UntrustedText value={value.display} />
                </span>
              </span>
              <ChevronDown aria-hidden="true" className={userStyles.chevron} />
            </AriaButton>
            <Popover className={userStyles.popover} placement="bottom end" offset={8}>
              <Menu className={userStyles.menu} aria-label={t.shell.userMenu} onAction={onAction}>
                <MenuItem id="access" className={userStyles.item} textValue={t.shell.myAccess}>
                  <UserRound aria-hidden="true" />
                  {t.shell.myAccess}
                </MenuItem>
                <MenuItem id="logout" className={userStyles.item} textValue={t.signIn.signOut}>
                  <LogOut aria-hidden="true" />
                  {t.signIn.signOut}
                </MenuItem>
              </Menu>
            </Popover>
          </MenuTrigger>
        </div>
      </div>
      <div className={headerStyles.draftBar}>
        <div className={headerStyles.actions}>
          <DisabledWithReason variant="primary" reason={value.canAtLeast('publisher') ? t.shell.publishUnavailable : t.roles.requires('publisher', roleText.toLowerCase())}>
            {t.shell.publish}
          </DisabledWithReason>
        </div>
      </div>
    </header>
  );
}
```

Create `apps/web-console/src/managed/guard.ts`:

```ts
import { ApiError } from '../api/client';
import type { ManagedApi } from './ManagedApi';
import { isSessionEnded } from './managedErrors';

export interface GuardHooks {
  /** The console server answered 401: the session is gone. */
  onSessionEnded: () => void;
  /** The control plane answered 403: the role may have changed, refetch `/me`. */
  onForbidden: () => void;
}

/**
 * Wraps every call that needs a session. Only a 401 from the console server ends the session; a 403
 * from the control plane never does (it may mean the role changed, so the roles are refetched).
 * `getSession` and `logout` are not guarded: the first is the check itself, the second ends it on purpose.
 */
export function guardManaged(api: ManagedApi, hooks: GuardHooks): ManagedApi {
  const guard =
    <A extends unknown[], R>(call: (...args: A) => Promise<R>) =>
    async (...args: A): Promise<R> => {
      try {
        return await call(...args);
      } catch (error) {
        if (isSessionEnded(error)) hooks.onSessionEnded();
        else if (error instanceof ApiError && error.status === 403) hooks.onForbidden();
        throw error;
      }
    };
  return {
    getSession: () => api.getSession(),
    logout: (csrf) => api.logout(csrf),
    getMe: guard(() => api.getMe()),
    listSets: guard(() => api.listSets()),
    getSet: guard((id: string) => api.getSet(id)),
    listRevisions: guard((id: string, paging) => api.listRevisions(id, paging)),
    getRevision: guard((id: string, generation: number) => api.getRevision(id, generation)),
    listRollouts: guard((id: string, paging) => api.listRollouts(id, paging)),
    getRollout: guard((id: string, rolloutId: string) => api.getRollout(id, rolloutId)),
    getPolicy: guard((id: string) => api.getPolicy(id)),
    listNodes: guard((id: string, paging) => api.listNodes(id, paging)),
    listAudit: guard((query) => api.listAudit(query)),
  };
}
```

Create `apps/web-console/src/managed/managedNav.ts`:

```ts
import { Activity as ActivityIcon, Boxes, Settings } from 'lucide-react';
import { managedStrings } from '../i18n/managed';
import { navigation, type NavEntry, type NavGroup, type NavItem } from '../shell/nav';
import { canAtLeast } from './roles';
import type { ManagedRole } from './types';

const n = managedStrings.nav;

/** Why an editor entry is disabled: the role comes first; with the role, editing itself is not available yet (U3m-b). */
export function editReason(role: ManagedRole | null): string {
  return canAtLeast(role, 'editor') ? n.editNotYet : n.editNeedsEditor(role ?? 'none');
}

const EDITOR_PATHS = new Set(['/routes', '/upstreams', '/policies', '/reverse-proxy/entrypoints']);

const adapt = (entry: NavEntry, role: ManagedRole | null): NavEntry => {
  if ('children' in entry) {
    const group: NavGroup = { ...entry, children: entry.children.map((child) => adaptItem(child, role)) };
    return group;
  }
  return adaptItem(entry, role);
};

function adaptItem(item: NavItem, role: ManagedRole | null): NavItem {
  if (item.path === '/traffic') return { ...item, disabled: n.trafficNotYet };
  if (EDITOR_PATHS.has(item.path)) return { ...item, disabled: editReason(role) };
  // Settings has a real page in managed mode ("My access"), so it is no longer planned.
  if (item.path === '/settings') return { label: item.label, path: item.path, icon: item.icon };
  return item;
}

/** The sidebar inside a deployment set: the local entries with managed states (spec section 8). */
export function setNavigation(role: ManagedRole | null): NavEntry[] {
  return navigation.map((entry) => adapt(entry, role));
}

/** The sidebar outside a set: the set list, the audit trail of every visible set, and My access. */
export const rootNavigation: NavEntry[] = [
  { label: 'Deployment sets', path: '/', icon: Boxes },
  { label: 'Activity', path: '/activity', icon: ActivityIcon },
  { label: 'Settings', path: '/settings', icon: Settings },
];
```

Create `apps/web-console/src/managed/managedRoutes.tsx`:

```tsx
import type { RouteObject } from 'react-router';
import { DeploymentSetsPage } from '../pages/managed/DeploymentSetsPage';
import { SetOverviewPage } from '../pages/managed/SetOverviewPage';
import { gatewayRoutes } from '../pages/gateways/routes';
import { NotFoundPage } from '../pages/NotFoundPage';
import { PlannedPage } from '../pages/PlannedPage';
import { plannedItems } from '../shell/nav';
import { useManagedEnv } from './ManagedContext';
import { ManagedRoot } from './ManagedRoot';

function Entry({ setName }: { setName: string | null }) {
  const env = useManagedEnv();
  if (!env) throw new Error('The managed routes need a ManagedEnvProvider');
  return <ManagedRoot env={env} setName={setName} />;
}

/** Event Gateway, AI Gateway and Networks stay what they are in local mode (sample pages, no draft needed). */
const sampleGatewayRoutes = gatewayRoutes.filter((r) => /^gateways\/(event-gateway|ai-gateway|networks)/.test(r.path ?? ''));

const planned = plannedItems()
  .filter((item) => item.path !== '/settings')
  .map((item): RouteObject => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> }));

/** Outside a set (router basename ""): the set list, the audit trail of every visible set, My access. */
export function rootRoutes(): RouteObject[] {
  return [
    {
      element: <Entry setName={null} />,
      children: [
        { index: true, element: <DeploymentSetsPage /> },
        { path: '*', element: <NotFoundPage /> },
      ],
    },
  ];
}

/** Inside a set (router basename `/sets/<name>`). */
export function setRoutes(setName: string): RouteObject[] {
  return [
    {
      element: <Entry setName={setName} />,
      children: [
        { index: true, element: <SetOverviewPage /> },
        ...sampleGatewayRoutes,
        ...planned,
        { path: '*', element: <NotFoundPage /> },
      ],
    },
  ];
}
```

Create `apps/web-console/src/pages/managed/DeploymentSetsPage.tsx`:

```tsx
import { useId, useMemo, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { useRequiredManaged } from '../../managed/ManagedContext';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import styles from '../../managed/Managed.module.css';
import card from '../../ui/Card.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UntrustedText } from '../../managed/untrusted';
import { roleLabel } from './roleLabel';

const t = managedStrings.sets;

/** `/`: one row per deployment set the signed-in user can see. A row opens the set's console. */
export function DeploymentSetsPage() {
  const session = useRequiredManaged();
  const [search, setSearch] = useState('');
  const searchId = useId();
  const rows = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return session.sets.filter((s) => !needle || s.name.toLowerCase().includes(needle) || s.id.toLowerCase().includes(needle));
  }, [session.sets, search]);

  const newButton = (
    <DisabledWithReason variant="primary" reason={session.isGlobalAdmin ? t.newNotYet : managedStrings.roles.requiresGlobalAdmin}>
      {t.new}
    </DisabledWithReason>
  );

  return (
    <>
      <PageHeader title={t.title} actions={newButton} />
      {session.sets.length === 0 ? (
        <section className={card.card}>
          <p>{managedStrings.shell.noAccess}</p>
          {session.isGlobalAdmin && <p className={styles.muted}>{t.createFirst}</p>}
        </section>
      ) : (
        <section className={card.card} aria-label={t.title}>
          <div className={styles.row}>
            <label htmlFor={searchId}>{t.search}</label>
            <input id={searchId} type="search" value={search} onChange={(event) => setSearch(event.target.value)} />
          </div>
          <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
            <table className={styles.table}>
              <caption className="visually-hidden">{t.tableLabel}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.columns.name}</th>
                  <th scope="col">{t.columns.id}</th>
                  <th scope="col">{t.columns.role}</th>
                  <th scope="col">{t.columns.generation}</th>
                  <th scope="col">{t.columns.draft}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((set) => (
                  <tr key={set.id}>
                    <th scope="row">
                      <a href={`/sets/${encodeURIComponent(set.name)}/`}>
                        <UntrustedText value={set.name} />
                      </a>
                    </th>
                    <td className={styles.mono}>{set.id}</td>
                    <td>{roleLabel(session.me, set.id)}</td>
                    <td>{set.generation === 0 ? t.nothingPublished : set.generation}</td>
                    <td>{set.draft_version}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {rows.length === 0 && <p role="status">{t.noMatch}</p>}
          </div>
        </section>
      )}
    </>
  );
}
```

Create `apps/web-console/src/pages/managed/SetOverviewPage.tsx`:

```tsx
import { managedStrings } from '../../i18n/managed';
import { useManagedSet } from '../../managed/ManagedContext';
import { UntrustedText } from '../../managed/untrusted';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { Time } from './Time';

const t = managedStrings.overview;

/** `/sets/<name>/`: what this deployment set is. The fleet state and the open rollout are added by the nodes panel task. */
export function SetOverviewPage() {
  const { set, session } = useManagedSet();
  return (
    <>
      <PageHeader title={set.name} />
      <section className={card.card} aria-label={t.facts}>
        <dl className={view.facts}>
          <div>
            <dt>{t.id}</dt>
            <dd>{set.id}</dd>
          </div>
          <div>
            <dt>{t.generation}</dt>
            <dd>{set.generation === 0 ? managedStrings.sets.nothingPublished : set.generation}</dd>
          </div>
          <div>
            <dt>{t.draftVersion}</dt>
            <dd>{set.draft_version}</dd>
          </div>
          <div>
            <dt>{t.created}</dt>
            <dd>
              <Time value={set.created_at} />
            </dd>
          </div>
          <div>
            <dt>{t.yourRole}</dt>
            <dd>{session.role ? managedStrings.roles[session.role] : managedStrings.roles.none}</dd>
          </div>
          <div>
            <dt>{t.signedInAs}</dt>
            <dd>
              <UntrustedText value={session.display} />
            </dd>
          </div>
        </dl>
      </section>
    </>
  );
}
```

Create `apps/web-console/src/pages/managed/Time.tsx`:

```tsx
import { localTime, utcTime } from './format';

/** A time: local text, UTC in the title, machine-readable `dateTime`. */
export function Time({ value }: { value: string | null | undefined }) {
  if (!value) return <span>—</span>;
  return (
    <time dateTime={value} title={utcTime(value)}>
      {localTime(value)}
    </time>
  );
}
```

Create `apps/web-console/src/pages/managed/format.ts`:

```ts
import { strings } from '../../i18n/strings';

/** Local time for display; the UTC form goes in the `title` (spec section 16). */
export function localTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return new Intl.DateTimeFormat(strings.shell.locale, { dateStyle: 'medium', timeStyle: 'medium' }).format(date);
}

export function utcTime(iso: string | null | undefined): string {
  return iso ? new Date(iso).toISOString().replace('T', ' ').replace(/\.\d+Z$/, ' UTC') : '';
}

/** "about 5 minutes", "1 h 30 min": a human reading of a duration in seconds. */
export function humanDuration(seconds: number): string {
  if (seconds <= 0) return '0 s';
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.floor(seconds % 60);
  const parts = [d && `${d} d`, h && `${h} h`, m && `${m} min`, s && !d && !h && `${s} s`].filter(Boolean);
  return parts.join(' ');
}
```

Create `apps/web-console/src/pages/managed/roleLabel.ts`:

```ts
import { managedStrings } from '../../i18n/managed';
import { roleOn } from '../../managed/ManagedContext';
import type { Me } from '../../managed/types';

export function roleLabel(me: Me, setId: string): string {
  const role = roleOn(me, setId);
  return role ? managedStrings.roles[role] : managedStrings.roles.none;
}
```

Patch `apps/web-console/src/shell/AppShell.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/shell/AppShell.tsx b/apps/web-console/src/shell/AppShell.tsx
index 2e9755c..2c5c1e6 100644
--- a/apps/web-console/src/shell/AppShell.tsx
+++ b/apps/web-console/src/shell/AppShell.tsx
@@ -1,5 +1,5 @@
 import { X } from 'lucide-react';
-import { useState } from 'react';
+import { useState, type ReactNode } from 'react';
 import { Dialog, Modal, ModalOverlay } from 'react-aria-components';
 import { Outlet } from 'react-router';
 import { strings } from '../i18n/strings';
@@ -9,16 +9,22 @@ import { Header } from './Header';
 import { Sidebar } from './Sidebar';
 import styles from './AppShell.module.css';
 
-export function AppShell() {
+/** Managed mode swaps the sidebar, the top bar and the banners; local and example mode use the defaults. */
+export interface ShellParts {
+  sidebar?: (variant: 'rail' | 'drawer', onNavigate: (() => void) | undefined) => ReactNode;
+  header?: (onOpenMenu: () => void) => ReactNode;
+  banners?: ReactNode;
+}
+
+export function AppShell({ sidebar, header, banners }: ShellParts = {}) {
   const [drawerOpen, setDrawerOpen] = useState(false);
+  const renderSidebar = sidebar ?? ((variant, onNavigate) => <Sidebar variant={variant} onNavigate={onNavigate} />);
   return (
     <div className={styles.shell}>
       <a href="#main" className={styles.skipLink}>
         {strings.skipToContent}
       </a>
-      <aside className={styles.sidebar}>
-        <Sidebar />
-      </aside>
+      <aside className={styles.sidebar}>{renderSidebar('rail', undefined)}</aside>
 
       <ModalOverlay isOpen={drawerOpen} onOpenChange={setDrawerOpen} isDismissable className={styles.drawerOverlay}>
         <Modal className={styles.drawer}>
@@ -27,16 +33,20 @@ export function AppShell() {
               <X aria-hidden="true" />
               <span className="visually-hidden">{strings.nav.closeMenu}</span>
             </button>
-            <Sidebar variant="drawer" onNavigate={() => setDrawerOpen(false)} />
+            {renderSidebar('drawer', () => setDrawerOpen(false))}
           </Dialog>
         </Modal>
       </ModalOverlay>
 
       <div className={styles.main}>
-        <Header onOpenMenu={() => setDrawerOpen(true)} />
+        {header ? header(() => setDrawerOpen(true)) : <Header onOpenMenu={() => setDrawerOpen(true)} />}
         <main id="main" tabIndex={-1} className={styles.content}>
-          <RuntimeBanners />
-          <LocalBanners />
+          {banners ?? (
+            <>
+              <RuntimeBanners />
+              <LocalBanners />
+            </>
+          )}
           <Outlet />
         </main>
       </div>
```

Patch `apps/web-console/src/shell/Sidebar.module.css` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/shell/Sidebar.module.css b/apps/web-console/src/shell/Sidebar.module.css
index aa0d44a..e6ef9f6 100644
--- a/apps/web-console/src/shell/Sidebar.module.css
+++ b/apps/web-console/src/shell/Sidebar.module.css
@@ -171,3 +171,20 @@
 .active .planned {
   color: var(--color-muted);
 }
+
+/* Managed mode: an entry the role cannot open. Still focusable; the reason is visible text. */
+.disabled {
+  cursor: not-allowed;
+  opacity: 0.85;
+}
+.disabled:hover {
+  background: transparent;
+  color: var(--color-sidebar-muted);
+}
+.reason {
+  display: block;
+  font-size: 12px;
+  font-weight: 400;
+  line-height: 1.3;
+  color: var(--color-sidebar-muted);
+}
```

Patch `apps/web-console/src/shell/Sidebar.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/shell/Sidebar.tsx b/apps/web-console/src/shell/Sidebar.tsx
index 870fe45..65459d1 100644
--- a/apps/web-console/src/shell/Sidebar.tsx
+++ b/apps/web-console/src/shell/Sidebar.tsx
@@ -8,6 +8,21 @@ import styles from './Sidebar.module.css';
 
 function ItemLink({ item, onNavigate }: { item: NavItem; onNavigate?: () => void }) {
   const Icon = item.icon;
+  const reasonId = useId();
+  if (item.disabled) {
+    // Shown, not hidden, and still focusable: aria-disabled with the reason as visible text.
+    return (
+      <span role="link" tabIndex={0} aria-disabled="true" aria-describedby={reasonId} className={`${styles.link} ${styles.disabled}`}>
+        {Icon && <Icon aria-hidden="true" className={styles.icon} />}
+        <span className={styles.label}>
+          {item.label}
+          <span id={reasonId} className={styles.reason}>
+            {item.disabled}
+          </span>
+        </span>
+      </span>
+    );
+  }
   return (
     <NavLink
       to={item.path}
```

Patch `apps/web-console/src/shell/nav.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/shell/nav.ts b/apps/web-console/src/shell/nav.ts
index fc49a3d..d87f541 100644
--- a/apps/web-console/src/shell/nav.ts
+++ b/apps/web-console/src/shell/nav.ts
@@ -27,6 +27,8 @@ export interface NavItem {
   planned?: PlannedInfo;
   /** The page shows sample data only: it has no backend in this product yet (marked "Sample" in the sidebar). */
   sample?: boolean;
+  /** Managed mode: the entry is shown but cannot be opened; the text says why (permission, not "planned"). */
+  disabled?: string;
 }
 
 export interface NavGroup {
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/bootstrap.test.tsx src/managed src/pages/managed)
```

Expected:

```text
 Test Files  12 passed (12)
      Tests  101 passed (101)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  67 passed (67)
      Tests  805 passed (805)
```

This task changes what the production build contains, so build it too (the main chunk must stay under 800 kB; the managed code is a separate lazy chunk):

```bash
(cd apps/web-console && pnpm build)
```

Expected:

```text
ualClusterPage-BALHu6z7.js       6.28 kB │ gzip:   1.87 kB
dist/assets/ApiGatewayDetailPage-Di7S3C34.js     6.63 kB │ gzip:   1.85 kB
dist/assets/UpstreamEditorPage-B69W_fbh.js       6.69 kB │ gzip:   2.26 kB
dist/assets/AiModelsPage-Cuh5Eh7K.js             6.98 kB │ gzip:   2.20 kB
dist/assets/RouteEditorPage--DKK3KNN.js          7.73 kB │ gzip:   2.32 kB
dist/assets/PolicyEditorPage-D3TB8RrS.js         8.16 kB │ gzip:   3.05 kB
dist/assets/Tabs-CDY6YzIg.js                     8.25 kB │ gzip:   2.96 kB
dist/assets/GatewaysPage-B7lEaSJY.js             8.88 kB │ gzip:   2.68 kB
dist/assets/NetworksPage-DDhdggXy.js             9.11 kB │ gzip:   3.06 kB
dist/assets/AiDashboardPage-HyAepjHF.js          9.21 kB │ gzip:   2.74 kB
dist/assets/ConfigurationPage-RpIyVTuI.js       14.14 kB │ gzip:   4.73 kB
dist/assets/managedRoutes-D8U7jqSk.js           16.23 kB │ gzip:   5.51 kB
dist/assets/TrafficMapPage-Ch3lnKRw.js          24.69 kB │ gzip:   8.29 kB
dist/assets/FindInDraft-CMjzM-tg.js             58.41 kB │ gzip:  16.24 kB
dist/assets/index-w7441IYf.js                  770.86 kB │ gzip: 236.34 kB
✓ built in 509ms
$ node scripts/gen-types.mjs --check && tsc -p tsconfig.json && vite build
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/bootstrap.test.tsx \
  apps/web-console/src/bootstrap.tsx \
  apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/local/AuthLayout.tsx \
  apps/web-console/src/main.tsx \
  apps/web-console/src/managed/DisabledWithReason.tsx \
  apps/web-console/src/managed/Managed.module.css \
  apps/web-console/src/managed/ManagedContext.tsx \
  apps/web-console/src/managed/ManagedRoot.test.tsx \
  apps/web-console/src/managed/ManagedRoot.tsx \
  apps/web-console/src/managed/guard.test.ts \
  apps/web-console/src/managed/guard.ts \
  apps/web-console/src/managed/managedNav.test.tsx \
  apps/web-console/src/managed/managedNav.ts \
  apps/web-console/src/managed/managedRoutes.tsx \
  apps/web-console/src/pages/managed/DeploymentSetsPage.test.tsx \
  apps/web-console/src/pages/managed/DeploymentSetsPage.tsx \
  apps/web-console/src/pages/managed/SetOverviewPage.tsx \
  apps/web-console/src/pages/managed/Time.tsx \
  apps/web-console/src/pages/managed/format.ts \
  apps/web-console/src/pages/managed/roleLabel.ts \
  apps/web-console/src/shell/AppShell.tsx \
  apps/web-console/src/shell/Sidebar.module.css \
  apps/web-console/src/shell/Sidebar.tsx \
  apps/web-console/src/shell/nav.ts \
  apps/web-console/src/test/fakeManagedApi.ts \
  apps/web-console/src/test/renderManaged.tsx && git commit -m "feat(console): managed root with sign-in, session guard, set routing and the Deployment sets page"
```

---

### Task 11: Fleet state in the Deployment sets table and the set overview

Spec §8, §10, §14. Each set row and the set overview load the set's nodes and open rollout and show the derived badge. Per-row reads go through a limiter of two so a page of sets stays under the console server's six calls in flight per session; `loadFleet` pages the nodes (100 a page) and falls back to the nodes `summary` (refused count, generations histogram) when the first page is partial. Polled every 10 s with "Updated N s ago" and a stale banner; a state change is announced once through a polite status region.

**Files:**
- Create: `apps/web-console/src/managed/limiter.test.ts`, `apps/web-console/src/managed/limiter.ts`, `apps/web-console/src/managed/managedPaths.ts`, `apps/web-console/src/managed/ui.tsx`, `apps/web-console/src/managed/useSetFleet.ts`, `apps/web-console/src/pages/managed/fleetPages.test.tsx`
- Modify: `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/pages/managed/DeploymentSetsPage.tsx`, `apps/web-console/src/pages/managed/SetOverviewPage.tsx`

**Interfaces:**
- Consumes: Tasks 9 and 10.
- Produces:
  - `managed/limiter.ts`: `createLimiter(limit) -> {run<T>(task) => Promise<T>}`, `Limiter`. `managed/useSetFleet.ts`: `FLEET_POLL_MS = 10_000`, `NODES_PAGE = 100`, `FleetSnapshot`, `loadFleet(api, setId)`, `useSetFleet(api, set, {limiter?, enabled?}) -> SetFleet`. `managed/managedPaths.ts`: `setUrl(name, path?)`, `configurationPath`, `revisionsTabPath`, `rolloutsTabPath`, `policyTabPath`, `apiGatewayManagedPath`, `activityPath`, `settingsPath`, `revisionPath(generation)`, `rolloutPath(id)`.
  - `managed/ui.tsx`: `StatusBadge`, `FleetBadge({fleet, asOf?})`, `Announcer({text})`, `ProblemCard({error, onRetry?})`, `StaleBanner({stale})`, `Skeleton({label})`, `CopyValue({value, shown?, label})`, `LoadMore({paged})`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/limiter.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { createLimiter } from './limiter';

describe('createLimiter', () => {
  it('runs at most N tasks at once, in order, and keeps going after a failure', async () => {
    const limiter = createLimiter(2);
    let running = 0;
    let peak = 0;
    const order: number[] = [];
    const task = (n: number, fail = false) => () =>
      new Promise<number>((resolve, reject) => {
        running += 1;
        peak = Math.max(peak, running);
        order.push(n);
        setTimeout(() => {
          running -= 1;
          if (fail) reject(new Error('x'));
          else resolve(n);
        }, 5);
      });
    const results = await Promise.allSettled([1, 2, 3, 4, 5].map((n) => limiter.run(task(n, n === 2))));
    expect(peak).toBe(2);
    expect(order).toEqual([1, 2, 3, 4, 5]);
    expect(results.map((r) => r.status)).toEqual(['fulfilled', 'rejected', 'fulfilled', 'fulfilled', 'fulfilled']);
  });
});
```

Create `apps/web-console/src/pages/managed/fleetPages.test.tsx`:

```tsx
import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, node, nodesResponse, rolloutDetail, rolloutSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

describe('Deployment sets: fleet columns', () => {
  it('shows nodes connected of registered, the derived fleet state and the open rollout per row', async () => {
    const api = fakeManagedApi({
      listNodes: async (id) => (id.startsWith('1') ? nodesResponse([node('a'), node('b', { connected: false })]) : nodesResponse([])),
      listRollouts: async (id) => ({ items: id.startsWith('1') ? [rolloutSummary({ state: 'promoted' })] : [], next_before: null }),
    });
    renderManaged('/', api);
    const table = await screen.findByRole('table');
    const row = within(table).getByRole('link', { name: 'payments' }).closest('tr')!;
    await waitFor(() => expect(within(row).getByText('1 of 2')).toBeInTheDocument());
    expect(within(row).getByText('Stale')).toBeInTheDocument();
    expect(within(row).getByText('None open')).toBeInTheDocument();
    const other = within(table).getByRole('link', { name: 'search' }).closest('tr')!;
    // The generation column and the fleet badge both say it.
    await waitFor(() => expect(within(other).getAllByText('Nothing published')).toHaveLength(2));
    expect(within(other).getByText('0 of 0')).toBeInTheDocument();
  });

  it('reads at most two rows at a time', async () => {
    let running = 0;
    let peak = 0;
    const sets = Array.from({ length: 5 }, (_, i) => ({ id: `${i}0000000-0000-4000-8000-000000000000`, name: `s${i}`, created_at: '2026-12-01T00:00:00Z', generation: 1, draft_version: 1 }));
    const api = fakeManagedApi({
      listSets: async () => ({ items: sets }),
      listNodes: async () => {
        running += 1;
        peak = Math.max(peak, running);
        await new Promise((r) => setTimeout(r, 10));
        running -= 1;
        return nodesResponse([]);
      },
    });
    renderManaged('/', api);
    await waitFor(() => expect(api.listNodes).toHaveBeenCalledTimes(5));
    expect(peak).toBeLessThanOrEqual(2);
  });

  it('shows Unknown, never a success, when the first read of a row fails', async () => {
    const api = fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 'x', {})) });
    renderManaged('/', api);
    const row = (await screen.findByRole('link', { name: 'payments' })).closest('tr')!;
    await waitFor(() => expect(within(row).getByText('Status unavailable')).toBeInTheDocument());
    expect(within(row).queryByText('Active')).toBeNull();
  });
});

describe('Set overview', () => {
  it('shows Active only with the nodes-reported wording, the node counts and a link to the rollout', async () => {
    const api = fakeManagedApi({}, 'viewer');
    renderManaged('/sets/payments/', api);
    expect(await screen.findByText('Active on 2 of 2 nodes (reported by the nodes).')).toBeInTheDocument();
    expect(screen.getByText('2 registered, 2 connected, 2 on the desired revision')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View rollout' })).toHaveAttribute('href', '/sets/payments/configuration/rollouts/33333333-3333-4333-8333-333333333333');
  });

  it('uses the rollout detail for the canary gate time', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }),
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T09:10:00Z' }), etag: '"1"', serverNow: null }),
      listNodes: async () => nodesResponse([node('a', { cohort: true, canary: true }), node('b', { active: null, converged: false })]),
    });
    renderManaged('/sets/payments/', api);
    expect(await screen.findByText(/^Canary gate open since/)).toBeInTheDocument();
    expect(api.getRollout).toHaveBeenCalled();
  });

  it('shows a problem card with the request id and Try again when the fleet cannot be read', async () => {
    const api = fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(404, 'deployment_set_not_found', 'x', { request_id: 'req-9' })) });
    renderManaged('/sets/payments/', api);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('That deployment set does not exist, or you cannot see it.');
    expect(alert).toHaveTextContent('req-9');
    expect(within(alert).getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });
});
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/managed/limiter.test.ts src/pages/managed/fleetPages.test.tsx)
```

Expected:

```text
 ❯ src/managed/limiter.test.ts (0 test)
 ❯ src/pages/managed/fleetPages.test.tsx (6 tests | 6 failed) 60119ms
   ❯ Deployment sets: fleet columns (3)
     × shows nodes connected of registered, the derived fleet state and the open rollout per row 10056ms
     × reads at most two rows at a time 10009ms
     × shows Unknown, never a success, when the first read of a row fails 10018ms
...
 Test Files  2 failed (2)
      Tests  6 failed (6)
```

- [ ] **Step 3: Implement**

Patch `apps/web-console/src/i18n/managed.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/managed.ts b/apps/web-console/src/i18n/managed.ts
index 20204ec..a3bb79c 100644
--- a/apps/web-console/src/i18n/managed.ts
+++ b/apps/web-console/src/i18n/managed.ts
@@ -124,7 +124,11 @@ export const managedStrings = {
     tableLabel: 'Deployment sets you can see',
     noMatch: 'No deployment set matches the search.',
     nothingPublished: 'Nothing published',
-    columns: { name: 'Name', id: 'ID', role: 'Your role', generation: 'Generation', draft: 'Draft version' },
+    columns: { name: 'Name', id: 'ID', role: 'Your role', generation: 'Generation', draft: 'Draft version', nodes: 'Nodes connected', fleet: 'Fleet state', rollout: 'Open rollout' },
+    loading: 'Loading deployment sets…',
+    noRollout: 'None open',
+    nodesOf: (connected: number, registered: number) => `${connected} of ${registered}`,
+    nodesUnknown: '—',
   },
 
   overview: {
@@ -135,6 +139,14 @@ export const managedStrings = {
     created: 'Created',
     yourRole: 'Your role on this set',
     signedInAs: 'Signed in as',
+    fleetTitle: 'Fleet',
+    loadingFleet: 'Loading the fleet state…',
+    openRollout: 'Newest rollout',
+    noRollout: 'This set has no rollout yet.',
+    viewRollout: 'View rollout',
+    rolloutLine: (state: string, mode: string, generation: number) => `${state} (${mode}) for generation ${generation}`,
+    nodes: (registered: number, connected: number, converged: number) =>
+      `${registered} registered, ${connected} connected, ${converged} on the desired revision`,
   },
 
   problems: {
```

Create `apps/web-console/src/managed/limiter.ts`:

```ts
/**
 * Runs at most `limit` tasks at a time. The console server allows 6 calls in flight per session, so a table
 * whose rows each load their own status must queue them instead of firing them all at once.
 */
export function createLimiter(limit: number) {
  let running = 0;
  const queue: (() => void)[] = [];
  const next = () => {
    if (running >= limit) return;
    const start = queue.shift();
    if (start) {
      running += 1;
      start();
    }
  };
  return {
    run<T>(task: () => Promise<T>): Promise<T> {
      return new Promise<T>((resolve, reject) => {
        queue.push(() => {
          task().then(resolve, reject).finally(() => {
            running -= 1;
            next();
          });
        });
        next();
      });
    },
  };
}

export type Limiter = ReturnType<typeof createLimiter>;
```

Create `apps/web-console/src/managed/managedPaths.ts`:

```ts
/**
 * Paths inside a deployment set (the router's basename is `/sets/<name>`, so these never carry it).
 * IDs that come from the server are encoded into a single segment, as `paths.ts` does.
 */
const segment = encodeURIComponent;

export const setHomePath = '/';
export const configurationPath = '/configuration';
export const revisionsTabPath = '/configuration/revisions';
export const rolloutsTabPath = '/configuration/rollouts';
export const policyTabPath = '/configuration/policy';
export const apiGatewayManagedPath = '/gateways/api-gateway';
export const activityPath = '/activity';
export const settingsPath = '/settings';

export const revisionPath = (generation: number) => `/configuration/revisions/${segment(String(generation))}`;
export const rolloutPath = (id: string) => `/configuration/rollouts/${segment(id)}`;

/** Full URL of a set's console, for links from outside the set (a different router basename). */
export const setUrl = (name: string, path = '/') => `/sets/${segment(name)}${path === '/' ? '/' : path}`;
```

Create `apps/web-console/src/managed/ui.tsx`:

```tsx
import { CircleCheck, CircleHelp, Info, OctagonX, TriangleAlert, type LucideIcon } from 'lucide-react';
import { useState, type ReactNode } from 'react';
import { managedStrings } from '../i18n/managed';
import { Badge, type BadgeTone } from '../ui/Badge';
import { Button } from '../ui/Button';
import type { FleetState } from './fleet';
import { describeProblem } from './managedErrors';
import styles from './Managed.module.css';
import { UntrustedText } from './untrusted';

const ICONS: Record<BadgeTone, LucideIcon> = {
  success: CircleCheck,
  danger: OctagonX,
  warning: TriangleAlert,
  primary: Info,
  neutral: CircleHelp,
};

/** A status pill with an icon: colour is never the only signal. */
export function StatusBadge({ tone, children }: { tone: BadgeTone; children: ReactNode }) {
  const Icon = ICONS[tone];
  return (
    <Badge tone={tone} icon={<Icon aria-hidden="true" />}>
      {children}
    </Badge>
  );
}

/** The derived fleet state as a badge; `asOf` marks a stale view ("as of T"). */
export function FleetBadge({ fleet, asOf }: { fleet: FleetState; asOf?: string | null }) {
  return (
    <StatusBadge tone={fleet.tone}>
      {fleet.label}
      {asOf ? ` · ${managedStrings.fleet.asOf(asOf)}` : ''}
    </StatusBadge>
  );
}

/**
 * Announces a change of `text` once, politely, and nothing on first render or when it stays the same
 * (spec section 15: a badge transition is announced, the polling tick is not).
 */
export function Announcer({ text }: { text: string }) {
  const [previous, setPrevious] = useState(text);
  const [message, setMessage] = useState('');
  if (text !== previous) {
    setPrevious(text);
    setMessage(text);
  }
  return (
    <div role="status" className="visually-hidden">
      {message}
    </div>
  );
}

/** A problem from the console server or the control plane: our text, the code, the request id and Try again. */
export function ProblemCard({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const problem = describeProblem(error);
  const p = managedStrings.problems;
  return (
    <div role="alert" className={styles.problem}>
      <p>{problem.text}</p>
      <p className={styles.muted}>
        <code>{problem.code}</code>
        {problem.requestId && (
          <>
            {' · '}
            {p.requestId}: <UntrustedText value={problem.requestId} code />
          </>
        )}
      </p>
      {onRetry && (
        <Button variant="secondary" onPress={onRetry}>
          {p.tryAgain}
        </Button>
      )}
    </div>
  );
}

/** "Status may be out of date. Retrying…" above the page when the view is stale (spec section 14). */
export function StaleBanner({ stale }: { stale: boolean }) {
  if (!stale) return null;
  return (
    <div role="status" className={styles.banner}>
      <TriangleAlert aria-hidden="true" width={18} height={18} />
      <span>{managedStrings.polling.mayBeOutOfDate}</span>
    </div>
  );
}

/** Placeholder rows while the first answer is on its way. */
export function Skeleton({ label }: { label: string }) {
  return (
    <p role="status" aria-busy="true" className={styles.muted}>
      {label}
    </p>
  );
}
```

Create `apps/web-console/src/managed/useSetFleet.ts`:

```ts
import { useMemo } from 'react';
import { deriveFleetState, type FleetState } from './fleet';
import type { Limiter } from './limiter';
import type { ManagedApi } from './ManagedApi';
import { usePolled, type Polled } from './usePolled';
import type { NodesResponse, RolloutDetail, RolloutSummary } from './types';
import { localTime } from '../pages/managed/format';

export const FLEET_POLL_MS = 10_000;
export const NODES_PAGE = 100;

export interface FleetSnapshot {
  nodes: NodesResponse;
  /** The newest rollout, if the set has one. */
  rollout: RolloutSummary | null;
  /** The newest rollout's detail, read only while it is a canary (for the gate and the promotion time). */
  detail: RolloutDetail | null;
}

/** One read of everything the fleet state needs: nodes, the newest rollout and, for a canary, its detail. */
export async function loadFleet(api: ManagedApi, setId: string): Promise<FleetSnapshot> {
  const [nodes, rollouts] = await Promise.all([api.listNodes(setId, { limit: NODES_PAGE }), api.listRollouts(setId, { limit: 1 })]);
  const rollout = rollouts.items[0] ?? null;
  const detail = rollout?.state === 'canary' ? (await api.getRollout(setId, rollout.id)).rollout : null;
  return { nodes, rollout, detail };
}

export interface SetFleet extends Polled<FleetSnapshot> {
  fleet: FleetState | null;
}

/**
 * The derived fleet state of a set (spec section 10), polled every 10 s. With no data and a failed first
 * fetch it is Unknown; after that the last data stays and `stale` says it is old. `limiter` queues the
 * reads of a table's rows.
 */
export function useSetFleet(api: ManagedApi, set: { id: string; generation: number }, options: { limiter?: Limiter; enabled?: boolean } = {}): SetFleet {
  const { limiter, enabled = true } = options;
  const polled = usePolled(
    () => (limiter ? limiter.run(() => loadFleet(api, set.id)) : loadFleet(api, set.id)),
    `fleet:${set.id}`,
    { intervalMs: FLEET_POLL_MS, enabled },
  );
  const { data, error, updatedAt } = polled;
  const fleet = useMemo(() => {
    if (!data && error === null) return null;
    return deriveFleetState({
      generation: set.generation,
      rollout: data?.rollout ?? null,
      gateSince: data?.detail ? data.detail.gate_since : undefined,
      promoteAfter: data?.detail?.promote_after ?? null,
      nodes: data?.nodes ?? null,
      failed: error !== null,
      now: updatedAt ?? 0,
      formatTime: localTime,
    });
  }, [data, error, set.generation, updatedAt]);
  return { ...polled, fleet };
}
```

Patch `apps/web-console/src/pages/managed/DeploymentSetsPage.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/pages/managed/DeploymentSetsPage.tsx b/apps/web-console/src/pages/managed/DeploymentSetsPage.tsx
index 78a5903..f9c866b 100644
--- a/apps/web-console/src/pages/managed/DeploymentSetsPage.tsx
+++ b/apps/web-console/src/pages/managed/DeploymentSetsPage.tsx
@@ -1,24 +1,50 @@
 import { useId, useMemo, useState } from 'react';
 import { managedStrings } from '../../i18n/managed';
+import { createLimiter } from '../../managed/limiter';
 import { useRequiredManaged } from '../../managed/ManagedContext';
 import { DisabledWithReason } from '../../managed/DisabledWithReason';
 import styles from '../../managed/Managed.module.css';
+import { useSetFleet } from '../../managed/useSetFleet';
+import { usePolled } from '../../managed/usePolled';
+import { Announcer, FleetBadge, ProblemCard, StaleBanner } from '../../managed/ui';
+import { UntrustedText } from '../../managed/untrusted';
+import type { ManagedApi } from '../../managed/ManagedApi';
+import type { SetSummary } from '../../managed/types';
 import card from '../../ui/Card.module.css';
 import { PageHeader } from '../../ui/PageHeader';
-import { UntrustedText } from '../../managed/untrusted';
+import { localTime } from './format';
 import { roleLabel } from './roleLabel';
 
 const t = managedStrings.sets;
 
+/** Nodes, fleet state and open rollout of one row. Reads are queued so a long table stays under the console's limit of 6 in flight. */
+function FleetCells({ api, set, limiter }: { api: ManagedApi; set: SetSummary; limiter: ReturnType<typeof createLimiter> }) {
+  const { fleet, data, stale, updatedAt } = useSetFleet(api, set, { limiter });
+  const open = data?.rollout && ['canary', 'blocked', 'halted'].includes(data.rollout.state) ? data.rollout : null;
+  return (
+    <>
+      <td>{data ? t.nodesOf(data.nodes.summary.connected, data.nodes.summary.registered) : t.nodesUnknown}</td>
+      <td>
+        {fleet ? <FleetBadge fleet={fleet} asOf={stale && updatedAt ? localTime(new Date(updatedAt).toISOString()) : null} /> : t.nodesUnknown}
+        <Announcer text={fleet ? `${set.name}: ${fleet.label}` : ''} />
+      </td>
+      <td>{open ? `${open.state} (${open.mode})` : t.noRollout}</td>
+    </>
+  );
+}
+
 /** `/`: one row per deployment set the signed-in user can see. A row opens the set's console. */
 export function DeploymentSetsPage() {
   const session = useRequiredManaged();
   const [search, setSearch] = useState('');
+  const [limiter] = useState(() => createLimiter(2));
   const searchId = useId();
+  const list = usePolled(() => session.api.listSets(), 'sets', { intervalMs: 10_000 });
+  const sets = list.data?.items ?? session.sets;
   const rows = useMemo(() => {
     const needle = search.trim().toLowerCase();
-    return session.sets.filter((s) => !needle || s.name.toLowerCase().includes(needle) || s.id.toLowerCase().includes(needle));
-  }, [session.sets, search]);
+    return sets.filter((s) => !needle || s.name.toLowerCase().includes(needle) || s.id.toLowerCase().includes(needle));
+  }, [sets, search]);
 
   const newButton = (
     <DisabledWithReason variant="primary" reason={session.isGlobalAdmin ? t.newNotYet : managedStrings.roles.requiresGlobalAdmin}>
@@ -29,7 +55,9 @@ export function DeploymentSetsPage() {
   return (
     <>
       <PageHeader title={t.title} actions={newButton} />
-      {session.sets.length === 0 ? (
+      <StaleBanner stale={list.stale} />
+      {list.error !== null && !list.data && <ProblemCard error={list.error} onRetry={() => void list.refresh()} />}
+      {sets.length === 0 ? (
         <section className={card.card}>
           <p>{managedStrings.shell.noAccess}</p>
           {session.isGlobalAdmin && <p className={styles.muted}>{t.createFirst}</p>}
@@ -50,6 +78,9 @@ export function DeploymentSetsPage() {
                   <th scope="col">{t.columns.role}</th>
                   <th scope="col">{t.columns.generation}</th>
                   <th scope="col">{t.columns.draft}</th>
+                  <th scope="col">{t.columns.nodes}</th>
+                  <th scope="col">{t.columns.fleet}</th>
+                  <th scope="col">{t.columns.rollout}</th>
                 </tr>
               </thead>
               <tbody>
@@ -64,12 +95,14 @@ export function DeploymentSetsPage() {
                     <td>{roleLabel(session.me, set.id)}</td>
                     <td>{set.generation === 0 ? t.nothingPublished : set.generation}</td>
                     <td>{set.draft_version}</td>
+                    <FleetCells api={session.api} set={set} limiter={limiter} />
                   </tr>
                 ))}
               </tbody>
             </table>
             {rows.length === 0 && <p role="status">{t.noMatch}</p>}
           </div>
+          {list.updatedAt !== null && <p className={styles.muted}>{managedStrings.polling.updatedAgo(0)}</p>}
         </section>
       )}
     </>
```

Patch `apps/web-console/src/pages/managed/SetOverviewPage.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/pages/managed/SetOverviewPage.tsx b/apps/web-console/src/pages/managed/SetOverviewPage.tsx
index af020af..8fd87be 100644
--- a/apps/web-console/src/pages/managed/SetOverviewPage.tsx
+++ b/apps/web-console/src/pages/managed/SetOverviewPage.tsx
@@ -1,19 +1,50 @@
 import { managedStrings } from '../../i18n/managed';
 import { useManagedSet } from '../../managed/ManagedContext';
+import { rolloutPath } from '../../managed/managedPaths';
+import { useSetFleet } from '../../managed/useSetFleet';
+import { Announcer, FleetBadge, ProblemCard, Skeleton, StaleBanner } from '../../managed/ui';
 import { UntrustedText } from '../../managed/untrusted';
+import { Link } from 'react-router';
+import styles from '../../managed/Managed.module.css';
 import card from '../../ui/Card.module.css';
 import view from '../../ui/DataView.module.css';
 import { PageHeader } from '../../ui/PageHeader';
+import { localTime } from './format';
 import { Time } from './Time';
 
 const t = managedStrings.overview;
 
-/** `/sets/<name>/`: what this deployment set is. The fleet state and the open rollout are added by the nodes panel task. */
+/** `/sets/<name>/`: what this deployment set is, its fleet state (spec section 10) and its newest rollout. */
 export function SetOverviewPage() {
   const { set, session } = useManagedSet();
+  const { fleet, data, error, stale, updatedAt, refresh } = useSetFleet(session.api, set);
+  const asOf = stale && updatedAt ? localTime(new Date(updatedAt).toISOString()) : null;
   return (
     <>
-      <PageHeader title={set.name} />
+      <PageHeader title={set.name} badges={fleet ? <FleetBadge fleet={fleet} asOf={asOf} /> : undefined} />
+      <StaleBanner stale={stale} />
+      <Announcer text={fleet ? fleet.label : ''} />
+      <section className={card.card} aria-label={t.fleetTitle}>
+        <h2 className={card.cardTitle}>{t.fleetTitle}</h2>
+        {!fleet && error === null && <Skeleton label={t.loadingFleet} />}
+        {error !== null && !data && <ProblemCard error={error} onRetry={() => void refresh()} />}
+        {fleet && <p>{fleet.detail}</p>}
+        {data && (
+          <p className={styles.muted}>{t.nodes(data.nodes.summary.registered, data.nodes.summary.connected, data.nodes.summary.converged)}</p>
+        )}
+        {data && (
+          <p>
+            {data.rollout ? (
+              <>
+                {t.openRollout}: {t.rolloutLine(data.rollout.state, data.rollout.mode, data.rollout.target_generation)}{' '}
+                <Link to={rolloutPath(data.rollout.id)}>{t.viewRollout}</Link>
+              </>
+            ) : (
+              t.noRollout
+            )}
+          </p>
+        )}
+      </section>
       <section className={card.card} aria-label={t.facts}>
         <dl className={view.facts}>
           <div>
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/managed/limiter.test.ts src/pages/managed/fleetPages.test.tsx)
```

Expected:

```text
 Test Files  2 passed (2)
      Tests  7 passed (7)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  69 passed (69)
      Tests  812 passed (812)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/managed/limiter.test.ts \
  apps/web-console/src/managed/limiter.ts \
  apps/web-console/src/managed/managedPaths.ts \
  apps/web-console/src/managed/ui.tsx \
  apps/web-console/src/managed/useSetFleet.ts \
  apps/web-console/src/pages/managed/DeploymentSetsPage.tsx \
  apps/web-console/src/pages/managed/SetOverviewPage.tsx \
  apps/web-console/src/pages/managed/fleetPages.test.tsx && git commit -m "feat(console): show the derived fleet state per deployment set"
```

---

### Task 12: Configuration tabs and Revisions: list and read-only viewer

Spec §9 (read-only part), §11 (Revisions tab), D8, D21. The Configuration page has four tabs that are routes (`review`, `revisions`, `rollouts`, `policy`), so every tab, revision and rollout has a link that can be shared. Review & publish says in plain words that publishing is not available yet. Revisions pages with `before` and "Load more" (a failed page keeps the rows), shows kind, who, hash, the revision's staleness limit and a Current mark; the viewer shows the revision's facts, a structured summary, the changes against the current revision (the existing resource-level `diffDraft`) and the JSON with secret-looking keys masked. A pointer-level diff with golden fixtures against `diff.py` (D10) arrives with the editors in U3m-b.

**Files:**
- Create: `apps/web-console/src/managed/usePaged.ts`, `apps/web-console/src/pages/managed/ConfigurationLayout.tsx`, `apps/web-console/src/pages/managed/ReviewTab.tsx`, `apps/web-console/src/pages/managed/RevisionViewerPage.tsx`, `apps/web-console/src/pages/managed/RevisionsTab.tsx`, `apps/web-console/src/pages/managed/configuration.test.tsx`, `apps/web-console/src/pages/managed/revisionView.ts`
- Modify: `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/managed/managedRoutes.tsx`, `apps/web-console/src/managed/ui.tsx`

**Interfaces:**
- Consumes: Tasks 8 to 11.
- Produces:
  - `managed/usePaged.ts`: `usePaged<T>(load, key, idOf, cursorOf?) -> Paged<T>{items, next, loading, loadingMore, error, moreError, loadMore, refresh, updatedAt, stale}`.
  - `pages/managed/ConfigurationLayout.tsx` (`CONFIG_TABS`), `ReviewTab.tsx`, `RevisionsTab.tsx`, `RevisionViewerPage.tsx`, `revisionView.ts` (`asConfig`, `summarize`, `changesAgainst`, `maskedJson`, `SUMMARY_KEYS`); routes `configuration/{review,revisions,revisions/:generation,rollouts,policy}` added to `setRoutes`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/configuration.test.tsx`:

```tsx
import { cleanup, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, revision } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const doc = (routes: { id: string }[], extra: Record<string, unknown> = {}) => ({
  apiVersion: 'v1',
  kind: 'GatewayConfig',
  metadata: { name: 'x' },
  spec: { listeners: [{ id: 'http' }], routes, backends: [{ id: 'api', password: 'hunter2' }], policies: [], plugins: [], ...extra },
});

describe('Configuration tabs', () => {
  it('opens on Review & publish, says publishing is not available, and moves between tabs as routes', async () => {
    const { user, router } = renderManaged('/sets/payments/configuration', fakeManagedApi({}, 'publisher'));
    expect(await screen.findByRole('tab', { name: 'Review & publish', selected: true })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/sets/payments/configuration/review');
    expect(await screen.findByText(/Revisions, rollouts and the policy of this set are shown read-only/)).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Revisions' }));
    expect(router.state.location.pathname).toBe('/sets/payments/configuration/revisions');
    expect(await screen.findByRole('table', { name: 'Revisions, newest first' })).toBeInTheDocument();
  });
});

describe('Revisions tab', () => {
  it('lists revisions newest first with kind, who, hash and staleness limit, and marks the current one', async () => {
    const api = fakeManagedApi({
      listRevisions: async () => ({
        items: [revision(5, { kind: 'rollback', rollback_of: 3, max_stale_seconds: 3600 }), revision(4)],
        next_before: null,
      }),
    });
    renderManaged('/sets/payments/configuration/revisions', api);
    const table = await screen.findByRole('table', { name: 'Revisions, newest first' });
    const rows = within(table).getAllByRole('row');
    expect(within(rows[1]!).getByText(/Rollback · Rollback of generation 3/)).toBeInTheDocument();
    expect(within(rows[1]!).getByText('(Current)', { exact: false })).toBeInTheDocument();
    expect(within(rows[1]!).getByText('1 h')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('0505050505050505'.slice(0, 12))).toBeInTheDocument();
    expect(within(rows[2]!).getByText('No limit')).toBeInTheDocument();
    expect(within(rows[2]!).getByRole('link', { name: 'Open revision 4' })).toHaveAttribute('href', '/sets/payments/configuration/revisions/4');
    expect(api.listRevisions).toHaveBeenCalledWith(expect.any(String), { before: undefined, limit: 50 });
  });

  it('pages with Load more using the before cursor and keeps the rows when a page fails', async () => {
    let fail = false;
    const api = fakeManagedApi({
      listRevisions: async (_id, paging) => {
        if (paging?.before === 4) {
          if (fail) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
          return { items: [revision(3)], next_before: null };
        }
        return { items: [revision(5), revision(4)], next_before: 4 };
      },
    });
    const { user } = renderManaged('/sets/payments/configuration/revisions', api);
    await screen.findByRole('table');
    fail = true;
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    expect(screen.getAllByRole('row')).toHaveLength(3);
    fail = false;
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(screen.getAllByRole('row')).toHaveLength(4));
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });

  it('says there are no revisions, and shows a problem card with Try again on failure', async () => {
    const empty = renderManaged('/sets/payments/configuration/revisions', fakeManagedApi({ listRevisions: async () => ({ items: [], next_before: null }) }));
    expect(await screen.findByText(/No revisions yet/)).toBeInTheDocument();
    empty.unmount();
    let calls = 0;
    const api = fakeManagedApi({
      listRevisions: async () => {
        calls += 1;
        if (calls === 1) throw new ApiError(404, 'deployment_set_not_found', 'x', { request_id: 'rq-1' });
        return { items: [revision(2)], next_before: null };
      },
    });
    const { user } = renderManaged('/sets/payments/configuration/revisions', api);
    expect(await screen.findByRole('alert')).toHaveTextContent('rq-1');
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('table')).toBeInTheDocument();
  });

  it('renders a hostile publisher name as text', async () => {
    const hostile = '<img src=x onerror=alert(1)>';
    const api = fakeManagedApi({ listRevisions: async () => ({ items: [revision(5, { published_by: hostile })], next_before: null }) });
    const { container } = renderManaged('/sets/payments/configuration/revisions', api);
    expect(await screen.findByText(hostile)).toBeInTheDocument();
    expect(container.querySelector('img[src=x]')).toBeNull();
  });
});

describe('Revision viewer', () => {
  const api = () =>
    fakeManagedApi({
      getRevision: async (_id, generation) => ({
        ...revision(generation),
        document: generation === 5 ? doc([{ id: 'r1' }, { id: 'r2' }]) : doc([{ id: 'r1' }], { policies: [{ id: 'p1', token: 'abc' }] }),
      }),
    });

  it('shows the facts, the contents, the changes against the current revision and the masked document', async () => {
    renderManaged('/sets/payments/configuration/revisions/4', api());
    expect(await screen.findByRole('heading', { name: 'Revision 4' })).toBeInTheDocument();
    expect(await screen.findByText('Routes: 1')).toBeInTheDocument();
    expect(await screen.findByText('Policies: 1')).toBeInTheDocument();
    expect(await screen.findByText('Compared with generation 5, the current revision.')).toBeInTheDocument();
    expect(await screen.findByText(/Added · Policy/)).toBeInTheDocument();
    expect(await screen.findByText(/Removed · Route/)).toBeInTheDocument();
    const json = await screen.findByLabelText('Document');
    expect(json.textContent).toContain('••• masked');
    expect(json.textContent).not.toContain('hunter2');
    expect(json.textContent).not.toContain('"abc"');
  });

  it('says the current revision is current and shows no comparison', async () => {
    renderManaged('/sets/payments/configuration/revisions/5', api());
    expect(await screen.findByText('This is the current revision.')).toBeInTheDocument();
    expect(screen.queryByText('Changes against the current revision')).toBeNull();
  });

  it('reports an unreadable document, a missing revision and a malformed generation', async () => {
    renderManaged('/sets/payments/configuration/revisions/5', fakeManagedApi({ getRevision: async (_i, g) => ({ ...revision(g), document: 'nope' }) }));
    expect(await screen.findByText('The document of this revision could not be read.')).toBeInTheDocument();
    cleanup();
    renderManaged('/sets/payments/configuration/revisions/99', fakeManagedApi({ getRevision: async () => Promise.reject(new ApiError(404, 'revision_not_found', 'x', {})) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('That revision does not exist.');
    cleanup();
    renderManaged('/sets/payments/configuration/revisions/0x', fakeManagedApi());
    expect(await screen.findByRole('alert')).toHaveTextContent('That revision does not exist.');
  });
});
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/configuration.test.tsx)
```

Expected:

```text
 ❯ src/pages/managed/configuration.test.tsx (8 tests | 8 failed) 80066ms
   ❯ Configuration tabs (1)
     × opens on Review & publish, says publishing is not available, and moves between tabs as routes 10024ms
   ❯ Revisions tab (4)
     × lists revisions newest first with kind, who, hash and staleness limit, and marks the current one 10008ms
     × pages with Load more using the before cursor and keeps the rows when a page fails 10005ms
...
 Test Files  1 failed (1)
      Tests  8 failed (8)
```

- [ ] **Step 3: Implement**

Patch `apps/web-console/src/i18n/managed.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/managed.ts b/apps/web-console/src/i18n/managed.ts
index a3bb79c..9313e78 100644
--- a/apps/web-console/src/i18n/managed.ts
+++ b/apps/web-console/src/i18n/managed.ts
@@ -149,6 +149,64 @@ export const managedStrings = {
       `${registered} registered, ${connected} connected, ${converged} on the desired revision`,
   },
 
+  common: {
+    loadMore: 'Load more',
+    loadingMore: 'Loading…',
+    updatedAsOf: (time: string) => `As of ${time}`,
+    copy: (what: string) => `Copy ${what}`,
+    copied: 'Copied',
+    copyFailed: 'Copy failed',
+    none: '—',
+    back: 'Back',
+  },
+
+  config: {
+    title: 'Configuration',
+    tabs: 'Configuration sections',
+    reviewTab: 'Review & publish',
+    revisionsTab: 'Revisions',
+    rolloutsTab: 'Rollouts',
+    policyTab: 'Policy',
+    reviewIntro: 'Publishing from the console is not available yet. Revisions, rollouts and the policy of this set are shown read-only.',
+  },
+
+  revisions: {
+    title: 'Revisions',
+    tableLabel: 'Revisions, newest first',
+    loading: 'Loading revisions…',
+    empty: 'No revisions yet. Nothing has been published for this deployment set.',
+    columns: { generation: 'Generation', kind: 'Kind', by: 'Published by', at: 'Published at', hash: 'Content hash', stale: 'Staleness limit', draft: 'Draft version' },
+    kinds: { publish: 'Publish', rollback: 'Rollback' } as Record<string, string>,
+    rollbackOf: (generation: number) => `Rollback of generation ${generation}`,
+    noLimit: 'No limit',
+    current: 'Current',
+    open: (generation: number) => `Open revision ${generation}`,
+  },
+
+  revision: {
+    title: (generation: number) => `Revision ${generation}`,
+    isCurrent: 'This is the current revision.',
+    summary: 'What it contains',
+    summaryLabels: { listeners: 'Listeners', routes: 'Routes', backends: 'Upstreams', policies: 'Policies', plugins: 'Plugins' },
+    changes: 'Changes against the current revision',
+    changesIntro: (generation: number) => `Compared with generation ${generation}, the current revision.`,
+    noChanges: 'No differences from the current revision.',
+    changeKinds: { added: 'Added', changed: 'Changed', removed: 'Removed' },
+    groups: { listener: 'Listener', route: 'Route', upstream: 'Upstream', policy: 'Policy', plugin: 'Plugin', setting: 'Setting' },
+    json: 'Document',
+    jsonNote: 'Values under keys that look secret are masked. This is a heuristic, not a guarantee.',
+    unreadable: 'The document of this revision could not be read.',
+    loading: 'Loading the revision…',
+    contentHash: 'Content hash',
+    hash: 'content hash',
+    publishedBy: 'Published by',
+    publishedAt: 'Published at',
+    kind: 'Kind',
+    staleness: 'Staleness limit',
+    draftVersion: 'Draft version',
+    seconds: (n: number) => `${n} s`,
+  },
+
   problems: {
     unauthenticated: 'You are not signed in.',
     session_expired: 'Your session ended. Sign in again.',
```

Patch `apps/web-console/src/managed/managedRoutes.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/managedRoutes.tsx b/apps/web-console/src/managed/managedRoutes.tsx
index 8e920aa..fdead80 100644
--- a/apps/web-console/src/managed/managedRoutes.tsx
+++ b/apps/web-console/src/managed/managedRoutes.tsx
@@ -1,4 +1,9 @@
 import type { RouteObject } from 'react-router';
+import { ConfigurationLayout } from '../pages/managed/ConfigurationLayout';
+import { ReviewTab } from '../pages/managed/ReviewTab';
+import { RevisionsTab } from '../pages/managed/RevisionsTab';
+import { RevisionViewerPage } from '../pages/managed/RevisionViewerPage';
+import { Navigate } from 'react-router';
 import { DeploymentSetsPage } from '../pages/managed/DeploymentSetsPage';
 import { SetOverviewPage } from '../pages/managed/SetOverviewPage';
 import { gatewayRoutes } from '../pages/gateways/routes';
@@ -41,6 +46,16 @@ export function setRoutes(setName: string): RouteObject[] {
       element: <Entry setName={setName} />,
       children: [
         { index: true, element: <SetOverviewPage /> },
+        {
+          path: 'configuration',
+          element: <ConfigurationLayout />,
+          children: [
+            { index: true, element: <Navigate to="review" replace /> },
+            { path: 'review', element: <ReviewTab /> },
+            { path: 'revisions', element: <RevisionsTab /> },
+            { path: 'revisions/:generation', element: <RevisionViewerPage /> },
+          ],
+        },
         ...sampleGatewayRoutes,
         ...planned,
         { path: '*', element: <NotFoundPage /> },
```

Patch `apps/web-console/src/managed/ui.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/ui.tsx b/apps/web-console/src/managed/ui.tsx
index 1828b23..1a62c8b 100644
--- a/apps/web-console/src/managed/ui.tsx
+++ b/apps/web-console/src/managed/ui.tsx
@@ -1,4 +1,4 @@
-import { CircleCheck, CircleHelp, Info, OctagonX, TriangleAlert, type LucideIcon } from 'lucide-react';
+import { CircleCheck, CircleHelp, Copy, Info, OctagonX, TriangleAlert, type LucideIcon } from 'lucide-react';
 import { useState, type ReactNode } from 'react';
 import { managedStrings } from '../i18n/managed';
 import { Badge, type BadgeTone } from '../ui/Badge';
@@ -98,3 +98,43 @@ export function Skeleton({ label }: { label: string }) {
     </p>
   );
 }
+
+/** A value shown shortened with a button that copies the whole of it. The outcome is announced. */
+export function CopyValue({ value, shown, label }: { value: string; shown?: string; label: string }) {
+  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle');
+  const t = managedStrings.common;
+  const copy = async () => {
+    try {
+      await navigator.clipboard.writeText(value);
+      setState('copied');
+    } catch {
+      setState('failed');
+    }
+  };
+  return (
+    <span className={styles.row}>
+      <code title={value}>{shown ?? value}</code>
+      <Button variant="quiet" aria-label={t.copy(label)} onPress={() => void copy()}>
+        <Copy aria-hidden="true" />
+      </Button>
+      <span role="status" className="visually-hidden">
+        {state === 'copied' ? t.copied : state === 'failed' ? t.copyFailed : ''}
+      </span>
+    </span>
+  );
+}
+
+/** "Load more" below a paged table; a failure keeps the rows and says so. */
+export function LoadMore({ paged }: { paged: { next: number | null; loadingMore: boolean; moreError: unknown; loadMore: () => Promise<void> } }) {
+  if (paged.next === null && !paged.moreError) return null;
+  return (
+    <div className={styles.stack}>
+      {paged.moreError !== null && <ProblemCard error={paged.moreError} />}
+      {paged.next !== null && (
+        <Button variant="secondary" isDisabled={paged.loadingMore} onPress={() => void paged.loadMore()}>
+          {paged.loadingMore ? managedStrings.common.loadingMore : managedStrings.common.loadMore}
+        </Button>
+      )}
+    </div>
+  );
+}
```

Create `apps/web-console/src/managed/usePaged.ts`:

```ts
import { useCallback, useEffect, useState } from 'react';
import type { Page } from './types';

interface State<T> {
  /** The subject (`key`) these items belong to. */
  key: string;
  items: T[];
  next: number | null;
  error: unknown;
  /** The error of the last "Load more": what was loaded stays. */
  moreError: unknown;
  updatedAt: number | null;
}

export interface Paged<T> {
  items: T[];
  next: number | null;
  /** First page of this subject not here yet. */
  loading: boolean;
  loadingMore: boolean;
  error: unknown;
  moreError: unknown;
  /** Epoch ms of the last successful page one; a failed refresh keeps the data and shows it "as of" this time. */
  updatedAt: number | null;
  loadMore: () => Promise<void>;
  refresh: () => void;
}

/**
 * Newest-first pages with a `before` cursor and "Load more". `key` names the subject (a set and its
 * filters): a new key drops the old items. A failed refresh or Load more keeps what was loaded.
 * `idOf` removes a row that two overlapping pages both carry.
 */
export function usePaged<T>(load: (before: number | undefined) => Promise<Page<T>>, key: string, idOf: (item: T) => string | number, cursorOf?: (page: Page<T>) => number | null): Paged<T> {
  const [state, setState] = useState<State<T>>({ key: '', items: [], next: null, error: null, moreError: null, updatedAt: null });
  const [tick, setTick] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const nextOf = cursorOf ?? ((page: Page<T>) => page.next_before);

  useEffect(() => {
    let alive = true;
    load(undefined).then(
      (page) => {
        if (alive) setState({ key, items: page.items, next: nextOf(page), error: null, moreError: null, updatedAt: Date.now() });
      },
      (error: unknown) => {
        if (alive) setState((s) => ({ ...(s.key === key ? s : { key, items: [], next: null, updatedAt: null }), key, error, moreError: null }));
      },
    );
    return () => {
      alive = false;
    };
    // `load` and `nextOf` are fresh closures on every render; `key` and `tick` name the request.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, tick]);

  const loadMore = useCallback(async () => {
    if (state.key !== key || state.next === null) return;
    setLoadingMore(true);
    try {
      const page = await load(state.next);
      setState((s) => {
        if (s.key !== key) return s;
        const seen = new Set(s.items.map(idOf));
        return { ...s, items: [...s.items, ...page.items.filter((i) => !seen.has(idOf(i)))], next: nextOf(page), moreError: null };
      });
    } catch (error) {
      setState((s) => (s.key === key ? { ...s, moreError: error } : s));
    } finally {
      setLoadingMore(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, state.key, state.next]);

  const current = state.key === key;
  return {
    items: current ? state.items : [],
    next: current ? state.next : null,
    loading: !current,
    loadingMore,
    error: current ? state.error : null,
    moreError: current ? state.moreError : null,
    updatedAt: current ? state.updatedAt : null,
    loadMore,
    refresh: () => setTick((n) => n + 1),
  };
}
```

Create `apps/web-console/src/pages/managed/ConfigurationLayout.tsx`:

```tsx
import { useLocation, useNavigate, Outlet } from 'react-router';
import { Tab, TabList, TabPanel, Tabs, type Key } from 'react-aria-components';
import { managedStrings } from '../../i18n/managed';
import { configurationPath } from '../../managed/managedPaths';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';

const t = managedStrings.config;

/** The tabs of Configuration, in order. The tab id is the path segment under `/configuration`. */
export const CONFIG_TABS = [
  { id: 'review', label: t.reviewTab },
  { id: 'revisions', label: t.revisionsTab },
] as const;

/** Configuration › tabs. A tab is a route, so a rollout or a revision has a link that can be shared. */
export function ConfigurationLayout() {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const segment = pathname.replace(/^.*?\/configuration\/?/, '').split('/')[0] ?? '';
  const selected = CONFIG_TABS.some((tab) => tab.id === segment) ? segment : CONFIG_TABS[0].id;
  return (
    <>
      <PageHeader title={t.title} />
      <Tabs selectedKey={selected} onSelectionChange={(key: Key) => void navigate(`${configurationPath}/${String(key)}`)}>
        <TabList aria-label={t.tabs} className={view.tabList}>
          {CONFIG_TABS.map((tab) => (
            <Tab key={tab.id} id={tab.id} className={view.tab}>
              {tab.label}
            </Tab>
          ))}
        </TabList>
        <TabPanel id={selected} className={view.tabPanel}>
          <Outlet />
        </TabPanel>
      </Tabs>
    </>
  );
}
```

Create `apps/web-console/src/pages/managed/ReviewTab.tsx`:

```tsx
import { managedStrings } from '../../i18n/managed';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import card from '../../ui/Card.module.css';

/** Review & publish: publishing arrives with U3m-b; until then the tab says so and the button says why. */
export function ReviewTab() {
  const { session } = useManagedSet();
  const reason = session.canAtLeast('publisher')
    ? managedStrings.shell.publishUnavailable
    : managedStrings.roles.requires('publisher', session.role ?? 'none');
  return (
    <section className={card.card}>
      <p>{managedStrings.config.reviewIntro}</p>
      <DisabledWithReason variant="primary" reason={reason}>
        {managedStrings.shell.publish}
      </DisabledWithReason>
    </section>
  );
}
```

Create `apps/web-console/src/pages/managed/RevisionViewerPage.tsx`:

```tsx
import { useMemo } from 'react';
import { Link, useParams } from 'react-router';
import { ApiError } from '../../api/client';
import { managedStrings } from '../../i18n/managed';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionsTabPath } from '../../managed/managedPaths';
import { usePolled } from '../../managed/usePolled';
import { CopyValue, ProblemCard, Skeleton } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { humanDuration } from './format';
import { Time } from './Time';
import { asConfig, changesAgainst, maskedJson, summarize, SUMMARY_KEYS } from './revisionView';

const t = managedStrings.revision;

/** One revision, read-only: what it contains, how it differs from the current one, and its document. */
export function RevisionViewerPage() {
  const { generation: raw } = useParams();
  const { session, set } = useManagedSet();
  const generation = /^[1-9]\d{0,15}$/.test(raw ?? '') ? Number(raw) : null;
  const isCurrent = generation === set.generation;
  const read = usePolled(
    async () => {
      const revision = await session.api.getRevision(set.id, generation!);
      const current = isCurrent || set.generation === 0 ? null : await session.api.getRevision(set.id, set.generation).catch(() => null);
      return { revision, current };
    },
    `revision:${set.id}:${generation}`,
    { intervalMs: 60_000, enabled: generation !== null, done: () => true },
  );
  const data = read.data;
  const config = useMemo(() => (data ? asConfig(data.revision.document) : null), [data]);
  const against = useMemo(() => {
    const current = data?.current ? asConfig(data.current.document) : null;
    return config && current ? changesAgainst(current, config) : null;
  }, [config, data]);

  if (generation === null) return <ProblemCard error={new ApiError(404, 'revision_not_found', '', {})} />;
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title(generation)}>
      <div className={styles.row}>
        <Link to={revisionsTabPath}>{managedStrings.common.back}</Link>
        <h2 className={card.cardTitle}>{t.title(generation)}</h2>
      </div>
      {read.loading && read.error === null && <Skeleton label={t.loading} />}
      {read.error !== null && !data && <ProblemCard error={read.error} onRetry={() => void read.refresh()} />}
      {data && (
        <>
          {isCurrent && <p role="status">{t.isCurrent}</p>}
          <dl className={view.facts}>
            <div>
              <dt>{t.kind}</dt>
              <dd>
                {managedStrings.revisions.kinds[data.revision.kind ?? 'publish'] ?? data.revision.kind}
                {data.revision.rollback_of ? ` · ${managedStrings.revisions.rollbackOf(data.revision.rollback_of)}` : ''}
              </dd>
            </div>
            <div>
              <dt>{t.publishedBy}</dt>
              <dd>
                <UntrustedText value={data.revision.published_by} />
              </dd>
            </div>
            <div>
              <dt>{t.publishedAt}</dt>
              <dd>
                <Time value={data.revision.published_at} />
              </dd>
            </div>
            <div>
              <dt>{t.contentHash}</dt>
              <dd>
                <CopyValue value={data.revision.content_sha256} shown={data.revision.content_sha256.slice(0, 12)} label={t.hash} />
              </dd>
            </div>
            <div>
              <dt>{t.staleness}</dt>
              <dd>{data.revision.max_stale_seconds ? humanDuration(data.revision.max_stale_seconds) : managedStrings.revisions.noLimit}</dd>
            </div>
            <div>
              <dt>{t.draftVersion}</dt>
              <dd>{data.revision.draft_version}</dd>
            </div>
          </dl>
          {!config && <p role="alert" className={styles.problem}>{t.unreadable}</p>}
          {config && (
            <>
              <h3>{t.summary}</h3>
              <ul className={styles.strip}>
                {SUMMARY_KEYS.map((key) => (
                  <li key={key}>
                    {t.summaryLabels[key]}: {summarize(config)[key]}
                  </li>
                ))}
              </ul>
              {!isCurrent && against && (
                <>
                  <h3>{t.changes}</h3>
                  <p className={styles.muted}>{t.changesIntro(set.generation)}</p>
                  {against.length === 0 ? (
                    <p>{t.noChanges}</p>
                  ) : (
                    <ul>
                      {against.map((change) => (
                        <li key={`${change.group}:${change.id}`}>
                          {t.changeKinds[change.change]} · {t.groups[change.group]} <UntrustedText value={change.id} code />
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              )}
              <details>
                <summary>{t.json}</summary>
                <p className={styles.muted}>{t.jsonNote}</p>
                <pre className={`${styles.mono} ${styles.region}`} tabIndex={0} aria-label={t.json}>
                  {maskedJson(data.revision.document)}
                </pre>
              </details>
            </>
          )}
        </>
      )}
    </section>
  );
}
```

Create `apps/web-console/src/pages/managed/RevisionsTab.tsx`:

```tsx
import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionPath } from '../../managed/managedPaths';
import { usePaged } from '../../managed/usePaged';
import { CopyValue, LoadMore, ProblemCard, Skeleton } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import type { RevisionSummary } from '../../managed/types';
import card from '../../ui/Card.module.css';
import { humanDuration, localTime } from './format';
import { Time } from './Time';

const t = managedStrings.revisions;

/** Revisions, newest first (list only; the actions come with U3m-b and U3m-c). */
export function RevisionsTab() {
  const { session, set } = useManagedSet();
  const paged = usePaged<RevisionSummary>((before) => session.api.listRevisions(set.id, { before, limit: 50 }), `revisions:${set.id}`, (r) => r.generation);
  const asOf = paged.error !== null && paged.updatedAt !== null ? localTime(new Date(paged.updatedAt).toISOString()) : null;
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
      {paged.loading && paged.error === null && <Skeleton label={t.loading} />}
      {paged.error !== null && <ProblemCard error={paged.error} onRetry={paged.refresh} />}
      {asOf && <p className={styles.muted}>{managedStrings.common.updatedAsOf(asOf)}</p>}
      {!paged.loading && paged.error === null && paged.items.length === 0 && <p role="status">{t.empty}</p>}
      {paged.items.length > 0 && (
        <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
          <table className={styles.table}>
            <caption className="visually-hidden">{t.tableLabel}</caption>
            <thead>
              <tr>
                <th scope="col">{t.columns.generation}</th>
                <th scope="col">{t.columns.kind}</th>
                <th scope="col">{t.columns.by}</th>
                <th scope="col">{t.columns.at}</th>
                <th scope="col">{t.columns.hash}</th>
                <th scope="col">{t.columns.stale}</th>
                <th scope="col">{t.columns.draft}</th>
              </tr>
            </thead>
            <tbody>
              {paged.items.map((revision) => (
                <tr key={revision.generation}>
                  <th scope="row">
                    <Link to={revisionPath(revision.generation)} aria-label={t.open(revision.generation)}>
                      {revision.generation}
                    </Link>
                    {revision.generation === set.generation && <> ({t.current})</>}
                  </th>
                  <td>
                    {t.kinds[revision.kind ?? 'publish'] ?? revision.kind}
                    {revision.rollback_of ? ` · ${t.rollbackOf(revision.rollback_of)}` : ''}
                  </td>
                  <td>
                    <UntrustedText value={revision.published_by} />
                  </td>
                  <td>
                    <Time value={revision.published_at} />
                  </td>
                  <td>
                    <CopyValue value={revision.content_sha256} shown={revision.content_sha256.slice(0, 12)} label={managedStrings.revision.hash} />
                  </td>
                  <td>{revision.max_stale_seconds ? humanDuration(revision.max_stale_seconds) : t.noLimit}</td>
                  <td>{revision.draft_version}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <LoadMore paged={paged} />
    </section>
  );
}
```

Create `apps/web-console/src/pages/managed/revisionView.ts`:

```ts
import type { GatewayConfig } from '../../contract/native-config';
import { diffDraft, type DraftChange } from '../../draft/diff';
import { maskSecrets } from '../../managed/untrusted';

/** The native configuration inside a revision, or null when the document is not shaped like one. */
export function asConfig(document: unknown): GatewayConfig | null {
  if (!document || typeof document !== 'object') return null;
  const spec = (document as { spec?: unknown }).spec;
  if (!spec || typeof spec !== 'object') return null;
  const s = spec as Record<string, unknown>;
  for (const key of ['listeners', 'routes', 'backends', 'policies', 'plugins']) {
    if (s[key] !== undefined && !Array.isArray(s[key])) return null;
  }
  const filled = { ...s };
  for (const key of ['listeners', 'routes', 'backends', 'policies', 'plugins']) filled[key] = (s[key] as unknown[] | undefined) ?? [];
  return { ...(document as object), spec: filled } as unknown as GatewayConfig;
}

export const SUMMARY_KEYS = ['listeners', 'routes', 'backends', 'policies', 'plugins'] as const;

export function summarize(config: GatewayConfig): Record<(typeof SUMMARY_KEYS)[number], number> {
  return Object.fromEntries(SUMMARY_KEYS.map((key) => [key, config.spec[key].length])) as Record<(typeof SUMMARY_KEYS)[number], number>;
}

/** What `revision` changes compared with `current`: the console's resource-level diff (pointer-level diff is U3m-b). */
export function changesAgainst(current: GatewayConfig, revision: GatewayConfig): DraftChange[] {
  return diffDraft(current, revision);
}

/** The document as text, with values under secret-looking keys masked (D21). */
export function maskedJson(document: unknown): string {
  return JSON.stringify(maskSecrets(document), null, 2);
}
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/configuration.test.tsx)
```

Expected:

```text
 Test Files  1 passed (1)
      Tests  8 passed (8)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  70 passed (70)
      Tests  820 passed (820)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/managed/managedRoutes.tsx \
  apps/web-console/src/managed/ui.tsx \
  apps/web-console/src/managed/usePaged.ts \
  apps/web-console/src/pages/managed/ConfigurationLayout.tsx \
  apps/web-console/src/pages/managed/ReviewTab.tsx \
  apps/web-console/src/pages/managed/RevisionViewerPage.tsx \
  apps/web-console/src/pages/managed/RevisionsTab.tsx \
  apps/web-console/src/pages/managed/configuration.test.tsx \
  apps/web-console/src/pages/managed/revisionView.ts && git commit -m "feat(console): Configuration tabs, revisions list and read-only revision viewer"
```

---

### Task 13: Rollouts tab and rollout detail

Spec §11 (Rollouts tab, rollout detail without actions), §14, §15. The list pages by `before`. The detail polls every 5 s until the rollout is settled (superseded, halted, or promoted with every node on target), explains the state in one sentence, shows the progress strip (the last step completes only in the §10 Active state), the gate and soak as absolute times with an advisory countdown computed from the response's `Date` header, the cohort table, the counts as numbers and a bar list with its table, the halt reasons (`MANUAL_HALT` as "Halted by a publisher") and a 404 page with a way back. State changes are announced once.

**Files:**
- Create: `apps/web-console/src/managed/useNow.ts`, `apps/web-console/src/pages/managed/RolloutDetailPage.tsx`, `apps/web-console/src/pages/managed/RolloutStateBadge.tsx`, `apps/web-console/src/pages/managed/RolloutsTab.tsx`, `apps/web-console/src/pages/managed/rollouts.test.tsx`
- Modify: `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/managed/managedRoutes.tsx`, `apps/web-console/src/pages/managed/ConfigurationLayout.tsx`

**Interfaces:**
- Consumes: Tasks 8 to 12; `ManagedApi.getRollout` returns `{rollout, etag, serverNow}`.
- Produces:
  - `managed/useNow.ts`: `useNow(intervalMs = 15_000) -> number`. `pages/managed/RolloutsTab.tsx`, `RolloutDetailPage.tsx`, `RolloutStateBadge.tsx`; routes `configuration/rollouts` and `configuration/rollouts/:rolloutId`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/rollouts.test.tsx`:

```tsx
import { cleanup, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, node, nodesResponse, rolloutDetail, rolloutSummary, SHA } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';
import type { RolloutDetail } from '../../managed/types';
import { isSettled, progressSteps } from './RolloutDetailPage';

const ID = '33333333-3333-4333-8333-333333333333';
const PATH = `/sets/payments/configuration/rollouts/${ID}`;
const read = (over: Partial<RolloutDetail>) => async () => ({ rollout: rolloutDetail(over), etag: '"4"', serverNow: Date.parse('2026-12-16T12:00:00Z') });

describe('Rollouts tab', () => {
  it('lists rollouts with state, mode, generations, cohort and times, each a link', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({
        items: [rolloutSummary({ state: 'halted', ended_at: '2026-12-16T09:45:00Z' }), rolloutSummary({ id: '55555555-5555-4555-8555-555555555555', state: 'superseded', target_generation: 4, baseline_generation: null, mode: 'immediate' })],
        next_before: null,
      }),
    });
    renderManaged('/sets/payments/configuration/rollouts', api);
    const table = await screen.findByRole('table', { name: 'Rollouts, newest first' });
    const rows = within(table).getAllByRole('row');
    expect(within(rows[1]!).getByText('Halted')).toBeInTheDocument();
    expect(within(rows[1]!).getByRole('link', { name: 'Open the rollout of generation 5' })).toHaveAttribute('href', `/sets/payments/configuration/rollouts/${ID}`);
    expect(within(rows[2]!).getByText('Immediate')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('None')).toBeInTheDocument();
  });

  it('shows the empty state and a problem card', async () => {
    renderManaged('/sets/payments/configuration/rollouts', fakeManagedApi({ listRollouts: async () => ({ items: [], next_before: null }) }));
    expect(await screen.findByText('No rollouts yet.')).toBeInTheDocument();
    cleanup();
    renderManaged('/sets/payments/configuration/rollouts', fakeManagedApi({ listRollouts: async () => Promise.reject(new ApiError(503, 'database_unavailable', 'x', {})) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane database is not available.');
  });
});

describe('progress steps', () => {
  const steps = (over: Partial<RolloutDetail>, active = false) => Object.fromEntries(progressSteps(rolloutDetail(over), active).map((s) => [s.id, s.state]));

  it('has the soak current in a canary and the last step done only when the fleet is Active', () => {
    expect(steps({ state: 'canary' })).toEqual({ published: 'done', soak: 'current', promoted: 'pending', active: 'pending' });
    expect(steps({ state: 'promoted' })).toEqual({ published: 'done', soak: 'done', promoted: 'done', active: 'current' });
    expect(steps({ state: 'promoted' }, true)).toEqual({ published: 'done', soak: 'done', promoted: 'done', active: 'done' });
  });

  it('skips the soak of an immediate rollout, and has no step past a halt', () => {
    expect(steps({ state: 'promoted', mode: 'immediate' }).soak).toBe('skipped');
    expect(steps({ state: 'halted' })).toEqual({ published: 'done', soak: 'current', promoted: 'pending', active: 'pending' });
  });

  it('is settled when superseded, halted, or promoted with everything on the target', () => {
    expect(isSettled(rolloutDetail({ state: 'superseded' }))).toBe(true);
    expect(isSettled(rolloutDetail({ state: 'halted' }))).toBe(true);
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 } }))).toBe(true);
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 } }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'canary' }))).toBe(false);
  });
});

describe('Rollout detail', () => {
  it('explains a canary, shows the gate and soak, and says the countdown is advisory', async () => {
    const api = fakeManagedApi({
      getRollout: read({ state: 'canary', gate_since: '2026-12-16T11:55:00Z', promote_after: '2026-12-16T12:05:00Z', soak_seconds: 600 }),
      listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }),
    });
    renderManaged(`${PATH}`, api);
    expect(await screen.findByRole('heading', { name: 'Rollout of generation 5' })).toBeInTheDocument();
    expect(screen.getByText('Canary nodes run generation 5. Other nodes still run 4.')).toBeInTheDocument();
    expect(screen.getByText(/^Gate open since/)).toBeInTheDocument();
    expect(screen.getByText('Soak: 10 min.')).toBeInTheDocument();
    expect(screen.getByText(/about 5 minutes/)).toBeInTheDocument();
    expect(screen.getByText('The countdown is advisory; the control plane decides.')).toBeInTheDocument();
    expect(screen.getByRole('listitem', { current: 'step' })).toHaveTextContent('Canary soak');
  });

  it('shows a closed gate, and the countdown follows the server clock, not the browser clock', async () => {
    const closed = fakeManagedApi({ getRollout: read({ state: 'canary', gate_since: null, promote_after: null }) });
    renderManaged(PATH, closed);
    expect(await screen.findByText(/Gate closed/)).toBeInTheDocument();
    cleanup();
    // The server says it is 11:55; the promotion is due at 12:05: 10 minutes, whatever this machine thinks.
    const skewed = fakeManagedApi({
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }), etag: null, serverNow: Date.parse('2026-12-16T11:55:00Z') }),
    });
    renderManaged(PATH, skewed);
    expect(await screen.findByText(/about 10 minutes/)).toBeInTheDocument();
  });

  it.each([
    ['blocked', 'A canary node needs a restart to take this change.'],
    ['promoted', 'Every node was told to run generation 5.'],
    ['superseded', 'Replaced by a newer publish or rollback.'],
  ] as const)('explains %s', async (state, text) => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state }) }));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it('explains a halt, names who or what halted it, and says nothing was reverted', async () => {
    const api = fakeManagedApi({
      getRollout: read({
        state: 'halted',
        halted_by: 'pat-publisher',
        halt_reason: [{ node_id: 'canary-1', code: 'SCHEMA_INVALID', pointer: '/spec/routes/0' }, { node_id: null, code: 'MANUAL_HALT' }],
      }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText(/Nothing was reverted/)).toBeInTheDocument();
    expect(screen.getByText('Halted by a publisher')).toBeInTheDocument();
    expect(screen.getByText('SCHEMA_INVALID')).toBeInTheDocument();
    expect(screen.getByText('/spec/routes/0')).toBeInTheDocument();
  });

  it('renders the cohort with ACK and NACK results, and node-supplied text only as text', async () => {
    const hostile = '<img src=x onerror=alert(1)> javascript:alert(1) ‮evil';
    const long = 'y'.repeat(700);
    const api = fakeManagedApi({
      getRollout: read({
        state: 'canary',
        cohort: [
          { node_id: 'c1', registered: true, connected: true, active: { epoch: 1, generation: 5, content_sha256: SHA }, on_target: true, last_result: { status: 'ack', generation: 5, at: null, errors: [] } },
          { node_id: 'c2', registered: true, connected: false, active: null, on_target: false, last_result: { status: 'nack', generation: 5, at: null, errors: [{ code: 'BAD', pointer: '/spec/x', message: hostile }, { code: 'LONG', message: long }] } },
        ],
      }),
    });
    const { container } = renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Canary cohort nodes' });
    expect(within(table).getByText(/^ACK for generation 5/)).toBeInTheDocument();
    expect(within(table).getByText(/^NACK for generation 5/)).toBeInTheDocument();
    expect(within(table).getByText(hostile.replace('‮', '�'))).toBeInTheDocument();
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.querySelector('a[href^="javascript"]')).toBeNull();
    expect(within(table).getByText(`${'y'.repeat(512)}…`)).toBeInTheDocument();
    expect(within(table).getByRole('button', { name: 'Show all' })).toBeInTheDocument();
  });

  it('shows the node counts as a list with text values', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ counts: { on_target: 3, on_baseline: 1, other: 0, none: 2 } }) }));
    const list = await screen.findByRole('list', { name: 'Nodes by revision' });
    expect(within(list).getByText('On target').closest('li')).toHaveTextContent('3');
    expect(within(list).getByText('No revision reported').closest('li')).toHaveTextContent('2');
  });

  it('shows Active only when the fleet is Active, never from the rollout state alone', async () => {
    const behind = fakeManagedApi({ getRollout: read({ state: 'promoted', counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 } }), listNodes: async () => nodesResponse([node('a'), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA }, converged: false })]) });
    renderManaged(PATH, behind);
    expect(await screen.findByText('Partial')).toBeInTheDocument();
    expect(screen.getByRole('listitem', { current: 'step' })).toHaveTextContent('All nodes active');
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted' }) }));
    expect(await screen.findByText('Active')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('listitem', { current: 'step' })).toBeNull());
  });

  it('shows a not-found page for a missing rollout and for a malformed id, with a way back', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: async () => Promise.reject(new ApiError(404, 'rollout_not_found', 'x', {})) }));
    expect(await screen.findByRole('heading', { name: 'Rollout not found' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Back to rollouts' })).toHaveAttribute('href', '/sets/payments/configuration/rollouts');
    cleanup();
    const api = fakeManagedApi();
    renderManaged('/sets/payments/configuration/rollouts/not-a-uuid', api);
    expect(await screen.findByRole('heading', { name: 'Rollout not found' })).toBeInTheDocument();
    expect(api.getRollout).not.toHaveBeenCalled();
  });

  it('keeps the last data with a stale banner when the control plane stops answering', async () => {
    let down = false;
    const api = fakeManagedApi({
      getRollout: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return { rollout: rolloutDetail({ state: 'canary' }), etag: null, serverNow: null };
      },
    });
    const { user } = renderManaged(PATH, api);
    await screen.findByRole('heading', { name: 'Rollout of generation 5' });
    down = true;
    await user.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByText('Status may be out of date. Retrying…')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Rollout of generation 5' })).toBeInTheDocument();
  });
});
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/rollouts.test.tsx)
```

Expected:

```text
 ❯ src/pages/managed/rollouts.test.tsx (0 test)
 FAIL  src/pages/managed/rollouts.test.tsx [ src/pages/managed/rollouts.test.tsx ]
 ❯ TransformPluginContext._formatLog node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8993:39
 ❯ TransformPluginContext.error node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8990:14
 ❯ resolveId node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:27938:18
 ❯ node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:28037:23
...
 Test Files  1 failed (1)
      Tests  no tests
```

- [ ] **Step 3: Implement**

Patch `apps/web-console/src/i18n/managed.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/managed.ts b/apps/web-console/src/i18n/managed.ts
index 9313e78..5e0575f 100644
--- a/apps/web-console/src/i18n/managed.ts
+++ b/apps/web-console/src/i18n/managed.ts
@@ -207,6 +207,71 @@ export const managedStrings = {
     seconds: (n: number) => `${n} s`,
   },
 
+  rollouts: {
+    title: 'Rollouts',
+    tableLabel: 'Rollouts, newest first',
+    loading: 'Loading rollouts…',
+    empty: 'No rollouts yet.',
+    columns: { state: 'State', mode: 'Mode', target: 'Target generation', baseline: 'Baseline', cohort: 'Canary nodes', by: 'Created by', created: 'Created at', promoted: 'Promoted at', ended: 'Ended at' },
+    states: { canary: 'Canary', blocked: 'Blocked', halted: 'Halted', promoted: 'Promoted', superseded: 'Superseded' } as Record<string, string>,
+    modes: { canary: 'Canary', immediate: 'Immediate' } as Record<string, string>,
+    open: (generation: number) => `Open the rollout of generation ${generation}`,
+    noBaseline: 'None',
+  },
+
+  rollout: {
+    title: (generation: number) => `Rollout of generation ${generation}`,
+    loading: 'Loading the rollout…',
+    notFoundTitle: 'Rollout not found',
+    backToRollouts: 'Back to rollouts',
+    refresh: 'Refresh',
+    explain: {
+      canary: (target: number, baseline: number | null) =>
+        `Canary nodes run generation ${target}. Other nodes still run ${baseline === null ? 'their previous revision' : baseline}.`,
+      blocked: 'A canary node needs a restart to take this change.',
+      halted:
+        'Held. Nothing was reverted: nodes that accepted this generation keep it, nodes that refused keep what they ran. Publish a fix, roll back, or (admin) force-promote.',
+      promoted: (target: number) => `Every node was told to run generation ${target}.`,
+      superseded: 'Replaced by a newer publish or rollback.',
+    },
+    steps: { published: 'Published', soak: 'Canary soak', promoted: 'Promoted', active: 'All nodes active' },
+    stepDone: 'done',
+    stepCurrent: 'current',
+    stepSkipped: 'skipped',
+    stepPending: 'not yet',
+    gate: 'Gate and soak',
+    gateOpen: (time: string) => `Gate open since ${time}.`,
+    gateClosed: 'Gate closed: waiting for the canary nodes to be connected and on the target generation.',
+    gateNotApplicable: 'This rollout has no canary gate.',
+    soak: (text: string) => `Soak: ${text}.`,
+    promoteAfter: (time: string, about: string | null) => `Promotes after ${time}${about ? ` (${about})` : ''} if the gate holds.`,
+    aboutMinutes: (n: number) => (n <= 0 ? 'due now' : `about ${n} minute${n === 1 ? '' : 's'}`),
+    advisory: 'The countdown is advisory; the control plane decides.',
+    cohort: 'Canary cohort',
+    cohortLabel: 'Canary cohort nodes',
+    noCohort: 'This rollout has no canary nodes.',
+    cohortColumns: { node: 'Node', registered: 'Registered', connected: 'Connected', active: 'Active generation', onTarget: 'On target', last: 'Last result' },
+    yes: 'Yes',
+    no: 'No',
+    ack: 'ACK',
+    nack: 'NACK',
+    noResult: 'No result yet',
+    resultLine: (status: string, generation: number | null) => `${status}${generation === null ? '' : ` for generation ${generation}`}`,
+    counts: 'Nodes by generation',
+    countsLabel: 'Nodes by revision',
+    countLabels: { on_target: 'On target', on_baseline: 'On baseline', other: 'On another revision', none: 'No revision reported' },
+    halt: 'Why it was halted',
+    haltManual: 'Halted by a publisher',
+    haltNode: (node: string | null) => (node ? `Node ${node}` : 'No node'),
+    createdBy: 'Created by',
+    promotedBy: 'Promoted by',
+    haltedBy: 'Halted by',
+    createdAt: 'Created at',
+    promotedAt: 'Promoted at',
+    endedAt: 'Ended at',
+    fleet: 'Fleet state',
+  },
+
   problems: {
     unauthenticated: 'You are not signed in.',
     session_expired: 'Your session ended. Sign in again.',
```

Patch `apps/web-console/src/managed/managedRoutes.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/managedRoutes.tsx b/apps/web-console/src/managed/managedRoutes.tsx
index fdead80..4d3a73a 100644
--- a/apps/web-console/src/managed/managedRoutes.tsx
+++ b/apps/web-console/src/managed/managedRoutes.tsx
@@ -2,6 +2,8 @@ import type { RouteObject } from 'react-router';
 import { ConfigurationLayout } from '../pages/managed/ConfigurationLayout';
 import { ReviewTab } from '../pages/managed/ReviewTab';
 import { RevisionsTab } from '../pages/managed/RevisionsTab';
+import { RolloutDetailPage } from '../pages/managed/RolloutDetailPage';
+import { RolloutsTab } from '../pages/managed/RolloutsTab';
 import { RevisionViewerPage } from '../pages/managed/RevisionViewerPage';
 import { Navigate } from 'react-router';
 import { DeploymentSetsPage } from '../pages/managed/DeploymentSetsPage';
@@ -54,6 +56,8 @@ export function setRoutes(setName: string): RouteObject[] {
             { path: 'review', element: <ReviewTab /> },
             { path: 'revisions', element: <RevisionsTab /> },
             { path: 'revisions/:generation', element: <RevisionViewerPage /> },
+            { path: 'rollouts', element: <RolloutsTab /> },
+            { path: 'rollouts/:rolloutId', element: <RolloutDetailPage /> },
           ],
         },
         ...sampleGatewayRoutes,
```

Create `apps/web-console/src/managed/useNow.ts`:

```ts
import { useEffect, useState } from 'react';

/** The current time in epoch ms, refreshed every `intervalMs`; for advisory text, never a live region. */
export function useNow(intervalMs = 15_000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return now;
}
```

Patch `apps/web-console/src/pages/managed/ConfigurationLayout.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/pages/managed/ConfigurationLayout.tsx b/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
index c57bb94..ccb5eee 100644
--- a/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
+++ b/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
@@ -11,6 +11,7 @@ const t = managedStrings.config;
 export const CONFIG_TABS = [
   { id: 'review', label: t.reviewTab },
   { id: 'revisions', label: t.revisionsTab },
+  { id: 'rollouts', label: t.rolloutsTab },
 ] as const;
 
 /** Configuration › tabs. A tab is a route, so a rollout or a revision has a link that can be shared. */
```

Create `apps/web-console/src/pages/managed/RolloutDetailPage.tsx`:

```tsx
import { Link, useParams } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { ApiError } from '../../api/client';
import { Button } from '../../ui/Button';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { rolloutsTabPath } from '../../managed/managedPaths';
import { useNow } from '../../managed/useNow';
import { usePolled } from '../../managed/usePolled';
import { useSetFleet } from '../../managed/useSetFleet';
import { Announcer, FleetBadge, ProblemCard, Skeleton, StaleBanner, StatusBadge } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import type { CohortEntry, RolloutDetail } from '../../managed/types';
import { BarList } from '../gateways/charts/Charts';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { humanDuration, localTime } from './format';
import { RolloutStateBadge } from './RolloutStateBadge';
import { Time } from './Time';

const t = managedStrings.rollout;
export const ROLLOUT_POLL_MS = 5_000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** No longer worth polling every 5 s: replaced, held, or promoted with every node on the target. */
export function isSettled(rollout: RolloutDetail): boolean {
  if (rollout.state === 'superseded' || rollout.state === 'halted') return true;
  const { on_baseline, other, none } = rollout.counts;
  return rollout.state === 'promoted' && on_baseline + other + none === 0;
}

function explanation(rollout: RolloutDetail): string {
  switch (rollout.state) {
    case 'canary':
      return t.explain.canary(rollout.target.generation, rollout.baseline?.generation ?? null);
    case 'blocked':
      return t.explain.blocked;
    case 'halted':
      return t.explain.halted;
    case 'promoted':
      return t.explain.promoted(rollout.target.generation);
    case 'superseded':
      return t.explain.superseded;
  }
}

type StepState = 'done' | 'current' | 'skipped' | 'pending';

/** Published → Canary soak → Promoted → All nodes active. The last step is done only in the fleet state Active. */
export function progressSteps(rollout: RolloutDetail, fleetActive: boolean): { id: 'published' | 'soak' | 'promoted' | 'active'; state: StepState }[] {
  const promoted = rollout.state === 'promoted' || rollout.state === 'superseded';
  const canary = rollout.mode === 'canary';
  const soak: StepState = !canary ? 'skipped' : promoted ? 'done' : rollout.state === 'canary' ? 'current' : 'pending';
  const promotedStep: StepState = promoted ? 'done' : 'pending';
  const active: StepState = fleetActive ? 'done' : promoted ? 'current' : 'pending';
  const steps = [
    { id: 'published' as const, state: 'done' as StepState },
    { id: 'soak' as const, state: soak },
    { id: 'promoted' as const, state: promotedStep },
    { id: 'active' as const, state: active },
  ];
  // Exactly one step is current: the first that is not done or skipped.
  let seen = false;
  return steps.map((step) => {
    if (step.state === 'done' || step.state === 'skipped') return step;
    if (!seen) {
      seen = true;
      return { ...step, state: 'current' };
    }
    return { ...step, state: 'pending' };
  });
}

function ResultCell({ entry }: { entry: CohortEntry }) {
  const result = entry.last_result;
  if (!result) return <>{t.noResult}</>;
  return (
    <>
      {t.resultLine(result.status === 'ack' ? t.ack : t.nack, result.generation)}
      {result.errors.length > 0 && (
        <ul>
          {result.errors.map((error, i) => (
            <li key={i}>
              <UntrustedText value={error.code} code />
              {error.pointer ? (
                <>
                  {' '}
                  <UntrustedText value={error.pointer} code />
                </>
              ) : null}
              {error.message ? (
                <>
                  {' '}
                  <UntrustedText value={error.message} />
                </>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

/** `/configuration/rollouts/<id>`: one rollout, read-only, polled every 5 s until it settles. */
export function RolloutDetailPage() {
  const { rolloutId } = useParams();
  const { session, set } = useManagedSet();
  const valid = UUID.test(rolloutId ?? '');
  const read = usePolled(() => session.api.getRollout(set.id, rolloutId!), `rollout:${set.id}:${rolloutId}`, {
    intervalMs: ROLLOUT_POLL_MS,
    enabled: valid,
    done: (answer) => isSettled(answer.rollout),
  });
  const fleet = useSetFleet(session.api, set, { enabled: valid });
  const now = useNow();
  const rollout = read.data?.rollout ?? null;

  if (!valid || (read.error instanceof ApiError && read.error.code === 'rollout_not_found')) {
    return (
      <section className={`${card.card} ${styles.stack}`}>
        <h2 className={card.cardTitle}>{t.notFoundTitle}</h2>
        <ProblemCard error={new ApiError(404, 'rollout_not_found', '', {})} />
        <Link to={rolloutsTabPath}>{t.backToRollouts}</Link>
      </section>
    );
  }

  const asOf = read.stale && read.updatedAt ? localTime(new Date(read.updatedAt).toISOString()) : null;
  const fleetActive = rollout !== null && fleet.fleet?.key === 'active' && rollout.target.generation === set.generation;
  // Clock skew: the response's Date header says what time the server thought it was.
  const skew = read.data?.serverNow != null && read.updatedAt != null ? read.data.serverNow - read.updatedAt : 0;
  const estimate = Math.max(now, read.updatedAt ?? 0) + skew;
  const minutesLeft = rollout?.promote_after ? Math.round((Date.parse(rollout.promote_after) - estimate) / 60_000) : null;

  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={rollout ? t.title(rollout.target.generation) : t.loading}>
      <div className={styles.row}>
        <Link to={rolloutsTabPath}>{t.backToRollouts}</Link>
        <Button variant="quiet" onPress={() => void read.refresh()}>
          {t.refresh}
        </Button>
      </div>
      <StaleBanner stale={read.stale} />
      {read.loading && read.error === null && <Skeleton label={t.loading} />}
      {read.error !== null && !rollout && <ProblemCard error={read.error} onRetry={() => void read.refresh()} />}
      {rollout && (
        <>
          <Announcer text={`${t.title(rollout.target.generation)}: ${managedStrings.rollouts.states[rollout.state] ?? rollout.state}`} />
          <div className={styles.row}>
            <h2 className={card.cardTitle}>{t.title(rollout.target.generation)}</h2>
            <RolloutStateBadge state={rollout.state} />
            {asOf && <span className={styles.muted}>{managedStrings.common.updatedAsOf(asOf)}</span>}
          </div>
          <p>{explanation(rollout)}</p>

          <ol className={styles.strip} aria-label={t.steps.published}>
            {progressSteps(rollout, fleetActive).map((step) => (
              <li key={step.id} aria-current={step.state === 'current' ? 'step' : undefined}>
                {t.steps[step.id]}
                <span className="visually-hidden">
                  {' '}
                  (
                  {step.state === 'done' ? t.stepDone : step.state === 'current' ? t.stepCurrent : step.state === 'skipped' ? t.stepSkipped : t.stepPending}
                  )
                </span>
              </li>
            ))}
          </ol>
          {fleet.fleet && (
            <p className={styles.row}>
              <span>{t.fleet}:</span> <FleetBadge fleet={fleet.fleet} asOf={fleet.stale && fleet.updatedAt ? localTime(new Date(fleet.updatedAt).toISOString()) : null} />
              <span className={styles.muted}>{fleet.fleet.detail}</span>
            </p>
          )}

          <h3>{t.gate}</h3>
          {rollout.mode !== 'canary' ? (
            <p>{t.gateNotApplicable}</p>
          ) : (
            <>
              <p>{rollout.gate_since ? t.gateOpen(localTime(rollout.gate_since)) : t.gateClosed}</p>
              <p>{t.soak(humanDuration(rollout.soak_seconds))}</p>
              {rollout.promote_after && rollout.state === 'canary' && (
                <p>
                  {t.promoteAfter(localTime(rollout.promote_after), minutesLeft === null ? null : t.aboutMinutes(minutesLeft))}{' '}
                  <span className={styles.muted}>{t.advisory}</span>
                </p>
              )}
            </>
          )}

          <dl className={view.facts}>
            <div>
              <dt>{t.createdBy}</dt>
              <dd>
                <UntrustedText value={rollout.created_by} />
              </dd>
            </div>
            <div>
              <dt>{t.createdAt}</dt>
              <dd>
                <Time value={rollout.created_at} />
              </dd>
            </div>
            {rollout.promoted_at && (
              <>
                <div>
                  <dt>{t.promotedBy}</dt>
                  <dd>
                    <UntrustedText value={rollout.promoted_by} />
                  </dd>
                </div>
                <div>
                  <dt>{t.promotedAt}</dt>
                  <dd>
                    <Time value={rollout.promoted_at} />
                  </dd>
                </div>
              </>
            )}
            {rollout.halted_by && (
              <div>
                <dt>{t.haltedBy}</dt>
                <dd>
                  <UntrustedText value={rollout.halted_by} />
                </dd>
              </div>
            )}
            {rollout.ended_at && (
              <div>
                <dt>{t.endedAt}</dt>
                <dd>
                  <Time value={rollout.ended_at} />
                </dd>
              </div>
            )}
          </dl>

          {rollout.halt_reason.length > 0 && (
            <>
              <h3>{t.halt}</h3>
              <ul>
                {rollout.halt_reason.map((reason, i) => (
                  <li key={i}>
                    {reason.code === 'MANUAL_HALT' ? (
                      t.haltManual
                    ) : (
                      <>
                        {reason.node_id ? <UntrustedText value={t.haltNode(reason.node_id)} /> : t.haltNode(null)}: <UntrustedText value={reason.code} code />
                        {reason.pointer ? (
                          <>
                            {' '}
                            <UntrustedText value={reason.pointer} code />
                          </>
                        ) : null}
                      </>
                    )}
                  </li>
                ))}
              </ul>
            </>
          )}

          <h3>{t.cohort}</h3>
          {rollout.cohort.length === 0 ? (
            <p>{t.noCohort}</p>
          ) : (
            <div className={styles.region} tabIndex={0} role="region" aria-label={t.cohortLabel}>
              <table className={styles.table}>
                <caption className="visually-hidden">{t.cohortLabel}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t.cohortColumns.node}</th>
                    <th scope="col">{t.cohortColumns.registered}</th>
                    <th scope="col">{t.cohortColumns.connected}</th>
                    <th scope="col">{t.cohortColumns.active}</th>
                    <th scope="col">{t.cohortColumns.onTarget}</th>
                    <th scope="col">{t.cohortColumns.last}</th>
                  </tr>
                </thead>
                <tbody>
                  {rollout.cohort.map((entry) => (
                    <tr key={entry.node_id}>
                      <th scope="row">
                        <UntrustedText value={entry.node_id} code />
                      </th>
                      <td>{entry.registered ? t.yes : t.no}</td>
                      <td>{entry.connected ? t.yes : t.no}</td>
                      <td>{entry.active ? entry.active.generation : managedStrings.common.none}</td>
                      <td>
                        <StatusBadge tone={entry.on_target ? 'success' : 'neutral'}>{entry.on_target ? t.yes : t.no}</StatusBadge>
                      </td>
                      <td>
                        <ResultCell entry={entry} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <h3>{t.counts}</h3>
          <BarList
            label={t.countsLabel}
            data={(Object.keys(t.countLabels) as (keyof typeof t.countLabels)[]).map((key) => ({ label: t.countLabels[key], value: rollout.counts[key] }))}
          />
        </>
      )}
    </section>
  );
}
```

Create `apps/web-console/src/pages/managed/RolloutStateBadge.tsx`:

```tsx
import { managedStrings } from '../../i18n/managed';
import type { BadgeTone } from '../../ui/Badge';
import { StatusBadge } from '../../managed/ui';
import type { RolloutState } from '../../managed/types';

const TONE: Record<RolloutState, BadgeTone> = { canary: 'primary', blocked: 'warning', halted: 'danger', promoted: 'neutral', superseded: 'neutral' };

/** The state of a rollout. "Promoted" is neutral on purpose: only the fleet state Active is a success. */
export function RolloutStateBadge({ state }: { state: RolloutState }) {
  return <StatusBadge tone={TONE[state] ?? 'neutral'}>{managedStrings.rollouts.states[state] ?? state}</StatusBadge>;
}
```

Create `apps/web-console/src/pages/managed/RolloutsTab.tsx`:

```tsx
import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import styles from '../../managed/Managed.module.css';
import { useManagedSet } from '../../managed/ManagedContext';
import { rolloutPath } from '../../managed/managedPaths';
import { usePaged } from '../../managed/usePaged';
import { LoadMore, ProblemCard, Skeleton } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import type { RolloutSummary } from '../../managed/types';
import card from '../../ui/Card.module.css';
import { localTime } from './format';
import { RolloutStateBadge } from './RolloutStateBadge';
import { Time } from './Time';

const t = managedStrings.rollouts;

/** Rollouts, newest first by target generation. A row is a link to the rollout. */
export function RolloutsTab() {
  const { session, set } = useManagedSet();
  const paged = usePaged<RolloutSummary>((before) => session.api.listRollouts(set.id, { before, limit: 50 }), `rollouts:${set.id}`, (r) => r.id);
  const asOf = paged.error !== null && paged.updatedAt !== null ? localTime(new Date(paged.updatedAt).toISOString()) : null;
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
      {paged.loading && paged.error === null && <Skeleton label={t.loading} />}
      {paged.error !== null && <ProblemCard error={paged.error} onRetry={paged.refresh} />}
      {asOf && <p className={styles.muted}>{managedStrings.common.updatedAsOf(asOf)}</p>}
      {!paged.loading && paged.error === null && paged.items.length === 0 && <p role="status">{t.empty}</p>}
      {paged.items.length > 0 && (
        <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
          <table className={styles.table}>
            <caption className="visually-hidden">{t.tableLabel}</caption>
            <thead>
              <tr>
                <th scope="col">{t.columns.target}</th>
                <th scope="col">{t.columns.state}</th>
                <th scope="col">{t.columns.mode}</th>
                <th scope="col">{t.columns.baseline}</th>
                <th scope="col">{t.columns.cohort}</th>
                <th scope="col">{t.columns.by}</th>
                <th scope="col">{t.columns.created}</th>
                <th scope="col">{t.columns.promoted}</th>
                <th scope="col">{t.columns.ended}</th>
              </tr>
            </thead>
            <tbody>
              {paged.items.map((rollout) => (
                <tr key={rollout.id}>
                  <th scope="row">
                    <Link to={rolloutPath(rollout.id)} aria-label={t.open(rollout.target_generation)}>
                      {rollout.target_generation}
                    </Link>
                  </th>
                  <td>
                    <RolloutStateBadge state={rollout.state} />
                  </td>
                  <td>{t.modes[rollout.mode] ?? rollout.mode}</td>
                  <td>{rollout.baseline_generation ?? t.noBaseline}</td>
                  <td>{rollout.cohort_size}</td>
                  <td>
                    <UntrustedText value={rollout.created_by} />
                  </td>
                  <td>
                    <Time value={rollout.created_at} />
                  </td>
                  <td>
                    <Time value={rollout.promoted_at} />
                  </td>
                  <td>
                    <Time value={rollout.ended_at} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <LoadMore paged={paged} />
    </section>
  );
}
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/rollouts.test.tsx)
```

Expected:

```text
 Test Files  1 passed (1)
      Tests  16 passed (16)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  71 passed (71)
      Tests  836 passed (836)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/managed/managedRoutes.tsx \
  apps/web-console/src/managed/useNow.ts \
  apps/web-console/src/pages/managed/ConfigurationLayout.tsx \
  apps/web-console/src/pages/managed/RolloutDetailPage.tsx \
  apps/web-console/src/pages/managed/RolloutStateBadge.tsx \
  apps/web-console/src/pages/managed/RolloutsTab.tsx \
  apps/web-console/src/pages/managed/rollouts.test.tsx && git commit -m "feat(console): rollouts list and read-only rollout detail"
```

---

### Task 14: Policy tab, nodes panel and the managed API Gateway page

Spec §11 (Policy, read-only), §12, §10, D17, §17.4. The Policy tab shows the soak and staleness limit with human durations and says what they do. The nodes panel (100 a page with "Load more" through `after`, "Showing N of M", the generations histogram nulls last) shows one row per node with connection state, `canary` and cohort, active and desired generation, the converged mark that also needs connected, last result with codes, compatibility and missing capabilities, runtime version, last seen, certificate expiry and `stale_after`, all node-supplied text through `UntrustedText`. The API Gateway page shows Draft, Desired and Active as three columns with the derived badge, and the nodes panel.

**Files:**
- Create: `apps/web-console/src/pages/managed/ApiGatewayManagedPage.tsx`, `apps/web-console/src/pages/managed/NodesPanel.tsx`, `apps/web-console/src/pages/managed/PolicyTab.tsx`, `apps/web-console/src/pages/managed/policyNodes.test.tsx`
- Modify: `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/managed/managedRoutes.tsx`, `apps/web-console/src/pages/managed/ConfigurationLayout.tsx`

**Interfaces:**
- Consumes: Tasks 8 to 13.
- Produces:
  - `pages/managed/PolicyTab.tsx`, `NodesPanel.tsx`, `ApiGatewayManagedPage.tsx`; routes `configuration/policy`, `gateways/api-gateway` (and `gateways` redirects to it).

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/policyNodes.test.tsx`:

```tsx
import { cleanup, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, node, nodesResponse, policy, rolloutSummary, SHA } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';
import { histogram } from './NodesPanel';

describe('Policy tab', () => {
  it('shows the soak, the staleness limit, the version and the rules read-only', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => policy({ canary_soak_seconds: 90, max_stale_seconds: 7200 }) }, 'viewer'));
    expect(await screen.findByText('90 s (1 min 30 s)')).toBeInTheDocument();
    expect(screen.getByText('7200 s (2 h)')).toBeInTheDocument();
    expect(screen.getByText('ada-admin')).toBeInTheDocument();
    expect(screen.getByText('Takes effect at the next publish or rollback.')).toBeInTheDocument();
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.queryByRole('spinbutton')).toBeNull();
  });

  it('says No limit for a null limit, and that a never-changed policy shows defaults', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => policy({ max_stale_seconds: null, updated_by: null, updated_at: null, version: 1 }) }));
    expect(await screen.findByText('No limit')).toBeInTheDocument();
    expect(screen.getByText('Never changed: these are the defaults.')).toBeInTheDocument();
  });

  it('disables Edit with the role it needs, and for an admin says it is not available yet', async () => {
    const view = renderManaged('/sets/payments/configuration/policy', fakeManagedApi({}, 'publisher'));
    const edit = await screen.findByRole('button', { name: 'Edit policy' });
    expect(edit).toHaveAttribute('aria-disabled', 'true');
    expect(edit).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
    view.unmount();
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({}, 'admin'));
    expect(await screen.findByRole('button', { name: 'Edit policy' })).toHaveAccessibleDescription('Editing the policy from the console is not available yet.');
  });

  it('shows the control plane refusal with its request id', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', { required_role: 'viewer', request_id: 'rq-7' })) }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Your role does not allow this. It needs the viewer role.');
    expect(alert).toHaveTextContent('rq-7');
  });
});

describe('API Gateway page and nodes panel', () => {
  const PATH = '/sets/payments/gateways/api-gateway';

  it('shows draft, desired and active as three columns, then the nodes', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({ items: [rolloutSummary()], next_before: null }),
      listNodes: async () =>
        nodesResponse([node('a'), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA }, converged: false })], {
          summary: { registered: 2, connected: 2, converged: 1, refused: 0, generations: [{ generation: 5, nodes: 1 }, { generation: 4, nodes: 1 }] },
        }),
    });
    renderManaged(PATH, api);
    const columns = await screen.findByLabelText('Draft, desired and active');
    expect(within(columns).getByText('Draft version 3')).toBeInTheDocument();
    expect(within(columns).getByText('Generation 5')).toBeInTheDocument();
    expect(await within(columns).findByText('1 of 2 nodes on generation 5')).toBeInTheDocument();
    expect((await screen.findAllByText('Partial')).length).toBeGreaterThan(0);
  });

  it('lists every node field, with text for state, and never calls a disconnected node converged', async () => {
    const api = fakeManagedApi({
      listNodes: async () =>
        nodesResponse([
          node('n1', { canary: true, cohort: true, description: 'edge <b>one</b>' }),
          node('n2', { connected: false, last_seen_at: '2026-12-16T08:00:00Z', converged: true }),
          node('n3', { connected_at: null, last_seen_at: null, connected: false, active: null, converged: false, last_result: null }),
          node('n4', { compatibility: 'incompatible', missing_capabilities: ['managed_staleness'], last_result: { status: 'nack', epoch: 1, generation: 5, at: '2026-12-16T11:00:00Z', errors: [{ code: 'SCHEMA_INVALID', message: '<img src=x onerror=1>' }] } }),
          node('n5', { certificate: { serial: '09', not_after: '2020-01-01T00:00:00Z' }, stale_after: '2026-12-16T13:00:00Z' }),
        ]),
    });
    const { container } = renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Nodes of this deployment set' });
    const row = (id: string) => within(table).getByText(id, { selector: 'code' }).closest('tr')!;
    expect(within(row('n1')).getByText('Canary')).toBeInTheDocument();
    expect(within(row('n1')).getByText('edge <b>one</b>')).toBeInTheDocument();
    expect(within(row('n2')).getByText(/^Disconnected since/)).toBeInTheDocument();
    expect(within(row('n2')).getByText('Not converged')).toBeInTheDocument();
    expect(within(row('n3')).getByText('Never connected')).toBeInTheDocument();
    expect(within(row('n3')).getByText('No result yet')).toBeInTheDocument();
    expect(within(row('n4')).getByText('Incompatible')).toBeInTheDocument();
    expect(within(row('n4')).getByText('Missing: managed_staleness')).toBeInTheDocument();
    expect(within(row('n4')).getByText('SCHEMA_INVALID')).toBeInTheDocument();
    expect(within(row('n5')).getByText('Expired')).toBeInTheDocument();
    expect(within(row('n5')).getByText("Estimate; the node's own clock decides.")).toBeInTheDocument();
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
  });

  it('says how nodes are registered when there are none', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => nodesResponse([]) }));
    expect(await screen.findByText('No node is registered for this set.')).toBeInTheDocument();
    expect(screen.getByText(/registered by a global administrator through the control-plane API/)).toBeInTheDocument();
  });

  it('loads further pages with the after cursor and says how many it shows', async () => {
    const first = Array.from({ length: 2 }, (_, i) => node(`a${i}`));
    const api = fakeManagedApi({
      listNodes: async (_id, paging) =>
        paging?.after === 'a1'
          ? nodesResponse([node('b0')], { next_after: null, summary: { registered: 3, connected: 3, converged: 3 } })
          : nodesResponse(first, { next_after: 'a1', summary: { registered: 3, connected: 3, converged: 3 } }),
    });
    const { user } = renderManaged(PATH, api);
    expect(await screen.findByText('Showing 2 of 3')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(screen.getByText('b0', { selector: 'code' })).toBeInTheDocument());
    expect(screen.queryByText('Showing 2 of 3')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    expect(api.listNodes).toHaveBeenCalledWith(expect.any(String), { after: 'a1', limit: 100 });
  });

  it('keeps the rows and shows the problem when a further page fails', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => {
        if (paging?.after) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return nodesResponse([node('a0')], { next_after: 'a0', summary: { registered: 2, connected: 2, converged: 2 } });
      },
    });
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    expect(screen.getByText('a0', { selector: 'code' })).toBeInTheDocument();
  });

  it('puts the generations histogram with the unreported nodes last, as text', () => {
    const response = nodesResponse([], { summary: { registered: 4, connected: 4, converged: 1, generations: [{ generation: null, nodes: 1 }, { generation: 4, nodes: 1 }, { generation: 5, nodes: 2 }] } });
    expect(histogram(response)).toEqual([
      { label: 'Generation 5', value: 2 },
      { label: 'Generation 4', value: 1 },
      { label: 'No revision reported', value: 1 },
    ]);
  });

  it('shows a problem card when the nodes cannot be read', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(404, 'deployment_set_not_found', 'x', {})) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('That deployment set does not exist, or you cannot see it.');
    cleanup();
  });
});
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/policyNodes.test.tsx)
```

Expected:

```text
 ❯ src/pages/managed/policyNodes.test.tsx (0 test)
 FAIL  src/pages/managed/policyNodes.test.tsx [ src/pages/managed/policyNodes.test.tsx ]
 ❯ TransformPluginContext._formatLog node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8993:39
 ❯ TransformPluginContext.error node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8990:14
 ❯ resolveId node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:27938:18
 ❯ node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:28037:23
...
 Test Files  1 failed (1)
      Tests  no tests
```

- [ ] **Step 3: Implement**

Patch `apps/web-console/src/i18n/managed.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/managed.ts b/apps/web-console/src/i18n/managed.ts
index 5e0575f..d305893 100644
--- a/apps/web-console/src/i18n/managed.ts
+++ b/apps/web-console/src/i18n/managed.ts
@@ -272,6 +272,94 @@ export const managedStrings = {
     fleet: 'Fleet state',
   },
 
+  policy: {
+    title: 'Rollout policy',
+    loading: 'Loading the policy…',
+    soak: 'Canary soak',
+    soakHelp: 'How long a canary stays healthy before the rollout is promoted. 0 promotes as soon as the gate opens.',
+    stale: 'Staleness limit',
+    staleHelp: 'A node answers 503 config_stale and reports not ready after this long without hearing from the control plane.',
+    noLimit: 'No limit',
+    version: 'Policy version',
+    updatedBy: 'Last changed by',
+    updatedAt: 'Last changed at',
+    neverChanged: 'Never changed: these are the defaults.',
+    rules: [
+      'Takes effect at the next publish or rollback.',
+      'Each revision carries the limit it was published with; the Revisions tab shows it.',
+      'A node without the managed_staleness capability is shown incompatible instead of receiving a limit.',
+      'The default is no limit.',
+    ],
+    edit: 'Edit policy',
+    editNotYet: 'Editing the policy from the console is not available yet.',
+    seconds: (n: number) => `${n} s`,
+  },
+
+  nodes: {
+    title: 'Nodes',
+    loading: 'Loading the nodes…',
+    empty: 'No node is registered for this set.',
+    emptyHelp: 'Nodes are registered by a global administrator through the control-plane API; see the managed runbook.',
+    tableLabel: 'Nodes of this deployment set',
+    summary: (registered: number, connected: number, converged: number, refused: number) =>
+      `${registered} registered, ${connected} connected, ${converged} converged, ${refused} refused`,
+    showing: (shown: number, total: number) => `Showing ${shown} of ${total}`,
+    histogram: 'Nodes by generation',
+    histogramLabel: 'Nodes by active generation',
+    noGeneration: 'No revision reported',
+    generationLabel: (generation: number) => `Generation ${generation}`,
+    openRollout: (id: string, state: string, cohort: number) => `Rollout ${id}: ${state}, ${cohort} canary node${cohort === 1 ? '' : 's'}`,
+    columns: {
+      node: 'Node',
+      connection: 'Connection',
+      tags: 'Canary',
+      active: 'Active',
+      desired: 'Desired',
+      converged: 'Converged',
+      last: 'Last result',
+      compat: 'Compatibility',
+      version: 'Runtime',
+      seen: 'Last seen',
+      cert: 'Certificate expires',
+      staleAfter: 'Stale after',
+    },
+    connected: 'Connected',
+    disconnectedSince: (time: string) => `Disconnected since ${time}`,
+    neverConnected: 'Never connected',
+    canary: 'Canary',
+    cohort: 'In the rollout cohort',
+    generationEpoch: (generation: number, epoch: number) => `${generation} (epoch ${epoch})`,
+    none: 'None',
+    converged: 'Converged',
+    notConverged: 'Not converged',
+    ack: 'ACK',
+    nack: 'NACK',
+    noResult: 'No result yet',
+    compatible: 'Compatible',
+    incompatible: 'Incompatible',
+    unknownCompat: 'Unknown',
+    missing: (list: string) => `Missing: ${list}`,
+    expired: 'Expired',
+    staleEstimate: "Estimate; the node's own clock decides.",
+  },
+
+  gatewayPage: {
+    title: 'API Gateway',
+    columnsLabel: 'Draft, desired and active',
+    draft: 'Draft',
+    desired: 'Desired',
+    active: 'Active',
+    draftText: (version: number) => `Draft version ${version}`,
+    draftHelp: 'What is being edited. Editing in the console is not available for managed deployment sets yet.',
+    desiredText: (generation: number) => `Generation ${generation}`,
+    desiredNone: 'Nothing published',
+    desiredHelp: 'The newest revision, and where its rollout stands.',
+    activeHelp: 'What the nodes report they run (reported by the nodes).',
+    activeText: (on: number, of: number, generation: number) => `${on} of ${of} nodes on generation ${generation}`,
+    activeNone: 'No node reports a revision.',
+    rollout: 'Newest rollout',
+  },
+
   problems: {
     unauthenticated: 'You are not signed in.',
     session_expired: 'Your session ended. Sign in again.',
```

Patch `apps/web-console/src/managed/managedRoutes.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/managedRoutes.tsx b/apps/web-console/src/managed/managedRoutes.tsx
index 4d3a73a..eb48fdc 100644
--- a/apps/web-console/src/managed/managedRoutes.tsx
+++ b/apps/web-console/src/managed/managedRoutes.tsx
@@ -2,6 +2,8 @@ import type { RouteObject } from 'react-router';
 import { ConfigurationLayout } from '../pages/managed/ConfigurationLayout';
 import { ReviewTab } from '../pages/managed/ReviewTab';
 import { RevisionsTab } from '../pages/managed/RevisionsTab';
+import { ApiGatewayManagedPage } from '../pages/managed/ApiGatewayManagedPage';
+import { PolicyTab } from '../pages/managed/PolicyTab';
 import { RolloutDetailPage } from '../pages/managed/RolloutDetailPage';
 import { RolloutsTab } from '../pages/managed/RolloutsTab';
 import { RevisionViewerPage } from '../pages/managed/RevisionViewerPage';
@@ -58,8 +60,11 @@ export function setRoutes(setName: string): RouteObject[] {
             { path: 'revisions/:generation', element: <RevisionViewerPage /> },
             { path: 'rollouts', element: <RolloutsTab /> },
             { path: 'rollouts/:rolloutId', element: <RolloutDetailPage /> },
+            { path: 'policy', element: <PolicyTab /> },
           ],
         },
+        { path: 'gateways/api-gateway', element: <ApiGatewayManagedPage /> },
+        { path: 'gateways', element: <Navigate to="api-gateway" replace /> },
         ...sampleGatewayRoutes,
         ...planned,
         { path: '*', element: <NotFoundPage /> },
```

Create `apps/web-console/src/pages/managed/ApiGatewayManagedPage.tsx`:

```tsx
import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { rolloutPath } from '../../managed/managedPaths';
import { useSetFleet } from '../../managed/useSetFleet';
import { Announcer, FleetBadge, ProblemCard, Skeleton, StaleBanner } from '../../managed/ui';
import card from '../../ui/Card.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { localTime } from './format';
import { NodesPanel } from './NodesPanel';

const t = managedStrings.gatewayPage;
const n = managedStrings.nodes;

/** Gateways › API Gateway for a managed set: draft, desired and active side by side, then the nodes (spec sections 10 and 12). */
export function ApiGatewayManagedPage() {
  const { session, set } = useManagedSet();
  const { fleet, data, error, stale, updatedAt, refresh } = useSetFleet(session.api, set);
  const asOf = stale && updatedAt ? localTime(new Date(updatedAt).toISOString()) : null;
  const summary = data?.nodes.summary;
  const target = data?.nodes.desired.generation ?? set.generation;
  const onTarget = summary?.generations?.find((g) => g.generation === target)?.nodes ?? data?.nodes.items.filter((x) => x.active?.generation === target).length ?? 0;
  return (
    <>
      <PageHeader title={t.title} badges={fleet ? <FleetBadge fleet={fleet} asOf={asOf} /> : undefined} />
      <StaleBanner stale={stale} />
      <Announcer text={fleet ? fleet.label : ''} />
      <section className={`${card.card} ${styles.stack}`} aria-label={t.columnsLabel}>
        <div className={styles.threeCols}>
          <div>
            <h2 className={card.cardTitle}>{t.draft}</h2>
            <p>{t.draftText(set.draft_version)}</p>
            <p className={styles.muted}>{t.draftHelp}</p>
          </div>
          <div>
            <h2 className={card.cardTitle}>{t.desired}</h2>
            <p>{set.generation === 0 ? t.desiredNone : t.desiredText(set.generation)}</p>
            {data?.rollout && (
              <p>
                {t.rollout}: {managedStrings.overview.rolloutLine(data.rollout.state, data.rollout.mode, data.rollout.target_generation)}{' '}
                <Link to={rolloutPath(data.rollout.id)}>{managedStrings.overview.viewRollout}</Link>
              </p>
            )}
            <p className={styles.muted}>{t.desiredHelp}</p>
          </div>
          <div>
            <h2 className={card.cardTitle}>{t.active}</h2>
            <p>{summary && summary.registered > 0 && onTarget > 0 ? t.activeText(onTarget, summary.registered, target) : t.activeNone}</p>
            <p className={styles.muted}>{t.activeHelp}</p>
          </div>
        </div>
        {fleet && <p>{fleet.detail}</p>}
      </section>
      <section className={`${card.card} ${styles.stack}`} aria-label={n.title}>
        <h2 className={card.cardTitle}>{n.title}</h2>
        {!data && error === null && <Skeleton label={n.loading} />}
        {error !== null && !data && <ProblemCard error={error} onRetry={() => void refresh()} />}
        {data && <NodesPanel api={session.api} setId={set.id} first={data.nodes} />}
      </section>
    </>
  );
}
```

Patch `apps/web-console/src/pages/managed/ConfigurationLayout.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/pages/managed/ConfigurationLayout.tsx b/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
index ccb5eee..f4af2d4 100644
--- a/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
+++ b/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
@@ -12,6 +12,7 @@ export const CONFIG_TABS = [
   { id: 'review', label: t.reviewTab },
   { id: 'revisions', label: t.revisionsTab },
   { id: 'rollouts', label: t.rolloutsTab },
+  { id: 'policy', label: t.policyTab },
 ] as const;
 
 /** Configuration › tabs. A tab is a route, so a rollout or a revision has a link that can be shared. */
```

Create `apps/web-console/src/pages/managed/NodesPanel.tsx`:

```tsx
import { useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import type { ManagedApi } from '../../managed/ManagedApi';
import styles from '../../managed/Managed.module.css';
import { useNow } from '../../managed/useNow';
import { NODES_PAGE } from '../../managed/useSetFleet';
import { ProblemCard, StatusBadge } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import type { FleetNode, NodesResponse } from '../../managed/types';
import { Button } from '../../ui/Button';
import { BarList } from '../gateways/charts/Charts';
import { localTime } from './format';
import { Time } from './Time';

const t = managedStrings.nodes;

/** Generations of the histogram, nulls (no revision reported) last. */
export function histogram(nodes: NodesResponse) {
  const entries = [...(nodes.summary.generations ?? [])].sort((a, b) => (a.generation === null ? 1 : b.generation === null ? -1 : b.generation - a.generation));
  return entries.map((entry) => ({ label: entry.generation === null ? t.noGeneration : t.generationLabel(entry.generation), value: entry.nodes }));
}

function Connection({ node }: { node: FleetNode }) {
  if (node.connected) return <StatusBadge tone="success">{t.connected}</StatusBadge>;
  if (!node.connected_at && !node.last_seen_at) return <StatusBadge tone="neutral">{t.neverConnected}</StatusBadge>;
  return <StatusBadge tone="warning">{t.disconnectedSince(localTime(node.last_seen_at ?? node.connected_at))}</StatusBadge>;
}

function LastResult({ node }: { node: FleetNode }) {
  const result = node.last_result;
  if (!result) return <>{t.noResult}</>;
  return (
    <>
      <StatusBadge tone={result.status === 'ack' ? 'neutral' : 'danger'}>{result.status === 'ack' ? t.ack : t.nack}</StatusBadge>
      {result.generation !== null && <> {result.generation}</>} <Time value={result.at} />
      {result.errors.length > 0 && (
        <ul>
          {result.errors.map((error, i) => (
            <li key={i}>
              <UntrustedText value={error.code} code />
              {error.message ? (
                <>
                  {' '}
                  <UntrustedText value={error.message} />
                </>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

/**
 * The nodes of a set, read-only (spec section 12). `first` is the polled first page; further pages are
 * loaded on demand with the `after` cursor and kept until the set changes. The panel says how many it shows.
 */
export function NodesPanel({ api, setId, first }: { api: ManagedApi; setId: string; first: NodesResponse }) {
  const [more, setMore] = useState<{ setId: string; items: FleetNode[]; next: string | null | undefined }>({ setId, items: [], next: undefined });
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const now = useNow();
  const extra = more.setId === setId ? more : { setId, items: [], next: undefined };
  const seen = new Set(first.items.map((n) => n.node_id));
  const nodes = [...first.items, ...extra.items.filter((n) => !seen.has(n.node_id))];
  const next = extra.next === undefined ? first.next_after : extra.next;
  const { summary } = first;

  const loadMore = async () => {
    if (next === null) return;
    setLoading(true);
    try {
      const page = await api.listNodes(setId, { after: next, limit: NODES_PAGE });
      setMore((m) => ({ setId, items: [...(m.setId === setId ? m.items : []), ...page.items], next: page.next_after }));
      setError(null);
    } catch (failure) {
      setError(failure);
    } finally {
      setLoading(false);
    }
  };

  if (summary.registered === 0 && nodes.length === 0) {
    return (
      <div>
        <p role="status">{t.empty}</p>
        <p className={styles.muted}>{t.emptyHelp}</p>
      </div>
    );
  }
  return (
    <div className={styles.stack}>
      <p>{t.summary(summary.registered, summary.connected, summary.converged, summary.refused ?? 0)}</p>
      {first.rollout && <p className={styles.muted}>{t.openRollout(first.rollout.id, first.rollout.state, summary.cohort ?? 0)}</p>}
      {(summary.generations?.length ?? 0) > 0 && <BarList label={t.histogramLabel} data={histogram(first)} />}
      <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
        <table className={styles.table}>
          <caption className="visually-hidden">{t.tableLabel}</caption>
          <thead>
            <tr>
              <th scope="col">{t.columns.node}</th>
              <th scope="col">{t.columns.connection}</th>
              <th scope="col">{t.columns.tags}</th>
              <th scope="col">{t.columns.active}</th>
              <th scope="col">{t.columns.desired}</th>
              <th scope="col">{t.columns.converged}</th>
              <th scope="col">{t.columns.last}</th>
              <th scope="col">{t.columns.compat}</th>
              <th scope="col">{t.columns.version}</th>
              <th scope="col">{t.columns.seen}</th>
              <th scope="col">{t.columns.cert}</th>
              <th scope="col">{t.columns.staleAfter}</th>
            </tr>
          </thead>
          <tbody>
            {nodes.map((node) => {
              const expired = node.certificate.not_after !== null && Date.parse(node.certificate.not_after) <= now;
              return (
                <tr key={node.node_id}>
                  <th scope="row">
                    <UntrustedText value={node.node_id} code />
                    {node.description && (
                      <span className={styles.disabledReason}>
                        <UntrustedText value={node.description} />
                      </span>
                    )}
                  </th>
                  <td>
                    <Connection node={node} />
                  </td>
                  <td>
                    {node.canary && <StatusBadge tone="primary">{t.canary}</StatusBadge>} {node.cohort && <span>{t.cohort}</span>}
                  </td>
                  <td>{node.active ? t.generationEpoch(node.active.generation, node.active.epoch) : t.none}</td>
                  <td>{node.desired ? t.generationEpoch(node.desired.generation, node.desired.epoch) : t.none}</td>
                  <td>
                    {node.converged && node.connected ? <StatusBadge tone="success">{t.converged}</StatusBadge> : <StatusBadge tone="neutral">{t.notConverged}</StatusBadge>}
                  </td>
                  <td>
                    <LastResult node={node} />
                  </td>
                  <td>
                    {node.compatibility === 'incompatible' ? (
                      <>
                        <StatusBadge tone="warning">{t.incompatible}</StatusBadge>{' '}
                        {node.missing_capabilities.length > 0 && <UntrustedText value={t.missing(node.missing_capabilities.join(', '))} />}
                      </>
                    ) : node.compatibility === 'compatible' ? (
                      t.compatible
                    ) : (
                      t.unknownCompat
                    )}
                  </td>
                  <td>{node.runtime_version ? <UntrustedText value={node.runtime_version} code /> : t.none}</td>
                  <td>
                    <Time value={node.last_seen_at} />
                  </td>
                  <td>
                    {node.certificate.not_after ? (
                      <>
                        <Time value={node.certificate.not_after} />
                        {expired && <StatusBadge tone="danger">{t.expired}</StatusBadge>}
                      </>
                    ) : (
                      t.none
                    )}
                  </td>
                  <td>
                    {node.stale_after ? (
                      <>
                        <Time value={node.stale_after} />
                        <span className={styles.disabledReason}>{t.staleEstimate}</span>
                      </>
                    ) : (
                      t.none
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {summary.registered > nodes.length && <p className={styles.muted}>{t.showing(nodes.length, summary.registered)}</p>}
      {error !== null && <ProblemCard error={error} />}
      {next !== null && (
        <Button variant="secondary" isDisabled={loading} onPress={() => void loadMore()}>
          {loading ? managedStrings.common.loadingMore : managedStrings.common.loadMore}
        </Button>
      )}
    </div>
  );
}
```

Create `apps/web-console/src/pages/managed/PolicyTab.tsx`:

```tsx
import { managedStrings } from '../../i18n/managed';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { usePolled } from '../../managed/usePolled';
import { ProblemCard, Skeleton, StaleBanner } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { humanDuration } from './format';
import { Time } from './Time';

const t = managedStrings.policy;

/** The rollout policy of the set, read-only. Editing (admin, with step-up) arrives with U3m-c. */
export function PolicyTab() {
  const { session, set } = useManagedSet();
  const read = usePolled(() => session.api.getPolicy(set.id), `policy:${set.id}`, { intervalMs: 60_000 });
  const policy = read.data;
  const editReason = session.canAtLeast('admin') ? t.editNotYet : managedStrings.roles.requires('admin', session.role ?? 'none');
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
      <StaleBanner stale={read.stale} />
      {read.loading && read.error === null && <Skeleton label={t.loading} />}
      {read.error !== null && !policy && <ProblemCard error={read.error} onRetry={() => void read.refresh()} />}
      {policy && (
        <>
          <dl className={view.facts}>
            <div>
              <dt>{t.soak}</dt>
              <dd>
                {t.seconds(policy.canary_soak_seconds)} ({humanDuration(policy.canary_soak_seconds)})
                <span className={styles.disabledReason}>{t.soakHelp}</span>
              </dd>
            </div>
            <div>
              <dt>{t.stale}</dt>
              <dd>
                {policy.max_stale_seconds === null ? t.noLimit : `${t.seconds(policy.max_stale_seconds)} (${humanDuration(policy.max_stale_seconds)})`}
                <span className={styles.disabledReason}>{t.staleHelp}</span>
              </dd>
            </div>
            <div>
              <dt>{t.version}</dt>
              <dd>{policy.version}</dd>
            </div>
            <div>
              <dt>{t.updatedBy}</dt>
              <dd>{policy.updated_by ? <UntrustedText value={policy.updated_by} /> : t.neverChanged}</dd>
            </div>
            {policy.updated_at && (
              <div>
                <dt>{t.updatedAt}</dt>
                <dd>
                  <Time value={policy.updated_at} />
                </dd>
              </div>
            )}
          </dl>
          <ul className={styles.muted}>
            {t.rules.map((rule) => (
              <li key={rule}>{rule}</li>
            ))}
          </ul>
          <DisabledWithReason reason={editReason}>{t.edit}</DisabledWithReason>
        </>
      )}
    </section>
  );
}
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/policyNodes.test.tsx)
```

Expected:

```text
 Test Files  1 passed (1)
      Tests  11 passed (11)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  72 passed (72)
      Tests  847 passed (847)
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/managed/managedRoutes.tsx \
  apps/web-console/src/pages/managed/ApiGatewayManagedPage.tsx \
  apps/web-console/src/pages/managed/ConfigurationLayout.tsx \
  apps/web-console/src/pages/managed/NodesPanel.tsx \
  apps/web-console/src/pages/managed/PolicyTab.tsx \
  apps/web-console/src/pages/managed/policyNodes.test.tsx && git commit -m "feat(console): rollout policy, per-set nodes panel and Draft/Desired/Active page"
```

---

### Task 15: Activity (audit trail) and My access

Spec §13, §6.3, X14, §17.3. `GET /audit` with the filters set (this set or all visible), action, actor and result, `before` paging, friendly labels for the C1 to C3 actions (an unknown action is shown raw as text), a result badge with text, the copyable request id, and a drawer with the allow-listed details as labelled values (secret-looking keys masked, generation and rollout ids as links). A 403 `forbidden` on the audit means "no access", not an error. My access lists the user's roles read-only with "Refresh my access". The page says that sign-ins and sign-outs are in the identity provider's log.

**Files:**
- Create: `apps/web-console/src/pages/managed/ActivityManagedPage.tsx`, `apps/web-console/src/pages/managed/MyAccessPage.tsx`, `apps/web-console/src/pages/managed/activity.test.tsx`, `apps/web-console/src/pages/managed/auditView.ts`
- Modify: `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/managed/Managed.module.css`, `apps/web-console/src/managed/ManagedRoot.tsx`, `apps/web-console/src/managed/managedRoutes.tsx`

**Interfaces:**
- Consumes: Tasks 8 to 14; `ManagedSessionValue.refreshAccess`.
- Produces:
  - `pages/managed/auditView.ts`: `KNOWN_ACTIONS`, `RESULTS`, `actionLabel(action)`, `detailLabel(key)`, `detailEntries(details)`, `DetailValue`. `ActivityManagedPage.tsx`, `MyAccessPage.tsx`; routes `activity` (set scope and root scope) and `settings`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/activity.test.tsx`:

```tsx
import { cleanup, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { actionLabel, detailEntries } from './auditView';
import { auditItem, fakeManagedApi, meWith, OTHER_SET_ID, SET_ID } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const ROLLOUT = '33333333-3333-4333-8333-333333333333';

describe('audit view helpers', () => {
  it('labels known actions and shows unknown ones raw', () => {
    expect(actionLabel('revision.publish')).toBe('Revision published');
    expect(actionLabel('deployment_set.policy_update')).toBe('Rollout policy changed');
    expect(actionLabel('weird.thing')).toBe('weird.thing');
    expect(actionLabel('constructor')).toBe('constructor');
  });

  it('turns details into labelled values, links generations and rollouts, and masks secrets', () => {
    const entries = detailEntries({ generation: 5, rollout_id: ROLLOUT, forced: true, codes: ['A', 'B'], api_key: 'k', rollback_of: -1, odd: { a: 1 } });
    const byKey = Object.fromEntries(entries.map((e) => [e.key, e]));
    expect(byKey.generation).toMatchObject({ label: 'Generation', value: { kind: 'generation', generation: 5 } });
    expect(byKey.rollout_id!.value).toEqual({ kind: 'rollout', id: ROLLOUT });
    expect(byKey.forced!.value).toEqual({ kind: 'text', text: 'Yes' });
    expect(byKey.codes!.value).toEqual({ kind: 'text', text: 'A, B' });
    expect(byKey.api_key!.value).toEqual({ kind: 'text', text: '••• masked' });
    expect(byKey.rollback_of!.value.kind).toBe('text');
    expect(byKey.odd).toMatchObject({ label: 'odd', value: { kind: 'text', text: '{"a":1}' } });
  });
});

describe('Activity', () => {
  it('lists the audit trail of this set with friendly labels, set names, results and request ids', async () => {
    const api = fakeManagedApi({
      listAudit: async () => ({ items: [auditItem(2, { result: 'denied' }), auditItem(1, { action: 'weird.thing', set_id: OTHER_SET_ID, result: 'ok' })], next_before: null }),
    });
    renderManaged('/sets/payments/activity', api);
    const table = await screen.findByRole('table', { name: 'Audit trail, newest first' });
    const rows = within(table).getAllByRole('row');
    expect(within(rows[1]!).getByText('Revision published')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('payments')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('Denied')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('44444444')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('weird.thing')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('search')).toBeInTheDocument();
    expect(api.listAudit).toHaveBeenCalledWith({ set_id: SET_ID, before: undefined, limit: 50 });
    expect(screen.getByText(/Sign-ins and sign-outs are in your identity provider/)).toBeInTheDocument();
  });

  it('widens to every visible set, applies filters with the query parameters, and pages with before', async () => {
    const api = fakeManagedApi({
      listAudit: async (query) => (query?.before === 2 ? { items: [auditItem(1)], next_before: null } : { items: [auditItem(3), auditItem(2)], next_before: 2 }),
    });
    const { user } = renderManaged('/sets/payments/activity', api);
    await screen.findByRole('table');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Show' }), 'all');
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ before: undefined, limit: 50 }));
    await user.selectOptions(screen.getByRole('combobox', { name: 'Action' }), 'revision.publish');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Result' }), 'ok');
    await user.type(screen.getByRole('textbox', { name: 'Actor' }), ' pat ');
    await user.click(screen.getByRole('button', { name: 'Apply filters' }));
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ action: 'revision.publish', actor: 'pat', result: 'ok', before: undefined, limit: 50 }));
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ action: 'revision.publish', actor: 'pat', result: 'ok', before: 2, limit: 50 }));
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ before: undefined, limit: 50 }));
  });

  it('shows all visible sets at the root, without a scope switch', async () => {
    const api = fakeManagedApi();
    renderManaged('/activity', api);
    await screen.findByRole('table');
    expect(screen.queryByRole('combobox', { name: 'Show' })).toBeNull();
    expect(api.listAudit).toHaveBeenCalledWith({ before: undefined, limit: 50 });
  });

  it('treats 403 forbidden as no access, not as an error', async () => {
    const api = fakeManagedApi({ listAudit: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', { required_role: 'viewer' })) });
    renderManaged('/activity', api);
    expect(await screen.findByText(/has no access to any deployment set, so there is no activity/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows other failures as a problem card with the request id, and an empty result as no match', async () => {
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => Promise.reject(new ApiError(503, 'database_unavailable', 'x', { request_id: 'rq-5' })) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('rq-5');
    cleanup();
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => ({ items: [], next_before: null }) }));
    expect(await screen.findByText('No activity matches.')).toBeInTheDocument();
  });

  it('renders actors and unknown actions as text, never as markup', async () => {
    const hostile = '<img src=x onerror=alert(1)>';
    const api = fakeManagedApi({ listAudit: async () => ({ items: [auditItem(1, { actor: hostile, action: hostile, result: hostile })], next_before: null }) });
    const { container } = renderManaged('/activity', api);
    await screen.findByRole('table');
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(screen.getAllByText(hostile).length).toBeGreaterThan(0);
  });

  it('opens a drawer with labelled details, masked secrets and links to the revision and rollout', async () => {
    const row = auditItem(1, { details: { generation: 5, rollout_id: ROLLOUT, forced: true, token: 'sekrit' } });
    const { user } = renderManaged('/sets/payments/activity', fakeManagedApi({ listAudit: async () => ({ items: [row], next_before: null }) }));
    await user.click(await screen.findByRole('button', { name: 'Details of Revision published' }));
    const dialog = await screen.findByRole('dialog', { name: 'Audit entry' });
    expect(within(dialog).getByRole('link', { name: '5' })).toHaveAttribute('href', '/sets/payments/configuration/revisions/5');
    expect(within(dialog).getByRole('link', { name: ROLLOUT })).toHaveAttribute('href', `/sets/payments/configuration/rollouts/${ROLLOUT}`);
    expect(within(dialog).getByText('Yes')).toBeInTheDocument();
    expect(within(dialog).getByText('••• masked')).toBeInTheDocument();
    expect(dialog.textContent).not.toContain('sekrit');
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('links to another set with a full URL when the row belongs to a different set', async () => {
    const row = auditItem(1, { set_id: OTHER_SET_ID, details: { generation: 2 } });
    const { user } = renderManaged('/activity', fakeManagedApi({ listAudit: async () => ({ items: [row], next_before: null }) }));
    await user.click(await screen.findByRole('button', { name: /Details of/ }));
    expect(within(await screen.findByRole('dialog')).getByRole('link', { name: '2' })).toHaveAttribute('href', '/sets/search/configuration/revisions/2');
  });
});

describe('My access', () => {
  it('shows identity, global role and the role on each set, read-only', async () => {
    const api = fakeManagedApi({ getMe: async () => meWith('editor', { global_role: 'admin' }) });
    renderManaged('/sets/payments/settings', api);
    expect(await screen.findByRole('heading', { name: 'My access' })).toBeInTheDocument();
    expect(within(screen.getByRole('main')).getByText('Vera Viewer')).toBeInTheDocument();
    expect(screen.getByText('https://idp.example')).toBeInTheDocument();
    const table = screen.getByRole('table', { name: 'Your role on each deployment set' });
    expect(within(table).getByText('payments').closest('tr')).toHaveTextContent('Editor');
    expect(within(table).getByText('search').closest('tr')).toHaveTextContent('Viewer');
    expect(within(screen.getByRole('main')).queryByRole('combobox')).toBeNull();
    expect(within(screen.getByRole('main')).queryByRole('textbox')).toBeNull();
  });

  it('refreshes the roles on request and says so', async () => {
    let role: 'viewer' | 'publisher' = 'viewer';
    const api = fakeManagedApi({ getMe: async () => meWith(role) });
    const { user } = renderManaged('/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    role = 'publisher';
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    expect(await screen.findByText('Your access was refreshed.')).toBeInTheDocument();
    expect(within(screen.getByRole('table')).getByText('payments').closest('tr')).toHaveTextContent('Publisher');
  });

  it('says when it could not refresh', async () => {
    let down = false;
    const api = fakeManagedApi({
      getMe: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    const { user } = renderManaged('/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    down = true;
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    expect(await screen.findByText(/could not be refreshed/)).toBeInTheDocument();
  });

  it('opens from the account menu', async () => {
    const { user, router } = renderManaged('/sets/payments/', fakeManagedApi());
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'My access' }));
    expect(router.state.location.pathname).toBe('/sets/payments/settings');
  });
});
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/activity.test.tsx src/pages/managed/configuration.test.tsx)
```

Expected:

```text
 ❯ src/pages/managed/activity.test.tsx (0 test)
 FAIL  src/pages/managed/activity.test.tsx [ src/pages/managed/activity.test.tsx ]
 ❯ TransformPluginContext._formatLog node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8993:39
 ❯ TransformPluginContext.error node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:8990:14
 ❯ resolveId node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:27938:18
 ❯ node_modules/.pnpm/vite@8.4.0_@types+node@24.19.5/node_modules/vite/dist/node/chunks/node.js:28037:23
...
 Test Files  1 failed | 1 passed (2)
      Tests  8 passed (8)
```

- [ ] **Step 3: Implement**

Patch `apps/web-console/src/i18n/managed.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/i18n/managed.ts b/apps/web-console/src/i18n/managed.ts
index d305893..db13b24 100644
--- a/apps/web-console/src/i18n/managed.ts
+++ b/apps/web-console/src/i18n/managed.ts
@@ -360,6 +360,91 @@ export const managedStrings = {
     rollout: 'Newest rollout',
   },
 
+  activity: {
+    title: 'Activity',
+    scopeLabel: 'Show',
+    thisSet: 'This deployment set',
+    allSets: 'All deployment sets I can see',
+    tableLabel: 'Audit trail, newest first',
+    loading: 'Loading activity…',
+    empty: 'No activity matches.',
+    noAccess: 'Your account has no access to any deployment set, so there is no activity to show. Ask an administrator to grant a role in your identity provider.',
+    notInLog: 'Sign-ins and sign-outs are in your identity provider’s log, not here: the control plane has no endpoint for them. This list is read-only and cannot be exported.',
+    filters: 'Filters',
+    action: 'Action',
+    actor: 'Actor',
+    result: 'Result',
+    anyAction: 'Any action',
+    anyResult: 'Any result',
+    apply: 'Apply filters',
+    clear: 'Clear filters',
+    columns: { time: 'Time', actor: 'Actor', role: 'Role', action: 'Action', set: 'Deployment set', result: 'Result', request: 'Request id' },
+    details: 'Details',
+    openDetails: (action: string) => `Details of ${action}`,
+    drawerTitle: 'Audit entry',
+    close: 'Close',
+    noDetails: 'No details were recorded.',
+    masked: 'Values that look secret are masked.',
+    unknownSet: 'Another deployment set',
+    noSet: 'None',
+    results: { ok: 'OK', denied: 'Denied', conflict: 'Conflict', invalid: 'Invalid', error: 'Error' } as Record<string, string>,
+    actions: {
+      'draft.update': 'Draft saved',
+      'draft.validate': 'Draft validated',
+      'revision.publish': 'Revision published',
+      'revision.rollback': 'Rolled back',
+      'rollout.promote': 'Rollout promoted',
+      'rollout.halt': 'Rollout halted',
+      'deployment_set.create': 'Deployment set created',
+      'deployment_set.policy_update': 'Rollout policy changed',
+      'node.register': 'Node registered',
+      'node.delete': 'Node deleted',
+      'node.update': 'Node updated',
+      'role.assign': 'Role assigned',
+      'role.remove': 'Role removed',
+    } as Record<string, string>,
+    detailLabels: {
+      generation: 'Generation',
+      rollout_id: 'Rollout',
+      rollout: 'Rollout',
+      forced: 'Forced',
+      automatic: 'Automatic',
+      error_codes: 'Error codes',
+      codes: 'Error codes',
+      state: 'State change',
+      from: 'From',
+      to: 'To',
+      rollback_of: 'Rolled back from',
+      name: 'Name',
+      canary_soak_seconds: 'Canary soak (s)',
+      max_stale_seconds: 'Staleness limit (s)',
+      mode: 'Mode',
+      reset_draft: 'Replaced the draft',
+    } as Record<string, string>,
+    yes: 'Yes',
+    no: 'No',
+  },
+
+  access: {
+    title: 'My access',
+    intro: 'Your identity and the role you hold on each deployment set. Roles come from your identity provider; the console cannot change them.',
+    identity: 'Identity',
+    display: 'Name',
+    subject: 'Subject',
+    issuer: 'Issuer',
+    globalRole: 'Global role',
+    none: 'None',
+    setRoles: 'Roles on deployment sets',
+    tableLabel: 'Your role on each deployment set',
+    set: 'Deployment set',
+    role: 'Role',
+    refresh: 'Refresh my access',
+    refreshing: 'Refreshing…',
+    refreshed: 'Your access was refreshed.',
+    refreshFailed: 'Your access could not be refreshed. What is shown may be out of date.',
+    noRoles: 'You have no role on any deployment set.',
+  },
+
   problems: {
     unauthenticated: 'You are not signed in.',
     session_expired: 'Your session ended. Sign in again.',
```

Patch `apps/web-console/src/managed/Managed.module.css` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/Managed.module.css b/apps/web-console/src/managed/Managed.module.css
index 6eb533e..d0a2528 100644
--- a/apps/web-console/src/managed/Managed.module.css
+++ b/apps/web-console/src/managed/Managed.module.css
@@ -169,3 +169,20 @@
   color: var(--color-ink);
   padding: 0 var(--space-3);
 }
+.overlay {
+  position: fixed;
+  inset: 0;
+  z-index: 50;
+  background: var(--color-scrim);
+}
+.drawerRight {
+  position: fixed;
+  inset: 0 0 0 auto;
+  width: min(480px, 100vw);
+  background: var(--color-surface);
+  overflow-y: auto;
+}
+.drawerBody {
+  padding: var(--space-6);
+  outline: none;
+}
```

Patch `apps/web-console/src/managed/ManagedRoot.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/ManagedRoot.tsx b/apps/web-console/src/managed/ManagedRoot.tsx
index 0d1aeba..0bfa80a 100644
--- a/apps/web-console/src/managed/ManagedRoot.tsx
+++ b/apps/web-console/src/managed/ManagedRoot.tsx
@@ -1,6 +1,7 @@
 import { ChevronDown, LogOut, Menu as MenuIcon, UserRound } from 'lucide-react';
 import { Activity, useCallback, useEffect, useMemo, useRef, useState } from 'react';
 import { Button as AriaButton, Menu, MenuItem, MenuTrigger, Popover, type Key } from 'react-aria-components';
+import { useNavigate } from 'react-router';
 import { ApiError } from '../api/client';
 import { managedStrings } from '../i18n/managed';
 import { strings } from '../i18n/strings';
@@ -263,8 +264,9 @@ function SetNotFoundPage({ name }: { name: string }) {
 
 function ManagedHeader({ value, onOpenMenu, signingOut }: { value: ManagedSessionValue; onOpenMenu: () => void; signingOut: boolean }) {
   const roleText = value.role ? t.roles[value.role] : t.roles.none;
+  const navigate = useNavigate();
   const onAction = (key: Key) => {
-    if (key === 'access') value.assign(value.set ? `/sets/${encodeURIComponent(value.set.name)}/settings` : '/settings');
+    if (key === 'access') void navigate('/settings');
     if (key === 'logout') void value.logout();
   };
   return (
```

Patch `apps/web-console/src/managed/managedRoutes.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/managedRoutes.tsx b/apps/web-console/src/managed/managedRoutes.tsx
index eb48fdc..36d5f2c 100644
--- a/apps/web-console/src/managed/managedRoutes.tsx
+++ b/apps/web-console/src/managed/managedRoutes.tsx
@@ -2,6 +2,8 @@ import type { RouteObject } from 'react-router';
 import { ConfigurationLayout } from '../pages/managed/ConfigurationLayout';
 import { ReviewTab } from '../pages/managed/ReviewTab';
 import { RevisionsTab } from '../pages/managed/RevisionsTab';
+import { ActivityManagedPage } from '../pages/managed/ActivityManagedPage';
+import { MyAccessPage } from '../pages/managed/MyAccessPage';
 import { ApiGatewayManagedPage } from '../pages/managed/ApiGatewayManagedPage';
 import { PolicyTab } from '../pages/managed/PolicyTab';
 import { RolloutDetailPage } from '../pages/managed/RolloutDetailPage';
@@ -37,6 +39,8 @@ export function rootRoutes(): RouteObject[] {
       element: <Entry setName={null} />,
       children: [
         { index: true, element: <DeploymentSetsPage /> },
+        { path: 'activity', element: <ActivityManagedPage /> },
+        { path: 'settings', element: <MyAccessPage /> },
         { path: '*', element: <NotFoundPage /> },
       ],
     },
@@ -63,6 +67,8 @@ export function setRoutes(setName: string): RouteObject[] {
             { path: 'policy', element: <PolicyTab /> },
           ],
         },
+        { path: 'activity', element: <ActivityManagedPage /> },
+        { path: 'settings', element: <MyAccessPage /> },
         { path: 'gateways/api-gateway', element: <ApiGatewayManagedPage /> },
         { path: 'gateways', element: <Navigate to="api-gateway" replace /> },
         ...sampleGatewayRoutes,
```

Create `apps/web-console/src/pages/managed/ActivityManagedPage.tsx`:

```tsx
import { useState, type FormEvent } from 'react';
import { Dialog, Modal, ModalOverlay } from 'react-aria-components';
import { Link } from 'react-router';
import { ApiError } from '../../api/client';
import { managedStrings } from '../../i18n/managed';
import { useRequiredManaged } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionPath, rolloutPath, setUrl } from '../../managed/managedPaths';
import { usePaged } from '../../managed/usePaged';
import { CopyValue, LoadMore, ProblemCard, Skeleton, StatusBadge } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import type { AuditItem, AuditQuery } from '../../managed/types';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { actionLabel, detailEntries, KNOWN_ACTIONS, RESULTS } from './auditView';
import { localTime } from './format';
import { Time } from './Time';

const t = managedStrings.activity;
const RESULT_TONE = { ok: 'neutral', denied: 'warning', conflict: 'warning', invalid: 'warning', error: 'danger' } as const;

/** Activity in managed mode: the control plane's audit trail, read-only. Inside a set it can widen to all visible sets. */
export function ActivityManagedPage() {
  const session = useRequiredManaged();
  const inSet = session.set !== null;
  const [all, setAll] = useState(!inSet);
  const [filters, setFilters] = useState<{ action: string; actor: string; result: string }>({ action: '', actor: '', result: '' });
  const [draft, setDraft] = useState(filters);
  const [open, setOpen] = useState<AuditItem | null>(null);

  const query: AuditQuery = {
    ...(!all && session.set ? { set_id: session.set.id } : {}),
    ...(filters.action ? { action: filters.action } : {}),
    ...(filters.actor ? { actor: filters.actor } : {}),
    ...(filters.result ? { result: filters.result } : {}),
  };
  const key = `audit:${JSON.stringify(query)}`;
  const paged = usePaged<AuditItem>((before) => session.api.listAudit({ ...query, before, limit: 50 }), key, (row) => row.id);

  // A caller with no role anywhere gets 403 forbidden: that is "no access", not an error (spec section 6.3).
  const noAccess = paged.error instanceof ApiError && paged.error.status === 403 && paged.error.code === 'forbidden';
  const setName = (id: string | null) => (id === null ? t.noSet : (session.sets.find((s) => s.id === id)?.name ?? t.unknownSet));
  const asOf = paged.error !== null && paged.updatedAt !== null ? localTime(new Date(paged.updatedAt).toISOString()) : null;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    setFilters({ action: draft.action.trim(), actor: draft.actor.trim(), result: draft.result });
  };

  return (
    <>
      <PageHeader title={t.title} />
      <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
        <p className={styles.muted}>{t.notInLog}</p>
        {noAccess ? (
          <p role="status">{t.noAccess}</p>
        ) : (
          <>
            <form className={styles.row} onSubmit={submit} aria-label={t.filters}>
              {inSet && (
                <label>
                  {t.scopeLabel}{' '}
                  <select value={all ? 'all' : 'set'} onChange={(event) => setAll(event.target.value === 'all')}>
                    <option value="set">{t.thisSet}</option>
                    <option value="all">{t.allSets}</option>
                  </select>
                </label>
              )}
              <label>
                {t.action}{' '}
                <select value={draft.action} onChange={(event) => setDraft({ ...draft, action: event.target.value })}>
                  <option value="">{t.anyAction}</option>
                  {KNOWN_ACTIONS.map((action) => (
                    <option key={action} value={action}>
                      {actionLabel(action)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                {t.actor} <input type="text" maxLength={255} value={draft.actor} onChange={(event) => setDraft({ ...draft, actor: event.target.value })} />
              </label>
              <label>
                {t.result}{' '}
                <select value={draft.result} onChange={(event) => setDraft({ ...draft, result: event.target.value })}>
                  <option value="">{t.anyResult}</option>
                  {RESULTS.map((result) => (
                    <option key={result} value={result}>
                      {t.results[result]}
                    </option>
                  ))}
                </select>
              </label>
              <Button type="submit" variant="secondary">
                {t.apply}
              </Button>
              <Button
                variant="quiet"
                onPress={() => {
                  const empty = { action: '', actor: '', result: '' };
                  setDraft(empty);
                  setFilters(empty);
                }}
              >
                {t.clear}
              </Button>
            </form>
            {paged.loading && paged.error === null && <Skeleton label={t.loading} />}
            {paged.error !== null && <ProblemCard error={paged.error} onRetry={paged.refresh} />}
            {asOf && <p className={styles.muted}>{managedStrings.common.updatedAsOf(asOf)}</p>}
            {!paged.loading && paged.error === null && paged.items.length === 0 && <p role="status">{t.empty}</p>}
            {paged.items.length > 0 && (
              <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
                <table className={styles.table}>
                  <caption className="visually-hidden">{t.tableLabel}</caption>
                  <thead>
                    <tr>
                      <th scope="col">{t.columns.time}</th>
                      <th scope="col">{t.columns.actor}</th>
                      <th scope="col">{t.columns.role}</th>
                      <th scope="col">{t.columns.action}</th>
                      <th scope="col">{t.columns.set}</th>
                      <th scope="col">{t.columns.result}</th>
                      <th scope="col">{t.columns.request}</th>
                      <th scope="col">{t.details}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {paged.items.map((row) => (
                      <tr key={row.id}>
                        <td>
                          <Time value={row.ts} />
                        </td>
                        <td>
                          <UntrustedText value={row.actor} />
                        </td>
                        <td>{row.role ?? managedStrings.common.none}</td>
                        <td>
                          <UntrustedText value={actionLabel(row.action)} />
                        </td>
                        <td>
                          <UntrustedText value={setName(row.set_id)} />
                        </td>
                        <td>
                          <StatusBadge tone={RESULT_TONE[row.result as keyof typeof RESULT_TONE] ?? 'neutral'}>
                            {Object.hasOwn(t.results, row.result) ? t.results[row.result] : <UntrustedText value={row.result} />}
                          </StatusBadge>
                        </td>
                        <td>
                          <CopyValue value={row.request_id} shown={row.request_id.slice(0, 8)} label={t.columns.request.toLowerCase()} />
                        </td>
                        <td>
                          <Button variant="quiet" aria-label={t.openDetails(actionLabel(row.action))} onPress={() => setOpen(row)}>
                            {t.details}
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <LoadMore paged={paged} />
          </>
        )}
      </section>
      <ModalOverlay isOpen={open !== null} onOpenChange={(isOpen) => !isOpen && setOpen(null)} isDismissable className={styles.overlay}>
        <Modal className={styles.drawerRight}>
          <Dialog aria-label={t.drawerTitle} className={styles.drawerBody}>
            {open && <AuditDetails row={open} setName={setName(open.set_id)} onClose={() => setOpen(null)} />}
          </Dialog>
        </Modal>
      </ModalOverlay>
    </>
  );
}

function AuditDetails({ row, setName, onClose }: { row: AuditItem; setName: string; onClose: () => void }) {
  const session = useRequiredManaged();
  const entries = detailEntries(row.details);
  const setOfRow = session.sets.find((s) => s.id === row.set_id);
  // A link to a revision or rollout only when the row's set is known and this page can reach it.
  const link = (path: string) => (setOfRow ? setUrl(setOfRow.name, path) : null);
  return (
    <div className={styles.stack}>
      <h2 className={card.cardTitle}>{t.drawerTitle}</h2>
      <dl className={view.facts}>
        <div>
          <dt>{t.columns.action}</dt>
          <dd>
            <UntrustedText value={actionLabel(row.action)} /> <code>{row.action}</code>
          </dd>
        </div>
        <div>
          <dt>{t.columns.actor}</dt>
          <dd>
            <UntrustedText value={row.actor} />
          </dd>
        </div>
        <div>
          <dt>{t.columns.set}</dt>
          <dd>
            <UntrustedText value={setName} />
          </dd>
        </div>
        <div>
          <dt>{t.columns.time}</dt>
          <dd>
            <Time value={row.ts} />
          </dd>
        </div>
        <div>
          <dt>{t.columns.request}</dt>
          <dd>
            <CopyValue value={row.request_id} label={t.columns.request.toLowerCase()} />
          </dd>
        </div>
      </dl>
      <h3>{t.details}</h3>
      {entries.length === 0 ? (
        <p>{t.noDetails}</p>
      ) : (
        <dl className={view.facts}>
          {entries.map((entry) => (
            <div key={entry.key}>
              <dt>{entry.label}</dt>
              <dd>
                {entry.value.kind === 'generation' && (session.set && setOfRow?.id === session.set.id ? (
                  <Link to={revisionPath(entry.value.generation)}>{entry.value.generation}</Link>
                ) : link(revisionPath(entry.value.generation)) ? (
                  <a href={link(revisionPath(entry.value.generation))!}>{entry.value.generation}</a>
                ) : (
                  entry.value.generation
                ))}
                {entry.value.kind === 'rollout' && (session.set && setOfRow?.id === session.set.id ? (
                  <Link to={rolloutPath(entry.value.id)}>{entry.value.id}</Link>
                ) : link(rolloutPath(entry.value.id)) ? (
                  <a href={link(rolloutPath(entry.value.id))!}>{entry.value.id}</a>
                ) : (
                  <code>{entry.value.id}</code>
                ))}
                {entry.value.kind === 'text' && <UntrustedText value={entry.value.text} />}
              </dd>
            </div>
          ))}
        </dl>
      )}
      <p className={styles.muted}>{t.masked}</p>
      <Button variant="secondary" onPress={onClose}>
        {t.close}
      </Button>
    </div>
  );
}
```

Create `apps/web-console/src/pages/managed/MyAccessPage.tsx`:

```tsx
import { useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { useRequiredManaged } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';

const t = managedStrings.access;

/** Settings › My access: who you are and what you may do, read-only (D15: the console edits no roles). */
export function MyAccessPage() {
  const session = useRequiredManaged();
  const [state, setState] = useState<'idle' | 'busy' | 'done'>('idle');
  const { me } = session;
  const refresh = async () => {
    setState('busy');
    await session.refreshAccess();
    setState('done');
  };
  return (
    <>
      <PageHeader title={t.title} />
      <section className={`${card.card} ${styles.stack}`} aria-label={t.identity}>
        <p className={styles.muted}>{t.intro}</p>
        <dl className={view.facts}>
          <div>
            <dt>{t.display}</dt>
            <dd>
              <UntrustedText value={session.display} />
            </dd>
          </div>
          <div>
            <dt>{t.subject}</dt>
            <dd>
              <UntrustedText value={me.subject} code />
            </dd>
          </div>
          <div>
            <dt>{t.issuer}</dt>
            <dd>
              <UntrustedText value={me.issuer} code />
            </dd>
          </div>
          <div>
            <dt>{t.globalRole}</dt>
            <dd>{me.global_role ? managedStrings.roles[me.global_role] : t.none}</dd>
          </div>
        </dl>
        <h2 className={card.cardTitle}>{t.setRoles}</h2>
        {me.set_roles.length === 0 ? (
          <p>{t.noRoles}</p>
        ) : (
          <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
            <table className={styles.table}>
              <caption className="visually-hidden">{t.tableLabel}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.set}</th>
                  <th scope="col">{t.role}</th>
                </tr>
              </thead>
              <tbody>
                {me.set_roles.map((entry) => (
                  <tr key={entry.set_id}>
                    <th scope="row">
                      <UntrustedText value={entry.name} />
                    </th>
                    <td>{entry.role ? managedStrings.roles[entry.role] : managedStrings.roles.none}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <div className={styles.row}>
          <Button variant="secondary" isDisabled={state === 'busy'} onPress={() => void refresh()}>
            {state === 'busy' ? t.refreshing : t.refresh}
          </Button>
          <span role="status">{state === 'done' ? (session.accessError ? t.refreshFailed : t.refreshed) : ''}</span>
        </div>
      </section>
    </>
  );
}
```

Create `apps/web-console/src/pages/managed/auditView.ts`:

```ts
import { managedStrings } from '../../i18n/managed';
import { maskSecrets } from '../../managed/untrusted';

const t = managedStrings.activity;

export const KNOWN_ACTIONS = Object.keys(t.actions);
export const RESULTS = ['ok', 'denied', 'conflict', 'invalid', 'error'] as const;

/** A friendly label for a known action; an unknown one is shown raw (as text). */
export const actionLabel = (action: string): string => (Object.hasOwn(t.actions, action) ? t.actions[action]! : action);

export const detailLabel = (key: string): string => (Object.hasOwn(t.detailLabels, key) ? t.detailLabels[key]! : key);

export type DetailValue =
  | { kind: 'text'; text: string }
  | { kind: 'generation'; generation: number }
  | { kind: 'rollout'; id: string };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const plain = (value: unknown): string => {
  if (typeof value === 'boolean') return value ? t.yes : t.no;
  if (Array.isArray(value)) return value.map((v) => plain(v)).join(', ');
  if (value !== null && typeof value === 'object') return JSON.stringify(value);
  return String(value ?? '');
};

/**
 * The details of an audit row as labelled values. Generation and rollout ids become links in the page;
 * everything else is text. Values under secret-looking keys are masked first (D21).
 */
export function detailEntries(details: Record<string, unknown>): { key: string; label: string; value: DetailValue }[] {
  const masked = maskSecrets(details) as Record<string, unknown>;
  return Object.entries(masked).map(([key, value]) => {
    let shown: DetailValue = { kind: 'text', text: plain(value) };
    if ((key === 'generation' || key === 'rollback_of') && typeof value === 'number' && Number.isSafeInteger(value) && value > 0) {
      shown = { kind: 'generation', generation: value };
    } else if ((key === 'rollout_id' || key === 'rollout') && typeof value === 'string' && UUID.test(value)) {
      shown = { kind: 'rollout', id: value };
    }
    return { key, label: detailLabel(key), value: shown };
  });
}
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd apps/web-console && pnpm vitest run src/pages/managed/activity.test.tsx src/pages/managed/configuration.test.tsx)
```

Expected:

```text
 Test Files  2 passed (2)
      Tests  22 passed (22)
```

Then the type check and the linter, and the whole suite. (`src/local/RuntimeUi.test.tsx` has one test, "greys a stale badge and says the status is unavailable when polling fails", that fails now and then when the machine is loaded, with or without this work; if it is the only failure, run it alone and it passes.)

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  73 passed (73)
      Tests  861 passed (861)
```

This task changes what the production build contains, so build it too (the main chunk must stay under 800 kB; the managed code is a separate lazy chunk):

```bash
(cd apps/web-console && pnpm build)
```

Expected:

```text
ualClusterPage-DU6OeFKU.js       6.29 kB │ gzip:   1.87 kB
dist/assets/Charts-CwcDsGjW.js                   6.58 kB │ gzip:   1.92 kB
dist/assets/ApiGatewayDetailPage-Ck8iblSt.js     6.63 kB │ gzip:   1.85 kB
dist/assets/UpstreamEditorPage-D8eB21_i.js       6.69 kB │ gzip:   2.25 kB
dist/assets/AiModelsPage-DKQIQJ0V.js             6.98 kB │ gzip:   2.20 kB
dist/assets/RouteEditorPage-CszLDU0Y.js          7.73 kB │ gzip:   2.32 kB
dist/assets/PolicyEditorPage-DEddeDIz.js         8.16 kB │ gzip:   3.05 kB
dist/assets/Tabs-WGcqEe06.js                     8.25 kB │ gzip:   2.98 kB
dist/assets/GatewaysPage-DYBd4A7b.js             8.88 kB │ gzip:   2.68 kB
dist/assets/NetworksPage-CJx0EwA-.js             9.11 kB │ gzip:   3.06 kB
dist/assets/ConfigurationPage-DjJgdThP.js       14.14 kB │ gzip:   4.72 kB
dist/assets/TrafficMapPage-Cbt9tBCV.js          24.69 kB │ gzip:   8.31 kB
dist/assets/FindInDraft-BDWK_LtO.js             58.41 kB │ gzip:  16.24 kB
dist/assets/managedRoutes-X0rdkecK.js           62.36 kB │ gzip:  16.29 kB
dist/assets/index-DET2JjJW.js                  781.32 kB │ gzip: 239.34 kB
✓ built in 291ms
$ node scripts/gen-types.mjs --check && tsc -p tsconfig.json && vite build
```

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/src/i18n/managed.ts \
  apps/web-console/src/managed/Managed.module.css \
  apps/web-console/src/managed/ManagedRoot.tsx \
  apps/web-console/src/managed/managedRoutes.tsx \
  apps/web-console/src/pages/managed/ActivityManagedPage.tsx \
  apps/web-console/src/pages/managed/MyAccessPage.tsx \
  apps/web-console/src/pages/managed/activity.test.tsx \
  apps/web-console/src/pages/managed/auditView.ts && git commit -m "feat(console): audit trail view and My access"
```

---

### Task 16: Browser suite against the scripted fake: states, widths, axe, CSP, evidence

Spec §18 (`e2e-managed-fake`), §14, §15, §17.2, D18, D22. Every hard-to-produce state is exercised deterministically against the real console server with a fake IdP and a scripted fake control plane: sign-in and its failures, the three role levels, each of the 13 fleet states, revisions, rollouts (canary soak, halted with NACK codes, not found), policy, nodes, hostile node text, audit, My access, the control plane down and back, and a session that ends. This is the first time the production build runs under the console server's Content-Security-Policy in a real browser, which the spec says to verify, not assume (§17.2, §24); it found four defects, fixed here.

**Files:**
- Create: `apps/web-console/playwright.managed-fake.config.ts`, `apps/web-console/scripts/managed-fake-stack.py`, `apps/web-console/tests/e2e-managed-fake/helpers.ts`, `apps/web-console/tests/e2e-managed-fake/managed.spec.ts`, `docs/evidence/console-u3-managed/README.md`
- Modify: `apps/web-console/index.html`, `apps/web-console/package.json`, `apps/web-console/src/managed/Managed.module.css`, `apps/web-console/src/pages/managed/ConfigurationLayout.tsx`, `apps/web-console/src/pages/managed/configuration.test.tsx`, `apps/web-console/src/schema/schemaCheck.test.ts`, `apps/web-console/src/schema/schemaCheck.ts`, `apps/web-console/src/styles/global.css`, `python/managed-console/tests/fake_idp.py`

**Interfaces:**
- Consumes: Tasks 1 to 15.
- Produces:
  - `apps/web-console/scripts/managed-fake-stack.py`, `playwright.managed-fake.config.ts`, `tests/e2e-managed-fake/{helpers,managed.spec}.ts` (helpers: `stack.{reset,state,idp,controlPlane}`, `signIn(page, user, path?)`, `openNavigation(page)`, `checkPage(page, name, testInfo)`, the `test` fixture with the CSP gate, builders `node`, `nodes`, `rolloutRow`, `rolloutDetail`, `fleetScenario`); script `pnpm test:e2e:managed-fake`; `docs/evidence/console-u3-managed/` with the README and 132 screenshots.
  - Fixes: `checkSchema` compiles its validator lazily; `index.html` claims react-aria's style id and `global.css` holds its rule; `ConfigurationLayout`'s `TabPanel` is keyed by the tab; `.region` is `position: relative` and `.stack` has `grid-template-columns: minmax(0, 1fr)`.

- [ ] **Step 1: Add the fake stack, its Playwright configuration and the suite**

`scripts/managed-fake-stack.py` starts the real console server on port 8094 serving the built console, a fake OIDC identity provider and a scripted fake control plane on 8194; a stack-control server on 8196 lets a test set what the control plane answers (`POST /state`, `/reset`, `/idp`, `/cp`), so every state that is hard to produce is deterministic. The suite runs at four widths (1440, 1024, 768, 390) with one worker, resets the stack before each test, runs axe (WCAG 2.2 AA tags) and a no-horizontal-scroll check on every state, saves a screenshot per state under `docs/evidence/console-u3-managed/screenshots/<width>/`, and fails a test on any Content-Security-Policy violation the page reports. It is skipped unless `ZAAF_E2E_MANAGED_FAKE=1`.

Patch `python/managed-console/tests/fake_idp.py` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/python/managed-console/tests/fake_idp.py b/python/managed-console/tests/fake_idp.py
index 9c5fa34..876f6c2 100644
--- a/python/managed-console/tests/fake_idp.py
+++ b/python/managed-console/tests/fake_idp.py
@@ -18,7 +18,7 @@ import time
 from collections import Counter
 from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
 from typing import Any
-from urllib.parse import parse_qs, urlsplit
+from urllib.parse import parse_qs, urlencode, urlsplit
 
 from cryptography.hazmat.primitives import hashes
 from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
@@ -77,6 +77,10 @@ class FakeIdp:
         self.id_header: dict[str, Any] = {}
         self.access_claims: dict[str, Any] = {}
         self.groups: dict[str, list[str]] = {}  # sub -> the `groups` claim of that user's access tokens
+        # A real browser can sign in through GET /authorize: `login_as` is who the user is, `deny` an error code
+        # that the IdP sends back instead of a code (the end-to-end suites use both).
+        self.login_as: str | None = None
+        self.deny: str | None = None
         self.requests: Counter[str] = Counter()
         self.token_calls: list[dict[str, str]] = []
         self._codes: dict[str, dict[str, Any]] = {}
@@ -96,7 +100,33 @@ class FakeIdp:
                 self.end_headers()
                 self.wfile.write(raw)
 
+            def _redirect(self, location: str) -> None:
+                self.send_response(302)
+                self.send_header("location", location)
+                self.send_header("content-length", "0")
+                self.end_headers()
+
+            def _browser(self) -> bool:
+                """GET /authorize (the user signs in) and GET /logout (back to the console). Not subject to `available`."""
+                parts = urlsplit(self.path)
+                query = {k: v[0] for k, v in parse_qs(parts.query).items()}
+                if parts.path == "/authorize":
+                    if idp.login_as is None and idp.deny is None:
+                        self._send(400, {"error": "no user"})
+                    elif idp.deny is not None:
+                        self._redirect(f"{query['redirect_uri']}?{urlencode({'error': idp.deny, 'state': query['state']})}")
+                    else:
+                        done = idp.authorize(idp.issuer + self.path, sub=idp.login_as)
+                        self._redirect(f"{query['redirect_uri']}?{urlencode(done)}")
+                    return True
+                if parts.path == "/logout":
+                    self._redirect(query.get("post_logout_redirect_uri", "/"))
+                    return True
+                return False
+
             def do_GET(self) -> None:
+                if self._browser():
+                    return
                 idp.requests[self.path] += 1
                 if idp.delay:
                     time.sleep(idp.delay)
```

Create `apps/web-console/scripts/managed-fake-stack.py`:

```python
"""Starts the managed-console fake stack (playwright.managed-fake.config.ts): the real console server
(`zaaf-console-managed`) on port 8094 serving the built console, a fake OIDC identity provider, and a
scripted fake control plane on port 8194. A third, stack-control server on 8196 lets a test change what
the fake control plane answers and what the identity provider does, so every state that is hard to produce
(canary soak, halted with NACK codes, stale nodes, control plane down, session expiry) is deterministic.

    POST /state   {"<key>": value, ...}  replaces those keys of the control plane's data
    POST /reset                           back to the default data, identity provider and control plane up
    POST /idp     {"login_as": "vera", "deny": null, "available": true, "fail_refresh": false}
    POST /cp      {"up": false}           stops (or starts) the control plane's listener

The fake control plane decodes the `sub` of the Bearer token (the identity provider signs it; nothing is
verified here, the real control plane does that in the real-stack suite) and answers per user: `users`
maps a subject to `{"global": role|null, "sets": {set name: role}}`.

Runs until SIGTERM or SIGINT, then stops the console server and removes its temporary directory.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

WEB = Path(__file__).resolve().parent.parent
REPO = WEB.parent.parent
sys.path.insert(0, str(REPO / "python" / "managed-console" / "tests"))

from fake_idp import FakeIdp, SigningKey  # noqa: E402
from pki import TestCa  # noqa: E402

CONSOLE_PORT = 8094
CP_PORT = 8194
CONTROL_PORT = 8196
ROLES = ["viewer", "editor", "publisher", "admin"]

PAYMENTS = "11111111-1111-4111-8111-111111111111"
SEARCH = "22222222-2222-4222-8222-222222222222"
ROLLOUT = "33333333-3333-4333-8333-333333333333"
SHA = "ab" * 32


def default_state() -> dict:
    node = lambda name, **over: {  # noqa: E731
        "node_id": name, "description": None, "canary": False, "cohort": False, "connected": True,
        "connected_at": "2026-12-16T10:00:00Z", "last_seen_at": "2026-12-16T11:59:30Z", "runtime_version": "1.0.0",
        "capabilities": ["managed_staleness"], "compatibility": "compatible", "missing_capabilities": [],
        "certificate": {"serial": "01", "not_after": "2030-12-16T00:00:00Z"},
        "active": {"epoch": 1, "generation": 5, "content_sha256": SHA}, "desired": {"epoch": 1, "generation": 5, "content_sha256": SHA},
        "converged": True, "stale_after": None,
        "last_result": {"status": "ack", "epoch": 1, "generation": 5, "at": "2026-12-16T11:00:00Z", "errors": []}, **over,
    }
    document = lambda routes: {  # noqa: E731
        "apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "metadata": {"name": "payments"},
        "spec": {"listeners": [{"id": "http"}], "routes": [{"id": f"r{i}"} for i in range(routes)],
                 "backends": [{"id": "api", "token": "do-not-show"}], "policies": [], "plugins": []},
    }
    revision = lambda g, **over: {  # noqa: E731
        "set_id": PAYMENTS, "generation": g, "content_sha256": f"{g:02d}" * 32, "draft_version": g, "published_by": "pat-publisher",
        "published_at": f"2026-12-{10 + g}T10:00:00Z", "kind": "publish", "rollback_of": None, "max_stale_seconds": None, **over,
    }
    return {
        "users": {
            "vera": {"global": None, "sets": {"payments": "viewer", "search": "viewer"}},
            "ed": {"global": None, "sets": {"payments": "editor", "search": "viewer"}},
            "pub": {"global": None, "sets": {"payments": "publisher", "search": "viewer"}},
            "adm": {"global": "admin", "sets": {}},
            "nobody": {"global": None, "sets": {}},
        },
        "sets": [
            {"id": PAYMENTS, "name": "payments", "created_at": "2026-12-01T09:00:00Z", "generation": 5, "draft_version": 3},
            {"id": SEARCH, "name": "search", "created_at": "2026-12-02T09:00:00Z", "generation": 0, "draft_version": 0},
        ],
        "revisions": {PAYMENTS: [{**revision(5), "document": document(3)}, {**revision(4), "document": document(2)}, {**revision(3), "document": document(1)}], SEARCH: []},
        "rollouts": {
            PAYMENTS: [{"id": ROLLOUT, "state": "promoted", "mode": "canary", "target_generation": 5, "baseline_generation": 4, "cohort_size": 1,
                        "created_by": "pat-publisher", "created_at": "2026-12-16T09:00:00Z", "promoted_at": "2026-12-16T09:30:00Z", "ended_at": None}],
            SEARCH: [],
        },
        "rollout_detail": {
            ROLLOUT: {
                "id": ROLLOUT, "set_id": PAYMENTS, "state": "promoted", "mode": "canary", "version": 4,
                "target": {"generation": 5, "content_sha256": SHA, "kind": "publish", "rollback_of": None},
                "baseline": {"generation": 4, "content_sha256": "cd" * 32}, "soak_seconds": 600, "gate_since": "2026-12-16T09:10:00Z",
                "promote_after": "2026-12-16T09:20:00Z", "created_by": "pat-publisher", "created_at": "2026-12-16T09:00:00Z",
                "promoted_by": "system:distributor", "promoted_at": "2026-12-16T09:30:00Z", "halted_by": None, "ended_at": None,
                "halt_reason": [], "cohort": [], "counts": {"on_target": 2, "on_baseline": 0, "other": 0, "none": 0},
            }
        },
        "policy": {
            PAYMENTS: {"set_id": PAYMENTS, "canary_soak_seconds": 600, "max_stale_seconds": None, "version": 2, "updated_by": "ada-admin", "updated_at": "2026-12-10T08:00:00Z"},
            SEARCH: {"set_id": SEARCH, "canary_soak_seconds": 600, "max_stale_seconds": None, "version": 1, "updated_by": None, "updated_at": None},
        },
        "nodes": {
            PAYMENTS: {
                "desired": {"set_id": PAYMENTS, "epoch": 1, "generation": 5, "content_sha256": SHA}, "rollout": None,
                "summary": {"registered": 2, "connected": 2, "converged": 2, "refused": 0}, "items": [node("node-a"), node("node-b")], "next_after": None,
            },
            SEARCH: {"desired": {"set_id": SEARCH, "epoch": 1, "generation": 0, "content_sha256": None}, "rollout": None,
                     "summary": {"registered": 0, "connected": 0, "converged": 0, "refused": 0}, "items": [], "next_after": None},
        },
        "audit": [
            {"id": 3, "ts": "2026-12-16T09:30:00Z", "actor": "system:distributor", "role": None, "action": "rollout.promote", "set_id": PAYMENTS, "result": "ok",
             "request_id": "44444444-4444-4444-8444-444444444443", "details": {"rollout_id": ROLLOUT, "automatic": True, "generation": 5}},
            {"id": 2, "ts": "2026-12-16T09:00:00Z", "actor": "pat-publisher", "role": "publisher", "action": "revision.publish", "set_id": PAYMENTS, "result": "ok",
             "request_id": "44444444-4444-4444-8444-444444444442", "details": {"generation": 5}},
            {"id": 1, "ts": "2026-12-15T09:00:00Z", "actor": "ed-editor", "role": "editor", "action": "draft.update", "set_id": PAYMENTS, "result": "conflict",
             "request_id": "44444444-4444-4444-8444-444444444441", "details": {}},
        ],
        "fault": None,
    }


LOCK = threading.Lock()
STATE = default_state()
IDP: FakeIdp | None = None


def subject_of(token: str) -> str:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]


class ControlPlane(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def send_json(self, status: int, body: object, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/problem+json" if status >= 400 else "application/json")
        self.send_header("content-length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def problem(self, status: int, code: str, **extra: object) -> None:
        self.send_json(status, {"type": "about:blank", "title": code, "status": status, "code": code, "request_id": "00000000-0000-4000-8000-000000000000", **extra})

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health/live":
            return self.send_json(200, {"status": "live"})
        with LOCK:
            state = copy.deepcopy(STATE)
        if state["fault"]:
            return self.send_json(state["fault"]["status"], state["fault"].get("body", {"code": "internal"}))
        auth = self.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return self.problem(401, "authentication_required")
        user = state["users"].get(subject_of(auth[7:]), {"global": None, "sets": {}})
        parts = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        path = parts.path.removeprefix("/api/v1")

        def role_on(s: dict) -> str | None:
            names = [r for r in (user["global"], user["sets"].get(s["name"])) if r]
            return max(names, key=ROLES.index) if names else None

        visible = [s for s in state["sets"] if role_on(s)]
        if path == "/me":
            return self.send_json(200, {"issuer": IDP.issuer if IDP else "", "subject": subject_of(auth[7:]), "global_role": user["global"],
                                        "set_roles": [{"set_id": s["id"], "name": s["name"], "role": role_on(s)} for s in state["sets"]]})
        if path == "/deployment-sets":
            return self.send_json(200, {"items": visible})
        if path == "/audit":
            if not visible:
                return self.problem(403, "forbidden", required_role="viewer")
            ids = {s["id"] for s in visible}
            rows = [r for r in state["audit"] if r["set_id"] in ids or r["set_id"] is None]
            if query.get("set_id"):
                rows = [r for r in rows if r["set_id"] == query["set_id"]]
            for key in ("action", "actor", "result"):
                if query.get(key):
                    rows = [r for r in rows if r[key] == query[key]]
            return self.page(rows, "id", query)
        parts_ = path.strip("/").split("/")
        if len(parts_) >= 2 and parts_[0] == "deployment-sets":
            target = next((s for s in state["sets"] if s["id"] == parts_[1]), None)
            if target is None:
                return self.problem(404, "deployment_set_not_found")
            if not role_on(target):
                return self.problem(403, "forbidden", required_role="viewer")
            rest = parts_[2:]
            if not rest:
                return self.send_json(200, target)
            if rest == ["revisions"]:
                return self.page(state["revisions"].get(target["id"], []), "generation", query, headers={"ETag": f'"{target["generation"]}"'})
            if len(rest) == 2 and rest[0] == "revisions":
                found = next((r for r in state["revisions"].get(target["id"], []) if str(r["generation"]) == rest[1]), None)
                return self.send_json(200, found) if found else self.problem(404, "revision_not_found")
            if rest == ["rollouts"]:
                return self.page(state["rollouts"].get(target["id"], []), None, query)
            if len(rest) == 2 and rest[0] == "rollouts":
                found = state["rollout_detail"].get(rest[1])
                if not found or found["set_id"] != target["id"]:
                    return self.problem(404, "rollout_not_found")
                return self.send_json(200, found, {"ETag": f'"{found["version"]}"'})
            if rest == ["policy"]:
                return self.send_json(200, state["policy"].get(target["id"], default_state()["policy"][SEARCH] | {"set_id": target["id"]}))
            if rest == ["nodes"]:
                return self.send_json(200, state["nodes"].get(target["id"], default_state()["nodes"][SEARCH]))
        self.problem(404, "not_found")

    def page(self, rows: list, key: str | None, query: dict, headers: dict[str, str] | None = None) -> None:
        limit = int(query.get("limit", "50"))
        if query.get("before") and key:
            rows = [r for r in rows if r[key] < int(query["before"])]
        out = rows[:limit]
        more = len(rows) > limit
        self.send_json(200, {"items": out, "next_before": out[-1][key] if (more and key) else None}, headers)


class Control(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_POST(self) -> None:  # noqa: N802
        global STATE
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0")) or 0) or b"{}")
        if self.path == "/state":
            with LOCK:
                STATE.update(body)
        elif self.path == "/reset":
            with LOCK:
                STATE = default_state()
            reset_idp()
            set_cp(True)
        elif self.path == "/idp":
            assert IDP is not None
            for key, value in body.items():
                setattr(IDP, key, value)
        elif self.path == "/cp":
            set_cp(bool(body["up"]))
        else:
            self.send_response(404)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.send_response(204)
        self.end_headers()


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


CP: Server | None = None


def set_cp(up: bool) -> None:
    global CP
    if up and CP is None:
        CP = Server(("127.0.0.1", CP_PORT), ControlPlane)
        threading.Thread(target=CP.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    elif not up and CP is not None:
        CP.shutdown()
        CP.server_close()
        CP = None


def reset_idp() -> None:
    assert IDP is not None
    IDP.login_as, IDP.deny, IDP.available, IDP.fail_refresh, IDP.delay = None, None, True, False, 0.0


def main() -> int:
    global IDP
    work = Path(tempfile.mkdtemp(prefix="zaaf-managed-fake-"))
    os.chmod(work, 0o700)
    ca = TestCa(work)
    IDP = FakeIdp(ca, SigningKey("e2e-key"))
    set_cp(True)
    control = Server(("127.0.0.1", CONTROL_PORT), Control)
    threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    config = work / "console.json"
    config.write_text(json.dumps({
        "listen": {"address": f"127.0.0.1:{CONSOLE_PORT}"},
        "public_origin": f"http://127.0.0.1:{CONSOLE_PORT}",
        "control_plane": {"url": f"http://127.0.0.1:{CP_PORT}"},
        "oidc": {"issuer": IDP.issuer, "client_id": "zaaf-console", "ca_file": str(IDP.ca_file)},
        "static_dir": str(WEB / "dist"),
    }))
    console = subprocess.Popen([sys.executable, "-m", "zaaf_console_managed", "serve", "--config", str(config)])
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        while not stop.is_set() and console.poll() is None:
            time.sleep(0.2)
    finally:
        console.terminate()
        try:
            console.wait(timeout=8)
        except subprocess.TimeoutExpired:
            console.kill()
        control.shutdown()
        set_cp(False)
        IDP.stop()
        import shutil

        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

Create `apps/web-console/playwright.managed-fake.config.ts`:

```ts
import { defineConfig, devices } from '@playwright/test';

/**
 * Managed console (U3m) end to end against a scripted fake: the built console served by the real
 * zaaf-console-managed server, a fake OIDC identity provider and a fake control plane whose answers a test
 * sets through the stack-control server (scripts/managed-fake-stack.py). Every hard-to-produce state is
 * deterministic: canary soak, halted with NACK codes, stale nodes, control plane down, session expiry.
 *
 * Skipped unless ZAAF_E2E_MANAGED_FAKE=1. Port 8094 (the console server), 8194 (fake control plane) and 8196
 * (stack control). One worker; every test starts from `POST /reset`. The four projects are the four widths of
 * the responsive rules (1440, 1024, 768, 390); each one saves its screenshots to docs/evidence/console-u3-managed.
 */
const widths = [
  { name: 'w1440', width: 1440, height: 900 },
  { name: 'w1024', width: 1024, height: 800 },
  { name: 'w768', width: 768, height: 1024 },
  { name: 'w390', width: 390, height: 844 },
];

export default defineConfig({
  testDir: './tests/e2e-managed-fake',
  outputDir: './test-results/managed-fake',
  fullyParallel: false,
  workers: 1,
  timeout: 60_000,
  expect: { timeout: 15_000 },
  retries: process.env.CI ? 1 : 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/managed-fake' }]] : 'list',
  use: { baseURL: 'http://127.0.0.1:8094', actionTimeout: 15_000, trace: 'retain-on-failure', ignoreHTTPSErrors: true },
  projects: widths.map(({ name, width, height }) => ({ name, use: { ...devices['Desktop Chrome'], viewport: { width, height } } })),
  webServer:
    process.env.ZAAF_E2E_MANAGED_FAKE === '1'
      ? {
          command: 'pnpm build && "${ZAAF_CONSOLE_MANAGED_PYTHON:-../../python/managed-console/.venv/bin/python}" scripts/managed-fake-stack.py',
          url: 'http://127.0.0.1:8094/health/ready',
          reuseExistingServer: false,
          timeout: 180_000,
          stdout: 'ignore',
          gracefulShutdown: { signal: 'SIGTERM', timeout: 15_000 },
        }
      : undefined,
});
```

Create `apps/web-console/tests/e2e-managed-fake/helpers.ts`:

```ts
import AxeBuilder from '@axe-core/playwright';
import { expect, test as base, type Page, type TestInfo } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

export const CONTROL = 'http://127.0.0.1:8196';
export const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];
export const CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";
export const PAYMENTS = '11111111-1111-4111-8111-111111111111';
export const ROLLOUT = '33333333-3333-4333-8333-333333333333';
export const SHA = 'ab'.repeat(32);

/** Where screenshots go: docs/evidence/console-u3-managed/screenshots/<width>/<name>.png (D22). */
const EVIDENCE = join(process.cwd(), '..', '..', 'docs', 'evidence', 'console-u3-managed', 'screenshots');

async function post(path: string, body: unknown = {}) {
  const response = await fetch(`${CONTROL}${path}`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`stack control ${path} answered ${response.status}`);
}

export const stack = {
  reset: () => post('/reset'),
  /** Replaces these keys of the fake control plane's data. */
  state: (keys: Record<string, unknown>) => post('/state', keys),
  idp: (settings: { login_as?: string | null; deny?: string | null; available?: boolean; fail_refresh?: boolean }) => post('/idp', settings),
  controlPlane: (up: boolean) => post('/cp', { up }),
};

/** Signs in as `user` through the fake identity provider and lands on `path`. */
export async function signIn(page: Page, user: string, path = '/') {
  await stack.idp({ login_as: user });
  await page.goto(path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

/** Below 1200 px the navigation is a drawer: opens it. At the wider widths it is always there. */
export async function openNavigation(page: Page) {
  const toggle = page.getByRole('button', { name: 'Open navigation' });
  if (await toggle.isVisible()) await toggle.click();
}

/** Collects Content-Security-Policy violations of the page for the whole test. */
export async function watchCsp(page: Page) {
  const violations: string[] = [];
  page.on('console', (message) => {
    if (/content security policy/i.test(message.text())) violations.push(message.text());
  });
  await page.addInitScript(() => {
    document.addEventListener('securitypolicyviolation', (event) => console.error(`Content Security Policy violation: ${event.violatedDirective} ${event.blockedURI}`));
  });
  return violations;
}

/**
 * The page-level checks every state gets: axe (WCAG 2.2 AA), no horizontal page scroll, and a screenshot saved
 * as evidence under the width of the project that is running.
 */
export async function checkPage(page: Page, name: string, testInfo: TestInfo) {
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(results.violations, JSON.stringify(results.violations.map((v) => ({ id: v.id, nodes: v.nodes.map((n) => n.target) })))).toEqual([]);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  const wide = overflow <= 1 ? [] : await page.evaluate(() => {
    const out: string[] = [];
    for (const element of document.body.querySelectorAll('*')) {
      const box = element.getBoundingClientRect();
      let clipped = false;
      for (let parent = element.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
        if (getComputedStyle(parent).overflowX !== 'visible' && getComputedStyle(element).position !== 'absolute') clipped = true;
      }
      if (!clipped && box.right > window.innerWidth + 1) out.push(`${element.tagName.toLowerCase()}.${String(element.className).slice(0, 40)} right=${Math.round(box.right)}`);
    }
    return out.slice(0, 8);
  });
  expect(overflow, `the page scrolls horizontally: ${wide.join(' | ')}`).toBeLessThanOrEqual(1);
  const directory = join(EVIDENCE, testInfo.project.name);
  mkdirSync(directory, { recursive: true });
  await page.screenshot({ path: join(directory, `${name}.png`), fullPage: true });
}

export const node = (id: string, over: Record<string, unknown> = {}) => ({
  node_id: id,
  description: null,
  canary: false,
  cohort: false,
  connected: true,
  connected_at: '2026-12-16T10:00:00Z',
  last_seen_at: '2026-12-16T11:59:30Z',
  runtime_version: '1.0.0',
  capabilities: ['managed_staleness'],
  compatibility: 'compatible',
  missing_capabilities: [],
  certificate: { serial: '01', not_after: '2030-12-16T00:00:00Z' },
  active: { epoch: 1, generation: 5, content_sha256: SHA },
  desired: { epoch: 1, generation: 5, content_sha256: SHA },
  converged: true,
  stale_after: null,
  last_result: { status: 'ack', epoch: 1, generation: 5, at: '2026-12-16T11:00:00Z', errors: [] },
  ...over,
});

export const nodes = (items: Record<string, unknown>[], summary: Record<string, unknown> = {}, rollout: unknown = null) => ({
  desired: { set_id: PAYMENTS, epoch: 1, generation: 5, content_sha256: SHA },
  rollout,
  summary: { registered: items.length, connected: items.filter((n) => n.connected).length, converged: items.filter((n) => n.converged).length, refused: 0, ...summary },
  items,
  next_after: null,
});

export const rolloutRow = (over: Record<string, unknown> = {}) => ({
  id: ROLLOUT,
  state: 'promoted',
  mode: 'canary',
  target_generation: 5,
  baseline_generation: 4,
  cohort_size: 1,
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_at: '2026-12-16T09:30:00Z',
  ended_at: null,
  ...over,
});

export const rolloutDetail = (over: Record<string, unknown> = {}) => ({
  id: ROLLOUT,
  set_id: PAYMENTS,
  state: 'promoted',
  mode: 'canary',
  version: 4,
  target: { generation: 5, content_sha256: SHA, kind: 'publish', rollback_of: null },
  baseline: { generation: 4, content_sha256: 'cd'.repeat(32) },
  soak_seconds: 600,
  gate_since: '2026-12-16T09:10:00Z',
  promote_after: '2026-12-16T09:20:00Z',
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_by: 'system:distributor',
  promoted_at: '2026-12-16T09:30:00Z',
  halted_by: null,
  ended_at: null,
  halt_reason: [],
  cohort: [],
  counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 },
  ...over,
});

/** The fake control plane's answers for one fleet scenario of the derived fleet state (spec section 10). */
export function fleetScenario(rollout: Record<string, unknown> | null, detail: Record<string, unknown> | null, nodeResponse: unknown) {
  return {
    rollouts: { [PAYMENTS]: rollout ? [rollout] : [] },
    rollout_detail: detail ? { [ROLLOUT]: detail } : {},
    nodes: { [PAYMENTS]: nodeResponse },
  };
}

/** `test` with two automatic steps: every test starts from the default data, and ends with no CSP violation. */
export const test = base.extend<{ cleanStart: void }>({
  cleanStart: [
    async ({ page }, use) => {
      await stack.reset();
      // No colour transitions: axe and the screenshots must not catch a tab half-way between two colours.
      await page.emulateMedia({ reducedMotion: 'reduce' });
      const violations = await watchCsp(page);
      await use();
      expect(violations, 'Content Security Policy violations').toEqual([]);
    },
    { auto: true },
  ],
});
```

Create `apps/web-console/tests/e2e-managed-fake/managed.spec.ts`:

```ts
import { expect } from '@playwright/test';
import {
  CSP,
  PAYMENTS,
  ROLLOUT,
  SHA,
  checkPage,
  fleetScenario,
  node,
  nodes,
  openNavigation,
  rolloutDetail,
  rolloutRow,
  signIn,
  stack,
  test,
} from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED_FAKE !== '1', 'needs the fake stack (set ZAAF_E2E_MANAGED_FAKE=1)');

const behind = { epoch: 1, generation: 4, content_sha256: 'cd'.repeat(32) };
const nack = (code: string, over: Record<string, unknown> = {}) =>
  node('node-b', { active: behind, converged: false, last_result: { status: 'nack', epoch: 1, generation: 5, at: '2026-12-16T11:30:00Z', errors: [{ code, pointer: '/spec/routes/0', message: 'route 0 refused' }] }, ...over });
const canary = (state = 'canary') => rolloutRow({ state, promoted_at: null });

/** Spec section 10: one scenario per row of the derived fleet state, the words the page must show. */
const FLEET: { name: string; text: string | RegExp; build: () => Record<string, unknown> }[] = [
  { name: 'active', text: 'Active on 2 of 2 nodes (reported by the nodes).', build: () => ({}) },
  {
    name: 'canary-soak',
    text: /^Canary gate open since/,
    build: () =>
      fleetScenario(canary(), rolloutDetail({ state: 'canary', promoted_at: null, promote_after: '2099-01-01T00:00:00Z' }), nodes([node('node-a', { canary: true, cohort: true }), node('node-b', { active: behind, converged: false })], { cohort: 1 })),
  },
  {
    name: 'canary-gate-closed',
    text: 'Waiting for 1 canary node to be connected and on generation 5.',
    build: () =>
      fleetScenario(canary(), rolloutDetail({ state: 'canary', promoted_at: null, gate_since: null, promote_after: null }), nodes([node('node-a', { canary: true, cohort: true, connected: false, active: behind, converged: false }), node('node-b', { active: behind, converged: false })], { cohort: 1 })),
  },
  {
    name: 'halted',
    text: /Held: a canary node refused it|A canary node refused it or a publisher halted it/,
    build: () =>
      fleetScenario(canary('halted'), rolloutDetail({ state: 'halted', halted_by: 'system:distributor', halt_reason: [{ node_id: 'node-b', code: 'SCHEMA_INVALID', pointer: '/spec/routes/0' }] }), nodes([node('node-a'), nack('SCHEMA_INVALID')])),
  },
  { name: 'blocked', text: 'Waiting for a node restart (restart-required change).', build: () => fleetScenario(canary('blocked'), rolloutDetail({ state: 'blocked' }), nodes([node('node-a'), node('node-b')])) },
  { name: 'refused', text: 'Refused by 1 node: SCHEMA_INVALID.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), nack('SCHEMA_INVALID')])) },
  { name: 'retrying', text: 'Waiting for nodes; a node refused temporarily and the control plane is retrying.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([nack('RELOAD_BUSY', { node_id: 'node-a' }), nack('NOT_READY')])) },
  { name: 'incompatible', text: '1 node cannot run this revision; missing managed_staleness.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), node('node-b', { compatibility: 'incompatible', missing_capabilities: ['managed_staleness'], active: null, converged: false })])) },
  { name: 'no-nodes', text: 'Published, but no node is registered to run it.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([])) },
  { name: 'partial', text: '1 of 2 nodes run generation 5.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), node('node-b', { active: behind, converged: false })])) },
  { name: 'pending', text: 'Waiting for nodes.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a', { active: null, converged: false }), node('node-b', { active: null, converged: false })])) },
  { name: 'stale', text: /^Last known state; 1 node not connected since/, build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), node('node-b', { connected: false })])) },
];

test.describe('sign-in', () => {
  test('a signed-out user sees the sign-in page, signs in and returns to the page they asked for', async ({ page }, testInfo) => {
    await stack.idp({ login_as: 'vera' });
    await page.goto('/sets/payments/configuration/revisions');
    await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
    await checkPage(page, 'sign-in', testInfo);
    await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
    await expect(page).toHaveURL(/\/sets\/payments\/configuration\/revisions$/);
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
    await expect(page.getByRole('banner').getByText('Vera Viewer')).toHaveCount(0);
    await expect(page.getByText('Your role: Viewer')).toBeVisible();
  });

  test('every sign-in failure shows fixed text and never echoes the callback parameter', async ({ page }, testInfo) => {
    await stack.idp({ deny: 'access_denied' });
    await page.goto('/');
    await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
    await expect(page.getByRole('alert')).toHaveText('Your identity provider did not grant access.');
    await checkPage(page, 'sign-in-denied', testInfo);
    await page.goto('/signin?error=%3Cimg%20src%3Dx%20onerror%3D%22window.pwned%3D1%22%3E');
    await expect(page.getByRole('alert')).toHaveText('Sign-in failed. Try again.');
    expect(await page.evaluate(() => (window as unknown as { pwned?: number }).pwned)).toBeUndefined();
  });

  test('an identity provider that goes down between sign-in and token exchange shows idp_unavailable text', async ({ page }) => {
    await stack.idp({ login_as: 'vera' });
    await page.goto('/');
    await stack.idp({ available: false });
    await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
    await expect(page.getByRole('alert')).toHaveText('Your identity provider is not reachable. Try again in a moment.');
  });

  test('signing out ends the session and returns to the sign-in page', async ({ page }) => {
    await signIn(page, 'vera');
    await page.getByRole('button', { name: /Vera|vera/ }).first().click();
    await page.getByRole('menuitem', { name: 'Sign out' }).click();
    await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
    await page.goto('/');
    await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
  });

  test('the console server sets the CSP and the cookie rules', async ({ page }) => {
    const response = await page.request.get('/');
    expect(response.headers()['content-security-policy']).toBe(CSP);
    expect(response.headers()['x-frame-options']).toBe('DENY');
    await signIn(page, 'vera');
    const cookies = await page.context().cookies();
    const session = cookies.find((c) => c.name === 'zaaf_session' || c.name === '__Host-zaaf_session');
    expect(session?.httpOnly).toBe(true);
    expect(session?.sameSite).toBe('Strict');
    expect(await page.evaluate(() => document.cookie)).not.toContain('session');
    expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toMatch(/token|eyJ/i);
  });
});

test.describe('deployment sets and roles', () => {
  test('the set list shows both sets with their fleet state, and a row opens the set', async ({ page }, testInfo) => {
    await signIn(page, 'vera');
    await expect(page.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
    const row = page.getByRole('row', { name: /payments/ });
    await expect(row.getByText('Active', { exact: true })).toBeVisible();
    await expect(page.getByRole('row', { name: /search/ }).getByText('Nothing published').first()).toBeVisible();
    await checkPage(page, 'deployment-sets', testInfo);
    await page.getByRole('link', { name: 'payments' }).click();
    await expect(page).toHaveURL(/\/sets\/payments\/$/);
    await expect(page.getByRole('heading', { name: 'payments' })).toBeVisible();
  });

  test('a user with no role anywhere is told so, and sees no set', async ({ page }, testInfo) => {
    await signIn(page, 'nobody');
    await expect(page.getByText(/Your account has no access to any deployment set/)).toBeVisible();
    await checkPage(page, 'no-access', testInfo);
    await page.goto('/sets/payments/');
    await expect(page.getByRole('heading', { name: 'Deployment set not found' })).toBeVisible();
  });

  for (const [user, role, reason] of [
    ['vera', 'viewer', 'Requires editor role. Your role on this set: viewer.'],
    ['ed', 'editor', 'Editing in the console is not available for managed deployment sets yet.'],
    ['pub', 'publisher', 'Editing in the console is not available for managed deployment sets yet.'],
  ] as const) {
    test(`a ${role} sees editor entries disabled with the right reason, and Publish disabled`, async ({ page }, testInfo) => {
      await signIn(page, user, '/sets/payments/');
      await openNavigation(page);
      const routes = page.getByRole('link', { name: /API Routes/ });
      await expect(routes).toHaveAttribute('aria-disabled', 'true');
      await expect(routes).toHaveAccessibleDescription(reason);
      const publish = page.getByRole('button', { name: 'Publish' }).first();
      await expect(publish).toHaveAttribute('aria-disabled', 'true');
      if (role !== 'publisher') await expect(publish).toHaveAccessibleDescription(`Requires publisher role. Your role on this set: ${role}.`);
      await checkPage(page, `role-${role}`, testInfo);
    });
  }
});

test.describe('fleet state (spec section 10)', () => {
  for (const scenario of FLEET) {
    test(`${scenario.name}`, async ({ page }, testInfo) => {
      await stack.state(scenario.build());
      await signIn(page, 'vera', '/sets/payments/');
      await expect(page.getByText(scenario.text).first()).toBeVisible();
      if (scenario.name !== 'active') await expect(page.getByText('(reported by the nodes)')).toHaveCount(0);
      await checkPage(page, `fleet-${scenario.name}`, testInfo);
    });
  }

  test('a set with nothing published says so', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/search/');
    await expect(page.getByText('No revision has been published for this deployment set.')).toBeVisible();
    await checkPage(page, 'fleet-unpublished', testInfo);
  });
});

test.describe('configuration', () => {
  test('revisions: list, viewer with changes and a masked document', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/configuration/revisions');
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
    await checkPage(page, 'revisions', testInfo);
    await page.getByRole('link', { name: 'Open revision 4' }).click();
    await expect(page.getByRole('heading', { name: 'Revision 4' })).toBeVisible();
    await expect(page.getByText('Compared with generation 5, the current revision.')).toBeVisible();
    await page.getByText('Document', { exact: true }).click();
    const json = page.getByLabel('Document');
    await expect(json).toContainText('••• masked');
    await expect(json).not.toContainText('do-not-show');
    await checkPage(page, 'revision-viewer', testInfo);
  });

  test('rollouts: list and detail for a canary, with cohort and counts', async ({ page }, testInfo) => {
    await stack.state(
      fleetScenario(
        canary(),
        rolloutDetail({
          state: 'canary',
          promoted_at: null,
          promote_after: '2099-01-01T00:00:00Z',
          cohort: [{ node_id: 'node-a', registered: true, connected: true, active: { epoch: 1, generation: 5, content_sha256: SHA }, on_target: true, last_result: { status: 'ack', generation: 5, at: null, errors: [] } }],
          counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 },
        }),
        nodes([node('node-a', { canary: true, cohort: true }), node('node-b', { active: behind, converged: false })], { cohort: 1 }),
      ),
    );
    await signIn(page, 'vera', '/sets/payments/configuration/rollouts');
    await expect(page.getByRole('table', { name: 'Rollouts, newest first' })).toBeVisible();
    await checkPage(page, 'rollouts', testInfo);
    await page.getByRole('link', { name: 'Open the rollout of generation 5' }).click();
    await expect(page).toHaveURL(new RegExp(`/rollouts/${ROLLOUT}$`));
    await expect(page.getByText('Canary nodes run generation 5. Other nodes still run 4.')).toBeVisible();
    await expect(page.getByRole('table', { name: 'Canary cohort nodes' })).toBeVisible();
    await checkPage(page, 'rollout-canary', testInfo);
  });

  test('a halted rollout shows the NACK codes and never success; a missing rollout has a way back', async ({ page }, testInfo) => {
    await stack.state(
      fleetScenario(
        canary('halted'),
        rolloutDetail({
          state: 'halted',
          halted_by: 'system:distributor',
          halt_reason: [{ node_id: 'node-b', code: 'SCHEMA_INVALID', pointer: '/spec/routes/0' }],
          cohort: [{ node_id: 'node-b', registered: true, connected: true, active: behind, on_target: false, last_result: { status: 'nack', generation: 5, at: null, errors: [{ code: 'SCHEMA_INVALID', pointer: '/spec/routes/0', message: 'route 0 refused' }] } }],
          counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 },
        }),
        nodes([node('node-a'), nack('SCHEMA_INVALID')]),
      ),
    );
    await signIn(page, 'vera', `/sets/payments/configuration/rollouts/${ROLLOUT}`);
    await expect(page.getByText(/Held\. Nothing was reverted/)).toBeVisible();
    await expect(page.getByText('SCHEMA_INVALID').first()).toBeVisible();
    await expect(page.getByText('Active', { exact: true })).toHaveCount(0);
    await checkPage(page, 'rollout-halted', testInfo);
    await page.goto('/sets/payments/configuration/rollouts/99999999-9999-4999-8999-999999999999');
    await expect(page.getByRole('heading', { name: 'Rollout not found' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Back to rollouts' })).toBeVisible();
  });

  test('policy: values and rules, read-only, with Edit disabled for a non-admin', async ({ page }, testInfo) => {
    await stack.state({ policy: { [PAYMENTS]: { set_id: PAYMENTS, canary_soak_seconds: 90, max_stale_seconds: 7200, version: 3, updated_by: 'ada-admin', updated_at: '2026-12-10T08:00:00Z' } } });
    await signIn(page, 'pub', '/sets/payments/configuration/policy');
    await expect(page.getByText('90 s (1 min 30 s)')).toBeVisible();
    await expect(page.getByText('7200 s (2 h)')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Edit policy' })).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
    await checkPage(page, 'policy', testInfo);
  });
});

test.describe('nodes, activity and access', () => {
  test('API Gateway page: draft, desired and active, and every node field', async ({ page }, testInfo) => {
    await stack.state({
      nodes: {
        [PAYMENTS]: nodes([
          node('node-a', { canary: true, cohort: true, description: 'edge one' }),
          node('node-b', { connected: false, last_seen_at: '2026-12-16T08:00:00Z', stale_after: '2099-01-01T00:00:00Z' }),
          node('node-c', { connected_at: null, last_seen_at: null, connected: false, active: null, converged: false, last_result: null }),
          node('node-d', { compatibility: 'incompatible', missing_capabilities: ['managed_staleness'], certificate: { serial: '09', not_after: '2020-01-01T00:00:00Z' } }),
        ]),
      },
    });
    await signIn(page, 'vera', '/sets/payments/gateways/api-gateway');
    await expect(page.getByLabel('Draft, desired and active')).toBeVisible();
    const table = page.getByRole('table', { name: 'Nodes of this deployment set' });
    await expect(table.getByText('Never connected')).toBeVisible();
    await expect(table.getByText('Expired')).toBeVisible();
    await expect(table.getByText(/Disconnected since/)).toBeVisible();
    await checkPage(page, 'api-gateway-nodes', testInfo);
  });

  test('node-supplied text is only ever text', async ({ page }, testInfo) => {
    const hostile = '<img src=x onerror="window.pwned=1"> javascript:alert(1)';
    await stack.state({ nodes: { [PAYMENTS]: nodes([node('node-a', { description: hostile, runtime_version: hostile, last_result: { status: 'nack', epoch: 1, generation: 5, at: null, errors: [{ code: 'BAD', message: hostile }, { code: 'LONG', message: 'y'.repeat(900) }] } })]) } });
    await signIn(page, 'vera', '/sets/payments/gateways/api-gateway');
    await expect(page.getByText(hostile).first()).toBeVisible();
    expect(await page.locator('main img').count()).toBe(0);
    expect(await page.locator('main a[href^="javascript"]').count()).toBe(0);
    expect(await page.evaluate(() => (window as unknown as { pwned?: number }).pwned)).toBeUndefined();
    await expect(page.getByRole('button', { name: 'Show all' }).first()).toBeVisible();
    await checkPage(page, 'untrusted-text', testInfo);
  });

  test('activity: friendly labels, filters, the drawer with masked details and links', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/activity');
    const table = page.getByRole('table', { name: 'Audit trail, newest first' });
    await expect(table.getByText('Revision published')).toBeVisible();
    await checkPage(page, 'activity', testInfo);
    await page.getByLabel('Result').selectOption('conflict');
    await page.getByRole('button', { name: 'Apply filters' }).click();
    await expect(table.getByRole('row')).toHaveCount(2);
    await page.getByRole('button', { name: 'Clear filters' }).click();
    await page.getByRole('button', { name: 'Details of Revision published' }).click();
    const dialog = page.getByRole('dialog', { name: 'Audit entry' });
    await expect(dialog.getByRole('link', { name: '5' })).toHaveAttribute('href', '/sets/payments/configuration/revisions/5');
    await checkPage(page, 'activity-drawer', testInfo);
    await dialog.getByRole('button', { name: 'Close' }).click();
    await expect(dialog).toHaveCount(0);
  });

  test('my access lists the roles, and refreshing picks up a changed role', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/settings');
    await expect(page.getByRole('heading', { name: 'My access' })).toBeVisible();
    await checkPage(page, 'my-access', testInfo);
    await stack.state({ users: { vera: { global: null, sets: { payments: 'publisher', search: 'viewer' } } } });
    await page.getByRole('button', { name: 'Refresh my access' }).click();
    await expect(page.getByText('Your access was refreshed.')).toBeVisible();
    await expect(page.getByRole('row', { name: /payments/ })).toContainText('Publisher');
    await expect(page.getByText('Your role: Publisher')).toBeVisible();
  });
});

test.describe('outages and expiry', () => {
  test('control plane down and back: a problem card with Try again, then the data', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/');
    await stack.controlPlane(false);
    await openNavigation(page);
    await page.getByRole('link', { name: 'Configuration' }).click();
    await page.getByRole('tab', { name: 'Revisions' }).click();
    await expect(page).toHaveURL(/\/configuration\/revisions$/);
    const alert = page.getByRole('tabpanel', { name: 'Revisions' }).getByRole('alert');
    await expect(alert).toContainText('The control plane is not reachable.');
    await expect(alert).toContainText('control_plane_unreachable');
    await checkPage(page, 'control-plane-down', testInfo);
    await stack.controlPlane(true);
    await alert.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
  });

  test('a session that ends keeps the page behind a sign-in panel, and signing in again returns', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/configuration/revisions');
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
    await stack.idp({ fail_refresh: true });
    await stack.state({ fault: { status: 401, body: { code: 'invalid_token' } } });
    await page.getByRole('tab', { name: 'Rollouts' }).click();
    await expect(page.getByRole('heading', { name: 'Your session ended' })).toBeVisible();
    await expect(page.getByRole('alert')).toHaveText('Your session ended. Sign in again.');
    await checkPage(page, 'session-ended', testInfo);
    await stack.reset();
    await stack.idp({ login_as: 'vera' });
    await page.getByRole('link', { name: 'Sign in again' }).click();
    await expect(page.getByRole('banner')).toBeVisible();
  });
});
```

Patch `apps/web-console/package.json` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/package.json b/apps/web-console/package.json
--- a/apps/web-console/package.json
+++ b/apps/web-console/package.json
@@ -19,7 +19,8 @@
     "test:e2e": "playwright test",
     "test:e2e:local": "playwright test --config playwright.local.config.ts",
     "test:e2e:apply": "playwright test --config playwright.apply.config.ts",
-    "test:e2e:traffic": "playwright test --config playwright.traffic.config.ts"
+    "test:e2e:traffic": "playwright test --config playwright.traffic.config.ts",
+    "test:e2e:managed-fake": "playwright test --config playwright.managed-fake.config.ts"
   },
   "dependencies": {
     "ajv": "8.20.0",
```

- [ ] **Step 2: Run the suite and watch it fail**

Playwright builds the console (`pnpm build`) and starts the stack itself. The first run fails on the very first page: the policy of spec §17.2 (`script-src 'self'`, no `unsafe-eval`) forbids the `new Function` that Ajv, which `src/schema/schemaCheck.ts` compiles when the module loads, uses to build its validator, so the whole app breaks. Fixing that exposes three more findings in turn, which Step 4 fixes together: react-aria's press handling adds a `<style>` element (`style-src 'self'` blocks it), the tab panel keeps the DOM id of the first tab (`aria-controls` points at an id that no longer exists), and at 390 px the page scrolls sideways (the visually hidden text inside a table escapes its scroll region, and a grid column grows with a wide child).

```bash
(cd apps/web-console && ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake --project=w1440 --max-failures=3)
```

Expected:

```text
  ✘   1 [w1440] › tests/e2e-managed-fake/managed.spec.ts:58:3 › sign-in › a signed-out user sees the sign-in page, signs in and returns to the page they asked for (<time>)
  ✘   2 [w1440] › tests/e2e-managed-fake/managed.spec.ts:70:3 › sign-in › every sign-in failure shows fixed text and never echoes the callback parameter (<time>)
  ✘   3 [w1440] › tests/e2e-managed-fake/managed.spec.ts:81:3 › sign-in › an identity provider that goes down between sign-in and token exchange shows idp_unavailable text (<time>)
    Error: Content Security Policy violations
    Error: Content Security Policy violations
    Error: Content Security Policy violations
  3 failed
```

- [ ] **Step 3: Write the unit tests for the findings jsdom can see**

The first and the third finding have a unit test (the CSS ones can only be seen in a real browser, which is what this suite is for):

Patch `apps/web-console/src/schema/schemaCheck.test.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/schema/schemaCheck.test.ts b/apps/web-console/src/schema/schemaCheck.test.ts
index b372bda..6eee3b6 100644
--- a/apps/web-console/src/schema/schemaCheck.test.ts
+++ b/apps/web-console/src/schema/schemaCheck.test.ts
@@ -1,4 +1,4 @@
-import { describe, expect, it } from 'vitest';
+import { describe, expect, it, vi } from 'vitest';
 import { loadExampleConfig } from '../draft/example';
 import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
 import { checkSchema, issuesUnder, POLICY_KINDS, unchangedIssues } from './schemaCheck';
@@ -197,3 +197,21 @@ describe('unchangedIssues', () => {
     expect(unchangedIssues([path], checked, checked)).toEqual([path]);
   });
 });
+
+describe('loading the module under a policy that forbids eval', () => {
+  it('does not build the validator until a document is checked', async () => {
+    vi.resetModules();
+    const original = globalThis.Function;
+    // Ajv builds its validator with the Function constructor: a policy without unsafe-eval makes that throw.
+    globalThis.Function = new Proxy(original, {
+      construct() {
+        throw new EvalError('Code generation from strings disallowed for this context');
+      },
+    });
+    try {
+      await expect(import('./schemaCheck')).resolves.toBeDefined();
+    } finally {
+      globalThis.Function = original;
+    }
+  });
+});
```

Patch `apps/web-console/src/pages/managed/configuration.test.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/pages/managed/configuration.test.tsx b/apps/web-console/src/pages/managed/configuration.test.tsx
index e474764..563ff93 100644
--- a/apps/web-console/src/pages/managed/configuration.test.tsx
+++ b/apps/web-console/src/pages/managed/configuration.test.tsx
@@ -21,6 +21,15 @@ describe('Configuration tabs', () => {
     expect(router.state.location.pathname).toBe('/sets/payments/configuration/revisions');
     expect(await screen.findByRole('table', { name: 'Revisions, newest first' })).toBeInTheDocument();
   });
+
+  it('keeps every tab pointing at a panel that exists after the tab changes', async () => {
+    const { user } = renderManaged('/sets/payments/configuration', fakeManagedApi({}, 'publisher'));
+    await screen.findByRole('tab', { name: 'Review & publish', selected: true });
+    await user.click(screen.getByRole('tab', { name: 'Revisions' }));
+    const tab = await screen.findByRole('tab', { name: 'Revisions', selected: true });
+    const panel = await screen.findByRole('tabpanel', { name: 'Revisions' });
+    expect(tab.getAttribute('aria-controls')).toBe(panel.id);
+  });
 });
 
 describe('Revisions tab', () => {
```

```bash
(cd apps/web-console && pnpm vitest run src/schema/schemaCheck.test.ts src/pages/managed/configuration.test.tsx)
```

Expected:

```text
 ❯ src/schema/schemaCheck.test.ts (16 tests | 1 failed) 11ms
   ❯ loading the module under a policy that forbids eval (1)
     × does not build the validator until a document is checked 4ms
 ❯ src/pages/managed/configuration.test.tsx (9 tests | 1 failed) 317ms
   ❯ Configuration tabs (2)
     × keeps every tab pointing at a panel that exists after the tab changes 35ms
...
 Test Files  2 failed (2)
      Tests  2 failed | 23 passed (25)
```

- [ ] **Step 4: Fix the findings**

`checkSchema` builds its validator on first use instead of at import (U3m-b, which validates drafts in the managed console, must replace this with a precompiled standalone validator: `ajv/dist/standalone`); `index.html` claims the id that react-aria checks before it adds its style element, and `global.css` carries the same rule; the tab panel is keyed by the selected tab so its id follows; `.region` is positioned (so absolutely positioned visually hidden text is clipped by it) and `.stack` is a `minmax(0, 1fr)` column.

Patch `apps/web-console/src/schema/schemaCheck.ts` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/schema/schemaCheck.ts b/apps/web-console/src/schema/schemaCheck.ts
index e11c275..ad6aee0 100644
--- a/apps/web-console/src/schema/schemaCheck.ts
+++ b/apps/web-console/src/schema/schemaCheck.ts
@@ -1,4 +1,4 @@
-import Ajv2020, { type ErrorObject } from 'ajv/dist/2020';
+import Ajv2020, { type ErrorObject, type ValidateFunction } from 'ajv/dist/2020';
 import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
 
 /** Same shape as the Rust compiler's errors so U2 can map both onto the same fields. */
@@ -12,8 +12,16 @@ export interface SchemaIssue {
 }
 
 // strictRequired is off: the schema's if/then blocks require properties declared on the parent.
-const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false });
-const validate = ajv.compile(schema);
+// Ajv builds its validator with `new Function`, which the managed console server's Content-Security-Policy
+// (`script-src 'self'`, no `unsafe-eval`) forbids. The validator is therefore built on first use, not when the
+// module loads, so a page that never validates a draft (every managed page in U3m-a) loads under that policy.
+// U3m-b, which validates drafts in the managed console, must replace this with a precompiled standalone
+// validator (ajv/dist/standalone) before it validates anything there.
+let compiled: ValidateFunction | undefined;
+function validator(): ValidateFunction {
+  compiled ??= new Ajv2020({ allErrors: true, strict: true, strictRequired: false }).compile(schema);
+  return compiled;
+}
 
 // `$defs/policy` refers to `$defs/cidr` and `$defs/headerName` (E1a), so Ajv compiles it as its own
 // function and reports its paths from that schema's root (`#/oneOf/N/...`); `#/$defs/policy/oneOf/N/...`
@@ -111,6 +119,7 @@ function describe(error: ErrorObject): SchemaIssue {
 
 /** Structure-only check against the shared JSON Schema. Semantic validation belongs to the Rust compiler (U2). */
 export function checkSchema(document: unknown): SchemaIssue[] {
+  const validate = validator();
   if (validate(document)) return [];
   const seen = new Set<string>();
   const issues: SchemaIssue[] = [];
```

Patch `apps/web-console/src/pages/managed/ConfigurationLayout.tsx` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/pages/managed/ConfigurationLayout.tsx b/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
index f4af2d4..f7f1bd6 100644
--- a/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
+++ b/apps/web-console/src/pages/managed/ConfigurationLayout.tsx
@@ -32,7 +32,9 @@ export function ConfigurationLayout() {
             </Tab>
           ))}
         </TabList>
-        <TabPanel id={selected} className={view.tabPanel}>
+        {/* The key remounts the panel when the tab changes: react-aria keeps the panel's DOM id from its first
+            render, so without it the tab's aria-controls points at an id that no longer exists. */}
+        <TabPanel key={selected} id={selected} className={view.tabPanel}>
           <Outlet />
         </TabPanel>
       </Tabs>
```

Patch `apps/web-console/index.html` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/index.html b/apps/web-console/index.html
index 4666916..bd352ba 100644
--- a/apps/web-console/index.html
+++ b/apps/web-console/index.html
@@ -6,6 +6,10 @@
     <link rel="icon" href="/favicon.ico" sizes="16x16 32x32 48x48" />
     <link rel="icon" href="/favicon-32.png" type="image/png" sizes="32x32" />
     <link rel="apple-touch-icon" href="/apple-touch-icon.png" />
+    <!-- react-aria's press handling adds a <style> element on first use unless an element with this id exists.
+         The managed console server's Content-Security-Policy (style-src 'self') blocks that element, so the
+         id is claimed here and the same rule is in src/styles/global.css. -->
+    <meta name="react-aria-pressable-style" id="react-aria-pressable-style" content="src/styles/global.css" />
     <title>ZAAF Gracia Console</title>
   </head>
   <body>
```

Patch `apps/web-console/src/styles/global.css` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/styles/global.css b/apps/web-console/src/styles/global.css
index 7c08c81..c6bc934 100644
--- a/apps/web-console/src/styles/global.css
+++ b/apps/web-console/src/styles/global.css
@@ -59,3 +59,11 @@ code,
   clip-path: inset(50%);
   white-space: nowrap;
 }
+
+/* Same rule react-aria's press handling would inject in a <style> element; the managed console's CSP blocks
+   that element (see index.html). */
+@layer {
+  [data-react-aria-pressable] {
+    touch-action: pan-x pan-y pinch-zoom;
+  }
+}
```

Patch `apps/web-console/src/managed/Managed.module.css` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/src/managed/Managed.module.css b/apps/web-console/src/managed/Managed.module.css
index d0a2528..c466a5a 100644
--- a/apps/web-console/src/managed/Managed.module.css
+++ b/apps/web-console/src/managed/Managed.module.css
@@ -11,6 +11,8 @@
 }
 .stack {
   display: grid;
+  /* One column that may shrink: without minmax(0, ...) a wide child (a document, a hash) widens the track. */
+  grid-template-columns: minmax(0, 1fr);
   gap: var(--space-4);
 }
 .row {
@@ -45,6 +47,9 @@
 .region {
   overflow-x: auto;
   max-width: 100%;
+  /* The visually hidden text inside a table is absolutely positioned: without a positioned scroll container it
+     escapes the clip and widens the whole page on a phone. */
+  position: relative;
 }
 .region:focus-visible {
   outline: 2px solid var(--color-primary);
```

```bash
(cd apps/web-console && pnpm vitest run src/schema/schemaCheck.test.ts src/pages/managed/configuration.test.tsx)
```

Expected:

```text
 Test Files  2 passed (2)
      Tests  25 passed (25)
```

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

- [ ] **Step 5: Run the suite at all four widths**

About two minutes. Every test passes at every width: 33 tests × 4 widths.

```bash
(cd apps/web-console && ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake)
```

Expected:

```text
  132 passed (<time>)
```

- [ ] **Step 6: Write the evidence README and commit**

Create `docs/evidence/console-u3-managed/README.md`:

````markdown
# Evidence: managed console, U3m-a

Browser evidence of the managed console (`zaaf-console-managed` serving `apps/web-console`), kept apart from the
design concepts in `docs/ui/concepts/`. Every image here was taken by a test from a real browser, never drawn.

## What was run

```sh
cd apps/web-console
pnpm install --frozen-lockfile
pnpm exec playwright install chromium
ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake     # all four widths, 132 tests: 33 per width
ZAAF_E2E_MANAGED=1 PG_BIN=/opt/homebrew/bin ZAAF_GATEWAYD=../../target/release/gatewayd pnpm test:e2e:managed   # real stack, 3 tests
```

Date: 2026-12-16. Playwright 1.65.1 with Chromium (headless shell build 1255), Node 24.16.0, Python 3.13.9,
`@axe-core/playwright` WCAG 2.2 AA tags. The commit is the one that stored this folder
(`git log -1 --format=%H -- docs/evidence/console-u3-managed`).

## What the runs check

- Every state of the derived fleet status (section 10 of the spec), the three role levels, the sign-in failures,
  the control plane being down and coming back, a session that ends, node-supplied hostile text, and every read-only page.
- On each screenshot: no axe violation (wcag2a, wcag2aa, wcag21a, wcag21aa, wcag22aa), no horizontal page scroll,
  and, for the whole test, zero Content-Security-Policy violation reports.
- The real-stack run signs in against PostgreSQL 17, the real control plane and a real `gatewayd` (a viewer reads
  sets, revisions and the audit trail; a user with no role is told so; an admin still has the editor family disabled).

## Files

`screenshots/<width>/<name>.png`, for the widths `w1440`, `w1024`, `w768` and `w390`:

| Name | State |
|---|---|
| `sign-in`, `sign-in-denied`, `session-ended` | Signed out, identity provider denied, session ended with a sign-in panel |
| `deployment-sets`, `no-access` | Set list with fleet state, a user with no role |
| `role-viewer`, `role-editor`, `role-publisher` | Disabled editor entries and Publish with the reason for each role |
| `fleet-active`, `fleet-canary-soak`, `fleet-canary-gate-closed`, `fleet-halted`, `fleet-blocked`, `fleet-refused`, `fleet-retrying`, `fleet-incompatible`, `fleet-no-nodes`, `fleet-partial`, `fleet-pending`, `fleet-stale`, `fleet-unpublished` | The fleet states of the overview card |
| `revisions`, `revision-viewer`, `rollouts`, `rollout-canary`, `rollout-halted`, `policy` | Configuration tabs |
| `api-gateway-nodes`, `untrusted-text` | Nodes panel, hostile node text shown as text |
| `activity`, `activity-drawer`, `my-access`, `control-plane-down` | Activity, entry drawer, My access, outage card |

## Not covered here

Publish, rollback, the rollout policy editor, set creation and step-up (U3m-b, U3m-c); a real identity provider
(Keycloak); the C3a endpoints (rollouts, policy, node detail) against the merged C3a control plane, and the
iOS Safari scroll lock of modal dialogs, which react-aria injects as a style element that the CSP blocks.

The manual part of NFR-11 (keyboard only, a screen reader, 200 % and 400 % zoom) has not been done. When someone does
it, record who, when, the browser and screen reader versions and the findings below this line.
````

The screenshots the run just wrote are the real evidence; commit them with the README.

```bash
git add apps/web-console/index.html \
  apps/web-console/package.json \
  apps/web-console/playwright.managed-fake.config.ts \
  apps/web-console/scripts/managed-fake-stack.py \
  apps/web-console/src/managed/Managed.module.css \
  apps/web-console/src/pages/managed/ConfigurationLayout.tsx \
  apps/web-console/src/pages/managed/configuration.test.tsx \
  apps/web-console/src/schema/schemaCheck.test.ts \
  apps/web-console/src/schema/schemaCheck.ts \
  apps/web-console/src/styles/global.css \
  apps/web-console/tests/e2e-managed-fake/helpers.ts \
  apps/web-console/tests/e2e-managed-fake/managed.spec.ts \
  python/managed-console/tests/fake_idp.py \
  docs/evidence/console-u3-managed && git commit -m "test(console-managed): browser suite against a scripted fake stack, with the findings it exposed fixed"
```

---

### Task 17: Real-stack smoke, CI workflow and documentation

Spec §18 (`e2e-managed`), §20 X2 and X6, §25, D22. The smoke test against PostgreSQL 17, the real control plane and a real `gatewayd`; the workflow definition; the documentation changes the spec lists. Ends with every check run on the finished branch.

**Files:**
- Create: `.github/workflows/managed-console.yml`, `apps/web-console/playwright.managed.config.ts`, `apps/web-console/scripts/managed-real-stack.py`, `apps/web-console/tests/e2e-managed/managed.spec.ts`
- Modify: `apps/web-console/package.json`, `docs/ACCEPTANCE_MATRIX.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/OPERATIONS.md`, `docs/PROJECT_STRUCTURE.md`, `docs/design/specs/2026-12-13-console-u3-design.md`, `docs/ui/WEB_CONSOLE_DESIGN.md`, `python/control-plane/README.md`

**Interfaces:**
- Consumes: Tasks 1 to 16.
- Produces:
  - `apps/web-console/{scripts/managed-real-stack.py, playwright.managed.config.ts, tests/e2e-managed/managed.spec.ts}`; script `pnpm test:e2e:managed`; `.github/workflows/managed-console.yml`; documentation edits.

- [ ] **Step 1: Add the real-stack script, its configuration and the smoke test**

`scripts/managed-real-stack.py` starts what `tests/real_stack.py` (Task 7) starts, plus the real console server on port 8095 serving the built console; a control server on 8197 changes who the fake IdP signs in. The three tests sign in against the real control plane: a viewer reads the set list, the revisions and the audit trail (and axe finds nothing); a user with no role is told so; an admin still sees the editor family disabled and can sign out. Rollout, policy and node-detail screens need the C3a control plane and are covered by the fake-stack suite until C3a is merged (a follow-up adds them here).

Create `apps/web-console/scripts/managed-real-stack.py`:

```python
"""Starts the managed-console real stack (playwright.managed.config.ts): PostgreSQL 17 (a throwaway cluster),
the real control plane (`gateway_control`, C1/C2 code, with `payments` created and two generations published
through its API and the real `gatewayd` validator), a fake OIDC identity provider and the real console server
(`zaaf-console-managed`) on port 8095 serving the built console.

A small stack-control server on 8197 changes who the browser signs in as:

    POST /idp   {"login_as": "vera"}

Needs PG_BIN (the PostgreSQL 17 bin directory) and ZAAF_GATEWAYD (or target/release/gatewayd). Runs until
SIGTERM or SIGINT. Rollout, policy and node-detail endpoints exist only once C3a is merged: this stack covers
what C1/C2 provide (sets, revisions, audit, roles).
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
REPO = WEB.parent.parent
sys.path.insert(0, str(REPO / "python" / "managed-console" / "tests"))

from fake_idp import FakeIdp, SigningKey  # noqa: E402
from pki import TestCa  # noqa: E402
from real_stack import real_stack  # noqa: E402

CONSOLE_PORT = 8095
CONTROL_PORT = 8197
IDP: FakeIdp | None = None


class Control(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if self.path == "/idp" and IDP is not None:
            IDP.login_as = body.get("login_as")
            self.send_response(204)
        else:
            self.send_response(404)
        self.send_header("content-length", "0")
        self.end_headers()


def main() -> int:
    global IDP
    work = Path(tempfile.mkdtemp(prefix="zaaf-managed-real-"))
    os.chmod(work, 0o700)
    IDP = FakeIdp(TestCa(work), SigningKey("e2e-real-key"))
    control = ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), Control)
    threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    console = None
    try:
        with real_stack(work, IDP) as stack:
            config = work / "console.json"
            config.write_text(json.dumps({
                "listen": {"address": f"127.0.0.1:{CONSOLE_PORT}"},
                "public_origin": f"http://127.0.0.1:{CONSOLE_PORT}",
                "control_plane": {"url": stack.url},
                "oidc": {"issuer": IDP.issuer, "client_id": "zaaf-console", "ca_file": str(IDP.ca_file)},
                "static_dir": str(WEB / "dist"),
            }))
            console = subprocess.Popen([sys.executable, "-m", "zaaf_console_managed", "serve", "--config", str(config)])
            while not stop.is_set() and console.poll() is None:
                time.sleep(0.2)
    finally:
        if console is not None:
            console.terminate()
            try:
                console.wait(timeout=8)
            except subprocess.TimeoutExpired:
                console.kill()
        control.shutdown()
        IDP.stop()
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

Create `apps/web-console/playwright.managed.config.ts`:

```ts
import { defineConfig, devices } from '@playwright/test';

/**
 * Managed console (U3m) smoke against the real stack: PostgreSQL 17, the real control plane, the real gatewayd,
 * a fake identity provider and the real console server on port 8095 (scripts/managed-real-stack.py). One
 * viewport (1440): the responsive and every-state checks run against the scripted fake (playwright.managed-fake).
 *
 * Skipped unless ZAAF_E2E_MANAGED=1. Needs PG_BIN and ZAAF_GATEWAYD (see scripts/managed-real-stack.py).
 */
export default defineConfig({
  testDir: './tests/e2e-managed',
  outputDir: './test-results/managed',
  fullyParallel: false,
  workers: 1,
  timeout: 90_000,
  expect: { timeout: 15_000 },
  retries: process.env.CI ? 1 : 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/managed' }]] : 'list',
  use: { baseURL: 'http://127.0.0.1:8095', actionTimeout: 15_000, trace: 'retain-on-failure', ignoreHTTPSErrors: true },
  projects: [{ name: 'w1440', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } }],
  webServer:
    process.env.ZAAF_E2E_MANAGED === '1'
      ? {
          command: 'pnpm build && "${ZAAF_CONSOLE_MANAGED_PYTHON:-../../python/managed-console/.venv/bin/python}" scripts/managed-real-stack.py',
          url: 'http://127.0.0.1:8095/health/ready',
          reuseExistingServer: false,
          timeout: 240_000,
          stdout: 'ignore',
          gracefulShutdown: { signal: 'SIGTERM', timeout: 30_000 },
        }
      : undefined,
});
```

Create `apps/web-console/tests/e2e-managed/managed.spec.ts`:

```ts
import AxeBuilder from '@axe-core/playwright';
import { expect, test as base, type Page } from '@playwright/test';

/** `test` that fails on any Content Security Policy violation the page reports. */
const test = base.extend<{ cspGate: void }>({
  cspGate: [
    async ({ page }, use) => {
      const violations: string[] = [];
      page.on('console', (message) => {
        if (/content security policy/i.test(message.text())) violations.push(message.text());
      });
      await use();
      expect(violations, 'Content Security Policy violations').toEqual([]);
    },
    { auto: true },
  ],
});

test.skip(process.env.ZAAF_E2E_MANAGED !== '1', 'needs the real stack (set ZAAF_E2E_MANAGED=1)');

const CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";

async function loginAs(subject: string | null) {
  const response = await fetch('http://127.0.0.1:8197/idp', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ login_as: subject }) });
  if (!response.ok) throw new Error(`stack control answered ${response.status}`);
}

async function signIn(page: Page, subject: string, path = '/') {
  await loginAs(subject);
  await page.goto(path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

test('a viewer signs in against the real control plane and reads sets, revisions and activity', async ({ page }) => {
  const served = await page.request.get('/');
  expect(served.headers()['content-security-policy']).toBe(CSP);

  await signIn(page, 'vera');
  await expect(page.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
  const row = page.getByRole('row', { name: /payments/ });
  await expect(row).toBeVisible();

  await page.getByRole('link', { name: 'payments' }).click();
  await expect(page.getByText('Your role: Viewer')).toBeVisible();

  await page.goto('/sets/payments/configuration/revisions');
  const revisions = page.getByRole('table', { name: 'Revisions, newest first' });
  await expect(revisions).toBeVisible();
  await expect(revisions.getByRole('row')).toHaveCount(3);
  await page.getByRole('link', { name: 'Open revision 2' }).click();
  await expect(page.getByRole('heading', { name: 'Revision 2' })).toBeVisible();

  await page.goto('/sets/payments/activity');
  const audit = page.getByRole('table', { name: 'Audit trail, newest first' });
  await expect(audit.getByText('Revision published').first()).toBeVisible();

  const results = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
  expect(results.violations).toEqual([]);
});

test('a user with no role anywhere is told so by the real control plane', async ({ page }) => {
  await signIn(page, 'nobody');
  await expect(page.getByText(/Your account has no access to any deployment set/)).toBeVisible();
});

test('the editor family stays disabled for an admin, and the account menu signs out', async ({ page }) => {
  await signIn(page, 'adm', '/sets/payments/');
  await expect(page.getByText('Your role: Admin')).toBeVisible();
  await expect(page.getByRole('link', { name: /API Routes/ })).toHaveAttribute('aria-disabled', 'true');
  await page.getByRole('button', { name: /adm/ }).first().click();
  await page.getByRole('menuitem', { name: 'Sign out' }).click();
  await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
});
```

Patch `apps/web-console/package.json` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/apps/web-console/package.json b/apps/web-console/package.json
--- a/apps/web-console/package.json
+++ b/apps/web-console/package.json
@@ -20,7 +20,8 @@
     "test:e2e:local": "playwright test --config playwright.local.config.ts",
     "test:e2e:apply": "playwright test --config playwright.apply.config.ts",
     "test:e2e:traffic": "playwright test --config playwright.traffic.config.ts",
-    "test:e2e:managed-fake": "playwright test --config playwright.managed-fake.config.ts"
+    "test:e2e:managed-fake": "playwright test --config playwright.managed-fake.config.ts",
+    "test:e2e:managed": "playwright test --config playwright.managed.config.ts"
   },
   "dependencies": {
     "ajv": "8.20.0",
```

- [ ] **Step 2: Run it**

It needs the control plane installed in the console server's environment (Task 7), `target/release/gatewayd` and PostgreSQL 17. Tasks 1 to 16 already implement everything it exercises, so it passes at once; a failure is a defect in an earlier task.

```bash
(cd apps/web-console && ZAAF_E2E_MANAGED=1 PG_BIN="$(brew --prefix postgresql@17)/bin" ZAAF_GATEWAYD="$PWD/../../target/release/gatewayd" pnpm test:e2e:managed)
```

Expected:

```text
  3 passed (<time>)
```

- [ ] **Step 3: Add the workflow**

Three jobs: the server's unit tests (hash-checked install, `-W error`), the fake-stack browser suite, and the real stack (PostgreSQL 17 service, `gatewayd` build, the real-stack pytest, then the browser smoke). Actions are pinned by SHA and credentials are not persisted, like the other workflows. GitHub Actions is blocked by billing at the time of writing: these jobs have not run in CI, and nothing claims a CI result.

Create `.github/workflows/managed-console.yml`:

```yaml
name: managed-console

on:
  push:
    branches: [main]
    paths:
      - "python/managed-console/**"
      - "python/control-plane/**"
      - "apps/web-console/**"
      - "apps/gatewayd/**"
      - "crates/**"
      - "contracts/**"
      - "examples/standalone/**"
      - "Cargo.toml"
      - "Cargo.lock"
      - "rust-toolchain.toml"
      - ".github/workflows/managed-console.yml"
  pull_request:
    paths:
      - "python/managed-console/**"
      - "python/control-plane/**"
      - "apps/web-console/**"
      - "apps/gatewayd/**"
      - "crates/**"
      - "contracts/**"
      - "examples/standalone/**"
      - "Cargo.toml"
      - "Cargo.lock"
      - "rust-toolchain.toml"
      - ".github/workflows/managed-console.yml"
  workflow_dispatch:

concurrency:
  group: managed-console-${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

env:
  RUST_TOOLCHAIN: "1.99.1"
  OPENSSL_NO_VENDOR: "1"
  CARGO_TERM_COLOR: always

jobs:
  server:
    name: Console server (unit tests, fake IdP and control plane)
    runs-on: ubuntu-24.04
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Install the console server (hash-checked)
        working-directory: python/managed-console
        run: |
          python3 -m venv .venv
          .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements.lock
          .venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .
      - name: Tests (warnings are errors)
        working-directory: python/managed-console
        run: .venv/bin/python -W error -m pytest -q

  fake-e2e:
    name: Browser tests against the scripted fake (four widths)
    runs-on: ubuntu-24.04
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: pnpm/action-setup@73e46992e05b19abd31f2f3c20e0e7370d762115 # v6.1.1
        with:
          package_json_file: apps/web-console/package.json
      - uses: actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1 # v7.1.0
        with:
          node-version: 24
          cache: pnpm
          cache-dependency-path: apps/web-console/pnpm-lock.yaml
      - name: Install the console server (hash-checked)
        working-directory: python/managed-console
        run: |
          python3 -m venv .venv
          .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements.lock
          .venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .
      - name: Install the web console
        working-directory: apps/web-console
        run: |
          pnpm install --frozen-lockfile
          pnpm exec playwright install --with-deps chromium
      - name: Playwright (managed fake stack)
        working-directory: apps/web-console
        env:
          CI: "true"
          ZAAF_E2E_MANAGED_FAKE: "1"
        run: pnpm test:e2e:managed-fake
      - name: Upload screenshots and report
        if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: managed-console-fake-e2e
          path: |
            apps/web-console/test-results/managed-fake/
            apps/web-console/playwright-report/managed-fake/
            docs/evidence/console-u3-managed/screenshots/
          if-no-files-found: ignore
          retention-days: 14

  real-stack:
    name: Real control plane (PostgreSQL 17, gatewayd), pytest and browser smoke
    runs-on: ubuntu-24.04
    timeout-minutes: 60
    services:
      postgres:
        # postgres:17 (17.12), image built 2026-11-24; digest of the multi-arch index, re-checked 2026-12-14.
        image: postgres:17@sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9
        env:
          POSTGRES_PASSWORD: CI_DB_PASSWORD
        ports:
          - 5432:5432
        options: >-
          --health-cmd "pg_isready -U postgres"
          --health-interval 2s
          --health-timeout 5s
          --health-retries 30
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Install native build dependencies
        run: |
          sudo apt-get update
          sudo apt-get install --no-install-recommends -y build-essential cmake libssl-dev pkg-config python3-venv
      - name: Install Rust
        run: |
          rustup toolchain install "$RUST_TOOLCHAIN" --profile minimal
          rustc "+$RUST_TOOLCHAIN" -Vv
      - name: Cache cargo registry and target
        uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
        with:
          path: |
            ~/.cargo/registry/index/
            ~/.cargo/registry/cache/
            ~/.cargo/git/db/
            target/
          key: control-plane-cargo-${{ runner.os }}-${{ runner.arch }}-${{ env.RUST_TOOLCHAIN }}-${{ hashFiles('Cargo.lock', 'rust-toolchain.toml') }}
          restore-keys: |
            control-plane-cargo-${{ runner.os }}-${{ runner.arch }}-${{ env.RUST_TOOLCHAIN }}-
      - name: Build gatewayd
        run: cargo "+$RUST_TOOLCHAIN" build --release --locked -p gatewayd
      - uses: pnpm/action-setup@73e46992e05b19abd31f2f3c20e0e7370d762115 # v6.1.1
        with:
          package_json_file: apps/web-console/package.json
      - uses: actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1 # v7.1.0
        with:
          node-version: 24
          cache: pnpm
          cache-dependency-path: apps/web-console/pnpm-lock.yaml
      - name: Install the console server and the control plane (hash-checked)
        working-directory: python/managed-console
        run: |
          python3 -m venv .venv
          .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements.lock
          .venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .
          .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r ../control-plane/requirements.lock
          .venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e ../control-plane
      - name: Real-stack tests (control plane behind the console server)
        working-directory: python/managed-console
        env:
          ZAAF_MANAGED_REAL: "1"
          GATEWAY_CONTROL_TEST_DSN: "host=127.0.0.1 port=5432 user=postgres password=CI_DB_PASSWORD dbname=postgres"
          ZAAF_GATEWAYD: ${{ github.workspace }}/target/release/gatewayd
        run: .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py
      - name: Install the web console
        working-directory: apps/web-console
        run: |
          pnpm install --frozen-lockfile
          pnpm exec playwright install --with-deps chromium
      - name: Playwright (real stack smoke)
        working-directory: apps/web-console
        env:
          CI: "true"
          ZAAF_E2E_MANAGED: "1"
          GATEWAY_CONTROL_TEST_DSN: "host=127.0.0.1 port=5432 user=postgres password=CI_DB_PASSWORD dbname=postgres"
          ZAAF_GATEWAYD: ${{ github.workspace }}/target/release/gatewayd
        run: pnpm test:e2e:managed
      - name: Upload report
        if: failure()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: managed-console-real-e2e
          path: |
            apps/web-console/test-results/managed/
            apps/web-console/playwright-report/managed/
          if-no-files-found: ignore
          retention-days: 14
```

```bash
uvx --from pyyaml python -c "import yaml; yaml.safe_load(open('.github/workflows/managed-console.yml')); print('ok')"
```

Expected:

```text
ok
```

- [ ] **Step 4: Update the documentation**

The pointers the spec asks for (§20 X2 and X6, §25): the local U3 spec's sentence about managed publish, the plan's U3 and U4 text, `PROJECT_STRUCTURE`, `OPERATIONS` (the console server's operation notes), `WEB_CONSOLE_DESIGN` §8, the acceptance matrix's evidence, the changelog and the control-plane README.

Patch `docs/ACCEPTANCE_MATRIX.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/docs/ACCEPTANCE_MATRIX.md b/docs/ACCEPTANCE_MATRIX.md
index d1743c6..cfb6ace 100644
--- a/docs/ACCEPTANCE_MATRIX.md
+++ b/docs/ACCEPTANCE_MATRIX.md
@@ -124,6 +124,8 @@ BC IDs dipertahankan: BC-03→FR-54/E12, BC-04→FR-43/44/45/E8, lifecycle/hoste
 
 U1–U4, E1–E13 dan R1–R8 seluruhnya planned. BC-01 edge Basic/Digest kini FR-83/R4 dan BC-05 gRPC-Web subset kini FR-79/R7; general legacy/mediation tetap E6. BC-09–14 menambah discovery APIM/graph/events/AI/plugin ABI pada E6; bukan fitur runtime. F0/F1/V1 lokal tetap 39 Rust tests dan 14 wire probes pada laporan historis; tidak ada klaim feature baru sudah diuji runtime dalam pembaruan dokumentasi ini.
 
+Bukti U3-managed, bagian a (U3m-a, console server + OIDC + view managed read-only; FR-25, FR-41, FR-58, NFR-08, NFR-11): `python/managed-console/tests` (unit, fake IdP dan fake control plane; real-stack `ZAAF_MANAGED_REAL=1`), `apps/web-console` Vitest, Playwright `test:e2e:managed-fake` (empat lebar, axe WCAG 2.2 AA, tanpa pelanggaran CSP) dan `test:e2e:managed` (stack nyata), screenshot dan perintah di `docs/evidence/console-u3-managed/README.md`. Publish, rollback, kebijakan rollout, buat set dan step-up (U3m-b/c) tetap planned; CI GitHub Actions untuk workflow ini belum berjalan (billing).
+
 ## Pemeriksaan paket desain yang dapat dijalankan sekarang
 
 `python3 tools/check_blueprint.py` memeriksa seluruh vocabulary JSON Schema yang dipakai paket ini, config fixtures, manifest/plugin config, referensi lokal, keterlacakan requirement/task, serta negative mutations. Pemeriksa bukan validator universal seluruh JSON Schema dan bukan pengganti compiler Rust.
```

Patch `docs/DOCUMENTATION_CHANGELOG.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/docs/DOCUMENTATION_CHANGELOG.md b/docs/DOCUMENTATION_CHANGELOG.md
index 2887ce2..9708d2e 100644
--- a/docs/DOCUMENTATION_CHANGELOG.md
+++ b/docs/DOCUMENTATION_CHANGELOG.md
@@ -1,5 +1,10 @@
 # Changelog dokumentasi
 
+## U3-managed, bagian a — 16 Desember 2026
+
+- Tambah `python/managed-console` (`zaaf-console-managed`: OIDC code flow + PKCE, session in-memory, forwarder allow-list ke control plane) dan view managed read-only di `apps/web-console` (sets, state fleet, revisi, rollout, policy, node, activity, My access). Publish, rollback, kebijakan rollout, buat set dan step-up (U3m-b/c) belum ada.
+- Diselaraskan: IMPLEMENTATION_PLAN U3/U4, PROJECT_STRUCTURE, OPERATIONS, WEB_CONSOLE_DESIGN §8, spec U3 lokal (pointer X2), ACCEPTANCE_MATRIX (bukti), README control plane. Bukti browser terpisah dari konsep di `docs/evidence/console-u3-managed/`.
+
 ## v0.4 — 12 Desember 2026
 
 - Review empat vendor Kong/Tyk/Apigee/Traefik menggunakan primary docs, membedakan product families/OSS/commercial/add-ons; tidak mengklaim benchmark atau feature parity.
```

Patch `docs/IMPLEMENTATION_PLAN.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/docs/IMPLEMENTATION_PLAN.md b/docs/IMPLEMENTATION_PLAN.md
index b27255b..63bd101 100644
--- a/docs/IMPLEMENTATION_PLAN.md
+++ b/docs/IMPLEMENTATION_PLAN.md
@@ -318,13 +318,14 @@ Semua checkbox di sini belum selesai. Acuan wajib: [spesifikasi UI/UX](ui/WEB_CO
 
 - [ ] Pisahkan active/desired/draft; pending/partial/NACK/stale dan konflik revision tidak ditampilkan sebagai sukses.
 - [ ] Terapkan admin auth/RBAC/CSRF, audit dan cookie policy; larang token admin di localStorage dan raw secret di tabel/log.
+- [ ] Managed dibagi menurut `docs/design/specs/2026-12-16-console-u3-managed-design.md`: **U3m-a** console server + OIDC + view read-only (sets, fleet state, revisions, rollouts, policy, nodes, activity, My access; plan `plans/2026-12-16-console-u3m-a.md`), **U3m-b** editor + validate + diff + publish, **U3m-c** rollback, kebijakan rollout, buat set, step-up. C3b bukan dependensi.
 - [ ] E2E publish/rollback/authz serta restart/outage; screenshot nyata dan bukti browser disimpan terpisah dari konsep.
 
 ### U4 — managed dan Kubernetes operational views
 
 **Depends:** U3+C2/C3; view K8s memerlukan K2/K3. **Produces:** node inventory, source provenance dan telemetry yang nyata.
 
-- [ ] Tampilkan observed/active revision, ACK/NACK, source owner, freshness, granularity telemetry dan no-data.
+- [ ] Tampilkan observed/active revision, ACK/NACK, source owner, freshness, granularity telemetry dan no-data. (Panel per-set — state fleet, rollout, node — dibuat di U3m, bukan U4; U4 menambah inventory lintas set, K8s dan telemetry.)
 - [ ] Resource Kubernetes read-only; jangan mengubah source of truth melalui form CP. Tampilkan namespace/name/UID/generation dan conditions yang benar.
 - [ ] Uji no permission, deleted resource, stale event, multi-node partial apply, telemetry outage dan responsive/a11y pada view tersebut.
 
```

Patch `docs/OPERATIONS.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/docs/OPERATIONS.md b/docs/OPERATIONS.md
index 6511393..bc7430a 100644
--- a/docs/OPERATIONS.md
+++ b/docs/OPERATIONS.md
@@ -346,6 +346,14 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
   None of them carries a payload, a key or a certificate.
 - **One TLS library.** The control-plane client uses OpenSSL like the data plane. `scripts/check-tls-backend.sh` fails CI if another TLS stack enters the dependency tree of `gatewayd` or `gateway-distribution`.
 
+## Managed console server (U3m-a)
+
+`zaaf-console-managed` serves the web console for a control plane, signs users in through the organisation's OpenID Connect provider (authorization code with PKCE) and forwards an allow-list of read calls to the control plane with the user's own access token. It keeps sessions in memory (a restart signs everyone out), sets `__Host-zaaf_session` (`HttpOnly; Secure; SameSite=Strict`) and a Content-Security-Policy that allows only its own scripts and styles.
+
+- Run it as its own unprivileged user, read-only, behind your TLS terminator or with its own certificate (`listen.tls_cert_file`, `listen.tls_key_file`; a non-loopback listener without one refuses to start). `public_origin` is the exact `https://` origin users type and the only `Host` and `Origin` it accepts; `http://127.0.0.1` and `http://localhost` are accepted for trials and use `zaaf_session` without `Secure`.
+- Register an OIDC client with the redirect URI `<public_origin>/auth/callback` and the post-logout redirect `<public_origin>/`. Map the control plane's audience and roles claim into the access token (an audience mapper in Keycloak) and add `offline_access` to `oidc.scopes` if the provider needs it to issue a refresh token. Roles come from the control plane (`GET /api/v1/me`), never from the console.
+- Install, configuration keys, the Keycloak example, the cookie and CSP rules and the open risks are in [python/managed-console/README.md](../python/managed-console/README.md).
+
 ## Known limitations
 
 - Release v0.1.0 was not checked with the 5-user usability test (NFR-01), a 24-hour soak (NFR-10) or the 1,000 req/s performance baseline (NFR-02/03; `tests/performance/baseline.py` was not run on the lab VM). A 10-minute soak per architecture runs in CI and its reports are attached to the release.
```

Patch `docs/PROJECT_STRUCTURE.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/docs/PROJECT_STRUCTURE.md b/docs/PROJECT_STRUCTURE.md
index c3f2406..9e64e15 100644
--- a/docs/PROJECT_STRUCTURE.md
+++ b/docs/PROJECT_STRUCTURE.md
@@ -75,6 +75,7 @@ Semua path berikut relatif terhadap root project. Path ini adalah peta target ke
 | Lua | `crates/gateway-lua/Cargo.toml`, `crates/gateway-lua/src/{lib,manifest,executor,capability,output}.rs` | Executor, budget, SDK output; tanpa route mutation |
 | Telemetry | `crates/gateway-telemetry/Cargo.toml`, `crates/gateway-telemetry/src/{lib,metrics,logs,redaction}.rs` | Observability dan redaction; tidak menyimpan credential |
 | Web console | `apps/web-console/{package.json,src/,tests/}` | U1–U4; browser UI, design tokens/DT Flow mapping, forms, diff dan capability-aware state; source belum dibuat |
+| Managed console | `python/managed-console/{pyproject.toml,README.md,src/zaaf_console_managed/,tests/}`, `apps/web-console/{src/managed,src/pages/managed,scripts/managed-*-stack.py,tests/e2e-managed*}` | U3m-a: console server (OIDC sign-in, sessions, allow-listed forwarder to the control plane, SPA) and the read-only managed views; one `zaaf-console-managed` per control plane |
 | Local console | `python/local-console/` | U2; adapter opsional tanpa PostgreSQL, subprocess Rust bounded dan draft versioned; source belum dibuat |
 | Ekstensi | Config/schema/IR + policy/runtime adapters dan CP/UI sesuai E1–E5 | CORS/transform/IP, identity, health, cache, OpenAPI; file dan field baru hanya setelah implementasi+test |
 | CP | `python/control-plane/pyproject.toml`, `python/control-plane/src/gateway_control/{app,cli,settings,services,auth,rbac,validate,publish,nodes,audit,problems,logs}.py`, `python/control-plane/src/gateway_control/store/{pool,sets,drafts,validations,revisions,roles,audit,outbox,migrate,epochs,node_identities,node_status}.py`, `python/control-plane/src/gateway_control/distributor/{server,sessions,identity,outbox_consumer,snapshots,capabilities,status,health}.py` | C1: admin API, OIDC/RBAC, draft/validasi/publish, audit dan outbox; C2: registry node, fence, nodes view dan distributor mTLS gRPC; plugin tidak berjalan di proses ini |
```

Patch `docs/design/specs/2026-12-13-console-u3-design.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/docs/design/specs/2026-12-13-console-u3-design.md b/docs/design/specs/2026-12-13-console-u3-design.md
index 20128e0..c79d7ab 100644
--- a/docs/design/specs/2026-12-13-console-u3-design.md
+++ b/docs/design/specs/2026-12-13-console-u3-design.md
@@ -2,7 +2,7 @@
 
 Date: 2026-12-13. Status: decisions taken by the owner (2026-12-13) and controller; to be reviewed by the controller.
 Builds on: U2 (merged: `python/local-console`, `apps/web-console/src/local`), V6 (atomic reload and admin socket, specced in `2026-12-13-core-v6-v7-v8-design.md` §3, plan `plans/2026-12-13-core-gateway-v6.md`) and V7 (optional: status and metrics). Sources: `docs/IMPLEMENTATION_PLAN.md` U3, `docs/ui/WEB_CONSOLE_DESIGN.md` §6, §9, §11, §12, `docs/TECHNICAL_DESIGN.md` §8, §9, §16, §17, ADR-004/005/017, `docs/PRD.md` FR-15/18/25/27, NFR-08/11.
-Scope: U3 targets **local mode only** (one `zaaf-console` and one `gatewayd` on the same host). Managed publish, rollout and RBAC are U4 and the C-series; U3 defines the UI contract (states, result card) that they reuse. U3 builds nothing in the Rust gateway and changes no config schema.
+Scope: U3 targets **local mode only** (one `zaaf-console` and one `gatewayd` on the same host). Managed publish, rollout and RBAC are specified in `2026-12-16-console-u3-managed-design.md` (U3-managed) and built on the C-series; U3 defines the UI contract (states, result card) that they reuse. U3 builds nothing in the Rust gateway and changes no config schema.
 
 ## 1. Decisions
 
@@ -17,7 +17,7 @@ Scope: U3 targets **local mode only** (one `zaaf-console` and one `gatewayd` on
 | Apply enablement | Off unless the console is started with both `--config FILE` (the file gatewayd serves) and `--admin-socket PATH`. Neither path is ever accepted from an HTTP request. Without them U2 behaviour is unchanged. |
 | Transport | A minimal HTTP/1.1 client over `asyncio.open_unix_connection` (no new dependency) with three fixed requests. No generic proxy, no shelling out to `gatewayd reload` (its exit codes merge 409/422 and 503/504, which the UI must tell apart). |
 | ACK | "Active" is shown only after `GET /v1/status` returns `config_sha256` equal to the sha of the bytes written and a generation equal to the one the reload answered. The reload response alone is not an ACK. A "request sent" toast is never shown as success. |
-| Out of scope | RBAC, managed publish, health-based auto-rollback, restarting the service, telemetry views (U4). |
+| Out of scope | RBAC, managed publish (U3-managed, `2026-12-16-console-u3-managed-design.md`), health-based auto-rollback, restarting the service, telemetry views (U4). |
 
 ## 2. Shared integration contract
 
```

Patch `docs/ui/WEB_CONSOLE_DESIGN.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/docs/ui/WEB_CONSOLE_DESIGN.md b/docs/ui/WEB_CONSOLE_DESIGN.md
index b80b476..d2d114e 100644
--- a/docs/ui/WEB_CONSOLE_DESIGN.md
+++ b/docs/ui/WEB_CONSOLE_DESIGN.md
@@ -191,6 +191,8 @@ Kontrak ini usulan, belum endpoint yang tersedia:
 
 Routes, upstreams dan policy pada UI awal adalah view atas **satu dokumen konfigurasi berversi**. Ini menghindari desain CRUD terpisah yang menghasilkan referensi setengah tersimpan. Pada mode managed, endpoint draft/revision yang telah dirancang sebelumnya dapat dipakai melalui adapter yang konsisten; tidak membuat dua sumber kebenaran.
 
+Catatan (U3-managed): adapter managed berada pada level TypeScript `ConsoleApi`, bukan pada HTTP. Permukaan HTTP managed adalah `/api/managed/*` (allow-list ke control plane `/api/v1`) dan `/api/auth/*`, `/auth/*` pada `zaaf-console-managed`; `/api/console/*` di atas tetap kontrak mode lokal. Lihat `docs/design/specs/2026-12-16-console-u3-managed-design.md`.
+
 ## 9. Akses dan keamanan pengelolaan
 
 Preview UI tidak memerlukan koneksi produksi dan tidak menyimpan secret sungguhan. Local console bind loopback secara default. Deployment yang dapat diakses jaringan membutuhkan HTTPS, autentikasi administrator, role, audit dan perlindungan request perubahan.
```

Patch `python/control-plane/README.md` (save as a file and apply with `git apply`, or make the same edit):

```diff
diff --git a/python/control-plane/README.md b/python/control-plane/README.md
index 2aa2c4b..47b7f93 100644
--- a/python/control-plane/README.md
+++ b/python/control-plane/README.md
@@ -6,6 +6,7 @@ an audit log, and a transactional outbox (C1). Its distributor (C2) sends the ne
 revision to the registered nodes of the set over mTLS gRPC (revisions published while a node is
 busy or away coalesce into the newest); see [Distributor (C2)](#distributor-c2).
 
+- Browser console: `zaaf-console-managed` ([python/managed-console](../managed-console/README.md)) signs users in through the identity provider and forwards read calls to this API with the user's Bearer token; this service stays Bearer-only.
 - Storage: PostgreSQL 17. Validation: the real `gatewayd check`, run as a bounded subprocess.
 - Admin authentication: Bearer tokens from any standard OIDC identity provider (RS256 or ES256).
   The control plane verifies tokens; it is not an OAuth server and sets no cookies.
```

- [ ] **Step 5: Run every check on the finished branch**

```bash
(cd python/managed-console && .venv/bin/python -W error -m pytest -q)
```

Expected:

```text
224 passed, 4 skipped in <time>
```

```bash
(cd python/managed-console && ZAAF_MANAGED_REAL=1 ZAAF_GATEWAYD="$PWD/../../target/release/gatewayd" PG_BIN="$(brew --prefix postgresql@17)/bin" .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py)
```

Expected:

```text
4 passed in <time>
```

```bash
(cd apps/web-console && pnpm typecheck && pnpm lint)
```

Expected:

```text
$ tsc -p tsconfig.json
$ eslint .
```

```bash
(cd apps/web-console && pnpm test)
```

Expected:

```text
 Test Files  73 passed (73)
      Tests  863 passed (863)
```

```bash
(cd apps/web-console && pnpm build)
```

Expected:

```text
ualClusterPage-O8FlX5hi.js       6.29 kB │ gzip:   1.87 kB
dist/assets/Charts-DoRK4nHR.js                   6.58 kB │ gzip:   1.92 kB
dist/assets/ApiGatewayDetailPage-BIHXkRLi.js     6.63 kB │ gzip:   1.85 kB
dist/assets/UpstreamEditorPage-CYRJvfTH.js       6.69 kB │ gzip:   2.25 kB
dist/assets/AiModelsPage-Bsle0zvH.js             6.98 kB │ gzip:   2.20 kB
dist/assets/RouteEditorPage-DhziYG5z.js          7.73 kB │ gzip:   2.32 kB
dist/assets/PolicyEditorPage-CjeJ2JnF.js         8.16 kB │ gzip:   3.05 kB
dist/assets/Tabs-BEoNWcMJ.js                     8.25 kB │ gzip:   2.97 kB
dist/assets/GatewaysPage-C8t9xvEr.js             8.88 kB │ gzip:   2.68 kB
dist/assets/NetworksPage-Cgyp7H-h.js             9.11 kB │ gzip:   3.06 kB
dist/assets/ConfigurationPage-xNgNMWFs.js       14.14 kB │ gzip:   4.72 kB
dist/assets/TrafficMapPage-BQaT4Xza.js          24.69 kB │ gzip:   8.31 kB
dist/assets/FindInDraft-ChBHyjv4.js             58.41 kB │ gzip:  16.23 kB
dist/assets/managedRoutes-D4Wcq6ia.js           62.36 kB │ gzip:  16.29 kB
dist/assets/index-BrleEl3X.js                  781.37 kB │ gzip: 239.36 kB
✓ built in 356ms
$ node scripts/gen-types.mjs --check && tsc -p tsconfig.json && vite build
```

The fake-stack suite again (about two minutes) and the real-stack smoke:

```bash
(cd apps/web-console && ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake)
```

Expected:

```text
  132 passed (<time>)
```

```bash
(cd apps/web-console && ZAAF_E2E_MANAGED=1 PG_BIN="$(brew --prefix postgresql@17)/bin" ZAAF_GATEWAYD="$PWD/../../target/release/gatewayd" pnpm test:e2e:managed)
```

Expected:

```text
  3 passed (<time>)
```

- [ ] **Step 6: Commit**

```bash
git add .github/workflows/managed-console.yml \
  apps/web-console/package.json \
  apps/web-console/playwright.managed.config.ts \
  apps/web-console/scripts/managed-real-stack.py \
  apps/web-console/tests/e2e-managed/managed.spec.ts \
  docs/ACCEPTANCE_MATRIX.md \
  docs/DOCUMENTATION_CHANGELOG.md \
  docs/IMPLEMENTATION_PLAN.md \
  docs/OPERATIONS.md \
  docs/PROJECT_STRUCTURE.md \
  docs/design/specs/2026-12-13-console-u3-design.md \
  docs/ui/WEB_CONSOLE_DESIGN.md \
  python/control-plane/README.md && git commit -m "test(console-managed): real-stack browser smoke, CI workflow and documentation for U3m-a"
```


---

## Self-review against the spec (§21, U3m-a row)

| Spec requirement of U3m-a | Where |
|---|---|
| `python/managed-console` with config, OIDC sign-in and sign-out, sessions, cookies, CSRF, headers and CSP, health, static serving | Tasks 1 to 6 |
| The forwarder and the GET allow-list | Task 5 (table), Task 6 (route), Task 7 (against the real control plane) |
| SPA managed root: mode discovery, sign-in page, session lifecycle and guard | Tasks 8 and 10 |
| The role model and the disabled-with-reason pattern | Tasks 8 (`roles.ts`), 10 (`DisabledWithReason`, `managedNav`) |
| Set context (`/sets/<name>`) and the Deployment sets page | Task 10 (routing, page), Task 11 (fleet state per row) |
| Revisions tab (list and viewer, no actions) | Task 12 |
| Rollouts tab and detail, read-only | Task 13 |
| Policy tab, read-only; the nodes panel; `useFleetState` | Tasks 14 (policy, nodes panel), 9 (`deriveFleetState`, `usePolled`) and 11 (`useSetFleet`) |
| Activity (audit), Settings › My access | Task 15 |
| All error, empty, loading and stale states; polling | Tasks 8, 9, 11 to 15 (`ProblemCard`, `Skeleton`, `StaleBanner`, `usePolled`) |
| The evidence directory, `e2e-managed-fake` and a real-stack smoke | Tasks 16 and 17 |
| CI definitions; documentation changes of §25 | Task 17 |
| No-secrets canary, CSRF matrix, open redirect, tamper list, headers, untrusted text | Tasks 2 to 6 (pytest), 8 and 14 (Vitest), 16 (browser) |

Gaps by design (U3m-b, U3m-c, C3b): draft, validate, diff, publish, "Use as draft", "New deployment set" (U3m-b); rollback, halt, promote, policy edit, "Skip canary", step-up (U3m-c); the manual keyboard, screen-reader and zoom pass of NFR-11 (needs a person; the evidence README says it has not been done); Review & publish is a placeholder that says publishing is not available yet.

Placeholder scan: every code step above is the full content of the file or a unified diff of the whole change; there are no "similar to Task N" steps. Type consistency: the names a later task uses (`ManagedApi`, `FleetState`, `Polled`, `ManagedSessionValue`, `Limiter`, `Paged`, `ProblemCard`, `CopyValue`, `LoadMore`) are defined in the task listed under Produces and kept unchanged afterwards; `ALLOW_LIST`, `Route`, `QueryParam` and `ControlPlane(routes=)` are the seam U3m-b and U3m-c extend.

## What this plan could not verify

- The C3a-dependent screens (rollout detail, policy, node extension) were built against the C3 spec text and the C3a code at `9050e65`; the real-stack tests for them wait for the merge (Pre-coding verification 1).
- A real identity provider (Keycloak): refresh tokens, audience mapping and RP-initiated logout (Pre-coding verification 2).
- The CSP with the real IdP's redirects and on iOS Safari (decision 8).
- Any CI run (billing): the workflow was only checked as YAML.
- The manual NFR-11 pass.
