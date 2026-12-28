# ZAAF Gracia — Console U3-managed: managed administration, publish and rollout operations

Date: 2026-12-16. Status: design. Every open question has a decision in §4; the ones marked **OWNER DECISION** are owner choices (security posture, scope, UX trade-off). U3m-a (console server and the read-only managed console) and U3m-b (editing, validating, diffing and publishing with the canary) are implemented; U3m-c is not.
Builds on: the local console U3 (`2026-12-13-console-u3-design.md`, merged), U2 (`2026-12-13-core-v3-and-console-u2-design.md` §4, merged), the Gateways menu (`2026-12-15-console-gateways-menu-design.md`, merged locally), C1 (`2026-12-14-control-plane-c1-design.md`, merged), C2 (`2026-12-14-distribution-c2-design.md`, merged) and C3 (`2026-12-15-managed-rollout-c3-design.md`, on `feat/managed-rollout-c3a`; §5, §7 and §11 are the API this console consumes). The C3a code at 9050e65 was read for the exact routes and shapes (rollouts, halt, promote, policy, publish with `rollout`, rollback); its `/nodes` extension and the `canary` registration were not yet built, so those are specified against the C3 text (§24).
Sources: `docs/IMPLEMENTATION_PLAN.md` U3, U4, §7 (Workstream UI), C1–C3 and the global constraints; `docs/ui/WEB_CONSOLE_DESIGN.md` §6, §7, §8, §9, §10, §11; `docs/ui/DESIGN_SYSTEM.md`; `docs/TECHNICAL_DESIGN.md` §9, §10; `docs/PRD.md` FR-15, FR-17, FR-18, FR-25, FR-27, NFR-08, NFR-11; `docs/ACCEPTANCE_MATRIX.md`; `apps/web-console/src` and `python/local-console/src` as on `main` at 2b80e4f.

## 1. Purpose and scope

Make the console usable against the managed control plane: sign in as an administrator with the organisation's IdP, pick a deployment set, edit its shared draft, validate it, review the diff, publish it, watch the rollout and the node convergence honestly, halt, force-promote, roll back, set the rollout policy, and read the audit trail. The server stays the authority for every permission and every state; the console only shows and asks.

**In scope (U3-managed, "U3m").**
- A new browser-facing server, the managed console server (a backend-for-frontend, §5), that performs the OIDC sign-in, holds the tokens, sets the cookie and forwards a fixed allow-list of control-plane calls with the user's own token.
- The managed mode of the existing SPA: sign-in and session lifecycle, deployment-set context, role-aware controls, the draft/validate/diff/publish flow, revisions and rollback, rollouts, the set policy, a per-set node convergence panel, the audit view, and the error, empty, loading and stale states of all of them.
- Tests, real screenshots and browser evidence for the above (§18).

**Not in U3m, and where it goes.**

| Item | Owner |
|---|---|
| Fleet-wide node inventory (all sets), node telemetry, freshness graphs, source provenance, Kubernetes resources (read-only views) | U4 (IP U4; C3 §21) |
| Node registry editor (register, delete, `canary` flag), role-assignment editor, epoch fence button, deployment-set deletion | Deferred (D15); optional follow-on U3m-d, or U4 |
| Explain against a managed draft | Deferred (D16); needs a control-plane endpoint that does not exist |
| Environments, promotion artifacts, approval hashes | E7 |
| Control-plane secret bundles, credential screens | E2 |
| Metric-based canary verdicts, percentage waves | Later (C3 §21) |
| Live traffic and the traffic card in managed mode | U4 (telemetry) |
| Node-side offline restart and staleness behaviour (C3b) | C3b; U3m only displays `max_stale_seconds` and `stale_after` |
| Load-balancer, HA of the console server or the control plane, session store shared between replicas | E9 |
| Local-mode behaviour | Unchanged. `zaaf-console` (local) keeps its own contract; U3m must not alter a local test |

## 2. What exists, and what is missing

- **Local console (merged).** `apps/web-console` is a React 19/TypeScript SPA. In local mode it talks to `zaaf-console` (`python/local-console`), a loopback-only, single-user server with a password login, an in-memory session, a `HttpOnly; SameSite=Strict` cookie, an `X-ZAAF-Console: 1` CSRF header and a Host/Origin allow-list. The SPA holds one draft (`DraftProvider`, `LocalSyncProvider` autosave with `If-Match`, conflict banner) and reaches the backend through the `ConsoleApi` interface, which `guardSession` wraps. Apply, Runtime, History, Activity and Traffic are local-mode features built on gatewayd's admin socket.
- **Control plane (C1 and C2 merged, C3a in progress).** `gateway_control` is an API with **Bearer tokens only**: no cookies, no CORS, `OPTIONS` is 405, every error is `application/problem+json` with `code` and `request_id`. It has one shared draft per deployment set (`ETag` = draft version), validation bound to the content hash and the `gatewayd` version, publish with `If-Match` on the generation and the reviewed `draft_version`, immutable gapless revisions, an audit log, RBAC `viewer < editor < publisher < admin` per set or global, and (C2) nodes with desired and active revisions. C3 adds a rollout per publish (canary cohort, soak, automatic promotion, halt, blocked, forced promotion), rollback as a new generation, the set policy (`canary_soak_seconds`, `max_stale_seconds`) and an extended `/nodes`.
- **Missing, and the reason for this spec.** No browser can call the control plane today: C1 explicitly leaves "an OIDC login flow for browsers (the console obtains tokens in U3-managed)" out. The plan's U3 text asks for admin auth/RBAC/CSRF, audit and a cookie policy, with no admin token in `localStorage` and no raw secret in tables or logs. Those are properties of a browser-facing server, which does not exist yet.

## 3. How the console reaches the managed control plane

| Option | What it is | For | Against |
|---|---|---|---|
| **A. Separate managed console server (BFF)** | A new Python service serves the built SPA on one origin, runs the OIDC code flow with PKCE, keeps tokens server-side, sets a `__Host-` cookie, enforces CSRF, and forwards an allow-list of calls to the control plane with `Authorization: Bearer <the user's access token>`. | Tokens never reach JavaScript (satisfies "no token in localStorage" in the strong sense). C1 stays Bearer-only and reviewed. The control plane sees the real user, so RBAC and audit actors are exact. The browser attack surface is outside the process that holds the database and runs `gatewayd`. Same-origin: no CORS. Reuses the sessions, problems and security-header patterns of `python/local-console`. | One more service to deploy, configure and secure. In-memory sessions are single-instance. |
| B. Control plane serves the SPA and cookies | Add cookie sessions, an OIDC client, CSRF and static files to `gateway_control`. | One fewer service. | Reverses C1's "no cookies, no CORS, Bearer only" rule after its security review. Puts a browser session surface in the process with the DB pool and the `gatewayd` runner. Two auth schemes on one API double the test matrix. |
| C. SPA talks to the control plane directly (PKCE in the browser) | The SPA keeps the access token in memory and calls the API. | No new service. | The token lives in JavaScript: any XSS (including node-reported text) steals an admin token. The control plane has no CORS and `OPTIONS` is 405, so it needs either a CORS change or a same-origin reverse proxy. Silent refresh needs a refresh token or an iframe in the browser. It meets the letter of "not in localStorage" but not its purpose. |
| D. Proxy through the local console backend | Make `zaaf-console` forward to a remote control plane. | Reuses the local server. | `zaaf-console` is loopback-only, single-user, password-based and holds write access to the live gateway file and the admin socket. Turning it into a remotely reachable OIDC proxy mixes two security models and widens the blast radius of a local tool. |

**Recommendation: A** (D1, OWNER DECISION). Deployment shape: browsers reach only the managed console server (behind the operator's TLS terminator or with its own TLS); the console server reaches the control plane over HTTPS on an internal network; the control plane is not exposed to browsers.

## 4. Decisions

| # | Question | Decision | Rejected alternatives and why |
|---|---|---|---|
| D1 **OWNER DECISION** | How the browser reaches the control plane | New service `python/managed-console` (package `zaaf_console_managed`, command `zaaf-console-managed`): a backend-for-frontend that serves the SPA and forwards an allow-list (§5). | B, C, D of §3. Posture trade-off: one more deployable in exchange for tokens out of JavaScript and an untouched C1. |
| D2 **OWNER DECISION** | Sign-in method | OIDC authorization code with PKCE (S256) at the same IdP the control plane trusts, performed by the console server; confidential client with a `client_secret_file` when the IdP supports it, public client with PKCE otherwise. The access token (a JWT with `aud` containing the control plane's `oidc.audience`) goes to the control plane; the ID token is used only at sign-in and logout. No local passwords, no second user store. | Local password login (second identity system, no role mapping, contradicts C1's "no authorization server"). Device flow (poor browser UX). Opaque access tokens (the control plane verifies JWTs only). |
| D3 | Session model | Server-side, in memory, keyed by a 256-bit random id: 8 hours absolute, 30 minutes idle (same numbers as local U3), at most 1000 sessions (oldest idle evicted, then 503 `too_many_sessions`). Refresh tokens stay in the session; the access token is refreshed 60 s before `exp` with a per-session single-flight; the IdP rejecting the refresh token, or there being none once the access token has expired, ends the session with 401 `session_expired`; an unreachable IdP does not (§5.3, §6.4). The idle timer restarts on the user's own calls only: the SPA's background pollers send `X-ZAAF-Poll: 1` on their GETs and those (including `GET /api/auth/session`) do not restart it, nor does a 503 `idp_unavailable` or a wrong CSRF token. `idle_expires_at` therefore moves only with the user's own calls; for those it always shows a full window, so the SPA must not present it as a countdown. Restart signs everyone out. Single instance. | Encrypted cookie sessions (tokens in the browser, hard revocation, key management). Database sessions (the console server then needs a database; it has none and should not). HA is E9. |
| D4 | Cookie and CSRF policy | `__Host-zaaf_session`: `HttpOnly; Secure; SameSite=Strict; Path=/`, no `Domain`; `Secure` follows `public_origin` being `https` (a loopback `http` development origin uses the name `zaaf_session` without the prefix). Mutations (every non-`GET` request) need all of: `X-ZAAF-Console: 1`, `X-CSRF-Token` equal (constant time) to the per-session token returned by `GET /api/auth/session`, `Origin` exactly equal to `public_origin`, and `Sec-Fetch-Site` not `cross-site` when sent. `Host` must equal the `public_origin` host. | Header-only CSRF (what local U3 does; fine for loopback, thin for a remote multi-user server). Double-submit cookie (a second cookie to manage; a synchronizer token is simpler with server sessions). |
| D5 **OWNER DECISION** | Re-authentication for dangerous actions | Step-up at the IdP (`prompt=login`, `max_age=0`, the returned `auth_time` must be at most 60 s old and `sub` must equal the session's) for: forced promotion, publish with `rollout.mode = immediate`, rollback, and a policy update. The console server refuses these with 403 `step_up_required` unless the session was authenticated or stepped up within 10 minutes (sign-in counts only when the identity provider reports an `auth_time` at most 60 s old, at most 30 s ahead of the console clock and not earlier than 30 s before the sign-in request started (`auth_time >= created_at - 30`), so a sign-in that merely reuses a single sign-on session does not count and the first dangerous action asks for a step-up; decided 2026-12-24). Configurable (`step_up.enabled`, `window_seconds`); turning it off is documented as a lowered posture. | Typed confirmation only (does not stop a hijacked or unattended session). No extra check (parity with plain publish, but forced promotion and rollback are the actions that bypass the canary). Note: it protects the cookie path only; someone holding the access token can call the control plane directly (§17). |
| D6 | Shape of the forwarded API | A fixed allow-list of routes (§5.3) mapping to control-plane paths, with validated path and query parameters, the browser's `If-Match` and JSON body passed through, the control plane's status, `ETag` and problem body returned, and the browser's own `Cookie`, `Authorization` and `Host` never forwarded. The console server has no domain logic, no database and no credential of its own: it can do nothing the signed-in user's token cannot. Paths are `/api/managed/...`, not an emulation of local `/api/console/...`. | A generic reverse proxy (any control-plane path would become reachable with the cookie). Aggregating endpoints in the server (domain logic that drifts from C1 and C3). Emulating `/api/console/*` (the local contract encodes file and socket concepts that do not exist here). |
| D7 | Deployment-set context in the UI | The URL carries the set: `/sets/<name>/...` is the router `basename`, so every existing link helper in `src/paths.ts` works unchanged; `/` (no set) is the Deployment sets page. Names are `^[a-z0-9][a-z0-9-]{0,62}$`, immutable and URL-safe; the SPA resolves the id from `GET /deployment-sets`. Switching sets is a full navigation (after the unsaved-changes guard), which also resets the draft state. | A route param on every route (touches every `Link` and test). A `?set=` query (lost by `Link`). A set held in the server session (two tabs fight; no deep links, which FR-58 requires). |
| D8 **OWNER DECISION** | What a viewer sees | The route, upstream, policy and listener editors need `editor`. A viewer sees them as disabled navigation entries with the reason "Requires editor role", and reads the configuration through the **Revisions** tab: any revision's structured, read-only summary and JSON. A direct link to an editor shows a permission notice, not an empty or broken form. | Read-only variants of every editor page (a read-only mode in four editor families that do not have one today; large, and U4 may need it for Kubernetes sources anyway). Giving viewers the draft (the control plane forbids it: `GET draft` needs `editor`). |
| D9 | Reusing the editors | A managed adapter implements the four draft calls the sync uses (`getDraft`, `putDraft`, `validate`, `explain`; the last always refuses) over the selected set, so `DraftProvider`, `LocalSyncProvider` (debounced save, 412 conflict banner, validation tied to a version), the editors and Overview are reused. The provider changes in two ways, both type or opt-in only (see §24): its `api` prop is typed as those four calls (`DraftSyncApi`, a `Pick` of `ConsoleApi`) instead of the whole `ConsoleApi`, and it takes one optional prop, `initialServerJson`. Apply, runtime, history, activity, traffic and explain are not part of the managed adapter; a separate `ManagedApi` carries sets, revisions, rollouts, policy, nodes, audit and publish. | A second draft implementation (two sources of truth for editing). |
| D10 | Where the diff is computed | In the browser, between the draft document and the document of the current revision (`GET revisions/{generation}`), with a TypeScript pointer-level diff whose semantics (arrays by index, `add`/`remove`/`replace`) match `python/local-console/src/zaaf_console/diff.py`, proved by shared golden fixtures. | A server diff in the console server (domain logic, a second place to keep in step, and the diff would not be of exactly the two documents the user is looking at). |
| D11 | What may be shown as success | Success is a derived state computed from the control plane's own data (§10), never from a response to the click. "Active" appears only when the set's newest rollout is `promoted`, every registered node is connected, and every node's `active` equals the target `(epoch, generation, content_sha256)` with no NACK. A 201 from publish is shown as "Published as generation N, waiting for nodes". | Using C3's `converged` alone (it ignores `connected`; a vanished node would read as converged). Treating `promoted` as active (it only means every node was told). |
| D12 **OWNER DECISION** | Exposing canary bypasses | Both controls exist in the UI, for admin only: "Skip canary" on publish (the server requires admin) and "Force promote". Both sit behind a typed confirmation of the set name, the D5 step-up, and a visible warning that the canary is a safety net against mistakes, not a security boundary (C3 §13). Non-admins see them disabled with the reason. | Not exposing them (the API still allows them; operators would use curl without any of these guards). Exposing them to publishers (the server refuses). |
| D13 | Rollback in the UI | An action on a revision in the Revisions tab (admin only: the control plane requires the admin role of the set, owner decision 2026-12-16). The dialog states "publishes a new generation N+1 with the content of generation g and sends it to every node at once; nothing is undone or reused". The optional `reset_draft` is an unchecked box. Separately, "Use as draft" (editor) copies a revision's document into the draft with the normal `PUT` and `If-Match`. The 422 `revision_invalid` errors, `validator_busy` and `no_changes` are shown as what they are. | A "rollback to previous" button (hides which content it republishes). Defaulting `reset_draft` on (it overwrites someone's draft). |
| D14 | How fresh data arrives | Polling, no push: the open rollout every 5 s, nodes and set summary every 10 s, revisions and audit on open and on demand, all paused while the tab is hidden, stopped on 401, backed off (×2 up to 60 s) on failure, every poll sending `X-ZAAF-Poll: 1` (user-initiated calls never do; the server then does not count a poll as activity, so a visible tab cannot keep a session past its 30 minute idle limit, D3), with a visible "Updated N s ago" and a stale marker (§14). 5 s matches the distributor's gate evaluation. | SSE or WebSocket (the control plane has neither; WEB_CONSOLE_DESIGN allows SSE "when an event source exists"). |
| D15 **OWNER DECISION** | What "managed administration" includes | In: create a deployment set (global admin), the rollout policy (admin), the "My access" panel (read-only, from `/me`). Out and deferred: the node registry (register, delete, `canary` flag; global admin per C2 OD1), role assignments, epoch fence, set deletion. The node panel shows the `canary` flag read-only. | Including the node registry and roles now (larger scope, two more sensitive write surfaces, and they overlap U4's fleet view). The cost of deferral is that setting a canary node needs the API until U3m-d or U4; the runbook documents the call. |
| D16 **OWNER DECISION** | Explain in managed mode | Not provided. The Explain page and the Explain entry in the editors show "Explain is not available for managed deployment sets yet" and the capability `explain` is false. | Run `gatewayd explain` in the console server (it has no binary and should not). Add `POST …/draft/explain` to the control plane in this work (a C1 change outside U3m; a small follow-up task that reuses the validator runner). FR-25's "validate/explain" is met for managed mode by validate only until that task exists. |
| D17 | Node view scope | A per-set panel on the Gateways › API Gateway page and inside the rollout detail: summary, generations histogram, per-node convergence, last result, `canary`/cohort, `stale_after`. Fleet-wide inventory across sets, telemetry and provenance are U4. | Building the fleet view now (C3 §21 and IP U4 assign it to U4). |
| D18 | Browser hardening | The console server sets a strict CSP (§17.2) and verifies in Playwright that the production build raises no violation. | No CSP (the local console has none; acceptable on loopback, not for a remote admin surface). |
| D19 | Mode discovery | Unauthenticated `GET /api/auth/session` answers 401 `unauthenticated` with the extra fields `mode: "managed"` and `login_url`. The SPA switches to the managed root when it sees them; a local server answers without them, and no endpoint is added to the local console. | A new `/api/auth/mode` endpoint (needs a change in the local server and a 404 convention). |
| D20 | Public origin and TLS | `public_origin` is configured and must be `https` unless the host is loopback. A non-loopback `listen.address` needs `tls_cert_file` and `tls_key_file`, else exit 2 (the C1 rule). A loopback listener behind a TLS-terminating proxy is valid; cookies and CSRF follow `public_origin`, not the listener. | Trusting `X-Forwarded-Proto`/`Host` (spoofable; configuration is explicit). |
| D21 | Untrusted text and secrets | Every string that originates outside the signed-in user is rendered as text only (§17.4). Values under keys that look secret are masked in the diff and revision viewers, except a boolean (such as CORS `allow_credentials`) and the two choices of a rate limit's `key` (`client_ip`, `jwt_subject`), which are not secrets and which a reviewer has to read. | Rendering node messages as Markdown or links. |
| D22 | Evidence | Real screenshots and run logs go to `docs/evidence/console-u3-managed/` (new), never into `docs/ui/concepts/`; a README there lists each file with the command, commit and date that produced it. | Mixing with concept PNGs (the plan forbids it). |
| D23 | Delivery | Three plans and PRs, U3m-a, U3m-b, U3m-c (§21), each independently testable, plus an unscheduled U3m-d. | One plan (a new service, a new SPA mode and the dangerous operations in one review is too large; local U3 already needed U3a/U3b/U3c). |

## 5. Architecture

```text
Browser (SPA, same origin)
   │  HTTPS, cookie __Host-zaaf_session, X-CSRF-Token
   ▼
zaaf-console-managed  (python/managed-console)           ┌── IdP (OIDC discovery, authorize, token, JWKS)
   │  sessions + tokens in memory, allow-list forwarder   │
   │  HTTPS, Authorization: Bearer <user's access token>  │
   ▼                                                       │
gateway_control (python/control-plane)  ── verifies the same token against the same IdP
   │
   └─ PostgreSQL, distributor, gatewayd validator (none of which the console server touches)
```

### 5.1 The managed console server

Package `zaaf_console_managed` under `python/managed-console` (Python ≥ 3.12, FastAPI/uvicorn, `httpx2`, `PyJWT`, `cryptography`; dependencies hash-pinned in `requirements.lock` with the same `--require-hashes --only-binary=:all:` install as the other two Python projects). No database, no `gatewayd`, no filesystem writes (the process can run read-only). Modules: `app`, `settings`, `oidc` (discovery, authorize URL, code exchange, ID token and JWKS checks, refresh, end-session), `sessions`, `security` (Host/Origin/CSRF/headers), `forward` (the allow-list and header rules), `problems`, `logs`, `static` (SPA with a fallback for `/` and `/sets/*`, never for `/api/*` or `/auth/*`).

Command `zaaf-console-managed serve --config FILE`. The JSON config is read once; unknown keys are rejected (exit 2). Exit codes mirror `gateway-control`: 0 ok, 2 invalid config or arguments, 3 an unusable file, certificate or static directory.

| Key | Meaning |
|---|---|
| `listen.address` | Default `127.0.0.1:8480`; non-loopback needs `listen.tls_cert_file` and `listen.tls_key_file` |
| `public_origin` | Required; the origin users type; `https` unless loopback; the only accepted `Origin` and `Host` |
| `control_plane.url` | Required; `https` unless loopback; the only upstream the server will ever call; `control_plane.ca_file` optional |
| `oidc.issuer`, `oidc.client_id`, `oidc.client_secret_file` (optional, mode 0600/0400), `oidc.scopes` (default `["openid"]`, plus whatever the IdP needs to put the control plane's audience and a refresh token in the access token), `oidc.extra_authorize_params` (for example an `audience` parameter), `oidc.ca_file`, `oidc.algorithms` | As C1's `oidc.*`; the issuer must equal the control plane's `oidc.issuer` |
| `session.absolute_seconds` (28800), `session.idle_seconds` (1800), `session.max_sessions` (1000) | D3 |
| `step_up.enabled` (true), `step_up.window_seconds` (600) | D5 |
| `static_dir` | The built SPA (`apps/web-console/dist` by default) |

Health, unauthenticated: `GET /health/live`, `GET /health/ready` (503 with `reasons[]` from `idp_unavailable` and `control_plane_unreachable`).

### 5.2 Browser-facing endpoints

| Endpoint | Behaviour |
|---|---|
| `GET /auth/login?return=PATH` | Creates the login state (random `state`, `nonce`, PKCE verifier; single use, 10 minute TTL, held server-side) and a `__Host-zaaf_login` cookie (`HttpOnly; Secure; SameSite=Lax`, 10 minutes) that binds it to this browser (login CSRF), then 302 to the IdP. Rate limited per client address (the TCP peer; an IPv6 client is its /64) with a token bucket of 20 and 30 a minute: a refused start creates nothing and is a 429 `console_busy` with `Retry-After`; without it a flood would evict genuine pending logins from the 1000-entry store. `return` must be a same-origin absolute path beginning with a single `/` (no `//`, no scheme, no backslash, at most 512 characters, no control characters), else it is ignored. |
| `GET /auth/callback` | Needs the login cookie and an unused `state`; exchanges the code (PKCE, client authentication if configured); verifies the ID token (signature from the IdP's JWKS, `iss`, `aud` = `client_id`, `azp` if several audiences, `nonce`, `exp`, `iat`, `sub`, 30 s skew); rejects an `iss` callback parameter that differs from the issuer. Creates a new session (never reuses a previous id), sets the session cookie, clears the login cookie, 302 to the return path. Any failure is a 302 to `/signin?error=<fixed code>`; IdP text is never echoed. The 302 target is the static SPA, which needs no cookie; the SPA then calls the API from a same-site context, so the `Strict` cookie is sent (a `Strict` cookie is not sent on the cross-site top-level hop that carries the IdP redirect, which is why the callback itself relies on the `Lax` login cookie). |
| `GET /api/auth/session` | Signed in: `{subject, display, csrf_token, expires_at, idle_expires_at, step_up_until}`. `display` is the ID token's `preferred_username` or `email` or `sub`, treated as untrusted text. No token is ever returned. `step_up_until` is the time of the last step-up plus `step_up.window_seconds` (600 by default), the SPA reads it once at load to decide whether a dangerous action asks for a step-up first, and the console server enforces the same clock. A sign-in sets that time only when the identity provider reports a recent `auth_time` (decision 26); otherwise it lies in the past and the first dangerous action asks for a step-up. When `step_up.enabled` is false it is the end of the session, so the SPA never asks for a step-up the server would not. Signed out: 401 `unauthenticated` with `mode: "managed"`, `login_url` (D19). |
| `POST /api/auth/logout` | Deletes the session, clears the cookie, returns `{logout_url}`: the IdP's `end_session_endpoint` with `id_token_hint` and `post_logout_redirect_uri` when the IdP advertises it, else `null`. The SPA navigates to it. Idempotent. |
| `GET /auth/step-up?return=PATH` | Like login with `prompt=login&max_age=0`; the callback accepts it only for a session whose `sub` matches and an `auth_time` within 60 s, then records the time of the step-up. The result is a 302 back to the return path with `?stepup=ok` or `?stepup=<code>` (`step_up_failed`, `idp_unavailable`, `login_cancelled`, `access_denied`), which the SPA shows as a fixed sentence and then removes from the address; a mismatch leaves the session unchanged. An unknown or expired `state` goes to `/signin?error=state_invalid`. |
| `/api/managed/...` | The allow-list of §5.3. |

### 5.3 Forwarding allow-list

The table lists the entire browser-reachable surface; anything else is 404 (not forwarded). Path parameters are validated before use (UUID for set and rollout ids, positive integers up to 2^63−1 for generations, the control plane's own patterns for node ids and filters), so a request cannot reach another control-plane path. Query strings are rebuilt from the permitted parameters only.

| Browser path (under `/api/managed`) | Control plane path (`/api/v1/…`) | Method | Needs | Phase |
|---|---|---|---|---|
| `/me` | `/me` | GET | any role | a |
| `/sets` | `/deployment-sets` | GET | viewer | a |
| `/sets` | `/deployment-sets` | POST | global admin | b |
| `/sets/{id}` | `/deployment-sets/{id}` | GET | viewer | a |
| `/sets/{id}/revisions`, `/sets/{id}/revisions/{generation}` | same under `/deployment-sets/{id}` | GET | viewer | a |
| `/sets/{id}/rollouts`, `/sets/{id}/rollouts/{rollout_id}` | same | GET | viewer | a |
| `/sets/{id}/policy` | `/deployment-sets/{id}/policy` | GET | viewer | a |
| `/sets/{id}/nodes` | `/deployment-sets/{id}/nodes` | GET | viewer | a |
| `/audit` | `/audit` | GET | viewer | a |
| `/sets/{id}/draft` | `/deployment-sets/{id}/draft` | GET, PUT | editor | b |
| `/sets/{id}/draft/validate` | `…/draft/validate` | POST | editor | b |
| `/sets/{id}/publish` | `…/publish` | POST | publisher; `rollout.mode = immediate` needs admin and step-up | b, c |
| `/sets/{id}/rollback` | `…/rollback` | POST | admin; step-up | c |
| `/sets/{id}/rollouts/{rollout_id}/halt` | `…/halt` | POST | publisher | c |
| `/sets/{id}/rollouts/{rollout_id}/promote` | `…/promote` | POST | admin; step-up | c |
| `/sets/{id}/policy` | `…/policy` | PUT | admin; step-up | c |

Rules for every forwarded call:
- The server adds `Authorization: Bearer <access token>` (refreshing first if needed) and forwards only `If-Match`, `Content-Type: application/json` and `Accept`. It returns the control plane's status, body and the headers `ETag`, `Retry-After` and `Content-Type`; it drops `Location`, `Set-Cookie`, `WWW-Authenticate` and everything else. The control plane's own `X-Request-ID` is preserved in the problem body's `request_id`; the console server adds `X-Console-Request-ID` and logs both.
- Request body at most 4 MiB (the control plane's cap), fully received within 30 s (else 408; the read holds one of the session's six slots), and `Content-Type` must be JSON; a publish, halt or promote body of the wrong shape is refused with 422 `request_invalid` and a repeated key with 400; response at most 8 MiB; control-plane timeouts 10 s for reads, 20 s for validate, publish and rollback (the control plane's own limits are 5 s validator, 5 s lock, 10 s statement).
- Concurrency: at most 6 in-flight control-plane calls per session and 64 in total, else 429 `console_busy` with `Retry-After`.
- A control-plane 401 (`authentication_required`, `invalid_token`) triggers one refresh and one retry of a GET; a mutation is never retried automatically. If it persists the session ends (401 `session_expired`). A control-plane 403 never ends the session. When the IdP is unreachable at refresh time, reads keep working until the access token expires; after that, and for a 401 whose refresh cannot reach the IdP, the console answers 503 `idp_unavailable` with `Retry-After: 5` and the session is NOT ended (refresh token and held draft survive). The session ends only on the IdP rejecting the refresh token, a missing refresh token, or the idle (30 min) and absolute (8 h) limits. List `limit` is 1..200, except `GET …/nodes`: 1..500 (default 100).
- Console-server problems use the control plane's Problem Details shape. Codes: `unauthenticated`, `session_expired`, `csrf_invalid`, `forbidden_origin`, `forbidden_host`, `step_up_required`, `control_plane_unreachable` (502), `control_plane_timeout` (504), `control_plane_bad_response` (502), `idp_unavailable` (503), `console_busy` (429), `too_many_sessions` (503), `not_found`, `request_invalid` (400; 408 when the request body does not arrive within 30 s; 413 and 415 for its size and type). At sign-in the same codes arrive as `/signin?error=` values: `state_invalid`, `idp_unavailable`, `login_cancelled`, `access_denied`, `login_failed`, `too_many_sessions`.

### 5.4 SPA structure

- `src/managed/`: `ManagedRoot` (mode discovery, sign-in page, session lifecycle, guard that ends the session only on a console-server 401, and treats 503 `idp_unavailable` as "retry", never as signed out), `ManagedApi` and `createManagedHttpApi` (typed calls, `AbortController` deadlines, `ETag` handling, the problem-code map), `ManagedSessionContext` (`subject`, `display`, roles from `/me`, selected set and its role, `canAtLeast(role)`), `useFleetState` (§10), polling hooks (§14).
- `src/pages/managed/`: Deployment sets, Configuration (tabs Review & publish, Revisions, Rollouts, Policy), rollout detail, Gateways › API Gateway managed variant with the node panel, Activity (audit), Settings › My access.
- `src/i18n/managed.ts` and `src/managed/managedErrors.ts`, merged into `strings` (precedent: `gatewaysMenu.ts`).
- Existing files change additively: `ConsoleContext.mode` becomes `'local' | 'managed'` and `source` gains `'control_plane'`; `ConsoleRole` becomes a union of the four roles and `administrator`; `routes.tsx` and `nav.ts` choose managed elements through `useManagedSession()` (null in local and example mode, the `useLocalSession` pattern); `main.tsx` derives the router `basename` from `/sets/<name>`. Local and example mode keep passing their present tests unchanged.

## 6. Sign-in and session model

1. **Signed out.** The SPA loads, calls `GET /api/auth/session`, gets 401 with `mode: "managed"`, and shows a sign-in page (not an automatic redirect, so errors can be shown and redirect loops cannot happen): "Sign in with your organisation account". The button is a link to `login_url` with `return` set to the current path.
2. **Callback** as §5.2. The SPA loads, fetches the session, then `GET /api/managed/me` and `GET /api/managed/sets`.
3. **Roles.** The effective role on a set is the `set_roles[]` entry from `/me` for that set (the control plane already folds the global role, claim mappings and overrides into it). `/me` is refetched on a 403, on window focus after 5 minutes and when the user presses "Refresh my access". A signed-in user with no role anywhere gets an empty set list and a plain message: "Your account has no access to any deployment set. Ask an administrator to grant a role in your identity provider." (`GET /audit` answers 403 `forbidden` for such a user, which the SPA treats as no access, not as an error; §20).
4. **Expiry.** The idle timer is server-side; the SPA shows no countdown but handles 401 `session_expired` by keeping the loaded page, unsaved draft and open dialogs mounted behind a "Your session ended. Sign in again" panel, exactly as local U2/U3 do (`heldUnsaved`); after sign-in the autosave replays with the same `If-Match`, and a 412 then shows the conflict banner. A step-up redirect loses only the open dialog.
5. **Sign-out.** `POST /api/auth/logout`, then the IdP logout URL if given. An unsaved-changes dialog precedes it as today.
6. **IdP or control-plane outage.** `idp_unavailable` at sign-in or refresh: "Your identity provider is not reachable. You stay signed in until your access expires." (reads and the open session keep working until the access token's lifetime ends; then the console answers 503 `idp_unavailable` with `Retry-After: 5` and the session stays: only the IdP rejecting the refresh token, a missing refresh token, or the idle and absolute limits end it. The SPA guard (§5.4) treats 503 `idp_unavailable` as "retry", never as signed out). `control_plane_unreachable`: §14.

## 7. Roles and the role-aware UI

The server is the only authority: the UI uses the role to pre-disable controls with a reason, never to skip a request the user chose to make, and always shows the server's refusal (`forbidden` with `required_role`) when it differs.

| Capability | viewer | editor | publisher | admin (on the set) | global admin |
|---|---|---|---|---|---|
| Deployment sets list, set summary, revisions and their documents, rollouts and detail, policy (read), nodes, audit (visible sets), `/me` | yes | yes | yes | yes | yes |
| Read the draft; edit, save, validate | no | yes | yes | yes | yes |
| Publish (canary, default) | no | no | yes | yes | yes |
| Halt an open rollout | no | no | yes | yes | yes |
| Publish with "Skip canary" | no | no | no | yes | yes |
| Roll back (new generation; admin since the 2026-12-16 owner decision) | no | no | no | yes | yes |
| Force-promote a rollout | no | no | no | yes | yes |
| Edit the rollout policy | no | no | no | yes | yes |
| Create a deployment set | no | no | no | no | yes |

**Disabled with a reason.** A control the user cannot use is shown, not hidden, whenever the page is otherwise reachable. It uses `aria-disabled="true"` (so it stays focusable) and `aria-describedby` pointing at visible text: "Requires publisher role. Your role on this set: editor." Navigation entries the user's role cannot open (the four editor families for a viewer, D8) are shown disabled with the same pattern. The sidebar never says a section is "planned" when the real reason is permission.

**Identity display.** The header shows `display` (text only) and the role on the selected set. The Settings page shows the same plus all set roles read-only ("My access"); it offers no role editing (D15).

## 8. Console model: set context, navigation and pages

**Set context (D7).** `/` is the Deployment sets page: the existing Gateways table component (name, ID, search, column chooser) with one row per visible set: name, generation, draft version, nodes connected of registered, fleet-state badge (§10), open rollout state. "New" is enabled for a global admin (name field validated against the control plane's pattern) and disabled with a reason otherwise (the Gateways menu's "New is disabled" rule is replaced in managed mode only). A row opens `/sets/<name>/`. Inside a set the header shows a set switcher and the role badge.

**Navigation inside a set.** The same sidebar as local mode with managed states:

| Entry | Managed behaviour |
|---|---|
| Overview | As today, from the draft for editors; for viewers, from the current revision |
| Traffic map | Topology from the draft or revision; the live-traffic card is absent ("Live traffic needs telemetry (U4)") |
| API Routes, Upstreams, Policies, EntryPoints & Listeners | Editors (editor+), disabled with a reason for viewers |
| Explain | Disabled: "Explain is not available for managed deployment sets yet" (D16) |
| Plugins, Reverse Proxy submenus, Event/AI Gateway, Networks | Unchanged (planned or sample) |
| Gateways › API Gateway | This set: "Draft, desired and active" columns (§10), nodes panel (§12), open rollout summary |
| Configuration | Tabs: **Review & publish**, **Revisions**, **Rollouts**, **Policy** (§9, §11) |
| Activity | Audit for this set with a switch to all visible sets (§13) |
| Settings | "My access" (read-only) |

The header's local Apply button and its disabled reasons are replaced in managed mode by **Publish**, which opens Configuration › Review & publish; the Save and Validate badges are the existing ones. "Apply" and "Runtime" wording never appears in managed mode: there is no apply; a publish creates a rollout.

## 9. Draft → validate → diff → publish

**Draft.** On entering a set an editor loads `GET draft` (version, document, `content_sha256`, `updated_by`, `updated_at`, `validation`). A set with `document: null` shows an explicit empty state: "This deployment set has no draft yet" with "Start from the example configuration" (loads the bundled example into the editor; the first autosave is `PUT` with `If-Match: "0"`). Autosave, the conflict banner and "reload server draft / overwrite" are the existing `LocalSyncProvider` behaviours; the banner adds who changed it and when (`updated_by`, `updated_at`). `base` for Reset is the current revision's document, or the bundled example before the first publish.

**Validate.** `POST …/draft/validate` (editor) returns `{draft_version, content_sha256, valid, validation_scope: "static", errors[], checked_at}`. A result counts for the draft shown only when its `content_sha256` equals the draft's (content hash, not version; restoring identical content keeps it). Pointers map to fields through the existing U2 mapping. The badge says "Static check by the control plane's gatewayd (does not see certificate, CA or plugin files on nodes; a node can still refuse it)". After a control-plane `gatewayd` upgrade the stored result no longer applies and the badge returns to "Not validated for the running gatewayd".

**Review & publish tab.** On open (and again when the publish dialog opens) the page re-reads, in one burst: the draft, the set summary (current generation), the current revision's document if the generation changed, the policy, and the nodes (to count `canary` registrations). It shows:
- the diff between the current revision and the draft, grouped as in local mode (routes, upstreams, policies, other), before and after per pointer, values masked per D21; for a never-published set, the whole document as additions;
- the validation badge with the first 12 characters of `content_sha256` (copyable) and the draft version;
- the effect of publishing, in plain words: "This publishes generation N+1. K canary node(s) get it first and stay connected for S seconds before every other node gets it." or "No canary node is registered: this goes to every node at once.";
- a **Publish** button.

**Publish is disabled, with the reason, when:** the role is below publisher; the browser draft has unsaved edits or the save state is not "saved"; the draft is empty; the validation is missing, invalid, or not for the current content and running `gatewayd`; the draft's content equals the current revision (`no_changes`, shown as "The draft equals generation N"); the control plane is unreachable. The server re-checks all of it.

**Publish dialog.** States the generation to be created, the diff counts, the rollout effect above, and (c) the admin-only "Skip canary" box. Confirm sends `POST …/publish` with `If-Match: "<generation read at review>"` and `{"draft_version": <reviewed version>}` (plus `rollout.mode` only when "Skip canary" is ticked). The publisher therefore publishes exactly what they reviewed.

**After a 201.** The dialog closes into a result card whose tone is neutral, not success: "Published as generation N. Waiting for nodes." with the rollout state and the live fleet progress (§10, §11). Copy follows `WEB_CONSOLE_DESIGN.md` §6: "Configuration sent. Waiting for gateway confirmation." and, when some nodes lag, "Some gateways are still using the previous revision."

**Conflict and failure handling** (the server's code decides; the page never auto-retries a mutation):

| Response | Meaning | What the user sees |
|---|---|---|
| 412 `version_conflict` on `PUT draft` | Draft changed under the editor | The existing conflict banner (reload server draft or overwrite), with who and when from the returned draft |
| 412 `version_conflict` on publish | The draft changed after review | "The draft changed after you reviewed it. Review again." Re-reads and returns to the review |
| 412 `generation_conflict` | Someone published meanwhile | "A newer revision (generation M) exists. Review the draft against it." Re-reads, shows the new diff base; no overwrite option |
| 428 `precondition_required`, 400 `if_match_invalid` | A client bug | "The console could not state which version you reviewed. Reload the page." plus the request id |
| 409 `not_validated` | The exact content has not passed with the running `gatewayd` | "Validate this draft again." Validation badge reset |
| 409 `no_changes` | Same content as the current revision | "The draft equals generation N. Nothing to publish." |
| 409 `draft_empty` | No document yet | The empty state |
| 403 `forbidden` | Role too low (or stale) | "Requires <required_role>. Your role on this set: <role>." and `/me` is refetched |
| 422 `request_invalid`, `revision_invalid` | Body or content invalid | Pointers mapped to fields (draft) or listed (revision) |
| 413 `document_too_large` | Over 4 MiB | "The configuration is larger than 4 MiB." |
| 502 `gatewayd_failed`, `gatewayd_output_too_large`, 504 `gatewayd_timeout`, 503 `validator_busy`, `set_busy`, `database_timeout`, `database_unavailable` | Server-side trouble | A retryable message; `Retry-After` shown; "Nothing was published" only when the code proves it (a refusal rolls back) |
| No answer, timeout, or 5xx on publish or rollback | **Outcome unknown** | Never "failed". The page re-reads the revisions: if the newest generation is `expected + 1`, was published by this user and carries the reviewed content hash (or, for rollback, `kind: rollback` with the chosen `rollback_of`), it reports "Published as generation N" and continues; if not, "No new generation was created". The control plane has no idempotency key (C1 §7), so a blind retry is not offered |

## 10. Truth model: draft, desired, active

Three things are shown separately, and none is a success badge by itself: **Draft** (this set's draft version and content hash, who saved it), **Desired** (the newest revision and its rollout: target generation, baseline, per-node desired during a canary) and **Active** (what each node reports it runs, `active{epoch, generation, content_sha256}`, with its connection state). The Gateways › API Gateway page shows them as three columns with the sync badge; the node panel (§12) shows the per-node detail; the Deployment sets table shows the derived badge.

**Derived fleet state** (`useFleetState`, a pure function of the control plane's responses and the time of the last successful fetch; first match wins):

| # | State | Condition | Tone and words |
|---|---|---|---|
| 1 | Unknown | The last fetch failed and no earlier data exists | neutral, "Status unavailable" |
| 2 | Unpublished | Generation 0 | neutral, "Nothing published" |
| 3 | Halted | Newest rollout `halted` | danger, "Held: a canary node refused it or a publisher halted it" |
| 4 | Blocked | Newest rollout `blocked` | warning, "Waiting for a node restart (restart-required change)" |
| 5 | Refused (NACK) | Any registered node's `last_result` is `nack` for its desired revision | danger, "Refused by N node(s)" with codes; a NACK whose codes are all temporary (the control plane retries it) is shown as Pending with "retrying" |
| 6 | Incompatible | Any node `compatibility = incompatible` | warning, "N node(s) cannot run this revision" with `missing_capabilities` |
| 7 | No nodes | Registered nodes = 0 | warning, "Published, but no node is registered to run it" |
| 8 | Canary soak | Rollout `canary`, `gate_since` set | info, "Canary gate open since T; promotes after P if it holds" |
| 9 | Canary gate closed | Rollout `canary`, `gate_since` null | warning, "Waiting for N canary node(s) to be connected and on generation G" |
| 10 | Partial | Rollout `promoted`, some but not all registered nodes on the target | warning, "X of Y nodes run generation G" |
| 11 | Pending | Rollout `promoted`, no node on the target yet | info, "Waiting for nodes" |
| 12 | Stale | Rollout `promoted`, every node on the target, but any node not connected (or its `stale_after` passed) | warning, "Last known state; N node(s) not connected since T" |
| 13 | **Active** | Rollout `promoted`, every registered node connected, `active` equal to the target, no NACK | success, "Active on Y of Y nodes (reported by the nodes)" |

Rules: "Active" is the only success state and it carries "(reported by the nodes)" because an ACK is node-asserted (C3 R1). A node counts as connected only as the control plane defines it (`connected` and `last_seen_at` within 90 s). The console's own data age is a separate marker (§14): a stale console view downgrades any state to "as of T". A Conflict is not a fleet state; it is the result of an action (§9) and is never merged into this badge. Colour is never the only signal: every state has text and an icon.

## 11. Rollout, rollback and policy UI

**Rollouts tab.** A table (newest first by target generation, `before` cursor paging with "Load more"): state badge, mode, target generation, baseline, cohort size, created by and at, promoted at, ended at. A row opens `/sets/<name>/configuration/rollouts/<id>` (a link, so it can be shared).

**Rollout detail** (polled every 5 s while open and not terminal; a terminal state is fetched once more at transition then left alone):
- Header: state badge with a one-sentence explanation by state. `canary`: "Canary nodes run generation G. Other nodes still run B." `blocked`: "A canary node needs a restart to take this change." `halted`: "Held. Nothing was reverted: nodes that accepted G keep it, nodes that refused keep what they ran. Publish a fix, or (admin) roll back or force-promote." `promoted`: "Every node was told to run G." `superseded`: "Replaced by a newer publish or rollback."
- Progress strip: Published → Canary soak → Promoted → All nodes active. The last step completes only in the §10 Active state.
- Gate and soak: `gate_since`, `soak_seconds`, `promote_after` as absolute times with "about N minutes". A relative countdown is advisory (computed from the response's `Date` header to absorb clock skew) and is not announced to assistive technology every second; the server decides.
- Cohort table: node, registered, connected, active generation, on target, last result with error code and pointer (message as untrusted text), per C3 §7.3.
- `counts`: on target, on baseline, other, none, of registered nodes, as numbers plus the shared bar chart with its data table.
- `halt_reason`: node, code, pointer; `MANUAL_HALT` is shown as "Halted by a publisher".
- Actions (each an `If-Match` on the rollout `version`, so a stale view gets 412 and a refresh, never an accidental action):
  - **Halt** (publisher; open `canary` or `blocked` rollouts): confirm dialog. 409 `rollout_not_open` re-reads and shows the state it is in.
  - **Force promote** (admin; `canary`, `blocked` or `halted`): D12. Dialog lists the cohort NACK reasons, states that nodes that refused will refuse again, requires typing the set name, needs step-up; the action is audited with `forced: true` (the page links to the audit row).
  Both end in the refreshed rollout and never in a toast claiming success.

**Revisions tab.** Newest first, `before` paging: generation, kind (publish or rollback, with `rollback_of`), published by and at, content hash (12 characters, copyable), `max_stale_seconds` of that revision, draft version. A revision opens a read-only viewer (structured summary of listeners, routes, upstreams, policies, plugins, and the JSON, values masked per D21) and a diff against the current revision. Row actions: **Use as draft** (editor, copies the document into the draft through the normal `PUT`/`If-Match`), **Roll back to this revision…** (publisher, D13), and **Compare with draft**.

**Rollback dialog.** States the new generation, the diff between the current revision and the target content, that it is sent to every node at once with no canary, that the draft is untouched unless "Replace the draft with this revision" is ticked (unchecked by default; when ticked the dialog sends the draft version it holds), and that the server re-validates the old content with the running `gatewayd`. Needs the D5 step-up. On 201 the result card shows the new generation, `rollback_of`, the rollout, and `draft_differs` ("Your draft differs from the rolled-back content"). 422 `revision_invalid` lists the errors and says "This revision no longer passes validation; choose another or fix the draft"; 409 `no_changes` says the revision already equals the current one; 503 `validator_busy` and `set_busy` are retryable.

**Policy tab.** Shows `canary_soak_seconds`, `max_stale_seconds`, version, who and when. Admins edit: soak 0–86 400 s (a number field with unit text and a human duration); staleness limit either "No limit" or 1 800–31 536 000 s with a human duration. Rules shown next to the fields: "Takes effect at the next publish or rollback"; each revision carries the limit it was published with (the Revisions tab shows it); a limit makes a node answer 503 `config_stale` and report not ready after that long without hearing from the control plane; a node without the `managed_staleness` capability is shown incompatible instead of receiving it; the default is no limit. Saving needs the D5 step-up and an `If-Match` on the policy version; 412 re-reads and shows the other change. Viewers see the values read-only.

## 12. Nodes panel (per set)

From `GET …/nodes` (C2 §9 plus C3 §11), loaded page by page (`limit` 100, `after` cursor; the panel says "Showing 100 of N" when it stops). Summary line: registered, connected, converged, refused; the generations histogram (`summary.generations[]`, nulls last) with text; the open rollout's id, state and cohort size. Table, one row per node: node id; connection (Connected, Disconnected since T, Never connected); `canary` tag and cohort membership; active generation (with epoch); desired generation (differs during a canary); a converged mark that also requires connected; last result (ACK or NACK, the generation, time and error codes); compatibility with `missing_capabilities`; runtime version; last seen; certificate expiry date (a warning when expired; never the certificate itself); `stale_after` when present ("estimate; the node's own clock decides"). It is read-only: no register, delete or canary toggle (D15); the empty state says how nodes are registered ("Nodes are registered by a global administrator through the control-plane API; see the managed runbook").

## 13. Audit trail

Activity in managed mode reads `GET /audit` (viewer; newest first by row id, `before` cursor, limit 50): columns time (local, UTC in the title), actor (the token `sub`, or `system:distributor`), role at the time, action (a friendly label map for the C1–C3 actions: `draft.update`, `draft.validate`, `revision.publish`, `revision.rollback`, `rollout.promote`, `rollout.halt`, `deployment_set.create`, `deployment_set.policy_update`, node and role actions; unknown actions shown raw as text), set (name resolved from the sets list), result badge (`ok`, `denied`, `conflict`, `invalid`, `error`) with text, and the request id (copyable, the same id the error cards show). Details are the server's allow-list keys only (generation, rollout id, forced, automatic, error codes, state change, `rollback_of`, policy values) rendered as labelled values; a drawer shows one row. Filters: set (this set or all visible), action, actor, result. It is read-only, has no export, and states that sign-ins and sign-outs are in the identity provider's log, not here (the control plane has no endpoint for them). Generation and rollout ids in details link to the revision and rollout pages.

## 14. Error, empty, loading and stale states

| Surface | Loading | Empty | Error | Stale or disconnected |
|---|---|---|---|---|
| App start | "Loading the console…" with `aria-busy` | n/a | `failed` panel with Try again (never falls back to example mode after the first check) | n/a |
| Sign-in | Redirecting | Sign-in page | Fixed error text by code (`state_invalid`, `idp_unavailable`, `login_cancelled`, `access_denied`, `login_failed`, `too_many_sessions`) | n/a |
| Deployment sets | Skeleton rows | "No deployment set is visible to you…" (§6.3); for a global admin also "Create the first deployment set" | Problem card with request id and Try again | Last list kept, marked "as of T" |
| Draft and editors | Existing | §9 empty state | Existing save-error and conflict states | Save paused while disconnected; edits kept |
| Review & publish | "Checking the current revision…" | "Nothing to publish" (equal to current) | §9 table | Publish disabled: "The control plane is not reachable. Configuration changes are not live." |
| Revisions, Rollouts, Audit | Skeleton | "No revisions yet", "No rollouts yet", "No activity matches" | Problem card, Load more keeps what was loaded | Marked "as of T" |
| Rollout detail | Skeleton | n/a | 404 `rollout_not_found` page with a link back | Marked as of T; actions disabled |
| Nodes panel | Skeleton | "No node is registered for this set" | Problem card | Last data kept, marked |

**Console-view staleness.** Each polled panel shows "Updated N s ago". Two missed polls (or any `control_plane_unreachable`) raises a page-level `role="status"` banner "Status may be out of date. Retrying…" and marks the data "as of T"; it is kept on screen, not cleared, and mutations are disabled until a request succeeds. This is distinct from node staleness (`connected`, `stale_after`), which is data about the nodes. A 401 stops polling and shows the session panel (§6.4).

## 15. Accessibility and responsive rules

The managed pages follow what the rest of the console already enforces (NFR-11, WCAG 2.2 AA target; DESIGN_SYSTEM §4–§5): real tables with `scope`, a caption or region name and a focusable, labelled scroll region at narrow widths; React Aria `Modal`/`Tabs`/`Menu` for dialogs, tabs and menus; focus returns to the trigger on close; the typed-confirmation field has a visible label and the confirm button stays disabled with a described reason until it matches; destructive dialogs focus Cancel first; every status has text and an icon; targets are at least 24 CSS px; focus is always visible; reduced motion removes transitions. Live updates: transitions of a state badge (for example canary soak to promoted, or a node turning NACK) are announced once through a polite `role="status"` region; the polling tick, the "Updated N s ago" text and the soak countdown are not live regions. A poll never moves focus or scroll and rows are keyed by node or generation id. Layouts are verified at 1440, 1024, 768 and 390 px with no horizontal page scroll; the node and cohort tables scroll inside their own labelled region; the rollout detail stacks (header, strip, gate, cohort, counts, actions) in one column below 768 px. Automated axe checks run on every managed page and state in Playwright, plus a manual keyboard, screen-reader, 200 % and 400 % zoom pass recorded in the evidence README.

## 16. Copy and i18n

English only. All strings live in `src/i18n/managed.ts` (merged into `strings`) so a later Indonesian catalogue touches no component; control-plane problem `code` values map to copy in `managedErrors.ts`, an unknown code gets a neutral sentence plus the code and request id, and a server `title` is never relied on. VERBATIM lines reused from the design docs: "No gateway is connected. Configuration changes are not live." (reworded for the control plane as in §9), "Configuration sent. Waiting for gateway confirmation.", "Some gateways are still using the previous revision.". Words: the managed console says Publish, Roll back, Halt, Promote, Rollout, Deployment set, Generation, Node; it does not say Apply, Runtime or Gateway-restart. Numbers use the browser locale; times show local time with UTC in the title.

## 17. Security

### 17.1 Threats and controls

| Threat | Control | Residual |
|---|---|---|
| Admin token theft by XSS | Tokens exist only in the console server's memory; the browser holds an opaque cookie; strict CSP (§17.2); text-only rendering of foreign strings (§17.4) | XSS still acts as the user through the cookie for the session's life; step-up (D5) limits the dangerous actions |
| CSRF on mutations | §D4: `SameSite=Strict`, custom header, session CSRF token, exact `Origin`, `Sec-Fetch-Site`; CORS never enabled; `OPTIONS` refused | None known |
| Login CSRF and session fixation | Single-use `state`, `nonce`, PKCE verifier bound to a `Lax` login cookie; a new session id on every sign-in | None known |
| Open redirect | `return` is a same-origin path allow-list (§5.2); IdP URLs come only from discovery | None known |
| Authorization code or tokens leaking | Callback 302s at once; `Referrer-Policy: no-referrer`; the code, `state`, tokens, cookies and bodies are never logged; no token or secret in any URL the console builds | The code is briefly in the callback URL and so in browser history; single use, short lived |
| Privilege escalation through the console server | It forwards only the user's own token to an allow-list; it holds no service credential; the control plane re-checks every role and audits the user | A compromised console server exposes live sessions' tokens (§22) |
| SSRF | One configured control-plane URL; browser input never selects a host or path outside the allow-list; redirects are not followed | None known |
| Header and path injection | Header allow-lists; CR/LF and control characters rejected; path parameters validated by type before use | None known |
| DNS rebinding, Host spoofing | `Host` and `Origin` compared with `public_origin`; forwarded-host headers are ignored | None known |
| Clickjacking | `frame-ancestors 'none'` and `X-Frame-Options: DENY` | None |
| Resource exhaustion | Body and response caps, per-session and global concurrency caps, session cap, the sign-in rate limit (§5.2), timeouts, uvicorn's connection limit, a soft header size limit, keep-alive timeout and bounded graceful stop (`cli.py`), no unbounded polling (pause when hidden, backoff) | A valid user can still load the control plane within the caps. Slowloris (connections that never finish their headers) is not defended by uvicorn, which has no header timer: the reverse proxy or firewall in front must do it (README). The header size limit is soft (it applies only to a header block still incomplete after a read; a block that arrives whole is served, up to about 60 KB and more): the hard limit belongs to the reverse proxy |
| Role confusion in the UI | Roles only pre-disable; the server's 403 is shown; `/me` refetched on 403 | A stale role shows a wrong disabled state until refetched |
| A compromised canary node influences the console | Node text is untrusted (§17.4); ACKs are labelled node-reported | The console cannot prove a node is honest (C3 R1) |

### 17.2 Headers and CSP

Every response: `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`; `Strict-Transport-Security` when `public_origin` is https; `/api/*`, `/auth/*` and the SPA shell carry `Cache-Control: no-store`; hashed static assets may be cached. CSP on the SPA and the sign-in pages: `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`. Implications to verify, not assume: the Vite build must emit no inline script or style (React sets styles through the CSSOM, which `style-src 'self'` allows); DT Flow loads from installed fonts through `local()` and needs no `font-src` host; charts are inline SVG and CSS. The Playwright suite fails on any CSP violation report.

### 17.3 Secrets

No token, refresh token, client secret, cookie value, authorization code, `state` or request body appears in any log line, response, error card, URL or test artifact. The one exception is by design: `POST /api/auth/logout` returns the logout URL of the IdP with the ID token as `id_token_hint` (§5.2), to that user's own browser, in that response only; the console server's log has the same fields as the control plane's (`ts`, `level`, `event`, `request_id`, `method`, `route` template, `status`, `duration_ms`, `subject`, `set_id`, `code`) and its access log is disabled. The client secret is read from a 0600/0400 file. The native configuration has no secret-valued field, but a plugin's operator-written configuration could embed one (C3 §13), so D21 masks values under keys matching `secret`, `token`, `password`, `passwd`, `api_key`, `apikey`, `key`, `credential`, `authorization` or `private` (case-insensitive, any depth) in the diff, the revision viewer and the audit detail drawer, with a "masked" marker and no reveal control; this is a heuristic and the README says so.

### 17.4 Untrusted text

Strings that did not come from the signed-in user are rendered as React text children in `<span>`/`<code>` only, never as HTML, Markdown or links: node-reported `last_result.errors[].message`, `runtime_version`, `capabilities`, `missing_capabilities`, certificate serial, admin-written node `description`, audit `actor`, `display`, problem `title` and `errors[].message`, and `halt_reason` codes. They are cut at 512 characters with an expander, control and bidirectional-override characters are replaced with U+FFFD, and no node-supplied value is used in a URL, an `href`, an `id` or a CSS value. A pointer from an error becomes a link into an editor only when it is a valid RFC 6901 pointer into `/spec/{listeners|routes|backends|policies}/<index>` that resolves to an existing resource id in the loaded draft, and the link is built with the `paths.ts` helpers (which `encodeURIComponent` the id). Tests include `<img src=x onerror=…>`, `javascript:` strings, very long and RTL strings in every field above.

## 18. Testing

**Console server (`python/managed-console/tests`, pytest).** Unit, with a fake OIDC issuer (the C1 pattern: an HTTPS server on `127.0.0.1` with a runtime test CA, replaceable keys, fetch counters; copied into the package as C1 copied the U2 runner) and a fake control plane (an ASGI app scripted per test): the whole login flow and every tamper (wrong `state`, missing or foreign login cookie, replayed code, wrong `nonce`, `iss`, `aud`, expired ID token, `alg: none`, `iss` callback parameter mismatch); cookie attributes in https and loopback-http modes; session absolute, idle and cap; refresh single-flight, rotation, refresh failure ending the session; CSRF matrix (missing header, wrong token, wrong `Origin`, missing `Origin` on a mutation, `Sec-Fetch-Site: cross-site`, wrong `Host`) on every non-GET route including logout; the allow-list (every route forwards correctly; every other path, method, query parameter, and malformed UUID or integer is refused locally and never reaches the fake); header filtering both ways; body and response caps; timeouts; concurrency caps; control-plane unreachable, slow, 401 with refresh and retry, 5xx and invalid-JSON mappings; step-up (required, accepted, wrong `sub`, stale `auth_time`, window expiry, disabled by config); open-redirect strings; the no-secrets canary (a canary in the access token, refresh token, client secret file, code, cookie and a request body must appear nowhere in logs, responses or problem bodies); security headers and CSP on every response class.
**Console server against the real control plane** (pytest, behind an env flag like the C1 suites): PostgreSQL 17 from `initdb`, the real `gateway_control`, the fake issuer, a real `gatewayd` for validate. A user per role signs in and the full flow runs through the console server: draft PUT with `If-Match`, validate, publish with 201 and 412, 409 and 428 variants, rollouts, halt, promote, rollback, policy, and a per-role matrix of every allow-list route proving the control plane's own 403s are passed through; audit rows carry the user's `sub`, not a service identity.
**SPA (Vitest).** The managed adapter and `ManagedApi` (ETag and `If-Match` handling, problem mapping, 401 versus 403 versus `step_up_required` handling, deadlines, "outcome unknown" reconciliation for publish, rollback, halt and promote); `useFleetState` as a table-driven test over every row of §10, including the rule that Active needs connected nodes and no NACK; role gating over the §7 matrix and the disabled-with-reason text; set basename routing and the unsaved-changes guard on switching; every conflict row of §9; rollout detail for each state with gate open and closed; the Policy form bounds; the diff against golden fixtures shared with `diff.py`; masking; the XSS and long-string cases of §17.4; local and example mode regression (the existing suites unchanged and green).
**Playwright.** Two configurations, both skipped unless their flag is set (the `ZAAF_E2E_APPLY` pattern), each with one worker and a fresh server state:
- `e2e-managed-fake` (`ZAAF_E2E_MANAGED_FAKE=1`, port 8094): the built console, the real console server, the fake issuer and a scripted fake control plane, so every hard-to-produce state is exercised deterministically: canary soak, gate closed, halted with NACK codes, blocked, partial, stale, no nodes, incompatible, 412 and 409 of each kind, outcome unknown, control plane down and back, IdP down, role changes mid-session, session expiry with an unsaved draft. Screenshots at 1440, 1024, 768 and 390 and axe on every state.
- `e2e-managed` (`ZAAF_E2E_MANAGED=1`, port 8095): the real stack: PostgreSQL 17, the real control plane and distributor, a real `gatewayd` for validate, the fake issuer, the console server, and nodes. The nodes are the control plane's gRPC fake nodes (scripted ACK, NACK, disconnect) for the failure paths, and at least one real `gatewayd serve --managed` node (the C2 harness in `tests/integration`) for the happy path. Scenarios: editor edits and validates; a publisher publishes with a canary and sees canary soak, then promotion after a short policy soak, then Active only after the nodes report; a NACKing canary halts the rollout and the console never shows success; force-promote by an admin with step-up; rollback creates a new generation and the old content returns; a publisher cannot skip the canary and the control plane's 403 is shown; a viewer sees read-only data and no editor; two browsers conflict (412) and a publish race (generation conflict); control plane restart and console server restart (signed out, draft preserved server-side); `idp_unavailable`. A 30-minute node outage stays in C3b's nightly test.
**Evidence (D22).** Real screenshots, the Playwright reports and a log of each run (command, commit, date, versions) are saved to `docs/evidence/console-u3-managed/`; concept images stay in `docs/ui/concepts/` and are not cited as evidence. CI definitions for the new suites are added (`.github/workflows/managed-console.yml`, hardened like the others). The recorded evidence is local runs; the spec states nothing about CI results.

## 19. Acceptance rows covered

| Row | Covered by U3m |
|---|---|
| FR-15 | Display and operation of draft, validate, publish, revision list, rollout status and rollback as a new generation (the control plane's behaviour is C1/C3) |
| FR-17 | The console shows each node's active revision and never presents a stale or partial fleet as active (the reporting itself is C2/C3) |
| FR-18 | Admin authentication through the IdP, role-aware UI, audit view; the enforcement is the control plane's |
| FR-25 | The managed share of: browser edit of the draft, validate, diff, conflict, stale, partial and ACK/NACK states, permission denied, no fake publish. Explain for managed sets (D16) and Kubernetes read-only stay open |
| FR-27 | Problem Details rendered with code and request id |
| FR-41 (part) | Scoped RBAC per deployment set visible in the UI; environments are E7 |
| FR-58 (part) | RBAC, deep links, loading, empty, error and stale states for the managed pages; the reverse-proxy menu items remain R8 |
| NFR-08 | No token, cookie, secret or body in console-server logs, responses or artifacts (canary tests) |
| NFR-11 | Automated and manual accessibility evidence for every managed flow released |

`docs/ACCEPTANCE_MATRIX.md` keeps its U3 and U4 mappings; the evidence column is updated when the implementation lands, not by this spec.

## 20. Conflicts with existing documents and code

| # | Conflict | Resolution |
|---|---|---|
| X1 | IP U3 asks for cookie policy and CSRF, while C1 made the control plane Bearer-only with no cookies, no CORS and `OPTIONS` 405, and left the browser login flow to U3-managed | A separate console server owns cookies, CSRF and OIDC; C1 is unchanged (D1, D2) |
| X2 | The local U3 spec (header and §1) says managed publish, rollout and RBAC are "U4 and the C-series"; the plan puts managed administration in U3 and only operational views in U4 | This spec is U3-managed. The local U3 spec's sentence is a stale pointer; it is corrected when this spec is merged (documentation changes below) |
| X3 | IP U3 lists "C1–C3" as managed dependencies | C3b (node cache, offline restart, staleness) is not needed. C1 and C2 are merged; C3a is needed for rollouts, policy and the nodes extension. The C3 spec is not on `main` (it lives on the C3 branches); U3m plans start after C3a merges |
| X4 | IP U4 (node inventory, ACK/NACK, freshness) and C3 §21 ("managed console screens (U3-managed, U4)", "fleet-wide `/nodes` (U4)") overlap | D17: U3m owns the per-set convergence panel inside the rollout and Gateways pages; U4 owns the fleet-wide view, telemetry and provenance |
| X5 | The U3 acceptance line ends "draft→validate→diff→apply→ACK"; managed mode has no apply: publish creates a rollout and ACK is per node and asynchronous | Managed copy says Publish; success is the derived state of §10 (D11). The header's Apply button and `requiresRuntimeApply` strings are not shown in managed mode |
| X6 | WEB_CONSOLE_DESIGN §8 plans a single `/api/console/*` contract (context, draft, validate, explain, diff, apply) and says managed mode uses "an adapter that is consistent" | The adapter is at the TypeScript `ConsoleApi` level (D9), not at HTTP; the managed HTTP surface is `/api/managed/*` (D6). WEB_CONSOLE_DESIGN §8 gets a note |
| X7 | TD §9 and WEB_CONSOLE_DESIGN §9: a network-reachable console needs HTTPS, authentication, roles, audit and CSRF; `zaaf-console` accepts only `127.0.0.1` | The local server is not extended; the new server implements the remote profile (D1, D20) |
| X8 | TD §10 describes `/v1/sets/{set_id}/drafts`, many drafts, publish 202 with `rollout_id`; C1 and C3 built one draft per set under `/api/v1/deployment-sets`, publish 201 with the revision and rollout | The console follows the built API (C1 §13 and C3 K7 already resolved this); TD §10 is reworded by C3 |
| X9 | `ConsoleContext.mode` is `'local'`, `source` is `'file'`, and `ConsoleRole` is `'administrator'` ("C1 will supply real roles through the same field") in `src/api/types.ts` and `src/local/session.ts` | Additive type changes (§5.4); local tests stay green |
| X10 | The Gateways menu design disables "New" because "a gateway is a running `zaaf-gatewayd`" and shows one row | In managed mode a row is a deployment set and "New" creates one for a global admin; local mode is unchanged |
| X11 | The Settings entry is planned with "Administrator identity, roles, certificates and preferences" | Managed Settings shows "My access" only; role editing and certificates are deferred (D15) |
| X12 | PRD FR-25 expects validate and explain; the control plane has no explain endpoint and C1 did not plan one | D16: not provided in U3m; a control-plane follow-up task is recorded as a risk and a documented gap |
| X13 | C1 §8 lists no `GET /deployment-sets/{id}`; the C3a code has it (`app.py` `get_set`) | The console may use it; it is in the pre-coding verification list (§24) |
| X14 | `GET /audit` answers 403 `forbidden` to a caller with no role on any set, while `GET /deployment-sets` answers 200 with an empty list for the same caller | The SPA treats the 403 as "no access" (§6.3); noted to the control-plane owner as an inconsistency, not changed here |
| X15 | The plan's U3 test line says "restart/outage"; node-side outage behaviour is C3b and its 30-minute test is nightly | U3m tests console-server restart, control-plane restart and outage, IdP outage; node outage is C3b |
| X16 | C3 says `converged` is `active == desired`; it does not look at `connected` | The console adds `connected` to the success condition (D11) without changing the API |

## 21. Decomposition

Three plans and pull requests, each with its own tests and a visible exit, in this order; U3m-d is not scheduled.

| Part | Delivers | Independently testable by | Depends on |
|---|---|---|---|
| **U3m-a: managed console server and read-only managed console** | `python/managed-console` with config, OIDC sign-in and sign-out, sessions, cookies, CSRF, headers and CSP, health, static serving, the forwarder and the **GET** allow-list; SPA managed root (mode discovery, sign-in page, session lifecycle and guard), the role model and disabled-with-reason pattern, set context (`/sets/<name>`), Deployment sets page, Revisions tab (list and viewer, no actions), Rollouts tab and detail (read-only), Policy tab (read-only), the nodes panel and `useFleetState`, Activity (audit), Settings › My access, all error, empty, loading and stale states, polling; the evidence directory and the `e2e-managed-fake` suite for these states, plus a real-stack smoke (sign in, list sets, read revisions and audit). | Console-server pytest with the fake issuer and fake control plane; Vitest; Playwright fake and real. A viewer can sign in and see the truth about a set. | C1, C2 merged. The rollout, policy and `/nodes` tasks at the end of the plan need C3a merged. |
| **U3m-b: draft, validate, diff and publish** | The mutating allow-list for set creation, draft, validate and (canary-only) publish; the managed adapter over `ConsoleApi` so editors, Overview and autosave work per set; the empty-draft flow; Review & publish (client diff, validation badge and hash, publish gating and dialog, result card, fleet progress); the conflict and outcome-unknown handling of §9; "Use as draft"; "New deployment set". | The same suites extended; the real-stack scenarios for edit, validate, canary publish with fake nodes, conflicts and a role matrix for these routes. | U3m-a |
| **U3m-c: rollout operations and step-up** | The IdP step-up flow and its enforcement; the sensitive allow-list entries (immediate publish, rollback, halt, promote, policy PUT); Halt, Force promote with typed confirmation, Rollback dialog with `reset_draft`, the Policy editor, "Skip canary"; reconciliation for each; the real-stack scenarios for NACK halt, promotion, rollback and the full per-role matrix; the evidence README with the manual accessibility pass; documentation updates. | Console-server step-up tests; real-stack rollout scenarios with scripted nodes | U3m-b, C3a |
| U3m-d (not scheduled) | Node registry editor (register, delete, `canary`), role-assignment editor, epoch fence, if the owner changes D15 | n/a | U3m-c; C3 canary registration |

Each plan ends green on its own: after U3m-a the product is a safe read-only managed console; after U3m-b it can publish; after U3m-c it can operate and recover.

## 22. Risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | Compromise of the console server exposes the tokens of live sessions | No database, no `gatewayd`, read-only filesystem, least-privilege unit, short sessions, in-memory only, allow-list only; documented |
| R2 | A user's access token also works directly against the control plane, so console step-up does not stop a token thief | Said plainly in the README; short access-token lifetimes at the IdP; the control plane's RBAC and audit still apply |
| R3 | In-memory sessions: restart signs everyone out; no HA | Unsaved drafts live in the control plane after autosave; E9 for HA |
| R4 | IdPs differ (audience, refresh tokens, `auth_time`, `max_age`, end-session) | README examples for Keycloak (the C1 example); step-up can be disabled by config; a missing refresh token limits sessions to the access token's lifetime and is documented; verified against the real IdP used for the C1 example before the plan is closed |
| R5 | The canary ACK is node-asserted, so "Active" is only as good as the nodes | Labelled "(reported by the nodes)"; manual halt, force promote and policy soak remain; metric-based gates are later |
| R6 | Masking by key name misses a secret under an innocent key | Stated as a heuristic; the native schema has no secret field; plugin configuration guidance in the README |
| R7 | The TypeScript diff drifts from `diff.py` | Shared golden fixtures run by both suites |
| R8 | Polling shows data up to 10 s old and a rollout can change between a click and its `If-Match` | `If-Match` on rollout and policy versions turns a stale click into a 412 and a refresh; the "Updated N s ago" marker |
| R9 | The C3a `/nodes` extension and `canary` registration are not built yet, so U3m-a's node panel is specified against the C3 text | Pre-coding verification (§24); the plan orders those tasks after the C3a merge; `useFleetState` tolerates absent optional fields by degrading to "unknown", not to success |
| R10 | Explain is missing for managed sets, so authors cannot check routing before publishing | Validation plus canary; a control-plane follow-up task is proposed (D16) |
| R11 | Sign-in and sign-out are not in the control-plane audit log | Documented; the IdP log is the source; a console-server audit stream is out of scope |
| R12 | The set name in the URL could suggest a set that has been renamed | Names are immutable in C1; if that changes, the id becomes the URL key |
| R13 | A large document (4 MiB) makes the review diff slow in the browser | The diff runs in a worker or is chunked; a size note appears above 1 MiB; measured in the plan |
| R14 | A draft kept in `sessionStorage` after a session ends is readable by any script of the same origin until the user restores or discards it | The CSP allows only the console's own scripts; the entry never holds a token; it expires after 8 hours and is removed on sign-out, restore and discard |

## 23. Out of scope

Everything in the second table of §1, plus: a console-server audit log, push updates, multi-instance sessions, offline use, a mobile app, localisation, theming changes, new design tokens, and any change to the Rust gateway, the native schema, the control-plane API or the local console's behaviour. If implementation shows a control-plane change is needed (for example an explain endpoint, or an idempotency key for publish), it is raised as a separate task, not folded into U3m.

## 24. Verify before coding

- C3a merged: `GET …/nodes` carries `canary`, `cohort`, `desired`, `stale_after`, `summary.cohort`, `summary.generations[]` and the top-level `rollout`; `node_identities.canary` exists; field names and types match C3 §11 (at 9050e65 they did not exist yet).
- The shapes read at 9050e65 still hold at merge: rollout detail, rollout list, promote and halt responses, policy GET/PUT, publish 201 with `rollout{id, mode, state, cohort_size, soak_seconds}`, rollback 201 with `rollout{id, mode, state}` and `draft_differs`, revisions with `kind`, `rollback_of`, `max_stale_seconds`, and `GET /deployment-sets/{id}`.
- The real IdP used for the C1 example issues a JWT access token with the control plane's audience, a refresh token, `auth_time` and honours `prompt=login&max_age=0` and RP-initiated logout.
- The Vite production build raises no CSP violation under §17.2 in a real browser.
- React Router accepts a `basename` derived at start-up for every route in `appRoutes`, including the lazy ones and the existing `/gateways` redirect.
- `LocalSyncProvider` works over an adapter whose `putDraft` accepts a first write at version 0. Its `api` prop is narrowed from `ConsoleApi` to `DraftSyncApi` (a type change only; the local console still passes a full `ConsoleApi`). It takes one optional prop, `initialServerJson`, which says what the server holds at the starting version (`null` for a set with no document, so the first autosave writes the browser draft with `If-Match: "0"`); left out, local console behaviour is unchanged, and `LocalSync.initial.test.tsx` covers both.
- The C2 managed-node harness (`tests/integration`) can be started from the `e2e-managed` server script (certificates, bootstrap file, node identity).
- `GET /audit` for a caller with only set-level roles returns what §13 assumes.

## 25. Definition of done

U3m is done when U3m-a, U3m-b and U3m-c are each done and:
- the console server and the SPA pass their unit, integration and Playwright suites locally against the real control plane, PostgreSQL 17 and a real `gatewayd` (and in CI), with no skip for a missing dependency;
- no path in the UI shows success before the §10 Active state; every conflict, unknown-outcome, refused, halted, blocked, partial, pending and stale case of §9 and §10 is covered by a test;
- the per-role matrix of §7 is proved end to end, including that the control plane's 403 is shown when the UI's pre-check is bypassed;
- the no-secrets canary, CSRF, cookie, CSP, open-redirect and untrusted-text tests pass; no token appears in `localStorage`, `sessionStorage`, a URL, a log or an artifact;
- real screenshots at 1440, 1024, 768 and 390 px, axe results and the manual NFR-11 pass are in `docs/evidence/console-u3-managed/`, separate from the concept images;
- the README of `python/managed-console` documents the config, the Keycloak example, the deployment shape, the cookie and CSP rules and the risks R1, R2 and R4; `python/control-plane/README.md` and the managed runbook point to it;
- the documentation changes below are made, `docs/PROJECT_STRUCTURE.md` matches the new layout, and a final whole-branch review is clean.

**Documentation changes made with U3m (in the plans, not by this spec):** the local U3 spec's pointer to "U4" for managed publish (X2); a note in `docs/ui/WEB_CONSOLE_DESIGN.md` §8 on the managed surface (X6); `docs/IMPLEMENTATION_PLAN.md` U3 (managed items split into U3m-a/b/c, C3b not a dependency, X3) and U4 (the per-set panel is U3m's); `docs/PROJECT_STRUCTURE.md` (`python/managed-console`); `docs/OPERATIONS.md` (the console server unit, TLS and IdP setup); `docs/ACCEPTANCE_MATRIX.md` evidence columns; `docs/DOCUMENTATION_CHANGELOG.md`.
