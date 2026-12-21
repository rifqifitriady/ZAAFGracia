# ZAAF Gracia — Console U3: local Apply and runtime integration

Date: 2026-12-13. Status: decisions taken by the owner (2026-12-13) and controller; to be reviewed by the controller.
Builds on: U2 (merged: `python/local-console`, `apps/web-console/src/local`), V6 (atomic reload and admin socket, specced in `2026-12-13-core-v6-v7-v8-design.md` §3, plan `plans/2026-12-13-core-gateway-v6.md`) and V7 (optional: status and metrics). Sources: `docs/IMPLEMENTATION_PLAN.md` U3, `docs/ui/WEB_CONSOLE_DESIGN.md` §6, §9, §11, §12, `docs/TECHNICAL_DESIGN.md` §8, §9, §16, §17, ADR-004/005/017, `docs/PRD.md` FR-15/18/25/27, NFR-08/11.
Scope: U3 targets **local mode only** (one `zaaf-console` and one `gatewayd` on the same host). Managed publish, rollout and RBAC are specified in `2026-12-16-console-u3-managed-design.md` (U3-managed) and built on the C-series; U3 defines the UI contract (states, result card) that they reuse. U3 builds nothing in the Rust gateway and changes no config schema.

## 1. Decisions

| Decision | Choice |
|---|---|
| Managed config directory | `zaaf-console` runs as its own user in group `gateway` and owns `/etc/gateway/managed/` (mode 2750, setgid). It holds only the live file `gateway.json` (0640 `zaaf-console:gateway`). gatewayd's `--config` points there. `/etc/gateway` itself stays 0750 `root:gateway`, so the gateway user cannot rewrite its own config. **Cross-dependency (V8):** the installer and unit need an option to create this directory and point `--config` at it; until it ships, U3 documents the layout and an example unit but does not package `zaaf-console`. Dev mode (console and gatewayd as one user, one directory) uses the same pipeline. |
| RESTART_REQUIRED changes | Blocked by default (409 `restart_required` with pointers). The operator may explicitly choose "Write file, restart pending": the file is written, no reload is sent, state `restart_pending`. The console never restarts or signals the service. |
| Re-auth | Apply and Rollback need the password in the confirm dialog when the last sign-in or re-auth is older than 10 minutes. A missing or wrong password returns **403** (`reauth_required` or `reauth_failed`), never 401, because 401 ends the browser session (`endsSession`). |
| Gateway down | If the admin socket is unreachable (missing, refused, permission denied) at Apply or Rollback: refuse and write nothing. |
| Retention | Last 20 applied revisions kept (never fewer than 5). Audit log of applies at 10 MiB × 5 files with a hash chain. |
| Source ownership (ADR-004) | While Apply is enabled the console is the only writer of the live file. It detects outside edits by sha256 and refuses to overwrite until the operator chooses "Adopt live file". GitOps users should not enable Apply and keep using `gatewayd reload`. |
| Apply enablement | Off unless the console is started with both `--config FILE` (the file gatewayd serves) and `--admin-socket PATH`. Neither path is ever accepted from an HTTP request. Without them U2 behaviour is unchanged. |
| Transport | A minimal HTTP/1.1 client over `asyncio.open_unix_connection` (no new dependency) with three fixed requests. No generic proxy, no shelling out to `gatewayd reload` (its exit codes merge 409/422 and 503/504, which the UI must tell apart). |
| ACK | "Active" is shown only after `GET /v1/status` returns `config_sha256` equal to the sha of the bytes written and a generation equal to the one the reload answered. The reload response alone is not an ACK. A "request sent" toast is never shown as success. |
| Out of scope | RBAC, managed publish (U3-managed, `2026-12-16-console-u3-managed-design.md`), health-based auto-rollback, restarting the service, telemetry views (U4). |

## 2. Shared integration contract

**Dependencies to verify after V6 and V7 merge** (the console codes against the V6 plan; fix the console, not the gateway, on a mismatch unless the item is marked blocking):
- **Blocking:** `/v1/status.config_sha256` is the SHA-256 of the raw file bytes (V6 plan `config_file::load_with_digest`). If V6 ships a canonical-JSON hash instead, ACK falls back to `generation` plus `last_reload.result == "ok"` and the sha check is weaker; raise it before U3 coding.
- Status field names: V6 plan uses `activated_at_ms` and `last_reload.at_ms`; the V6-V8 spec says `activated_at` and `last_reload.at`. The plan wins; check merged `admin.rs`.
- Reload problem+json codes: 422 `CONFIG_INVALID`, 409 `RESTART_REQUIRED`, 409 `reload_in_progress`, 503 `not_ready`, `shutting_down`, `busy`, 504 `prepare_timeout`, 500 `internal`; 200 body `{generation, previous, changed, warnings[]}`; `errors[]` items `{code, pointer, message}`. Unknown codes map to a generic failure and are logged.
- Shapes of `listeners` (untyped JSON in the plan), `capabilities` (list of strings), `retained_generations[{generation, pinned, draining}]`, `last_reload.result` (`ok, invalid, restart_required, busy, not_ready, shutting_down, timeout, internal`). The console renders unknown fields as absent, never as errors.
- Socket facts: 0660 group `gateway` in `/run/gateway` (0750), 35 s client wait, 8 connections, `Connection: close`, 8 KiB head.
- The restart-required rules (listener count, id, address, protocol, `http2`, TLS cert/key paths, `admin.socket_path`, `telemetry.metrics_address`) are **duplicated in the console as an advisory pre-check** and can drift from Rust; the gateway stays the authority. A future V6 dry-run (check-only against a candidate file) would remove the write-then-revert flow and the pre-check.
- V7 (`/metrics`, `gatewayd_*` series) is not a U3 dependency; only `telemetry.metrics_address` is read from config for U4.

**Console API** (all under `/api/console`, same-origin, `X-ZAAF-Console: 1`, `Content-Type: application/json`, bodies `extra=forbid`, errors are Problem Details with `code`, `request_id`, `errors[{code, pointer, message}]` and no config values):

| Endpoint | Purpose |
|---|---|
| `GET /runtime` | Reachability, readiness, active generation and sha, listeners, retained generations, last reload, sync flags. |
| `POST /apply` | Body `{operation_id (UUID), draft_version, password?, acknowledge?: "restart_pending"}`, header `If-Match: "<draft version>"` (428 missing, 412 stale). |
| `GET /apply/{operation_id}` | The stored result; used after a dropped connection (an apply can take about 45 s). |
| `POST /rollback` | Body `{operation_id, history_id, password?, acknowledge?}`, header `If-Match: "<applied seq>"`. |
| `GET /history` | Applied revisions, newest first. |
| `GET /activity` | Audit records (paged, filter by kind and result). |
| `POST /adopt-live` | "Adopt live file as base": resets the base to the live bytes, draft kept, audited. |
| `GET /context` | `capabilities.apply` becomes `{enabled, reason}`; `runtime_connected` = reachable and ready. |

**Terminal states** (the `state` field is the truth; HTTP status is only for request errors, terminal states return 200): `active`, `rejected` (old snapshot still active), `restart_pending`, `unverified` (reload answered but status shows a different sha), `unknown` (outcome not determinable), `inconsistent` (revert failed). Apply response: `{operation_id, kind, state, draft_version, sha256, previous_sha256, generation:{before, after}, changed, warnings[], problems[{code, pointer, message}], file_reverted, runtime:{ready, activated_at_ms}, audit_id}`. The same `operation_id` replays the stored result and never applies twice.

**State model.** Three things are shown separately (IP U3): **Draft** (console, version), **Desired** (the live file and `applied.json`) and **Active** (runtime sha and generation). Derived flags: `in_sync`, `file_ahead_of_runtime`, `restart_pending`, `drift` (live file sha differs from `applied.json`), `stale` (last poll older than 15 s, generation went down or `activated_at_ms` changed, i.e. gatewayd restarted). Generations are process-local (reset to 1 on restart), so history identity is sha256 plus `operation_id`, never the generation.

## 3. U3a: backend (`python/local-console`)

New modules: `apply_file.py` (serialise, backup, atomic write), `admin_client.py` (socket client), `applier.py` (pipeline and state machine), `history.py`, `audit.py`; edits to `app.py`, `cli.py`, `api_console.py`, `gatewayd.py`, `sessions.py`.

### 3.1 Files and atomic write
- State directory (0700): add `applied.json` (`{seq, sha256, generation_seen, applied_at, history_id}`, replaces the startup file as the diff base in apply mode), `history/<ts>-<sha12>.json` (0600, config bytes only), `audit.jsonl`, `apply.lock`.
- Serialise the draft once with `json.dumps(indent=2, ensure_ascii=False, allow_nan=False)` plus a newline, giving bytes `B` and `sha = sha256(B)`; refuse over 4 MiB (the gatewayd cap). `GatewaydRunner.check` changes to take bytes, so the bytes validated, shown (sha), written and later confirmed by the runtime are identical.
- Procedure: copy the current live bytes to `history/` (fsync) → `mkstemp` in the live directory through a dir fd → write, fsync → `fchmod`/`fchown` to the live file's mode and group → `os.replace` with `dir_fd` → fsync the directory. Files are created `O_EXCL`, no symlink following. Refuse if the target is not a regular file or changed since `applied.json`. Gatewayd reads the file only on a reload request, and rename means it never sees a partial file.
- Startup binding check: `realpath(--config)` is a regular file, `--admin-socket` is `S_ISSOCK`, and `sha256(file)` equals `/v1/status.config_sha256`. A mismatch disables Apply with reason `live_file_mismatch`. A differing `spec.admin.socket_path` in the file is a warning.
- A single-file bind mount makes `rename` fail with EBUSY: detect it and tell the operator to mount the directory.

### 3.2 Admin socket client
- Fixed requests: `GET /health/ready`, `GET /v1/status`, `POST /v1/reload`. `Connection: close`, 1 MiB response cap, connect timeout 2 s, reload read timeout 35 s (30 s prepare plus 5 s JWKS prefetch). A new connection per call, because gatewayd replaces the socket on restart.
- The `GET /runtime` handler caches for 2 s and allows at most 2 concurrent socket calls (the gateway allows 8). The browser polls every 5 s while Overview or Gateways is visible.
- `EACCES` maps to `socket_permission_denied` (hint: service user must be in group `gateway`); `ENOENT` and `ECONNREFUSED` map to `gateway_unreachable`. Both are caught by the pre-write probe, so they never leave a changed file.
- Group membership allows reload and status only (reload takes no path), not file writes; the two privileges are held separately by design.

### 3.3 Apply pipeline
One apply or rollback at a time (`asyncio.Lock` plus `flock(apply.lock)`), else 409 `apply_in_progress`. The draft `(version, document)` is snapshotted under the draft lock; later edits only affect the next diff. Preconditions run in order and any failure writes nothing:
1. Session active and re-auth satisfied: a `reauth_at` timestamp is added to `Session`; verify with `AuthStore.verify` and `LoginThrottle` (key `apply:<user>`). Failure is 403.
2. `If-Match` equals the draft version (412 `version_conflict`).
3. `gatewayd check` on `B` is clean (422 `draft_invalid`, same error mapper as Validate).
4. Runtime probe: reachable, ready, not shutting down (else 503 `gateway_unreachable`, `socket_permission_denied`, `gateway_not_ready`). Record `generation_before` and the active sha.
5. Drift: `sha256(live file)` equals `applied.json.sha256` and the active sha (else 409 `live_config_drift`, UI offers "Adopt live file").
6. `restart_pending` flag clear (else 409 `restart_pending`; it clears when the operator restarts gatewayd and the active sha equals the file sha).
7. Restart-required pre-check of `B` against the applied document. A hit returns 409 `restart_required` with pointers, unless `acknowledge: "restart_pending"`; then steps 8-9 write the file, skip the reload and end in `restart_pending`.
8. Append audit record `started` (fsync), then backup and atomic write.
9. `POST /v1/reload`, then `GET /v1/status`, then the final audit record and `applied.json` update (`seq` +1).

Outcome mapping:
- **active**: reload 200 and status shows `config_sha256 == sha` and generation equal to the response. A different sha gives **unverified** (another actor intervened), no success claim. `changed:false` with a different sha is shown as an anomaly.
- **rejected**: 422, 409 `RESTART_REQUIRED` (gateway disagrees with the pre-check), 503 `not_ready`/`shutting_down`, 504 `prepare_timeout`, 500. The old snapshot is still active, so the console restores the previous bytes by the same atomic write (no reload) and sets `file_reverted: true`. Problems keep their pointers into the draft document.
- 409 `reload_in_progress` or 503 `busy`: retry the reload 3 times at 2 s, then revert and report rejected with `busy`.
- Socket error or timeout after the request left: **unknown**. Do not revert blindly: poll status for up to 10 s; sha equal to `B` is active, equal to the old sha is revert and rejected, anything else stays unknown with a "Check status" action.
- Revert failure: **inconsistent**; applies are refused until resolved, and the message names the `history/` file to restore.
- On console restart a dangling `started` record is reconciled by comparing status sha and file sha, then closed as `interrupted`.
- Disk full or EPERM on write: 500 `file_write_failed`, backup kept, nothing reloaded.

### 3.4 Rollback
`POST /rollback` runs the same pipeline with the bytes from `history/`. Default target is the previous successfully applied revision; the list allows older ones. It re-runs `gatewayd check` (a binary upgrade can invalidate an old revision) and the restart-required pre-check against current state, and it creates a new generation (ADR-005, no generation downgrade). `If-Match` carries the applied `seq`, so two tabs cannot roll back twice. The draft is untouched; the diff becomes draft versus the rolled-back base.

### 3.5 Audit and security
- `audit.jsonl` (0600, append-only, fsync per line, 10 MiB × 5 rotation), each line carrying `prev_hash` (tamper detection, not a security boundary). Kinds: `apply`, `rollback`, `adopt_base`, `apply_refused` (post-auth precondition failures), `reauth_failed`. Fields: timestamp, id, `operation_id`, user, draft version, sha before and after, generation before and after, state, HTTP status, problem codes and pointers, `file_reverted`, duration. Never config bodies, passwords, session ids or messages that carry values. It is not transactional with the file write, so the `started`/outcome pair plus startup reconcile stand in.
- Kept from U2: loopback only, Host/Origin allow-list, `X-ZAAF-Console: 1` on mutations, `SameSite=Strict` HttpOnly cookie, no token in localStorage. Added: `operation_id` format validation, `extra=forbid`, every mutation needs If-Match or `operation_id`, fixed paths from the CLI only.
- Residual: whoever controls the console session can change live traffic, which matches TD §9 (reload equals change privilege). No RBAC in U3 (IP U3 mentions it; local single admin, C1 owns it), and U3 must not be described as meeting FR-18.

## 4. U3b: console UI (`apps/web-console/src/local`, `api`)

- **Header:** the disabled Apply and "Requires runtime apply (U3)" become a real button. Disabled reasons use `aria-describedby`: started without `--admin-socket`, gateway unreachable, draft invalid or not validated for this version, unsaved edits, no changes versus applied, drift, restart pending. The runtime badge comes from `/runtime` (ready, not ready, unreachable, restarted).
- **Configuration page** (`/configuration`, no longer planned), tabs **Review & apply** (diff grouped by routes, upstreams, policies; before and after per pointer; "needs restart" badges; validation badge with the sha; Apply) and **History** (time, user, sha, result, Roll back). Apply opens a confirm dialog (change count, restart-pending notice, password field when re-auth is due, the explicit "Write file, restart pending" choice only for restart-required changes), then an `aria-live` progress strip (Validating, Writing, Reloading, Verifying), then a result card per terminal state: Active (generation, warnings with pointer links into the editor field), Rejected (problems, "previous file restored"), Restart pending (instructions), Unverified and Unknown (Check status), Inconsistent (blocking). Partial, pending and stale never render as success (WEB_CONSOLE_DESIGN states).
- **Gateways page** (`/gateways`): readiness and reasons, version, generation, activated time, sha, listeners, retained generations and draining, last reload with problems, Draft / Desired / Active columns with a sync badge, poll indicator and Refresh. Read-only: no restart or reload-only button.
- **Activity page** (`/activity`): audit table with filters and a detail drawer. Read-only.
- **Overview and `LocalBanners`:** runtime card; banners for restart pending, file ahead of runtime, drift (with "Adopt live file"), inconsistent.
- **Plumbing:** `ConsoleApi` gains `getRuntime`, `apply`, `getApplyOperation`, `rollback`, `getHistory`, `getActivity`, `adoptLive`, all through `guardSession`; a 403 from re-auth must not end the session. New `types.ts` shapes, `strings.ts` and an `applyErrors.ts` code map, `fakeApi` states. `Gateways`, `Configuration`, `Activity` leave `plannedItems`; `Settings` stays planned. Example mode (U1) keeps no Apply.

## 5. Testing

- Python unit: atomic write (crash between steps, EBUSY, symlink target, size cap, `O_EXCL`), serialisation determinism and sha, every outcome mapping against a fake admin socket (200, 422, 409 both kinds, 503 variants, 504, 500, timeout after send, socket dropped, EACCES, ENOENT), revert and inconsistent paths, restart-pending gating, drift, idempotent `operation_id`, lock contention, audit chain and rotation, startup reconcile, re-auth (due, not due, wrong password gives 403 and keeps the session), redaction (canary secret never in audit, logs or errors).
- Integration against a real V6 `gatewayd`: apply, rejected 422 (bad cert path that static `check` cannot see) with revert, restart-required block and acknowledge, gatewayd killed mid-apply, socket mode 0000, rollback, two-tab conflict, outside edit then Adopt, `changed:false` anomaly.
- Frontend (Vitest): each terminal state and disabled reason, `endsSession` unaffected by 403, no success text before ACK. Playwright e2e on the same real stack, axe plus keyboard and zoom checks (NFR-11), real screenshots stored apart from concept PNGs (IP U3).

## 6. Out of scope and risks

- Out of scope: managed apply, rollout and RBAC (C1-C3, U4); restarting or signalling the service; health-based auto-rollback; certificate hot rotation; a dry-run endpoint (a V6 follow-up that would remove write-then-revert); `zaaf-console` packaging (V8 follow-up above).
- Risk: write-then-reload leaves a prepare-invalid file on disk for up to about 35 s; a gatewayd restart or SIGHUP in that window would load it (`ExecStartPre` runs only static `check`). The immediate revert mitigates, not eliminates.
- Risk: static `check` cannot see cert, key, CA or plugin files, so some applies are rejected by prepare; this is expected and reported with pointers.
- Risk: the restart pre-check duplicates Rust logic and can drift; the gateway's own 409 is the backstop.
- Risk: `restart_pending` blocks further Apply and Rollback until gatewayd restarts, so an operator who regrets that choice must fix the file by hand or restart.
- Risk: an applied config can be healthy in the gateway and still break upstreams; U3 reports, it does not roll back by itself.
- Risk: the audit log is local and wall-clock stamped; ordering uses `seq`. Two console instances on one state dir are excluded by `flock`.
- Source-document notes: V6-V8 spec and V6 plan disagree on `/v1/status` field names (plan wins, see §2). IP U3 lists RBAC, which is deferred to C1; FR-15/FR-18 describe managed publish and audit semantics, of which local U3 delivers only the user-visible subset.

## 7. Definition of done

U3a and U3b: unit, integration and e2e tests pass locally and in CI against a real V6 `gatewayd`; every item in the §2 verification list is checked against merged V6 and V7 code and recorded; no UI path shows success before runtime ACK; Apply is off without `--config` and `--admin-socket`; README and `python/local-console/README.md` describe the directory layout, group membership and the example unit; real screenshots and e2e evidence are stored apart from concept PNGs; final whole-branch review clean.
