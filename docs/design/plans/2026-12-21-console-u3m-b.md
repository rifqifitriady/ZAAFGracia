# Console U3-managed, part b (U3m-b): draft, validate, diff and publish in the managed console — Implementation Plan

**How to use this plan:** do the tasks in order, one at a time, and have each task reviewed before the next one starts. Every task is written test first: add the failing test, see it fail, write the code, see it pass, then commit. A local commit is the unit of done; nothing is pushed by this plan.

**Goal:** An editor of a deployment set can open the set in the managed console, edit the shared draft with the same editors the local console has, validate it with the control plane's `gatewayd`, review the exact difference against the current revision, and a publisher can publish it as the next generation with the canary rollout. The console never calls a publish a success: after the 201 it says "Published as generation N. Waiting for nodes." and shows the derived fleet state of spec section 10, failing closed until the control plane has reported that generation. A global admin can create a deployment set. Everything the spec's section 9 lists as a conflict or an unknown outcome has a tested, honest answer. Nothing in this part skips the canary, rolls back, halts, promotes or edits the policy (that is U3m-c).

**Architecture:** The managed console server (`python/managed-console`) gets five new rows in its allow-list table (set creation, read and write of the draft, validate, publish) and a small body guard that keeps publish canary-only until step-up exists; the forwarder, CSRF, body limits, timeouts and the "a mutation is never retried" rule from U3m-a already carry mutations and are only extended and tested. In the SPA, a managed draft adapter implements the draft part of `ConsoleApi` over the selected set, so `DraftProvider`, `LocalSyncProvider` (debounced autosave with `If-Match`, conflict banner, validation tied to a version), the editors, Overview and the traffic map are reused (the provider gains one optional prop and a narrower `api` type, plan decision 4). The draft is loaded by a boundary inside the managed root for editors, the schema check becomes a precompiled standalone validator (the content security policy forbids `new Function`), and the Review & publish tab reads the draft, the set, the current revision, the policy and the canary nodes in one burst, computes the diff in the browser with a pointer-level diff that matches `diff.py` (shared golden fixtures), gates the Publish button, and runs the publish, conflict and outcome-unknown handling in a pure, tested module. Browser tests extend the scripted fake stack and the real stack (PostgreSQL 17, the real control plane and a real `gatewayd`).

**Tech Stack:** Python 3.12 or newer with FastAPI, uvicorn, `httpx2`, PyJWT and `cryptography` (as already pinned in `python/managed-console`); pytest with `-W error`. TypeScript 6, React 19, react-router 8, react-aria-components, Vite 8, Vitest 5, Testing Library, Playwright 1.65 with `@axe-core/playwright`, and Ajv 8.20 (already a dependency; this part uses its `standalone` generator at build time and adds no npm package). PostgreSQL 17 and a `gatewayd` release build for the real-stack tests.

## Global Constraints

The values below are copied from `docs/design/specs/2026-12-16-console-u3-managed-design.md` (the spec governs; the section is in brackets). Every task's requirements implicitly include this section.

**Scope [§21, U3m-b row, D23]**
- U3m-b delivers: the mutating allow-list for set creation, draft, validate and (canary-only) publish; the managed adapter over `ConsoleApi` so editors, Overview and autosave work per set; the empty-draft flow; Review & publish (client diff, validation badge and hash, publish gating and dialog, result card, fleet progress); the conflict and outcome-unknown handling of section 9; "Use as draft"; "New deployment set".
- Not in this part (U3m-c): immediate publish ("Skip canary"), rollback, halt, force promotion, the policy PUT, the step-up flow and its `step_up.*` configuration. The Policy tab stays read-only.

**Forwarding allow-list, phase b rows [§5.3, D6]**

| Browser path (under `/api/managed`) | Control plane path (`/api/v1/…`) | Method | Needs |
|---|---|---|---|
| `/sets` | `/deployment-sets` | POST | global admin |
| `/sets/{id}/draft` | `/deployment-sets/{id}/draft` | GET, PUT | editor |
| `/sets/{id}/draft/validate` | `…/draft/validate` | POST | editor |
| `/sets/{id}/publish` | `…/publish` | POST | publisher; `rollout.mode = immediate` needs admin and step-up (U3m-c) |

- The server adds `Authorization: Bearer <access token>` and forwards only `If-Match`, `Content-Type: application/json` and `Accept`. It returns the control plane's status, body and the headers `ETag`, `Retry-After` and `Content-Type`; it drops `Location`, `Set-Cookie`, `WWW-Authenticate` and everything else.
- Request body at most 4 MiB (the control plane's cap), fully received within 30 s (else 408; the read holds one of the session's six slots), and `Content-Type` must be JSON; response at most 8 MiB; control-plane timeouts 10 s for reads, 20 s for validate, publish and rollback (the control plane's own limits are 5 s validator, 5 s lock, 10 s statement).
- At most 6 in-flight control-plane calls per session and 64 in total, else 429 `console_busy` with `Retry-After`. A control-plane 401 triggers one refresh and one retry of a GET; a mutation is never retried automatically. A control-plane 403 never ends the session.
- Mutations (every non-`GET` request) need all of: `X-ZAAF-Console: 1`, `X-CSRF-Token` equal (constant time) to the per-session token, `Origin` exactly equal to `public_origin`, and `Sec-Fetch-Site` not `cross-site` when sent.
- Console problem codes: `unauthenticated`, `session_expired`, `csrf_invalid`, `forbidden_origin`, `forbidden_host`, `step_up_required`, `control_plane_unreachable` (502), `control_plane_timeout` (504), `control_plane_bad_response` (502), `idp_unavailable` (503), `console_busy` (429), `too_many_sessions` (503), `not_found`, `request_invalid` (400; 408 when the request body does not arrive within 30 s; 413 and 415 for its size and type).

**The draft, validate and publish contract [§9, D9, D10, D11]**
- On entering a set an editor loads `GET draft` (version, document, `content_sha256`, `updated_by`, `updated_at`, `validation`). A set with `document: null` shows an explicit empty state: "This deployment set has no draft yet" with "Start from the example configuration" (loads the bundled example into the editor; the first autosave is `PUT` with `If-Match: "0"`). The conflict banner adds who changed the draft and when (`updated_by`, `updated_at`). `base` for Reset is the current revision's document, or the bundled example before the first publish.
- `POST …/draft/validate` (editor) returns `{draft_version, content_sha256, valid, validation_scope: "static", errors[], checked_at}`. A result counts for the draft shown only when its `content_sha256` equals the draft's (content hash, not version; restoring identical content keeps it). The badge says "Static check by the control plane's gatewayd (does not see certificate, CA or plugin files on nodes; a node can still refuse it)". After a control-plane `gatewayd` upgrade the stored result no longer applies and the badge returns to "Not validated for the running gatewayd".
- Review & publish: on open (and again when the publish dialog opens) the page re-reads, in one burst, the draft, the set summary (current generation), the current revision's document if the generation changed, the policy, and the nodes (to count `canary` registrations). It shows the diff between the current revision and the draft, grouped as in local mode (routes, upstreams, policies, other), before and after per pointer, values masked per D21; for a never-published set, the whole document as additions; the validation badge with the first 12 characters of `content_sha256` (copyable) and the draft version; the effect of publishing in plain words ("This publishes generation N+1. K canary node(s) get it first and stay connected for S seconds before every other node gets it." or "No canary node is registered: this goes to every node at once."); and a Publish button.
- Publish is disabled, with the reason, when: the role is below publisher; the browser draft has unsaved edits or the save state is not "saved"; the draft is empty; the validation is missing, invalid, or not for the current content and running `gatewayd`; the draft's content equals the current revision (`no_changes`, shown as "The draft equals generation N"); the control plane is unreachable. The server re-checks all of it.
- Confirm sends `POST …/publish` with `If-Match: "<generation read at review>"` and `{"draft_version": <reviewed version>}`. After a 201 the dialog closes into a result card whose tone is neutral: "Published as generation N. Waiting for nodes." with the rollout state and the live fleet progress. Copy: "Configuration sent. Waiting for gateway confirmation." and, when some nodes lag, "Some gateways are still using the previous revision."
- The diff is computed in the browser, between the draft document and the document of the current revision, with a TypeScript pointer-level diff whose semantics (arrays by index, `add`/`remove`/`replace`) match `python/local-console/src/zaaf_console/diff.py`, proved by shared golden fixtures (D10, R7). A size note appears above 1 MiB (R13).
- Success is a derived state computed from the control plane's own data (§10), never from the response to a click. "Active" appears only when the set's newest rollout is `promoted`, every registered node is connected, and every node's `active` equals the target `(epoch, generation, content_sha256)` with no NACK. A 201 from publish is shown as "Published as generation N, waiting for nodes" (D11).

**Conflict and failure handling [§9]** (the server's code decides; the page never auto-retries a mutation)

| Response | What the user sees |
|---|---|
| 412 `version_conflict` on `PUT draft` | The existing conflict banner (reload server draft or overwrite), with who and when from the returned draft |
| 412 `version_conflict` on publish | "The draft changed after you reviewed it. Review again." Re-reads and returns to the review |
| 412 `generation_conflict` | "A newer revision (generation M) exists. Review the draft against it." Re-reads, shows the new diff base; no overwrite option |
| 428 `precondition_required`, 400 `if_match_invalid` | "The console could not state which version you reviewed. Reload the page." plus the request id |
| 409 `not_validated` | "Validate this draft again." Validation badge reset |
| 409 `no_changes` | "The draft equals generation N. Nothing to publish." |
| 409 `draft_empty` | The empty state |
| 403 `forbidden` | "Requires <required_role>. Your role on this set: <role>." and `/me` is refetched |
| 422 `request_invalid`, `revision_invalid` | Pointers mapped to fields (draft) or listed (revision) |
| 413 `document_too_large` | "The configuration is larger than 4 MiB." |
| 502 `gatewayd_failed`, `gatewayd_output_too_large`, 504 `gatewayd_timeout`, 503 `validator_busy`, `set_busy`, `database_timeout`, `database_unavailable` | A retryable message; `Retry-After` shown; "Nothing was published" only when the code proves it (a refusal rolls back) |
| No answer, timeout, or 5xx on publish | **Outcome unknown.** Never "failed". The page re-reads the revisions: if the newest generation is `expected + 1`, was published by this user and carries the reviewed content hash, it reports "Published as generation N" and continues; if not, "No new generation was created". The control plane has no idempotency key (C1 §7), so a blind retry is not offered |

**Roles and the role-aware UI [§7, D8, D9, D12 (not in this part)]**
- Roles `viewer < editor < publisher < admin`, per set or global. The server is the only authority: the UI uses the role to pre-disable controls with a reason, never to skip a request the user chose to make, and always shows the server's refusal (`forbidden` with `required_role`) when it differs.
- Read the draft; edit, save, validate: editor and above. Publish (canary, default): publisher and above. Create a deployment set: global admin.
- A control the user cannot use is shown, not hidden, with `aria-disabled="true"` (so it stays focusable) and `aria-describedby` pointing at visible text: "Requires publisher role. Your role on this set: editor." The route, upstream, policy and listener editors need `editor`; a viewer sees them as disabled navigation entries with the reason "Requires editor role", and a direct link to an editor shows a permission notice, not an empty or broken form (D8).
- The header's Save and Validate badges are the existing ones; "Apply" and "Runtime" wording never appears in managed mode. The managed console says Publish, Roll back, Halt, Promote, Rollout, Deployment set, Generation, Node.
- `useFleetState` and the 13-row derived state (§10) are unchanged. A Conflict is not a fleet state; it is the result of an action and is never merged into the fleet badge.

**Polling, freshness and stale states [§14, D14]**
- Polling, no push: the open rollout every 5 s, nodes and set summary every 10 s, revisions and audit on open and on demand; all paused while the tab is hidden, stopped on 401, backed off (×2 up to 60 s) on failure, every poll sending `X-ZAAF-Poll: 1` (user-initiated calls never do), with a visible "Updated N s ago". Two missed polls (or any `control_plane_unreachable`) raise a page-level `role="status"` banner "Status may be out of date. Retrying…" and mark the data "as of T"; it is kept on screen, not cleared, and mutations are disabled until a request succeeds.
- Review & publish: loading "Checking the current revision…"; empty "Nothing to publish" (equal to current); when disconnected, Publish is disabled: "The control plane is not reachable. Configuration changes are not live."

**Session, sign-in and the unsaved draft [§6.4]**
- A 401 `session_expired` keeps the loaded page, unsaved draft and open dialogs mounted behind a "Your session ended. Sign in again" panel; after sign-in the autosave replays with the same `If-Match`, and a 412 then shows the conflict banner. Sign-in is a full-page redirect, so what survives it is defined in plan decision 5 below.

**Headers, secrets and untrusted text [§17.2 to §17.4, D21]**
- CSP on the SPA and the sign-in pages, exactly: `default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`. The Vite build must emit no inline script or style and nothing may need `eval` or `new Function`. The Playwright suite fails on any CSP violation report.
- No token, refresh token, client secret, cookie value, authorization code, `state` or request body appears in any log line, response, error card, URL or test artifact. Values under keys matching `secret`, `token`, `password`, `passwd`, `api_key`, `apikey`, `key`, `credential`, `authorization` or `private` (case-insensitive, any depth) are masked in the diff and revision viewers, with a "masked" marker and no reveal control; this is a heuristic and the README says so.
- Strings that did not come from the signed-in user are rendered as React text children in `<span>`/`<code>` only, never as HTML, Markdown or links: node-reported `last_result.errors[].message`, `runtime_version`, `capabilities`, `missing_capabilities`, certificate serial, admin-written node `description`, audit `actor`, `display`, problem `title` and `errors[].message`, and `halt_reason` codes. They are cut at 512 characters with an expander, control and bidirectional-override characters are replaced with U+FFFD, and no node-supplied value is used in a URL, an `href`, an `id` or a CSS value. A pointer from an error becomes a link into an editor only when it is a valid RFC 6901 pointer into `/spec/{listeners|routes|backends|policies}/<index>` that resolves to an existing resource id in the loaded draft, built with the `paths.ts` helpers.

**Accessibility, responsive and copy [§15, §16]**
- WCAG 2.2 AA target: real tables with `scope`, a caption or region name and a focusable, labelled scroll region at narrow widths; React Aria `Modal`/`Tabs`/`Menu` for dialogs, tabs and menus; focus returns to the trigger on close; the typed-confirmation field has a visible label and the confirm button stays disabled with a described reason until it matches; every status has text and an icon; targets are at least 24 CSS px; focus is always visible; reduced motion removes transitions. Transitions of a state badge are announced once through a polite `role="status"` region; the polling tick and "Updated N s ago" are not live regions. A poll never moves focus or scroll. Layouts are verified at 1440, 1024, 768 and 390 px with no horizontal page scroll; axe runs on every managed page and state.
- English only; all strings live in `src/i18n/managed*.ts` (merged where the managed console uses them) so a later Indonesian catalogue touches no component; control-plane problem `code` values map to copy, an unknown code gets a neutral sentence plus the code and request id, and a server `title` is never relied on. Times show local time with UTC in the title.

**Ports and process [§18, D22]**
- End-to-end suites: 8094 (`e2e-managed-fake`, `ZAAF_E2E_MANAGED_FAKE=1`) and 8095 (`e2e-managed`, `ZAAF_E2E_MANAGED=1`), one worker each, a fresh server state per test file. The real-control-plane pytest suite runs only with `ZAAF_MANAGED_REAL=1`; with the flag set, a missing dependency is a failure, never a skip.
- Real screenshots, axe results and run logs go to `docs/evidence/console-u3-managed/`, never into `docs/ui/concepts/`; the README there lists what produced each file. GitHub Actions is blocked by billing at the time of writing, so the CI definitions are added but no CI result is claimed.
- Local and example mode keep passing their present tests unchanged; the existing files change additively.
- Commits: conventional message. The repository's commit hook checks the message: write it plainly, as in the examples, with no trailer lines; nothing is pushed by this plan.

## Pre-coding verification (spec §24)

Run these before the tasks they name and record the answers in the pull request.

1. **C3a is merged** (it is: `main` at 9681adf holds rollouts, policy and the nodes extension; U3m-a's pre-coding list item 1 is therefore closed). Check once more that the draft, validate, publish and set-creation shapes this plan codes against are the ones in `python/control-plane/src/gateway_control/publish.py`, `validate.py` and `app.py`: draft GET `{set_id, version, document, content_sha256, updated_by, updated_at, validation}` with `ETag "<version>"`; draft PUT `{version, content_sha256, updated_by, updated_at}`; validate `{draft_version, content_sha256, valid, validation_scope, errors, checked_at}`; publish 201 `{…revision, rollout: {id, mode, state, cohort_size, soak_seconds}}` with `ETag "<generation>"`; set creation 201 `{id, name, created_at, generation: 0, draft_version: 0}`. Command: `grep -n "ETag\|status_code=201\|Problem(" python/control-plane/src/gateway_control/publish.py python/control-plane/src/gateway_control/validate.py`.
2. **`LocalSyncProvider` over an adapter whose `putDraft` accepts a first write at version 0** (spec §24): it works only if the provider is told the server holds no document, because it otherwise starts with "saved" and never writes the bundled example. Plan decision 4 adds one optional prop. Task 7 proves it.
3. **The Vite production build under the CSP, with the standalone validator** (Task 4): `grep -c "new Function" dist/assets/*.js` must print 0 for every file that carries the validator, and the fake-stack suite (Task 17) must report no violation while an editor is open.
4. **The C2 managed-node harness** (`tests/integration`) can be started from the `e2e-managed` server script with a real `gatewayd serve --managed` node (certificates, bootstrap file, node identity). Task 18 starts with this check; if the harness cannot be reused, the real-stack scenarios use only the control plane's gRPC fake nodes and the happy-path node is recorded as an open item in the evidence README.
5. **Real IdP of the C1 example** (Keycloak): nothing new for U3m-b beyond U3m-a's list; `auth_time` and step-up are U3m-c.
6. Tools on the machine that runs this plan: Python 3.12+, Node 24 with pnpm (version from `apps/web-console/package.json`), Chromium for Playwright (`pnpm exec playwright install chromium`), PostgreSQL 17 binaries (`brew install postgresql@17`, or set `PG_BIN`), and `cargo build --release --locked -p gatewayd` once.

## Plan decisions where the spec is silent or this plan differs from it

Numbered so the review can accept or overrule each. The owner-level ones are repeated, with a recommendation, at the end of the plan.

1. **Publish stays canary-only until U3m-c, enforced by the server.** The console server has no domain logic by design (D6), but shipping a publish route that forwards `rollout.mode = "immediate"` without the step-up that D5 requires would be a bypass of a control the spec promises. A route may therefore carry a `body_guard`; the publish route's guard accepts exactly one key, `draft_version` (an integer), and answers 403 `step_up_required` to a body with a `rollout` key and 422 `request_invalid` to anything else. U3m-c replaces the guard with the real step-up check. The SPA has no "Skip canary" control.
2. **Timeouts.** `PUT draft`, validate, publish and set creation use the write deadline (20 s); `GET draft` uses the read deadline (10 s). The spec names 20 s for validate, publish and rollback only; a 4 MiB draft write on a slow database deserves the same room.
3. **Two notions of "current validation", on purpose.** The editors and the header badge reuse `LocalSyncProvider` (with the one optional prop of decision 4), whose rule is "the result is for the saved version" (a result is lost when the version moves). The publish gate uses the spec's rule, the content hash: it reads `validation` from `GET draft`, which the control plane computes for the exact content and the running `gatewayd`, so restoring identical content keeps it valid.
4. **`LocalSyncProvider` gets one optional prop, `initialServerJson`.** `null` means "the server holds no document", so the browser draft (the bundled example the user chose to start from) differs from the server and the normal autosave writes it with `If-Match: "0"`. Local mode never passes it. The provider's `api` prop is typed as `DraftSyncApi` (the four draft calls of `ConsoleApi`), so the managed adapter does not have to pretend to be a full `ConsoleApi`.
5. **What survives a sign-in redirect (carry-over from U3m-a; spec §6.4 assumed an in-page sign-in).** The identity provider sign-in is a full-page navigation, so nothing in React state survives it. Decision: (a) the control plane's copy of the draft is whatever the last successful autosave stored (autosave runs 800 ms after each edit, so at most the last edit is at risk); (b) when the session ends while the browser draft has edits the server does not have, the page writes that draft, the version it was based on, the set id and the signed-in subject to `sessionStorage` (tab-scoped, gone when the tab closes, never sent anywhere); (c) after the next sign-in, if the subject and set match and the entry is under 8 hours old, the page offers "Restore your unsaved edits" or "Discard them"; restoring puts the draft into the editor with the old base version, so the autosave replays with the same `If-Match` and a 412 shows the conflict banner; (d) open dialogs, open forms and the review state are lost and read again; (e) the entry holds the draft document only, never a token, and is removed on restore, discard, sign-out and when it is stale. The "Sign in again" link and the session-ended panel say so in plain words.
6. **Where the draft lives.** A `ManagedDraftBoundary` inside `ManagedRoot` wraps the shell for a set when the role is editor or above: it loads the draft once (`GET draft`, plus the current revision for `base`), then mounts `DraftProvider` and `LocalSyncProvider` above the header and the pages. A viewer gets a read-only `DraftProvider` over the current revision (so Overview and the traffic map work), and the editor routes show the permission notice. Switching sets is already a full navigation (D7), so the draft state resets with it. **Amended after the Task 9 review (owner decision):** the boundary never replaces the shell once it has loaded. While it waits for its first answer it shows a loading card; after that, a draft that cannot be read, or cannot be opened, is reported in the page area (`DraftSource` kinds `failed` and `unopenable`) by the editor pages, Overview and the traffic map, and the header, the set switcher, sign-out and the read-only pages (Revisions, Rollouts, Activity, Nodes, My access) stay usable. A viewer whose revision cannot be read gets `none` with a failure, and Overview and the traffic map say "The current revision could not be read" with the problem and Try again. A failed read is also tried again by itself, after 5 s, then 10, 20 and 40 s, then every minute, until one read answers (the first answer ends the polling); an editor's card says whether the draft or the current revision failed. Replacing a draft that exists stays an explicit, confirmed choice that says the old one is not kept.
7. **Overview and Traffic map (spec §8).** Editors see them from the draft, viewers from the current revision. The Overview keeps its facts and fleet card and gains a "Draft" (or "Current revision") card of counts. The traffic map is the existing page; its live-traffic card is absent in managed mode (it needs the local API, which is null here).
8. **Outcome unknown (spec §9, last row), made exact.** A publish failure is classified by `classifyPublishFailure`: `refused` (a 4xx the control plane or the console answered: nothing was published), `not_published` (503 `set_busy` or `validator_busy`, which the control plane raises before it writes), or `unknown` (no answer, a timeout, a 5xx other than those two, an answer that is not JSON). For `unknown` the page reads the newest revision, waits 3 s and reads once more; it reports "Published as generation N" only when the newest generation is `expected + 1`, was published by this user, is kind `publish` and carries the reviewed content hash, and "No new generation was created" when two reads agree that nothing happened. It never offers Retry for `unknown`.
9. **Fail closed after publish.** The result card does not read the page's fleet state until the control plane has reported the new generation: `useRolloutProgress(api, set, target)` accepts a nodes answer only when its `desired.generation` is at least the target, and a rollout whose `target_generation` is at least the target; until then it shows "Waiting for the control plane to report generation N" and never a fleet state of an older generation. The set poll and the review data are refreshed at once after a 201, so the frozen reads of the Review page, Overview and the sets table cannot show a confident answer about the generation before.
10. **Precompiled validator.** `scripts/gen-validator.mjs` compiles the native schema with Ajv 2020 (`allErrors`, `strict`, `strictRequired: false`, exactly as `schemaCheck.ts` does today) and writes `src/schema/generated/nativeValidator.js` with `ajv/dist/standalone`; `pnpm build` runs it in `--check` mode, as it does for `native-config.ts`. `schemaCheck.ts` imports the generated function and no longer imports Ajv's compiler. A test imports `checkSchema` under a `Function` and `eval` that throw and proves it still validates.
11. **Pointer-level diff** lives in `src/managed/pointerDiff.ts`, with the golden fixtures in `contracts/diff/golden.json`, run by Vitest and by a new pytest in `python/local-console/tests`. The one place the two languages differ (Python distinguishes `1` from `1.0` and `true` from `1`; JavaScript has one number type) is outside what JSON from the control plane can express after `JSON.parse`, so the fixtures avoid it and a comment says why.
12. **Files over 400 lines are split before they are extended** (Task 3): `NodesPanel.tsx` (413), `RolloutDetailPage.tsx` (448) and `ManagedRoot.tsx` (434). The splits change no behaviour; their existing tests pass unchanged.
13. **Dead code from U3m-a.** `useManagedSession` has no caller outside tests and the managed route tables replaced the idea behind it: it is removed. `allowed` and `CAPABILITY_ROLE` get their first callers (the publish gate, the editor guard, the Use-as-draft button); the capabilities that only U3m-c uses stay in the table. Five path constants nothing uses (`setHomePath`, `policyTabPath`, `apiGatewayManagedPath`, `activityPath`, `settingsPath`) are removed; `reviewTabPath` is added and used.
14. **Bundle budget.** Main chunk `index-*.js` was 778.52 kB at 9681adf with Vite's 800 kB warning limit (`vite.config.ts` keeps it). Rule for this plan: the main chunk must not grow. The editors are already lazy chunks; the new pages (Review & publish, the publish dialog, the diff view, the empty-draft page, New deployment set, the held-draft panel) live in the managed chunk (`managedRoutes-*.js`, 83 kB), which is only downloaded by the managed console. Task 4 replaces Ajv's compiler in the main chunk with generated code and measures both; `scripts/check-chunks.mjs` fails the build when `index-*.js` is above 790 kB, so a regression is caught before the 800 kB warning. If the generated validator makes the main chunk larger than 790 kB, stop and take the owner decision "move the validator into its own chunk" (listed at the end).
15. **Reads that carry an `AbortSignal`** (Task 3): `ReadOptions` gains `signal`, `usePolled` aborts the request it supersedes and every request still out at unmount, and an aborted read is neither an error nor a missed poll.

## File structure

| Path | Responsibility | Task |
|---|---|---|
| `python/managed-console/src/zaaf_console_managed/forward.py` | Five new `Route` rows, `body_guard`, `PUT draft` deadline | 1 |
| `python/managed-console/tests/test_forward.py`, `test_app.py`, `test_security.py`, `fake_control_plane.py` | Route table, body guard, CSRF matrix, never-retried mutations | 1 |
| `python/managed-console/tests/real_stack.py`, `test_real_control_plane.py` | Draft, validate, publish and set creation against the real control plane, per-role matrix | 2 |
| `apps/web-console/src/managed/ManagedApi.ts`, `types.ts`, `guard.ts` | Read options with `signal`, write calls, new types | 3, 5 |
| `apps/web-console/src/managed/usePolled.ts`, `usePaged.ts` | Abort plumbing | 3 |
| `apps/web-console/src/managed/ManagedRoot.tsx` → `ManagedRoot.tsx`, `SignInPages.tsx`, `ManagedHeader.tsx`, `useAccess.ts`; `pages/managed/NodesPanel.tsx` → `NodesPanel.tsx`, `NodesTable.tsx`; `pages/managed/RolloutDetailPage.tsx` → `RolloutDetailPage.tsx`, `RolloutParts.tsx` | Splits under 400 lines | 3 |
| `apps/web-console/scripts/gen-validator.mjs`, `check-chunks.mjs`, `src/schema/generated/nativeValidator.js`, `nativeValidator.d.ts`, `src/schema/schemaCheck.ts`, `schemaCheck.csp.test.ts` | Standalone validator | 4 |
| `apps/web-console/src/managed/managedErrors.ts`, `publishFailure.ts`, `src/i18n/managedPublish.ts` | Write errors, copy and the publish failure classifier | 5 |
| `contracts/diff/golden.json`, `src/managed/pointerDiff.ts`, `python/local-console/tests/test_diff_golden.py` | Pointer diff | 6 |
| `src/local/LocalSync.tsx`, `src/managed/managedDraftApi.ts` | `initialServerJson`, the adapter | 7 |
| `src/managed/heldDraft.ts`, `HeldDraftPrompt.tsx` | Draft survives a sign-in redirect | 8 |
| `src/managed/ManagedDraftBoundary.tsx`, `managedRoutes.tsx`, `managedNav.ts`, `EditorGate.tsx`, `pages/managed/SetOverviewPage.tsx` | Draft boundary, editors, permission notice | 9 |
| `src/managed/publishGate.ts`, `useReviewData.ts` | Gate and the review burst | 10 |
| `src/managed/useRolloutProgress.ts` | Fail-closed fleet progress | 11 |
| `src/managed/publishFlow.ts`, `src/pages/managed/PublishDialog.tsx`, `PublishResult.tsx` | Publish, conflicts, outcome unknown, result | 12 |
| `src/pages/managed/ReviewTab.tsx`, `ReviewDiff.tsx`, `ValidationBadge.tsx` | Review & publish page | 13 |
| `src/pages/managed/RevisionsTab.tsx`, `RevisionViewerPage.tsx`, `UseAsDraftButton.tsx`, `CompareWithDraft.tsx` | Use as draft, Compare with draft | 14 |
| `src/pages/managed/DeploymentSetsPage.tsx`, `NewSetDialog.tsx` | New deployment set | 15 |
| `apps/web-console/scripts/managed-fake-stack.py`, `test_managed_fake_stack.py` | Fake control plane that accepts writes, with its own test | 16 |
| `apps/web-console/tests/e2e-managed-fake/` | Browser scenarios against the fake: edit, validate, publish, conflicts, unknown outcome, roles | 17 |
| `apps/web-console/tests/e2e-managed/` | Real-stack scenarios | 18 |
| `docs/…`, `python/managed-console/README.md`, `.github/workflows/managed-console.yml`, `docs/evidence/console-u3-managed/` | Documentation, evidence, CI, self-review | 19 |

---

### Task 1: Console server: the mutating allow-list rows, the publish body guard and the mutation tests

Spec §5.3 phase b, D4, D6, §9 (outcome unknown). The forwarder of U3m-a already reads bodies, forwards `If-Match`, never retries a mutation and enforces the 4 MiB cap, the 30 s body read, the 20 s write deadline and the per-session slots; this task appends the five rows, adds the `body_guard` seam that keeps publish canary-only (plan decision 1) and proves every property for the real routes instead of the test-only `echo` route.

**Files:**
- Modify: `python/managed-console/src/zaaf_console_managed/forward.py`
- Modify: `python/managed-console/tests/test_forward.py`, `python/managed-console/tests/test_app.py`

**Interfaces:**
- Consumes: `forward.Route`, `forward.ALLOW_LIST`, `forward.ControlPlane.handle`, `problems.Problem` (U3m-a).
- Produces:
  - `forward.Route(method, path, target, query=(), timeout=READ_TIMEOUT_SECONDS, body_guard=None)` where `body_guard: Callable[[bytes], None] | None` is called with the fully read body after the size and media-type checks and before anything is sent; it raises `Problem` to refuse.
  - `forward.publish_body_guard(body: bytes) -> None`: accepts exactly `{"draft_version": <int >= 0>}`; a `rollout` key is 403 `step_up_required`; anything else is 422 `request_invalid`; a body that is not JSON is 400 `request_invalid`.
  - `forward.ALLOW_LIST` with five more rows: `POST /sets`, `GET /sets/{set}/draft`, `PUT /sets/{set}/draft`, `POST /sets/{set}/draft/validate`, `POST /sets/{set}/publish`.

- [ ] **Step 1: Write the failing tests**

In `python/managed-console/tests/test_forward.py`, replace `test_the_ten_phase_a_routes_are_exactly_these` and `test_route_table_is_well_formed`'s timeout line, and add the tests below. First the two replacements.

Replace the test `test_the_ten_phase_a_routes_are_exactly_these` (the whole function) with:

```python
PHASE_A = [
    ("GET", "/me", "/me"), ("GET", "/sets", "/deployment-sets"), ("GET", "/sets/{set}", "/deployment-sets/{set}"),
    ("GET", "/sets/{set}/revisions", "/deployment-sets/{set}/revisions"),
    ("GET", "/sets/{set}/revisions/{generation}", "/deployment-sets/{set}/revisions/{generation}"),
    ("GET", "/sets/{set}/rollouts", "/deployment-sets/{set}/rollouts"),
    ("GET", "/sets/{set}/rollouts/{rollout}", "/deployment-sets/{set}/rollouts/{rollout}"),
    ("GET", "/sets/{set}/policy", "/deployment-sets/{set}/policy"),
    ("GET", "/sets/{set}/nodes", "/deployment-sets/{set}/nodes"), ("GET", "/audit", "/audit"),
]
PHASE_B = [
    ("POST", "/sets", "/deployment-sets"),
    ("GET", "/sets/{set}/draft", "/deployment-sets/{set}/draft"),
    ("PUT", "/sets/{set}/draft", "/deployment-sets/{set}/draft"),
    ("POST", "/sets/{set}/draft/validate", "/deployment-sets/{set}/draft/validate"),
    ("POST", "/sets/{set}/publish", "/deployment-sets/{set}/publish"),
]


def test_the_phase_a_and_phase_b_routes_are_exactly_these() -> None:
    assert [(r.method, r.path, r.target) for r in ALLOW_LIST] == PHASE_A + PHASE_B
    queries = {r.path: [(q.name, q.kind, q.max_len, q.maximum) for q in r.query] for r in ALLOW_LIST if r.query}
    paging = [("before", "int", 0, 200), ("limit", "limit", 0, 200)]
    assert queries == {
        "/sets/{set}/revisions": paging, "/sets/{set}/rollouts": paging,
        "/sets/{set}/nodes": [("after", "node", 0, 200), ("limit", "limit", 0, 500)],  # nodes.py PAGE_MAX = 500
        "/audit": [("set_id", "uuid", 0, 200), ("action", "text", 64, 200), ("actor", "text", 255, 200), ("result", "text", 16, 200),
                   ("before", "int", 0, 200), ("limit", "limit", 0, 200)],
    }  # no phase b route takes a query parameter: the draft, validate, publish and create calls are addressed by path alone
```

In `test_route_table_is_well_formed`, replace the line `assert all(route.timeout == forward.READ_TIMEOUT_SECONDS for route in ALLOW_LIST)` with:

```python
    writes = {("POST", "/sets"), ("PUT", "/sets/{set}/draft"), ("POST", "/sets/{set}/draft/validate"), ("POST", "/sets/{set}/publish")}
    for route in ALLOW_LIST:  # 10 s for reads, 20 s for every write (plan decision 2)
        expected = forward.WRITE_TIMEOUT_SECONDS if (route.method, route.path) in writes else forward.READ_TIMEOUT_SECONDS
        assert route.timeout == expected, (route.method, route.path)
    assert [r.path for r in ALLOW_LIST if r.body_guard is not None] == ["/sets/{set}/publish"]
```

The `stack` fixture builds with `(*ALLOW_LIST, POST_ROUTE, PUT_ROUTE)`; `PUT_ROUTE` is now a duplicate of an `ALLOW_LIST` row (`PUT /sets/{set}/draft`), which `test_route_table_is_well_formed` does not see (it checks `ALLOW_LIST` alone) but the matcher takes the first. Remove `PUT_ROUTE` from both fixtures and from `SLOW_PUT`'s neighbours' imports only if it is unused; keep `SLOW_PUT` (it is a separate path). Concretely, change the two fixture lines to `routes=(*ALLOW_LIST, POST_ROUTE)` and delete the `PUT_ROUTE = Route("PUT", "/sets/{set}/draft", "/deployment-sets/{set}/draft")` line.

Then append this section at the end of `test_forward.py`:

```python
# --- phase b: the mutating routes of U3m-b, exercised as the real routes ---------------------------

WRITE_ROUTES = [
    ("POST", "/sets", "/api/v1/deployment-sets", {"name": "search"}),
    ("PUT", f"/sets/{SET}/draft", f"/api/v1/deployment-sets/{SET}/draft", {"document": {"kind": "GatewayConfig"}}),
    ("POST", f"/sets/{SET}/draft/validate", f"/api/v1/deployment-sets/{SET}/draft/validate", {}),
    ("POST", f"/sets/{SET}/publish", f"/api/v1/deployment-sets/{SET}/publish", {"draft_version": 4}),
]


@pytest.mark.parametrize("method, browser, target, body", WRITE_ROUTES)
def test_phase_b_mutations_forward_body_and_if_match_and_nothing_else(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on_call(method, target, lambda call: (201 if method == "POST" else 200, {"echo": call.json()}, {"ETag": '"6"', "Location": "/x", "Set-Cookie": "a=1"}))
    response = stack.client.request(
        method, "/api/managed" + browser, content=json.dumps(body),
        headers={**HEADERS, "If-Match": '"5"', "Cookie": "c=1", "X-Evil": "1", "Idempotency-Key": "k", "Authorization": "browser-value"},
    )
    assert response.status_code == (201 if method == "POST" else 200) and response.json() == {"echo": body}
    assert response.headers["etag"] == '"6"' and "location" not in response.headers and "set-cookie" not in response.headers
    (call,) = stack.cp.calls
    assert (call.method, call.path, call.query) == (method, target, "")
    assert call.headers["authorization"] == f"Bearer {stack.session.access_token}"
    assert call.headers["if-match"] == '"5"' and call.headers["content-type"] == "application/json"
    assert call.headers.keys() <= FORWARDED_BY_HTTP_CLIENT | {"if-match", "content-type", "content-length"}
    assert call.json() == body


def test_the_draft_is_read_with_the_users_token_and_its_etag_comes_back(stack: Stack) -> None:
    target = f"/api/v1/deployment-sets/{SET}/draft"
    stack.cp.on("GET", target, 200, {"version": 4, "document": None, "validation": None}, {"ETag": '"4"'})
    response = stack.client.get(f"/api/managed/sets/{SET}/draft")
    assert response.status_code == 200 and response.headers["etag"] == '"4"' and response.json()["document"] is None
    (call,) = stack.cp.calls
    assert call.method == "GET" and call.body == b"" and "if-match" not in call.headers


@pytest.mark.parametrize("method, browser, target, body", WRITE_ROUTES)
def test_phase_b_problems_keep_status_code_and_etag(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on(method, target, 412, {"code": "version_conflict", "status": 412, "title": "The draft changed.", "request_id": "cp-req-9"}, {"ETag": '"7"'})
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers={**HEADERS, "If-Match": '"5"'})
    assert response.status_code == 412 and response.json()["code"] == "version_conflict" and response.json()["request_id"] == "cp-req-9"
    assert response.headers["etag"] == '"7"' and response.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize("method, browser, body", [(m, b, body) for m, b, _, body in WRITE_ROUTES])
def test_phase_b_mutations_are_never_retried_after_a_401(stack: Stack, method: str, browser: str, body: dict) -> None:
    stack.cp.accepted_token = "some-other-token"  # every call answers 401 invalid_token
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers={**HEADERS, "If-Match": '"5"'})
    assert response.status_code == 401 and response.json()["code"] == "session_expired"
    assert len(stack.cp.calls) == 1  # one attempt, no replay of a write


@pytest.mark.parametrize("method, browser, body", [(m, b, body) for m, b, _, body in WRITE_ROUTES])
def test_a_phase_b_mutation_the_control_plane_never_answers_is_504_and_is_not_repeated(idp: FakeIdp, clock: FakeClock, method: str, browser: str, body: dict) -> None:
    """The outcome of such a write is unknown to the browser; the console says only that nothing came back, and never asks again."""
    seen: list[str] = []

    async def never(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.method)
        await asyncio.sleep(LATE)
        return httpx2.Response(200, json={})

    fast = tuple(replace(route, timeout=0.05) if route.method != "GET" else route for route in ALLOW_LIST)
    with build_stack(idp, clock, routes=fast, transport=httpx2.MockTransport(never)) as built:
        response = built.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers={**HEADERS, "If-Match": '"5"'})
        assert response.status_code == 504 and code_of(response) == "control_plane_timeout"
    assert seen == [method]


@pytest.mark.parametrize("method, browser, body", [(m, b, body) for m, b, _, body in WRITE_ROUTES])
def test_phase_b_mutations_need_a_json_body_within_the_cap(stack: Stack, method: str, browser: str, body: dict) -> None:
    refused = stack.client.request(method, "/api/managed" + browser, content=b"x", headers={**HEADERS, "Content-Type": "text/plain"})
    assert refused.status_code == 415 and refused.json()["code"] == "request_invalid"
    big = stack.client.request(method, "/api/managed" + browser, content=b'{"document":"' + b"x" * (4 * 1024 * 1024) + b'"}', headers=HEADERS)
    assert big.status_code == 413 and big.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


@pytest.mark.parametrize("path", ["/sets/not-a-uuid/draft", "/sets/not-a-uuid/draft/validate", "/sets/not-a-uuid/publish", f"/sets/{SET}/draft/", f"/sets/{SET}/publish/", f"/sets/{SET}/draft/validate/x"])
@pytest.mark.parametrize("method", ["GET", "PUT", "POST", "DELETE", "PATCH"])
def test_malformed_phase_b_paths_are_404_and_never_reach_the_control_plane(stack: Stack, path: str, method: str) -> None:
    response = stack.client.request(method, "/api/managed" + path, content=b"{}", headers=HEADERS)
    assert response.status_code == 404 and response.json()["code"] == "not_found"
    assert stack.cp.calls == []


@pytest.mark.parametrize("method, path", [("DELETE", f"/sets/{SET}/draft"), ("GET", f"/sets/{SET}/publish"), ("PUT", f"/sets/{SET}/publish"),
                                          ("GET", f"/sets/{SET}/draft/validate"), ("PUT", "/sets"), ("DELETE", "/sets"), ("POST", f"/sets/{SET}")])
def test_the_other_methods_of_the_phase_b_paths_are_404(stack: Stack, method: str, path: str) -> None:
    response = stack.client.request(method, "/api/managed" + path, content=b"{}", headers=HEADERS)
    assert response.status_code == 404 and stack.cp.calls == []


@pytest.mark.parametrize("query", ["limit=5", "x=1", "before=1"])
def test_the_phase_b_routes_take_no_query(stack: Stack, query: str) -> None:
    for method, browser, _, body in WRITE_ROUTES:
        response = stack.client.request(method, f"/api/managed{browser}?{query}", content=json.dumps(body), headers=HEADERS)
        assert response.status_code == 400 and response.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


# --- the publish body guard (plan decision 1) -----------------------------------------------------


@pytest.mark.parametrize("body", [{"draft_version": 0}, {"draft_version": 7}, {"draft_version": 2**62}])
def test_publish_forwards_a_body_that_is_only_the_reviewed_draft_version(stack: Stack, body: dict) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/publish", 201, {"generation": 5})
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=json.dumps(body), headers={**HEADERS, "If-Match": '"4"'})
    assert response.status_code == 201 and stack.cp.calls[0].json() == body


@pytest.mark.parametrize("body", [
    {"draft_version": 1, "rollout": {"mode": "immediate"}}, {"draft_version": 1, "rollout": {"mode": "canary"}},
    {"draft_version": 1, "rollout": None}, {"rollout": {"mode": "immediate"}}, {"draft_version": 1, "roll\u006fut": {}},
])
def test_publish_refuses_any_rollout_option_until_step_up_exists(stack: Stack, body: dict) -> None:
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=json.dumps(body), headers={**HEADERS, "If-Match": '"4"'})
    assert response.status_code == 403 and response.json()["code"] == "step_up_required"
    assert stack.cp.calls == []


@pytest.mark.parametrize("raw", [
    b'{"draft_version": -1}', b'{"draft_version": 1.5}', b'{"draft_version": "1"}', b'{"draft_version": true}', b'{"draft_version": null}',
    b"{}", b'{"draft_version": 1, "extra": 1}', b"[]", b'"x"', b"3", b"null",
])
def test_publish_refuses_a_body_that_is_not_exactly_the_draft_version(stack: Stack, raw: bytes) -> None:
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=raw, headers={**HEADERS, "If-Match": '"4"'})
    assert response.status_code == 422 and response.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


@pytest.mark.parametrize("raw", [b"", b"{", b"\xff\xfe{}", b'{"draft_version": NaN}', b'{"draft_version": 1}{"x": 1}'])
def test_publish_refuses_a_body_that_is_not_one_json_document(stack: Stack, raw: bytes) -> None:
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=raw, headers={**HEADERS, "If-Match": '"4"'})
    assert response.status_code == 400 and response.json()["code"] == "request_invalid"
    assert stack.cp.calls == []


def test_a_refusal_by_the_guard_gives_its_slot_back(stack: Stack) -> None:
    for _ in range(forward.PER_SESSION_LIMIT + 2):
        stack.client.post(f"/api/managed/sets/{SET}/publish", content=b'{"rollout": {}}', headers=HEADERS)
    assert stack.session.in_flight == 0 and stack.plane._in_flight == 0  # noqa: SLF001
```

`replace` and `asyncio` are already imported at the top of the file (`from dataclasses import dataclass, replace`, `import asyncio`); `code_of` is the helper already defined next to the other tests. Check with `grep -n "^def code_of\|^from dataclasses\|^import asyncio" python/managed-console/tests/test_forward.py` before running; if `code_of` has another name, use that.

In `python/managed-console/tests/test_app.py` add the CSRF matrix over the real routes, after `test_a_managed_mutation_needs_the_session_csrf_token`:

```python
REAL_WRITES = [
    ("POST", "/api/managed/sets", {"name": "search"}),
    ("PUT", f"/api/managed/sets/{SET}/draft", {"document": {}}),
    ("POST", f"/api/managed/sets/{SET}/draft/validate", {}),
    ("POST", f"/api/managed/sets/{SET}/publish", {"draft_version": 1}),
]


@pytest.mark.parametrize("method, url, body", REAL_WRITES)
def test_every_phase_b_write_needs_the_whole_csrf_set(console: Console, method: str, url: str, body: dict) -> None:
    console.sign_in()
    token = console.session()["csrf_token"]
    good = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json", "X-CSRF-Token": token, "If-Match": '"1"'}
    refusals = {
        "no csrf token": ({k: v for k, v in good.items() if k != "X-CSRF-Token"}, "csrf_invalid"),
        "wrong csrf token": ({**good, "X-CSRF-Token": token[:-1] + ("a" if token[-1] != "a" else "b")}, "csrf_invalid"),
        "no console header": ({k: v for k, v in good.items() if k != "X-ZAAF-Console"}, "csrf_invalid"),
        "no origin": ({k: v for k, v in good.items() if k != "Origin"}, "forbidden_origin"),
        "other origin": ({**good, "Origin": "https://evil.example.com"}, "forbidden_origin"),
        "cross-site fetch": ({**good, "Sec-Fetch-Site": "cross-site"}, "forbidden_origin"),
    }
    console.cp.script_real_shapes(SET, "7c2a64f0-0e1c-4c59-8f55-4f6d1c1f2b33")
    for name, (headers, code) in refusals.items():
        response = console.client.request(method, url, content=json.dumps(body), headers=headers)
        assert response.status_code == 403 and response.json()["code"] == code, name
    assert console.cp.calls == []  # none of the refusals reached the control plane
    console.cp.on(method, url.removeprefix("/api/managed").replace("/sets", "/api/v1/deployment-sets", 1), 200, {"ok": True})
    ok = console.client.request(method, url, content=json.dumps(body), headers=good)
    assert ok.status_code == 200 and len(console.cp.calls) == 1


@pytest.mark.parametrize("method, url, body", REAL_WRITES)
def test_a_phase_b_write_without_a_session_is_401_and_reaches_nothing(console: Console, method: str, url: str, body: dict) -> None:
    response = console.client.request(method, url, content=json.dumps(body), headers={"Origin": ORIGIN, "X-ZAAF-Console": "1", "Content-Type": "application/json", "X-CSRF-Token": "x"})
    assert response.status_code == 401 and response.json()["code"] == "unauthenticated" and console.cp.calls == []


def test_the_publish_guard_refusal_is_logged_with_its_code_and_without_the_body(console: Console, capsys: pytest.CaptureFixture[str]) -> None:
    console.sign_in()
    headers = console.mutation_headers()
    console.client.post(f"/api/managed/sets/{SET}/publish", content=b'{"draft_version": 1, "rollout": {"mode": "immediate"}}', headers={**headers, "If-Match": '"1"'})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    request = [line for line in lines if line.get("event") == "request" and line.get("code") == "step_up_required"]
    assert len(request) == 1 and request[0]["status"] == 403 and request[0]["route"].endswith("{path:path}")
    assert "immediate" not in json.dumps(lines)
```

`console.cp.script_real_shapes` is defined in the fake; the `on(...)` call inside the matrix test scripts the success route for the method/target (the target is the browser URL with `/api/managed/sets` replaced by `/api/v1/deployment-sets` once, which maps `/api/managed/sets/{id}/draft` to `/api/v1/deployment-sets/{id}/draft`).

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd python/managed-console && python -m pytest tests/test_forward.py tests/test_app.py -q -W error -x 2>&1 | tail -15`
Expected: failures on `test_the_phase_a_and_phase_b_routes_are_exactly_these` (the table has ten rows), `AttributeError: 'Route' object has no attribute 'body_guard'` in the well-formed test, and 404s on the phase b routes.

- [ ] **Step 3: Implement the rows and the guard**

In `python/managed-console/src/zaaf_console_managed/forward.py`:

1. Update the module docstring's last sentence of the first paragraph block: replace `Later parts of U3-managed (U3m-b, U3m-c) add routes to `ALLOW_LIST`; nothing else here changes.` with `U3m-b appended the draft, validate, publish and set-creation rows; U3m-c appends the sensitive ones and replaces the publish body guard with the step-up check.`
2. Add the guard type and the field. Replace the `Route` dataclass fields block

```python
    query: tuple[QueryParam, ...] = ()
    timeout: float = READ_TIMEOUT_SECONDS
```

with

```python
    query: tuple[QueryParam, ...] = ()
    timeout: float = READ_TIMEOUT_SECONDS
    # Called with the whole request body before anything is sent; raises Problem to refuse (see publish_body_guard).
    body_guard: Callable[[bytes], None] | None = None
```

3. Add the guard before `PAGING = ...`:

```python
def publish_body_guard(body: bytes) -> None:
    """Publish is canary-only until U3m-c (plan decision 1).

    The control plane accepts `rollout.mode = "immediate"` from an admin. Spec D5 puts that behind a fresh
    sign-in check that this console version does not have, so the body may carry the reviewed draft version
    and nothing else: a `rollout` key is refused here, and a body of any other shape never reaches the
    control plane. U3m-c replaces this function with the step-up check."""
    try:
        document = json.loads(body.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise Problem(400, "request_invalid", "The request is not valid.") from None
    if isinstance(document, dict) and "rollout" in document:
        raise Problem(403, "step_up_required", "Skipping the canary needs a step-up check, which this console does not have yet.")
    version = document.get("draft_version") if isinstance(document, dict) else None
    if not (isinstance(document, dict) and set(document) == {"draft_version"} and type(version) is int and 0 <= version <= BIGINT_MAX):
        raise Problem(422, "request_invalid", "The request is not valid.")


def _no_constant(_: str) -> None:
    raise ValueError  # NaN and Infinity are not JSON
```

4. Replace the comment and the end of the table. Change `# Phase a (read-only). U3m-b and U3m-c append their entries here.` to `# Phase a (read-only), then phase b (U3m-b): create a set, read and write the draft, validate, publish. U3m-c appends its entries here.` and, immediately before the closing `)` of `ALLOW_LIST` (after the `/audit` route), append:

```python
    Route("POST", "/sets", "/deployment-sets", timeout=WRITE_TIMEOUT_SECONDS),
    Route("GET", SET + "/draft", CP_SET + "/draft"),
    Route("PUT", SET + "/draft", CP_SET + "/draft", timeout=WRITE_TIMEOUT_SECONDS),
    Route("POST", SET + "/draft/validate", CP_SET + "/draft/validate", timeout=WRITE_TIMEOUT_SECONDS),
    Route("POST", SET + "/publish", CP_SET + "/publish", timeout=WRITE_TIMEOUT_SECONDS, body_guard=publish_body_guard),
```

5. In `ControlPlane.handle`, replace

```python
            body = await self._read_body(request) if route.method in BODY_METHODS else None
            if body is not None:
                headers["Content-Type"] = "application/json"
```

with

```python
            body = await self._read_body(request) if route.method in BODY_METHODS else None
            if body is not None:
                if route.body_guard is not None:
                    route.body_guard(body)
                headers["Content-Type"] = "application/json"
```

- [ ] **Step 4: Run the tests and watch them pass**

Run: `cd python/managed-console && python -m pytest tests/test_forward.py tests/test_app.py tests/test_security.py -q -W error 2>&1 | tail -6`
Expected: all pass (the count rises by about 100 parametrized cases; no failures, no warnings).

Run the whole package once: `python -m pytest -q -W error 2>&1 | tail -3`. Expected: all pass; `test_real_control_plane.py` and `test_serve_real.py` are skipped without their flags.

- [ ] **Step 5: Lint and commit**

Run: `cd python/managed-console && python -m ruff check src tests 2>&1 | tail -3` (skip when `ruff` is not installed; the repository's other Python projects use it with the same settings).
Expected: `All checks passed!`

```bash
git add python/managed-console/src/zaaf_console_managed/forward.py python/managed-console/tests/test_forward.py python/managed-console/tests/test_app.py
git commit -m "feat(console-server): forward set creation, the draft, validate and canary-only publish"
```

---

### Task 2: Console server against the real control plane: the write flow and the role matrix

Spec §18 (console server against the real control plane), §7, D25 of the definition of done ("the control plane's 403 is shown when the UI's pre-check is bypassed"). Proves, with PostgreSQL 17, the real `gateway_control` and a real `gatewayd`, that a user of each role can or cannot do each of the five new calls through the console, that the audit rows carry the user's `sub`, and that the conflict and refusal codes the SPA maps in Task 5 are the ones the control plane really sends.

**Files:**
- Modify: `python/managed-console/tests/real_stack.py`, `python/managed-console/tests/test_real_control_plane.py`

**Interfaces:**
- Consumes: Task 1's routes; `real_stack.RealStack`, `real_stack.USERS`, `real_stack.variant`.
- Produces: `real_stack.SCRATCH_SETS` (eight set names with the same four group mappings as `payments`) and `real_stack.RealStack.fresh_set(self) -> tuple[str, str]` (creates the next scratch set as `root`, returns its name and id); test helper `send(client, method, path, *, body, if_match)` in `test_real_control_plane.py`.

- [ ] **Step 1: Give the real stack scratch sets**

In `python/managed-console/tests/real_stack.py` replace the `ROLE_MAPPING` constant with:

```python
# Mutation tests need sets of their own, so the read-only tests above keep seeing `payments` at generation 2.
SCRATCH_SETS = [f"scratch-{n}" for n in range(1, 9)]
_GROUPS = {"pay-viewers": "viewer", "pay-editors": "editor", "pay-publishers": "publisher", "pay-admins": "admin"}
ROLE_MAPPING: dict[str, Any] = {
    "global": {"gc-viewers": "viewer", "gc-editors": "editor", "gc-publishers": "publisher", "gc-admins": "admin"},
    "sets": {SET_NAME: dict(_GROUPS), **{name: dict(_GROUPS) for name in SCRATCH_SETS}},
}
```

and add to the `RealStack` dataclass (after `publish`):

```python
    _used: int = 0

    def fresh_set(self) -> tuple[str, str]:
        """Creates the next scratch set as the global admin: (name, id). Eight are mapped to the four groups."""
        name = SCRATCH_SETS[self._used]
        self._used += 1
        created = self.call("POST", "/deployment-sets", "root", json={"name": name})
        assert created.status_code == 201, created.text
        return name, created.json()["id"]
```

The dataclass already has the fields `idp, url, dsn, set_id` without defaults; a defaulted field after them is valid. Because `real_stack()` builds `RealStack(idp, f"http://127.0.0.1:{port}", dsn, "")`, no other call changes.

- [ ] **Step 2: Write the failing tests**

In `python/managed-console/tests/test_real_control_plane.py`, in `test_a_viewer_reads_the_set_its_revisions_and_the_audit_trail` change the sets assertion to ignore scratch sets (they appear once later tests create them, and vera is a viewer of every mapped set):

```python
    sets = client.get("/api/managed/sets").json()["items"]
    assert [(s["name"], s["generation"]) for s in sets if s["name"] == SET_NAME] == [(SET_NAME, 2)]
```

Add `import json` to the imports and `from real_stack import SET_NAME, ...` already exists; add `variant` to that import line (`from real_stack import SET_NAME, PgServer, RealStack, postgres_17, real_stack, variant`). Then append:

```python
def send(client: TestClient, method: str, path: str, *, body: Any = None, if_match: str | None = None) -> Any:
    """A mutation as the SPA sends it: the console header, the session's CSRF token, the exact Origin and a JSON body."""
    token = client.get("/api/auth/session").json()["csrf_token"]
    headers = {"Origin": ORIGIN, "X-ZAAF-Console": "1", "X-CSRF-Token": token, "Content-Type": "application/json"}
    if if_match is not None:
        headers["If-Match"] = if_match
    return client.request(method, "/api/managed" + path, content=json.dumps({} if body is None else body), headers=headers)


def test_an_editor_edits_validates_and_a_publisher_publishes_through_the_console(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    ed, pub = as_user("ed"), as_user("pub")
    empty = ed.get(f"/api/managed/sets/{set_id}/draft")
    assert empty.status_code == 200 and empty.headers["etag"] == '"0"'
    assert empty.json()["document"] is None and empty.json()["content_sha256"] is None and empty.json()["validation"] is None

    saved = send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(7)}, if_match='"0"')
    assert saved.status_code == 200 and saved.headers["etag"] == '"1"'
    assert saved.json()["version"] == 1 and saved.json()["updated_by"] == "ed" and len(saved.json()["content_sha256"]) == 64

    stale = send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(8)}, if_match='"0"')
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict" and stale.headers["etag"] == '"1"'
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(8)}).status_code == 428  # If-Match is required

    checked = send(ed, "POST", f"/sets/{set_id}/draft/validate", if_match='"1"')
    assert checked.status_code == 200
    verdict = checked.json()
    assert verdict["valid"] is True and verdict["draft_version"] == 1 and verdict["validation_scope"] == "static"
    assert verdict["content_sha256"] == saved.json()["content_sha256"] and verdict["errors"] == []
    again = ed.get(f"/api/managed/sets/{set_id}/draft").json()
    assert again["validation"]["valid"] is True and again["content_sha256"] == verdict["content_sha256"]  # the hash rule: stored for this content

    assert send(ed, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"').status_code == 403  # an editor cannot publish
    published = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"')
    assert published.status_code == 201 and published.headers["etag"] == '"1"'
    body = published.json()
    assert body["generation"] == 1 and body["published_by"] == "pub" and body["content_sha256"] == verdict["content_sha256"]
    assert body["rollout"]["mode"] == "canary" and body["rollout"]["state"] in ("canary", "promoted", "blocked")
    assert {"cohort_size", "soak_seconds"} <= set(body["rollout"])

    rows = pub.get(f"/api/managed/audit?set_id={set_id}&limit=50").json()["items"]
    actors = {(row["action"], row["actor"]) for row in rows}
    assert {("draft.update", "ed"), ("draft.validate", "ed"), ("revision.publish", "pub")} <= actors  # the user's own sub, never a service identity


def test_the_conflicts_of_publish_are_the_codes_the_console_maps(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    ed, pub = as_user("ed"), as_user("pub")
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 0}, if_match='"0"').json()["code"] == "draft_empty"
    send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(1)}, if_match='"0"')
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"').json()["code"] == "not_validated"
    send(ed, "POST", f"/sets/{set_id}/draft/validate")
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 0}, if_match='"0"').json()["code"] == "version_conflict"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}).json()["code"] == "precondition_required"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match="W/\"0\"").json()["code"] == "if_match_invalid"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"3"').json()["code"] == "generation_conflict"
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"0"').status_code == 201
    equal = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1}, if_match='"1"')
    assert equal.status_code == 409 and equal.json()["code"] == "no_changes"  # the same content as generation 1

    invalid = {**variant(2), "spec": {"nonsense": True}}
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": invalid}, if_match='"1"').status_code == 200
    bad = send(ed, "POST", f"/sets/{set_id}/draft/validate").json()
    assert bad["valid"] is False and bad["errors"] and {"code", "pointer", "message"} <= set(bad["errors"][0])
    assert send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": 2}, if_match='"1"').json()["code"] == "not_validated"
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": 5}, if_match='"2"').json()["code"] == "request_invalid"


def test_set_creation_is_for_the_global_admin_and_a_name_is_taken_once(stack: RealStack, as_user: Any) -> None:
    root, adm, pub = as_user("root"), as_user("adm"), as_user("pub")
    for client in (adm, pub):  # an admin of one set is not a global admin
        refused = send(client, "POST", "/sets", body={"name": "scratch-8"})
        assert refused.status_code == 403 and refused.json()["code"] == "forbidden" and refused.json()["required_role"] == "admin"
    made = send(root, "POST", "/sets", body={"name": "scratch-8"})
    assert made.status_code == 201 and made.json()["name"] == "scratch-8" and made.json()["generation"] == 0 and made.json()["draft_version"] == 0
    assert "location" not in made.headers
    assert send(root, "POST", "/sets", body={"name": "scratch-8"}).json()["code"] == "deployment_set_exists"
    assert send(root, "POST", "/sets", body={"name": "Not Valid"}).status_code == 422
    assert [row["action"] for row in root.get("/api/managed/audit?action=deployment_set.create").json()["items"]][:1] == ["deployment_set.create"]


def test_the_role_matrix_of_the_five_new_calls_is_the_control_planes_and_is_shown_as_is(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    ed = as_user("ed")
    assert send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(3)}, if_match='"0"').status_code == 200
    ed_validate = send(ed, "POST", f"/sets/{set_id}/draft/validate")
    assert ed_validate.status_code == 200
    # who may do what: (user, route) -> expected status
    expected = {
        ("vera", "draft_get"): 403, ("vera", "draft_put"): 403, ("vera", "validate"): 403, ("vera", "publish"): 403, ("vera", "create"): 403,
        ("ed", "draft_get"): 200, ("ed", "draft_put"): 200, ("ed", "validate"): 200, ("ed", "publish"): 403, ("ed", "create"): 403,
        ("pub", "draft_get"): 200, ("pub", "draft_put"): 200, ("pub", "validate"): 200, ("pub", "publish"): 201, ("pub", "create"): 403,
        ("adm", "draft_get"): 200, ("adm", "publish"): 412, ("adm", "create"): 403,  # 412: pub already moved the generation to 1
        ("root", "draft_get"): 200, ("root", "publish"): 412, ("root", "create"): 409,  # 409: the name exists
        ("nobody", "draft_get"): 403, ("nobody", "publish"): 403, ("nobody", "create"): 403,
    }
    version = 1
    results: dict[tuple[str, str], int] = {}
    for sub in ("vera", "ed", "pub", "adm", "root", "nobody"):
        client = as_user(sub)
        calls = {
            "draft_get": lambda: client.get(f"/api/managed/sets/{set_id}/draft"),
            "draft_put": lambda: send(client, "PUT", f"/sets/{set_id}/draft", body={"document": variant(3)}, if_match=f'"{version}"'),
            "validate": lambda: send(client, "POST", f"/sets/{set_id}/draft/validate"),
            "publish": lambda: send(client, "POST", f"/sets/{set_id}/publish", body={"draft_version": version}, if_match='"0"'),
            "create": lambda: send(client, "POST", "/sets", body={"name": name}),
        }
        for key in ("draft_get", "draft_put", "validate", "publish", "create"):
            if (sub, key) not in expected:
                continue
            response = calls[key]()
            results[(sub, key)] = response.status_code
            if response.status_code == 200 and key == "draft_put":
                version = response.json()["version"]
            if response.status_code == 403:  # a 403 of the control plane is passed on whole, and never ends the session
                assert response.json()["code"] == "forbidden" and response.json()["required_role"] in ("viewer", "editor", "publisher", "admin")
            assert client.get("/api/auth/session").status_code == 200, (sub, key)
    assert results == {k: v for k, v in expected.items() if k in results}
    assert len(results) == len(expected) - sum(1 for k in expected if k not in results)


def test_publish_with_a_rollout_option_is_refused_by_the_console_and_leaves_no_audit_row(stack: RealStack, as_user: Any) -> None:
    name, set_id = stack.fresh_set()
    ed, adm = as_user("ed"), as_user("adm")
    send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": variant(4)}, if_match='"0"')
    send(ed, "POST", f"/sets/{set_id}/draft/validate")
    before = adm.get(f"/api/managed/audit?set_id={set_id}&limit=200").json()["items"]
    refused = send(adm, "POST", f"/sets/{set_id}/publish", body={"draft_version": 1, "rollout": {"mode": "immediate"}}, if_match='"0"')
    assert refused.status_code == 403 and refused.json()["code"] == "step_up_required"
    assert adm.get(f"/api/managed/audit?set_id={set_id}&limit=200").json()["items"] == before  # it never reached the control plane
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 0


def test_a_viewer_cannot_read_the_draft_and_the_session_stays(stack: RealStack, as_user: Any) -> None:
    client = as_user("vera")
    denied = client.get(f"/api/managed/sets/{stack.set_id}/draft")
    assert denied.status_code == 403 and denied.json()["required_role"] == "editor"
    assert client.get("/api/managed/me").status_code == 200
```

The expected-status table in the role-matrix test is read from `rbac.py` and `publish.py`: `set_access("editor")` on the draft routes and validate, `set_access("publisher")` on publish, `caller.global_role() != "admin"` on creation. The `adm` row has no `draft_put` or `validate` entries because they are covered by `ed` and `pub`; the loop skips an entry the table does not list.

- [ ] **Step 3: Run the tests and watch them fail**

Run: `cd python/managed-console && ZAAF_MANAGED_REAL=1 python -m pytest tests/test_real_control_plane.py -q -W error -x 2>&1 | tail -15`
Expected before Task 1 is in: 404 `not_found` on the draft routes. With Task 1 in, the first run can only fail where the table above guessed a status wrongly; fix the table to what the real control plane answers and re-run (the table is the test's claim about the control plane, so it must match `rbac.py` and `publish.py`, not the other way round).

- [ ] **Step 4: Run the whole real suite**

Run: `cd python/managed-console && ZAAF_MANAGED_REAL=1 python -m pytest tests/test_real_control_plane.py -q -W error 2>&1 | tail -4`
Expected: all pass (the first run builds a throwaway PostgreSQL 17 cluster, about 15 s).

- [ ] **Step 5: Commit**

```bash
git add python/managed-console/tests/real_stack.py python/managed-console/tests/test_real_control_plane.py
git commit -m "test(console-server): draft, validate, publish and set creation against the real control plane"
```

---

### Task 3: Carry-overs that change no behaviour: oversized files, abort signals, dead code

Plan decisions 12, 13 and 15. This task runs before any feature so that every later task extends files that are already small, polling hooks that can be cancelled and code that has callers. Nothing a user can see changes, and every existing test passes unchanged.

**Files:**
- Create: `apps/web-console/src/managed/SignInPages.tsx`, `apps/web-console/src/managed/ManagedHeader.tsx`, `apps/web-console/src/pages/managed/nodesView.tsx`, `apps/web-console/src/pages/managed/RolloutParts.tsx`, `apps/web-console/src/managed/fileSize.test.ts`, `apps/web-console/src/managed/abort.test.tsx`
- Modify: `apps/web-console/src/managed/ManagedRoot.tsx`, `apps/web-console/src/pages/managed/NodesPanel.tsx`, `apps/web-console/src/pages/managed/RolloutDetailPage.tsx`, `apps/web-console/src/managed/ManagedApi.ts`, `apps/web-console/src/managed/usePolled.ts`, `apps/web-console/src/managed/usePaged.ts`, `apps/web-console/src/managed/ManagedContext.tsx`, `apps/web-console/src/managed/managedPaths.ts`, `apps/web-console/src/managed/managedPaths.test.ts`, and the three `usePaged` callers (`RevisionsTab.tsx`, `RolloutsTab.tsx`, `ActivityManagedPage.tsx`)

**Interfaces:**
- Consumes: U3m-a modules as they are on `main`.
- Produces:
  - `ManagedApi.ts`: `ReadOptions.signal?: AbortSignal`; `class Aborted extends Error` (a read the caller cancelled; never shown, never counted as a missed poll).
  - `usePolled`: the fetcher receives `{ poll?: true, signal: AbortSignal }`; a superseded request and every request still out at unmount or key change is aborted.
  - `usePaged`: `load(before, read)` where `read` is `{ signal }`; callers pass it on.
  - `SignInPages.tsx` exports `AccessStaleBanner`, `SignInPage`, `SessionEndedPanel`, `FailedPage`, `SetNotFoundPage`; `ManagedHeader.tsx` exports `ManagedHeader`; `nodesView.tsx` and `RolloutParts.tsx` export what `NodesPanel` and `RolloutDetailPage` used locally. `ManagedRoot.tsx` keeps exporting `ManagedRoot`, `loginHref`, `ACCESS_REFETCH_AFTER_MS`; `NodesPanel.tsx` keeps exporting `NodesPanel` and `histogram`; `RolloutDetailPage.tsx` keeps exporting `RolloutDetailPage`, `ROLLOUT_POLL_MS`, `isSettled`, `progressSteps`.
  - Removed: `useManagedSession`, and the path constants `setHomePath`, `policyTabPath`, `apiGatewayManagedPath`, `activityPath`, `settingsPath`. Added: `reviewTabPath = '/configuration/review'`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/fileSize.test.ts`:

```ts
import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

/** The files the U3m-a reviews named as over the 400-line limit. They are split before U3m-b extends them. */
const FILES = [
  'src/managed/ManagedRoot.tsx',
  'src/pages/managed/NodesPanel.tsx',
  'src/pages/managed/RolloutDetailPage.tsx',
];

describe('file size', () => {
  it.each(FILES)('%s is at most 400 lines', (file) => {
    const lines = readFileSync(file, 'utf8').split('\n').length;
    expect(lines).toBeLessThanOrEqual(400);
  });
});
```

Create `apps/web-console/src/managed/abort.test.tsx`:

```tsx
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Aborted, createManagedHttpApi, type ReadOptions } from './ManagedApi';
import { usePaged } from './usePaged';
import { usePolled } from './usePolled';

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

describe('abort plumbing', () => {
  it('rejects a read with Aborted when the caller cancels it, and tells fetch to stop', async () => {
    let seen: AbortSignal | undefined;
    const fetchImpl = vi.fn(async (_url: string, init?: RequestInit) => {
      seen = init?.signal ?? undefined;
      return new Promise<Response>((_, reject) => seen?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))));
    });
    const api = createManagedHttpApi(fetchImpl as unknown as typeof fetch);
    const controller = new AbortController();
    const pending = api.getMe({ signal: controller.signal });
    controller.abort();
    await expect(pending).rejects.toBeInstanceOf(Aborted);
    expect(seen?.aborted).toBe(true);
  });

  it('rejects at once with Aborted when the signal is already aborted, without calling fetch', async () => {
    const fetchImpl = vi.fn();
    const api = createManagedHttpApi(fetchImpl as unknown as typeof fetch);
    const controller = new AbortController();
    controller.abort();
    await expect(api.getMe({ signal: controller.signal })).rejects.toBeInstanceOf(Aborted);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it('aborts the request that refresh() supersedes, and ignores its answer', async () => {
    const signals: AbortSignal[] = [];
    const fetcher = vi.fn((read: ReadOptions) => {
      signals.push(read.signal!);
      return new Promise<string>((resolve, reject) => {
        read.signal!.addEventListener('abort', () => reject(new Aborted()));
        if (signals.length > 1) resolve('second');
      });
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    expect(signals).toHaveLength(1);
    await act(async () => void result.current.refresh());
    expect(signals[0]!.aborted).toBe(true);
    expect(result.current).toMatchObject({ data: 'second', failures: 0, stale: false });
  });

  it('aborts what is still out at unmount and counts no missed poll for it', async () => {
    let signal: AbortSignal | undefined;
    const fetcher = vi.fn((read: ReadOptions) => {
      signal = read.signal;
      return new Promise<string>((_, reject) => read.signal!.addEventListener('abort', () => reject(new Aborted())));
    });
    const { unmount } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    unmount();
    expect(signal?.aborted).toBe(true);
  });

  it('keeps the poll mark next to the signal', async () => {
    const seen: ReadOptions[] = [];
    const fetcher = vi.fn(async (read: ReadOptions) => {
      seen.push(read);
      return 1;
    });
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    await tick(5000);
    expect(seen[0]!.poll).toBeUndefined();
    expect(seen[1]!.poll).toBe(true);
    expect(seen.every((read) => read.signal instanceof AbortSignal)).toBe(true);
  });

  it('gives usePaged a signal that is aborted when the key changes', async () => {
    const signals: AbortSignal[] = [];
    const load = vi.fn((_before: number | undefined, read: { signal: AbortSignal }) => {
      signals.push(read.signal);
      return new Promise<never>(() => undefined);
    });
    const { rerender } = renderHook(({ key }) => usePaged<{ id: number }>(load, key, (row) => row.id), { initialProps: { key: 'a' } });
    await tick(0);
    rerender({ key: 'b' });
    await tick(0);
    expect(signals[0]!.aborted).toBe(true);
    expect(signals[1]!.aborted).toBe(false);
  });
});
```

In `managedPaths.test.ts` add inside the `describe`:

```ts
  it('has the review tab path and no constant nobody uses', async () => {
    const paths = await import('./managedPaths');
    expect(paths.reviewTabPath).toBe('/configuration/review');
    for (const gone of ['setHomePath', 'policyTabPath', 'apiGatewayManagedPath', 'activityPath', 'settingsPath']) {
      expect(Object.keys(paths)).not.toContain(gone);
    }
  });
```

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/fileSize.test.ts src/managed/abort.test.tsx src/managed/managedPaths.test.ts 2>&1 | tail -20`
Expected: the three file-size cases fail (434, 413 and 448 lines), `Aborted` is not exported, and `reviewTabPath` is undefined.

- [ ] **Step 3: Split the three files**

Write the helper to a temporary place (it is not committed):

```bash
cat > "${TMPDIR:-/tmp}/move_chunks.py" <<'PY'
"""Moves named top-level declarations from SRC to a new module DEST in the same directory.
Usage: move_chunks.py SRC DEST NAME... [+NAME...]   (+NAME is copied, not moved)"""
import re
import sys

src_path, dest_path, *args = sys.argv[1:]
moves = [a for a in args if not a.startswith("+")]
copies = [a[1:] for a in args if a.startswith("+")]
lines = open(src_path).read().split("\n")
DECL = re.compile(r"^(?:export\s+)?(?:async\s+)?(function|const|interface|type)\s+(\w+)")
START = re.compile(r"^(/\*\*|export |function |async function |const |interface |type |import )")

starts = [0]
for i in range(1, len(lines)):
    prev = lines[i - 1].strip()
    if (
        lines[i]
        and START.match(lines[i])
        and not prev.endswith("*/")
        and not prev.startswith("//")
        and (prev == "" or lines[i - 1][:1] in ("}", ")") or prev.endswith(";"))
    ):
        starts.append(i)
starts.append(len(lines))
chunks = [lines[a:b] for a, b in zip(starts, starts[1:])]


def decl(chunk):
    for line in chunk:
        m = DECL.match(line)
        if m:
            return m.group(1), m.group(2)
    return None, None


is_import = lambda c: c[0].startswith("import ")  # noqa: E731
named = {decl(c)[1]: c for c in chunks if not is_import(c)}
missing = [n for n in moves + copies if n not in named]
if missing:
    sys.exit(f"not found: {missing}")
moved = [named[n] for n in moves]
kept = [c for c in chunks if not any(c is m for m in moved)]


def export(chunk):
    out = list(chunk)
    for i, line in enumerate(out):
        if DECL.match(line):
            out[i] = line if line.startswith("export ") else "export " + line
            break
    return out


text = lambda cs: "\n".join("\n".join(c).rstrip() for c in cs)  # noqa: E731
imports = [c for c in chunks if is_import(c)]
dest_chunks = [named[n] for n in copies] + [export(c) for c in moved]
open(dest_path, "w").write(text(imports) + "\n\n" + "\n\n".join("\n".join(c).rstrip() for c in dest_chunks) + "\n")

rest = "\n".join("\n".join(c) for c in kept if not is_import(c))
import_names = []
for n in moves:
    if re.search(r"\b" + n + r"\b", rest):
        import_names.append(("type " if decl(named[n])[0] in ("interface", "type") else "") + n)
module = "./" + dest_path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
new_import = [f"import {{ {', '.join(sorted(import_names, key=lambda s: s.replace('type ', '')))} }} from '{module}';"] if import_names else []
last = max(i for i, c in enumerate(kept) if is_import(c))
kept = kept[: last + 1] + [new_import] * bool(new_import) + kept[last + 1 :]
out, previous_import = [], True
for c in kept:
    if out:
        out.append("\n" if (is_import(c) and previous_import) or c is new_import else "\n\n")
    out.append("\n".join(c).rstrip())
    previous_import = is_import(c) or c is new_import
open(src_path, "w").write("".join(out) + "\n")
print("moved:", ", ".join(moves))
PY
```

Run it for the three files (from `apps/web-console`):

```bash
M="${TMPDIR:-/tmp}/move_chunks.py"
python3 $M src/managed/ManagedRoot.tsx src/managed/SignInPages.tsx AccessStaleBanner SignInPage SessionEndedPanel FailedPage SetNotFoundPage
python3 $M src/managed/ManagedRoot.tsx src/managed/ManagedHeader.tsx ManagedHeader
python3 $M src/pages/managed/NodesPanel.tsx src/pages/managed/nodesView.tsx +t Entry finite histogram Revision revisionOf sameRevision Result NodeView text readNode Listing asNext readListing Connection LastResult revisionText
python3 $M src/pages/managed/RolloutDetailPage.tsx src/pages/managed/RolloutParts.tsx +t COUNT_KEYS Counts readCounts isSettled targetText explanation StepId StepState progressSteps stepWord ResultCell rowKeys
```

Each prints `moved: …`. Now fix the imports. The moved code kept the full import list of its source, so each file has imports it no longer uses. Run `pnpm exec tsc -p tsconfig.json --noEmit 2>&1 | grep -E "TS6133|TS6192|TS2304|TS2305"` and, for every `TS6133`/`TS6192` line (an unused import), delete that name (or the whole import line when every name is unused) in the file the line names; a `TS2304` ("cannot find name") means the file needs an import its source had: copy it from the original import block (`git show HEAD:<path>`). Repeat until the command prints nothing.

Then add the two re-exports the existing tests rely on, directly under the new import lines:

```ts
// in src/pages/managed/NodesPanel.tsx
export { histogram } from './nodesView';
// in src/pages/managed/RolloutDetailPage.tsx
export { isSettled, progressSteps } from './RolloutParts';
```

If `NodesPanel.tsx` or `RolloutDetailPage.tsx` already imports `histogram`, `isSettled` or `progressSteps` from the new module for its own use, keep both the import and the re-export. In `ManagedRoot.tsx` the managed header and the pages are imported by name (`import { ManagedHeader } from './ManagedHeader'; import { AccessStaleBanner, FailedPage, SessionEndedPanel, SetNotFoundPage, SignInPage } from './SignInPages';`); the script added them.

- [ ] **Step 4: Plumb the abort signal**

In `apps/web-console/src/managed/ManagedApi.ts`:

1. Add after the `READ_TIMEOUT_MS` constant:

```ts
/** The caller cancelled the read (a newer request replaced it, or the page went away). Never shown, never a missed poll. */
export class Aborted extends Error {
  constructor() {
    super('The request was cancelled.');
    this.name = 'Aborted';
  }
}
```

2. Change `ReadOptions` to:

```ts
export interface ReadOptions {
  poll?: boolean;
  /** Cancels the read: fetch is told to stop and the call rejects with `Aborted`. */
  signal?: AbortSignal;
}
```

3. Replace the `call` function inside `createManagedHttpApi` with:

```ts
  /** One request with a deadline over the whole exchange; on the deadline, or when `external` aborts, the fetch is aborted. */
  async function call(method: string, path: string, headers: Record<string, string> = {}, external?: AbortSignal): Promise<{ data: unknown; response: Response }> {
    if (external?.aborted) throw new Aborted();
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new TimedOut());
      }, READ_TIMEOUT_MS);
    });
    let onAbort: (() => void) | undefined;
    const cancelled = new Promise<never>((_, reject) => {
      onAbort = () => {
        controller.abort();
        reject(new Aborted());
      };
      external?.addEventListener('abort', onAbort, { once: true });
    });
    try {
      return await Promise.race([read(method, path, headers, controller.signal), deadline, cancelled]);
    } finally {
      clearTimeout(timer);
      if (onAbort) external?.removeEventListener('abort', onAbort);
    }
  }
```

4. Pass the signal in `get`, `getRollout`: replace

```ts
  const get = async <T>(path: string, options?: ReadOptions): Promise<T> => (await call('GET', path, pollHeaders(options))).data as T;
```

with

```ts
  const get = async <T>(path: string, options?: ReadOptions): Promise<T> => (await call('GET', path, pollHeaders(options), options?.signal)).data as T;
```

and in `getRollout` replace `call('GET', `${set(id)}/rollouts/${seg(rolloutId)}`, pollHeaders(options))` with `call('GET', `${set(id)}/rollouts/${seg(rolloutId)}`, pollHeaders(options), options?.signal)`.

In `apps/web-console/src/managed/usePolled.ts`:

1. Add `import { Aborted } from './ManagedApi';` next to the `ReadOptions` import (change it to `import { Aborted, type ReadOptions } from './ManagedApi';`).
2. Inside the effect, after `let newest: Promise<void> = Promise.resolve();` add `const outstanding = new Set<AbortController>();`.
3. In `execute`, replace

```ts
      const mine = ++sequence;
      inFlight += 1;
      try {
        const data = await latest.current.fetcher(mode === 'poll' || mode === 'restart' ? { poll: true } : {});
```

with

```ts
      const mine = ++sequence;
      // The answer of an older request is ignored anyway: stop it instead of letting it finish.
      for (const older of outstanding) older.abort();
      const controller = new AbortController();
      outstanding.add(controller);
      inFlight += 1;
      try {
        const data = await latest.current.fetcher(mode === 'poll' || mode === 'restart' ? { poll: true, signal: controller.signal } : { signal: controller.signal });
```

4. In the `catch (error) {` block add as its first statement after the `if (!alive || mine !== sequence) return;` line: `if (error instanceof Aborted) return;`.
5. In `finally { inFlight -= 1; }` make it `finally { inFlight -= 1; outstanding.delete(controller); }`.
6. In the effect's cleanup abort what is still out. The abort handlers run asynchronously, after `alive` is false, which is what the `!alive` guard needs, so the loop goes after `alive = false;`:

```ts
    return () => {
      alive = false;
      for (const request of outstanding) request.abort();
      clearTimeout(timer);
```

7. Update the doc comment of `usePolled`: after "pass the options on to the API call" add "The options also carry an `AbortSignal`: pass them on, and the read stops when it is superseded or the page goes away."

In `apps/web-console/src/managed/usePaged.ts`:

1. `import type { ReadOptions } from './ManagedApi';` and change the `load` parameter type to `(before: number | undefined, read: Required<Pick<ReadOptions, 'signal'>>) => Promise<Page<T>>`.
2. Add `const controller = useRef<AbortController | null>(null);` after `const refreshing = useRef(false);`.
3. In the first effect, replace `latest.current.load(undefined).then(` with

```ts
    controller.current?.abort();
    const mineController = new AbortController();
    controller.current = mineController;
    latest.current.load(undefined, { signal: mineController.signal }).then(
```

and the effect's cleanup with

```ts
    return () => {
      alive = false;
      mineController.abort();
    };
```

4. In `loadMore`, replace `const page = await latest.current.load(cursor);` with `const page = await latest.current.load(cursor, { signal: controller.current?.signal ?? new AbortController().signal });`.
5. A rejected `Aborted` of the first-page read happens only after `alive` is false, so the existing guards ignore it; in `loadMore`'s `catch`, add `if (error instanceof Aborted) return;` as the first line (import `Aborted` as a value: `import { Aborted, type ReadOptions } from './ManagedApi';`).

In the three callers pass the signal through: `RevisionsTab.tsx`: `(before, read) => session.api.listRevisions(set.id, { before, limit: PAGE }, read)`; `RolloutsTab.tsx`: `(before, read) => session.api.listRollouts(set.id, { before, limit: PAGE }, read)`; `ActivityManagedPage.tsx`: `async (before, read) => readAuditPage(await session.api.listAudit({ ...query, before, limit: PAGE }, read))`.

- [ ] **Step 5: Remove the dead code**

In `ManagedContext.tsx` delete `useManagedSession` (the function only; the interface and the context stay) and its one-line doc comment:

```ts
export function useManagedSession(): ManagedSessionValue | null {
  return useContext(ManagedSessionContext);
}
```

In `managedPaths.ts` delete the lines defining `setHomePath`, `policyTabPath`, `apiGatewayManagedPath`, `activityPath` and `settingsPath`, and add after `rolloutsTabPath`: `export const reviewTabPath = '/configuration/review';`. `ConfigurationLayout.tsx` redirects with a literal in `managedRoutes.tsx` (`<Navigate to="review" replace />`); leave it.

`allowed` and `CAPABILITY_ROLE` stay: Tasks 9, 10, 15 call `allowed` (the editor guard, the publish gate and the New deployment set button). The entries only U3m-c uses stay in the table, which `roles.test.ts` pins to spec section 7.

- [ ] **Step 6: Run the tests and watch them pass**

Run: `cd apps/web-console && pnpm exec tsc -p tsconfig.json --noEmit && pnpm exec eslint src/managed src/pages/managed && pnpm exec vitest run src/managed src/pages/managed 2>&1 | tail -8`
Expected: no type or lint output; `Test Files … passed`, no failures (the new tests included). The flaky `RuntimeUi.test.tsx` case named in U3m-a's decision 14 is outside these folders.

Run the whole suite once: `pnpm test 2>&1 | tail -5`. Expected: all pass (rerun `src/local/RuntimeUi.test.tsx` alone if only that known case fails).

- [ ] **Step 7: Commit**

```bash
git add apps/web-console/src
git commit -m "refactor(console): split the three oversized managed files, plumb abort signals through the readers, drop dead code"
```

---

### Task 4: A precompiled standalone schema validator (no `eval`, no `new Function`)

Plan decisions 10 and 14, the first carry-over of the U3m-a reviews, spec §17.2 and D18. `schemaCheck.ts` builds its Ajv validator with `new Function` the first time a draft is checked. The managed console's CSP (`script-src 'self'`) forbids that, and from this part on every editor in the managed console checks a draft on every keystroke. The validator is therefore generated at build time with `ajv/dist/standalone`, committed, checked for staleness by `pnpm build`, and a test imports and runs it under a `Function` and an `eval` that throw.

**Files:**
- Create: `apps/web-console/scripts/gen-validator.mjs`, `apps/web-console/scripts/check-chunks.mjs`, `apps/web-console/src/schema/generated/nativeValidator.js` (generated), `apps/web-console/src/schema/generated/nativeValidator.d.ts`, `apps/web-console/src/schema/schemaCheck.csp.test.ts`, `apps/web-console/src/schema/nativeValidator.parity.test.ts`
- Modify: `apps/web-console/src/schema/schemaCheck.ts`, `apps/web-console/src/schema/schemaCheck.test.ts`, `apps/web-console/package.json`, `apps/web-console/eslint.config.js`, `apps/web-console/vite.config.ts`

**Interfaces:**
- Consumes: `contracts/config/native-v1alpha1.schema.json`, `ajv` 8.20 (already a dependency).
- Produces:
  - `src/schema/generated/nativeValidator.js`: `export default function validate(data: unknown): boolean` with `validate.errors: ErrorObject[] | null` (Ajv's own standalone output; its `$defs` are separate functions, exactly as the runtime-compiled validator had them, so `schemaPath` values are the same).
  - `scripts/gen-validator.mjs [--check]`, `scripts/check-chunks.mjs`; package scripts `gen:validator`, `check:validator`, `check:chunks`.
  - `checkSchema`, `SchemaIssue`, `valueAt`, `unchangedIssues`, `issuesUnder`, `POLICY_KINDS`, `FILTER_TYPES`, `PLUGIN_KINDS` keep their signatures; `checkSchema` no longer needs Ajv's compiler.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/schema/schemaCheck.csp.test.ts`:

```ts
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { loadExampleConfig } from '../draft/example';

/**
 * The managed console server's Content-Security-Policy has no 'unsafe-eval': `new Function(...)`, `Function(...)` and
 * `eval(...)` throw. Importing the schema check and running it, on a good draft and on a bad one, must not call any
 * of them (spec 17.2, D18).
 */
describe('the schema check under a policy that forbids code generation', () => {
  const original = { Function: globalThis.Function, eval: globalThis.eval };
  const refuse = () => {
    throw new EvalError('Code generation from strings disallowed for this context');
  };

  beforeEach(() => {
    vi.resetModules();
    globalThis.Function = new Proxy(original.Function, { construct: refuse, apply: refuse });
    globalThis.eval = refuse as typeof eval;
  });
  afterEach(() => {
    globalThis.Function = original.Function;
    globalThis.eval = original.eval;
  });

  it('loads the module', async () => {
    await expect(import('./schemaCheck')).resolves.toBeDefined();
  });

  it('accepts the bundled example and reports a missing field and an unknown one', async () => {
    const { checkSchema } = await import('./schemaCheck');
    expect(checkSchema(loadExampleConfig())).toEqual([]);
    const broken = loadExampleConfig() as unknown as { spec: { routes: Record<string, unknown>[]; backends: Record<string, unknown>[] } };
    delete broken.spec.routes[0]!.listener_id;
    broken.spec.backends[0]!.colour = 'purple';
    const found = checkSchema(broken);
    expect(found).toContainEqual({ code: 'schema.required', pointer: '/spec/routes/0/listener_id', message: 'This field is required.' });
    expect(found).toContainEqual({ code: 'schema.unknown_field', pointer: '/spec/backends/0/colour', message: 'Unknown field "colour".' });
  });

  it('still refuses code generation (the test is not vacuous)', () => {
    expect(() => new Function('return 1')).toThrow(EvalError);
    expect(() => eval('1')).toThrow(EvalError);
  });
});
```

Create `apps/web-console/src/schema/nativeValidator.parity.test.ts`:

```ts
import Ajv2020 from 'ajv/dist/2020';
import { describe, expect, it } from 'vitest';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
import { loadExampleConfig } from '../draft/example';
import validate from './generated/nativeValidator';

/** The same options as `scripts/gen-validator.mjs`; a test may use the Function constructor, the application may not. */
const runtime = new Ajv2020({ allErrors: true, strict: true, strictRequired: false }).compile(schema);

type Doc = { spec: { routes: Record<string, unknown>[]; backends: Record<string, unknown>[]; listeners: Record<string, unknown>[]; policies: Record<string, unknown>[] } };
const variants: [string, (doc: Doc) => unknown][] = [
  ['the example', (doc) => doc],
  ['a missing route field', (doc) => (delete doc.spec.routes[0]!.listener_id, doc)],
  ['an unknown backend field', (doc) => ((doc.spec.backends[0]!.colour = 'purple'), doc)],
  ['a wrong type', (doc) => ((doc.spec.routes[0]!.id as unknown) = 5, doc)],
  ['no listeners', (doc) => ((doc.spec.listeners as unknown[]) = [], doc)],
  ['a bad policy kind', (doc) => ((doc.spec.policies as unknown[]) = [{ id: 'p', kind: 'nope' }], doc)],
  ['a policy without its parts', (doc) => ((doc.spec.policies as unknown[]) = [{ id: 'p', kind: 'jwt' }], doc)],
  ['a non-object document', () => 5],
  ['null', () => null],
  ['an empty object', () => ({})],
];

describe('the generated validator and the runtime-compiled one', () => {
  it.each(variants)('agree on %s: verdict, every error and every schemaPath', (_name, make) => {
    const document = make(loadExampleConfig() as unknown as Doc);
    const a = validate(document);
    const b = runtime(document);
    expect(a).toBe(b);
    expect(validate.errors ?? []).toEqual(runtime.errors ?? []);
  });
});
```

In `src/schema/schemaCheck.test.ts` delete the whole final `describe('loading the module under a policy that forbids eval', …)` block (the new test file replaces it) and remove `vi` from the first import line if `tsc` then reports it unused.

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/schema/schemaCheck.csp.test.ts src/schema/nativeValidator.parity.test.ts 2>&1 | tail -15`
Expected: the parity test fails to resolve `./generated/nativeValidator`; the CSP test's second case fails with `EvalError: Code generation from strings disallowed` (the lazy `new Function` of the old `schemaCheck.ts`).

- [ ] **Step 3: Write the generator and generate the validator**

Create `apps/web-console/scripts/gen-validator.mjs`:

```js
// Generates src/schema/generated/nativeValidator.js: the native config schema compiled to plain JavaScript
// with Ajv's standalone generator, so the browser never needs `new Function` (the managed console's
// Content-Security-Policy forbids it). Options match what schemaCheck.ts used at run time, exactly.
// Usage: node scripts/gen-validator.mjs          (write)
//        node scripts/gen-validator.mjs --check  (fail if the committed file is stale)
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import Ajv2020 from 'ajv/dist/2020.js';
import standaloneCode from 'ajv/dist/standalone/index.js';

const here = dirname(fileURLToPath(import.meta.url));
const appRoot = resolve(here, '..');
const schemaPath = resolve(appRoot, '../../contracts/config/native-v1alpha1.schema.json');
const outPath = resolve(appRoot, 'src/schema/generated/nativeValidator.js');

const schema = JSON.parse(readFileSync(schemaPath, 'utf8'));
// strictRequired is off: the schema's if/then blocks require properties declared on the parent.
const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false, code: { source: true, esm: true } });
const validate = ajv.compile(schema);

const banner =
  '// GENERATED by scripts/gen-validator.mjs from contracts/config/native-v1alpha1.schema.json.\n' +
  '// Do not edit by hand. Run `pnpm gen:validator` after changing the schema.\n';
const output = banner + standaloneCode(ajv, validate);

if (process.argv.includes('--check')) {
  const current = existsSync(outPath) ? readFileSync(outPath, 'utf8') : '';
  if (current !== output) {
    console.error('src/schema/generated/nativeValidator.js is stale. Run `pnpm gen:validator` and commit the result.');
    process.exit(1);
  }
  console.log('The schema validator is up to date.');
} else {
  mkdirSync(dirname(outPath), { recursive: true });
  writeFileSync(outPath, output);
  console.log(`Wrote ${outPath}`);
}
```

Create `apps/web-console/src/schema/generated/nativeValidator.d.ts`:

```ts
import type { ErrorObject } from 'ajv';

/** The native config schema as a function; `errors` is set by the last call, as with any Ajv validator. */
declare const validate: ((data: unknown) => boolean) & { errors: ErrorObject[] | null };
export default validate;
```

In `package.json` set the scripts (add three, change `build`):

```json
    "gen:validator": "node scripts/gen-validator.mjs",
    "check:validator": "node scripts/gen-validator.mjs --check",
    "check:chunks": "node scripts/check-chunks.mjs",
    "build": "node scripts/gen-types.mjs --check && node scripts/gen-validator.mjs --check && tsc -p tsconfig.json && vite build && node scripts/check-chunks.mjs",
```

In `eslint.config.js` change the ignores to `['dist', 'playwright-report', 'test-results', 'src/contract/native-config.ts', 'src/schema/generated']`.

Run: `cd apps/web-console && pnpm gen:validator && head -c 400 src/schema/generated/nativeValidator.js && grep -c "new Function\|eval(" src/schema/generated/nativeValidator.js`
Expected: `Wrote …/nativeValidator.js`, the banner and `"use strict"`/`export` lines, and the count `0`. The generated file imports Ajv runtime helpers (for example `import equal from "ajv/dist/runtime/equal.js"` and `ucs2length`); they are plain functions, not code generators. If the first run prints `require(` instead of `import` lines, the `esm: true` option was not read: check the `Ajv2020` options object above against `node_modules/ajv/dist/standalone/index.d.ts`.

- [ ] **Step 4: Use it in `schemaCheck.ts`**

In `src/schema/schemaCheck.ts` replace the first two import lines and the block from the `// strictRequired is off…` comment through the end of `function validator()` with:

```ts
import type { ErrorObject } from 'ajv';
import validate from './generated/nativeValidator';
```

(delete the `import schema from '../../../../contracts/config/native-v1alpha1.schema.json';` line too, unless `schemaCheck.ts` uses `schema` elsewhere: `grep -n "schema\b" src/schema/schemaCheck.ts` must show no remaining use.) The validator is generated by `scripts/gen-validator.mjs` with the options the old code used; add this comment where the removed block was:

```ts
// The validator is generated at build time (scripts/gen-validator.mjs, Ajv's standalone output): Ajv's compiler
// builds validators with `new Function`, which the managed console server's Content-Security-Policy forbids.
// schemaCheck.csp.test.ts imports and runs this module under a Function and an eval that throw.
```

In `checkSchema` replace `const validate = validator();` with nothing, and `validate(document)` / `validate.errors` stay as they are (the imported function has the same shape).

- [ ] **Step 5: Run the tests, then the build and measure**

Run: `cd apps/web-console && pnpm exec tsc -p tsconfig.json --noEmit && pnpm exec vitest run src/schema 2>&1 | tail -8`
Expected: all schema tests pass, the CSP test included, and the old `schemaCheck.test.ts` cases unchanged.

Create `apps/web-console/scripts/check-chunks.mjs`:

```js
// Prints the size of every JavaScript chunk of the production build and fails when the main chunk is over the
// budget. Vite warns at 800 kB (vite.config.ts); the budget of U3m-b is 790 kB so a regression is caught first.
import { readdirSync, statSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const assets = resolve(dirname(fileURLToPath(import.meta.url)), '../dist/assets');
const BUDGET = 790_000;
const files = readdirSync(assets)
  .filter((name) => name.endsWith('.js'))
  .map((name) => ({ name, bytes: statSync(resolve(assets, name)).size }))
  .sort((a, b) => b.bytes - a.bytes);
for (const { name, bytes } of files.slice(0, 8)) console.log(`${(bytes / 1000).toFixed(2).padStart(9)} kB  ${name}`);
const main = files.find(({ name }) => /^index-.*\.js$/.test(name));
if (!main) {
  console.error('no index-*.js chunk found');
  process.exit(1);
}
if (main.bytes > BUDGET) {
  console.error(`The main chunk is ${(main.bytes / 1000).toFixed(2)} kB, over the ${BUDGET / 1000} kB budget. Split code by route; do not raise the limit.`);
  process.exit(1);
}
console.log(`Main chunk ${(main.bytes / 1000).toFixed(2)} kB, within the ${BUDGET / 1000} kB budget.`);
```

Update the comment in `vite.config.ts` above `build:` by adding one sentence: `U3m-b replaced Ajv's compiler in the main chunk with a generated validator (scripts/gen-validator.mjs) and added scripts/check-chunks.mjs, which fails the build above 790 kB.`

Run: `cd apps/web-console && pnpm build 2>&1 | tail -16 && grep -l "new Function" dist/assets/*.js | head`
Expected: the build ends with `Main chunk NNN.NN kB, within the 790 kB budget.` The printed main chunk is the number to record in the pull request (it was 778.52 kB before this task); `grep -l "new Function"` prints nothing for any chunk that holds the validator (other libraries may mention the string inside a feature test; if a chunk matches, open the match with `grep -o ".\{60\}new Function.\{60\}" <file>` and confirm it is not on the path of a page the managed console loads; the Playwright CSP gate in Task 16 is the final check).
If `check-chunks` fails because the main chunk grew past 790 kB, stop: the generated validator is larger than the compiler it replaced. Do not raise the budget; take the owner decision "move the validator into its own chunk" (end of the plan), which makes `checkSchema` asynchronous for the first call only.

- [ ] **Step 6: Run the whole suite and commit**

Run: `cd apps/web-console && pnpm exec eslint . && pnpm test 2>&1 | tail -5`
Expected: no lint output, all tests pass.

```bash
git add apps/web-console/scripts apps/web-console/src/schema apps/web-console/package.json apps/web-console/eslint.config.js apps/web-console/vite.config.ts
git commit -m "feat(console): check drafts with a precompiled schema validator that needs no eval"
```


---

### Task 5: The write calls, the write error copy and the publish failure classifier

Spec §5.2, §9 and §11, plan decisions 2 and 8. This task gives the SPA its first mutating calls. Nothing renders them yet; later tasks do. It also settles, in one tested function, the question every publish failure raises: did the control plane write a revision or not.

**Files:**
- Create: `apps/web-console/src/managed/ManagedApi.write.test.ts`, `apps/web-console/src/managed/publishFailure.ts`, `apps/web-console/src/managed/publishFailure.test.ts`, `apps/web-console/src/i18n/managedPublish.ts`
- Modify: `apps/web-console/src/managed/ManagedApi.ts`, `apps/web-console/src/managed/types.ts`, `apps/web-console/src/managed/guard.ts`, `apps/web-console/src/managed/guard.test.ts`, `apps/web-console/src/managed/managedErrors.ts`, `apps/web-console/src/managed/managedErrors.test.ts`, `apps/web-console/src/managed/ManagedContext.tsx`, `apps/web-console/src/managed/ManagedRoot.tsx`, `apps/web-console/src/test/fakeManagedApi.ts`

**Interfaces:**
- Consumes: `ApiError`, `NoAnswer`, `TimedOut`, `BackendUnavailable` from `api/client`; `Aborted`, `ReadOptions` from Task 3; the control plane shapes in Global Constraints.
- Produces:
  - `types.ts`: `ValidationError { code; pointer; message }`, `DraftValidation { valid; validation_scope: 'static'; errors; checked_at }`, `DraftRead { set_id; version; document: unknown | null; content_sha256: string | null; updated_by: string | null; updated_at: string; validation: DraftValidation | null }`, `DraftSaved { version; content_sha256; updated_by; updated_at }`, `ValidationRead extends DraftValidation { draft_version; content_sha256 }`, `PublishedRevision extends RevisionSummary { rollout: { id; mode; state; cohort_size; soak_seconds } | null }`.
  - `ManagedApi.ts`: `WRITE_TIMEOUT_MS = 20_000` and five calls, each taking the CSRF token first (as `logout` does): `getDraft(setId, options?)`, `putDraft(csrfToken, setId, document, version)`, `validateDraft(csrfToken, setId, version?)`, `publish(csrfToken, setId, { draftVersion, generation })`, `createSet(csrfToken, name)`.
  - `publishFailure.ts`: `classifyPublishFailure(error): { kind: 'refused' | 'not_published' | 'unknown'; problem: ProblemView }`.
  - `i18n/managedPublish.ts`: `publishStrings` (grows in later tasks) and `writeProblems` (copy for every write-route problem code).
  - `ManagedSessionValue.csrfToken: string`.
  - `fakeManagedApi.ts`: fixtures `draftRead`, `validationRead`, `publishedRevision`, and the five calls on the fake.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/ManagedApi.write.test.ts`:

```ts
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable, TimedOut } from '../api/client';
import { createManagedHttpApi, READ_TIMEOUT_MS, WRITE_TIMEOUT_MS } from './ManagedApi';

const json = (body: unknown, init: ResponseInit = {}) =>
  new Response(JSON.stringify(body), { status: 200, ...init, headers: { 'content-type': 'application/json', ...(init.headers as Record<string, string>) } });

function recorder(answer: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: { url: string; init: RequestInit }[] = [];
  const fetchImpl = (async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return answer(url, init);
  }) as unknown as typeof fetch;
  return { calls, api: createManagedHttpApi(fetchImpl) };
}

const SAVED = { version: 4, content_sha256: 'ab'.repeat(32), updated_by: 'ed', updated_at: '2026-12-21T10:00:00Z' };
const REVISION = {
  set_id: 's',
  generation: 6,
  content_sha256: 'ab'.repeat(32),
  draft_version: 4,
  published_by: 'pub',
  published_at: '2026-12-21T10:01:00Z',
  kind: 'publish',
  rollback_of: null,
  max_stale_seconds: null,
  rollout: { id: 'r1', mode: 'canary', state: 'canary', cohort_size: 2, soak_seconds: 600 },
};

afterEach(() => vi.useRealTimers());

describe('the write calls', () => {
  it('reads the draft like any other read, with the poll mark only when asked', async () => {
    const { api, calls } = recorder(() => json({ set_id: 's', version: 0, document: null, content_sha256: null, updated_by: null, updated_at: '2026-12-21T10:00:00Z', validation: null }));
    await api.getDraft('a b');
    await api.getDraft('S', { poll: true });
    expect(calls.map((c) => c.url)).toEqual(['/api/managed/sets/a%20b/draft', '/api/managed/sets/S/draft']);
    expect(calls[0]!.init.method).toBe('GET');
    expect(calls[0]!.init.headers).toEqual({});
    expect(calls[1]!.init.headers).toEqual({ 'X-ZAAF-Poll': '1' });
  });

  it('saves the draft with PUT, the document in a one-key body, and the version in If-Match', async () => {
    const { api, calls } = recorder(() => json(SAVED));
    const saved = await api.putDraft('csrf-1', 'S', { version: 1 }, 3);
    expect(saved).toEqual(SAVED);
    const [call] = calls;
    expect(call!.url).toBe('/api/managed/sets/S/draft');
    expect(call!.init.method).toBe('PUT');
    expect(call!.init.credentials).toBe('same-origin');
    expect(call!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1', 'Content-Type': 'application/json', 'If-Match': '"3"' });
    expect(JSON.parse(call!.init.body as string)).toEqual({ document: { version: 1 } });
  });

  it('validates with POST and no body; the version is sent only when given', async () => {
    const answer = { draft_version: 4, content_sha256: 'ab'.repeat(32), valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-21T10:00:00Z' };
    const { api, calls } = recorder(() => json(answer));
    expect(await api.validateDraft('csrf-1', 'S')).toEqual(answer);
    await api.validateDraft('csrf-1', 'S', 4);
    expect(calls[0]!.url).toBe('/api/managed/sets/S/draft/validate');
    expect(calls[0]!.init.method).toBe('POST');
    expect(calls[0]!.init.body).toBeUndefined();
    expect(calls[0]!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1' });
    expect(calls[1]!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1', 'If-Match': '"4"' });
  });

  it('publishes with the draft version in the body and the generation in If-Match, and never sends a rollout key', async () => {
    const { api, calls } = recorder(() => json(REVISION, { status: 201, headers: { etag: '"6"' } }));
    const published = await api.publish('csrf-1', 'S', { draftVersion: 4, generation: 5 });
    expect(published.generation).toBe(6);
    expect(published.rollout).toMatchObject({ id: 'r1', mode: 'canary' });
    const [call] = calls;
    expect(call!.url).toBe('/api/managed/sets/S/publish');
    expect(call!.init.method).toBe('POST');
    expect(call!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1', 'Content-Type': 'application/json', 'If-Match': '"5"' });
    expect(JSON.parse(call!.init.body as string)).toEqual({ draft_version: 4 });
  });

  it('creates a deployment set with POST /sets', async () => {
    const { api, calls } = recorder(() => json({ id: 'x', name: 'edge-eu', created_at: '2026-12-21T10:00:00Z', generation: 0, draft_version: 0 }, { status: 201 }));
    expect((await api.createSet('csrf-1', 'edge-eu')).name).toBe('edge-eu');
    expect(calls[0]!.url).toBe('/api/managed/sets');
    expect(calls[0]!.init.method).toBe('POST');
    expect(JSON.parse(calls[0]!.init.body as string)).toEqual({ name: 'edge-eu' });
  });

  it('never marks a write as a background call', async () => {
    const { api, calls } = recorder(() => json(SAVED));
    await api.putDraft('c', 'S', {}, 0);
    expect(Object.keys(calls[0]!.init.headers as object)).not.toContain('X-ZAAF-Poll');
  });

  it('turns an error answer into an ApiError that keeps the code and the body', async () => {
    const { api } = recorder(() => json({ code: 'version_conflict', request_id: 'r-9' }, { status: 412 }));
    await expect(api.putDraft('c', 'S', {}, 1)).rejects.toMatchObject({ status: 412, code: 'version_conflict', body: { request_id: 'r-9' } });
    await expect(api.putDraft('c', 'S', {}, 1)).rejects.toBeInstanceOf(ApiError);
  });

  it('treats a 2xx answer that is not the shape it should be as an unreadable answer, not as success', async () => {
    const { api } = recorder(() => json({ ok: true }, { status: 201 }));
    await expect(api.publish('c', 'S', { draftVersion: 1, generation: 1 })).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(api.putDraft('c', 'S', {}, 1)).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(api.validateDraft('c', 'S')).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(api.createSet('c', 'x')).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('gives a write 20 s and a read 10 s', async () => {
    vi.useFakeTimers();
    expect(READ_TIMEOUT_MS).toBe(10_000);
    expect(WRITE_TIMEOUT_MS).toBe(20_000);
    const { api } = recorder(() => new Promise<Response>(() => undefined));
    const write = api.putDraft('c', 'S', {}, 1).catch((error: unknown) => error);
    const read = api.getDraft('S').catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await read).toBeInstanceOf(TimedOut);
    let settled = false;
    void write.then(() => (settled = true));
    await vi.advanceTimersByTimeAsync(9_999);
    expect(settled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(await write).toBeInstanceOf(TimedOut);
  });
});
```

Create `apps/web-console/src/managed/publishFailure.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { classifyPublishFailure } from './publishFailure';

const api = (status: number, code: string, body: Record<string, unknown> = {}) => new ApiError(status, code, 'title', { code, ...body });

describe('classifyPublishFailure', () => {
  it.each([
    [400, 'if_match_invalid'],
    [401, 'session_expired'],
    [403, 'forbidden'],
    [403, 'step_up_required'],
    [404, 'deployment_set_not_found'],
    [408, 'request_timeout'],
    [409, 'not_validated'],
    [409, 'no_changes'],
    [409, 'draft_empty'],
    [412, 'generation_conflict'],
    [412, 'version_conflict'],
    [413, 'payload_too_large'],
    [415, 'unsupported_media_type'],
    [422, 'request_invalid'],
    [428, 'precondition_required'],
    [429, 'console_busy'],
  ])('%i %s was refused: nothing was published', (status, code) => {
    expect(classifyPublishFailure(api(status, code)).kind).toBe('refused');
  });

  it.each(['set_busy', 'validator_busy'])('503 %s is raised before the control plane writes anything', (code) => {
    expect(classifyPublishFailure(api(503, code, { request_id: 'r' })).kind).toBe('not_published');
  });

  it.each([
    ['no answer', new NoAnswer()],
    ['a timeout', new TimedOut()],
    ['an answer that is not JSON', new BackendUnavailable()],
    ['a 502 from the console', api(502, 'control_plane_unreachable')],
    ['a 504 from the console', api(504, 'control_plane_timeout')],
    ['a bad answer', api(502, 'control_plane_bad_response')],
    ['an internal error', api(500, 'internal')],
    ['a database that went away', api(503, 'database_unavailable')],
    ['a proxy page', api(502, 'http_error')],
  ])('%s leaves the outcome unknown', (_name, error) => {
    expect(classifyPublishFailure(error).kind).toBe('unknown');
  });

  it('treats anything that is not one of ours as unknown, never as refused', () => {
    expect(classifyPublishFailure(new Error('boom')).kind).toBe('unknown');
    expect(classifyPublishFailure('x').kind).toBe('unknown');
  });

  it('carries the problem view with our own sentence', () => {
    const { problem } = classifyPublishFailure(api(412, 'generation_conflict', { request_id: 'r-1' }));
    expect(problem).toMatchObject({ code: 'generation_conflict', requestId: 'r-1' });
    expect(problem.text).toContain('published');
  });
});
```

Append to `apps/web-console/src/managed/managedErrors.test.ts`, inside a new `describe` at the end of the file:

```ts
describe('write problem copy', () => {
  const WRITE_CODES = [
    'version_conflict',
    'generation_conflict',
    'not_validated',
    'no_changes',
    'draft_empty',
    'precondition_required',
    'if_match_invalid',
    'document_too_large',
    'payload_too_large',
    'unsupported_media_type',
    'revision_invalid',
    'set_busy',
    'validator_busy',
    'gatewayd_timeout',
    'gatewayd_output_too_large',
    'gatewayd_failed',
    'deployment_set_exists',
    'step_up_required',
    'authentication_required',
    'invalid_token',
  ];

  it.each(WRITE_CODES)('has a sentence for %s that is not the neutral unknown one', (code) => {
    const text = problemText(code);
    expect(text).not.toContain('The request failed (code');
    expect(text.length).toBeGreaterThan(20);
    expect(text).not.toMatch(/[A-Z]{3,}_[A-Z]/);
  });

  it('keeps the read copy as it was', () => {
    expect(problemText('revision_not_found')).toBe('That revision does not exist.');
  });
});
```

Append to `apps/web-console/src/managed/guard.test.ts` inside the main `describe('guardManaged'` block (before its closing `});`):

```ts
  it('guards the write calls the same way: a 401 ends the session, a 403 refetches the roles, arguments pass through', async () => {
    const h = hooks();
    const base = fakeManagedApi({
      putDraft: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})),
      publish: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', {})),
    });
    const api = guardManaged(base, h);
    await expect(api.putDraft('csrf', 's', { a: 1 }, 2)).rejects.toMatchObject({ status: 401 });
    expect(h.onSessionEnded).toHaveBeenCalledTimes(1);
    expect(base.putDraft).toHaveBeenCalledWith('csrf', 's', { a: 1 }, 2);
    await expect(api.publish('csrf', 's', { draftVersion: 1, generation: 2 })).rejects.toMatchObject({ status: 403 });
    expect(h.onForbidden).toHaveBeenLastCalledWith({ poll: false });
    expect((await api.getDraft('s', { poll: true })).version).toBe(3);
    expect((await api.validateDraft('csrf', 's')).valid).toBe(true);
    expect((await api.createSet('csrf', 'x')).name).toBe('x');
  });
```

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/ManagedApi.write.test.ts src/managed/publishFailure.test.ts src/managed/managedErrors.test.ts src/managed/guard.test.ts 2>&1 | tail -20`
Expected: the new files fail to import (`WRITE_TIMEOUT_MS`, `publishFailure` do not exist); the copy cases fail with the neutral sentence; the guard case fails with `api.putDraft is not a function`.

- [ ] **Step 3: Add the types**

Append to `apps/web-console/src/managed/types.ts`:

```ts
/** One finding of `gatewayd check`: the same three strings as a node's error. At most 200 per result. */
export interface ValidationError {
  code: string;
  /** An RFC 6901 pointer into the document; may be empty. */
  pointer: string;
  message: string;
}

/**
 * The control plane's validation of one exact content with the running `gatewayd`. `validation_scope` is always
 * `static`: it says the document is well formed, not that every node can run it.
 */
export interface DraftValidation {
  valid: boolean;
  validation_scope: 'static';
  errors: ValidationError[];
  checked_at: string;
}

/**
 * `GET .../draft`. `document` is null while the set has no draft (version 0). `validation` is the stored result for
 * this exact content and the running `gatewayd`, or null when there is none (the content was never validated, or
 * `gatewayd` was upgraded since).
 */
export interface DraftRead {
  set_id: string;
  version: number;
  document: unknown | null;
  content_sha256: string | null;
  updated_by: string | null;
  updated_at: string;
  validation: DraftValidation | null;
}

/** `PUT .../draft` (200). */
export interface DraftSaved {
  version: number;
  content_sha256: string;
  updated_by: string;
  updated_at: string;
}

/** `POST .../draft/validate` (200): the result and the exact draft it is about. */
export interface ValidationRead extends DraftValidation {
  draft_version: number;
  content_sha256: string;
}

/** `POST .../publish` (201): the new revision and the rollout it opened. */
export interface PublishedRevision extends RevisionSummary {
  rollout: { id: string; mode: RolloutMode; state: RolloutState; cohort_size: number; soak_seconds: number } | null;
}
```

- [ ] **Step 4: Add the write calls to `ManagedApi.ts`**

1. Extend the type import list with `DraftRead`, `DraftSaved`, `PublishedRevision`, `ValidationRead` (keep it alphabetical).
2. Replace the comment and constant `READ_TIMEOUT_MS` block with:

```ts
/** Reads get 10 s, as the console server's own deadline. */
export const READ_TIMEOUT_MS = 10_000;
/** Writes (save, validate, publish, create a set) get 20 s: the control plane runs `gatewayd check` and writes under a lock. */
export const WRITE_TIMEOUT_MS = 20_000;
```

3. Add to the `ManagedApi` interface, after `listAudit`:

```ts
  /** The draft of a set (editor and above). `document` is null while the set has no draft. */
  getDraft(setId: string, options?: ReadOptions): Promise<DraftRead>;
  /** Saves the draft; `version` is the version the caller last saw (`If-Match`). A 412 `version_conflict` means it moved. */
  putDraft(csrfToken: string, setId: string, document: unknown, version: number): Promise<DraftSaved>;
  /** Validates the saved draft with the control plane's `gatewayd`. With `version`, a 412 says the draft moved. */
  validateDraft(csrfToken: string, setId: string, version?: number): Promise<ValidationRead>;
  /**
   * Publishes the saved draft as the next generation, canary only. `generation` is the generation the caller saw
   * (`If-Match`); `draftVersion` is the draft it reviewed. Never retried by anything: a failure without an answer
   * has an unknown outcome (see `classifyPublishFailure`).
   */
  publish(csrfToken: string, setId: string, request: { draftVersion: number; generation: number }): Promise<PublishedRevision>;
  /** Creates a deployment set (global admin). A 409 `deployment_set_exists` means the name is taken. */
  createSet(csrfToken: string, name: string): Promise<SetSummary>;
```

4. Make `exchange` carry a body. Replace its first lines with:

```ts
  async function exchange(method: string, path: string, headers: Record<string, string>, signal: AbortSignal, body?: string): Promise<Response> {
    try {
      return await fetchImpl(path, {
        method,
        credentials: 'same-origin',
        headers: { ...(method === 'GET' ? {} : { 'X-ZAAF-Console': '1' }), ...headers },
        ...(body === undefined ? {} : { body }),
        signal,
      });
```

(leave the `catch` and the closing lines as they are). In `read`, change the signature to `async function read(method: string, path: string, headers: Record<string, string>, signal: AbortSignal, body?: string) {` and its first line to `const response = await exchange(method, path, headers, signal, body);`.

5. In `call`, change the signature to
`async function call(method: string, path: string, headers: Record<string, string> = {}, external?: AbortSignal, extra: { body?: string; timeoutMs?: number } = {}): Promise<{ data: unknown; response: Response }> {`,
replace `}, READ_TIMEOUT_MS);` with `}, extra.timeoutMs ?? READ_TIMEOUT_MS);`, and replace `read(method, path, headers, controller.signal)` with `read(method, path, headers, controller.signal, extra.body)`.

6. Add these helpers after `const set = ...`:

```ts
  const quoted = (value: number) => `"${value}"`;
  const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);
  /** A 2xx answer that does not have the shape of the answer is an unreadable answer, never a success. */
  const shaped = <T>(data: unknown, ok: (record: Record<string, unknown>) => boolean): T => {
    if (!isRecord(data) || !ok(data)) throw new BackendUnavailable();
    return data as T;
  };
  const write = async (method: string, path: string, csrfToken: string, body?: unknown, extraHeaders: Record<string, string> = {}) =>
    (
      await call(
        method,
        path,
        { 'X-CSRF-Token': csrfToken, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }), ...extraHeaders },
        undefined,
        { body: body === undefined ? undefined : JSON.stringify(body), timeoutMs: WRITE_TIMEOUT_MS },
      )
    ).data;
```

7. Add to the returned object, after `listAudit`:

```ts
    getDraft: async (id, options) =>
      shaped<DraftRead>(await get<unknown>(`${set(id)}/draft`, options), (d) => typeof d.version === 'number' && 'document' in d),
    putDraft: async (csrfToken, id, document, version) =>
      shaped<DraftSaved>(
        await write('PUT', `${set(id)}/draft`, csrfToken, { document }, { 'If-Match': quoted(version) }),
        (d) => typeof d.version === 'number' && typeof d.content_sha256 === 'string',
      ),
    validateDraft: async (csrfToken, id, version) =>
      shaped<ValidationRead>(
        await write('POST', `${set(id)}/draft/validate`, csrfToken, undefined, version === undefined ? {} : { 'If-Match': quoted(version) }),
        (d) => typeof d.valid === 'boolean' && typeof d.draft_version === 'number' && typeof d.content_sha256 === 'string' && Array.isArray(d.errors),
      ),
    publish: async (csrfToken, id, { draftVersion, generation }) =>
      shaped<PublishedRevision>(
        await write('POST', `${set(id)}/publish`, csrfToken, { draft_version: draftVersion }, { 'If-Match': quoted(generation) }),
        (d) => typeof d.generation === 'number' && typeof d.content_sha256 === 'string',
      ),
    createSet: async (csrfToken, name) =>
      shaped<SetSummary>(
        await write('POST', managed('/sets'), csrfToken, { name }),
        (d) => typeof d.id === 'string' && typeof d.name === 'string' && typeof d.generation === 'number',
      ),
```

`getDraft` calls `get<unknown>`, which already carries the poll mark and the abort signal.

- [ ] **Step 5: Guard the new calls**

In `guard.ts`, add after the `listAudit` line:

```ts
    getDraft: guard((...args: Args<'getDraft'>) => api.getDraft(...args)),
    putDraft: guard((...args: Args<'putDraft'>) => api.putDraft(...args)),
    validateDraft: guard((...args: Args<'validateDraft'>) => api.validateDraft(...args)),
    publish: guard((...args: Args<'publish'>) => api.publish(...args)),
    createSet: guard((...args: Args<'createSet'>) => api.createSet(...args)),
```

- [ ] **Step 6: The copy and the error text**

Create `apps/web-console/src/i18n/managedPublish.ts`:

```ts
/**
 * Copy for U3m-b: drafts, validation, the review page, publishing and the new-set form. Plain sentences, no
 * product jargon, nothing that says what the server "title" said. Later tasks add their own groups here so that
 * `managed.ts` (already over 500 lines) does not grow.
 */

/** One sentence per problem code a write route can answer. The read codes stay in `managed.ts`. */
export const writeProblems: Record<string, string> = {
  version_conflict: 'Someone saved a newer draft than the one you have. Reload the draft before you save again.',
  generation_conflict: 'A new revision was published since you opened this page. Review your draft against it, then publish again.',
  not_validated: 'This exact draft has not passed validation with the running gateway. Validate it first.',
  no_changes: 'The draft is the same as the current revision, so there is nothing to publish.',
  draft_empty: 'The draft has no configuration yet. Edit and save it first.',
  precondition_required: 'The console did not send a version with this change. Reload the page and try again.',
  if_match_invalid: 'The console sent a version the control plane cannot read. Reload the page and try again.',
  document_too_large: 'The configuration is larger than 4 MiB, which the control plane does not accept.',
  payload_too_large: 'The request is larger than 4 MiB, which the console does not accept.',
  unsupported_media_type: 'The control plane accepts only JSON here. Reload the page and try again.',
  revision_invalid: 'The revision does not pass validation with the running gateway.',
  set_busy: 'Another change to this deployment set is being written. Try again in a moment.',
  validator_busy: 'Too many validations are running. Try again in a moment.',
  gatewayd_timeout: 'The control plane could not finish checking the configuration in time. Try again.',
  gatewayd_output_too_large: 'The check produced more output than the control plane keeps. Try again; if it repeats, tell your administrator.',
  gatewayd_failed: 'The control plane could not run its check. Try again; if it repeats, tell your administrator.',
  deployment_set_exists: 'A deployment set with that name already exists.',
  step_up_required: 'Publishing without a canary needs a fresh confirmation, which this console version does not offer yet.',
  authentication_required: 'The console server could not sign in to the control plane. Tell your administrator.',
  invalid_token: 'The control plane did not accept the console server token. Tell your administrator.',
};

export const publishStrings = {} as const;
```

(`publishStrings` stays empty here and is filled from Task 8 on; the empty export keeps imports stable.)

In `managedErrors.ts`, add `import { writeProblems } from '../i18n/managedPublish';` and replace the `default:` branch of `problemText` with:

```ts
    default:
      return Object.hasOwn(writeProblems, code) ? writeProblems[code]! : p.unknown(cleanText(code));
```

- [ ] **Step 7: The publish failure classifier**

Create `apps/web-console/src/managed/publishFailure.ts`:

```ts
import { ApiError } from '../api/client';
import { describeProblem, type ProblemView } from './managedErrors';

/**
 * What a failed publish tells us about the control plane's database (spec §9, plan decision 8).
 *
 * - `refused`: a 4xx. The console server or the control plane answered before it wrote anything (a conflict, a
 *   missing precondition, a role, a rule). Nothing was published.
 * - `not_published`: 503 `set_busy` or `validator_busy`. The control plane raises both before it writes.
 * - `unknown`: no answer, a timeout, an answer that is not JSON, or a 5xx that does not say it came before the
 *   write. The revision may or may not exist. The page reads the revisions to find out; it never retries.
 */
export type PublishFailureKind = 'refused' | 'not_published' | 'unknown';

const BEFORE_THE_WRITE = ['set_busy', 'validator_busy'];

export function classifyPublishFailure(error: unknown): { kind: PublishFailureKind; problem: ProblemView } {
  const problem = describeProblem(error);
  if (error instanceof ApiError) {
    if (error.status === 503 && BEFORE_THE_WRITE.includes(error.code)) return { kind: 'not_published', problem };
    if (error.status >= 400 && error.status < 500) return { kind: 'refused', problem };
  }
  return { kind: 'unknown', problem };
}
```

- [ ] **Step 8: The token in the session value, and the fake API**

In `ManagedContext.tsx`, add to `ManagedSessionValue` after `display: string;`:

```ts
  /** The CSRF token of this session, sent with every write (`X-CSRF-Token`). Never stored, never put in a URL. */
  csrfToken: string;
```

In `ManagedRoot.tsx`, in the `value: ManagedSessionValue = {` literal add `csrfToken: mode.session.csrf_token,` after `display: mode.session.display,`.

In `fakeManagedApi.ts`, extend the type import with `DraftRead`, `PublishedRevision`, `ValidationRead`; add the fixtures after `policy`:

```ts
export const draftRead = (over: Partial<DraftRead> = {}): DraftRead => ({
  set_id: SET_ID,
  version: 3,
  document: { version: 1 },
  content_sha256: SHA,
  updated_by: 'ed-editor',
  updated_at: '2026-12-16T11:00:00Z',
  validation: { valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-16T11:05:00Z' },
  ...over,
});

export const validationRead = (over: Partial<ValidationRead> = {}): ValidationRead => ({
  draft_version: 3,
  content_sha256: SHA,
  valid: true,
  validation_scope: 'static',
  errors: [],
  checked_at: '2026-12-16T11:05:00Z',
  ...over,
});

export const publishedRevision = (over: Partial<PublishedRevision> = {}): PublishedRevision => ({
  ...revision(6, { content_sha256: SHA, draft_version: 3, published_by: 'user-1' }),
  rollout: { id: '55555555-5555-4555-8555-555555555555', mode: 'canary', state: 'canary', cohort_size: 1, soak_seconds: 600 },
  ...over,
});
```

and in the `api` object of `fakeManagedApi`, after `listAudit`, add:

```ts
    getDraft: async () => draftRead(),
    putDraft: async (_csrf, _setId, _document, version) => ({ version: version + 1, content_sha256: SHA, updated_by: 'user-1', updated_at: '2026-12-16T11:10:00Z' }),
    validateDraft: async () => validationRead(),
    publish: async () => publishedRevision(),
    createSet: async (_csrf, name) => setSummary({ id: OTHER_SET_ID, name, generation: 0, draft_version: 0 }),
```

- [ ] **Step 9: Run the tests, the type check and the linter**

Run: `cd apps/web-console && pnpm exec vitest run src/managed 2>&1 | tail -8 && pnpm typecheck && pnpm exec eslint src/managed src/i18n src/test`
Expected: every managed test passes (the U3m-a ones unchanged), `tsc` prints nothing, eslint prints nothing.

- [ ] **Step 10: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): add the draft, validate, publish and create-set calls with the write error copy"
```

---

### Task 6: The pointer-level diff, with fixtures shared with the local console

Spec §8 (review), §11 (revision compare), D21 (masking), R13 (large documents), plan decision 11. The review page and the revision comparison show, for each change, the RFC 6901 pointer with the value before and after. The local console already produces exactly that in Python (`diff.py`, objects by key, arrays by index); the managed console needs the same answer in TypeScript. Both implementations are held to one file of golden cases.

**Files:**
- Create: `contracts/diff/golden.json`, `apps/web-console/src/managed/pointerDiff.ts`, `apps/web-console/src/managed/pointerDiff.test.ts`, `python/local-console/tests/test_diff_golden.py`
- Modify: `apps/web-console/src/pages/managed/revisionView.ts` (comment only)

**Interfaces:**
- Consumes: `maskSecrets`, `MASKED` from `managed/untrusted.tsx`; `GatewayConfig` is not needed (the diff is over plain JSON).
- Produces, all from `pointerDiff.ts`:
  - `type PointerChange = { op: 'add' | 'remove' | 'replace'; pointer: string; before?: unknown; after?: unknown }` (`before` for remove and replace, `after` for add and replace, as in `diff.py`).
  - `pointerDiff(base, draft): PointerChange[]`: same order as `diff.py` (keys by code point, indexes ascending).
  - `escapeToken(token)`, `unescapeToken(token)`.
  - `EMPTY_BASE`: the base of a never-published set (empty lists), so a first draft shows as additions.
  - `maskChange(change): PointerChange` (D21: values under a secret-looking key, at any depth of the pointer or inside the value, become `MASKED`).
  - `describeChanges(changes, base, draft): ViewChange[]` with `ViewChange = PointerChange & { group: ChangeGroup; label: string }`, `ChangeGroup = 'listener' | 'route' | 'upstream' | 'policy' | 'plugin' | 'setting'`; `groupChanges(view): { group: ChangeGroup; changes: ViewChange[] }[]` in fixed order, empty groups left out.
  - `SIZE_NOTE_BYTES = 1_048_576` and `documentBytes(document): number`.

- [ ] **Step 1: Write the failing tests**

Create `python/local-console/tests/test_diff_golden.py`:

```python
"""The pointer diff of the local console against the golden cases it shares with the managed console."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from zaaf_console.diff import diff

GOLDEN = json.loads((Path(__file__).resolve().parents[3] / "contracts" / "diff" / "golden.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=lambda case: case["name"])
def test_diff_matches_the_golden_case(case: dict[str, Any]) -> None:
    assert diff(case["base"], case["draft"]) == case["changes"]
```

Create `apps/web-console/src/managed/pointerDiff.test.ts`:

```ts
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import {
  describeChanges,
  documentBytes,
  EMPTY_BASE,
  escapeToken,
  groupChanges,
  maskChange,
  pointerDiff,
  SIZE_NOTE_BYTES,
  unescapeToken,
} from './pointerDiff';
import { MASKED } from './untrusted';

interface Golden {
  cases: { name: string; base: unknown; draft: unknown; changes: unknown[] }[];
}
const golden = JSON.parse(readFileSync(fileURLToPath(new URL('../../../../contracts/diff/golden.json', import.meta.url)), 'utf8')) as Golden;

describe('pointerDiff against the golden cases shared with the local console', () => {
  it('has the cases', () => expect(golden.cases.length).toBeGreaterThanOrEqual(18));
  it.each(golden.cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
    expect(pointerDiff(c.base, c.draft)).toEqual(c.changes);
  });
});

describe('pointerDiff', () => {
  it('escapes and unescapes tokens the way RFC 6901 says', () => {
    expect(escapeToken('~/')).toBe('~0~1');
    expect(unescapeToken('~0~1')).toBe('~/');
    expect(unescapeToken(escapeToken('a~1b/c~0'))).toBe('a~1b/c~0');
  });

  it('does not take a name from Object.prototype for a key of the document', () => {
    expect(pointerDiff({}, JSON.parse('{"constructor": 1}'))).toEqual([{ op: 'add', pointer: '/constructor', after: 1 }]);
  });

  it('compares a very deep document without a stack overflow', () => {
    let a: unknown = 1;
    let b: unknown = 2;
    for (let i = 0; i < 20_000; i += 1) {
      a = { n: a };
      b = { n: b };
    }
    const changes = pointerDiff(a, b);
    expect(changes).toHaveLength(1);
    expect(changes[0]!.op).toBe('replace');
  });

  it('answers a 4 MiB document in well under the time a person waits', () => {
    const route = (i: number, host: string) => ({ id: `route-${i}`, hostnames: [host], match: { path: { prefix: `/v${i}/` + 'x'.repeat(120) } }, upstream: { backend: `b-${i % 50}`, weight: 100 } });
    const make = (host: (i: number) => string) => ({ spec: { routes: Array.from({ length: 16_000 }, (_, i) => route(i, host(i))) } });
    const base = make(() => 'a.example');
    const draft = make((i) => (i % 100 === 0 ? 'b.example' : 'a.example'));
    expect(documentBytes(base)).toBeGreaterThan(3 * 1024 * 1024);
    const started = performance.now();
    const changes = pointerDiff(base, draft);
    const elapsed = performance.now() - started;
    expect(changes).toHaveLength(160);
    expect(elapsed).toBeLessThan(3000);
  });
});

describe('maskChange', () => {
  it('masks the value of a change under a secret-looking key anywhere in the pointer', () => {
    expect(maskChange({ op: 'replace', pointer: '/spec/plugins/0/config/api_key', before: 'old', after: 'new' })).toEqual({
      op: 'replace',
      pointer: '/spec/plugins/0/config/api_key',
      before: MASKED,
      after: MASKED,
    });
    expect(maskChange({ op: 'add', pointer: '/spec/plugins/0/config/password/0', after: 'value-added' })).toMatchObject({ after: MASKED });
  });

  it('masks a secret inside an added object, and leaves a null and the ordinary values alone', () => {
    const masked = maskChange({ op: 'add', pointer: '/spec/plugins/1', after: { id: 'p', config: { token: 'abc', size: 3 } } });
    expect(masked.after).toEqual({ id: 'p', config: { token: MASKED, size: 3 } });
    expect(maskChange({ op: 'remove', pointer: '/spec/x/secret', before: null })).toMatchObject({ before: null });
    expect(maskChange({ op: 'replace', pointer: '/spec/routes/0/id', before: 'a', after: 'b' })).toMatchObject({ before: 'a', after: 'b' });
  });

  it('has no key for what a change does not carry', () => {
    expect(Object.keys(maskChange({ op: 'add', pointer: '/a', after: 1 }))).toEqual(['op', 'pointer', 'after']);
    expect(Object.keys(maskChange({ op: 'remove', pointer: '/a', before: 1 }))).toEqual(['op', 'pointer', 'before']);
  });
});

describe('describeChanges and groupChanges', () => {
  const base = { spec: { routes: [{ id: 'api' }, { id: 'web' }], backends: [{ id: 'b1' }], timeouts: { idle: 10 } }, metadata: { name: 'x' } };
  const draft = { spec: { routes: [{ id: 'api', hostnames: ['h'] }, { id: 'web' }], backends: [], policies: [{ id: 'limit' }], timeouts: { idle: 20 } }, metadata: { name: 'y' } };

  it('names the resource by its id and sorts the changes into the local console groups', () => {
    const view = describeChanges(pointerDiff(base, draft), base, draft);
    const groups = groupChanges(view);
    expect(groups.map((g) => g.group)).toEqual(['route', 'upstream', 'policy', 'setting']);
    expect(groups[0]!.changes.map((c) => c.label)).toEqual(['api']);
    expect(groups[1]!.changes.map((c) => c.label)).toEqual(['b1']);
    expect(groups[2]!.changes.map((c) => c.label)).toEqual(['limit']);
    expect(groups[3]!.changes.map((c) => c.label)).toEqual(['metadata', 'timeouts']);
  });

  it('falls back to the position when a resource has no usable id', () => {
    const a = { spec: { routes: [{}] } };
    const b = { spec: { routes: [{ x: 1 }] } };
    expect(describeChanges(pointerDiff(a, b), a, b)[0]!.label).toBe('#0');
  });

  it('shows a first draft as additions against the empty base', () => {
    const first = { apiVersion: 'v', kind: 'K', metadata: { name: 'x' }, spec: { listeners: [{ id: 'l' }], routes: [{ id: 'r' }] } };
    const view = describeChanges(pointerDiff(EMPTY_BASE, first), EMPTY_BASE, first);
    expect(view.every((c) => c.op === 'add')).toBe(true);
    expect(groupChanges(view).map((g) => g.group)).toEqual(['listener', 'route', 'setting']);
  });

  it('groups a document that is not shaped like a configuration as settings, and never throws', () => {
    const view = describeChanges(pointerDiff([1], [2]), [1], [2]);
    expect(view).toEqual([{ op: 'replace', pointer: '/0', before: 1, after: 2, group: 'setting', label: '0' }]);
    expect(describeChanges(pointerDiff(1, 2), 1, 2)[0]).toMatchObject({ group: 'setting', label: 'document' });
  });
});

describe('document size', () => {
  it('measures bytes, not characters, and the note starts above 1 MiB', () => {
    expect(documentBytes({ a: 'é' })).toBe(new TextEncoder().encode('{"a":"é"}').length);
    expect(SIZE_NOTE_BYTES).toBe(1_048_576);
  });
});
```

- [ ] **Step 2: Run both and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/pointerDiff.test.ts 2>&1 | tail -8; cd ../../python/local-console && python -m pytest tests/test_diff_golden.py -q 2>&1 | tail -5`
Expected: Vitest cannot import `./pointerDiff` and cannot read `contracts/diff/golden.json`; pytest fails at collection with `FileNotFoundError` for the same file.

- [ ] **Step 3: Create the golden fixtures**

The expected values below were produced by running `zaaf_console.diff.diff` over each pair, not typed by hand. Create `contracts/diff/golden.json`:

```json
{
  "note": "Shared by the managed console (Vitest, src/managed/pointerDiff.test.ts) and the local console (pytest, test_diff_golden.py). Expected values come from python/local-console diff.py. The cases avoid the one thing JSON.parse cannot express: 1 versus 1.0.",
  "cases": [
    {"name": "identical documents", "base": {"a": [1, {"b": 2}]}, "draft": {"a": [1, {"b": 2}]}, "changes": []},
    {"name": "key order does not matter", "base": {"a": 1, "b": 2}, "draft": {"b": 2, "a": 1}, "changes": []},
    {"name": "a replaced root scalar", "base": 1, "draft": 2, "changes": [{"op": "replace", "pointer": "", "before": 1, "after": 2}]},
    {"name": "keys are visited in code point order", "base": {"b": 1, "a": 1, "c": 1}, "draft": {"c": 2, "a": 2, "d": 1}, "changes": [{"op": "replace", "pointer": "/a", "before": 1, "after": 2}, {"op": "remove", "pointer": "/b", "before": 1}, {"op": "replace", "pointer": "/c", "before": 1, "after": 2}, {"op": "add", "pointer": "/d", "after": 1}]},
    {"name": "pointer tokens are escaped", "base": {"spec": {"a/b": 1, "t~": 1, "~/": 1}}, "draft": {"spec": {"a/b": 2, "new": true, "~/": 3}}, "changes": [{"op": "replace", "pointer": "/spec/a~1b", "before": 1, "after": 2}, {"op": "add", "pointer": "/spec/new", "after": true}, {"op": "remove", "pointer": "/spec/t~0", "before": 1}, {"op": "replace", "pointer": "/spec/~0~1", "before": 1, "after": 3}]},
    {"name": "the empty key", "base": {"": 1}, "draft": {"": 2}, "changes": [{"op": "replace", "pointer": "/", "before": 1, "after": 2}]},
    {"name": "arrays are compared by index", "base": {"a": [1, 2, 3]}, "draft": {"a": [1, 5]}, "changes": [{"op": "replace", "pointer": "/a/1", "before": 2, "after": 5}, {"op": "remove", "pointer": "/a/2", "before": 3}]},
    {"name": "arrays that grow", "base": {"a": []}, "draft": {"a": ["x", "y"]}, "changes": [{"op": "add", "pointer": "/a/0", "after": "x"}, {"op": "add", "pointer": "/a/1", "after": "y"}]},
    {"name": "a type change is a replace", "base": {"a": 1, "b": [1], "c": null, "d": "1", "e": true}, "draft": {"a": true, "b": {"0": 1}, "c": {}, "d": 1, "e": 1}, "changes": [{"op": "replace", "pointer": "/a", "before": 1, "after": true}, {"op": "replace", "pointer": "/b", "before": [1], "after": {"0": 1}}, {"op": "replace", "pointer": "/c", "before": null, "after": {}}, {"op": "replace", "pointer": "/d", "before": "1", "after": 1}, {"op": "replace", "pointer": "/e", "before": true, "after": 1}]},
    {"name": "null is a value", "base": {"a": null, "b": 1}, "draft": {"a": 1}, "changes": [{"op": "replace", "pointer": "/a", "before": null, "after": 1}, {"op": "remove", "pointer": "/b", "before": 1}]},
    {"name": "added null", "base": {}, "draft": {"a": null}, "changes": [{"op": "add", "pointer": "/a", "after": null}]},
    {"name": "a key outside the first plane sorts after one inside it", "base": {"\uff5e": 1, "\ud83d\ude00": 1}, "draft": {"\uff5e": 2, "\ud83d\ude00": 2}, "changes": [{"op": "replace", "pointer": "/\uff5e", "before": 1, "after": 2}, {"op": "replace", "pointer": "/\ud83d\ude00", "before": 1, "after": 2}]},
    {"name": "non-ASCII keys", "base": {"\u00e9": 1, "z": 1, "A": 1}, "draft": {"\u00e9": 2, "z": 2, "A": 2}, "changes": [{"op": "replace", "pointer": "/A", "before": 1, "after": 2}, {"op": "replace", "pointer": "/z", "before": 1, "after": 2}, {"op": "replace", "pointer": "/\u00e9", "before": 1, "after": 2}]},
    {"name": "a draft against a set that was never published", "base": {}, "draft": {"apiVersion": "gateway.zaaf.io/v1alpha1", "spec": {"routes": [{"id": "a"}]}}, "changes": [{"op": "add", "pointer": "/apiVersion", "after": "gateway.zaaf.io/v1alpha1"}, {"op": "add", "pointer": "/spec", "after": {"routes": [{"id": "a"}]}}]},
    {"name": "a route edited and a policy added", "base": {"spec": {"routes": [{"id": "api", "hostnames": ["a.example"]}], "policies": []}}, "draft": {"spec": {"routes": [{"id": "api", "hostnames": ["a.example", "b.example"]}], "policies": [{"id": "limit", "kind": "rateLimit"}]}}, "changes": [{"op": "add", "pointer": "/spec/policies/0", "after": {"id": "limit", "kind": "rateLimit"}}, {"op": "add", "pointer": "/spec/routes/0/hostnames/1", "after": "b.example"}]},
    {"name": "nested objects in arrays", "base": {"x": [{"a": {"b": 1}}, {"a": {"b": 2}}]}, "draft": {"x": [{"a": {"b": 1}}, {"a": {"b": 3, "c": 4}}]}, "changes": [{"op": "replace", "pointer": "/x/1/a/b", "before": 2, "after": 3}, {"op": "add", "pointer": "/x/1/a/c", "after": 4}]},
    {"name": "keys that are names on Object.prototype", "base": {"constructor": 1, "__proto__": 1}, "draft": {"constructor": 2, "toString": 3, "__proto__": 2}, "changes": [{"op": "replace", "pointer": "/__proto__", "before": 1, "after": 2}, {"op": "replace", "pointer": "/constructor", "before": 1, "after": 2}, {"op": "add", "pointer": "/toString", "after": 3}]},
    {"name": "an emptied object", "base": {"a": {"b": 1}}, "draft": {"a": {}}, "changes": [{"op": "remove", "pointer": "/a/b", "before": 1}]}
  ]
}
```

Run: `cd python/local-console && python -m pytest tests/test_diff_golden.py -q 2>&1 | tail -3`
Expected: `18 passed` (the fixtures describe what `diff.py` already does; this step must pass before the TypeScript is written).

- [ ] **Step 4: Write `pointerDiff.ts`**

Create `apps/web-console/src/managed/pointerDiff.ts`:

```ts
import { MASKED, maskSecrets } from './untrusted';

/**
 * The pointer-level diff of two configuration documents, in the shape and order of the local console's
 * `python/local-console/src/zaaf_console/diff.py` (objects by key in code point order, arrays by index).
 * Both are tested against `contracts/diff/golden.json`.
 *
 * One difference cannot be tested: Python tells `1` from `1.0`, and JSON.parse cannot. A document that came
 * through JSON.parse has no such pair, so the fixtures leave it out.
 */
export type ChangeOp = 'add' | 'remove' | 'replace';

export interface PointerChange {
  op: ChangeOp;
  pointer: string;
  before?: unknown;
  after?: unknown;
}

export const escapeToken = (token: string): string => token.replaceAll('~', '~0').replaceAll('/', '~1');
export const unescapeToken = (token: string): string => token.replaceAll('~1', '/').replaceAll('~0', '~');

/** Past this depth two subtrees are compared as a whole, so a hostile document cannot overflow the stack. */
const MAX_DEPTH = 200;

type Kind = 'object' | 'array' | 'null' | 'string' | 'number' | 'boolean' | 'other';
const kindOf = (value: unknown): Kind => {
  if (value === null) return 'null';
  if (Array.isArray(value)) return 'array';
  const type = typeof value;
  return type === 'object' ? 'object' : type === 'string' || type === 'number' || type === 'boolean' ? type : 'other';
};

/**
 * Orders keys by code point, as Python's `sorted` does. The default sort compares UTF-16 units, which puts a
 * character outside the first plane (a surrogate pair) before U+E000 to U+FFFF.
 */
function byCodePoint(a: string, b: string): number {
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    const x = a.codePointAt(i)!;
    const y = b.codePointAt(j)!;
    if (x !== y) return x < y ? -1 : 1;
    i += x > 0xffff ? 2 : 1;
    j += y > 0xffff ? 2 : 1;
  }
  if (i < a.length) return 1;
  return j < b.length ? -1 : 0;
}

const sortedKeys = (a: Record<string, unknown>, b: Record<string, unknown>): string[] =>
  [...new Set([...Object.keys(a), ...Object.keys(b)])].sort(byCodePoint);

function wholeEqual(a: unknown, b: unknown): boolean {
  const canonical = (value: unknown) =>
    JSON.stringify(value, (_key, inner: unknown) =>
      kindOf(inner) === 'object' ? Object.fromEntries(Object.entries(inner as Record<string, unknown>).sort(([x], [y]) => byCodePoint(x, y))) : inner,
    );
  try {
    return canonical(a) === canonical(b);
  } catch {
    return false;
  }
}

export function pointerDiff(base: unknown, draft: unknown, pointer = '', depth = 0): PointerChange[] {
  const kind = kindOf(base);
  if (kind !== kindOf(draft)) return [{ op: 'replace', pointer, before: base, after: draft }];
  if (kind === 'object' || kind === 'array') {
    if (depth >= MAX_DEPTH) return wholeEqual(base, draft) ? [] : [{ op: 'replace', pointer, before: base, after: draft }];
  }
  if (kind === 'object') {
    const a = base as Record<string, unknown>;
    const b = draft as Record<string, unknown>;
    const changes: PointerChange[] = [];
    for (const key of sortedKeys(a, b)) {
      const child = `${pointer}/${escapeToken(key)}`;
      if (!Object.hasOwn(b, key)) changes.push({ op: 'remove', pointer: child, before: a[key] });
      else if (!Object.hasOwn(a, key)) changes.push({ op: 'add', pointer: child, after: b[key] });
      else changes.push(...pointerDiff(a[key], b[key], child, depth + 1));
    }
    return changes;
  }
  if (kind === 'array') {
    const a = base as unknown[];
    const b = draft as unknown[];
    const changes: PointerChange[] = [];
    for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
      const child = `${pointer}/${index}`;
      if (index >= b.length) changes.push({ op: 'remove', pointer: child, before: a[index] });
      else if (index >= a.length) changes.push({ op: 'add', pointer: child, after: b[index] });
      else changes.push(...pointerDiff(a[index], b[index], child, depth + 1));
    }
    return changes;
  }
  return base === draft ? [] : [{ op: 'replace', pointer, before: base, after: draft }];
}

/** The base of a set that was never published: its draft shows as additions, grouped like any other change. */
export const EMPTY_BASE = { spec: { listeners: [], routes: [], backends: [], policies: [], plugins: [] } } as const;

const secretKey = (token: string) => maskSecrets('x', token) === MASKED;

/**
 * D21: a value is replaced by the marker when any token of its pointer looks like a secret key, and a secret
 * inside an added or removed object is masked by its own key. A null stays (there is nothing to hide).
 */
export function maskChange(change: PointerChange): PointerChange {
  const hidden = change.pointer
    .split('/')
    .slice(1)
    .some((token) => secretKey(unescapeToken(token)));
  const mask = (value: unknown) => (hidden && value !== null && value !== undefined ? MASKED : maskSecrets(value, '', true));
  const masked: PointerChange = { op: change.op, pointer: change.pointer };
  if ('before' in change) masked.before = mask(change.before);
  if ('after' in change) masked.after = mask(change.after);
  return masked;
}

export type ChangeGroup = 'listener' | 'route' | 'upstream' | 'policy' | 'plugin' | 'setting';
export interface ViewChange extends PointerChange {
  group: ChangeGroup;
  /** The resource id (or `#index`) for a listed resource; the top-level key for a setting. Untrusted text. */
  label: string;
}

const LISTS: Record<string, ChangeGroup> = { listeners: 'listener', routes: 'route', backends: 'upstream', policies: 'policy', plugins: 'plugin' };
const ORDER: ChangeGroup[] = ['listener', 'route', 'upstream', 'policy', 'plugin', 'setting'];

const isRecord = (value: unknown): value is Record<string, unknown> => kindOf(value) === 'object';

function idAt(document: unknown, list: string, index: number): string | null {
  if (!isRecord(document) || !isRecord(document.spec)) return null;
  const entries = document.spec[list];
  if (!Array.isArray(entries)) return null;
  const entry: unknown = entries[index];
  return isRecord(entry) && typeof entry.id === 'string' && entry.id !== '' ? entry.id : null;
}

export function describeChanges(changes: PointerChange[], base: unknown, draft: unknown): ViewChange[] {
  return changes.map((change) => {
    const tokens = change.pointer.split('/').slice(1).map(unescapeToken);
    const group = tokens[0] === 'spec' && tokens[1] !== undefined && Object.hasOwn(LISTS, tokens[1]) ? LISTS[tokens[1]] : undefined;
    if (group && tokens[2] !== undefined && /^\d+$/.test(tokens[2])) {
      const index = Number(tokens[2]);
      const label = idAt(draft, tokens[1]!, index) ?? idAt(base, tokens[1]!, index) ?? `#${index}`;
      return { ...change, group, label };
    }
    const label = tokens[0] === 'spec' && tokens[1] !== undefined ? tokens[1] : (tokens[0] ?? 'document');
    return { ...change, group: 'setting', label };
  });
}

export function groupChanges(view: ViewChange[]): { group: ChangeGroup; changes: ViewChange[] }[] {
  return ORDER.map((group) => ({ group, changes: view.filter((change) => change.group === group) })).filter((entry) => entry.changes.length > 0);
}

/** Above this size the review page says that the comparison may take a moment (R13). */
export const SIZE_NOTE_BYTES = 1_048_576;

export const documentBytes = (document: unknown): number => new TextEncoder().encode(JSON.stringify(document) ?? '').length;
```

Leave `revisionView.ts` as it is except for its comment: replace `(pointer-level diff is U3m-b)` in the doc comment of `changesAgainst` with `(the pointer-level view of the review and compare pages is `pointerDiff`)`.

- [ ] **Step 5: Run the tests and the linter**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/pointerDiff.test.ts --reporter=verbose 2>&1 | grep -E "4 MiB|passed|failed|Tests"; pnpm typecheck && pnpm exec eslint src/managed`
Expected: every case passes, including the 4 MiB case (its duration is printed next to it; record it in `docs/evidence/console-u3-managed/README.md` in Task 19 as the R13 measurement), `tsc` and eslint print nothing. If `a type change` fails on `c`, check that `kindOf(null)` is `'null'` and not `'object'`.

If the 4 MiB case takes more than about 500 ms on the machine, do not add a worker: the page already renders the first 200 changes of each group and builds the rest on demand (Task 13), and the size note appears above `SIZE_NOTE_BYTES`. Record the figure and decide with the owner (decision list, "R13").

- [ ] **Step 6: Commit**

```bash
git add contracts/diff apps/web-console/src/managed/pointerDiff.ts apps/web-console/src/managed/pointerDiff.test.ts apps/web-console/src/pages/managed/revisionView.ts python/local-console/tests/test_diff_golden.py
git commit -m "feat(console): add the pointer-level diff with fixtures shared by both consoles"
```

---

### Task 7: The draft sync for a server that may hold no document, and the adapter that feeds it

Plan decisions 3, 4 and 6; spec §6.4 and §24. The managed editors are the local editors. They need the draft context (`DraftProvider`) and the sync context (`LocalSyncProvider`: autosave, 412 conflict, validation tied to a version). Two things in the local code assume a local server: `api` is a full `ConsoleApi`, and the server is assumed to hold exactly the draft the browser started from. A managed set that has never had a draft holds nothing, so the provider needs to be told. Spec §24 says the provider works unchanged; it does not, and this is one of the owner decisions at the end of the plan.

**Files:**
- Create: `apps/web-console/src/local/LocalSync.initial.test.tsx`, `apps/web-console/src/managed/managedDraftApi.ts`, `apps/web-console/src/managed/managedDraftApi.test.ts`
- Modify: `apps/web-console/src/local/LocalSync.tsx`, `apps/web-console/src/i18n/managedPublish.ts`

**Interfaces:**
- Consumes: Task 5 calls (`getDraft`, `putDraft`, `validateDraft`), `describeProblem`, `ApiError`.
- Produces:
  - `LocalSync.tsx`: `type DraftSyncApi = Pick<ConsoleApi, 'getDraft' | 'putDraft' | 'validate' | 'explain'>`; `LocalSyncProvider` prop `api: DraftSyncApi` and new optional `initialServerJson?: string | null`. Omitted: the server holds the draft the browser starts with (local mode, unchanged). A string: the JSON the server holds at `initialVersion`. `null`: the browser draft is not known to be what the server holds (the set has no document, or the edits were restored after a sign-in), so it counts as unsaved and the normal autosave writes it with `If-Match` set to `initialVersion` (`"0"` for a set with no document).
  - Added after review: `ServerDraftUnreadable` (thrown by `getDraft` for a server draft the editors cannot open; carries the server's version). A conflict is then still resolvable: Overwrite saves the edits at that version, Reload says why and offers `startFromBase` (the current revision or the example) behind a confirmation that the old draft is not kept, and the edits are never replaced before the user confirms. A timed-out write that did land shows the conflict banner on the next save; the copy is "changed in another tab or window", and the user chooses, so nothing is lost or silently overwritten. The seam has no abort signal and an in-flight write is not aborted on unmount, on purpose (a started write is not cancelled).
  - `managedDraftApi.ts`: `editableConfig(document): GatewayConfig | null`; `class DraftNotEditable extends ServerDraftUnreadable { reason: 'empty' | 'shape' }` (constructed with the version the server holds); `managedDraftApi({ api, csrfToken, setId, base }): DraftSyncApi`.
  - `publishStrings.draft = { notEditable, explainUnavailable }`; the four conflict-banner strings (`startFromBase`, `startFromBaseWarning`, `startFromBaseConfirm`, `keepMyEdits`) live in `strings.sync` of the local strings module, because `LocalBanners` is in the main chunk and the managed copy file must stay out of it (`bootstrap.chunk.test.tsx` guards both).

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/local/LocalSync.initial.test.tsx`:

```tsx
import { act, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DraftProvider } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { fakeApi } from '../test/fakeApi';
import { AUTOSAVE_DELAY_MS, LocalSyncProvider, useLocalSync, type DraftSyncApi, type LocalSync } from './LocalSync';

function mount(props: { api?: DraftSyncApi; initialVersion: number; initialServerJson?: string | null; onUnsavedChange?: (unsaved: boolean) => void }) {
  let sync!: LocalSync;
  const Probe = () => {
    const value = useLocalSync()!;
    useEffect(() => {
      sync = value;
    });
    return null;
  };
  // `mocks` is what the assertions read; `props.api` (a narrower object over the same mocks) is what the provider gets.
  const mocks = fakeApi();
  render(
    <DraftProvider initialConfig={loadExampleConfig()} base={loadExampleConfig()}>
      <LocalSyncProvider api={props.api ?? mocks} initialVersion={props.initialVersion} initialServerJson={props.initialServerJson} onUnsavedChange={props.onUnsavedChange}>
        <Probe />
      </LocalSyncProvider>
    </DraftProvider>,
  );
  const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  return { api: mocks, now: () => sync, wait };
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe('LocalSyncProvider initialServerJson', () => {
  it('does not save anything when the server holds the draft the browser started with (local mode)', async () => {
    const { api, now, wait } = mount({ initialVersion: 1 });
    await wait(AUTOSAVE_DELAY_MS * 3);
    expect(api.putDraft).not.toHaveBeenCalled();
    expect(now().saveStatus).toBe('saved');
  });

  it('writes the browser draft once, with version 0, when the server holds no document', async () => {
    const unsaved = vi.fn();
    const { api, now, wait } = mount({ initialVersion: 0, initialServerJson: null, onUnsavedChange: unsaved });
    expect(now().saveStatus).toBe('pending');
    expect(unsaved).toHaveBeenLastCalledWith(true);
    await wait(AUTOSAVE_DELAY_MS);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    const [json, version] = api.putDraft.mock.calls[0]!;
    expect(version).toBe(0);
    expect(JSON.parse(json)).toEqual(loadExampleConfig());
    expect(now().saveStatus).toBe('saved');
    expect(now().serverVersion).toBe(1);
    expect(unsaved).toHaveBeenLastCalledWith(false);
    await wait(AUTOSAVE_DELAY_MS * 3);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
  });

  it('saves when the server holds other JSON than the browser draft, using the version it was given', async () => {
    const { api, wait } = mount({ initialVersion: 7, initialServerJson: '{"older":true}' });
    await wait(AUTOSAVE_DELAY_MS);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    expect(api.putDraft.mock.calls[0]![1]).toBe(7);
  });

  it('works with an api that has only the four draft calls', async () => {
    const calls: unknown[][] = [];
    const narrow: DraftSyncApi = {
      getDraft: async () => Promise.reject(new Error('not used')),
      putDraft: async (...args) => {
        calls.push(args);
        return { version: 1 };
      },
      validate: async () => ({ version: 1, valid: true, errors: [] }),
      explain: async () => Promise.reject(new Error('not used')),
    };
    const { now, wait } = mount({ api: narrow, initialVersion: 0, initialServerJson: null });
    await wait(AUTOSAVE_DELAY_MS);
    expect(calls).toHaveLength(1);
    expect(now().saveStatus).toBe('saved');
  });
});
```

Create `apps/web-console/src/managed/managedDraftApi.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import { loadExampleConfig } from '../draft/example';
import { draftRead, fakeManagedApi, SET_ID, validationRead } from '../test/fakeManagedApi';
import { DraftNotEditable, editableConfig, managedDraftApi } from './managedDraftApi';

const base = loadExampleConfig();
const adapter = (over = {}) => {
  const api = fakeManagedApi(over);
  return { api, sync: managedDraftApi({ api, csrfToken: 'csrf-1', setId: SET_ID, base }) };
};

describe('editableConfig', () => {
  it('accepts a document with the five lists, and nothing else', () => {
    expect(editableConfig(base)).toBe(base);
    expect(editableConfig(null)).toBeNull();
    expect(editableConfig([])).toBeNull();
    expect(editableConfig({ spec: {} })).toBeNull();
    expect(editableConfig({ spec: { ...base.spec, routes: [1] } })).toBeNull();
    expect(editableConfig({ ...base, spec: { ...base.spec, plugins: undefined } })).toBeNull();
  });
});

describe('managedDraftApi', () => {
  it('reads the draft as the version, the document and the base the editors compare with', async () => {
    const { api, sync } = adapter({ getDraft: async () => draftRead({ version: 4, document: base }) });
    const read = await sync.getDraft();
    expect(read).toEqual({ version: 4, draft: base, base });
    expect(api.getDraft).toHaveBeenCalledWith(SET_ID);
  });

  it('refuses a draft with no document, or one that is not shaped like a configuration, with a reason', async () => {
    const empty = adapter({ getDraft: async () => draftRead({ version: 0, document: null, content_sha256: null, validation: null }) });
    await expect(empty.sync.getDraft()).rejects.toMatchObject({ name: 'DraftNotEditable', reason: 'empty' });
    const odd = adapter({ getDraft: async () => draftRead({ document: { spec: [] } }) });
    await expect(odd.sync.getDraft()).rejects.toBeInstanceOf(DraftNotEditable);
    await expect(odd.sync.getDraft()).rejects.toMatchObject({ reason: 'shape' });
  });

  it('saves the parsed JSON with the CSRF token, the set and the version, and resolves with the new version', async () => {
    const { api, sync } = adapter();
    const saved = await sync.putDraft(JSON.stringify(base), 3);
    expect(saved).toEqual({ version: 4 });
    expect(api.putDraft).toHaveBeenCalledWith('csrf-1', SET_ID, base, 3);
  });

  it('validates the saved draft without a version and maps the answer to the local shape', async () => {
    const { api, sync } = adapter({
      validateDraft: async () => validationRead({ draft_version: 5, valid: false, errors: [{ code: 'x', pointer: '/spec', message: 'bad' }] }),
    });
    expect(await sync.validate()).toEqual({ version: 5, valid: false, errors: [{ code: 'x', pointer: '/spec', message: 'bad' }] });
    expect(api.validateDraft).toHaveBeenCalledWith('csrf-1', SET_ID);
  });

  it('has no explain, and says so in plain words', async () => {
    const { sync } = adapter();
    await expect(sync.explain({} as never)).rejects.toThrow(/not available/i);
  });

  it('keeps an ApiError an ApiError (the sync reads 412 and 401) but replaces its text with ours', async () => {
    const { sync } = adapter({ putDraft: async () => Promise.reject(new ApiError(412, 'version_conflict', 'The console server answered with HTTP 412.', { code: 'version_conflict' })) });
    const error = await sync.putDraft('{}', 1).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(412);
    expect((error as ApiError).message).toContain('newer draft');
  });

  it('turns no answer into plain text', async () => {
    const { sync } = adapter({ putDraft: async () => Promise.reject(new NoAnswer()) });
    const error = await sync.putDraft('{}', 1).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message.length).toBeGreaterThan(10);
  });

  it('sends exactly the JSON it was given, parsed, and nothing else', async () => {
    const { api, sync } = adapter();
    await sync.putDraft('{"spec":{"routes":[]}}', 2);
    expect(api.putDraft).toHaveBeenCalledWith('csrf-1', SET_ID, { spec: { routes: [] } }, 2);
  });
});
```

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/local/LocalSync.initial.test.tsx src/managed/managedDraftApi.test.ts 2>&1 | tail -12`
Expected: `DraftSyncApi` and `./managedDraftApi` are not exported; the version-0 save case does not call `putDraft`.

- [ ] **Step 3: Change `LocalSync.tsx`**

1. Replace the `ConsoleApi` import line with `import { ApiError, endsSession, type ConsoleApi } from '../api/client';` (unchanged) and add after the `AUTOSAVE_DELAY_MS` export:

```ts
/** The four calls the sync needs; the local console's `ConsoleApi` has them, and so does the managed adapter. */
export type DraftSyncApi = Pick<ConsoleApi, 'getDraft' | 'putDraft' | 'validate' | 'explain'>;

/** What the server "holds" when it has no document: never equal to the JSON of a draft, so the draft is unsaved. */
const NO_DOCUMENT = '';
```

2. In `LocalSyncProvider`'s parameter list and type, replace `api,\n  initialVersion,` with `api,\n  initialVersion,\n  initialServerJson,` and in the type add after `initialVersion: number;`:

```ts
  /**
   * What the server holds at `initialVersion`. Omitted: the draft the browser starts with (local mode). A string:
   * that JSON. `null`: not known to be the browser draft (a managed set that never had a draft, or edits restored
   * after a sign-in), so the first autosave writes the browser draft with `If-Match` set to `initialVersion`; if the
   * server has moved on, the usual 412 conflict is shown.
   */
  initialServerJson?: string | null;
```

and change `api: ConsoleApi;` to `api: DraftSyncApi;`.

3. Add after `const draftJson = useMemo(...)`:

```ts
  const startJson = initialServerJson === undefined ? draftJson : (initialServerJson ?? NO_DOCUMENT);
```

and use it in both places that start from `draftJson`: `useState<Server>(() => ({ version: initialVersion, json: startJson }))` and the ref `server: { version: initialVersion, json: startJson },`.

4. Update the doc comment of `LocalSyncProvider` by adding the sentence `With initialServerJson = null a draft the server does not hold yet is saved by the normal autosave.`

- [ ] **Step 4: Add the strings**

In `apps/web-console/src/i18n/managedPublish.ts` replace `export const publishStrings = {} as const;` with:

```ts
export const publishStrings = {
  draft: {
    notEditable: (reason: 'empty' | 'shape') =>
      reason === 'empty'
        ? 'This deployment set has no draft yet.'
        : 'The saved draft is not shaped like a gateway configuration, so the editors cannot open it.',
    explainUnavailable: 'Explain is not available in the managed console.',
  },
} as const;
```

- [ ] **Step 5: Write the adapter**

Create `apps/web-console/src/managed/managedDraftApi.ts`:

```ts
import { ApiError, BackendUnavailable, NoAnswer } from '../api/client';
import type { GatewayConfig } from '../contract/native-config';
import { publishStrings } from '../i18n/managedPublish';
import type { DraftSyncApi } from '../local/LocalSync';
import type { ManagedApi } from './ManagedApi';
import { describeProblem } from './managedErrors';

const LISTS = ['listeners', 'routes', 'backends', 'policies', 'plugins'] as const;
const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);

/**
 * The document as the editors need it, or null. The schema requires the five lists, so a draft that passed the
 * control plane's check always has them; one that did not (the control plane accepts any JSON object as a draft)
 * is not opened, and the page offers to start again from the current revision. Nothing is filled in: a draft the
 * editors "repaired" on opening would differ from the server's and be saved without the user having edited it.
 */
export function editableConfig(document: unknown): GatewayConfig | null {
  if (!isRecord(document) || !isRecord(document.spec)) return null;
  const spec = document.spec;
  for (const key of LISTS) {
    const list = spec[key];
    if (!Array.isArray(list) || !list.every(isRecord)) return null;
  }
  return document as unknown as GatewayConfig;
}

export class DraftNotEditable extends Error {
  constructor(readonly reason: 'empty' | 'shape') {
    super(publishStrings.draft.notEditable(reason));
    this.name = 'DraftNotEditable';
  }
}

/**
 * Our own text for an error, and nothing else changed: an ApiError stays an ApiError with its status and code
 * (the sync reads 412 and 401), so only the message the page may show is replaced. The text the local client puts
 * on a missing answer talks about the local console; the managed pages never show it.
 */
function plain(error: unknown): unknown {
  if (error instanceof ApiError) return new ApiError(error.status, error.code, describeProblem(error).text, error.body, error.retryAfter);
  if (error instanceof NoAnswer || error instanceof BackendUnavailable) return new Error(describeProblem(error).text);
  return error;
}

const translated =
  <A extends unknown[], R>(call: (...args: A) => Promise<R>) =>
  async (...args: A): Promise<R> => {
    try {
      return await call(...args);
    } catch (error) {
      throw plain(error);
    }
  };

/**
 * The managed console's draft behind the interface `LocalSyncProvider` already speaks. `base` is what Reset and the
 * "changed" markers compare with: the current revision, or the bundled example for a set that was never published.
 */
export function managedDraftApi({ api, csrfToken, setId, base }: { api: ManagedApi; csrfToken: string; setId: string; base: GatewayConfig }): DraftSyncApi {
  return {
    getDraft: translated(async () => {
      const read = await api.getDraft(setId);
      if (read.document === null) throw new DraftNotEditable('empty');
      const draft = editableConfig(read.document);
      if (!draft) throw new DraftNotEditable('shape');
      return { version: read.version, draft, base };
    }),
    putDraft: translated(async (json: string, version: number) => {
      const saved = await api.putDraft(csrfToken, setId, JSON.parse(json) as unknown, version);
      return { version: saved.version };
    }),
    // No `If-Match`: a draft that moved on is reported through the version in the answer (`serverMovedOn`).
    validate: translated(async () => {
      const result = await api.validateDraft(csrfToken, setId);
      return { version: result.draft_version, valid: result.valid, errors: result.errors };
    }),
    explain: async () => {
      throw new Error(publishStrings.draft.explainUnavailable);
    },
  };
}
```

- [ ] **Step 6: Run the tests, type check and lint**

Run: `cd apps/web-console && pnpm exec vitest run src/local src/managed/managedDraftApi.test.ts 2>&1 | tail -8 && pnpm typecheck && pnpm exec eslint src/local src/managed src/i18n`
Expected: every local test passes unchanged (the 20-odd `LocalSync` and `LocalMode` cases are the regression guard for "local mode does not change"), the new cases pass, `tsc` and eslint print nothing.

- [ ] **Step 7: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): let the draft sync start from a server that holds no document and add the managed draft adapter"
```

---

### Task 8: Unsaved edits survive the sign-in redirect

Plan decision 5; the U3m-a carry-over "an unsaved draft cannot survive a full-page IdP redirect"; spec §6.4. When the session ends, the only way back in is a full-page navigation to the identity provider, which throws away everything React holds. The control plane keeps what the last autosave stored (autosave runs 800 ms after each edit). What is lost is an edit made in the last moment and, worse, edits that could not be saved because the session was already gone. This task keeps those edits in the tab's `sessionStorage` and offers them back after the next sign-in.

What is kept, exactly: the draft document, the set id, the signed-in subject, the draft version the edits were based on and the time. What is not kept: open dialogs, forms that were open, the review state, a validation result, anything about a token. The entry belongs to this tab, is never sent anywhere, expires after 8 hours, is removed when the user signs out, and is removed without being shown when the signed-in subject is a different person.

**Files:**
- Create: `apps/web-console/src/managed/heldDraft.ts`, `apps/web-console/src/managed/heldDraft.test.ts`, `apps/web-console/src/managed/HeldDraftPrompt.tsx`, `apps/web-console/src/managed/HeldDraftPrompt.test.tsx`, `apps/web-console/src/managed/SignInPages.test.tsx`
- Modify: `apps/web-console/src/managed/SignInPages.tsx`, `apps/web-console/src/managed/ManagedRoot.tsx`, `apps/web-console/src/i18n/managedPublish.ts`

**Interfaces:**
- Consumes: `editableConfig` (Task 7), `pointerDiff` (Task 6), `SessionEndedPanel` (Task 3).
- Produces:
  - `heldDraft.ts`: `interface HeldDraft { setId: string; subject: string; baseVersion: number; savedAt: number; draft: unknown }`; `type HoldResult = 'none' | 'held' | 'too_large' | 'unavailable'`; `HOLD_MAX_AGE_MS = 8 * 60 * 60 * 1000`; `HOLD_MAX_CHARS = 2_000_000`; `holdDraft(entry, storage?): HoldResult`; `readHeldDraft({ subject, setId, now? }, storage?): HeldDraft | null`; `clearHeldDraft(storage?)`.
  - `HeldDraftPrompt.tsx`: `HeldDraftPrompt({ held, serverDocument, onRestore, onDiscard })`.
  - `ManagedRoot`: a ref `holder: MutableRefObject<(() => HoldResult) | null>` that the draft boundary (Task 9) fills; `endSession()` calls it before the session-ended panel replaces the page.
  - `SessionEndedPanel({ held })` with `held?: HoldResult`.
  - `publishStrings.held`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/heldDraft.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { clearHeldDraft, HOLD_MAX_AGE_MS, HOLD_MAX_CHARS, holdDraft, readHeldDraft, type HeldDraft } from './heldDraft';

class MemoryStorage implements Storage {
  private data = new Map<string, string>();
  get length() {
    return this.data.size;
  }
  clear() {
    this.data.clear();
  }
  getItem(key: string) {
    return this.data.get(key) ?? null;
  }
  key(index: number) {
    return [...this.data.keys()][index] ?? null;
  }
  removeItem(key: string) {
    this.data.delete(key);
  }
  setItem(key: string, value: string) {
    this.data.set(key, value);
  }
}

const NOW = Date.parse('2026-12-21T10:00:00Z');
const entry = (over: Partial<HeldDraft> = {}): HeldDraft => ({ setId: 'S1', subject: 'user-1', baseVersion: 4, savedAt: NOW, draft: { spec: { routes: [] } }, ...over });

describe('the held draft', () => {
  it('keeps the draft, the set, the subject, the base version and the time, and nothing else', () => {
    const storage = new MemoryStorage();
    expect(holdDraft(entry(), storage)).toBe('held');
    expect(storage.length).toBe(1);
    const stored = JSON.parse(storage.getItem(storage.key(0)!)!) as Record<string, unknown>;
    expect(Object.keys(stored).sort()).toEqual(['base_version', 'draft', 'saved_at', 'set_id', 'subject', 'v']);
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW + 1000 }, storage)).toEqual(entry());
  });

  it('keeps one entry per tab: a second set replaces the first', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    holdDraft(entry({ setId: 'S2' }), storage);
    expect(storage.length).toBe(1);
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW }, storage)).toBeNull();
    expect(readHeldDraft({ subject: 'user-1', setId: 'S2', now: NOW }, storage)).not.toBeNull();
  });

  it('does not offer an entry of another set, and keeps it for when its own set is opened', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(readHeldDraft({ subject: 'user-1', setId: 'other', now: NOW }, storage)).toBeNull();
    expect(storage.length).toBe(1);
  });

  it('removes an entry of another person without showing it', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(readHeldDraft({ subject: 'someone-else', setId: 'S1', now: NOW }, storage)).toBeNull();
    expect(storage.length).toBe(0);
  });

  it('removes an entry older than 8 hours and accepts one just under', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW + HOLD_MAX_AGE_MS - 1 }, storage)).not.toBeNull();
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW + HOLD_MAX_AGE_MS }, storage)).toBeNull();
    expect(storage.length).toBe(0);
  });

  it('removes anything that is not an entry of this version', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    const key = storage.key(0)!;
    for (const bad of ['not json', '[]', 'null', '{"v":2}', JSON.stringify({ v: 1, set_id: 'S1', subject: 'user-1', base_version: 'x', saved_at: NOW, draft: {} })]) {
      storage.setItem(key, bad);
      expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW }, storage)).toBeNull();
      expect(storage.length).toBe(0);
      storage.setItem(key, bad);
    }
  });

  it('refuses a draft that is too large for the tab, and drops the older entry so it is not restored by mistake', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(holdDraft(entry({ draft: { text: 'x'.repeat(HOLD_MAX_CHARS) } }), storage)).toBe('too_large');
    expect(storage.length).toBe(0);
  });

  it('says so when the browser will not store it, and does not throw', () => {
    const broken = new MemoryStorage();
    broken.setItem = () => {
      throw new DOMException('quota', 'QuotaExceededError');
    };
    expect(holdDraft(entry(), broken)).toBe('unavailable');
    const denied = {
      get length(): number {
        throw new DOMException('denied', 'SecurityError');
      },
    } as unknown as Storage;
    expect(holdDraft(entry(), denied)).toBe('unavailable');
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW }, denied)).toBeNull();
    expect(() => clearHeldDraft(denied)).not.toThrow();
  });

  it('clears', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    clearHeldDraft(storage);
    expect(storage.length).toBe(0);
  });
});
```

Create `apps/web-console/src/managed/HeldDraftPrompt.test.tsx`:

```tsx
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { HeldDraftPrompt } from './HeldDraftPrompt';

const held = (draft: unknown) => ({ setId: 'S1', subject: 'u', baseVersion: 4, savedAt: Date.parse('2026-12-21T10:00:00Z'), draft });

describe('HeldDraftPrompt', () => {
  it('names the number of changes against the draft the control plane holds, and offers both choices', async () => {
    const onRestore = vi.fn();
    const onDiscard = vi.fn();
    render(<HeldDraftPrompt held={held({ a: 1, b: 2, c: 3 })} serverDocument={{ a: 1 }} onRestore={onRestore} onDiscard={onDiscard} />);
    expect(screen.getByRole('heading', { name: /unsaved edits/i })).toBeInTheDocument();
    expect(screen.getByText(/2 changes/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Restore my edits' }));
    expect(onRestore).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole('button', { name: 'Discard them' }));
    expect(onDiscard).toHaveBeenCalledTimes(1);
  });

  it('says one change in the singular and names the draft that is not saved yet when the set has none', () => {
    render(<HeldDraftPrompt held={held({ a: 2 })} serverDocument={{ a: 1 }} onRestore={() => undefined} onDiscard={() => undefined} />);
    expect(screen.getByText(/1 change\b/)).toBeInTheDocument();
    render(<HeldDraftPrompt held={held({ a: 2 })} serverDocument={null} onRestore={() => undefined} onDiscard={() => undefined} />);
    expect(screen.getAllByText(/no saved draft/i).length).toBeGreaterThan(0);
  });

  it('puts focus on the heading so a screen reader starts there', () => {
    render(<HeldDraftPrompt held={held({})} serverDocument={{}} onRestore={() => undefined} onDiscard={() => undefined} />);
    expect(screen.getByRole('heading', { name: /unsaved edits/i })).toHaveFocus();
  });
});
```

Create `apps/web-console/src/managed/SignInPages.test.tsx`:

```tsx
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { SessionEndedPanel } from './SignInPages';

describe('SessionEndedPanel', () => {
  it('has the sign-in link and the original sentence when nothing was unsaved', () => {
    render(<SessionEndedPanel />);
    expect(screen.getByRole('link', { name: 'Sign in again' })).toHaveAttribute('href', expect.stringContaining('/api/auth/login'));
    expect(screen.getByRole('alert')).toHaveTextContent('Your session ended. Sign in again.');
    expect(screen.queryByText(/unsaved edits/i)).toBeNull();
  });

  it.each([
    ['held', /kept in this browser tab/],
    ['too_large', /too large/],
    ['unavailable', /does not let the console keep/],
  ] as const)('tells what happens to unsaved edits when the result is %s', (held, pattern) => {
    render(<SessionEndedPanel held={held} />);
    expect(screen.getByText(pattern)).toBeInTheDocument();
  });

  it('says nothing extra for none', () => {
    render(<SessionEndedPanel held="none" />);
    expect(screen.queryByText(/unsaved edits/i)).toBeNull();
  });
});
```

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/heldDraft.test.ts src/managed/HeldDraftPrompt.test.tsx src/managed/SignInPages.test.tsx 2>&1 | tail -10`
Expected: the three modules do not export what the tests import.

- [ ] **Step 3: The strings**

In `managedPublish.ts` add, inside `publishStrings` after `draft`:

```ts
  held: {
    title: 'You have unsaved edits from before you signed out',
    body: (changes: number, when: string, empty: boolean) =>
      `Your session ended before these edits were saved. ${
        empty ? 'The control plane has no saved draft for this set, so all of it is new' : `They differ from the draft the control plane holds by ${changes} ${changes === 1 ? 'change' : 'changes'}`
      }. They were kept in this browser tab at ${when}.`,
    restore: 'Restore my edits',
    discard: 'Discard them',
    note: 'Restoring puts them back in the editor and saves them again unless someone changed the draft in the meantime. In that case you choose between the two versions.',
    sessionEnded: {
      held: 'Your unsaved edits are kept in this browser tab. After you sign in you can restore them or discard them.',
      too_large: 'Your unsaved edits are too large to keep in this browser tab, so they are lost when you sign in again.',
      unavailable: 'This browser does not let the console keep your unsaved edits, so they are lost when you sign in again.',
    },
  },
```

- [ ] **Step 4: The store**

Create `apps/web-console/src/managed/heldDraft.ts`:

```ts
/**
 * Edits that were not saved when the session ended, kept in this tab's `sessionStorage` across the full-page
 * sign-in (plan decision 5). It holds the draft document, the set, the signed-in subject, the draft version the
 * edits were based on and the time. It never holds a token, is never sent anywhere, and lives only as long as the
 * tab does.
 */
export interface HeldDraft {
  setId: string;
  subject: string;
  baseVersion: number;
  savedAt: number;
  draft: unknown;
}

export type HoldResult = 'none' | 'held' | 'too_large' | 'unavailable';

export const HOLD_MAX_AGE_MS = 8 * 60 * 60 * 1000;
/** Browsers keep about 5 million characters per origin in sessionStorage; stay well under, or nothing else fits. */
export const HOLD_MAX_CHARS = 2_000_000;

const KEY = 'zaaf.managed.heldDraft';
const VERSION = 1;

const defaultStorage = (): Storage => window.sessionStorage;

export function clearHeldDraft(storage?: Storage): void {
  try {
    (storage ?? defaultStorage()).removeItem(KEY);
  } catch {
    // Storage that cannot be reached holds nothing we could leave behind.
  }
}

export function holdDraft(entry: HeldDraft, storage?: Storage): HoldResult {
  try {
    const target = storage ?? defaultStorage();
    // An older entry is dropped first: after a failed write it must not be offered in place of this one.
    target.removeItem(KEY);
    const text = JSON.stringify({ v: VERSION, set_id: entry.setId, subject: entry.subject, base_version: entry.baseVersion, saved_at: entry.savedAt, draft: entry.draft });
    if (text.length > HOLD_MAX_CHARS) return 'too_large';
    target.setItem(KEY, text);
    return 'held';
  } catch {
    return 'unavailable';
  }
}

/**
 * The entry for this person and this set, or null. An entry of another person, an entry older than
 * `HOLD_MAX_AGE_MS` and anything that does not look like an entry are removed; an entry of another set stays.
 */
export function readHeldDraft({ subject, setId, now = Date.now() }: { subject: string; setId: string; now?: number }, storage?: Storage): HeldDraft | null {
  try {
    const target = storage ?? defaultStorage();
    const text = target.getItem(KEY);
    if (text === null) return null;
    const drop = () => {
      target.removeItem(KEY);
      return null;
    };
    let value: unknown;
    try {
      value = JSON.parse(text);
    } catch {
      return drop();
    }
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return drop();
    const record = value as Record<string, unknown>;
    if (record.v !== VERSION || typeof record.set_id !== 'string' || typeof record.subject !== 'string' || typeof record.base_version !== 'number' || typeof record.saved_at !== 'number' || !('draft' in record)) {
      return drop();
    }
    if (record.subject !== subject || now - record.saved_at >= HOLD_MAX_AGE_MS) return drop();
    if (record.set_id !== setId) return null;
    return { setId: record.set_id, subject: record.subject, baseVersion: record.base_version, savedAt: record.saved_at, draft: record.draft };
  } catch {
    return null;
  }
}
```

- [ ] **Step 5: The prompt**

Create `apps/web-console/src/managed/HeldDraftPrompt.tsx`:

```tsx
import { useEffect, useMemo, useRef } from 'react';
import { publishStrings } from '../i18n/managedPublish';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { Button } from '../ui/Button';
import type { HeldDraft } from './heldDraft';
import { pointerDiff } from './pointerDiff';
import styles from './Managed.module.css';

const t = publishStrings.held;

/**
 * Shown after sign-in, before the editors mount, when this tab kept edits the session ended on. The choice has to
 * come first because the editors start from one draft or the other.
 */
export function HeldDraftPrompt({
  held,
  serverDocument,
  onRestore,
  onDiscard,
}: {
  held: HeldDraft;
  /** The draft the control plane holds now, or null when the set has none. */
  serverDocument: unknown;
  onRestore: () => void;
  onDiscard: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  const changes = useMemo(() => (serverDocument === null ? 0 : pointerDiff(serverDocument, held.draft).length), [serverDocument, held.draft]);
  const when = new Date(held.savedAt).toLocaleString();
  return (
    <AuthLayout note="">
      <div className={authStyles.card} role="region" aria-labelledby="held-title">
        <h1 id="held-title" ref={heading} tabIndex={-1} className={authStyles.title}>
          {t.title}
        </h1>
        <p className={authStyles.intro}>{t.body(changes, when, serverDocument === null)}</p>
        <p className={styles.muted}>{t.note}</p>
        <div className={styles.actions}>
          <Button variant="primary" onPress={onRestore}>
            {t.restore}
          </Button>
          <Button variant="secondary" onPress={onDiscard}>
            {t.discard}
          </Button>
        </div>
      </div>
    </AuthLayout>
  );
}
```

`Managed.module.css` already has `.muted`; add the `.actions` class at its end (the prompt, the publish dialog and the result card share it):

```css
.actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3);
  margin-top: var(--space-4);
}
```

- [ ] **Step 6: Wire the session-ended panel and `ManagedRoot`**

In `SignInPages.tsx`: add `import { publishStrings } from '../i18n/managedPublish';` and `import type { HoldResult } from './heldDraft';` and change `SessionEndedPanel` to:

```tsx
export function SessionEndedPanel({ held = 'none' }: { held?: HoldResult }) {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.sessionEndedTitle}</h1>
        <p role="alert" className={authStyles.notice}>
          {t.signIn.sessionEnded}
        </p>
        {held !== 'none' && <p className={authStyles.intro}>{publishStrings.held.sessionEnded[held]}</p>}
        <a className={styles.signInLink} href={loginHref(LOGIN_PATH, window.location)}>
          {t.signIn.signInAgain}
        </a>
      </div>
    </AuthLayout>
  );
}
```

(`loginHref`, `LOGIN_PATH`, `t` and `styles` are the imports the moved component already has; if `SignInPages.tsx` imports `loginHref` from `./ManagedRoot` the cycle already exists from Task 3 and is unchanged.)

In `ManagedRoot.tsx`:
1. Add `import type { HoldResult } from './heldDraft';` and `import { clearHeldDraft } from './heldDraft';` (merge into one import).
2. After `const [ended, setEnded] = useState(false);` add:

```ts
  // The draft boundary (Task 9) fills this with a function that keeps unsaved edits; it is called before the page is replaced.
  const holder = useRef<(() => HoldResult) | null>(null);
  const [heldResult, setHeldResult] = useState<HoldResult>('none');
  /** The session is over: keep what the editors hold that the control plane does not, then replace the page. */
  const endSession = useCallback(() => {
    setHeldResult(holder.current?.() ?? 'none');
    setEnded(true);
  }, []);
```

3. In `refreshAccess`, replace `if (isSessionEnded(error)) setEnded(true);` with `if (isSessionEnded(error)) endSession();` and add `endSession` to its dependency list. Replace `const onSessionEnded = useCallback(() => setEnded(true), []);` with `const onSessionEnded = endSession;`.
4. In `logout`, before `setSigningOut(true);` add `clearHeldDraft();` (signing out removes the kept edits).
5. Replace both `<SessionEndedPanel />` usages with `<SessionEndedPanel held={heldResult} />`.

(The boundary that fills `holder` and receives it as a prop is added in Task 9; until then `holder.current` stays null and the behaviour is unchanged.)

- [ ] **Step 7: Run the tests, type check and lint**

Run: `cd apps/web-console && pnpm exec vitest run src/managed 2>&1 | tail -6 && pnpm typecheck && pnpm exec eslint src/managed src/i18n`
Expected: all pass (the existing `ManagedRoot` session tests are the regression guard for `endSession`), nothing from `tsc` or eslint.

- [ ] **Step 8: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): keep unsaved edits in the tab across the sign-in redirect and offer them back"
```

---

### Task 9: The draft boundary, the editors, the permission notice and the enabled navigation

Plan decisions 6, 7 and 13; spec §8, D8. This task turns the editors on. A `ManagedDraftBoundary` sits inside `ManagedRoot`, loads what the set needs once, and mounts the providers the local editors already use above the header and the pages. For an editor that is the draft; for a viewer it is a read-only view of the current revision (so Overview and the traffic map keep working). The editor routes are added behind an `EditorGate`, so a viewer who follows a direct link reads a permission notice instead of "Page not found".

**Amended after review (the code below is the first version and is superseded where it says otherwise):** (1) the boundary keeps the shell on a load failure and on a draft the editors cannot open: `DraftSource` gains `failed { part, error, retry }` and `unopenable { reason, example, revision, generation, onStart }`, `EditorGate`, Overview (`DraftCounts`) and the traffic map draw them through `DraftUnavailable` in the page area, `EmptyDraftPage` is a card, not a full page, `DraftBar` draws nothing without a draft, and a viewer's failed read falls back to `none` with a `failure` that carries Try again; only the first load ("Loading the draft…" or "Loading the current revision…") and the held-draft question are full-page. (2) The outcome of "Refresh my access" is kept by `ManagedRoot` (`accessOutcome`, `reportAccessOutcome`, tied to the address it was asked on), because promoting a viewer to editor replaces the page while the draft loads. (3) The held draft is compared with the server draft by value, not by key order (`sameDocument`).

**Files:**
- Create: `apps/web-console/src/managed/DraftSource.tsx`, `apps/web-console/src/managed/useBoundaryData.ts`, `apps/web-console/src/managed/ManagedDraftBoundary.tsx`, `apps/web-console/src/managed/ManagedDraftBoundary.test.tsx`, `apps/web-console/src/managed/EmptyDraftPage.tsx`, `apps/web-console/src/managed/EditorGate.tsx`, `apps/web-console/src/managed/EditorGate.test.tsx`, `apps/web-console/src/managed/DraftBar.tsx`, `apps/web-console/src/managed/DraftBar.test.tsx`, `apps/web-console/src/managed/ManagedTrafficMap.tsx`, `apps/web-console/src/shell/DraftStatus.tsx`, `apps/web-console/src/pages/managed/DraftCounts.tsx`, `apps/web-console/src/pages/managed/SetOverviewPage.draft.test.tsx`, `apps/web-console/src/pages/traffic/TrafficMapPage.managed.test.tsx`, `apps/web-console/src/managed/editorRoutes.test.tsx`, `apps/web-console/src/test/sessionValue.ts`
- Modify: `apps/web-console/src/managed/managedRoutes.tsx`, `apps/web-console/src/managed/managedNav.ts`, `apps/web-console/src/managed/managedNav.test.tsx`, `apps/web-console/src/managed/ManagedRoot.tsx`, `apps/web-console/src/managed/ManagedHeader.tsx`, `apps/web-console/src/pages/managed/SetOverviewPage.tsx`, `apps/web-console/src/pages/traffic/TrafficMapPage.tsx`, `apps/web-console/src/shell/Header.tsx`, `apps/web-console/src/i18n/managedPublish.ts`, `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/managed/Managed.module.css`

**Interfaces:**
- Consumes: Task 5 calls, Task 7 `managedDraftApi`/`editableConfig`/`DraftNotEditable`, Task 8 `holdDraft`/`readHeldDraft`/`clearHeldDraft`/`HeldDraftPrompt`/`HoldResult`, `LocalSyncProvider`, `DraftProvider`, `usePolled`, `allowed` from `roles.ts`.
- Produces:
  - `DraftSource.tsx`: `type DraftSource = { kind: 'draft' } | { kind: 'revision'; generation: number } | { kind: 'none' }`, `DraftSourceProvider`, `useDraftSource()`.
  - `ManagedDraftBoundary({ session, holder, children })`.
  - `EditorGate({ children })` (renders the notice unless `allowed(role, 'editDraft')`).
  - `DraftBar()` (schema check, validation and save state, Validate button; editors only).
  - `shell/DraftStatus.tsx`: `SaveState`, `ValidationState` (moved out of `Header.tsx`, behaviour unchanged).
  - `TrafficMapPage({ feed?, fromLabel?, notice? })`.
  - `test/sessionValue.ts`: `fakeSessionValue(over?)` for tests of anything that reads `useManagedSet`.
  - `managedNav.editReason(role): string | null` (null for an editor).

- [ ] **Step 1: A session value for tests**

Create `apps/web-console/src/test/sessionValue.ts`:

```ts
import { makeCanAtLeast, type ManagedSessionValue } from '../managed/ManagedContext';
import type { ManagedApi } from '../managed/ManagedApi';
import type { ManagedRole } from '../managed/types';
import { fakeManagedApi, meWith, OTHER_SET_ID, SET_ID, setSummary } from './fakeManagedApi';

/** A `ManagedSessionValue` for a test that mounts one component, with the fake API unless one is given. */
export function fakeSessionValue(
  over: Partial<ManagedSessionValue> & { role?: ManagedRole | null; api?: ManagedApi } = {},
): ManagedSessionValue {
  const { role = 'editor', api = fakeManagedApi({}, role), ...rest } = over;
  const set = setSummary();
  return {
    api,
    subject: 'user-1',
    display: 'Vera Viewer',
    csrfToken: 'csrf-1',
    me: meWith(role),
    sets: [set, setSummary({ id: OTHER_SET_ID, name: 'search', generation: 0, draft_version: 0 })],
    set,
    role,
    isGlobalAdmin: false,
    refreshAccess: async () => true,
    accessError: null,
    assign: () => undefined,
    logout: async () => undefined,
    canAtLeast: makeCanAtLeast(role),
    ...rest,
  };
}

export { SET_ID };
```

- [ ] **Step 2: Write the failing tests**

Create `apps/web-console/src/managed/ManagedDraftBoundary.test.tsx`:

```tsx
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { useLocalSync } from '../local/LocalSync';
import { draftRead, fakeManagedApi, revision, SET_ID, setSummary } from '../test/fakeManagedApi';
import { fakeSessionValue } from '../test/sessionValue';
import { useDraftSource } from './DraftSource';
import { clearHeldDraft, holdDraft, readHeldDraft, type HoldResult } from './heldDraft';
import { ManagedDraftBoundary } from './ManagedDraftBoundary';

const example = loadExampleConfig();

function Probe() {
  const source = useDraftSource();
  const { draft, dispatch } = useDraft();
  const sync = useLocalSync();
  return (
    <div>
      <p data-testid="source">{source.kind}</p>
      <p data-testid="routes">{draft.spec.routes.length}</p>
      <p data-testid="status">{sync?.saveStatus ?? 'no sync'}</p>
      <button
        type="button"
        onClick={() => {
          const route = draft.spec.routes[0]!;
          dispatch({ type: 'upsertRoute', previousId: route.id, route: { ...route, hostnames: ['edited.example'] } });
        }}
      >
        edit
      </button>
    </div>
  );
}

function ViewerProbe() {
  const source = useDraftSource();
  return <p data-testid="source">{source.kind}</p>;
}

const revisionOf = (generation: number) => ({ ...revision(generation), document: example });

function mount(over: Parameters<typeof fakeManagedApi>[0] = {}, role: 'viewer' | 'editor' = 'editor', holder = { current: null as (() => HoldResult) | null }, set = setSummary()) {
  const api = fakeManagedApi({ getDraft: async () => draftRead({ document: example }), getRevision: async (_s, g) => revisionOf(g), getSet: async () => set, ...over }, role);
  const session = fakeSessionValue({ api, role, set });
  const view = render(
    <ManagedDraftBoundary session={session} holder={holder}>
      {role === 'viewer' ? <ViewerProbe /> : <Probe />}
    </ManagedDraftBoundary>,
  );
  return { api, holder, session, unmount: view.unmount };
}

beforeEach(() => clearHeldDraft());
afterEach(() => clearHeldDraft());

describe('ManagedDraftBoundary for an editor', () => {
  it('loads the draft and the set once, and mounts the editors on it without saving anything', async () => {
    const { api } = mount();
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
    expect(screen.getByTestId('routes')).toHaveTextContent(String(example.spec.routes.length));
    expect(screen.getByTestId('status')).toHaveTextContent('saved');
    expect(api.getDraft).toHaveBeenCalledTimes(1);
    expect(api.getDraft.mock.calls[0]![0]).toBe(SET_ID);
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 5, expect.anything());
    expect(api.putDraft).not.toHaveBeenCalled();
  });

  it('says why it cannot load, and tries again', async () => {
    const getDraft = vi.fn().mockRejectedValueOnce(new ApiError(502, 'control_plane_unreachable', 't', {})).mockResolvedValue(draftRead({ document: example }));
    mount({ getDraft });
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
  });

  it('offers a set with no draft a choice, and saves the chosen start with version 0', async () => {
    const { api } = mount({ getDraft: async () => draftRead({ version: 0, document: null, content_sha256: null, validation: null }) }, 'editor', undefined, setSummary({ generation: 0, draft_version: 0 }));
    expect(await screen.findByRole('heading', { name: 'This deployment set has no draft yet' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /current revision/i })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Start from the example configuration' }));
    expect(await screen.findByTestId('status')).toHaveTextContent('pending');
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1), { timeout: 3000 });
    const [csrf, setId, document, version] = api.putDraft.mock.calls[0]!;
    expect([csrf, setId, version]).toEqual(['csrf-1', SET_ID, 0]);
    expect(document).toEqual(example);
    await waitFor(() => expect(screen.getByTestId('status')).toHaveTextContent('saved'));
  });

  it('does not open a draft that is not shaped like a configuration, and replaces it only after a confirmation', async () => {
    const { api } = mount({ getDraft: async () => draftRead({ version: 6, document: { spec: [] } }) });
    expect(await screen.findByText(/not shaped like a gateway configuration/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /Start from the current revision/ }));
    expect(api.putDraft).not.toHaveBeenCalled();
    await userEvent.click(await screen.findByRole('button', { name: 'Replace the draft' }));
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1), { timeout: 3000 });
    expect(api.putDraft.mock.calls[0]![3]).toBe(6);
  });

  it('keeps unsaved edits for the sign-in redirect through the holder, and reports nothing to keep when there are none', async () => {
    const { holder, session } = mount({ putDraft: () => new Promise<never>(() => undefined) });
    await screen.findByTestId('source');
    expect(holder.current).not.toBeNull();
    expect(holder.current!()).toBe('none');
    await userEvent.click(screen.getByRole('button', { name: 'edit' }));
    expect(holder.current!()).toBe('held');
    const held = readHeldDraft({ subject: session.subject, setId: SET_ID });
    expect(held).toMatchObject({ setId: SET_ID, subject: 'user-1', baseVersion: 3 });
    expect((held!.draft as typeof example).spec.routes[0]!.hostnames).toEqual(['edited.example']);
  });

  it('removes the holder when it goes away', async () => {
    const holder = { current: null as (() => HoldResult) | null };
    const { unmount } = mount({}, 'editor', holder);
    await screen.findByTestId('source');
    expect(holder.current).not.toBeNull();
    unmount();
    expect(holder.current).toBeNull();
  });
});

describe('ManagedDraftBoundary and edits kept across a sign-in', () => {
  const heldEdit = () => {
    const edited = structuredClone(example);
    edited.spec.routes[0]!.hostnames = ['held.example'];
    holdDraft({ setId: SET_ID, subject: 'user-1', baseVersion: 3, savedAt: Date.now(), draft: edited });
  };

  it('offers them before the editors open, and restores them with the old base version', async () => {
    heldEdit();
    const { api } = mount();
    expect(await screen.findByRole('heading', { name: /unsaved edits/i })).toBeInTheDocument();
    expect(screen.queryByTestId('source')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Restore my edits' }));
    expect(await screen.findByTestId('status')).toHaveTextContent('pending');
    expect(readHeldDraft({ subject: 'user-1', setId: SET_ID })).toBeNull();
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1), { timeout: 3000 });
    expect(api.putDraft.mock.calls[0]![3]).toBe(3);
    expect((api.putDraft.mock.calls[0]![2] as typeof example).spec.routes[0]!.hostnames).toEqual(['held.example']);
  });

  it('discards them, and opens the editors on the server draft', async () => {
    heldEdit();
    const { api } = mount();
    await userEvent.click(await screen.findByRole('button', { name: 'Discard them' }));
    expect(await screen.findByTestId('status')).toHaveTextContent('saved');
    expect(readHeldDraft({ subject: 'user-1', setId: SET_ID })).toBeNull();
    expect(api.putDraft).not.toHaveBeenCalled();
  });

  it('shows nothing of another person, and drops it', async () => {
    holdDraft({ setId: SET_ID, subject: 'someone-else', baseVersion: 3, savedAt: Date.now(), draft: example });
    mount();
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
    expect(screen.queryByRole('heading', { name: /unsaved edits/i })).toBeNull();
    expect(readHeldDraft({ subject: 'someone-else', setId: SET_ID })).toBeNull();
  });

  it('does not ask when the kept draft is the same as the server draft', async () => {
    holdDraft({ setId: SET_ID, subject: 'user-1', baseVersion: 3, savedAt: Date.now(), draft: example });
    mount();
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
  });
});

describe('ManagedDraftBoundary for a viewer', () => {
  it('never reads the draft; it shows the current revision', async () => {
    const { api } = mount({}, 'viewer');
    expect(await screen.findByTestId('source')).toHaveTextContent('revision');
    expect(api.getDraft).not.toHaveBeenCalled();
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 5, expect.anything());
  });

  it('has nothing to show for a set that was never published, and reads no revision', async () => {
    const { api } = mount({ getSet: async () => setSummary({ generation: 0 }) }, 'viewer', undefined, setSummary({ generation: 0 }));
    expect(await screen.findByTestId('source')).toHaveTextContent('none');
    expect(api.getRevision).not.toHaveBeenCalled();
  });
});

describe('ManagedDraftBoundary outside a set', () => {
  it('renders its children as they are', () => {
    const session = fakeSessionValue({ set: null });
    render(
      <ManagedDraftBoundary session={session} holder={{ current: null }}>
        <p>the set list</p>
      </ManagedDraftBoundary>,
    );
    expect(screen.getByText('the set list')).toBeInTheDocument();
  });
});
```

Create `apps/web-console/src/managed/EditorGate.test.tsx`:

```tsx
import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { draftRead, fakeManagedApi } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';
import { loadExampleConfig } from '../draft/example';

const example = loadExampleConfig();
const apiFor = (role: 'viewer' | 'editor') =>
  fakeManagedApi({ getDraft: async () => draftRead({ document: example }), getRevision: async (_s, g) => ({ set_id: 's', generation: g, content_sha256: 'ab'.repeat(32), draft_version: 1, published_by: 'p', published_at: '2026-12-16T10:00:00Z', kind: 'publish', rollback_of: null, max_stale_seconds: null, document: example }) }, role);

describe('direct links to the editors', () => {
  it.each(['/sets/payments/routes', '/sets/payments/routes/new', '/sets/payments/upstreams', '/sets/payments/policies', '/sets/payments/reverse-proxy/entrypoints'])(
    'show a viewer the permission notice for %s, not "Page not found"',
    async (path) => {
      renderManaged(path, apiFor('viewer'));
      expect(await screen.findByRole('heading', { name: 'You cannot edit this deployment set' })).toBeInTheDocument();
      expect(screen.getByText('Requires editor role. Your role on this set: viewer.')).toBeInTheDocument();
      expect(screen.queryByText(/page not found/i)).toBeNull();
      expect(screen.getByRole('link', { name: 'Back to the overview' })).toHaveAttribute('href', '/sets/payments/');
    },
  );

  it('opens the route list for an editor', async () => {
    renderManaged('/sets/payments/routes', apiFor('editor'));
    expect(await screen.findByRole('heading', { name: 'API Routes' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'You cannot edit this deployment set' })).toBeNull();
  });

  it('opens the new route form for an editor', async () => {
    renderManaged('/sets/payments/routes/new', apiFor('editor'));
    expect(await screen.findByRole('heading', { name: 'New route' })).toBeInTheDocument();
  });
});
```

(The new-route heading text is `strings.routes.createTitle` = "New route"; if the editor page renders the title in a different element, adjust the query to what `RouteEditorPage.test.tsx` uses.)

Create `apps/web-console/src/managed/DraftBar.test.tsx`:

```tsx
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { DraftProvider } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { LocalSyncProvider } from '../local/LocalSync';
import { fakeApi } from '../test/fakeApi';
import { DraftBar } from './DraftBar';

const mount = () => {
  const api = fakeApi();
  render(
    <DraftProvider initialConfig={loadExampleConfig()}>
      <LocalSyncProvider api={api} initialVersion={1}>
        <DraftBar />
      </LocalSyncProvider>
    </DraftProvider>,
  );
  return api;
};

describe('DraftBar', () => {
  it('shows the three states in plain words, as two status regions and a group', () => {
    mount();
    expect(screen.getByRole('group', { name: 'Draft checks' })).toBeInTheDocument();
    expect(screen.getByText('No structural issues')).toBeInTheDocument();
    expect(screen.getByText('Not run for this version')).toBeInTheDocument();
    expect(screen.getByText('Saved')).toBeInTheDocument();
  });

  it('validates on request and shows the result for the saved version', async () => {
    const api = mount();
    await act(async () => void (await userEvent.click(screen.getByRole('button', { name: 'Validate' }))));
    expect(api.validate).toHaveBeenCalledTimes(1);
    expect(await screen.findByText('No errors')).toBeInTheDocument();
  });
});
```

Create `apps/web-console/src/pages/managed/SetOverviewPage.draft.test.tsx`:

```tsx
import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { draftRead, fakeManagedApi, revision, setSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const example = loadExampleConfig();
const base = {
  getDraft: async () => draftRead({ document: example }),
  getRevision: async (_s: string, g: number) => ({ ...revision(g), document: example }),
};

describe('the set overview and the draft', () => {
  it('shows an editor the counts of the draft', async () => {
    renderManaged('/sets/payments/', fakeManagedApi(base, 'editor'));
    const card = await screen.findByRole('region', { name: 'Draft' });
    expect(card).toHaveTextContent(`${example.spec.routes.length} routes`);
  });

  it('shows a viewer the counts of the current revision and says so', async () => {
    renderManaged('/sets/payments/', fakeManagedApi(base, 'viewer'));
    const card = await screen.findByRole('region', { name: 'Current revision' });
    expect(card).toHaveTextContent('Generation 5');
    expect(card).toHaveTextContent(`${example.spec.routes.length} routes`);
  });

  it('says nothing is published for a viewer of a new set', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({ ...base, getSet: async () => setSummary({ generation: 0 }), listSets: async () => ({ items: [setSummary({ generation: 0 })] }) }, 'viewer'));
    expect(await screen.findByText('Nothing is published yet, so there is no configuration to count.')).toBeInTheDocument();
  });
});
```

Create `apps/web-console/src/pages/traffic/TrafficMapPage.managed.test.tsx`:

```tsx
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { DraftProvider } from '../../draft/DraftProvider';
import { loadExampleConfig } from '../../draft/example';
import TrafficMapPage from './TrafficMapPage';

describe('TrafficMapPage in the managed console', () => {
  it('names where the map comes from and says what is not measured, instead of the local console wording', () => {
    render(
      <DraftProvider initialConfig={loadExampleConfig()}>
        <TrafficMapPage fromLabel="From the current revision" notice="The managed console draws the configuration only. Live traffic is not shown." />
      </DraftProvider>,
    );
    expect(screen.getByText('From the current revision')).toBeInTheDocument();
    expect(screen.getByText('The managed console draws the configuration only. Live traffic is not shown.')).toBeInTheDocument();
    expect(screen.queryByText(/V7 \+ U3/)).toBeNull();
    expect(screen.queryByText('From the draft')).toBeNull();
  });
});
```

Replace the first two tests of `apps/web-console/src/managed/managedNav.test.tsx` (the `describe('setNavigation'` block's first two `it`s) with:

```tsx
  it('disables the editor families for a viewer with the role reason and enables them for an editor', () => {
    for (const path of ['/routes', '/upstreams', '/policies', '/reverse-proxy/entrypoints']) {
      expect(flat('viewer').find((i) => i.path === path)?.disabled).toBe('Requires editor role. Your role on this set: viewer.');
      expect(flat('editor').find((i) => i.path === path)?.disabled).toBeUndefined();
      expect(flat('admin').find((i) => i.path === path)?.disabled).toBeUndefined();
    }
    expect(editReason(null)).toBe('Requires editor role. Your role on this set: none.');
    expect(editReason('viewer')).toBe('Requires editor role. Your role on this set: viewer.');
    expect(editReason('editor')).toBeNull();
  });

  it('enables the traffic map for every role and keeps the rest', () => {
    for (const role of ['viewer', 'editor', 'publisher', 'admin'] as const) {
      expect(flat(role).find((i) => i.path === '/traffic')?.disabled).toBeUndefined();
    }
    const items = flat('admin');
    for (const path of ['/', '/configuration', '/activity', '/gateways/api-gateway', '/gateways/event-gateway', '/gateways/ai-gateway', '/gateways/networks']) {
      expect(items.find((i) => i.path === path)?.disabled).toBeUndefined();
    }
  });
```

Replace the test `names the reason when a publisher cannot publish from the console yet` in `apps/web-console/src/managed/ManagedRoot.safety.test.tsx` with:

```tsx
  it('lets a publisher open the review from the header, and keeps the reason for the roles below', async () => {
    const { router, user } = renderManaged('/sets/payments/', fakeManagedApi({}, 'publisher'));
    const publish = await screen.findByRole('button', { name: 'Publish' });
    expect(publish).not.toHaveAttribute('aria-disabled');
    await user.click(publish);
    // The router's location has the basename (`/sets/payments`) taken off.
    expect(router.state.location.pathname).toBe('/configuration/review');
  });
```

- [ ] **Step 3: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/ManagedDraftBoundary.test.tsx src/managed/EditorGate.test.tsx src/managed/DraftBar.test.tsx src/managed/managedNav.test.tsx src/pages/managed/SetOverviewPage.draft.test.tsx src/pages/traffic/TrafficMapPage.managed.test.tsx 2>&1 | tail -15`
Expected: the new modules do not exist; the nav test fails on the old "not yet" texts.

- [ ] **Step 4: The copy**

In `managedPublish.ts` add these groups to `publishStrings` (after `held`):

```ts
  loading: { draft: 'Loading the draft…' },
  empty: {
    title: 'This deployment set has no draft yet',
    shapeTitle: 'The saved draft cannot be opened',
    body: 'Choose where the draft starts. It is saved to the control plane as soon as you make the first change, and you can edit it from there.',
    shapeBody: 'The control plane holds a draft that is not shaped like a gateway configuration, so the editors cannot open it. You can replace it with a configuration that is.',
    fromExample: 'Start from the example configuration',
    fromRevision: (generation: number) => `Start from the current revision (generation ${generation})`,
    replaceTitle: 'Replace the saved draft?',
    replaceBody: 'The saved draft is replaced when the first autosave runs. The old one is not kept.',
    replace: 'Replace the draft',
    cancel: 'Keep it for now',
  },
  gate: {
    title: 'You cannot edit this deployment set',
    back: 'Back to the overview',
  },
  overview: {
    draftTitle: 'Draft',
    revisionTitle: 'Current revision',
    generation: (generation: number) => `Generation ${generation}`,
    counts: (listeners: number, routes: number, upstreams: number, policies: number, plugins: number) =>
      `${listeners} ${listeners === 1 ? 'listener' : 'listeners'}, ${routes} ${routes === 1 ? 'route' : 'routes'}, ${upstreams} ${upstreams === 1 ? 'upstream' : 'upstreams'}, ${policies} ${policies === 1 ? 'policy' : 'policies'}, ${plugins} ${plugins === 1 ? 'plugin' : 'plugins'}`,
    nothing: 'Nothing is published yet, so there is no configuration to count.',
    unreadable: 'The configuration is not shaped like a gateway configuration, so it cannot be counted.',
  },
  traffic: {
    fromRevision: 'From the current revision',
    notice: 'The managed console draws the configuration only. Live traffic is not shown.',
    nothing: 'Nothing is published yet, so there is no traffic map to draw.',
  },
```

In `managed.ts`, in `nav`, delete `editNotYet` and `trafficNotYet`.

- [ ] **Step 5: Small changes to existing code**

1. `shell/DraftStatus.tsx`: create it with the code moved out of `Header.tsx` (cut `saveTone`, `SaveState` and `ValidationState` from `Header.tsx` and paste here, adding `export`):

```tsx
import { CircleCheck, TriangleAlert } from 'lucide-react';
import { strings } from '../i18n/strings';
import type { LocalSync, SaveStatus } from '../local/LocalSync';
import { Badge, type BadgeTone } from '../ui/Badge';
import styles from './Header.module.css';

const saveTone: Record<SaveStatus, BadgeTone> = {
  saved: 'success',
  pending: 'neutral',
  saving: 'neutral',
  error: 'danger',
  conflict: 'danger',
};

export function SaveState({ local }: { local: LocalSync }) {
  return (
    <div className={styles.status} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.statusLabel}>{strings.sync.statusLabel}:</span>{' '}
      <Badge tone={saveTone[local.saveStatus]}>{strings.sync[local.saveStatus]}</Badge>
    </div>
  );
}

export function ValidationState({ local }: { local: LocalSync }) {
  const { validation, validationIsCurrent } = local;
  let badge = <Badge tone="neutral">{strings.validation.notRun}</Badge>;
  if (validation.state === 'running') badge = <Badge tone="neutral">{strings.validation.running}</Badge>;
  if (validation.state === 'failed') badge = <Badge tone="danger">{strings.validation.failed(validation.message)}</Badge>;
  if (validation.state === 'done' && validationIsCurrent) {
    const count = validation.result.errors.length;
    badge = validation.result.valid ? (
      <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
        {strings.validation.ok}
      </Badge>
    ) : (
      <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
        {strings.validation.errors(count)}
      </Badge>
    );
  }
  return (
    <div className={styles.status} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.statusLabel}>{strings.validation.label}:</span> {badge}
    </div>
  );
}
```

In `Header.tsx` add `import { SaveState, ValidationState } from './DraftStatus';`, delete the three moved declarations, and change the `LocalSync` import to `import { useLocalSync } from '../local/LocalSync';` (the `LocalSync` and `SaveStatus` types are no longer used there). `CircleCheck` and `TriangleAlert` stay imported: the schema check badge still uses them.

2. `TrafficMapPage.tsx`: change the signature to
`export default function TrafficMapPage({ feed: given, fromLabel, notice }: { feed?: TrafficFeed; fromLabel?: string; notice?: string })`,
the badge to `<Badge tone="neutral">{fromLabel ?? t.fromDraft}</Badge>` and `<p>{t.liveNotice}</p>` to `<p>{notice ?? t.liveNotice}</p>`.

3. `managedNav.ts`: replace `editReason` and `adaptItem`:

```ts
/** Why an editor entry is disabled: only the role can be the reason now. Null: the role may edit. */
export function editReason(role: ManagedRole | null): string | null {
  return canAtLeast(role, 'editor') ? null : n.editNeedsEditor(role ?? 'none');
}
```

```ts
function adaptItem(item: NavItem, role: ManagedRole | null): NavItem {
  if (EDITOR_PATHS.has(item.path)) {
    const reason = editReason(role);
    return reason === null ? item : { ...item, disabled: reason };
  }
  // Settings has a real page in managed mode ("My access"), so it is no longer planned.
  if (item.path === '/settings') return { label: item.label, path: item.path, icon: item.icon };
  return item;
}
```

4. `Managed.module.css`: nothing more (Task 8 added `.actions`).

- [ ] **Step 6: The boundary and its parts**

Create `apps/web-console/src/managed/DraftSource.tsx`:

```tsx
import { createContext, useContext } from 'react';

/** Where the pages inside a set get their configuration: the draft (editors), the current revision (viewers), or nothing. */
export type DraftSource = { kind: 'draft' } | { kind: 'revision'; generation: number } | { kind: 'none' };

const NONE: DraftSource = { kind: 'none' };
const SourceContext = createContext<DraftSource>(NONE);

export const DraftSourceProvider = SourceContext.Provider;

export function useDraftSource(): DraftSource {
  return useContext(SourceContext);
}
```

Create `apps/web-console/src/managed/useBoundaryData.ts`:

```ts
import type { ManagedApi } from './ManagedApi';
import type { DraftRead, Revision, SetSummary } from './types';
import { usePolled, type Polled } from './usePolled';

export interface BoundaryData {
  /** Null for a viewer: the draft is an editor's. */
  draft: DraftRead | null;
  /** The set as the control plane reports it now (the generation the base revision is read at). */
  set: SetSummary;
  /** The current revision; null for a set that was never published. */
  revision: Revision | null;
}

const ONCE = 60 * 60_000;

/**
 * Everything the boundary needs, read together and once. Polling is off after the first answer (`done`): the editors own
 * the draft from then on, and a second read would only compete with them. A failure is retried with the usual backoff.
 */
export function useBoundaryData(api: ManagedApi, setId: string, wantDraft: boolean): Polled<BoundaryData> {
  return usePolled(
    async (read) => {
      const [draft, set] = await Promise.all([wantDraft ? api.getDraft(setId, read) : Promise.resolve(null), api.getSet(setId, read)]);
      const revision = set.generation > 0 ? await api.getRevision(setId, set.generation, read) : null;
      return { draft, set, revision };
    },
    `boundary:${setId}:${wantDraft ? 'draft' : 'revision'}`,
    { intervalMs: ONCE, done: () => true },
  );
}
```

Create `apps/web-console/src/managed/EmptyDraftPage.tsx`:

```tsx
import { useEffect, useRef, useState } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { publishStrings } from '../i18n/managedPublish';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import styles from './Managed.module.css';

const t = publishStrings.empty;

/**
 * A set with no draft, or with one the editors cannot open: the user chooses where the draft starts. Choosing does not
 * write anything by itself; the first autosave does, with the draft version the page read.
 */
export function EmptyDraftPage({
  reason,
  example,
  revision,
  generation,
  onStart,
}: {
  reason: 'empty' | 'shape';
  example: GatewayConfig;
  /** The current revision as a configuration the editors can open; null when there is none. */
  revision: GatewayConfig | null;
  generation: number;
  onStart: (config: GatewayConfig) => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [pending, setPending] = useState<GatewayConfig | null>(null);
  useEffect(() => heading.current?.focus(), []);
  const choose = (config: GatewayConfig) => (reason === 'shape' ? setPending(config) : onStart(config));
  return (
    <AuthLayout note="">
      <div className={authStyles.card} role="region" aria-labelledby="empty-draft-title">
        <h1 id="empty-draft-title" ref={heading} tabIndex={-1} className={authStyles.title}>
          {reason === 'empty' ? t.title : t.shapeTitle}
        </h1>
        <p className={authStyles.intro}>{publishStrings.draft.notEditable(reason)}</p>
        <p className={styles.muted}>{reason === 'empty' ? t.body : t.shapeBody}</p>
        <div className={styles.actions}>
          <Button variant="primary" onPress={() => choose(structuredClone(example))}>
            {t.fromExample}
          </Button>
          {revision && (
            <Button variant="secondary" onPress={() => choose(structuredClone(revision))}>
              {t.fromRevision(generation)}
            </Button>
          )}
        </div>
      </div>
      <ConfirmDialog
        isOpen={pending !== null}
        title={t.replaceTitle}
        body={t.replaceBody}
        confirmLabel={t.replace}
        cancelLabel={t.cancel}
        tone="danger"
        onConfirm={() => {
          if (pending) onStart(pending);
          setPending(null);
        }}
        onCancel={() => setPending(null)}
      />
    </AuthLayout>
  );
}
```

Create `apps/web-console/src/managed/ManagedDraftBoundary.tsx`:

```tsx
import { useEffect, useMemo, useRef, useState, type MutableRefObject, type ReactNode } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { DraftProvider, useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { publishStrings } from '../i18n/managedPublish';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { LocalSyncProvider, useLocalSync } from '../local/LocalSync';
import { DraftSourceProvider } from './DraftSource';
import { EmptyDraftPage } from './EmptyDraftPage';
import { clearHeldDraft, holdDraft, readHeldDraft, type HoldResult } from './heldDraft';
import { HeldDraftPrompt } from './HeldDraftPrompt';
import type { ManagedSessionValue } from './ManagedContext';
import { editableConfig, managedDraftApi } from './managedDraftApi';
import { useBoundaryData } from './useBoundaryData';
import { ProblemCard, Skeleton } from './ui';

type Holder = MutableRefObject<(() => HoldResult) | null>;

function Waiting({ children }: { children: ReactNode }) {
  return (
    <AuthLayout note="">
      <div className={authStyles.card} aria-busy="true">
        {children}
      </div>
    </AuthLayout>
  );
}

/** Keeps edits the control plane does not have for the sign-in redirect: `ManagedRoot` calls this when the session ends. */
function HolderRegistrar({ holder, subject, setId }: { holder: Holder; subject: string; setId: string }) {
  const { draft } = useDraft();
  const sync = useLocalSync();
  const latest = useRef({ draft, version: 0, unsaved: false });
  useEffect(() => {
    latest.current = { draft, version: sync?.serverVersion ?? 0, unsaved: sync !== null && sync.saveStatus !== 'saved' };
  });
  useEffect(() => {
    holder.current = () => {
      const { draft: held, version, unsaved } = latest.current;
      return unsaved ? holdDraft({ setId, subject, baseVersion: version, savedAt: Date.now(), draft: held }) : 'none';
    };
    return () => {
      holder.current = null;
    };
  }, [holder, subject, setId]);
  return null;
}

const sameJson = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

function EditorBoundary({ session, holder, children }: { session: ManagedSessionValue; holder: Holder; children: ReactNode }) {
  const set = session.set!;
  const load = useBoundaryData(session.api, set.id, true);
  // Read once, here: reading removes an entry that is stale or someone else's.
  const [held] = useState(() => readHeldDraft({ subject: session.subject, setId: set.id }));
  const [heldAnswer, setHeldAnswer] = useState<'restore' | 'discard' | null>(null);
  const [chosen, setChosen] = useState<GatewayConfig | null>(null);
  const heldConfig = held ? editableConfig(held.draft) : null;
  // Offered only when it differs from what the control plane holds now; an identical or unusable entry is simply dropped.
  const prompting = held !== null && heldConfig !== null && load.data !== null && !sameJson(held.draft, load.data.draft?.document);
  useEffect(() => {
    if (load.data && held && !prompting && heldAnswer === null) clearHeldDraft();
  }, [load.data, held, prompting, heldAnswer]);
  const baseConfig = editableConfig(load.data?.revision?.document) ?? null;
  const base = useMemo(() => baseConfig ?? loadExampleConfig(), [baseConfig]);
  const adapter = useMemo(() => managedDraftApi({ api: session.api, csrfToken: session.csrfToken, setId: set.id, base }), [session.api, session.csrfToken, set.id, base]);

  if (!load.data) {
    if (load.error !== null) {
      return (
        <Waiting>
          <ProblemCard error={load.error} onRetry={() => void load.refresh()} />
        </Waiting>
      );
    }
    return (
      <Waiting>
        <Skeleton label={publishStrings.loading.draft} />
      </Waiting>
    );
  }
  const { draft, set: fresh } = load.data;
  const server = draft!;
  if (prompting && heldAnswer === null && held) {
    return (
      <HeldDraftPrompt
        held={held}
        serverDocument={server.document}
        onRestore={() => {
          clearHeldDraft();
          setHeldAnswer('restore');
        }}
        onDiscard={() => {
          clearHeldDraft();
          setHeldAnswer('discard');
        }}
      />
    );
  }

  let start: { config: GatewayConfig; version: number; serverJson: string | null | undefined } | null = null;
  if (heldAnswer === 'restore' && heldConfig && held) start = { config: heldConfig, version: held.baseVersion, serverJson: null };
  else if (chosen) start = { config: chosen, version: server.version, serverJson: null };
  else {
    const document = editableConfig(server.document);
    if (document) start = { config: document, version: server.version, serverJson: undefined };
  }
  if (!start) {
    return <EmptyDraftPage reason={server.document === null ? 'empty' : 'shape'} example={loadExampleConfig()} revision={baseConfig} generation={fresh.generation} onStart={setChosen} />;
  }
  return (
    <DraftSourceProvider value={{ kind: 'draft' }}>
      <DraftProvider initialConfig={start.config} base={base}>
        <LocalSyncProvider api={adapter} initialVersion={start.version} initialServerJson={start.serverJson}>
          <HolderRegistrar holder={holder} subject={session.subject} setId={set.id} />
          {children}
        </LocalSyncProvider>
      </DraftProvider>
    </DraftSourceProvider>
  );
}

function ViewerBoundary({ session, children }: { session: ManagedSessionValue; children: ReactNode }) {
  const set = session.set!;
  const load = useBoundaryData(session.api, set.id, false);
  if (!load.data) {
    return load.error !== null ? (
      <Waiting>
        <ProblemCard error={load.error} onRetry={() => void load.refresh()} />
      </Waiting>
    ) : (
      <Waiting>
        <Skeleton label={publishStrings.loading.draft} />
      </Waiting>
    );
  }
  const config = editableConfig(load.data.revision?.document);
  if (!config) return <DraftSourceProvider value={{ kind: 'none' }}>{children}</DraftSourceProvider>;
  return (
    <DraftSourceProvider value={{ kind: 'revision', generation: load.data.set.generation }}>
      <DraftProvider initialConfig={config}>{children}</DraftProvider>
    </DraftSourceProvider>
  );
}

/**
 * Inside a set, the shell and its pages sit under the draft (editors) or the current revision (viewers), so the
 * editors, the header badges, Overview and the traffic map read one document. Outside a set it renders what it is given.
 * `holder` is filled while an editor's draft is mounted, for the sign-in redirect (Task 8).
 */
export function ManagedDraftBoundary({ session, holder, children }: { session: ManagedSessionValue; holder: Holder; children: ReactNode }) {
  if (!session.set) return <>{children}</>;
  return session.canAtLeast('editor') ? (
    <EditorBoundary session={session} holder={holder} key={session.set.id}>
      {children}
    </EditorBoundary>
  ) : (
    <ViewerBoundary session={session} key={session.set.id}>
      {children}
    </ViewerBoundary>
  );
}
```

Create `apps/web-console/src/managed/EditorGate.tsx`:

```tsx
import type { ReactNode } from 'react';
import { Link } from 'react-router';
import { managedStrings } from '../i18n/managed';
import { publishStrings } from '../i18n/managedPublish';
import card from '../ui/Card.module.css';
import { PageHeader } from '../ui/PageHeader';
import { useManagedSet } from './ManagedContext';
import { allowed } from './roles';

/**
 * The route, upstream, policy and listener pages are an editor's. A viewer who follows a direct link reads why the page
 * is not for them (D8), not "Page not found", and the server stays the authority either way.
 */
export function EditorGate({ children }: { children: ReactNode }) {
  const { session } = useManagedSet();
  if (allowed(session.role, 'editDraft')) return <>{children}</>;
  return (
    <>
      <PageHeader title={publishStrings.gate.title} />
      <section className={card.card}>
        <p>{managedStrings.roles.requires('editor', session.role ?? 'none')}</p>
        <Link to="/">{publishStrings.gate.back}</Link>
      </section>
    </>
  );
}
```

Create `apps/web-console/src/managed/DraftBar.tsx`:

```tsx
import { CircleCheck, TriangleAlert } from 'lucide-react';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { useLocalSync } from '../local/LocalSync';
import { SaveState, ValidationState } from '../shell/DraftStatus';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import headerStyles from '../shell/Header.module.css';

/** The three states of the draft and the Validate button, in the managed header (editors only). */
export function DraftBar() {
  const { issues } = useDraft();
  const local = useLocalSync();
  if (!local) return null;
  return (
    <>
      <div className={headerStyles.statusGroup} role="group" aria-label={strings.shell.draftChecks}>
        <div className={headerStyles.status} role="status" aria-live="polite" aria-atomic="true">
          <span className={headerStyles.statusLabel}>{strings.schemaCheck.label}:</span>{' '}
          {issues.length === 0 ? (
            <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
              {strings.schemaCheck.ok}
            </Badge>
          ) : (
            <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
              {strings.schemaCheck.issues(issues.length)}
            </Badge>
          )}
        </div>
        <ValidationState local={local} />
        <SaveState local={local} />
      </div>
      <div className={headerStyles.buttons}>
        <Button variant="secondary" isDisabled={local.validation.state === 'running'} onPress={() => void local.validate()}>
          {strings.actions.validate}
        </Button>
      </div>
    </>
  );
}
```

Create `apps/web-console/src/managed/ManagedTrafficMap.tsx`:

```tsx
import { lazy, Suspense } from 'react';
import { publishStrings } from '../i18n/managedPublish';
import { strings } from '../i18n/strings';
import { PageHeader } from '../ui/PageHeader';
import { useDraftSource } from './DraftSource';

const TrafficMapPage = lazy(() => import('../pages/traffic/TrafficMapPage'));

/** The traffic map from the draft (editors) or the current revision (viewers); there is no measured traffic in managed mode. */
export function ManagedTrafficMap() {
  const source = useDraftSource();
  if (source.kind === 'none') {
    return (
      <>
        <PageHeader title={strings.traffic.title} />
        <p>{publishStrings.traffic.nothing}</p>
      </>
    );
  }
  return (
    <Suspense fallback={<p>{strings.traffic.loading}</p>}>
      <TrafficMapPage fromLabel={source.kind === 'revision' ? publishStrings.traffic.fromRevision : undefined} notice={publishStrings.traffic.notice} />
    </Suspense>
  );
}
```

- [ ] **Step 7: Overview, routes, header and root**

Create `apps/web-console/src/pages/managed/DraftCounts.tsx`:

```tsx
import { useDraft } from '../../draft/DraftProvider';
import { publishStrings } from '../../i18n/managedPublish';
import { useDraftSource } from '../../managed/DraftSource';
import card from '../../ui/Card.module.css';

const t = publishStrings.overview;

/** The counts of what the editors (draft) or the viewer (current revision) work with. Inside a `DraftProvider` only. */
function Counts({ revision }: { revision: number | null }) {
  const { draft } = useDraft();
  const s = draft.spec;
  return (
    <section className={card.card} aria-label={revision === null ? t.draftTitle : t.revisionTitle}>
      <h2 className={card.cardTitle}>{revision === null ? t.draftTitle : t.revisionTitle}</h2>
      {revision !== null && <p>{t.generation(revision)}</p>}
      <p>{t.counts(s.listeners.length, s.routes.length, s.backends.length, s.policies.length, s.plugins.length)}</p>
    </section>
  );
}

export function DraftCounts() {
  const source = useDraftSource();
  if (source.kind === 'none') {
    return (
      <section className={card.card}>
        <p>{t.nothing}</p>
      </section>
    );
  }
  return <Counts revision={source.kind === 'revision' ? source.generation : null} />;
}
```

In `SetOverviewPage.tsx` add `import { DraftCounts } from './DraftCounts';` and render `<DraftCounts />` between the fleet `</section>` and the facts `<section className={card.card} aria-label={t.facts}>`.

In `managedRoutes.tsx` add the imports and routes:

```tsx
import { lazy, Suspense, type ReactNode } from 'react';
import { PoliciesPage } from '../pages/policies/PoliciesPage';
import { RoutesPage } from '../pages/routes/RoutesPage';
import { UpstreamsPage } from '../pages/upstreams/UpstreamsPage';
import { strings } from '../i18n/strings';
import { EditorGate } from './EditorGate';
import { ManagedTrafficMap } from './ManagedTrafficMap';

// The same editors as the local console, loaded the same way: each is its own chunk, so the main chunk does not grow.
const ListenersPage = lazy(() => import('../pages/listeners/ListenersPage').then((m) => ({ default: m.ListenersPage })));
const ListenerEditorPage = lazy(() => import('../pages/listeners/ListenerEditorPage').then((m) => ({ default: m.ListenerEditorPage })));
const PolicyEditorPage = lazy(() => import('../pages/policies/PolicyEditorPage').then((m) => ({ default: m.PolicyEditorPage })));
const RouteEditorPage = lazy(() => import('../pages/routes/RouteEditorPage').then((m) => ({ default: m.RouteEditorPage })));
const UpstreamEditorPage = lazy(() => import('../pages/upstreams/UpstreamEditorPage').then((m) => ({ default: m.UpstreamEditorPage })));

/** An editor's page: the permission notice for anyone below editor, the page (loaded on demand) for the rest. */
function editor(element: ReactNode) {
  return (
    <EditorGate>
      <Suspense fallback={<p>{strings.shell.loadingPage}</p>}>{element}</Suspense>
    </EditorGate>
  );
}
```

and, in `setRoutes`, after the `{ index: true, element: <SetOverviewPage /> },` line:

```tsx
        { path: 'traffic', element: <ManagedTrafficMap /> },
        { path: 'routes', element: <EditorGate><RoutesPage /></EditorGate> },
        { path: 'routes/new', element: editor(<RouteEditorPage />) },
        { path: 'routes/:routeId', element: <EditorGate><RoutesPage /></EditorGate> },
        { path: 'routes/:routeId/edit', element: editor(<RouteEditorPage />) },
        { path: 'upstreams', element: <EditorGate><UpstreamsPage /></EditorGate> },
        { path: 'upstreams/new', element: editor(<UpstreamEditorPage />) },
        { path: 'upstreams/:upstreamId/edit', element: editor(<UpstreamEditorPage />) },
        { path: 'policies', element: <EditorGate><PoliciesPage /></EditorGate> },
        { path: 'policies/new/:kind', element: editor(<PolicyEditorPage />) },
        { path: 'policies/:policyId/edit', element: editor(<PolicyEditorPage />) },
        { path: 'reverse-proxy/entrypoints', element: editor(<ListenersPage />) },
        { path: 'reverse-proxy/entrypoints/:listenerId/edit', element: editor(<ListenerEditorPage />) },
```

In `ManagedHeader.tsx` replace the `{value.set && (<div className={headerStyles.draftBar}>…</div>)}` block with:

```tsx
      {value.set && (
        <div className={headerStyles.draftBar}>
          {value.canAtLeast('editor') && <DraftBar />}
          <div className={headerStyles.actions}>
            {allowed(value.role, 'publish') ? (
              <Button variant="primary" onPress={() => navigate(reviewTabPath)}>
                {t.shell.publish}
              </Button>
            ) : (
              <DisabledWithReason variant="primary" reason={t.roles.requires('publisher', value.role ?? 'none')}>
                {t.shell.publish}
              </DisabledWithReason>
            )}
          </div>
        </div>
      )}
```

with the imports `import { DraftBar } from './DraftBar';`, `import { reviewTabPath } from './managedPaths';`, `import { allowed } from './roles';`. `ManagedHeader` already calls `useNavigate()` and imports `Button`, `DisabledWithReason` and `t`. The button keeps its label, Publish: like Apply in the local console it opens the page where the changes are reviewed before anything is sent. `t.shell.publishUnavailable` is no longer used by the header (the Review tab drops it in Task 13).

In `ManagedRoot.tsx`: add `import { LocalBanners } from '../local/LocalBanners';` and `import { ManagedDraftBoundary } from './ManagedDraftBoundary';`; wrap the `AppShell` element:

```tsx
        <ManagedSessionContext.Provider value={value}>
          <ManagedDraftBoundary session={value} holder={holder}>
            <AppShell … />
          </ManagedDraftBoundary>
        </ManagedSessionContext.Provider>
```

and add `<LocalBanners />` as the first child of the `banners` fragment.

Add `.statusGroup`/`.buttons` are existing classes of `Header.module.css`; the managed header uses `headerStyles` already.

- [ ] **Step 8: Run the tests, type check, lint, whole managed folder**

Run: `cd apps/web-console && pnpm exec vitest run src/managed src/pages/managed src/pages/traffic src/shell src/local 2>&1 | tail -10 && pnpm typecheck && pnpm exec eslint src`
Expected: all pass. The U3m-a tests that asserted the disabled editor entries and the disabled Publish button are the ones that changed (`managedNav.test.tsx` above); if another U3m-a test asserts "Editing in the console is not available" or the old Publish reason, replace the expected text with the new one in the same commit and say so in the commit message. `pnpm exec vitest run src/managed/fileSize.test.ts` still passes: `ManagedRoot.tsx` grew by about ten lines from about 270.

- [ ] **Step 9: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): open the editors in the managed console behind a draft boundary and a permission notice"
```

---

### Task 10: The publish gate and the review burst

Spec §9 ("Review & publish tab", "Publish is disabled, with the reason, when"), plan decisions 3 and 9; the carry-over "a frozen read must not become a stale confident answer once publish exists". Two modules and no screen: one decides, in a fixed order, whether Publish is allowed and why not; the other reads everything the review needs in one burst. The page that uses them is Task 13.

**Files:**
- Create: `apps/web-console/src/managed/publishGate.ts`, `apps/web-console/src/managed/publishGate.test.ts`, `apps/web-console/src/managed/useReviewData.ts`, `apps/web-console/src/managed/useReviewData.test.tsx`
- Modify: `apps/web-console/src/managed/useSetFleet.ts` (export `loadAllNodes`), `apps/web-console/src/i18n/managedPublish.ts`

**Interfaces:**
- Consumes: `allowed` (`roles.ts`), `usePolled`, `loadAllNodes`, `FLEET_NODES_PAGE`, Task 5 `getDraft`.
- Produces:
  - `useReviewData.ts`: `type CanaryCount = { kind: 'known'; count: number } | { kind: 'unknown' }`; `interface ReviewSnapshot { draft: DraftRead; set: SetSummary; revision: Revision | null; policy: RolloutPolicy; canary: CanaryCount; readAt: number }`; `readReview(api, setId, read): Promise<ReviewSnapshot>`; `useReviewData(api, setId): Polled<ReviewSnapshot>` (reads once; `refresh()` reads again).
  - `publishGate.ts`: `type GateReason = 'role' | 'loading' | 'stale' | 'moved' | 'draft_empty' | 'conflict' | 'save_failed' | 'unsaved' | 'no_changes' | 'not_validated' | 'invalid' | 'publishing'`; `interface GateInput { role; review: ReviewSnapshot | null; saveStatus: SaveStatus; stale: boolean; liveGeneration: number | null; publishing: boolean }`; `publishGate(input): { canPublish: boolean; reason: GateReason | null; text: string | null }`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/publishGate.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { draftRead, policy, revision, SHA, setSummary } from '../test/fakeManagedApi';
import { publishGate, type GateInput } from './publishGate';
import type { ReviewSnapshot } from './useReviewData';

const snapshot = (over: Partial<ReviewSnapshot> = {}): ReviewSnapshot => ({
  draft: draftRead({ content_sha256: SHA }),
  set: setSummary({ generation: 5 }),
  revision: { ...revision(5, { content_sha256: 'cd'.repeat(32) }), document: {} },
  policy: policy({ max_stale_seconds: null }),
  canary: { kind: 'known', count: 2 },
  readAt: 0,
  ...over,
});

const input = (over: Partial<GateInput> = {}): GateInput => ({
  role: 'publisher',
  review: snapshot(),
  saveStatus: 'saved',
  stale: false,
  liveGeneration: 5,
  publishing: false,
  ...over,
});

describe('publishGate', () => {
  it('allows a publisher with a saved, validated draft that differs from the current revision', () => {
    expect(publishGate(input())).toEqual({ canPublish: true, reason: null, text: null });
  });

  it.each([
    ['role', input({ role: 'editor' }), /Requires publisher role. Your role on this set: editor/],
    ['loading', input({ review: null }), /Reading the draft/],
    ['stale', input({ stale: true }), /could not refresh/],
    ['moved', input({ liveGeneration: 6 }), /newer revision \(generation 6\)/],
    ['draft_empty', input({ review: snapshot({ draft: draftRead({ version: 0, document: null, content_sha256: null, validation: null }) }) }), /draft is empty/],
    ['conflict', input({ saveStatus: 'conflict' }), /changed elsewhere/],
    ['save_failed', input({ saveStatus: 'error' }), /last save failed/],
    ['unsaved', input({ saveStatus: 'pending' }), /not saved yet/],
    ['unsaved', input({ saveStatus: 'saving' }), /not saved yet/],
    ['no_changes', input({ review: snapshot({ revision: { ...revision(5, { content_sha256: SHA }), document: {} } }) }), /equals generation 5/],
    ['not_validated', input({ review: snapshot({ draft: draftRead({ content_sha256: SHA, validation: null }) }) }), /not been validated/],
    ['invalid', input({ review: snapshot({ draft: draftRead({ validation: { valid: false, validation_scope: 'static', errors: [{ code: 'x', pointer: '', message: 'm' }], checked_at: 't' } }) }) }), /found 1 error/],
    ['publishing', input({ publishing: true }), /in progress/],
  ] as const)('refuses for %s, with a sentence', (reason, given, text) => {
    const gate = publishGate(given);
    expect(gate.canPublish).toBe(false);
    expect(gate.reason).toBe(reason);
    expect(gate.text).toMatch(text);
  });

  it('names the first reason only, in the order of the spec: the role before the data, the data before the save', () => {
    expect(publishGate(input({ role: 'viewer', review: null, saveStatus: 'pending' })).reason).toBe('role');
    expect(publishGate(input({ review: null, saveStatus: 'pending' })).reason).toBe('loading');
    expect(publishGate(input({ saveStatus: 'pending', stale: true })).reason).toBe('stale');
    expect(publishGate(input({ saveStatus: 'conflict', liveGeneration: 9 })).reason).toBe('moved');
  });

  it('lets a policy-only change through: the same content with another staleness limit is not "no changes"', () => {
    const review = snapshot({
      revision: { ...revision(5, { content_sha256: SHA, max_stale_seconds: 3600 }), document: {} },
      policy: policy({ max_stale_seconds: null }),
    });
    expect(publishGate(input({ review })).canPublish).toBe(true);
  });

  it('is not fooled by a live generation that is older or unknown', () => {
    expect(publishGate(input({ liveGeneration: 4 })).canPublish).toBe(true);
    expect(publishGate(input({ liveGeneration: null })).canPublish).toBe(true);
  });

  it('treats a set that was never published as having something to publish', () => {
    const review = snapshot({ set: setSummary({ generation: 0 }), revision: null });
    expect(publishGate(input({ review, liveGeneration: 0 })).canPublish).toBe(true);
  });
});
```

Create `apps/web-console/src/managed/useReviewData.test.tsx`:

```tsx
import { renderHook, waitFor } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { fakeManagedApi, node, nodesResponse, SET_ID } from '../test/fakeManagedApi';
import { readReview, useReviewData } from './useReviewData';

describe('readReview', () => {
  it('reads the draft, the set, the policy, the current revision and the nodes in one burst', async () => {
    const api = fakeManagedApi({ listNodes: async () => nodesResponse([node('a', { canary: true }), node('b'), node('c', { canary: true })]) });
    const snapshot = await readReview(api, SET_ID, {});
    expect(snapshot.draft.version).toBe(3);
    expect(snapshot.set.generation).toBe(5);
    expect(snapshot.revision?.generation).toBe(5);
    expect(snapshot.policy.canary_soak_seconds).toBe(600);
    expect(snapshot.canary).toEqual({ kind: 'known', count: 2 });
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 5, {});
  });

  it('reads no revision for a set that was never published', async () => {
    const api = fakeManagedApi({ getSet: async () => ({ id: SET_ID, name: 'payments', created_at: 't', generation: 0, draft_version: 1 }) });
    const snapshot = await readReview(api, SET_ID, {});
    expect(snapshot.revision).toBeNull();
    expect(api.getRevision).not.toHaveBeenCalled();
  });

  it('says it could not count the canary nodes when the list is longer than what was read', async () => {
    const first = nodesResponse([node('a', { canary: true })], { next_after: 'a' });
    const api = fakeManagedApi({ listNodes: async (_s, paging) => (paging?.after ? Promise.reject(new Error('page 2 failed')) : first) });
    await expect(readReview(api, SET_ID, {})).resolves.toMatchObject({ canary: { kind: 'unknown' } });
  });

  it('fails when the draft cannot be read (the review is of the draft)', async () => {
    const api = fakeManagedApi({ getDraft: async () => Promise.reject(new Error('nope')) });
    await expect(readReview(api, SET_ID, {})).rejects.toThrow('nope');
  });

  it('does not fail when only the node list cannot be read: the count is unknown', async () => {
    const api = fakeManagedApi({ listNodes: async () => Promise.reject(new Error('down')) });
    await expect(readReview(api, SET_ID, {})).resolves.toMatchObject({ canary: { kind: 'unknown' } });
  });
});

describe('useReviewData', () => {
  it('reads once and again on refresh, and never polls', async () => {
    const api = fakeManagedApi();
    const { result } = renderHook(() => useReviewData(api, SET_ID));
    await waitFor(() => expect(result.current.data).not.toBeNull());
    expect(api.getDraft).toHaveBeenCalledTimes(1);
    await result.current.refresh();
    await waitFor(() => expect(api.getDraft).toHaveBeenCalledTimes(2));
  });
});
```

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/publishGate.test.ts src/managed/useReviewData.test.tsx 2>&1 | tail -8`
Expected: the two modules do not exist.

- [ ] **Step 3: Strings**

Add to `publishStrings` in `managedPublish.ts`:

```ts
  review: {
    gate: {
      loading: 'Reading the draft, the current revision and the nodes…',
      stale: 'The page could not refresh from the control plane. Publishing is paused until it can.',
      moved: (generation: number) => `A newer revision (generation ${generation}) was published. Refresh the review, then publish again.`,
      draft_empty: 'The draft is empty. Edit and save it first.',
      conflict: 'The draft changed elsewhere. Resolve the conflict first.',
      save_failed: 'The last save failed. Retry saving first.',
      unsaved: 'The draft has changes that are not saved yet. Publishing waits for the save.',
      no_changes: (generation: number) => `The draft equals generation ${generation}. There is nothing to publish.`,
      not_validated: 'This draft has not been validated by the control plane yet. Validate it first.',
      invalid: (errors: number) => `The control plane found ${errors} ${errors === 1 ? 'error' : 'errors'} in this draft. Fix ${errors === 1 ? 'it' : 'them'} first.`,
      publishing: 'A publish is in progress.',
    },
  },
```

- [ ] **Step 4: `loadAllNodes` and the review burst**

In `useSetFleet.ts` change `async function loadAllNodes(` to `export async function loadAllNodes(`.

Create `apps/web-console/src/managed/useReviewData.ts`:

```ts
import { FLEET_NODES_PAGE, loadAllNodes } from './useSetFleet';
import type { ManagedApi, ReadOptions } from './ManagedApi';
import type { DraftRead, Revision, RolloutPolicy, SetSummary } from './types';
import { usePolled, type Polled } from './usePolled';

/** How many registered nodes are canaries. `unknown` when the list could not be read whole: the page then says so. */
export type CanaryCount = { kind: 'known'; count: number } | { kind: 'unknown' };

/** What the review page shows, read together so that its parts describe one moment. */
export interface ReviewSnapshot {
  draft: DraftRead;
  set: SetSummary;
  /** The current revision; null for a set that was never published. */
  revision: Revision | null;
  policy: RolloutPolicy;
  canary: CanaryCount;
  readAt: number;
}

async function countCanary(api: ManagedApi, setId: string, read: ReadOptions): Promise<CanaryCount> {
  try {
    const first = await api.listNodes(setId, { limit: FLEET_NODES_PAGE }, read);
    const all = await loadAllNodes(first, (after) => api.listNodes(setId, { after, limit: FLEET_NODES_PAGE }, read));
    // A list that is not whole (a page failed to agree, or there are more than the reader takes) is not a count.
    return all.next_after === null ? { kind: 'known', count: all.items.filter((n) => n.canary).length } : { kind: 'unknown' };
  } catch {
    return { kind: 'unknown' };
  }
}

/**
 * The burst of spec §9: the draft, the set summary (current generation), the current revision, the policy and the
 * canary count. The draft and the set decide the page, so their failure fails the read; the node list only
 * feeds a sentence, so its failure is "could not count".
 */
export async function readReview(api: ManagedApi, setId: string, read: ReadOptions): Promise<ReviewSnapshot> {
  const [draft, set, policy, canary] = await Promise.all([api.getDraft(setId, read), api.getSet(setId, read), api.getPolicy(setId, read), countCanary(api, setId, read)]);
  const revision = set.generation > 0 ? await api.getRevision(setId, set.generation, read) : null;
  return { draft, set, revision, policy, canary, readAt: Date.now() };
}

const NEVER = 24 * 60 * 60_000;

/** Reads the review once when the page opens; `refresh()` reads it again (the dialog does, and so does "Refresh"). */
export function useReviewData(api: ManagedApi, setId: string): Polled<ReviewSnapshot> {
  return usePolled((read) => readReview(api, setId, read), `review:${setId}`, { intervalMs: NEVER, done: () => true });
}
```

- [ ] **Step 5: The gate**

Create `apps/web-console/src/managed/publishGate.ts`:

```ts
import { managedStrings } from '../i18n/managed';
import { publishStrings } from '../i18n/managedPublish';
import type { SaveStatus } from '../local/LocalSync';
import { allowed } from './roles';
import type { ManagedRole } from './types';
import type { ReviewSnapshot } from './useReviewData';

export type GateReason =
  | 'role'
  | 'loading'
  | 'stale'
  | 'moved'
  | 'draft_empty'
  | 'conflict'
  | 'save_failed'
  | 'unsaved'
  | 'no_changes'
  | 'not_validated'
  | 'invalid'
  | 'publishing';

export interface GateInput {
  role: ManagedRole | null;
  review: ReviewSnapshot | null;
  saveStatus: SaveStatus;
  /** The review could not be refreshed (two missed reads, or the control plane said it is unreachable). */
  stale: boolean;
  /** The generation the live set poll reports now; null when it has not answered. */
  liveGeneration: number | null;
  publishing: boolean;
}

export interface PublishGate {
  canPublish: boolean;
  reason: GateReason | null;
  text: string | null;
}

const g = publishStrings.review.gate;

/**
 * Whether Publish may be pressed, and the first reason it may not (spec §9). The order is the order a person fixes
 * things in: the role, then the data, then the save, then the validation. The server re-checks all of it; this only
 * pre-disables with a reason (D8).
 */
export function publishGate(input: GateInput): PublishGate {
  const { role, review, saveStatus, stale, liveGeneration, publishing } = input;
  const no = (reason: GateReason, text: string): PublishGate => ({ canPublish: false, reason, text });
  if (!allowed(role, 'publish')) return no('role', managedStrings.roles.requires('publisher', role ?? 'none'));
  if (!review) return no('loading', g.loading);
  if (stale) return no('stale', g.stale);
  if (liveGeneration !== null && liveGeneration > review.set.generation) return no('moved', g.moved(liveGeneration));
  const { draft, revision, policy } = review;
  if (draft.document === null || draft.content_sha256 === null) return no('draft_empty', g.draft_empty);
  if (saveStatus === 'conflict') return no('conflict', g.conflict);
  if (saveStatus === 'error') return no('save_failed', g.save_failed);
  if (saveStatus !== 'saved') return no('unsaved', g.unsaved);
  // The control plane's own `no_changes` rule: the same content and the same staleness limit as the newest revision.
  if (revision && revision.content_sha256 === draft.content_sha256 && revision.max_stale_seconds === policy.max_stale_seconds) {
    return no('no_changes', g.no_changes(revision.generation));
  }
  if (draft.validation === null) return no('not_validated', g.not_validated);
  if (!draft.validation.valid) return no('invalid', g.invalid(draft.validation.errors.length));
  if (publishing) return no('publishing', g.publishing);
  return { canPublish: true, reason: null, text: null };
}
```

- [ ] **Step 6: Run the tests, type check, lint**

Run: `cd apps/web-console && pnpm exec vitest run src/managed 2>&1 | tail -6 && pnpm typecheck && pnpm exec eslint src/managed src/i18n`
Expected: all pass, nothing from `tsc` or eslint. (`useReviewData` reads once because `done: () => true` stops the poll after the first answer; the existing `useSetFleet` tests are the guard for exporting `loadAllNodes`.)

- [ ] **Step 7: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): add the publish gate and the review burst"
```

---

### Task 11: Fleet progress that cannot answer for the wrong generation

Plan decision 9; spec §10 and §11; the carry-over "frozen reads must not become stale confident answers once publish exists". Right after a publish, the nodes list still describes the generation before: every node is "converged" on it and the newest rollout is the old, promoted one. A page that derived its state from that would say Active about a revision the nodes have not seen. `useRolloutProgress` takes the generation the page is waiting for and refuses every answer that has not caught up with it.

**Files:**
- Create: `apps/web-console/src/managed/useRolloutProgress.ts`, `apps/web-console/src/managed/useRolloutProgress.test.tsx`

**Interfaces:**
- Consumes: `useSetFleet`, `FleetState`.
- Produces: `useRolloutProgress(api, set: { id: string }, target: number, enabled?: boolean): SetFleet & { reported: boolean }`, where `reported` is true only when the nodes answer names a desired generation of at least `target` and the newest rollout targets at least `target`; until then `fleet` is null whatever the data says.

- [ ] **Step 1: Write the failing test**

Create `apps/web-console/src/managed/useRolloutProgress.test.tsx`:

```tsx
import { renderHook, waitFor } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { fakeManagedApi, node, nodesResponse, rolloutDetail, rolloutSummary, SET_ID, SHA } from '../test/fakeManagedApi';
import { useRolloutProgress } from './useRolloutProgress';

const at = (generation: number, over = {}) =>
  nodesResponse([node('a', { canary: true, active: { epoch: 1, generation, content_sha256: SHA }, desired: { epoch: 1, generation, content_sha256: SHA } })], {
    desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA },
    rollout: { id: 'r1', state: 'canary', mode: 'canary', target_generation: generation, baseline_generation: generation - 1 },
    ...over,
  });

describe('useRolloutProgress', () => {
  it('says nothing about the fleet while the answers are about an older generation', async () => {
    const api = fakeManagedApi({
      listNodes: async () => at(5),
      listRollouts: async () => ({ items: [rolloutSummary({ target_generation: 5, state: 'promoted' })], next_before: null }),
    });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await waitFor(() => expect(result.current.data).not.toBeNull());
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('does not accept the nodes of generation 6 with the rollout of generation 5, or the reverse', async () => {
    const half = fakeManagedApi({
      listNodes: async () => at(6),
      listRollouts: async () => ({ items: [rolloutSummary({ target_generation: 5, state: 'promoted' })], next_before: null }),
    });
    const a = renderHook(() => useRolloutProgress(half, { id: SET_ID }, 6));
    await waitFor(() => expect(a.result.current.data).not.toBeNull());
    expect(a.result.current.reported).toBe(false);
    const other = fakeManagedApi({
      listNodes: async () => at(5),
      listRollouts: async () => ({ items: [rolloutSummary({ target_generation: 6, state: 'canary' })], next_before: null }),
    });
    const b = renderHook(() => useRolloutProgress(other, { id: SET_ID }, 6));
    await waitFor(() => expect(b.result.current.data).not.toBeNull());
    expect(b.result.current.reported).toBe(false);
  });

  it('reports the fleet once both the nodes and the rollout have caught up', async () => {
    const api = fakeManagedApi({
      listNodes: async () => at(6),
      listRollouts: async () => ({ items: [rolloutSummary({ target_generation: 6, state: 'canary' })], next_before: null }),
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', target: { generation: 6, content_sha256: SHA, kind: 'publish', rollback_of: null } }), etag: '"1"', serverNow: null }),
    });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await waitFor(() => expect(result.current.reported).toBe(true));
    expect(result.current.fleet).not.toBeNull();
  });

  it('accepts a newer generation than the target (someone published again meanwhile)', async () => {
    const api = fakeManagedApi({
      listNodes: async () => at(7),
      listRollouts: async () => ({ items: [rolloutSummary({ target_generation: 7, state: 'canary' })], next_before: null }),
    });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await waitFor(() => expect(result.current.reported).toBe(true));
  });

  it('is not reported when there is no rollout at all', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => ({ items: [], next_before: null }) });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await waitFor(() => expect(result.current.data).not.toBeNull());
    expect(result.current.reported).toBe(false);
  });
});
```

- [ ] **Step 2: Run it and watch it fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/useRolloutProgress.test.tsx 2>&1 | tail -6`
Expected: `./useRolloutProgress` does not exist.

- [ ] **Step 3: Write the hook**

Create `apps/web-console/src/managed/useRolloutProgress.ts`:

```ts
import type { ManagedApi } from './ManagedApi';
import { useSetFleet, type SetFleet } from './useSetFleet';

/**
 * The fleet of a set for a page that is waiting for generation `target` (the one it just published). The same reading
 * and the same derivation as every other fleet badge, with one rule added: an answer counts only after the control
 * plane has caught up. The nodes list must name a desired generation of at least `target` and the newest rollout must
 * target at least `target`. Before that, `fleet` is null, so a page cannot show Active (or any state) for the generation
 * before. Both conditions are needed: the nodes list can be read before the rollout row is, and the other way round.
 */
export function useRolloutProgress(api: ManagedApi, set: { id: string }, target: number, enabled = true): SetFleet & { reported: boolean } {
  // The read is keyed by the target, so a page waiting for generation 6 never reuses a reading of generation 5.
  const polled = useSetFleet(api, { id: set.id, generation: target }, { enabled });
  const data = polled.data;
  const reported = data !== null && data.nodes.desired.generation >= target && data.rollout !== null && data.rollout.target_generation >= target;
  return { ...polled, reported, fleet: reported ? polled.fleet : null };
}
```

- [ ] **Step 4: Run, type check, lint, commit**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/useRolloutProgress.test.tsx src/managed/useSetFleet.test.tsx 2>&1 | tail -6 && pnpm typecheck && pnpm exec eslint src/managed`
Expected: pass, nothing from `tsc` or eslint.

```bash
git add apps/web-console/src/managed/useRolloutProgress.ts apps/web-console/src/managed/useRolloutProgress.test.tsx
git commit -m "feat(console): report fleet progress only once the control plane has caught up with the published generation"
```

---

### Task 12: Publish, its conflicts, the unknown outcome and the result card

Spec §9 (publish dialog, "After a 201", conflict table), plan decision 8, the owner's rule that a mutation is never retried blindly. This task is the publish action itself: a flow function that runs one publish and classifies every way it can end, the dialog that asks for confirmation and shows the answer, and the result card.

**Files:**
- Create: `apps/web-console/src/managed/publishFlow.ts`, `apps/web-console/src/managed/publishFlow.test.ts`, `apps/web-console/src/pages/managed/PublishDialog.tsx`, `apps/web-console/src/pages/managed/PublishDialog.test.tsx`, `apps/web-console/src/pages/managed/PublishResult.tsx`, `apps/web-console/src/pages/managed/PublishResult.test.tsx`
- Modify: `apps/web-console/src/i18n/managedPublish.ts`, `apps/web-console/src/managed/Managed.module.css`

**Interfaces:**
- Consumes: `classifyPublishFailure` (Task 5), `ManagedApi.publish`/`listRevisions`, `useRolloutProgress` (Task 11), `ReviewSnapshot` (Task 10), `pointerDiff` counts (Task 6).
- Produces:
  - `publishFlow.ts`: `interface PublishTarget { setId; draftVersion; generation; contentSha256; subject }`; `type PublishOutcome = { kind: 'published'; revision: PublishedRevision; recovered: boolean } | { kind: 'refused'; problem: ProblemView; next: 'review_again' | 'reload' | 'none' } | { kind: 'not_published'; problem: ProblemView } | { kind: 'not_created' } | { kind: 'cannot_tell' }`; `publishDraft({ api, csrfToken, wait? }, target): Promise<PublishOutcome>`; `RECHECK_DELAY_MS = 3000`.
  - `PublishDialog({ isOpen, review, reviewedSha, changes, refreshing, onClose, onPublished, onReviewAgain })`.
  - `PublishResult({ revision, onDone })`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/publishFlow.test.ts`:

```ts
import { describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { fakeManagedApi, revision, SET_ID, SHA } from '../test/fakeManagedApi';
import { publishDraft, RECHECK_DELAY_MS, type PublishTarget } from './publishFlow';

const target: PublishTarget = { setId: SET_ID, draftVersion: 3, generation: 5, contentSha256: SHA, subject: 'user-1' };
const mine = (over = {}) => revision(6, { content_sha256: SHA, published_by: 'user-1', kind: 'publish', ...over });
const newest = (item: ReturnType<typeof revision> | null) => async () => ({ items: item ? [item] : [], next_before: null });
const deps = (api: ReturnType<typeof fakeManagedApi>) => ({ api, csrfToken: 'csrf-1', wait: vi.fn(async () => undefined) });

describe('publishDraft', () => {
  it('sends the reviewed draft version and generation, once, and returns the revision', async () => {
    const api = fakeManagedApi();
    const result = await publishDraft(deps(api), target);
    expect(result).toMatchObject({ kind: 'published', recovered: false });
    expect(api.publish).toHaveBeenCalledTimes(1);
    expect(api.publish).toHaveBeenCalledWith('csrf-1', SET_ID, { draftVersion: 3, generation: 5 });
  });

  it.each([
    ['version_conflict', 412, 'review_again'],
    ['generation_conflict', 412, 'review_again'],
    ['not_validated', 409, 'review_again'],
    ['no_changes', 409, 'review_again'],
    ['draft_empty', 409, 'review_again'],
    ['precondition_required', 428, 'reload'],
    ['if_match_invalid', 400, 'reload'],
    ['forbidden', 403, 'none'],
    ['step_up_required', 403, 'none'],
    ['document_too_large', 413, 'none'],
    ['request_invalid', 422, 'none'],
  ] as const)('%s is a refusal: nothing was published, and the next step is %s', async (code, status, next) => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(status, code, 't', { code, request_id: 'r-1' })) });
    const result = await publishDraft(deps(api), target);
    expect(result).toMatchObject({ kind: 'refused', next, problem: { code, requestId: 'r-1' } });
    expect(api.publish).toHaveBeenCalledTimes(1);
    expect(api.listRevisions).not.toHaveBeenCalled();
  });

  it.each(['set_busy', 'validator_busy'])('503 %s is "not published", and can be tried again by the person', async (code) => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(503, code, 't', { code }, 2)) });
    expect(await publishDraft(deps(api), target)).toMatchObject({ kind: 'not_published', problem: { code, retryAfter: 2 } });
    expect(api.publish).toHaveBeenCalledTimes(1);
  });

  describe('when the answer never came', () => {
    const lost = [new NoAnswer(), new TimedOut(), new BackendUnavailable(), new ApiError(502, 'control_plane_bad_response', 't', {})];

    it.each(lost)('reads the revisions twice, %#, and reports the revision when it is the reviewed one by this user', async (error) => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(error), listRevisions: newest(mine()) });
      const d = deps(api);
      const result = await publishDraft(d, target);
      expect(result).toMatchObject({ kind: 'published', recovered: true });
      expect(api.publish).toHaveBeenCalledTimes(1);
    });

    it('waits before the second read, and reports a revision that appears in it', async () => {
      const reads = [newest(revision(5))(), newest(mine())()];
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => reads.shift()! });
      const d = deps(api);
      expect(await publishDraft(d, target)).toMatchObject({ kind: 'published', recovered: true });
      expect(d.wait).toHaveBeenCalledWith(RECHECK_DELAY_MS);
    });

    it('says no new generation was created only when two reads agree that none was', async () => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(revision(5)) });
      const d = deps(api);
      expect(await publishDraft(d, target)).toEqual({ kind: 'not_created' });
      expect(api.listRevisions).toHaveBeenCalledTimes(2);
      expect(d.wait).toHaveBeenCalledWith(3000);
    });

    it.each([
      ['another user published it', mine({ published_by: 'someone-else' })],
      ['another content', mine({ content_sha256: 'ff'.repeat(32) })],
      ['it is a rollback', mine({ kind: 'rollback', rollback_of: 2 })],
      ['it is two generations on', revision(7, { content_sha256: SHA, published_by: 'user-1' })],
    ])('does not claim the revision when %s', async (_name, item) => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(item) });
      expect(await publishDraft(deps(api), target)).toEqual({ kind: 'cannot_tell' });
    });

    it('cannot tell when the revisions cannot be read, or the two reads disagree about the newest generation', async () => {
      const unreadable = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => Promise.reject(new NoAnswer()) });
      expect(await publishDraft(deps(unreadable), target)).toEqual({ kind: 'cannot_tell' });
      const reads = [newest(revision(4))(), newest(revision(5))()];
      const odd = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => reads.shift()! });
      expect(await publishDraft(deps(odd), target)).toEqual({ kind: 'cannot_tell' });
    });

    it('treats a set that has no revision at all (generation 0 expected) as a set where nothing was created', async () => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(null) });
      expect(await publishDraft(deps(api), { ...target, generation: 0 })).toEqual({ kind: 'not_created' });
    });

    it('never calls publish a second time, whatever the reads say', async () => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(revision(5)) });
      await publishDraft(deps(api), target);
      expect(api.publish).toHaveBeenCalledTimes(1);
    });
  });
});
```

Create `apps/web-console/src/pages/managed/PublishDialog.test.tsx`:

```tsx
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import type { ReviewSnapshot } from '../../managed/useReviewData';
import { draftRead, fakeManagedApi, policy, publishedRevision, revision, SHA, setSummary } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { PublishDialog } from './PublishDialog';

const review = (over: Partial<ReviewSnapshot> = {}): ReviewSnapshot => ({
  draft: draftRead({ content_sha256: SHA, version: 3 }),
  set: setSummary({ generation: 5 }),
  revision: { ...revision(5, { content_sha256: 'cd'.repeat(32) }), document: {} },
  policy: policy(),
  canary: { kind: 'known', count: 2 },
  readAt: 1,
  ...over,
});

function mount(api = fakeManagedApi({}, 'publisher'), over: Partial<React.ComponentProps<typeof PublishDialog>> = {}) {
  const props = {
    isOpen: true,
    review: review(),
    reviewedSha: SHA,
    changes: { add: 1, remove: 2, replace: 3 },
    refreshing: false,
    onClose: vi.fn(),
    onPublished: vi.fn(),
    onReviewAgain: vi.fn(),
    ...over,
  };
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'publisher' })}>
        <PublishDialog {...props} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, props };
}

describe('PublishDialog', () => {
  it('states the generation, the changes, the canary effect and the reviewed content, and publishes on confirm', async () => {
    const { api, props } = mount();
    expect(screen.getByRole('alertdialog', { name: 'Publish generation 6' })).toBeInTheDocument();
    expect(screen.getByText('6 changes: 1 added, 2 removed, 3 changed.')).toBeInTheDocument();
    expect(screen.getByText('This publishes generation 6. 2 canary nodes get it first and stay connected for 600 seconds before every other node gets it.')).toBeInTheDocument();
    expect(screen.getByText(SHA.slice(0, 12))).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(props.onPublished).toHaveBeenCalledTimes(1));
    expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5 });
  });

  it('says there is no canary node when none is registered', () => {
    mount(undefined, { review: review({ canary: { kind: 'known', count: 0 } }) });
    expect(screen.getByText('No canary node is registered: this goes to every node at once.')).toBeInTheDocument();
  });

  it('says it could not count the canary nodes when it could not', () => {
    mount(undefined, { review: review({ canary: { kind: 'unknown' } }) });
    expect(screen.getByText(/could not be counted/)).toBeInTheDocument();
  });

  it('waits for the fresh read before it lets anyone publish', () => {
    mount(undefined, { refreshing: true });
    expect(screen.getByText('Checking the latest state…')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish' })).toBeDisabled();
  });

  it('stops and offers a new review when the draft changed after it was reviewed, without sending anything', async () => {
    const { api, props } = mount(undefined, { reviewedSha: 'ee'.repeat(32) });
    expect(screen.getByRole('alert')).toHaveTextContent('The draft changed after you reviewed it. Review again.');
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Review again' }));
    expect(props.onReviewAgain).toHaveBeenCalled();
    expect(api.publish).not.toHaveBeenCalled();
  });

  it('shows a refusal with the request id, says nothing was published, and offers a new review for a conflict', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(412, 'generation_conflict', 't', { code: 'generation_conflict', request_id: 'req-77' })) }, 'publisher');
    const { props } = mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Nothing was published.');
    expect(alert).toHaveTextContent('A new revision was published since you opened this page.');
    expect(alert).toHaveTextContent('req-77');
    await userEvent.click(screen.getByRole('button', { name: 'Review again' }));
    expect(props.onReviewAgain).toHaveBeenCalled();
  });

  it('offers Try again for a busy control plane, and nothing of the kind for an unknown outcome', async () => {
    const busy = fakeManagedApi({ publish: vi.fn().mockRejectedValueOnce(new ApiError(503, 'set_busy', 't', { code: 'set_busy' })).mockResolvedValue(publishedRevision()) }, 'publisher');
    const first = mount(busy);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(first.props.onPublished).toHaveBeenCalled());
  });

  it('never offers a retry when the outcome is unknown, and says what it found', { timeout: 15_000 }, async () => {
    const lost = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => ({ items: [revision(5)], next_before: null }) }, 'publisher');
    mount(lost);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText(/No new generation was created/, undefined, { timeout: 6000 })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
    expect(lost.publish).toHaveBeenCalledTimes(1);
  });

  it('cannot be closed while the request is out', async () => {
    const api = fakeManagedApi({ publish: () => new Promise<never>(() => undefined) }, 'publisher');
    const { props } = mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('Publishing…')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveAttribute('aria-disabled', 'true');
    await userEvent.keyboard('{Escape}');
    expect(props.onClose).not.toHaveBeenCalled();
  });
});
```

Create `apps/web-console/src/pages/managed/PublishResult.test.tsx`:

```tsx
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { fakeManagedApi, node, nodesResponse, publishedRevision, rolloutSummary, SET_ID, SHA } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { PublishResult } from './PublishResult';

const caughtUp = (generation: number) =>
  nodesResponse([node('a', { canary: true, active: { epoch: 1, generation, content_sha256: SHA }, desired: { epoch: 1, generation, content_sha256: SHA } })], {
    desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA },
    rollout: { id: 'r1', state: 'canary', mode: 'canary', target_generation: generation, baseline_generation: generation - 1 },
  });

function mount(api = fakeManagedApi({}, 'publisher')) {
  const onDone = vi.fn();
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'publisher' })}>
        <PublishResult revision={publishedRevision()} onDone={onDone} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, onDone };
}

describe('PublishResult', () => {
  it('is neutral, says what was created, and waits for the control plane to report the generation', async () => {
    mount(fakeManagedApi({ listNodes: async () => nodesResponse(), listRollouts: async () => ({ items: [rolloutSummary({ target_generation: 5, state: 'promoted' })], next_before: null }) }, 'publisher'));
    expect(screen.getByRole('heading', { name: 'Published as generation 6' })).toBeInTheDocument();
    expect(screen.getByText('Configuration sent. Waiting for gateway confirmation.')).toBeInTheDocument();
    expect(await screen.findByText('Waiting for the control plane to report generation 6.')).toBeInTheDocument();
    expect(screen.queryByText(/Active/)).toBeNull();
  });

  it('shows the fleet and links to the rollout once generation 6 is reported', async () => {
    mount(
      fakeManagedApi(
        {
          listNodes: async () => caughtUp(6),
          listRollouts: async () => ({ items: [rolloutSummary({ id: 'r1', target_generation: 6, state: 'canary' })], next_before: null }),
        },
        'publisher',
      ),
    );
    expect(await screen.findByRole('link', { name: 'View the rollout' })).toHaveAttribute('href', expect.stringContaining('/configuration/rollouts/'));
    await waitFor(() => expect(screen.queryByText('Waiting for the control plane to report generation 6.')).toBeNull());
  });

  it('describes the rollout the control plane opened: mode, cohort and soak', () => {
    mount();
    expect(screen.getByText('canary rollout, 1 canary node, 600 seconds of soak')).toBeInTheDocument();
  });

  it('hands control back with the button', async () => {
    const { onDone } = mount();
    (await screen.findByRole('button', { name: 'Back to the review' })).click();
    expect(onDone).toHaveBeenCalled();
  });
});
```

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/managed/publishFlow.test.ts src/pages/managed/PublishDialog.test.tsx src/pages/managed/PublishResult.test.tsx 2>&1 | tail -8`
Expected: the three modules do not exist.

- [ ] **Step 3: Copy**

Add to `publishStrings`:

```ts
  publish: {
    title: (generation: number) => `Publish generation ${generation}`,
    checking: 'Checking the latest state…',
    changes: (add: number, remove: number, replace: number) => `${add + remove + replace} ${add + remove + replace === 1 ? 'change' : 'changes'}: ${add} added, ${remove} removed, ${replace} changed.`,
    effectCanary: (generation: number, canaries: number, soak: number) =>
      `This publishes generation ${generation}. ${canaries} canary ${canaries === 1 ? 'node gets' : 'nodes get'} it first and stay connected for ${soak} seconds before every other node gets it.`,
    effectNone: 'No canary node is registered: this goes to every node at once.',
    effectUnknown: (generation: number) => `This publishes generation ${generation}. The canary nodes could not be counted; the control plane decides which nodes get it first.`,
    reviewedContent: 'Reviewed content',
    draftVersion: (version: number) => `Draft version ${version}`,
    publish: 'Publish',
    cancel: 'Cancel',
    sending: 'Publishing…',
    changedSince: 'The draft changed after you reviewed it. Review again.',
    reviewAgain: 'Review again',
    tryAgain: 'Try again',
    close: 'Close',
    nothingPublished: 'Nothing was published.',
    notPublished: 'Nothing was published. The control plane was busy; try again in a moment.',
    checkingOutcome: 'The control plane did not answer. Checking whether the revision was created…',
    recovered: (generation: number) => `The control plane did not answer, but the revision was created. Published as generation ${generation}.`,
    notCreated: 'No new generation was created. The draft is as you left it. Review it and publish again if you still want to.',
    cannotTell: 'The console could not find out whether the revision was created. Open the revisions list and check before you publish again.',
    openRevisions: 'Open the revisions',
  },
  result: {
    title: (generation: number) => `Published as generation ${generation}`,
    sent: 'Configuration sent. Waiting for gateway confirmation.',
    rollout: (mode: string, cohort: number, soak: number) => `${mode} rollout, ${cohort} canary ${cohort === 1 ? 'node' : 'nodes'}, ${soak} seconds of soak`,
    waitingReport: (generation: number) => `Waiting for the control plane to report generation ${generation}.`,
    lagging: 'Some gateways are still using the previous revision.',
    viewRollout: 'View the rollout',
    back: 'Back to the review',
  },
```

(The result card's rollout line says `canary` for the mode because the console only ever publishes canary in U3m-b; the mode comes from the control plane's answer and is cleaned like every server string.)

- [ ] **Step 4: The flow**

Create `apps/web-console/src/managed/publishFlow.ts`:

```ts
import type { ManagedApi } from './ManagedApi';
import type { ProblemView } from './managedErrors';
import { classifyPublishFailure } from './publishFailure';
import type { PublishedRevision, RevisionSummary } from './types';

export const RECHECK_DELAY_MS = 3000;

/** What the person reviewed and what the control plane must still match. */
export interface PublishTarget {
  setId: string;
  draftVersion: number;
  /** The generation read at review: `If-Match`. The new revision is `generation + 1`. */
  generation: number;
  contentSha256: string;
  /** Who is signed in: only a revision by this subject can be ours. */
  subject: string;
}

export type PublishOutcome =
  | { kind: 'published'; revision: PublishedRevision; recovered: boolean }
  /** A 4xx: nothing was published. `next` is what the page should offer. */
  | { kind: 'refused'; problem: ProblemView; next: 'review_again' | 'reload' | 'none' }
  /** 503 `set_busy` or `validator_busy`: raised before any write, so trying again is safe, and only a person does it. */
  | { kind: 'not_published'; problem: ProblemView }
  /** No answer, and two reads of the revisions agree that no new generation exists. */
  | { kind: 'not_created' }
  /** No answer, and the reads could not settle it. The person checks the revisions; the page never retries. */
  | { kind: 'cannot_tell' };

const REVIEW_AGAIN = ['version_conflict', 'generation_conflict', 'not_validated', 'no_changes', 'draft_empty'];
const RELOAD = ['precondition_required', 'if_match_invalid'];

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

async function newest(api: ManagedApi, setId: string): Promise<RevisionSummary | null> {
  return (await api.listRevisions(setId, { limit: 1 })).items[0] ?? null;
}

const isOurs = (revision: RevisionSummary, target: PublishTarget) =>
  revision.generation === target.generation + 1 && revision.published_by === target.subject && revision.kind === 'publish' && revision.content_sha256 === target.contentSha256;

/**
 * An unknown outcome (spec §9, last row). The control plane has no idempotency key, so nothing here ever publishes
 * again: it reads the newest revision, waits, reads it again, and only reports what the reads prove.
 */
async function reconcile(api: ManagedApi, target: PublishTarget, wait: (ms: number) => Promise<void>): Promise<PublishOutcome> {
  try {
    const first = await newest(api, target.setId);
    if (first && isOurs(first, target)) return { kind: 'published', revision: asPublished(first), recovered: true };
    await wait(RECHECK_DELAY_MS);
    const second = await newest(api, target.setId);
    if (second && isOurs(second, target)) return { kind: 'published', revision: asPublished(second), recovered: true };
    const generationOf = (revision: RevisionSummary | null) => revision?.generation ?? 0;
    // Two reads that both show the generation the review started from: nothing was created (in those seconds).
    if (generationOf(first) === target.generation && generationOf(second) === target.generation) return { kind: 'not_created' };
    return { kind: 'cannot_tell' };
  } catch {
    return { kind: 'cannot_tell' };
  }
}

/** The revision list carries no rollout; the result card finds it through the fleet reading. */
const asPublished = (revision: RevisionSummary): PublishedRevision => ({ ...revision, rollout: null });

export async function publishDraft(
  { api, csrfToken, wait = sleep }: { api: ManagedApi; csrfToken: string; wait?: (ms: number) => Promise<void> },
  target: PublishTarget,
): Promise<PublishOutcome> {
  try {
    const revision = await api.publish(csrfToken, target.setId, { draftVersion: target.draftVersion, generation: target.generation });
    return { kind: 'published', revision, recovered: false };
  } catch (error) {
    const { kind, problem } = classifyPublishFailure(error);
    if (kind === 'not_published') return { kind: 'not_published', problem };
    if (kind === 'refused') {
      const next = REVIEW_AGAIN.includes(problem.code) ? 'review_again' : RELOAD.includes(problem.code) ? 'reload' : 'none';
      return { kind: 'refused', problem, next };
    }
    return reconcile(api, target, wait);
  }
}
```

- [ ] **Step 5: The dialog and the result card**

Create `apps/web-console/src/pages/managed/PublishDialog.tsx`:

```tsx
import { useEffect, useRef, useState } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { Link } from 'react-router';
import { publishStrings } from '../../i18n/managedPublish';
import { useManagedSet } from '../../managed/ManagedContext';
import { revisionsTabPath } from '../../managed/managedPaths';
import { publishDraft, type PublishOutcome } from '../../managed/publishFlow';
import type { PublishedRevision } from '../../managed/types';
import type { ReviewSnapshot } from '../../managed/useReviewData';
import { ProblemCardBody } from '../../managed/ui';
import dialog from '../../ui/ConfirmDialog.module.css';
import { Button } from '../../ui/Button';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import styles from '../../managed/Managed.module.css';

const t = publishStrings.publish;

export interface PublishDialogProps {
  isOpen: boolean;
  /** Read when the dialog opened (spec §9: read again). */
  review: ReviewSnapshot | null;
  /** The content hash of the draft the person was looking at when they pressed Publish. */
  reviewedSha: string;
  changes: { add: number; remove: number; replace: number };
  /** The read above is still on its way. */
  refreshing: boolean;
  onClose: () => void;
  onPublished: (revision: PublishedRevision) => void;
  onReviewAgain: () => void;
}

type Phase = { name: 'confirm' } | { name: 'sending' } | { name: 'checking' } | { name: 'done'; outcome: Exclude<PublishOutcome, { kind: 'published' }> };

export function PublishDialog({ isOpen, review, reviewedSha, changes, refreshing, onClose, onPublished, onReviewAgain }: PublishDialogProps) {
  const { session, set } = useManagedSet();
  const [phase, setPhase] = useState<Phase>({ name: 'confirm' });
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (isOpen) setPhase({ name: 'confirm' });
  }, [isOpen]);

  const busy = phase.name === 'sending' || phase.name === 'checking';
  const fresh = review && !refreshing;
  const changed = fresh && review.draft.content_sha256 !== reviewedSha;
  const generation = review ? review.set.generation + 1 : set.generation + 1;

  const effect = !review
    ? ''
    : review.canary.kind === 'unknown'
      ? t.effectUnknown(generation)
      : review.canary.count === 0
        ? t.effectNone
        : t.effectCanary(generation, review.canary.count, review.policy.canary_soak_seconds);

  const send = async () => {
    if (!review || review.draft.content_sha256 === null) return;
    setPhase({ name: 'sending' });
    const outcome = await publishDraft(
      {
        api: session.api,
        csrfToken: session.csrfToken,
        // The flow waits only when no answer came and it is about to read the revisions again: say so.
        wait: (ms) => {
          setPhase({ name: 'checking' });
          return new Promise((resolve) => setTimeout(resolve, ms));
        },
      },
      { setId: set.id, draftVersion: review.draft.version, generation: review.set.generation, contentSha256: review.draft.content_sha256, subject: session.subject },
    );
    if (outcome.kind === 'published') {
      onPublished(outcome.revision);
      return;
    }
    setPhase({ name: 'done', outcome });
  };

  // An unknown outcome takes a few seconds (two reads, 3 s apart); the status line says what is happening.
  const status = phase.name === 'sending' ? t.sending : phase.name === 'checking' ? t.checkingOutcome : refreshing ? t.checking : '';
  const outcome = phase.name === 'done' ? phase.outcome : null;

  return (
    <ModalOverlay isOpen={isOpen} isDismissable={!busy} isKeyboardDismissDisabled={busy} onOpenChange={(open) => !open && !busy && onClose()} className={dialog.overlay}>
      <Modal className={dialog.modal}>
        <Dialog role="alertdialog" className={dialog.dialog}>
          <Heading slot="title" ref={heading} className={dialog.title}>
            {t.title(generation)}
          </Heading>
          <div className={styles.stack}>
            {review && (
              <>
                <p>{t.changes(changes.add, changes.remove, changes.replace)}</p>
                <p>{effect}</p>
                <p className={styles.muted}>
                  {t.reviewedContent}: <code>{(review.draft.content_sha256 ?? '').slice(0, 12)}</code> · {t.draftVersion(review.draft.version)}
                </p>
              </>
            )}
            <p role="status" aria-live="polite">
              {status}
            </p>
            {changed && (
              <div role="alert" className={styles.problem}>
                <p>{t.changedSince}</p>
              </div>
            )}
            {outcome && <Outcome outcome={outcome} />}
          </div>
          <div className={dialog.actions}>
            {outcome?.kind === 'refused' && outcome.next === 'review_again' && <Button variant="primary" onPress={onReviewAgain}>{t.reviewAgain}</Button>}
            {changed && <Button variant="primary" onPress={onReviewAgain}>{t.reviewAgain}</Button>}
            {outcome?.kind === 'not_published' && <Button variant="primary" onPress={() => void send()}>{t.tryAgain}</Button>}
            {busy ? (
              <DisabledWithReason variant="secondary" reason={status}>
                {t.cancel}
              </DisabledWithReason>
            ) : (
              <Button variant="secondary" onPress={onClose} autoFocus>
                {outcome ? t.close : t.cancel}
              </Button>
            )}
            {!outcome && !changed && (
              <Button variant="primary" isDisabled={!fresh || busy} onPress={() => void send()}>
                {t.publish}
              </Button>
            )}
          </div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}

function Outcome({ outcome }: { outcome: Exclude<PublishOutcome, { kind: 'published' }> }) {
  if (outcome.kind === 'not_created') return <p role="alert">{t.notCreated}</p>;
  if (outcome.kind === 'cannot_tell') {
    return (
      <div role="alert" className={styles.problem}>
        <p>{t.cannotTell}</p>
        <Link to={revisionsTabPath}>{t.openRevisions}</Link>
      </div>
    );
  }
  return (
    <div role="alert" className={styles.problem}>
      <p>{outcome.kind === 'not_published' ? t.notPublished : t.nothingPublished}</p>
      <ProblemCardBody problem={outcome.problem} />
    </div>
  );
}
```

Add `ProblemCardBody` to `apps/web-console/src/managed/ui.tsx` by extracting the body of `ProblemCard` (the sentence, the code and the request id) so the dialog can show the same thing inside its own alert:

```tsx
export function ProblemCardBody({ problem }: { problem: ProblemView }) {
  const p = managedStrings.problems;
  return (
    <>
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
    </>
  );
}
```

and make `ProblemCard` render `<div role="alert" className={styles.problem}><ProblemCardBody problem={describeProblem(error)} />{onRetry && …}</div>` (import `type ProblemView` from `./managedErrors`; the `Try again` button stays as it is).

Create `apps/web-console/src/pages/managed/PublishResult.tsx`:

```tsx
import { Link } from 'react-router';
import { publishStrings } from '../../i18n/managedPublish';
import { useManagedSet } from '../../managed/ManagedContext';
import { rolloutPath } from '../../managed/managedPaths';
import type { PublishedRevision } from '../../managed/types';
import { cleanShort } from '../../managed/untrusted';
import { useRolloutProgress } from '../../managed/useRolloutProgress';
import { Announcer, FleetBadge } from '../../managed/ui';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import styles from '../../managed/Managed.module.css';

const t = publishStrings.result;

/**
 * What a 201 turns the dialog into. Its tone is neutral: the control plane stored a revision, no node has it yet.
 * The fleet reading is the fail-closed one (Task 11), so nothing here describes the generation before.
 */
export function PublishResult({ revision, onDone }: { revision: PublishedRevision; onDone: () => void }) {
  const { session, set } = useManagedSet();
  const progress = useRolloutProgress(session.api, set, revision.generation);
  const rollout = revision.rollout;
  const open = progress.data?.rollout;
  return (
    <section className={card.card} aria-labelledby="published-title">
      <h2 id="published-title" className={card.cardTitle}>
        {t.title(revision.generation)}
      </h2>
      <p>{t.sent}</p>
      {rollout && <p className={styles.muted}>{t.rollout(cleanShort(rollout.mode), rollout.cohort_size, rollout.soak_seconds)}</p>}
      {!progress.reported && <p role="status">{t.waitingReport(revision.generation)}</p>}
      {progress.reported && progress.fleet && (
        <>
          <p>
            <FleetBadge fleet={progress.fleet} />
          </p>
          <p>{progress.fleet.detail}</p>
          {!progress.fleet.success && <p>{t.lagging}</p>}
          <Announcer text={progress.fleet.label} />
        </>
      )}
      <div className={styles.actions}>
        {(rollout?.id ?? open?.id) && (
          <Link to={rolloutPath(rollout?.id ?? open!.id)}>{t.viewRollout}</Link>
        )}
        <Button variant="secondary" onPress={onDone}>
          {t.back}
        </Button>
      </div>
    </section>
  );
}
```

(`PublishedRevision` recovered from a lost answer carries `rollout: null`; the link then uses the rollout the fleet reading found, which is why `open?.id` is the fallback.)

- [ ] **Step 6: Run the tests, type check, lint**

Run: `cd apps/web-console && pnpm exec vitest run src/managed src/pages/managed 2>&1 | tail -8 && pnpm typecheck && pnpm exec eslint src/managed src/pages/managed src/i18n`
Expected: all pass. The unknown-outcome dialog test waits up to 6 s for the real 3-second recheck delay; it is the only test in the suite that does.

- [ ] **Step 7: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): publish a draft with conflict handling, an unknown-outcome check and a result card"
```

---

### Task 13: The Review & publish page

Spec §9 ("Review & publish tab"), D21, R13, §17.4. The page the header's Publish button opens. It reads the draft, the current revision, the policy and the nodes in one burst; shows the pointer-level diff grouped like local mode with masked values; shows the validation of exactly this content with its short hash; says in plain words what publishing will do; and gives the publisher a Publish button or, when it cannot work, the first reason why not.

**Files:**
- Create: `apps/web-console/src/pages/managed/ReviewDiff.tsx`, `apps/web-console/src/pages/managed/ReviewDiff.test.tsx`, `apps/web-console/src/pages/managed/ValidationBadge.tsx`, `apps/web-console/src/pages/managed/ValidationBadge.test.tsx`, `apps/web-console/src/pages/managed/ReviewTab.test.tsx`
- Modify: `apps/web-console/src/pages/managed/ReviewTab.tsx`, `apps/web-console/src/i18n/managedPublish.ts`, `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/managed/Managed.module.css`, `apps/web-console/src/pages/managed/configuration.test.tsx`

**Interfaces:**
- Consumes: `useReviewData`, `publishGate` (Task 10), `pointerDiff`, `describeChanges`, `groupChanges`, `maskChange`, `documentBytes`, `EMPTY_BASE` (Task 6), `PublishDialog`, `PublishResult` (Task 12), `useLocalSync`, `useDraft`, `useLiveSet`.
- Produces: `ReviewDiff({ groups })`, `ValidationBadge({ validation, sha, version })`, `ReviewTab()`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/ReviewDiff.test.tsx`:

```tsx
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { describeChanges, groupChanges, maskChange, pointerDiff } from '../../managed/pointerDiff';
import { ReviewDiff } from './ReviewDiff';

const groupsFor = (base: unknown, draft: unknown) =>
  groupChanges(describeChanges(pointerDiff(base, draft).map(maskChange), base, draft));

describe('ReviewDiff', () => {
  it('groups changes under headings and names the operation, the pointer and the values before and after', () => {
    const base = { spec: { routes: [{ id: 'api', hostnames: ['old.example'] }], backends: [] } };
    const draft = { spec: { routes: [{ id: 'api', hostnames: ['new.example'] }], backends: [{ id: 'b1' }] } };
    render(<ReviewDiff groups={groupsFor(base, draft)} />);
    const routes = screen.getByRole('region', { name: 'Routes' });
    expect(within(routes).getByText('Changed')).toBeInTheDocument();
    expect(within(routes).getByText('/spec/routes/0/hostnames/0')).toBeInTheDocument();
    expect(within(routes).getByText('"old.example"')).toBeInTheDocument();
    expect(within(routes).getByText('"new.example"')).toBeInTheDocument();
    expect(within(routes).getByText('api')).toBeInTheDocument();
    const upstreams = screen.getByRole('region', { name: 'Upstreams' });
    expect(within(upstreams).getByText('Added')).toBeInTheDocument();
  });

  it('masks a value under a secret-looking key and offers no way to reveal it', () => {
    const base = { spec: { plugins: [{ id: 'p', config: { api_key: 'value-old' } }] } };
    const draft = { spec: { plugins: [{ id: 'p', config: { api_key: 'value-new' } }] } };
    render(<ReviewDiff groups={groupsFor(base, draft)} />);
    expect(screen.getAllByText(/masked/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/value-(old|new|added)/)).toBeNull();
    expect(screen.queryByRole('button', { name: /reveal|show secret/i })).toBeNull();
  });

  it('shows text that came from a person as text: control and direction characters cleaned, never markup', () => {
    const base = { spec: { routes: [{ id: 'r', note: 'a' }] } };
    const draft = { spec: { routes: [{ id: 'r', note: '<img src=x onerror=alert(1)>\u202eevil' }] } };
    const { container } = render(<ReviewDiff groups={groupsFor(base, draft)} />);
    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).not.toContain('\u202e');
    expect(container.textContent).toContain('<img src=x onerror=alert(1)>');
  });

  it('shows the first 200 changes of a group and the rest on request', async () => {
    const base = { spec: { routes: Array.from({ length: 300 }, (_, i) => ({ id: `r${i}`, p: 'a' })) } };
    const draft = { spec: { routes: Array.from({ length: 300 }, (_, i) => ({ id: `r${i}`, p: 'b' })) } };
    render(<ReviewDiff groups={groupsFor(base, draft)} />);
    const region = screen.getByRole('region', { name: 'Routes' });
    expect(within(region).getAllByRole('listitem')).toHaveLength(200);
    await userEvent.click(within(region).getByRole('button', { name: 'Show all 300 changes' }));
    expect(within(region).getAllByRole('listitem')).toHaveLength(300);
  });

  it('says there is nothing to show for no changes', () => {
    render(<ReviewDiff groups={[]} />);
    expect(screen.getByText('There are no changes.')).toBeInTheDocument();
  });
});
```

Create `apps/web-console/src/pages/managed/ValidationBadge.test.tsx`:

```tsx
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { SHA } from '../../test/fakeManagedApi';
import { ValidationBadge } from './ValidationBadge';

describe('ValidationBadge', () => {
  it('says the draft has not been validated for the running gateway when there is no result', () => {
    render(<ValidationBadge validation={null} sha={SHA} version={3} />);
    expect(screen.getByText('Not validated for the running gateway')).toBeInTheDocument();
  });

  it('says valid, with the short hash, the draft version and what the check does not cover', () => {
    render(<ValidationBadge validation={{ valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-21T10:00:00Z' }} sha={SHA} version={3} />);
    expect(screen.getByText('Valid')).toBeInTheDocument();
    expect(screen.getByText(SHA.slice(0, 12))).toBeInTheDocument();
    expect(screen.getByText(/Draft version 3/)).toBeInTheDocument();
    expect(screen.getByText(/does not see certificate, CA or plugin files on nodes/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy content hash' })).toBeInTheDocument();
  });

  it('lists the errors with their pointers as text', () => {
    render(
      <ValidationBadge
        validation={{ valid: false, validation_scope: 'static', errors: [{ code: 'bad_value', pointer: '/spec/routes/0', message: '<b>no</b>' }], checked_at: 't' }}
        sha={SHA}
        version={3}
      />,
    );
    expect(screen.getByText('1 error')).toBeInTheDocument();
    expect(screen.getByText('/spec/routes/0')).toBeInTheDocument();
    expect(screen.getByText('<b>no</b>')).toBeInTheDocument();
  });
});
```

Create `apps/web-console/src/pages/managed/ReviewTab.test.tsx`:

```tsx
import { act, cleanup, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { loadExampleConfig } from '../../draft/example';
import type { ManagedApi } from '../../managed/ManagedApi';
import type { ManagedRole } from '../../managed/types';
import { draftRead, fakeManagedApi, node, nodesResponse, revision, setSummary, SHA, validationRead } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const BASE = loadExampleConfig();
const EDITED = (() => {
  const doc = structuredClone(BASE);
  doc.spec.routes[0]!.hostnames = ['new.example'];
  return doc;
})();
const PATH = '/sets/payments/configuration/review';

function reviewApi(role: ManagedRole, over: Partial<ManagedApi> = {}, state = { validated: true, generation: 5 }) {
  return fakeManagedApi(
    {
      getSet: async () => setSummary({ generation: state.generation }),
      getDraft: async () => draftRead({ version: 3, document: EDITED, content_sha256: SHA, validation: state.validated ? { valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-21T10:00:00Z' } : null }),
      getRevision: async (_s, g) => ({ ...revision(g, { content_sha256: 'cd'.repeat(32) }), document: BASE }),
      validateDraft: async () => {
        state.validated = true;
        return validationRead({ content_sha256: SHA });
      },
      listNodes: async () => nodesResponse([node('a', { canary: true }), node('b')]),
      ...over,
    },
    role,
  );
}

afterEach(() => vi.useRealTimers());

describe('Review & publish', () => {
  it('shows a publisher the diff, the validation of this content and the effect, and a Publish button that works', async () => {
    renderManaged(PATH, reviewApi('publisher'));
    const routes = await screen.findByRole('region', { name: 'Routes' });
    expect(within(routes).getByText('/spec/routes/0/hostnames/0')).toBeInTheDocument();
    expect(await screen.findByText('Valid')).toBeInTheDocument();
    expect(screen.getByText(SHA.slice(0, 12))).toBeInTheDocument();
    expect(screen.getByText('This publishes generation 6. 1 canary node gets it first and stays connected for 600 seconds before every other node gets it.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish this draft' })).not.toHaveAttribute('aria-disabled');
  });

  it('publishes through the dialog and shows the result card with the new generation, then goes back to the review', async () => {
    const api = reviewApi('publisher', {
      publish: async () => ({ ...revision(6, { content_sha256: SHA, published_by: 'user-1' }), rollout: { id: 'r6', mode: 'canary', state: 'canary', cohort_size: 1, soak_seconds: 600 } }),
    });
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Publish this draft' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Publish generation 6' });
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Publish' })).toBeEnabled());
    await user.click(within(dialog).getByRole('button', { name: 'Publish' }));
    expect(await screen.findByRole('heading', { name: 'Published as generation 6' })).toBeInTheDocument();
    expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5 });
    expect(screen.getByText('Waiting for the control plane to report generation 6.')).toBeInTheDocument();
    // The sets are read again so that the generation in every other page moves on at once.
    await waitFor(() => expect(api.listSets.mock.calls.length).toBeGreaterThan(1));
  });

  it('gives an editor the diff and the reason Publish is not for them', async () => {
    renderManaged(PATH, reviewApi('editor'));
    await screen.findByRole('region', { name: 'Routes' });
    const button = screen.getByRole('button', { name: 'Publish this draft' });
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');
  });

  it('tells a viewer the draft is not theirs, and reads nothing of it', async () => {
    const api = reviewApi('viewer');
    renderManaged(PATH, api);
    expect(await screen.findByText('The draft is for editors. Requires editor role. Your role on this set: viewer.')).toBeInTheDocument();
    expect(api.getDraft).not.toHaveBeenCalled();
  });

  it('disables Publish with "validate first" until the validation is for this content, then enables it after Validate', async () => {
    const state = { validated: false, generation: 5 };
    const { user } = renderManaged(PATH, reviewApi('publisher', {}, state));
    const button = await screen.findByRole('button', { name: 'Publish this draft' });
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveAccessibleDescription('This draft has not been validated by the control plane yet. Validate it first.');
    expect(screen.getByText('Not validated for the running gateway')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Validate' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Publish this draft' })).not.toHaveAttribute('aria-disabled'));
    expect(screen.getByText('Valid')).toBeInTheDocument();
  });

  it('says there is nothing to publish when the draft equals the current revision', async () => {
    const api = reviewApi('publisher', { getRevision: async (_s, g) => ({ ...revision(g, { content_sha256: SHA }), document: EDITED }) });
    renderManaged(PATH, api);
    expect(await screen.findByText('The draft equals generation 5. There is nothing to publish.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText('There are no changes.')).toBeInTheDocument();
  });

  it('shows a set that was never published as additions, with the "every node at once" effect', async () => {
    const api = reviewApi('publisher', {
      getSet: async () => setSummary({ generation: 0 }),
      listSets: async () => ({ items: [setSummary({ generation: 0 })] }),
      listNodes: async () => nodesResponse([node('a')]),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText('This is the first revision of this deployment set: everything in the draft is new.')).toBeInTheDocument();
    expect(screen.getByText('No canary node is registered: this goes to every node at once.')).toBeInTheDocument();
    expect(api.getRevision).not.toHaveBeenCalled();
  });

  it('says it could not read the draft, with a retry, instead of an empty review', async () => {
    renderManaged(PATH, reviewApi('publisher', { getPolicy: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 't', {})) }));
    expect(await screen.findByText('The control plane is not reachable.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('blocks Publish when another publisher has published since the review was read, and offers a refresh', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const state = { validated: true, generation: 5 };
    renderManaged(PATH, reviewApi('publisher', {}, state));
    await screen.findByRole('region', { name: 'Routes' });
    state.generation = 6;
    await act(async () => void (await vi.advanceTimersByTimeAsync(11_000)));
    expect(await screen.findByText('A newer revision (generation 6) was published. Refresh the review, then publish again.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
    cleanup();
  });
});
```

Add to `configuration.test.tsx`: replace the test `makes no call to the control plane for the Review tab` with:

```tsx
  it('reads the draft, the revision, the policy and the nodes once for the Review tab, and no list of revisions', async () => {
    const api = fakeManagedApi({}, 'publisher');
    renderManaged('/sets/payments/configuration/review', api);
    await screen.findByRole('tab', { name: 'Review & publish', selected: true });
    await waitFor(() => expect(api.getDraft).toHaveBeenCalled());
    expect(api.listRevisions).not.toHaveBeenCalled();
  });
```

(`waitFor` is imported there already; if not, add it to the existing `@testing-library/react` import.)

- [ ] **Step 2: Run the tests and watch them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/pages/managed/ReviewDiff.test.tsx src/pages/managed/ValidationBadge.test.tsx src/pages/managed/ReviewTab.test.tsx src/pages/managed/configuration.test.tsx 2>&1 | tail -8`
Expected: `ReviewDiff` and `ValidationBadge` do not exist; the Review tab still shows its read-only text.

- [ ] **Step 3: Copy**

Add to `publishStrings` (and delete `config.reviewIntro` and `shell.publishUnavailable` from `managed.ts`: nothing uses them any more):

```ts
  reviewPage: {
    needsEditor: (reason: string) => `The draft is for editors. ${reason}`,
    firstRevision: 'This is the first revision of this deployment set: everything in the draft is new.',
    changesTitle: (generation: number | null) => (generation === null ? 'Changes' : `Changes since generation ${generation}`),
    savedNote: 'The review shows the saved draft. Changes that are still waiting to be saved are not in it.',
    validate: 'Validate',
    refresh: 'Refresh the review',
    publish: 'Publish this draft',
    moved: (generation: number) => `A newer revision (generation ${generation}) exists.`,
    sizeNote: 'This configuration is large. The comparison may take a moment.',
    nothing: 'Nothing to publish',
  },
  diff: {
    groups: { listener: 'Listeners', route: 'Routes', upstream: 'Upstreams', policy: 'Policies', plugin: 'Plugins', setting: 'Other settings' },
    ops: { add: 'Added', remove: 'Removed', replace: 'Changed' },
    before: 'Before',
    after: 'After',
    showAll: (count: number) => `Show all ${count} changes`,
    none: 'There are no changes.',
  },
  validation: {
    none: 'Not validated for the running gateway',
    valid: 'Valid',
    errors: (count: number) => `${count} ${count === 1 ? 'error' : 'errors'}`,
    scope: "Static check by the control plane's gatewayd. It does not see certificate, CA or plugin files on nodes; a node can still refuse it.",
    draftVersion: (version: number) => `Draft version ${version}`,
    content: 'Content',
    copyHash: 'content hash',
    checkedAt: 'Checked',
  },
```

`CopyValue`'s `label` becomes the button's accessible name through `managedStrings.common.copy(label)`; the test expects `Copy content hash`, which is what `copy('content hash')` produces if that function is `(label) => \`Copy ${label}\``; check `common.copy` in `managed.ts` and adjust the test's expected name to its exact text if it differs.

- [ ] **Step 4: The components**

Create `apps/web-console/src/pages/managed/ValidationBadge.tsx`:

```tsx
import { CircleCheck, TriangleAlert } from 'lucide-react';
import { publishStrings } from '../../i18n/managedPublish';
import { CopyValue } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import type { DraftValidation } from '../../managed/types';
import { Badge } from '../../ui/Badge';
import { Time } from './Time';
import styles from '../../managed/Managed.module.css';

const t = publishStrings.validation;

/**
 * The control plane's validation of exactly this content, with the short hash that proves which content that is
 * (spec §9). `validation` comes from `GET draft`, which the control plane answers for the stored content and the running
 * `gatewayd`, so a result for other content, or for an older `gatewayd`, simply is not there.
 */
export function ValidationBadge({ validation, sha, version }: { validation: DraftValidation | null; sha: string | null; version: number }) {
  return (
    <div className={styles.stack} role="status" aria-live="polite">
      <p>
        {validation === null ? (
          <Badge tone="warning">{t.none}</Badge>
        ) : validation.valid ? (
          <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
            {t.valid}
          </Badge>
        ) : (
          <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
            {t.errors(validation.errors.length)}
          </Badge>
        )}
      </p>
      {sha && (
        <p className={styles.muted}>
          {t.content}: <CopyValue value={sha} shown={sha.slice(0, 12)} label={t.copyHash} /> · {t.draftVersion(version)}
          {validation && (
            <>
              {' · '}
              {t.checkedAt} <Time value={validation.checked_at} />
            </>
          )}
        </p>
      )}
      {validation && <p className={styles.muted}>{t.scope}</p>}
      {validation && !validation.valid && (
        <ul>
          {validation.errors.slice(0, 20).map((error, index) => (
            <li key={`${index}-${error.pointer}-${error.code}`}>
              <code>
                <UntrustedText value={error.pointer || '/'} />
              </code>{' '}
              <UntrustedText value={error.message} /> (<UntrustedText value={error.code} />)
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
```

Create `apps/web-console/src/pages/managed/ReviewDiff.tsx`:

```tsx
import { useId, useState } from 'react';
import { publishStrings } from '../../i18n/managedPublish';
import type { ChangeGroup, ViewChange } from '../../managed/pointerDiff';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import styles from '../../managed/Managed.module.css';

const t = publishStrings.diff;
/** The page builds this many changes of a group at first; a document with thousands of changes opens at once (R13). */
export const FIRST_CHANGES = 200;

/** A value as it is shown: JSON text, so a string is quoted and an object is one line. Cleaned and cut by `UntrustedText`. */
const show = (value: unknown) => JSON.stringify(value) ?? '';

function Change({ change }: { change: ViewChange }) {
  return (
    <li className={styles.change}>
      <p>
        <strong>{t.ops[change.op]}</strong> <UntrustedText value={change.label} /> <code>{change.pointer || '/'}</code>
      </p>
      {'before' in change && (
        <p className={styles.muted}>
          {t.before}: <UntrustedText value={show(change.before)} code />
        </p>
      )}
      {'after' in change && (
        <p className={styles.muted}>
          {t.after}: <UntrustedText value={show(change.after)} code />
        </p>
      )}
    </li>
  );
}

function Group({ group, changes }: { group: ChangeGroup; changes: ViewChange[] }) {
  const [all, setAll] = useState(false);
  const id = useId();
  const shown = all ? changes : changes.slice(0, FIRST_CHANGES);
  return (
    <section aria-labelledby={id} className={styles.stack}>
      <h3 id={id}>{t.groups[group]}</h3>
      <ul className={styles.diffList}>
        {shown.map((change, index) => (
          <Change key={`${index}-${change.pointer}`} change={change} />
        ))}
      </ul>
      {!all && changes.length > FIRST_CHANGES && (
        <Button variant="secondary" onPress={() => setAll(true)}>
          {t.showAll(changes.length)}
        </Button>
      )}
    </section>
  );
}

/** The changes of a review, by group (routes, upstreams, policies, other), before and after per pointer. Values are already masked. */
export function ReviewDiff({ groups }: { groups: { group: ChangeGroup; changes: ViewChange[] }[] }) {
  if (groups.length === 0) return <p>{t.none}</p>;
  return (
    <>
      {groups.map(({ group, changes }) => (
        <Group key={group} group={group} changes={changes} />
      ))}
    </>
  );
}
```

`<section aria-labelledby>` has the implicit role `region` when it has an accessible name, which is what the tests query.

Append to `Managed.module.css`:

```css
.diffList {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: var(--space-3);
}

.change {
  padding: var(--space-3);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-control);
  overflow-wrap: anywhere;
}
```

Replace `apps/web-console/src/pages/managed/ReviewTab.tsx` with:

```tsx
import { useMemo, useState } from 'react';
import type { GatewayConfig } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { publishStrings } from '../../i18n/managedPublish';
import { useLocalSync } from '../../local/LocalSync';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { describeChanges, documentBytes, EMPTY_BASE, groupChanges, maskChange, pointerDiff, SIZE_NOTE_BYTES } from '../../managed/pointerDiff';
import { publishGate } from '../../managed/publishGate';
import { allowed } from '../../managed/roles';
import type { PublishedRevision } from '../../managed/types';
import { ProblemCard, Skeleton, StaleBanner } from '../../managed/ui';
import { useLiveSet } from '../../managed/useLiveSet';
import { publishEffect, useReviewData } from '../../managed/useReviewData';
import { managedStrings } from '../../i18n/managed';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import { PublishDialog } from './PublishDialog';
import { PublishResult } from './PublishResult';
import { ReviewDiff } from './ReviewDiff';
import { ValidationBadge } from './ValidationBadge';

const t = publishStrings.reviewPage;

/** Review & publish (spec §9). The draft is an editor's: below that the tab says so and reads nothing of it. */
export function ReviewTab() {
  const { session } = useManagedSet();
  if (!allowed(session.role, 'readDraft')) {
    return (
      <section className={card.card}>
        <p>{t.needsEditor(managedStrings.roles.requires('editor', session.role ?? 'none'))}</p>
      </section>
    );
  }
  return <Review />;
}

function Review() {
  const { session, set } = useManagedSet();
  const { dispatch } = useDraft();
  const local = useLocalSync();
  const { set: live } = useLiveSet(session.api, set);
  const review = useReviewData(session.api, set.id);
  const [dialog, setDialog] = useState<{ sha: string } | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [published, setPublished] = useState<PublishedRevision | null>(null);

  const data = review.data;
  const saveStatus = local?.saveStatus ?? 'saved';
  const gate = publishGate({ role: session.role, review: data, saveStatus, stale: review.stale, liveGeneration: live.generation, publishing: dialog !== null });

  const diff = useMemo(() => {
    if (!data || data.draft.document === null) return null;
    const base = data.revision ? data.revision.document : EMPTY_BASE;
    const changes = pointerDiff(base, data.draft.document);
    return { changes, groups: groupChanges(describeChanges(changes.map(maskChange), base, data.draft.document)), large: documentBytes(data.draft.document) > SIZE_NOTE_BYTES };
  }, [data]);
  const counts = useMemo(() => {
    const count = { add: 0, remove: 0, replace: 0 };
    for (const change of diff?.changes ?? []) count[change.op] += 1;
    return count;
  }, [diff]);

  const reread = async () => {
    setRefreshing(true);
    try {
      await review.refresh();
    } finally {
      setRefreshing(false);
    }
  };
  const validate = async () => {
    await local?.validate();
    await reread();
  };
  const openDialog = () => {
    if (!data?.draft.content_sha256) return;
    setDialog({ sha: data.draft.content_sha256 });
    void reread();
  };
  const onPublished = (revision: PublishedRevision) => {
    setDialog(null);
    setPublished(revision);
    // What was published is now what Reset returns to, and every list of sets and generations reads again.
    if (data?.draft.document) dispatch({ type: 'rebase', base: data.draft.document as GatewayConfig });
    void session.refreshAccess();
  };

  if (published) {
    return (
      <PublishResult
        revision={published}
        onDone={() => {
          setPublished(null);
          void reread();
        }}
      />
    );
  }
  if (!data) {
    return review.error !== null ? <ProblemCard error={review.error} onRetry={() => void review.refresh()} /> : <Skeleton label={publishStrings.loading.draft} />;
  }
  const moved = live.generation > data.set.generation;
  return (
    <>
      <StaleBanner stale={review.stale} />
      {moved && (
        <div role="status" className={styles.banner}>
          <span>{t.moved(live.generation)}</span>
          <Button variant="secondary" onPress={() => void reread()}>
            {t.refresh}
          </Button>
        </div>
      )}
      <section className={`${card.card} ${styles.stack}`} aria-label={t.changesTitle(data.revision?.generation ?? null)}>
        <h2 className={card.cardTitle}>{t.changesTitle(data.revision?.generation ?? null)}</h2>
        {data.revision === null && <p>{t.firstRevision}</p>}
        {diff?.large && <p role="note">{t.sizeNote}</p>}
        {saveStatus !== 'saved' && <p className={styles.muted}>{t.savedNote}</p>}
        {gate.reason === 'no_changes' && <p>{t.nothing}</p>}
        {diff && <ReviewDiff groups={diff.groups} />}
      </section>
      <section className={`${card.card} ${styles.stack}`}>
        <ValidationBadge validation={data.draft.validation} sha={data.draft.content_sha256} version={data.draft.version} />
        <div className={styles.actions}>
          <Button variant="secondary" isDisabled={local?.validation.state === 'running'} onPress={() => void validate()}>
            {t.validate}
          </Button>
          <Button variant="quiet" onPress={() => void reread()}>
            {t.refresh}
          </Button>
        </div>
      </section>
      <section className={`${card.card} ${styles.stack}`}>
        <p>{publishEffect(data)}</p>
        {gate.canPublish ? (
          <Button variant="primary" onPress={openDialog}>
            {t.publish}
          </Button>
        ) : (
          <DisabledWithReason variant="primary" reason={gate.text ?? ''}>
            {t.publish}
          </DisabledWithReason>
        )}
      </section>
      <PublishDialog
        isOpen={dialog !== null}
        review={data}
        reviewedSha={dialog?.sha ?? ''}
        changes={counts}
        refreshing={refreshing}
        onClose={() => setDialog(null)}
        onPublished={onPublished}
        onReviewAgain={() => {
          setDialog(null);
          void reread();
        }}
      />
    </>
  );
}
```

The sentence that says what publishing will do is shown on the page and again in the dialog, so it comes from one function. Append to `apps/web-console/src/managed/useReviewData.ts` (with `import { publishStrings } from '../i18n/managedPublish';` at the top):

```ts
/** What publishing will do, in plain words (spec §9): which nodes get it first, or that every node gets it at once. */
export function publishEffect(review: ReviewSnapshot): string {
  const t = publishStrings.publish;
  const generation = review.set.generation + 1;
  if (review.canary.kind === 'unknown') return t.effectUnknown(generation);
  return review.canary.count === 0 ? t.effectNone : t.effectCanary(generation, review.canary.count, review.policy.canary_soak_seconds);
}
```

and in `PublishDialog.tsx` replace the inline `const effect = …` expression by `const effect = review ? publishEffect(review) : '';` (import `publishEffect` from `../../managed/useReviewData`).

- [ ] **Step 5: Run the tests, type check, lint**

Run: `cd apps/web-console && pnpm exec vitest run src/pages/managed src/managed 2>&1 | tail -8 && pnpm typecheck && pnpm exec eslint src`
Expected: all pass. The `configuration.test.tsx` case "gives a role below publisher the reason on the publish button" still passes: the header's Publish button carries the reason and the page says the draft is for editors.

- [ ] **Step 6: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): review the draft against the current revision and publish it from the managed console"
```

---

### Task 14: Use a revision as the draft, and compare a revision with the draft

Spec §8 (Revisions tab actions for editors) and §9. Until now the Revisions tab only lists. An editor can now start the draft from any earlier revision, and read what the draft would change against it before deciding. Nothing here publishes anything and nothing here adds a server route: using a revision as the draft is an ordinary edit of the draft (`replace`), saved by the same autosave and the same `If-Match` as every other edit, so the sync state never disagrees with the screen.

**Files:**
- Create: `apps/web-console/src/pages/managed/UseAsDraftButton.tsx`, `apps/web-console/src/pages/managed/UseAsDraftButton.test.tsx`, `apps/web-console/src/pages/managed/CompareWithDraft.tsx`, `apps/web-console/src/pages/managed/RevisionViewerPage.compare.test.tsx`
- Modify: `apps/web-console/src/pages/managed/RevisionsTab.tsx`, `apps/web-console/src/pages/managed/RevisionViewerPage.tsx`, `apps/web-console/src/i18n/managedPublish.ts`

**Interfaces:**
- Consumes: `useDraft` (`draft`, `dirty`, `dispatch`), `useLocalSync` (`saveStatus`), `editableConfig` (Task 7), `ReviewDiff`, `pointerDiff`, `describeChanges`, `groupChanges`, `maskChange`, `documentBytes`, `SIZE_NOTE_BYTES` (Tasks 6 and 13), `allowed` from `managed/roles.ts`, `describeProblem`, `ProblemCardBody`.
- Produces: `UseAsDraftButton({ generation, onReplaced })`, `ReplacedNote({ generation })`, `CompareWithDraft({ generation, document })`, `publishStrings.revisions`.

Two decisions that are easy to get wrong:

- The button does not call `flush()` after `dispatch`. `LocalSyncProvider` keeps the latest draft JSON in a ref that an effect updates after the render, so a `flush()` in the same tick would save the old draft. The autosave (800 ms) saves the new one, and the note under the table follows `saveStatus` until it says "saved".
- The warning in the dialog depends on `dirty`: the draft differs from the current revision (the base the boundary mounted, rebased after a publish). A draft that equals the current revision loses nothing when replaced.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/UseAsDraftButton.test.tsx`:

```tsx
import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { loadExampleConfig } from '../../draft/example';
import type { ManagedApi } from '../../managed/ManagedApi';
import { draftRead, fakeManagedApi, revision, SET_ID } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const example = loadExampleConfig();
const withHost = (host: string) => {
  const config = structuredClone(example);
  config.spec.routes[0]!.hostnames = [host];
  return config;
};
const OLDER = withHost('older.example');

/** Generation 5 is the current revision (what the boundary mounts as the base); every other generation is OLDER. */
function mount(over: Partial<ManagedApi> = {}, role: 'viewer' | 'editor' = 'editor', draft = example) {
  const api = fakeManagedApi(
    {
      getDraft: async () => draftRead({ document: draft }),
      getRevision: async (_set, generation) => ({ ...revision(generation), document: generation === 5 ? example : OLDER }),
      ...over,
    },
    role,
  );
  return { api, ...renderManaged('/sets/payments/configuration/revisions', api) };
}

const useButton = (generation: number) => screen.findByRole('button', { name: `Use generation ${generation} as the draft` });

describe('Revisions tab: use as draft', () => {
  it('gives an editor the action on every row, and a viewer a sentence that says why there is none', async () => {
    const view = mount({}, 'editor');
    expect(await useButton(5)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Use generation 4 as the draft' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Actions' })).toBeInTheDocument();
    view.unmount();
    mount({}, 'viewer');
    await screen.findByRole('table');
    expect(screen.queryByRole('button', { name: /as the draft/ })).toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'Actions' })).toBeNull();
    expect(screen.getByText('Using a revision as the draft needs the editor role on this set.')).toBeInTheDocument();
  });

  it('says nothing is lost when the draft already matches the current revision', async () => {
    const { user } = mount();
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog', { name: 'Use generation 4 as the draft?' });
    expect(within(dialog).getByText(/nothing of yours is lost/)).toBeInTheDocument();
  });

  it('warns that unpublished changes in the draft are replaced and cannot be brought back', async () => {
    const { user } = mount({}, 'editor', withHost('edited.example'));
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByText(/changes that are not published/)).toBeInTheDocument();
    expect(within(dialog).queryByText(/nothing of yours is lost/)).toBeNull();
  });

  it('replaces the draft with the revision, saves it through the normal autosave and says when it is saved', async () => {
    const { api, user } = mount();
    await user.click(await useButton(4));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Replace the draft' }));
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 4);
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1), { timeout: 4000 });
    // csrf token, set, the revision's document, and the draft version the page read (3): the same If-Match as every edit.
    expect(api.putDraft).toHaveBeenCalledWith(expect.any(String), SET_ID, OLDER, 3);
    expect(await screen.findByText('The draft now holds the content of generation 4 and is saved.', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(screen.queryByRole('alertdialog')).toBeNull();
  }, 15_000);

  it('leaves the draft alone when the person cancels', async () => {
    const { api, user } = mount();
    await user.click(await useButton(4));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(api.putDraft).not.toHaveBeenCalled();
    expect(api.getRevision).not.toHaveBeenCalledWith(SET_ID, 4);
  });

  it('does not replace the draft with a document the editors cannot open, and says so', async () => {
    const { api, user } = mount({ getRevision: async (_set, generation) => ({ ...revision(generation), document: generation === 5 ? example : { version: 1 } }) });
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: 'Replace the draft' }));
    expect(await within(dialog).findByText('The document of this revision cannot be opened in the editors, so it cannot become the draft.')).toBeInTheDocument();
    expect(api.putDraft).not.toHaveBeenCalled();
  });

  it('shows the problem and keeps the draft when the revision cannot be read', async () => {
    const { api, user } = mount({
      getRevision: async (_set, generation) => {
        if (generation === 4) throw new ApiError(503, 'database_unavailable', 'x', {});
        return { ...revision(generation), document: example };
      },
    });
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: 'Replace the draft' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('database_unavailable');
    expect(api.putDraft).not.toHaveBeenCalled();
  });
});
```

Create `apps/web-console/src/pages/managed/RevisionViewerPage.compare.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { draftRead, fakeManagedApi, revision } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const example = loadExampleConfig();
const withHost = (host: string) => {
  const config = structuredClone(example);
  config.spec.routes[0]!.hostnames = [host];
  return config;
};

const open = (role: 'viewer' | 'editor', draft = withHost('newer.example')) =>
  renderManaged(
    '/sets/payments/configuration/revisions/4',
    fakeManagedApi(
      {
        getDraft: async () => draftRead({ document: draft }),
        getRevision: async (_set, generation) => ({ ...revision(generation), document: generation === 5 ? example : withHost('older.example') }),
      },
      role,
    ),
  );

describe('Revision page: compare with the draft', () => {
  it('lets an editor read what the draft changes compared with this revision, masked and grouped like the review', async () => {
    const { user } = open('editor');
    await user.click(await screen.findByRole('button', { name: 'Compare with the draft' }));
    const routes = await screen.findByRole('region', { name: 'Routes' });
    expect(within(routes).getByText('/spec/routes/0/hostnames/0')).toBeInTheDocument();
    expect(within(routes).getByText('"older.example"')).toBeInTheDocument();
    expect(within(routes).getByText('"newer.example"')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Hide the comparison' }));
    expect(screen.queryByRole('region', { name: 'Routes' })).toBeNull();
  });

  it('says there is nothing to show when the draft has this revision as its content', async () => {
    const { user } = open('editor', withHost('older.example'));
    await user.click(await screen.findByRole('button', { name: 'Compare with the draft' }));
    expect(await screen.findByText('There are no changes.')).toBeInTheDocument();
  });

  it('offers a viewer neither the comparison nor the action', async () => {
    open('viewer');
    await screen.findByRole('heading', { name: 'Revision 4' });
    expect(screen.queryByRole('button', { name: 'Compare with the draft' })).toBeNull();
    expect(screen.queryByRole('button', { name: /as the draft/ })).toBeNull();
  });

  it('offers the editor the same replace action on the page of a revision', async () => {
    open('editor');
    expect(await screen.findByRole('button', { name: 'Use generation 4 as the draft' })).toBeInTheDocument();
  });
});
```

- [ ] **Step 2: Run the tests to see them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/pages/managed/UseAsDraftButton.test.tsx src/pages/managed/RevisionViewerPage.compare.test.tsx 2>&1 | tail -15`
Expected: every test fails (no such button, no `Actions` column).

- [ ] **Step 3: Copy**

Add to `publishStrings` in `apps/web-console/src/i18n/managedPublish.ts`:

```ts
  revisions: {
    actions: 'Actions',
    useAsDraft: 'Use as draft',
    useAsDraftOf: (generation: string) => `Use generation ${generation} as the draft`,
    needsEditor: 'Using a revision as the draft needs the editor role on this set.',
    dialogTitle: (generation: string) => `Use generation ${generation} as the draft?`,
    bodyClean: 'The draft already matches the current revision, so nothing of yours is lost. After the draft is replaced you can review it and publish it as a new revision.',
    bodyDirty: 'The draft has changes that are not published. They are replaced by the content of this revision and cannot be brought back from the console.',
    confirm: 'Replace the draft',
    cancel: 'Cancel',
    reading: 'Reading the revision…',
    notEditable: 'The document of this revision cannot be opened in the editors, so it cannot become the draft.',
    replacedSaved: (generation: string) => `The draft now holds the content of generation ${generation} and is saved.`,
    replacedSaving: (generation: string) => `The draft now holds the content of generation ${generation}. It is being saved.`,
    replacedUnsaved: (generation: string) => `The draft now holds the content of generation ${generation} in this browser, but it is not saved yet. See the notice at the top of the page.`,
    compare: 'Compare with the draft',
    compareHide: 'Hide the comparison',
    compareTitle: (generation: string) => `Draft compared with generation ${generation}`,
    compareIntro: (generation: string) => `What the draft has that generation ${generation} does not, and the reverse. This is the draft in this browser, including edits that are not saved yet.`,
  },
```

- [ ] **Step 4: The button, its dialog and the note**

Create `apps/web-console/src/pages/managed/UseAsDraftButton.tsx`:

```tsx
import { useRef, useState } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { useDraft } from '../../draft/DraftProvider';
import { publishStrings } from '../../i18n/managedPublish';
import { useLocalSync } from '../../local/LocalSync';
import { useManagedSet } from '../../managed/ManagedContext';
import { editableConfig } from '../../managed/managedDraftApi';
import { describeProblem } from '../../managed/managedErrors';
import { ProblemCardBody } from '../../managed/ui';
import { cleanShort } from '../../managed/untrusted';
import styles from '../../managed/Managed.module.css';
import { Button } from '../../ui/Button';
import dialog from '../../ui/ConfirmDialog.module.css';

const t = publishStrings.revisions;

type Phase = { name: 'confirm' } | { name: 'reading' } | { name: 'not_editable' } | { name: 'failed'; error: unknown };

/**
 * "Use as draft" on one revision. Only rendered for an editor, so `useDraft()` is always inside the draft provider.
 * The revision is read when the person confirms, not before: opening the dialog costs nothing.
 */
export function UseAsDraftButton({ generation, onReplaced }: { generation: number; onReplaced: (generation: number) => void }) {
  const { session, set } = useManagedSet();
  const { dirty, dispatch } = useDraft();
  const [open, setOpen] = useState(false);
  const [phase, setPhase] = useState<Phase>({ name: 'confirm' });
  // A read that was cancelled (or replaced by a newer press) must not touch the draft when it answers.
  const attempt = useRef(0);
  const label = cleanShort(String(generation), 20);
  const reading = phase.name === 'reading';

  const close = () => {
    attempt.current += 1;
    setOpen(false);
  };
  const show = () => {
    setPhase({ name: 'confirm' });
    setOpen(true);
  };
  const confirm = async () => {
    const mine = ++attempt.current;
    setPhase({ name: 'reading' });
    try {
      const revision = await session.api.getRevision(set.id, generation);
      if (attempt.current !== mine) return;
      const config = editableConfig(revision.document);
      if (!config) {
        setPhase({ name: 'not_editable' });
        return;
      }
      dispatch({ type: 'replace', draft: config });
      setOpen(false);
      onReplaced(generation);
    } catch (error) {
      if (attempt.current === mine) setPhase({ name: 'failed', error });
    }
  };

  return (
    <>
      <Button variant="secondary" aria-label={t.useAsDraftOf(label)} onPress={show}>
        {t.useAsDraft}
      </Button>
      <ModalOverlay isOpen={open} isDismissable onOpenChange={(next) => !next && close()} className={dialog.overlay}>
        <Modal className={dialog.modal}>
          <Dialog role="alertdialog" className={dialog.dialog}>
            <Heading slot="title" className={dialog.title}>
              {t.dialogTitle(label)}
            </Heading>
            <div className={styles.stack}>
              <p>{dirty ? t.bodyDirty : t.bodyClean}</p>
              <p role="status" aria-live="polite">
                {reading ? t.reading : ''}
              </p>
              {phase.name === 'not_editable' && <p role="alert">{t.notEditable}</p>}
              {phase.name === 'failed' && (
                <div role="alert" className={styles.problem}>
                  <ProblemCardBody problem={describeProblem(phase.error)} />
                </div>
              )}
            </div>
            <div className={dialog.actions}>
              <Button variant="secondary" onPress={close} autoFocus>
                {t.cancel}
              </Button>
              <Button variant={dirty ? 'danger' : 'primary'} isDisabled={reading} onPress={() => void confirm()}>
                {t.confirm}
              </Button>
            </div>
          </Dialog>
        </Modal>
      </ModalOverlay>
    </>
  );
}

/**
 * The always-present live region that says what happened to the draft after a replace, and follows the save until it is
 * saved (or failed). Empty (and visually hidden) until a revision was used.
 */
export function ReplacedNote({ generation }: { generation: number | null }) {
  const status = useLocalSync()?.saveStatus ?? 'saved';
  const label = generation === null ? '' : cleanShort(String(generation), 20);
  const text =
    generation === null ? '' : status === 'saved' ? t.replacedSaved(label) : status === 'pending' || status === 'saving' ? t.replacedSaving(label) : t.replacedUnsaved(label);
  return (
    <p role="status" aria-live="polite" className={generation === null ? 'visually-hidden' : undefined}>
      {text}
    </p>
  );
}
```

Create `apps/web-console/src/pages/managed/CompareWithDraft.tsx`:

```tsx
import { useMemo } from 'react';
import { useDraft } from '../../draft/DraftProvider';
import { publishStrings } from '../../i18n/managedPublish';
import { describeChanges, documentBytes, groupChanges, maskChange, pointerDiff, SIZE_NOTE_BYTES } from '../../managed/pointerDiff';
import { cleanShort } from '../../managed/untrusted';
import styles from '../../managed/Managed.module.css';
import { ReviewDiff } from './ReviewDiff';

const t = publishStrings.revisions;

/**
 * What the draft in this browser changes compared with one revision (base: the revision, target: the draft), grouped
 * and masked like the review. It reads no endpoint, so it works for edits that are not saved yet.
 */
export function CompareWithDraft({ generation, document }: { generation: number; document: unknown }) {
  const { draft } = useDraft();
  const label = cleanShort(String(generation), 20);
  const view = useMemo(() => {
    const changes = pointerDiff(document, draft);
    return { groups: groupChanges(describeChanges(changes.map(maskChange), document, draft)), large: documentBytes(draft) > SIZE_NOTE_BYTES };
  }, [document, draft]);
  return (
    <section className={styles.stack} aria-label={t.compareTitle(label)}>
      <h3>{t.compareTitle(label)}</h3>
      <p className={styles.muted}>{t.compareIntro(label)}</p>
      {view.large && <p className={styles.muted}>{publishStrings.reviewPage.sizeNote}</p>}
      <ReviewDiff groups={view.groups} />
    </section>
  );
}
```

- [ ] **Step 5: Wire the tab and the page**

In `apps/web-console/src/pages/managed/RevisionsTab.tsx`:

1. Replace the doc comment `Revisions, newest first (list only; the actions come with U3m-b and U3m-c).` with `Revisions, newest first. An editor can start the draft from a revision; rolling back is U3m-c.`
2. Add imports: `import { useState } from 'react';`, `import { publishStrings } from '../../i18n/managedPublish';`, `import { allowed } from '../../managed/roles';`, `import { ReplacedNote, UseAsDraftButton } from './UseAsDraftButton';`, and `const a = publishStrings.revisions;` after `const PAGE = 50;`.
3. In the component, after `const { session, set } = useManagedSet();` add:

```tsx
  const canUse = allowed(session.role, 'editDraft');
  const [replaced, setReplaced] = useState<number | null>(null);
```

4. After the toolbar `<div className={styles.row}>…</div>` add:

```tsx
      {canUse ? <ReplacedNote generation={replaced} /> : <p className={styles.muted}>{a.needsEditor}</p>}
```

5. In the table header add, after the `draft` column header: `{canUse && <th scope="col">{a.actions}</th>}` and in each row, after the draft version cell:

```tsx
                    {canUse && (
                      <td>
                        <UseAsDraftButton generation={revision.generation} onReplaced={setReplaced} />
                      </td>
                    )}
```

In `apps/web-console/src/pages/managed/RevisionViewerPage.tsx` add imports (`useState` next to `useMemo`; `publishStrings`; `allowed`; `CompareWithDraft`; `ReplacedNote`, `UseAsDraftButton`), then in the component:

```tsx
  const canUse = allowed(session.role, 'editDraft');
  const [compare, setCompare] = useState(false);
  const [replaced, setReplaced] = useState<number | null>(null);
```

(put these before the early `if (generation === null) return …`, hooks must not follow a return). After the `<dl className={view.facts}>…</dl>` add:

```tsx
          {canUse && (
            <>
              <div className={styles.row}>
                <UseAsDraftButton generation={generation} onReplaced={setReplaced} />
                <Button variant="secondary" onPress={() => setCompare((shown) => !shown)}>
                  {compare ? publishStrings.revisions.compareHide : publishStrings.revisions.compare}
                </Button>
              </div>
              <ReplacedNote generation={replaced} />
              {compare && <CompareWithDraft generation={generation} document={data.revision.document} />}
            </>
          )}
```

- [ ] **Step 6: Run the tests, type check, lint**

Run: `cd apps/web-console && pnpm exec vitest run src/pages/managed src/managed 2>&1 | tail -8 && pnpm typecheck && pnpm exec eslint src`
Expected: all pass. The U3m-a revision tests use a viewer, so they see no extra column and no extra buttons; if one of them uses an editor role and counts columns, change the count to include `Actions`.

- [ ] **Step 7: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): use a revision as the draft and compare it with the draft"
```

---

### Task 15: Create a deployment set from the console

Spec §21 (U3m-b row: "new deployment set"), §7 (global admin). The button on the list of deployment sets is a disabled "not available yet" today. A global admin gets a dialog that asks for a name, checks it the way the control plane does, creates the set and opens it. The control plane stays the authority on the name and on the role.

**Files:**
- Create: `apps/web-console/src/pages/managed/NewSetDialog.tsx`, `apps/web-console/src/pages/managed/NewSetDialog.test.tsx`
- Modify: `apps/web-console/src/pages/managed/DeploymentSetsPage.tsx`, `apps/web-console/src/pages/managed/DeploymentSetsPage.test.tsx`, `apps/web-console/src/i18n/managed.ts`, `apps/web-console/src/i18n/managedPublish.ts`

**Interfaces:**
- Consumes: `ManagedApi.createSet(csrfToken, name)` (Task 5), `session.csrfToken`, `session.assign`, `setHref` (`managed/safeUrl.ts`), `describeProblem`, `ProblemCardBody`.
- Produces: `NewSetDialog({ isOpen, onClose })`, `SET_NAME` (the name pattern), `publishStrings.newSet`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/NewSetDialog.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import type { ManagedApi } from '../../managed/ManagedApi';
import { fakeManagedApi, meWith, setSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

function mount(over: Partial<ManagedApi> = {}) {
  const assign = vi.fn();
  const api = fakeManagedApi({ getMe: async () => meWith('viewer', { global_role: 'admin' }), ...over });
  return { api, assign, ...renderManaged('/', api, assign) };
}

async function openDialog(user: ReturnType<typeof mount>['user']) {
  await user.click(await screen.findByRole('button', { name: 'New deployment set' }));
  return screen.findByRole('alertdialog', { name: 'New deployment set' });
}

describe('New deployment set', () => {
  it('keeps Create off until the name is one the control plane accepts, and says what a name looks like', async () => {
    const { user } = mount();
    const dialog = await openDialog(user);
    const create = within(dialog).getByRole('button', { name: 'Create' });
    const input = within(dialog).getByRole('textbox', { name: 'Name' });
    expect(create).toBeDisabled();
    expect(input).toHaveAccessibleDescription(/lowercase letters, digits and hyphens/i);
    await user.type(input, 'Bad Name');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(create).toBeDisabled();
    await user.clear(input);
    await user.type(input, 'edge-eu');
    expect(input).not.toHaveAttribute('aria-invalid', 'true');
    expect(create).toBeEnabled();
  });

  it('rejects a name that starts with a hyphen, a dot or a slash, and one longer than 63 characters', async () => {
    const { user } = mount();
    const dialog = await openDialog(user);
    const input = within(dialog).getByRole('textbox', { name: 'Name' });
    for (const name of ['-edge', '.', '..', 'a/b', 'a'.repeat(64)]) {
      await user.clear(input);
      await user.type(input, name);
      expect(within(dialog).getByRole('button', { name: 'Create' })).toBeDisabled();
    }
    await user.clear(input);
    await user.type(input, 'a'.repeat(63));
    expect(within(dialog).getByRole('button', { name: 'Create' })).toBeEnabled();
  });

  it('creates the set with the csrf token and opens it', async () => {
    const { api, assign, user } = mount({ createSet: async (_csrf, name) => setSummary({ name, generation: 0, draft_version: 0 }) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'edge-eu');
    await user.click(within(dialog).getByRole('button', { name: 'Create' }));
    expect(api.createSet).toHaveBeenCalledWith(expect.any(String), 'edge-eu');
    expect(assign).toHaveBeenCalledWith('/sets/edge-eu/');
    expect(await within(dialog).findByText('Created edge-eu. Opening it…')).toBeInTheDocument();
  });

  it('submits once, even when Enter is pressed twice', async () => {
    let finish: (set: ReturnType<typeof setSummary>) => void = () => undefined;
    const { api, user } = mount({ createSet: () => new Promise((resolve) => (finish = resolve)) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'edge-eu{Enter}{Enter}');
    expect(api.createSet).toHaveBeenCalledTimes(1);
    finish(setSummary({ name: 'edge-eu' }));
  });

  it('says plainly that the name is taken and keeps the dialog open for another name', async () => {
    const { assign, user } = mount({ createSet: async () => Promise.reject(new ApiError(409, 'deployment_set_exists', 'x', {})) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'payments');
    await user.click(within(dialog).getByRole('button', { name: 'Create' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('A deployment set with that name already exists.');
    expect(assign).not.toHaveBeenCalled();
    expect(within(dialog).getByRole('button', { name: 'Create' })).toBeEnabled();
  });

  it('says the set may exist when no answer came, and never retries by itself', async () => {
    const { api, user } = mount({ createSet: async () => Promise.reject(new NoAnswer()) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'edge-eu');
    await user.click(within(dialog).getByRole('button', { name: 'Create' }));
    expect(await within(dialog).findByText(/may have been created/)).toBeInTheDocument();
    expect(api.createSet).toHaveBeenCalledTimes(1);
  });

  it('closes with Cancel and starts empty the next time', async () => {
    const { user } = mount();
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'half');
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    const again = await openDialog(user);
    expect(within(again).getByRole('textbox', { name: 'Name' })).toHaveValue('');
  });
});
```

In `apps/web-console/src/pages/managed/DeploymentSetsPage.test.tsx` replace the last test (`disables New with the role it needs; for a global admin it says it is not available yet`) with:

```tsx
  it('disables New with the role it needs, and enables it for a global admin', async () => {
    const view = renderManaged('/', fakeManagedApi());
    const viewerButton = await screen.findByRole('button', { name: 'New deployment set' });
    expect(viewerButton).toHaveAttribute('aria-disabled', 'true');
    expect(viewerButton).toHaveAccessibleDescription('Requires the global admin role.');
    view.unmount();
    renderManaged('/', fakeManagedApi({ getMe: async () => meWith('viewer', { global_role: 'admin' }) }));
    const adminButton = await screen.findByRole('button', { name: 'New deployment set' });
    expect(adminButton).not.toHaveAttribute('aria-disabled', 'true');
    expect(adminButton).toBeEnabled();
  });
```

and change the create-first hint test to expect the new sentence:

```tsx
    expect(await screen.findByText('Create the first deployment set with the New deployment set button.')).toBeInTheDocument();
```

- [ ] **Step 2: Run the tests to see them fail**

Run: `cd apps/web-console && pnpm exec vitest run src/pages/managed/NewSetDialog.test.tsx src/pages/managed/DeploymentSetsPage.test.tsx 2>&1 | tail -15`
Expected: failures: the button stays disabled and no dialog opens; the hint test fails on the wording.

- [ ] **Step 3: Copy**

In `apps/web-console/src/i18n/managed.ts`, in `sets`: delete `newNotYet` and change `createFirst` to `'Create the first deployment set with the New deployment set button.'`.

Add to `publishStrings` in `managedPublish.ts`:

```ts
  newSet: {
    title: 'New deployment set',
    nameLabel: 'Name',
    nameHint: 'Lowercase letters, digits and hyphens, starting with a letter or a digit, up to 63 characters. The name is part of the address of the set and cannot be changed later.',
    create: 'Create',
    cancel: 'Cancel',
    creating: 'Creating the deployment set…',
    created: (name: string) => `Created ${name}. Opening it…`,
    maybeCreated: 'No answer came, so the deployment set may have been created. Look at the list before you try again.',
  },
```

- [ ] **Step 4: The dialog**


Create `apps/web-console/src/pages/managed/NewSetDialog.tsx`:

```tsx
import { useEffect, useId, useState, type FormEvent } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { ApiError } from '../../api/client';
import { publishStrings } from '../../i18n/managedPublish';
import { useRequiredManaged } from '../../managed/ManagedContext';
import { describeProblem } from '../../managed/managedErrors';
import { setHref } from '../../managed/safeUrl';
import { ProblemCardBody } from '../../managed/ui';
import { cleanShort } from '../../managed/untrusted';
import styles from '../../managed/Managed.module.css';
import { Button } from '../../ui/Button';
import dialog from '../../ui/ConfirmDialog.module.css';

const t = publishStrings.newSet;

/** The control plane's rule for a deployment set name (`SET_NAME_RE`); it stays the authority and checks again. */
export const SET_NAME = /^[a-z0-9][a-z0-9-]{0,62}$/;

type Phase = { kind: 'idle' } | { kind: 'creating' } | { kind: 'created'; name: string } | { kind: 'failed'; error: unknown };

/**
 * Creates a deployment set and opens it. The button that opens this is only enabled for a global admin; the control
 * plane checks the role and the name again. A create is never sent twice: it is not retried, and while one is on its way
 * (or has been answered with success) the form is closed to a second submit.
 */
export function NewSetDialog({ isOpen, onClose }: { isOpen: boolean; onClose: () => void }) {
  const session = useRequiredManaged();
  const [name, setName] = useState('');
  const [phase, setPhase] = useState<Phase>({ kind: 'idle' });
  const inputId = useId();
  const hintId = useId();
  useEffect(() => {
    if (isOpen) {
      setName('');
      setPhase({ kind: 'idle' });
    }
  }, [isOpen]);

  const valid = SET_NAME.test(name);
  const locked = phase.kind === 'creating' || phase.kind === 'created';

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!valid || locked) return;
    setPhase({ kind: 'creating' });
    try {
      const created = await session.api.createSet(session.csrfToken, name);
      setPhase({ kind: 'created', name: created.name });
      session.assign(setHref(created.name));
    } catch (error) {
      setPhase({ kind: 'failed', error });
    }
  };

  return (
    <ModalOverlay isOpen={isOpen} isDismissable={!locked} isKeyboardDismissDisabled={locked} onOpenChange={(open) => !open && !locked && onClose()} className={dialog.overlay}>
      <Modal className={dialog.modal}>
        <Dialog role="alertdialog" className={dialog.dialog}>
          <Heading slot="title" className={dialog.title}>
            {t.title}
          </Heading>
          <form onSubmit={(event) => void submit(event)} className={styles.stack} noValidate>
            <div className={styles.stack}>
              <label htmlFor={inputId}>{t.nameLabel}</label>
              <input
                id={inputId}
                type="text"
                value={name}
                autoFocus
                autoComplete="off"
                autoCapitalize="none"
                spellCheck={false}
                maxLength={200}
                aria-invalid={name !== '' && !valid ? true : undefined}
                aria-describedby={hintId}
                readOnly={locked}
                onChange={(event) => setName(event.target.value)}
              />
              <p id={hintId} className={styles.muted}>
                {t.nameHint}
              </p>
            </div>
            <p role="status" aria-live="polite">
              {phase.kind === 'creating' ? t.creating : phase.kind === 'created' ? t.created(cleanShort(phase.name, 63)) : ''}
            </p>
            {phase.kind === 'failed' && (
              <div role="alert" className={styles.problem}>
                <ProblemCardBody problem={describeProblem(phase.error)} />
                {!(phase.error instanceof ApiError) && <p>{t.maybeCreated}</p>}
              </div>
            )}
            <div className={dialog.actions}>
              <Button variant="secondary" onPress={onClose} isDisabled={locked}>
                {t.cancel}
              </Button>
              <Button variant="primary" type="submit" isDisabled={!valid || locked}>
                {t.create}
              </Button>
            </div>
          </form>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}
```

`maxLength={200}` only stops a paste of a huge string; the 63-character rule is the pattern, so a 64-character name is typed and shown as invalid, which is what the test expects.

- [ ] **Step 5: Turn the button on**

In `apps/web-console/src/pages/managed/DeploymentSetsPage.tsx`: add `import { Button } from '../../ui/Button';` and `import { NewSetDialog } from './NewSetDialog';`, add `const [creating, setCreating] = useState(false);` next to the other state, and replace the `newButton` constant with:

```tsx
  const newButton = session.isGlobalAdmin ? (
    <Button variant="primary" onPress={() => setCreating(true)}>
      {t.new}
    </Button>
  ) : (
    <DisabledWithReason variant="primary" reason={managedStrings.roles.requiresGlobalAdmin}>
      {t.new}
    </DisabledWithReason>
  );
```

and render the dialog after `<AnnouncementRegion messages={messages} />`:

```tsx
      <NewSetDialog isOpen={creating} onClose={() => setCreating(false)} />
```

If `Button` does not accept `type="submit"`, add it to `ui/Button.tsx`'s props (it forwards the React Aria `ButtonProps`, which include `type`); the type check in the next step shows it.

- [ ] **Step 6: Run the tests, type check, lint**

Run: `cd apps/web-console && pnpm exec vitest run src/pages/managed src/managed 2>&1 | tail -8 && pnpm typecheck && pnpm exec eslint src`
Expected: all pass. A new set opens at `/sets/<name>/`, where an editor-or-better sees the empty-draft page (Task 9) and starts from the example.

- [ ] **Step 7: Commit**

```bash
git add apps/web-console/src
git commit -m "feat(console): create a deployment set from the managed console"
```

---

### Task 16: A fake control plane that accepts writes, for the browser suite

Spec §21 (U3m-b: "real-stack and fake-stack scenarios"). The scripted fake in `apps/web-console/scripts/managed-fake-stack.py` answers GET only. The browser scenarios of Task 17 (edit, validate, canary publish with fake nodes, conflicts, an unknown outcome) need a control plane that keeps a draft, validates it, publishes it and lets a test make it misbehave in exactly one way at a time. This task builds it and tests it on its own, so a failing browser scenario is never a failing fake.

The fake follows the shapes and the order of checks of `gateway_control/publish.py` (`If-Match` generation, then draft version, then empty, then not validated, then no changes). It simplifies on purpose, and says where: its validator refuses a route whose id starts with `bad-` (the real `gatewayd` is in the real-stack suite), and a set with no canary node publishes straight to `promoted`.

**Files:**
- Modify: `apps/web-console/scripts/managed-fake-stack.py`, `apps/web-console/tests/e2e-managed-fake/helpers.ts`
- Create: `apps/web-console/scripts/test_managed_fake_stack.py`

**Interfaces:**
- Produces (Python): `EXAMPLE`, `sha_of(document)`, `with_host(document, host)`, `make_node(...)`, `editing_state()`, `apply_write(state, method, path, subject, raw, if_match)`, `advance(state, set_id)`, `other_saves(state, set_id)`, `other_publishes(state, set_id)`; new state keys `drafts`, `validations`, `write_faults`, `calls`.
- Produces (stack control): `POST /scenario {"name": "editing" | "advance" | "other_saves" | "other_publishes", "set": "<name>"}` and `GET /calls`.
- Produces (TypeScript): `stack.scenario(name, set?)`, `stack.calls()`, `stack.faults(list)`, `EXAMPLE_HOST`.
- The fault list (`write_faults`, each used once, matched on the method and the last path segment): `{"match": "POST publish", "mode": "reject", "status": 503, "body": {"code": "set_busy"}}` answers without applying; `"drop"` applies and then closes the connection without an answer (the unknown outcome); `"drop_uncommitted"` closes without applying; `{"mode": "delay", "seconds": 2}` applies and answers late.

- [ ] **Step 1: Write the failing test of the fake**

Create `apps/web-console/scripts/test_managed_fake_stack.py`:

```python
"""Tests of the scripted fake control plane (managed-fake-stack.py): what the browser scenarios rely on."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import threading
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent / "managed-fake-stack.py"
spec = importlib.util.spec_from_file_location("managed_fake_stack", SCRIPT)
assert spec is not None and spec.loader is not None
stack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stack)

PAYMENTS = stack.PAYMENTS


def token(subject: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"sub": subject}).encode()).decode().rstrip("=")
    return f"x.{payload}.y"


@pytest.fixture
def cp():
    stack.STATE.clear()
    stack.STATE.update(stack.default_state())
    stack.STATE.update(stack.editing_state())
    server = stack.Server(("127.0.0.1", 0), stack.ControlPlane)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    port = server.server_address[1]

    def call(method: str, path: str, user: str, body: object = None, headers: dict[str, str] | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        raw = None if body is None else json.dumps(body)
        sent = {"authorization": f"Bearer {token(user)}", "content-type": "application/json", **(headers or {})}
        connection.request(method, "/api/v1" + path, body=raw, headers=sent)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, (json.loads(data) if data else None), dict(response.getheaders())

    yield call
    server.shutdown()
    server.server_close()


DRAFT = f"/deployment-sets/{PAYMENTS}/draft"
VALIDATE = f"/deployment-sets/{PAYMENTS}/draft/validate"
PUBLISH = f"/deployment-sets/{PAYMENTS}/publish"


def edited(host: str) -> dict:
    return {"document": stack.with_host(stack.EXAMPLE, host)}


def test_the_draft_is_read_by_an_editor_and_not_by_a_viewer(cp):
    status, body, headers = cp("GET", DRAFT, "ed")
    assert status == 200 and body["version"] == 3 and body["document"] == stack.EXAMPLE
    assert headers["ETag"] == '"3"' and body["content_sha256"] == stack.sha_of(stack.EXAMPLE) and body["validation"] is None
    status, body, _ = cp("GET", DRAFT, "vera")
    assert status == 403 and body["code"] == "forbidden"


def test_saving_the_draft_needs_the_version_and_moves_it_on(cp):
    assert cp("PUT", DRAFT, "ed", edited("a.example"))[0] == 428
    status, body, _ = cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": "nonsense"})
    assert status == 400 and body["code"] == "if_match_invalid"
    status, body, headers = cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": '"3"'})
    assert status == 200 and body["version"] == 4 and headers["ETag"] == '"4"'
    assert body["content_sha256"] == stack.sha_of(stack.with_host(stack.EXAMPLE, "a.example"))
    status, body, headers = cp("PUT", DRAFT, "ed", edited("b.example"), {"If-Match": '"3"'})
    assert status == 412 and body["code"] == "version_conflict" and headers["ETag"] == '"4"'
    assert cp("PUT", DRAFT, "vera", edited("c.example"), {"If-Match": '"4"'})[0] == 403


def test_validate_then_publish_makes_the_next_generation_with_a_canary_rollout(cp):
    cp("PUT", DRAFT, "ed", edited("new.example"), {"If-Match": '"3"'})
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert status == 409 and body["code"] == "not_validated"
    status, body, _ = cp("POST", VALIDATE, "ed")
    assert status == 200 and body["valid"] is True and body["draft_version"] == 4 and body["validation_scope"] == "static"
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"4"'})
    assert status == 412 and body["code"] == "generation_conflict"
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 3}, {"If-Match": '"5"'})
    assert status == 412 and body["code"] == "version_conflict"
    status, body, headers = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert status == 201 and body["generation"] == 6 and headers["ETag"] == '"6"' and "document" not in body
    assert body["rollout"]["mode"] == "canary" and body["rollout"]["state"] == "canary" and body["rollout"]["cohort_size"] == 1
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6
    # The same content again is no change.
    cp("POST", VALIDATE, "ed")
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"6"'})
    assert status == 409 and body["code"] == "no_changes"


def test_an_invalid_draft_is_reported_with_its_pointers_and_cannot_be_published(cp):
    document = stack.with_host(stack.EXAMPLE, "x.example")
    document["spec"]["routes"][0]["id"] = "bad-route"
    cp("PUT", DRAFT, "ed", {"document": document}, {"If-Match": '"3"'})
    status, body, _ = cp("POST", VALIDATE, "ed")
    assert status == 200 and body["valid"] is False and body["errors"][0]["pointer"] == "/spec/routes/0"
    assert cp("GET", DRAFT, "ed")[1]["validation"]["valid"] is False
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert status == 409 and body["code"] == "not_validated"


def test_roles_are_checked_on_every_write(cp):
    assert cp("POST", VALIDATE, "vera")[0] == 403
    cp("PUT", DRAFT, "ed", edited("r.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    assert cp("POST", PUBLISH, "ed", {"draft_version": 4}, {"If-Match": '"5"'})[0] == 403
    status, body, _ = cp("POST", PUBLISH, "pub", {"draft_version": 4, "rollout": {"mode": "immediate"}}, {"If-Match": '"5"'})
    assert status == 403 and body["required_role"] == "admin"


def test_only_a_global_admin_creates_a_set_and_a_taken_name_is_refused(cp):
    status, created, _ = cp("POST", "/deployment-sets", "adm", {"name": "edge-eu"})
    assert status == 201 and created["name"] == "edge-eu" and created["generation"] == 0 and created["draft_version"] == 0
    assert cp("POST", "/deployment-sets", "adm", {"name": "edge-eu"})[1]["code"] == "deployment_set_exists"
    assert cp("POST", "/deployment-sets", "ed", {"name": "edge-us"})[0] == 403
    assert cp("POST", "/deployment-sets", "adm", {"name": "Bad Name"})[0] == 422
    assert cp("GET", f"/deployment-sets/{created['id']}", "adm")[0] == 200


def test_a_fault_is_used_once(cp):
    stack.STATE["write_faults"] = [{"match": "PUT draft", "mode": "reject", "status": 503, "body": {"code": "database_unavailable"}}]
    assert cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": '"3"'})[0] == 503
    assert cp("GET", DRAFT, "ed")[1]["version"] == 3
    assert cp("PUT", DRAFT, "ed", edited("a.example"), {"If-Match": '"3"'})[0] == 200


def test_a_dropped_answer_leaves_the_write_committed_or_not_as_asked(cp):
    cp("PUT", DRAFT, "ed", edited("d.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    stack.STATE["write_faults"] = [{"match": "POST publish", "mode": "drop"}]
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6
    cp("PUT", DRAFT, "ed", edited("e.example"), {"If-Match": '"4"'})
    cp("POST", VALIDATE, "ed")
    stack.STATE["write_faults"] = [{"match": "POST publish", "mode": "drop_uncommitted"}]
    with pytest.raises((http.client.RemoteDisconnected, ConnectionError)):
        cp("POST", PUBLISH, "pub", {"draft_version": 5}, {"If-Match": '"6"'})
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6


def test_the_fleet_advances_one_step_at_a_time(cp):
    cp("PUT", DRAFT, "ed", edited("f.example"), {"If-Match": '"3"'})
    cp("POST", VALIDATE, "ed")
    cp("POST", PUBLISH, "pub", {"draft_version": 4}, {"If-Match": '"5"'})
    nodes = lambda: {n["node_id"]: n for n in cp("GET", f"/deployment-sets/{PAYMENTS}/nodes", "pub")[1]["items"]}  # noqa: E731
    assert nodes()["node-a"]["active"]["generation"] == 5 and nodes()["node-a"]["desired"]["generation"] == 6
    stack.advance(stack.STATE, PAYMENTS)
    assert nodes()["node-a"]["active"]["generation"] == 6 and nodes()["node-b"]["active"]["generation"] == 5
    assert cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts", "pub")[1]["items"][0]["state"] == "canary"
    stack.advance(stack.STATE, PAYMENTS)
    assert cp("GET", f"/deployment-sets/{PAYMENTS}/rollouts", "pub")[1]["items"][0]["state"] == "promoted"
    stack.advance(stack.STATE, PAYMENTS)
    assert nodes()["node-b"]["active"]["generation"] == 6


def test_another_person_can_save_or_publish_in_between(cp):
    stack.other_saves(stack.STATE, PAYMENTS)
    status, body, _ = cp("PUT", DRAFT, "ed", edited("mine.example"), {"If-Match": '"3"'})
    assert status == 412 and body["code"] == "version_conflict"
    stack.other_publishes(stack.STATE, PAYMENTS)
    assert cp("GET", f"/deployment-sets/{PAYMENTS}", "pub")[1]["generation"] == 6
```

- [ ] **Step 2: Run the test to see it fail**

Run: `cd apps/web-console && ../../python/managed-console/.venv/bin/python -m pytest scripts/test_managed_fake_stack.py -q -p no:cacheprovider 2>&1 | tail -8`
Expected: it fails while loading the module (`editing_state` is not defined).

- [ ] **Step 3: The shared helpers**

In `apps/web-console/scripts/managed-fake-stack.py` add `import datetime`, `import hashlib`, `import re`, `import uuid` to the imports, and after the `HASHES = …` line add:

```python
EXAMPLE = json.loads((REPO / "examples" / "standalone" / "gateway.json").read_text())
SET_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_DOCUMENT = 4 * 1024 * 1024
REQUEST_ID = "00000000-0000-4000-8000-000000000000"


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_of(document: object) -> str:
    """The content hash: SHA-256 of the document as compact JSON with sorted keys (any fixed rule would do here)."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def with_host(document: dict, host: str) -> dict:
    changed = copy.deepcopy(document)
    changed["spec"]["routes"][0]["hostnames"] = [host]
    return changed


def make_node(name: str, sha: str = SHA, generation: int = 5, **over: object) -> dict:
    ref = {"epoch": 1, "generation": generation, "content_sha256": sha}
    return {
        "node_id": name, "description": None, "canary": False, "cohort": False, "connected": True,
        "connected_at": "2026-12-16T10:00:00Z", "last_seen_at": "2026-12-16T11:59:30Z", "runtime_version": "1.0.0",
        "capabilities": ["managed_staleness"], "compatibility": "compatible", "missing_capabilities": [],
        "certificate": {"serial": "01", "not_after": "2099-12-16T00:00:00Z"},
        "active": dict(ref), "desired": dict(ref), "converged": True, "stale_after": None,
        "last_result": {"status": "ack", "epoch": 1, "generation": generation, "at": "2026-12-16T11:00:00Z", "errors": []}, **over,
    }


def summary_of(items: list[dict]) -> dict:
    generations: dict[tuple, dict] = {}
    for item in items:
        active = item["active"]
        key = (active["epoch"], active["generation"]) if active else (None, None)
        entry = generations.setdefault(key, {"epoch": key[0], "generation": key[1], "nodes": 0})
        entry["nodes"] += 1
    return {
        "registered": len(items), "connected": sum(1 for n in items if n["connected"]), "converged": sum(1 for n in items if n["converged"]),
        "nacked": sum(1 for n in items if (n["last_result"] or {}).get("status") == "nack"), "cohort": sum(1 for n in items if n["cohort"]),
        "generations": list(generations.values()),
    }


def role_of(state: dict, subject: str, target: dict) -> str | None:
    user = state["users"].get(subject, {"global": None, "sets": {}})
    names = [r for r in (user["global"], user["sets"].get(target["name"])) if r]
    return max(names, key=ROLES.index) if names else None


def at_least(role: str | None, needed: str) -> bool:
    return role is not None and ROLES.index(role) >= ROLES.index(needed)


def check(document: object) -> list[dict]:
    """The fake validator: a route whose id starts with `bad-` is refused (the real gatewayd is in the real-stack suite)."""
    routes = document.get("spec", {}).get("routes", []) if isinstance(document, dict) else []
    return [
        {"code": "ROUTE_INVALID", "pointer": f"/spec/routes/{i}", "message": "the fake validator refuses a route whose id starts with bad-"}
        for i, route in enumerate(routes)
        if isinstance(route, dict) and str(route.get("id", "")).startswith("bad-")
    ]
```

In `default_state()` replace the local `node = lambda …` definition (the whole lambda) with `node = make_node`, and add these keys to the returned dictionary, after `"path_faults": {},`:

```python
        # What the draft routes keep: the draft of each set, the validations by content hash, one-shot faults of writes, and a log of the writes.
        "drafts": {
            PAYMENTS: {"version": 3, "document": copy.deepcopy(EXAMPLE), "updated_by": "ed-editor", "updated_at": "2026-12-16T11:00:00Z"},
            SEARCH: {"version": 0, "document": None, "updated_by": "system:created", "updated_at": "2026-12-02T09:00:00Z"},
        },
        "validations": {},
        "write_faults": [],
        "calls": [],
```

and the scenario that makes revisions, nodes and the rollout consistent with real documents:

```python
def editing_state() -> dict:
    """The keys that turn the default data into one a console can edit: three revisions whose documents are real
    configurations (generation 5 is the example), their true hashes, the draft equal to generation 5, and two nodes, one canary."""
    state = default_state()
    documents = {5: EXAMPLE, 4: with_host(EXAMPLE, "older.example"), 3: with_host(EXAMPLE, "oldest.example")}
    revisions = []
    for index, generation in enumerate((5, 4, 3)):
        revisions.append({**state["revisions"][PAYMENTS][index], "content_sha256": sha_of(documents[generation]), "document": copy.deepcopy(documents[generation])})
    sha5, sha4 = sha_of(documents[5]), sha_of(documents[4])
    items = [make_node("node-a", sha5, 5, canary=True), make_node("node-b", sha5, 5)]
    nodes = {**state["nodes"][PAYMENTS], "desired": {"set_id": PAYMENTS, "epoch": 1, "generation": 5, "content_sha256": sha5}, "summary": summary_of(items), "items": items}
    detail = copy.deepcopy(state["rollout_detail"][ROLLOUT])
    detail["target"]["content_sha256"] = sha5
    detail["baseline"]["content_sha256"] = sha4
    return {
        "revisions": {**state["revisions"], PAYMENTS: revisions},
        "nodes": {**state["nodes"], PAYMENTS: nodes},
        "rollout_detail": {ROLLOUT: detail},
        "drafts": state["drafts"],
        "validations": {},
        "write_faults": [],
        "calls": [],
    }
```

- [ ] **Step 4: The write handlers**

Add after `editing_state`:

```python
def apply_write(state: dict, method: str, path: str, subject: str, raw: bytes, if_match: str | None) -> tuple[int, dict, dict]:
    """One write against `state` (the caller holds the lock). Returns (status, body, headers). Follows the order of checks of
    gateway_control/publish.py: generation, then draft version, then empty, then not validated, then no changes."""

    def refuse(status: int, code: str, headers: dict | None = None, **extra: object) -> tuple[int, dict, dict]:
        return status, {"type": "about:blank", "title": code, "status": status, "code": code, "request_id": REQUEST_ID, **extra}, headers or {}

    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        return refuse(422, "request_invalid")
    parts = path.strip("/").split("/")
    if (method, parts) == ("POST", ["deployment-sets"]):
        if state["users"].get(subject, {}).get("global") != "admin":
            return refuse(403, "forbidden", required_role="admin")
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not SET_NAME.fullmatch(name):
            return refuse(422, "request_invalid")
        if any(s["name"] == name for s in state["sets"]):
            return refuse(409, "deployment_set_exists")
        created = {"id": str(uuid.uuid4()), "name": name, "created_at": now(), "generation": 0, "draft_version": 0}
        sid = created["id"]
        state["sets"].append(created)
        state["revisions"][sid], state["rollouts"][sid] = [], []
        state["drafts"][sid] = {"version": 0, "document": None, "updated_by": "system:created", "updated_at": created["created_at"]}
        state["policy"][sid] = {"set_id": sid, "canary_soak_seconds": 600, "max_stale_seconds": None, "version": 1, "updated_by": None, "updated_at": None}
        state["nodes"][sid] = copy.deepcopy(default_state()["nodes"][SEARCH]) | {"desired": {"set_id": sid, "epoch": 1, "generation": 0, "content_sha256": None}}
        return 201, created, {"Location": f"/api/v1/deployment-sets/{sid}"}
    if len(parts) < 3 or parts[0] != "deployment-sets":
        return refuse(404, "not_found")
    target = next((s for s in state["sets"] if s["id"] == parts[1]), None)
    if target is None:
        return refuse(404, "deployment_set_not_found")
    sid, role, rest = target["id"], role_of(state, subject, target), parts[2:]
    draft = state["drafts"][sid]

    def needs(required: str) -> tuple[int, dict, dict] | None:
        return None if at_least(role, required) else refuse(403, "forbidden", required_role=required)

    def matched() -> int | tuple[int, dict, dict]:
        if if_match is None:
            return refuse(428, "precondition_required")
        found = re.fullmatch(r'"(\d{1,18})"', if_match.strip())
        return int(found.group(1)) if found else refuse(400, "if_match_invalid")

    if (method, rest) == ("PUT", ["draft"]):
        if (denied := needs("editor")) is not None:
            return denied
        expected = matched()
        if isinstance(expected, tuple):
            return expected
        document = body.get("document") if isinstance(body, dict) else None
        if not isinstance(document, dict):
            return refuse(422, "request_invalid")
        if len(json.dumps(document)) > MAX_DOCUMENT:
            return refuse(413, "document_too_large")
        if expected != draft["version"]:
            return refuse(412, "version_conflict", {"ETag": f'"{draft["version"]}"'})
        draft.update(version=draft["version"] + 1, document=document, updated_by=subject, updated_at=now())
        target["draft_version"] = draft["version"]
        return 200, {"version": draft["version"], "content_sha256": sha_of(document), "updated_by": subject, "updated_at": draft["updated_at"]}, {"ETag": f'"{draft["version"]}"'}

    if (method, rest) == ("POST", ["draft", "validate"]):
        if (denied := needs("editor")) is not None:
            return denied
        if draft["document"] is None:
            return refuse(409, "draft_empty")
        errors = check(draft["document"])
        sha = sha_of(draft["document"])
        state["validations"][sha] = {"valid": not errors, "validation_scope": "static", "errors": errors, "checked_at": now()}
        return 200, {"draft_version": draft["version"], "content_sha256": sha, **state["validations"][sha]}, {}

    if (method, rest) == ("POST", ["publish"]):
        if (denied := needs("publisher")) is not None:
            return denied
        expected = matched()
        if isinstance(expected, tuple):
            return expected
        if not isinstance(body, dict) or not isinstance(body.get("draft_version"), int) or isinstance(body.get("draft_version"), bool):
            return refuse(422, "request_invalid")
        mode = (body.get("rollout") or {}).get("mode", "canary")
        if mode == "immediate" and not at_least(role, "admin"):
            return refuse(403, "forbidden", required_role="admin")
        generation, etag = target["generation"], {"ETag": f'"{target["generation"]}"'}
        if expected != generation:
            return refuse(412, "generation_conflict", etag)
        if body["draft_version"] != draft["version"]:
            return refuse(412, "version_conflict", etag)
        if draft["document"] is None:
            return refuse(409, "draft_empty")
        sha = sha_of(draft["document"])
        verdict = state["validations"].get(sha)
        if verdict is None or not verdict["valid"]:
            return refuse(409, "not_validated")
        revisions = state["revisions"][sid]
        policy = state["policy"][sid]
        if revisions and revisions[0]["content_sha256"] == sha and revisions[0]["max_stale_seconds"] == policy["max_stale_seconds"]:
            return refuse(409, "no_changes")
        newest = generation + 1
        revision = {
            "set_id": sid, "generation": newest, "content_sha256": sha, "draft_version": draft["version"], "published_by": subject, "published_at": now(),
            "kind": "publish", "rollback_of": None, "max_stale_seconds": policy["max_stale_seconds"],
        }
        revisions.insert(0, {**revision, "document": copy.deepcopy(draft["document"])})
        target["generation"] = newest
        items = state["nodes"][sid]["items"]
        cohort = [] if mode == "immediate" else [n["node_id"] for n in items if n["canary"]]
        rollout_id = str(uuid.uuid4())
        row = {
            "id": rollout_id, "state": "canary" if cohort else "promoted", "mode": mode, "target_generation": newest, "baseline_generation": generation or None,
            "cohort_size": len(cohort), "created_by": subject, "created_at": now(), "promoted_at": None if cohort else now(), "ended_at": None,
        }
        for older in state["rollouts"][sid]:
            if older["state"] in ("canary", "blocked", "halted"):
                older.update(state="superseded", ended_at=now())
        state["rollouts"][sid].insert(0, row)
        state["rollout_detail"][rollout_id] = {
            "id": rollout_id, "set_id": sid, "state": row["state"], "mode": mode, "version": 1,
            "target": {"generation": newest, "content_sha256": sha, "kind": "publish", "rollback_of": None},
            "baseline": {"generation": generation, "content_sha256": revisions[1]["content_sha256"]} if generation else None,
            "soak_seconds": policy["canary_soak_seconds"], "gate_since": None, "promote_after": None, "created_by": subject, "created_at": row["created_at"],
            "promoted_by": None if cohort else "system:distributor", "promoted_at": row["promoted_at"], "halted_by": None, "ended_at": None, "halt_reason": [],
            "cohort": [{"node_id": n} for n in cohort], "counts": {"on_target": 0, "on_baseline": len(items), "other": 0, "none": 0},
        }
        reference = {"epoch": 1, "generation": newest, "content_sha256": sha}
        state["nodes"][sid]["desired"] = {"set_id": sid, **reference}
        for item in items:
            item["cohort"] = item["node_id"] in cohort
            if item["cohort"] or not cohort:
                item["desired"], item["converged"] = dict(reference), False
        state["nodes"][sid]["summary"] = summary_of(items)
        state["audit"].insert(0, {"id": max([r["id"] for r in state["audit"]] or [0]) + 1, "ts": now(), "actor": subject, "role": role, "action": "revision.publish", "set_id": sid,
                                  "result": "ok", "request_id": REQUEST_ID, "details": {"generation": newest}})
        summary = {"id": rollout_id, "mode": mode, "state": row["state"], "cohort_size": len(cohort), "soak_seconds": policy["canary_soak_seconds"]}
        return 201, {**revision, "rollout": summary}, {"ETag": f'"{newest}"', "Location": f"/api/v1/deployment-sets/{sid}/revisions/{newest}"}

    return refuse(404, "not_found")
```

and in `class ControlPlane` add the write entry points (below `do_GET`, above `page`):

```python
    def do_PUT(self) -> None:  # noqa: N802
        self.write("PUT")

    def do_POST(self) -> None:  # noqa: N802
        self.write("POST")

    def write(self, method: str) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        auth = self.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return self.problem(401, "authentication_required")
        subject = subject_of(auth[7:])
        path = urlsplit(self.path).path.removeprefix("/api/v1")
        kind = f"{method} {path.rstrip('/').rsplit('/', 1)[-1]}"
        with LOCK:
            fault = next((f for f in STATE["write_faults"] if f["match"] == kind), None)
            if fault is not None:
                STATE["write_faults"].remove(fault)
            mode = fault["mode"] if fault else None
            if mode == "reject":
                answer: tuple[int, dict, dict] | None = (fault["status"], fault.get("body", {"code": "internal"}), {})
            elif mode == "drop_uncommitted":
                answer = None
            else:
                answer = apply_write(STATE, method, path, subject, raw, self.headers.get("if-match"))
            try:
                sent = json.loads(raw) if raw else None
            except ValueError:
                sent = None
            STATE["calls"].append({
                "method": method, "path": path, "subject": subject, "if_match": self.headers.get("if-match"),
                "draft_version": sent.get("draft_version") if isinstance(sent, dict) else None,
                "sha": sha_of(sent["document"]) if isinstance(sent, dict) and isinstance(sent.get("document"), dict) else None,
                "status": answer[0] if answer else None,
            })
        if mode == "delay":
            time.sleep(fault["seconds"])
        if answer is None or mode == "drop":
            # No answer at all: the client sees a closed connection, and for "drop" the write has been applied.
            self.close_connection = True
            return
        self.send_json(answer[0], answer[1], answer[2])
```

In `do_GET`, inside the block that handles `/deployment-sets/<id>/…` before `if not rest:`, add the draft read:

```python
            if rest == ["draft"]:
                if role_on(target) is None or ROLES.index(role_on(target)) < ROLES.index("editor"):
                    return self.problem(403, "forbidden", required_role="editor")
                draft = state["drafts"].get(target["id"], {"version": 0, "document": None, "updated_by": "system:created", "updated_at": target["created_at"]})
                sha = sha_of(draft["document"]) if draft["document"] is not None else None
                return self.send_json(
                    200,
                    {"set_id": target["id"], "version": draft["version"], "document": draft["document"], "content_sha256": sha, "updated_by": draft["updated_by"],
                     "updated_at": draft["updated_at"], "validation": state["validations"].get(sha) if sha else None},
                    {"ETag": f'"{draft["version"]}"'},
                )
```

- [ ] **Step 5: The scenarios a test can ask for**

Add after `apply_write`:

```python
def advance(state: dict, set_id: str) -> None:
    """One step of the fleet for the newest rollout: the canary nodes report the new generation; then the rollout is
    promoted; then every other node reports it."""
    row = state["rollouts"][set_id][0]
    nodes = state["nodes"][set_id]
    target = row["target_generation"]
    sha = state["revisions"][set_id][0]["content_sha256"]
    reference = {"epoch": 1, "generation": target, "content_sha256": sha}

    def run(node: dict) -> None:
        node.update(active=dict(reference), desired=dict(reference), converged=True,
                    last_result={"status": "ack", "epoch": 1, "generation": target, "at": now(), "errors": []})

    cohort = [n for n in nodes["items"] if n["cohort"]]
    if row["state"] == "canary" and not all(n["active"]["generation"] == target for n in cohort):
        for node in cohort:
            run(node)
        state["rollout_detail"][row["id"]]["gate_since"] = now()
    elif row["state"] == "canary":
        row.update(state="promoted", promoted_at=now())
        state["rollout_detail"][row["id"]].update(state="promoted", promoted_at=now(), promoted_by="system:distributor")
        for node in nodes["items"]:
            node["desired"], node["converged"] = dict(reference), node["active"]["generation"] == target
    else:
        for node in nodes["items"]:
            run(node)
    nodes["summary"] = summary_of(nodes["items"])
    on_target = sum(1 for n in nodes["items"] if n["active"]["generation"] == target)
    state["rollout_detail"][row["id"]]["counts"] = {"on_target": on_target, "on_baseline": len(nodes["items"]) - on_target, "other": 0, "none": 0}


def other_saves(state: dict, set_id: str) -> None:
    """Somebody else saves the draft: its version moves on and its content changes."""
    draft = state["drafts"][set_id]
    draft.update(version=draft["version"] + 1, document=with_host(draft["document"] or EXAMPLE, "someone-else.example"), updated_by="ed-other", updated_at=now())
    next(s for s in state["sets"] if s["id"] == set_id)["draft_version"] = draft["version"]


def other_publishes(state: dict, set_id: str) -> None:
    """Somebody else publishes: a new generation exists, with no rollout of its own."""
    target = next(s for s in state["sets"] if s["id"] == set_id)
    document = with_host(EXAMPLE, f"elsewhere-{target['generation'] + 1}.example")
    target["generation"] += 1
    state["revisions"][set_id].insert(0, {
        "set_id": set_id, "generation": target["generation"], "content_sha256": sha_of(document), "draft_version": 0, "published_by": "pat-publisher",
        "published_at": now(), "kind": "publish", "rollback_of": None, "max_stale_seconds": None, "document": document,
    })
```

In `class Control` add the two entry points. Inside `do_POST`, before the final `else`, add:

```python
        elif self.path == "/scenario":
            name, set_name = body.get("name"), body.get("set", "payments")
            with LOCK:
                target = next((s for s in STATE["sets"] if s["name"] == set_name), None)
                if set(body) - {"name", "set"} or target is None:
                    return self.reply(400)
                if name == "editing":
                    STATE.update(editing_state())
                elif name == "advance":
                    advance(STATE, target["id"])
                elif name == "other_saves":
                    other_saves(STATE, target["id"])
                elif name == "other_publishes":
                    other_publishes(STATE, target["id"])
                else:
                    return self.reply(400)
```

and add a read-only method next to `do_POST`:

```python
    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("origin") is not None:
            return self.reply(403)
        if self.path != "/calls":
            return self.reply(404)
        with LOCK:
            raw = json.dumps(STATE["calls"]).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
```

Update the module docstring: add the two lines `POST /scenario {"name": "editing" | "advance" | "other_saves" | "other_publishes", "set": "payments"}` and `GET /calls`, and one sentence that the fake control plane now keeps a draft per set and accepts the five writes of the console.

- [ ] **Step 6: The test helpers**

In `apps/web-console/tests/e2e-managed-fake/helpers.ts` add to `stack`:

```ts
  /** Puts the fake control plane in a named state: `editing` (real documents, a draft equal to generation 5), or one step of the fleet / another person's save or publish. */
  scenario: (name: 'editing' | 'advance' | 'other_saves' | 'other_publishes', set = 'payments') => post('/scenario', { name, set }),
  /** One-shot faults of writes (see the fake stack's docstring). */
  faults: (list: Record<string, unknown>[]) => post('/state', { write_faults: list }),
  /** The writes the fake control plane has received, oldest first (documents are reduced to their hash). */
  calls: async (): Promise<{ method: string; path: string; subject: string; if_match: string | null; draft_version: number | null; sha: string | null; status: number | null }[]> =>
    (await fetch(`${CONTROL}/calls`)).json() as Promise<never>,
```

and below `SHA` add:

```ts
/** The host the example configuration's first route answers for: what a test types over to make an edit. */
export const EXAMPLE_HOST = 'api.localhost';
```

- [ ] **Step 7: Run the test of the fake**

Run: `cd apps/web-console && ../../python/managed-console/.venv/bin/python -m pytest scripts/test_managed_fake_stack.py -q -p no:cacheprovider 2>&1 | tail -8`
Expected: 10 passed. If `test_validate_then_publish…` fails on `generation_conflict`, check that `If-Match` carries the set's generation (5) and not the draft version.

- [ ] **Step 8: What the default data changes for the existing browser scenarios**

The default data now answers the draft route, so an editor opens the console on a draft equal to the example and every page works as before. Only the U3m-a assertions that say "editing is not available yet" stop being true; Task 17 rewrites exactly those (the role matrix and the traffic map entry). The browser suite itself runs in Task 17, with the scenarios.

- [ ] **Step 9: Commit**

```bash
git add apps/web-console/scripts apps/web-console/tests/e2e-managed-fake/helpers.ts
git commit -m "test(console): let the scripted fake control plane keep a draft, validate, publish and create sets"
```

---

### Task 17: Browser scenarios against the scripted fake: edit, validate, publish, conflicts, unknown outcome, roles

Spec §21 (U3m-b exit: the console edits, validates, diffs and publishes; fake-stack scenarios), §17 (accessibility and CSP), D22 (screenshots at four widths). This is the acceptance test of Tasks 5 to 16 in a real browser, under the real console server's policy (`script-src 'self'`, no `unsafe-eval`): the `cleanStart` fixture in `helpers.ts` already fails any test that logs a policy violation or throws an uncaught exception, so every scenario below also proves that the standalone validator of Task 4 runs without `eval`.

**Files:**
- Create: `apps/web-console/tests/e2e-managed-fake/managed-write.spec.ts`
- Modify: `apps/web-console/tests/e2e-managed-fake/managed.spec.ts`, `apps/web-console/tests/e2e-managed-fake/helpers.ts`

**Interfaces:**
- Consumes: `stack.scenario`, `stack.faults`, `stack.calls`, `stack.state`, `stack.idp`, `signIn`, `checkPage`, `checkAccessible`, `openNavigation`, `test` (Task 16 and U3m-a); the strings of Tasks 8 to 15.
- Produces: the scenarios, and `readExample()` in `helpers.ts`.

Timing: the page polls the control plane every 10 s (`FLEET_POLL_MS`), so a scenario that waits for a state another person caused (a newer revision, a fleet step) waits up to about 12 s; Playwright's `expect` timeout is 15 s. Nothing here sleeps.

- [ ] **Step 1: A reader for the example configuration**

In `helpers.ts` add `import { readFileSync } from 'node:fs';` and:

```ts
/** The example configuration the fake serves as generation 5 and as the draft (examples/standalone/gateway.json). */
export function readExample(): { spec: { routes: { id: string; hostnames: string[] }[] } } & Record<string, unknown> {
  return JSON.parse(readFileSync(join(process.cwd(), '..', '..', 'examples', 'standalone', 'gateway.json'), 'utf8')) as never;
}
```

- [ ] **Step 2: Write the scenarios**

Create `apps/web-console/tests/e2e-managed-fake/managed-write.spec.ts`:

```ts
import { expect, type Page } from '@playwright/test';
import { EXAMPLE_HOST, PAYMENTS, checkAccessible, checkPage, openNavigation, readExample, signIn, stack, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED_FAKE !== '1', 'needs the fake stack (set ZAAF_E2E_MANAGED_FAKE=1)');

const ROUTE_EDITOR = '/sets/payments/routes/echo-route/edit';
const draftStatus = (page: Page) => page.getByRole('status').filter({ hasText: 'Draft:' });

/** Types a new host over the first route and saves it into the draft (the autosave sends it to the control plane). */
async function editHost(page: Page, host: string) {
  await page.getByLabel('Hostnames', { exact: true }).fill(host);
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
}

/** In-app navigation to the review, the way a publisher does it: the header button. */
async function openReview(page: Page) {
  await page.getByRole('button', { name: 'Publish' }).first().click();
  await expect(page).toHaveURL(/\/sets\/payments\/configuration\/review$/);
  await expect(page.getByRole('button', { name: 'Refresh the review' })).toBeVisible();
}

const writes = async (path: string) => (await stack.calls()).filter((call) => call.path.endsWith(path));

test.describe('publishing from the console', () => {
  test.beforeEach(async () => {
    await stack.scenario('editing');
  });

  test('edit a route, validate and publish with a canary node, and watch the fleet follow', async ({ page }, testInfo) => {
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'new.example');
    // One save, with the version the page read (3); nothing is sent that nobody asked for.
    const saves = await writes('/draft');
    expect(saves.filter((call) => call.method === 'PUT')).toHaveLength(1);
    expect(saves.find((call) => call.method === 'PUT')?.if_match).toBe('"3"');

    await openReview(page);
    const routes = page.getByRole('region', { name: 'Routes' });
    await expect(routes.getByText('/spec/routes/0/hostnames/0')).toBeVisible();
    await expect(routes.getByText(`"${EXAMPLE_HOST}"`)).toBeVisible();
    await expect(routes.getByText('"new.example"')).toBeVisible();
    await expect(page.getByText('Not validated for the running gateway')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await checkPage(page, 'review-valid', testInfo);

    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await expect(dialog.getByText(/1 canary node gets it first/)).toBeVisible();
    await checkAccessible(page);
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();

    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    await expect(page.getByText('Configuration sent. Waiting for gateway confirmation.')).toBeVisible();
    // The nodes have not reported generation 6, so the page does not say they run it.
    await expect(page.getByText('Waiting for the control plane to report generation 6.')).toBeVisible();
    await checkPage(page, 'publish-result', testInfo);
    for (let step = 0; step < 3; step += 1) await stack.scenario('advance');
    await expect(page.getByText('Active on 2 of 2 nodes (reported by the nodes).')).toBeVisible({ timeout: 25_000 });

    // One publish call, with the generation the page reviewed (5) and the draft version it saved (4).
    const publishes = await writes('/publish');
    expect(publishes).toHaveLength(1);
    expect(publishes[0]).toMatchObject({ if_match: '"5"', draft_version: 4, status: 201 });
  });

  test('a draft the validator refuses shows why and cannot be published', async ({ page }, testInfo) => {
    const document = readExample();
    document.spec.routes[0]!.id = 'bad-route';
    await stack.state({ drafts: { [PAYMENTS]: { version: 3, document, updated_by: 'ed-editor', updated_at: '2026-12-16T11:00:00Z' } } });
    await signIn(page, 'pub', '/sets/payments/configuration/review');
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('1 error')).toBeVisible();
    await expect(page.getByText('ROUTE_INVALID')).toBeVisible();
    const publish = page.getByRole('button', { name: 'Publish this draft' });
    await expect(publish).toHaveAttribute('aria-disabled', 'true');
    await expect(publish).toHaveAccessibleDescription('The control plane found 1 error in this draft. Fix it first.');
    await checkPage(page, 'review-invalid', testInfo);
    expect(await writes('/publish')).toHaveLength(0);
  });

  test('somebody else saves the draft: the conflict banner offers both ways out and nothing is lost silently', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'the conflict banner is the local console banner; one width is enough');
    await signIn(page, 'ed', ROUTE_EDITOR);
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue(EXAMPLE_HOST);
    await stack.scenario('other_saves');
    await page.getByLabel('Hostnames', { exact: true }).fill('mine.example');
    await page.getByRole('button', { name: 'Save to draft' }).click();
    const banner = page.getByRole('alert').filter({ hasText: 'This draft was changed in another tab or window.' });
    await expect(banner).toBeVisible();
    await checkAccessible(page);
    await banner.getByRole('button', { name: 'Keep my changes and overwrite' }).click();
    await expect(draftStatus(page)).toContainText('Saved');
    const puts = (await writes('/draft')).filter((call) => call.method === 'PUT');
    expect(puts.map((call) => [call.if_match, call.status])).toEqual([['"3"', 412], ['"4"', 200]]);
  });

  test('somebody else publishes while the review is open: publishing waits until the review is read again', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'mine.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.scenario('other_publishes');
    const publish = page.getByRole('button', { name: 'Publish this draft' });
    await expect(page.getByText('A newer revision (generation 6) exists.')).toBeVisible({ timeout: 25_000 });
    await expect(publish).toHaveAttribute('aria-disabled', 'true');
    await checkAccessible(page);
    await page.getByRole('button', { name: 'Refresh the review' }).click();
    await expect(publish).not.toHaveAttribute('aria-disabled', 'true');
    await publish.click();
    await page.getByRole('alertdialog', { name: 'Publish generation 7' }).getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Published as generation 7' })).toBeVisible();
  });

  test('the answer to a publish is lost and the revision exists: the console finds it and never publishes twice', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'the unknown outcome takes a few seconds; one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'lost-answer.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.faults([{ match: 'POST publish', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog.getByText('The control plane did not answer. Checking whether the revision was created…')).toBeVisible();
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible({ timeout: 25_000 });
    expect(await writes('/publish')).toHaveLength(1);
  });

  test('the answer is lost and nothing was created: the console says so, and a second publish is the person\'s choice', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'nothing-created.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.faults([{ match: 'POST publish', mode: 'drop_uncommitted' }]);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog.getByText(/No new generation was created/)).toBeVisible({ timeout: 25_000 });
    await expect(page.getByRole('heading', { name: /Published as generation/ })).toHaveCount(0);
    expect(await writes('/publish')).toHaveLength(1);
    await checkAccessible(page);
  });

  test('a refused publish publishes nothing, and Try again is a new request', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'busy.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.faults([{ match: 'POST publish', mode: 'reject', status: 503, body: { code: 'set_busy' } }]);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog.getByText('Nothing was published. The control plane was busy; try again in a moment.')).toBeVisible();
    await dialog.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    expect((await writes('/publish')).map((call) => call.status)).toEqual([503, 201]);
  });

  test('a revision becomes the draft, and the comparison shows what differs', async ({ page }) => {
    await signIn(page, 'ed', '/sets/payments/configuration/revisions/4');
    await page.getByRole('button', { name: 'Compare with the draft' }).click();
    await expect(page.getByRole('region', { name: 'Routes' }).getByText('"older.example"')).toBeVisible();
    await page.getByRole('button', { name: 'Use generation 4 as the draft' }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Replace the draft' }).click();
    await expect(page.getByText('The draft now holds the content of generation 4 and is saved.')).toBeVisible({ timeout: 10_000 });
    const puts = (await writes('/draft')).filter((call) => call.method === 'PUT');
    expect(puts).toHaveLength(1);
    expect(puts[0]).toMatchObject({ if_match: '"3"', status: 200 });
  });
});

test.describe('unsaved edits and the session', () => {
  test.beforeEach(async () => {
    await stack.scenario('editing');
  });

  test('an edit that could not be saved because the session ended is offered back after signing in', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'the redirect is the same at every width; one is enough');
    await signIn(page, 'ed', ROUTE_EDITOR);
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue(EXAMPLE_HOST);
    await stack.idp({ fail_refresh: true });
    await stack.faults([{ match: 'PUT draft', mode: 'reject', status: 401, body: { code: 'invalid_token' } }]);
    await page.getByLabel('Hostnames', { exact: true }).fill('restored.example');
    await page.getByRole('button', { name: 'Save to draft' }).click();
    await expect(page.getByRole('heading', { name: 'Your session ended' })).toBeVisible();
    await expect(page.getByText('Your unsaved edits are kept in this browser tab.', { exact: false })).toBeVisible();
    await checkPage(page, 'session-ended-unsaved', testInfo);

    await stack.reset();
    await stack.scenario('editing');
    await stack.idp({ login_as: 'ed' });
    await page.getByRole('link', { name: 'Sign in again' }).click();
    await expect(page.getByRole('heading', { name: 'You have unsaved edits from before you signed out' })).toBeVisible();
    await checkPage(page, 'held-draft-prompt', testInfo);
    await page.getByRole('button', { name: 'Restore my edits' }).click();
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue('restored.example');
    await expect(draftStatus(page)).toContainText('Saved');
    const puts = (await writes('/draft')).filter((call) => call.method === 'PUT');
    expect(puts.at(-1)).toMatchObject({ if_match: '"3"', status: 200 });
  });

  test('Discard drops them for good', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'ed', ROUTE_EDITOR);
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue(EXAMPLE_HOST);
    await stack.idp({ fail_refresh: true });
    await stack.faults([{ match: 'PUT draft', mode: 'reject', status: 401, body: { code: 'invalid_token' } }]);
    await page.getByLabel('Hostnames', { exact: true }).fill('dropped.example');
    await page.getByRole('button', { name: 'Save to draft' }).click();
    await expect(page.getByRole('heading', { name: 'Your session ended' })).toBeVisible();
    await stack.reset();
    await stack.scenario('editing');
    await stack.idp({ login_as: 'ed' });
    await page.getByRole('link', { name: 'Sign in again' }).click();
    await page.getByRole('button', { name: 'Discard them' }).click();
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue(EXAMPLE_HOST);
    expect(await page.evaluate(() => sessionStorage.length)).toBe(0);
  });
});

test.describe('roles', () => {
  test.beforeEach(async () => {
    await stack.scenario('editing');
  });

  test('an editor edits and cannot publish; the button says which role it needs', async ({ page }, testInfo) => {
    await signIn(page, 'ed', '/sets/payments/');
    await openNavigation(page);
    const routes = page.getByRole('link', { name: /API Routes/ });
    await expect(routes).not.toHaveAttribute('aria-disabled', 'true');
    const publish = page.getByRole('button', { name: 'Publish' }).first();
    await expect(publish).toHaveAttribute('aria-disabled', 'true');
    await expect(publish).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');
    await checkPage(page, 'role-editor-enabled', testInfo);
  });

  test('a publisher edits and publishes', async ({ page }, testInfo) => {
    await signIn(page, 'pub', '/sets/payments/');
    await openNavigation(page);
    await expect(page.getByRole('link', { name: /API Routes/ })).not.toHaveAttribute('aria-disabled', 'true');
    await expect(page.getByRole('button', { name: 'Publish' }).first()).not.toHaveAttribute('aria-disabled', 'true');
    await checkPage(page, 'role-publisher-enabled', testInfo);
  });

  test('a viewer who follows an editor link reads why, not "Page not found"', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/routes');
    await expect(page.getByRole('heading', { name: 'You cannot edit this deployment set' })).toBeVisible();
    await expect(page.getByText('Requires editor role. Your role on this set: viewer.')).toBeVisible();
    await expect(page.getByText('Page not found.')).toHaveCount(0);
    await checkPage(page, 'editor-link-as-viewer', testInfo);
  });

  test('a viewer still sees the overview and the traffic map, drawn from the current revision', async ({ page }) => {
    await signIn(page, 'vera', '/sets/payments/traffic');
    await expect(page.getByText('From the current revision')).toBeVisible();
    await expect(page.getByText('The managed console draws the configuration only. Live traffic is not shown.')).toBeVisible();
    await checkAccessible(page);
  });

  test('a global admin creates a deployment set and lands in it', async ({ page }, testInfo) => {
    await signIn(page, 'adm', '/');
    await page.getByRole('button', { name: 'New deployment set' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'New deployment set' });
    await dialog.getByRole('textbox', { name: 'Name' }).fill('Bad Name');
    await expect(dialog.getByRole('button', { name: 'Create' })).toBeDisabled();
    await dialog.getByRole('textbox', { name: 'Name' }).fill('payments');
    await dialog.getByRole('button', { name: 'Create' }).click();
    await expect(dialog.getByRole('alert')).toContainText('A deployment set with that name already exists.');
    await checkPage(page, 'new-set-taken', testInfo);
    await dialog.getByRole('textbox', { name: 'Name' }).fill('edge-eu');
    await dialog.getByRole('button', { name: 'Create' }).click();
    await expect(page).toHaveURL(/\/sets\/edge-eu\/$/);
    await expect(page.getByRole('heading', { name: 'This deployment set has no draft yet' })).toBeVisible();
    await checkPage(page, 'new-set-empty-draft', testInfo);
  });

  test('an editor sees the new-set button disabled with the role it needs', async ({ page }) => {
    await signIn(page, 'ed', '/');
    const button = page.getByRole('button', { name: 'New deployment set' });
    await expect(button).toHaveAttribute('aria-disabled', 'true');
    await expect(button).toHaveAccessibleDescription('Requires the global admin role.');
  });
});
```

- [ ] **Step 3: Update the U3m-a scenarios that said editing was not there**

In `apps/web-console/tests/e2e-managed-fake/managed.spec.ts`:

1. In the role loop (`for (const [user, role, reason] of [...])`) keep only the `vera` row: delete the `ed` and `publisher` rows (their behaviour is tested in `managed-write.spec.ts` now), rename the test to `a viewer sees editor entries disabled with the right reason, and Publish disabled`, and keep its body.
2. In `no entry of the sidebar inside a set that can be opened lands on Not found, and the ones that cannot say why`: change the expected list to `['Overview', 'Configuration', 'Activity', 'Settings', 'API Gateway', 'API Routes', 'Traffic map']` and delete the four lines that assert the traffic link is disabled (`const traffic = …` to `…not.toHaveAttribute('href', /.+/)`) together with the `await openNavigation(page);` before them. Before the sign-in line add `await stack.scenario('editing');` so the editors open on real documents. Rename the test to `no entry of the sidebar inside a set lands on Not found`.

- [ ] **Step 4: Run the browser suite**

Run: `cd apps/web-console && ZAAF_E2E_MANAGED_FAKE=1 pnpm exec playwright test --config playwright.managed-fake.config.ts 2>&1 | tail -30`
Expected: every scenario passes at the four widths (the scenarios marked one-width skip at the other three). A failure at 390 px in a screenshot step is a layout problem to fix in the page (Task 13's `ReviewDiff` and the dialogs are the likely places), not a reason to loosen `checkPage`.

If a label in this file differs from the one the components render, change the spec to the component's text, because the strings of Tasks 8 to 15 are the ones the tests of those tasks pin.

- [ ] **Step 5: Commit**

```bash
git add apps/web-console/tests/e2e-managed-fake
git commit -m "test(console): browser scenarios for editing, validating, publishing and the unknown outcome against the scripted fake"
```

---

### Task 18: Browser scenarios against the real control plane

Spec §21 (U3m-b exit), §24 (the console works against the real control plane, not only against a fake). The scripted fake of Tasks 16 and 17 proves what the console does with every answer a control plane can give; this task proves that the answers it expects are the ones the real control plane gives: PostgreSQL 17, the real `gateway_control`, and a real `gatewayd` as the validator. It is a smoke at one width (1440), like U3m-a's: states that are hard to produce are the fake's job.

**Files:**
- Create: `apps/web-console/tests/e2e-managed/helpers.ts`, `apps/web-console/tests/e2e-managed/publish.spec.ts`
- Modify: `apps/web-console/tests/e2e-managed/managed.spec.ts`

**Interfaces:**
- Consumes: the console of Tasks 5 to 15, `scripts/managed-real-stack.py` (unchanged: users `root` (global admin), `vera` (viewer), `ed` (editor), `pub` (publisher), `adm` (admin of `payments` only), `nobody`; `payments` created with generations 1 and 2 published through the API and a draft equal to generation 2 at version 2).
- Produces: `helpers.ts` (`test` with the policy gate, `signIn`, `loginAs`, `CSP`, `expectNoAxeViolations`), the scenarios.

State is shared: the real stack is not reset between tests. `publish.spec.ts` sorts after `managed.spec.ts`, so U3m-a's assertions on the two published generations still run first, and the scenarios inside `publish.spec.ts` run in order (`mode: 'serial'`) and say what state they leave behind.

- [ ] **Step 1: The nodes question (pre-coding item 4)**

Open `tests/integration/control_plane.py` (the C2 harness, class `ManagedNode`) and `python/managed-console/tests/real_stack.py`. The real stack starts the control plane's HTTP listener only; a node connects over gRPC with a client certificate from the test CA. Decide, and write the decision in the evidence README (Task 19):

- If `real_stack()` can be given the gRPC listener of the control plane and the test CA (the keys `real_stack` writes into its config show whether the section exists), start one `ManagedNode` from the stack script and add the scenario "a canary node receives the revision and reports it". The plan does not carry code for this: it depends on what the harness exposes, which is exactly what this step finds out.
- If it cannot be done in under an hour, do not force it. The scenarios below run with no node registered (which is also what the dialog's "No canary node is registered" sentence is for), and the happy-path node stays an open item in the evidence README. The canary path with nodes is covered in the browser by the fake stack and, against the real control plane, by Task 2's tests of the console server.

- [ ] **Step 2: Share the helpers**

Create `apps/web-console/tests/e2e-managed/helpers.ts` by moving, unchanged, the first part of `managed.spec.ts` (the `test` with the `cspGate` fixture, `CSP`, `loginAs`, `signIn`) and adding the axe call the smoke repeats:

```ts
import AxeBuilder from '@axe-core/playwright';
import { expect, test as base, type Page } from '@playwright/test';

/** `test` that fails on any Content Security Policy violation the page reports. */
export const test = base.extend<{ cspGate: void }>({
  cspGate: [
    async ({ page }, use) => {
      const violations: string[] = [];
      page.on('console', (message) => {
        if (/content security policy/i.test(message.text())) violations.push(message.text());
      });
      page.on('pageerror', (error) => violations.push(`Uncaught exception: ${error.message}`));
      await use();
      expect(violations, 'Content Security Policy violations or uncaught exceptions').toEqual([]);
    },
    { auto: true },
  ],
});

export const CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";

export async function loginAs(subject: string | null) {
  const response = await fetch('http://127.0.0.1:8197/idp', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ login_as: subject }) });
  if (!response.ok) throw new Error(`stack control answered ${response.status}`);
}

/** Signs in as `subject`; a test may call it for several users in a row, so it starts from a browser with no session. */
export async function signIn(page: Page, subject: string, path = '/') {
  await page.context().clearCookies();
  await loginAs(subject);
  await page.goto(path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

export async function expectNoAxeViolations(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
  expect(results.violations).toEqual([]);
}
```

In `managed.spec.ts` delete the moved code, import `{ CSP, expectNoAxeViolations, signIn, test }` from `./helpers`, keep the line `test.skip(process.env.ZAAF_E2E_MANAGED !== '1', …)`, and replace the inline axe block of the first test by `await expectNoAxeViolations(page);`.

- [ ] **Step 3: Update the U3m-a smoke that said the editors are disabled**

In `managed.spec.ts` replace the last test (`the editor family stays disabled for an admin, and the account menu signs out`) by:

```ts
test('the editors are open for an admin of the set, and the account menu signs out', async ({ page }) => {
  await signIn(page, 'adm', '/sets/payments/');
  await expect(page.getByText('Your role: Admin')).toBeVisible();
  await expect(page.getByRole('link', { name: /API Routes/ })).not.toHaveAttribute('aria-disabled', 'true');
  await page.getByRole('button', { name: /adm/ }).first().click();
  await page.getByRole('menuitem', { name: 'Sign out' }).click();
  await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
});
```

- [ ] **Step 4: Write the scenarios**

Create `apps/web-console/tests/e2e-managed/publish.spec.ts`:

```ts
import { expect, type Page } from '@playwright/test';
import { expectNoAxeViolations, signIn, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED !== '1', 'needs the real stack (set ZAAF_E2E_MANAGED=1)');
test.describe.configure({ mode: 'serial' });

const ROUTE_EDITOR = '/sets/payments/routes/echo-route/edit';
const draftStatus = (page: Page) => page.getByRole('status').filter({ hasText: 'Draft:' });

test('an editor edits, the real gatewayd validates, a publisher publishes generation 3', async ({ page, browser }) => {
  // The editor changes a host and the autosave stores it as draft version 3.
  await signIn(page, 'ed', ROUTE_EDITOR);
  await page.getByLabel('Hostnames', { exact: true }).fill('real-stack.example');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
  const publishAsEditor = page.getByRole('button', { name: 'Publish' }).first();
  await expect(publishAsEditor).toHaveAttribute('aria-disabled', 'true');
  await expect(publishAsEditor).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');

  // The publisher reads the same draft from the control plane, validates it with the real gatewayd and publishes it.
  const other = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const publisher = await other.newPage();
  await signIn(publisher, 'pub', '/sets/payments/configuration/review');
  const routes = publisher.getByRole('region', { name: 'Routes' });
  await expect(routes.getByText('/spec/routes/0/hostnames/0')).toBeVisible();
  await expect(routes.getByText('"real-stack.example"')).toBeVisible();
  await publisher.getByRole('button', { name: 'Validate' }).first().click();
  await expect(publisher.getByText('Valid', { exact: true })).toBeVisible();
  await expectNoAxeViolations(publisher);
  await publisher.getByRole('button', { name: 'Publish this draft' }).click();
  const dialog = publisher.getByRole('alertdialog', { name: 'Publish generation 3' });
  await expect(dialog.getByText('No canary node is registered: this goes to every node at once.')).toBeVisible();
  await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
  await expect(publisher.getByRole('heading', { name: 'Published as generation 3' })).toBeVisible();

  // Generation 3 exists and the draft now equals it: the review says there is nothing to publish.
  await publisher.goto('/sets/payments/configuration/revisions');
  await expect(publisher.getByRole('link', { name: 'Open revision 3' })).toBeVisible();
  await publisher.goto('/sets/payments/configuration/review');
  await expect(publisher.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
  await expect(publisher.getByText('The draft equals generation 3. There is nothing to publish.')).toBeVisible();
  await publisher.goto('/sets/payments/activity');
  await expect(publisher.getByRole('table', { name: 'Audit trail, newest first' }).getByText('Revision published').first()).toBeVisible();
  await other.close();
});

test('the real validator refuses a path with a query, names the pointer, and publishing waits', async ({ page }) => {
  await signIn(page, 'pub', ROUTE_EDITOR);
  await page.getByLabel('Path', { exact: true }).fill('/api?debug');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
  await page.getByRole('button', { name: 'Publish' }).first().click();
  await page.getByRole('button', { name: 'Validate' }).first().click();
  await expect(page.getByText('1 error')).toBeVisible();
  await expect(page.getByText('/spec/routes/0/matches/0/path/value')).toBeVisible();
  const publish = page.getByRole('button', { name: 'Publish this draft' });
  await expect(publish).toHaveAttribute('aria-disabled', 'true');
  await expect(publish).toHaveAccessibleDescription('The control plane found 1 error in this draft. Fix it first.');
  await expectNoAxeViolations(page);
  // Put the draft back so the tests after this one start from a valid draft.
  await page.goto(ROUTE_EDITOR);
  await page.getByLabel('Path', { exact: true }).fill('/api');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
});

test('two tabs of the same editor: the second save gets the conflict banner from the real control plane', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const first = await context.newPage();
  const second = await context.newPage();
  await signIn(first, 'ed', ROUTE_EDITOR);
  await second.goto(ROUTE_EDITOR);
  await expect(second.getByLabel('Hostnames', { exact: true })).toBeVisible();
  await first.getByLabel('Hostnames', { exact: true }).fill('first-tab.example');
  await first.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(first)).toContainText('Saved');
  await second.getByLabel('Hostnames', { exact: true }).fill('second-tab.example');
  await second.getByRole('button', { name: 'Save to draft' }).click();
  const banner = second.getByRole('alert').filter({ hasText: 'This draft was changed in another tab or window.' });
  await expect(banner).toBeVisible();
  await expectNoAxeViolations(second);
  await banner.getByRole('button', { name: 'Keep my changes and overwrite' }).click();
  await expect(draftStatus(second)).toContainText('Saved');
  await context.close();
});

test('roles: a viewer reads why an editor link is closed, and only a global admin creates a deployment set', async ({ page }) => {
  await signIn(page, 'vera', '/sets/payments/routes');
  await expect(page.getByText('Requires editor role. Your role on this set: viewer.')).toBeVisible();
  await expect(page.getByText('Page not found.')).toHaveCount(0);

  await signIn(page, 'adm', '/');
  const disabled = page.getByRole('button', { name: 'New deployment set' });
  await expect(disabled).toHaveAttribute('aria-disabled', 'true');
  await expect(disabled).toHaveAccessibleDescription('Requires the global admin role.');

  await signIn(page, 'root', '/');
  await page.getByRole('button', { name: 'New deployment set' }).click();
  const dialog = page.getByRole('alertdialog', { name: 'New deployment set' });
  await dialog.getByRole('textbox', { name: 'Name' }).fill('payments');
  await dialog.getByRole('button', { name: 'Create' }).click();
  await expect(dialog.getByRole('alert')).toContainText('A deployment set with that name already exists.');
  await dialog.getByRole('textbox', { name: 'Name' }).fill('edge-eu');
  await dialog.getByRole('button', { name: 'Create' }).click();
  await expect(page).toHaveURL(/\/sets\/edge-eu\/$/);
  await expect(page.getByRole('heading', { name: 'This deployment set has no draft yet' })).toBeVisible();
  await expectNoAxeViolations(page);
});
```

- [ ] **Step 5: Run the real-stack suite**

Run: `cd apps/web-console && ZAAF_E2E_MANAGED=1 PG_BIN=<bin directory of PostgreSQL 17> ZAAF_GATEWAYD=<path of the gatewayd binary> pnpm test:e2e:managed 2>&1 | tail -20`
Expected: the U3m-a smoke (4 tests) and the four scenarios above pass. If a message differs from the one asserted (for instance, the real control plane words a problem differently), the console shows `problemText(code)`, not the server's words, so the assertion belongs on the console's sentence; a code the console has no sentence for shows its neutral sentence with the code in it, which is a gap in `writeProblems` (Task 5) to fix there.

- [ ] **Step 6: Commit**

```bash
git add apps/web-console/tests/e2e-managed
git commit -m "test(console): browser scenarios for editing and publishing against the real control plane"
```

---

### Task 19: Documentation, evidence, CI and the final check

Spec §21 (U3m-b row: "documentation updates" is explicit for U3m-c, but a plan that changes what the product does must say so where operators and the next developer look), D22 (evidence), R13 (the 4 MiB measurement). This task changes no behaviour. It brings the documents in line with what Tasks 1 to 18 built, adds the new test files to the workflow, stores the browser evidence, and ends with the check of the whole plan against the spec row.

**Files:**
- Modify: `docs/OPERATIONS.md`, `python/managed-console/README.md`, `apps/web-console/README.md`, `docs/PROJECT_STRUCTURE.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/evidence/console-u3-managed/README.md`, `.github/workflows/managed-console.yml`, `.github/workflows/local-console.yml` (only if it does not already run `tests/test_diff_golden.py`; see step 4)
- Create/refresh: `docs/evidence/console-u3-managed/screenshots/<width>/` (the new states, taken by the suite)

- [ ] **Step 1: Operations**

In `docs/OPERATIONS.md` rename `## Managed console server (U3m-a)` to `## Managed console server (U3m-a and U3m-b)` and add after the last bullet of that section:

```markdown
- **Editing and publishing (U3m-b).** Editors, publishers and admins use the same console. The server forwards five more calls with the user's own token: create a deployment set (global admin), read and save the draft, validate it, publish it. Every one of them needs `X-ZAAF-Console: 1`, the CSRF token and the exact `Origin`; none is ever retried (a lost answer to a write is never sent a second time by the server). A body over 4 MiB is refused with 413, a write has 20 seconds and a read 10. The server refuses a publish that names a rollout mode with 403 `step_up_required`: until U3m-c, the console only publishes with the canary, and "no canary node registered" means every node gets it at once. Publishing, saving and creating are recorded by the control plane under the user's subject (`revision.publish`, `draft.update`), not by the console server.
- **What a user can lose.** The draft is saved to the control plane 0.8 seconds after the last edit. If the session ends before that, the unsaved draft is kept in that browser tab (`sessionStorage`, up to 8 hours, 2,000,000 characters, never sent anywhere and removed on sign-out, restore or discard) and offered back after the next sign-in. A draft the control plane holds is shared by every editor of the set: two editors see the conflict banner, not each other's cursors.
- **A publish whose answer is lost.** The console reads the revisions twice, 3 seconds apart, and says what it found. It never publishes a second time by itself. If it says it cannot tell, open Configuration > Revisions and look for a new generation before publishing again.
```

- [ ] **Step 2: The two READMEs**

In `python/managed-console/README.md`:

1. In **Forwarding**, replace the last sentence `Everything else is 404.` with: `Writes (set creation, `PUT` draft, validate, publish) have a 20-second deadline, are never retried, and a publish body that carries a `rollout` key is refused with 403 `step_up_required` until step-up exists (U3m-c). Everything else is 404.`
2. In **What the SPA must do**, add:

```markdown
- **A write is sent once.** The SPA sends `PUT draft`, validate and publish without retrying them. When a publish gets no answer, it reads the newest revisions twice, 3 seconds apart, and reports a new generation only when it is `expected + 1`, was published by the same user and carries the reviewed content hash. It sends the CSRF token of `GET /api/auth/session` with every write and never keeps it outside memory.
- **The held draft.** When a session ends while the browser holds edits the control plane does not have, the SPA stores the draft in `sessionStorage` of that tab (8 hours at most) and offers it back after sign-in. The entry holds the configuration document only.
```

3. In **Risks to know about** add: `- **R10** A draft kept in `sessionStorage` after a session ends is readable by any script of the same origin until the user restores or discards it. The CSP allows only the console's own scripts, and the entry never holds a token.` (use the next free number if R10 exists).

In `apps/web-console/README.md` add under the managed section: the commands `pnpm test:e2e:managed-fake` (now includes `managed-write.spec.ts`), `pnpm test:e2e:managed`, the fake stack's new control calls (`POST /scenario`, `GET /calls`), and `pnpm gen:validator` / `pnpm check:validator` / `pnpm check:chunks` from Task 4.

- [ ] **Step 3: Structure, plan, changelog, acceptance matrix**

`docs/PROJECT_STRUCTURE.md`, row `Managed console`: change `U3m-a: console server (…) and the read-only managed views;` to `U3m-a and U3m-b: console server (OIDC sign-in, sessions, allow-listed forwarder to the control plane, SPA), the managed views, and the editors, the review and the publish flow;` and add `contracts/diff/golden.json` to the list of files the row names.

`docs/IMPLEMENTATION_PLAN.md`, the bullet that starts `Managed dibagi menurut`: change `**U3m-b** editor + validate + diff + publish` to `**U3m-b** editor + validate + diff + publish (selesai; plan `plans/2026-12-21-console-u3m-b.md`)` and leave the checkbox for the whole bullet unchecked (U3m-c is not done).

`docs/DOCUMENTATION_CHANGELOG.md`, new section above the U3m-a one:

```markdown
## U3-managed, bagian b — 22 Desember 2026

- Console managed kini bisa mengedit draft (editor yang sama dengan console lokal, autosave dengan `If-Match`), validasi dengan `gatewayd` control plane, review diff pointer terhadap revisi saat ini, publish canary-only, "Use as draft", "Compare with draft" dan "New deployment set" (global admin). Console server menambah lima route ke allow-list (buat set, baca dan simpan draft, validate, publish). Rollback, publish immediate, halt, promote, kebijakan rollout dan step-up (U3m-c) belum ada.
- Diselaraskan: OPERATIONS, README console server dan web console, PROJECT_STRUCTURE, IMPLEMENTATION_PLAN, ACCEPTANCE_MATRIX; bukti browser di `docs/evidence/console-u3-managed/`.
```

Use the date of the commit in the heading, written like the heading below it (day, month name in Indonesian, year).

`docs/ACCEPTANCE_MATRIX.md`, after the line that starts `Bukti U3-managed, bagian a`, add:

```markdown
Bukti U3-managed, bagian b (U3m-b, edit, validate, diff dan publish canary; FR-25, FR-41, FR-58, NFR-08, NFR-11): `python/managed-console/tests` (allow-list, body guard, CSRF, mutasi tidak pernah diulang; real-stack `ZAAF_MANAGED_REAL=1`), `contracts/diff/golden.json` (Vitest dan `python/local-console/tests/test_diff_golden.py`), `apps/web-console` Vitest, `apps/web-console/scripts/test_managed_fake_stack.py`, Playwright `test:e2e:managed-fake` (empat lebar, outcome-unknown, konflik, matriks role) dan `test:e2e:managed` (stack nyata), screenshot dan pengukuran R13 di `docs/evidence/console-u3-managed/README.md`. Publish immediate, rollback, halt, promote, kebijakan rollout dan step-up (U3m-c) tetap planned.
```

and in the U3m-a evidence line change `Publish, rollback, kebijakan rollout, buat set dan step-up (U3m-b/c) tetap planned` to `Rollback, publish immediate, kebijakan rollout dan step-up (U3m-c) tetap planned`.

- [ ] **Step 4: The workflow**

In `.github/workflows/managed-console.yml`, job `fake-e2e`, add before the step `Playwright (managed fake stack)`:

```yaml
      - name: Tests of the scripted fake control plane
        working-directory: apps/web-console
        run: ../../python/managed-console/.venv/bin/python -m pytest -q -p no:cacheprovider scripts/test_managed_fake_stack.py
```

and add `"contracts/diff/**"` to both `paths` lists of the workflow. The golden fixture also runs in the local console's workflow: open `.github/workflows/local-console.yml`; if its pytest step runs the whole `python/local-console/tests` directory, `test_diff_golden.py` is already in it and `contracts/diff/**` only needs to be in that workflow's `paths`; if it lists files, add the new one. The web workflow runs `pnpm build` (which now includes `gen-validator --check` and `check-chunks`) and the Vitest suite.

The workflow has not run in CI (GitHub Actions is blocked by billing); the evidence README says so and claims no CI result.

- [ ] **Step 5: Run everything once, on one machine, and store the evidence**

```sh
cd apps/web-console
pnpm install --frozen-lockfile
pnpm build 2>&1 | tail -6                                   # validator check, tsc, vite build, chunk budget
pnpm exec vitest run 2>&1 | tail -6
pnpm exec eslint src && pnpm typecheck
../../python/managed-console/.venv/bin/python -m pytest -q -p no:cacheprovider scripts/test_managed_fake_stack.py
(cd ../../python/managed-console && .venv/bin/python -W error -m pytest -q)
(cd ../../python/local-console && python -m pytest tests/test_diff_golden.py -q)
ZAAF_E2E_EVIDENCE=1 ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake 2>&1 | tail -12
ZAAF_E2E_MANAGED=1 PG_BIN=<bin of PostgreSQL 17> ZAAF_GATEWAYD=<gatewayd> pnpm test:e2e:managed 2>&1 | tail -8
(cd ../../python/managed-console && ZAAF_MANAGED_REAL=1 PG_BIN=<bin of PostgreSQL 17> ZAAF_GATEWAYD=<gatewayd> .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py)
```

Expected: every command passes; the build prints `Main chunk NNN.NN kB, within the 790 kB budget.`; the fake-stack run lists the new scenarios at four widths. Commit only the screenshots that show a screen that changed for a reason (new states: `review-valid`, `review-invalid`, `publish-result`, `held-draft-prompt`, `session-ended-unsaved`, `role-editor-enabled`, `role-publisher-enabled`, `editor-link-as-viewer`, `new-set-taken`, `new-set-empty-draft`), not the ones that differ by a pixel.

- [ ] **Step 6: The evidence README**

In `docs/evidence/console-u3-managed/README.md`: retitle `# Evidence: managed console, U3m-a and U3m-b`; update the run line (the command, the count of tests and screenshots per width that the run printed, the date, the versions of Playwright, Chromium, Node and Python); add the new files to the table of names (the ten above, one row each); change the sentence "An entry that cannot be opened (Traffic map) is shown disabled with its reason." to say that every entry can now be opened; replace the "Not covered here" paragraph's first sentence with `Rollback, publish without a canary, halt, promote, the rollout policy editor and step-up (U3m-c);`; and add two sections:

```markdown
## Measured for the review page (R13)

The pointer diff of a 4 MiB document against a 4 MiB document that differs in every string value ran in <N> ms in Chromium on <machine> (the `pointerDiff` performance case of `src/managed/pointerDiff.test.ts` prints its own time under Node: <N> ms). The page builds the first 200 changes of each group and offers the rest on request, so the first paint does not wait for the full list. No worker was needed at this size; if the numbers on the owner's machines are worse than 1 second, take the owner decision "diff in a worker" listed in the plan.

## Bundle size

Main chunk `index-*.js`: <before> kB at 9681adf, <after> kB now (budget: 790 kB, checked by `pnpm check:chunks`). The managed chunk `managedRoutes-*.js` is <size> kB. The standalone schema validator is <where it ended up: in the main chunk / in its own chunk>. `grep -c "new Function" dist/assets/*.js` prints 0 for every chunk.

## What the nodes scenario covered

<Record here the outcome of Task 18 step 1: either "a real managed node was started by the real-stack script and reported generation N" or "the real stack has no node; the canary path with nodes is covered against the scripted fake, and by the control plane's own distributor tests".>
```

Fill the `<…>` places from the run's output; leave nothing in angle brackets in the committed file.

- [ ] **Step 7: The check of the plan against the spec, then commit**

Walk the U3m-b row of spec §21 once, and write the answer in the pull request, not in a file:

| Spec §21, U3m-b | Where |
|---|---|
| Mutating allow-list for set creation, draft, validate and canary-only publish | Tasks 1, 2 |
| Managed adapter over `ConsoleApi` so editors, Overview and autosave work per set | Tasks 5, 7, 9 |
| The empty-draft flow | Task 9 |
| Review & publish: client diff, validation badge and hash, publish gating and dialog, result card, fleet progress | Tasks 6, 10, 11, 12, 13 |
| The conflict and outcome-unknown handling of §9 | Tasks 5, 12, 13, 17 |
| "Use as draft" | Task 14 |
| "New deployment set" | Task 15 |
| The same suites extended; real-stack scenarios for edit, validate, canary publish with fake nodes, conflicts and a role matrix | Tasks 2, 16, 17, 18 |
| Carry-overs from U3m-a | Tasks 3 (file sizes, abort signals, dead code), 4 (CSP test, chunk), 8 (redirect), 9 (permission notice), 11 (fail-closed reads) |

```bash
git add docs python/managed-console/README.md apps/web-console/README.md .github apps/web-console/package.json
git commit -m "docs(console): U3m-b in the operations notes, the READMEs, the plan, the changelog, the acceptance matrix and the evidence"
```

---

## What this plan could not verify

Written without running any build or test (the machine was short of disk). The first run of each task is the verification; these are the places most likely to need a correction:

1. **Exact labels and roles in the existing local editors.** The browser scenarios use the labels of the local console's route editor (`Hostnames`, `Path`, `Save to draft`, the `Draft:` status region). Tasks 9 and 17 assume they are unchanged when the editors run under the managed boundary.
2. **`react-aria-components` behaviour of `Dialog role="alertdialog"` with a nested `<form>`** (Task 15): focus order and Enter-to-submit are tested in jsdom and in the browser scenario, but a different react-aria version may need `autoFocus` on a different element.
3. **How the real control plane words refusals** (Task 18): the console shows its own sentence per code, so the assertions are on those sentences; a code with no sentence is the sign of a gap in `writeProblems`.
4. **Whether the C2 node harness can be reused from the real-stack script** (Task 18, step 1). The plan says what to do either way.
5. **The size of the main chunk after the standalone validator** (Task 4): the budget check fails the build above 790 kB; the fallback (own chunk) is an owner decision below.
6. **Timing of the 3-second reconcile against a slow control plane commit** (Task 12): the console can report "No new generation was created" while a slow commit finishes afterwards. The fake covers the fast and the missing cases only.
7. **Golden fixtures and numbers** (Task 6): JSON cannot tell `1` from `1.0`, so the shared cases avoid that one difference between Python's and JavaScript's numbers.

---

## Spec conflicts and decisions for the owner

Each item says what the plan did, so it can proceed, and what the plan recommends. Nothing here was decided silently: the first group is where the plan departs from, or adds to, the spec; the second is a choice the spec leaves open.

### Where the plan differs from the spec

1. **`LocalSyncProvider` is not "unchanged" (spec §24, §8).** The spec expects the local provider to work over an adapter as it is. It cannot: it starts with "saved" and would never write the bundled example into an empty draft, and it cannot tell that a restored browser draft is not what the server holds. The plan adds one optional prop, `initialServerJson` (Task 7), with `undefined` keeping today's behaviour exactly. Recommendation: accept; the alternative is a second sync provider for managed mode, which duplicates the conflict logic.
2. **A draft that is not saved when the session ends (spec §6.4 assumed an in-page sign-in).** The identity provider's sign-in is a full-page redirect, so React state is lost. The plan keeps the unsaved draft in `sessionStorage` of the tab and offers it back (Task 8). Alternatives: a pop-up sign-in (the identity provider and the CSP must allow it, and it adds a second flow to every deployment), or losing at most the last 0.8 seconds of edits plus anything unsaved when the control plane was down. Recommendation: the `sessionStorage` hold, as built. The owner should know the draft document sits in the browser tab's storage until restored, discarded or the tab closes.
3. **Canary-only is enforced by the console server, with the code `step_up_required` (spec §5.3).** The spec asks for immediate publish to need step-up and U3m-c to build step-up. Until then the server refuses any publish body with a `rollout` key (403), so the control plane's admin-only immediate mode cannot be reached through the console by mistake or by a script using the cookie. Recommendation: keep; rename the code if the owner prefers a name that does not mention step-up before it exists.
4. **Two readings of "validated" (spec §9).** The header badge shows the validation of the saved draft version, while the control plane decides by content hash (a draft edited back to a validated content is validated again). The publish gate uses the hash; the badge says which version it was checked at. Recommendation: keep both and show the short hash next to the badge, as built.
5. **The write deadline is 20 seconds for every write, `PUT draft` and set creation included (the spec names 20 s for validate, publish and rollback only).** A 4 MiB draft write on a slow database deserves the same room. Recommendation: 20 s for every write.
6. **Viewers see Overview and the traffic map from the current revision (spec §8 says "from the draft").** A viewer cannot read the draft (editor role). The plan draws those two pages from the current revision for viewers and labels them so. Recommendation: accept.
7. **The review diff has no worker (spec R13).** The plan builds the first 200 changes of each group, offers "Show all N changes" and prints a size note above 1 MiB; it measures a 4 MiB case in Task 6 and records it in the evidence. Recommendation: no worker unless the measurement is above 1 second.
8. **The canary count needs every page of nodes.** The dialog says how many canary nodes get the revision first; with more than one page of nodes the count is read from all pages, and if any page fails the dialog says the nodes "could not be counted" instead of guessing. Recommendation: accept; the alternative is a server-side count that the control plane does not offer.
9. **Python and JavaScript numbers (`1` versus `1.0`).** The pointer diff is shared with the local console through a golden file, which cannot contain that difference. A draft that differs only by `1` versus `1.0` shows as no change in the browser while the control plane may hash them differently. Recommendation: accept; it needs a hand-edited document to happen.
10. **The standalone validator may not fit the main chunk.** If the generated code puts the main chunk over 790 kB the plan stops and asks for "move the validator to its own chunk" (the first validation then waits for a small download). Recommendation: take that fallback if it comes to it, not a bigger budget.

### Choices the spec leaves open

11. **The header button is labelled "Publish" and opens the review.** The publish itself is a button on the review page, so a publisher always sees the diff first. Recommendation: keep.
12. **A saved draft that is not shaped like a gateway configuration.** The editors cannot open it; the plan offers "Start from the example" or "from the current revision" behind a confirmation that says the old draft is not kept. Recommendation: keep; there is no way to show a non-configuration in the editors.
13. **"Use as draft" is an ordinary edit of the draft** (a `replace` action saved by the autosave with the same `If-Match`), not a new endpoint. It cannot disagree with the sync state, but it is not atomic with a publish by someone else: the usual conflict banner covers that. Recommendation: keep.
14. **The reconcile window after a publish whose answer is lost is 3 seconds and two reads.** A control plane that commits more than 3 seconds later is reported as "No new generation was created" while the revision then appears. The text tells the person to open the revisions list when in doubt and the console never publishes again by itself. Recommendation: keep; a longer window makes the common case (the answer was lost, the commit is done) wait longer.
15. **Secret masking in the diff and in the revision JSON is by key name** (`key`, `secret`, `token`, `password` and similar, as the local console does). It can mask an innocent field called `key` and cannot mask a secret stored under a harmless name. The page says so. Recommendation: keep; a per-field schema annotation is U4 work.
16. **Canary publish with a real node in the real-stack suite** is planned as conditional (Task 18, step 1). If the node harness cannot be started from the stack script, that scenario is recorded as open and the canary path is covered against the scripted fake. Recommendation: accept the fake coverage for this milestone and schedule the real node for U3m-c, where the rollout scenarios need nodes anyway.
17. **The draft boundary does not replace the shell once it has answered (decided after the Task 9 review).** The first version blanked the page, header and set switcher included, when the draft could not be read or opened, which locked a person with a malformed saved draft (an admin who needs a roll back, for one) out of Revisions and Rollouts until they replaced the draft. Now the failure and the "start again" choice are drawn in the page area, a viewer falls back to no configuration with Try again, the read is retried by itself (5 s, then longer, up to a minute) until it answers, and replacing the old draft stays a confirmed choice. Two things are full-page on purpose: the first load (and the load of the draft of a newly promoted editor), and the question about edits kept across a sign-in, because the choice between them has to come before the editors mount; a person with such edits and a malformed saved draft answers that question first. Recommendation: keep.
18. **The "access refreshed" message belongs to the root (decided after the Task 9 review).** A viewer who is promoted and refreshes gets the draft of an editor, which replaces the page; the confirmation is kept above the boundary so it is still shown, and is dropped when the person moves to another address. Recommendation: keep.
