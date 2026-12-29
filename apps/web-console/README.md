# ZAAF Gracia web console

Browser console for editing one draft `GatewayConfig`, following `docs/ui/DESIGN_SYSTEM.md` and
`docs/ui/WEB_CONSOLE_DESIGN.md`. It runs in two modes:

- **Local console (U2)** when served by `zaaf-console` ([python/local-console](../../python/local-console/README.md)):
  sign-in, the draft is saved on the server (autosave with `If-Match`; a conflict banner offers
  "Reload server draft" or "Keep my changes and overwrite"), **Validate** shows Rust compiler errors
  on the same fields as the schema check, and **Explain** shows which route a request selects.
  Without `--admin-socket` it is **not connected to any running gateway** and Apply is disabled.
- **Apply mode (U3)** when `zaaf-console` also runs with `--admin-socket` (needs gatewayd V6 or newer):
  the console reviews, applies and rolls back the live configuration and shows the running gateway.
  See [Apply in local mode](#apply-in-local-mode-u3).
- **Example mode (U1)** when no local console API answers, for example `pnpm dev` alone: the
  bundled example in memory; Validate, Explain and Apply are disabled.

```sh
pnpm install
pnpm dev            # http://localhost:5173
pnpm test           # unit and component tests (Vitest)
pnpm test:e2e       # Playwright at 1440/1024/768/390 px with axe checks (example mode)
pnpm test:e2e:local # Playwright against zaaf-console + gatewayd (needs both built; see below)
ZAAF_E2E_APPLY=1 pnpm test:e2e:apply # Playwright for Apply against zaaf-console + a gatewayd with an admin socket
pnpm test:e2e:traffic # live traffic against a running gatewayd with loopback metrics (see below)
ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake # managed console against a scripted fake stack, four widths (see below)
ZAAF_E2E_MANAGED=1 pnpm test:e2e:managed # managed console against the real control plane and gatewayd, one width (see below)
pnpm gen:types      # regenerate src/contract/native-config.ts after a schema change
pnpm gen:validator  # regenerate src/schema/generated/nativeValidator.js (standalone schema validator, no eval) after a schema change
pnpm check:validator # fail if the committed validator is stale (part of pnpm build)
pnpm check:chunks   # after pnpm build: fail if the main chunk is over 790 kB or any chunk calls eval or new Function (part of pnpm build)
```

- In example mode the draft starts from the demonstration configuration, `examples/standalone/gateway-demo.json`
  (about 20-30 listeners, routes, upstreams and policies), and lives in memory. The tests and the browser (e2e) tests
  start from the small example, `examples/standalone/gateway.json` (a build with `VITE_EXAMPLE_DATA=small`). Export
  JSON and run `gatewayd check --config gateway-draft.json` to validate it with the Rust compiler.
- The schema check in the header is structure-only (Ajv against
  `contracts/config/native-v1alpha1.schema.json`). It is not semantic validation.
- DT Flow is used only when installed locally; no font files are shipped. The fallback is
  `system-ui, sans-serif`.

`pnpm test:e2e:local` builds the console and starts `zaaf-console` on 127.0.0.1:8091 with a fresh
state in `.local-e2e-state/`. It uses `python/local-console/.venv/bin/python` and
`target/release/gatewayd`; override them with `ZAAF_CONSOLE_PYTHON` and `ZAAF_GATEWAYD`.

`pnpm test:e2e:traffic` (U3c) builds the console and runs `scripts/traffic-e2e-server.py`: an upstream,
`gatewayd serve` with `telemetry.metrics_address` on a loopback port (retried on other ports if one is
taken), and `zaaf-console` on 127.0.0.1:8092 with that config as its base. The tests send requests
through the gateway (200, 404, 500, and a route to an upstream that resets every connection; its port is
held open for the whole run, so nothing else can take it) and check the
Overview chart and tables, upstream failures apart from 5xx, the Traffic map numbers and the route
detail charts and data tables, with axe. Same `ZAAF_CONSOLE_PYTHON` and `ZAAF_GATEWAYD` overrides.

Live traffic in local mode: the Overview card (window 1, 5 or 15 min), each route's detail (15 min) and
the Traffic map (5 min) poll `GET /api/runtime/traffic` every 5 s while open. Charts draw straight
segments between real samples, start the y axis at 0, leave gaps where nothing was measured, and offer
the samples as a table. The metrics address is the one in the configuration gatewayd runs: with
`--admin-socket` the console finds it by the `config_sha256` gatewayd reports, so a restart-pending change
counts only after the restart. Without numbers the console says why (no `metrics_address`, not loopback,
port 0, not answering, still collecting the first samples, and with `--admin-socket` a gateway that does not
answer or runs a configuration the console does not have).
The Traffic map's "Traffic load" card asks `GET /api/runtime/traffic/history` once and then every 5 minutes
while the tab is visible; the managed console does not draw it.

## Apply in local mode (U3)

Apply changes the real gateway, so the console treats every answer with care. The pages:

- **Configuration, Review & apply:** the changes since the applied configuration, grouped as routes,
  upstreams, policies and other settings. A change that needs a gateway restart is marked "Needs restart".
  **Apply** (here or in the header) is enabled only for a saved draft that validated without errors for its
  current version, and it says why when it is not. It opens a confirmation dialog.
- **Re-authentication:** when the last sign-in or password check is older than 10 minutes, the dialog asks
  for the password. A wrong password is refused without writing anything, and a lockout shows its wait.
- **A restart-required change** is written only after you tick "Write file, restart pending". The result is
  "Restart pending": the file is written, the running gateway is unchanged and Apply stays blocked until
  gatewayd is restarted.
- **Configuration, History:** the revisions the console kept, who applied each one, its result and which is
  current. **Roll back** puts an older revision back through the same confirmation, with the same checks.
- **Gateways:** the running gateway (readiness, version, generation, listeners, last reload) and the draft,
  the live file and the running configuration side by side, with "In sync" or "Not in sync".
- **Activity:** the audit log of applies, rollbacks, refusals and failed password checks, newest first, with
  filters for the event and the result.
- **Banners:** the header shows the gateway state; banners say when the live file changed outside the console
  (offering to adopt it), when a restart is pending, and when the gateway runs a configuration other than the
  live file (`live_file_mismatch`). For that last one Adopt is not offered, because it never touches the
  gateway: reload or restart gatewayd on the live file, or restore the revision it runs and adopt that. While
  an apply, rollback or adopt is running, Apply's reason says so and the drift banners stay hidden.

**Nothing reads as success before the gateway confirms it.** Only the result "Active" means that the running
gateway loaded the new file and reports its sha256. The other results say what is true instead: Rejected (the
gateway kept the old configuration and the file was restored), Restart pending, Not verified, Outcome
unknown and Inconsistent. When the answer to an Apply is lost, the dialog never says "failed": it looks up the
stored result by its operation id for 60 s, and Close leaves "Outcome unknown" with that id on the page, with
Check again and a link to Activity.

### Apply end to end tests

`ZAAF_E2E_APPLY=1 pnpm test:e2e:apply` builds the console and starts, with `scripts/local-e2e-apply-server.sh`,
a real upstream, a real gatewayd with its admin socket and `zaaf-console` on 127.0.0.1:8093 with a fresh state
in `.local-e2e-apply-state/`. The gateway's own port is random and is retried when it is taken. The tests run
in order on that one state and prove, against the real gateway:

- the first sign-in forces a password change, and Apply asks for the password again (the stack shortens the
  10 minute window to 3 s with `ZAAF_E2E_REAUTH_SECONDS`; the console's code is unchanged);
- a valid draft ends "Active" with the new generation and sha256, and traffic for the new hostname is routed;
- an invalid draft is refused as `CONFIG_INVALID` with the error on its field, and a configuration the
  gateway rejects is reported as Rejected with the file restored;
- a change that needs a restart is refused without the acknowledgement, and ends "Restart pending" with it;
- Rollback from History, the Activity records, and axe checks on Configuration, Gateways and Activity.

It needs a gatewayd with the admin socket (V6): set `ZAAF_GATEWAYD`, or build `target/release/gatewayd`. It also
uses `python/local-console/.venv/bin/python` (override with `ZAAF_CONSOLE_PYTHON`). Without
`ZAAF_E2E_APPLY=1` the tests are skipped.

On CI a failed run is retried once on the same server, so the tests never assume a cold start: the first
sign-in accepts the password an earlier attempt set, the gateway is put back on its first configuration
(the file restored, `POST /v1/reload` on its admin socket, Adopt live file) before the applies, and Activity
is checked against this attempt's own audit records. `--repeat-each=2` runs that path locally.

`pnpm test:e2e:managed-fake` (U3m-a) builds the console and runs `scripts/managed-fake-stack.py`: the real
`zaaf-console-managed` server on 127.0.0.1:8094 serving the build under its Content-Security-Policy, a fake identity
provider, a scripted fake control plane (8194) and a stack-control server (8196). It needs
`python/managed-console/.venv` (override with `ZAAF_CONSOLE_MANAGED_PYTHON`). The screenshots of a run go to
`test-results/managed-fake/`; only with `ZAAF_E2E_EVIDENCE=1` are they written to `docs/evidence/console-u3-managed/screenshots/`,
the committed evidence (see its README), so an ordinary run never rewrites those files.

`pnpm test:e2e:managed` (U3m-a) builds the console and runs `scripts/managed-real-stack.py`: PostgreSQL 17 (a throwaway
cluster), the real control plane and a real `gatewayd` behind the real console server on 127.0.0.1:8095, and a fake
identity provider. It needs `PG_BIN` (the PostgreSQL 17 bin directory, or `GATEWAY_CONTROL_TEST_DSN`), `ZAAF_GATEWAYD`
(or `target/release/gatewayd`) and the control plane installed in the console server's environment.

U3m-b added the editors, the review and the publish flow to the managed console. `pnpm test:e2e:managed-fake` now also
runs `tests/e2e-managed-fake/managed-write.spec.ts` (edit, validate and canary publish, conflicts, a publish whose answer
is lost, a held draft after a session ends, the role matrix, set creation), and `pnpm test:e2e:managed` also runs
`tests/e2e-managed/publish.spec.ts` against the real control plane. The scripted fake control plane keeps a draft per set
and accepts the five writes of the console. Its stack-control server (8196) gained two calls: `POST /scenario` with
`{"name": "editing" | "advance" | "other_saves" | "other_publishes", "set": "payments"}` plays what another editor or the
nodes do, and `GET /calls` lists the writes the fake control plane has received, oldest first. The server script has its
own tests: `../../python/managed-console/.venv/bin/python -m pytest -q -p no:cacheprovider scripts/test_managed_fake_stack.py`.

U3m-c added the rollout operations and the step-up. `tests/e2e-managed-fake/operations.spec.ts` covers halt, force promote,
rollback, the rollout policy and "Skip canary", the lost answers of each, the role matrix and the step-up round trip, at the
four widths; the scenario with a sign-in older than the step-up window waits 61 real seconds and runs at 1440 px only. The
fake stack gained scenarios for `POST /scenario` (`open_rollout`, `nack`, `other_halts`, `other_promotes`, `other_policy`),
two reads (`GET /rollout?set=NAME`, the id, version and state of the newest rollout of a set, and `GET /idp/queries`, the
`prompt` and `max_age` of each sign-in request the identity provider received) and the `auth_time_offset` key of `POST /idp`,
which shifts the `auth_time` of the next sign-ins. It also runs a second console server on port 8098 with
`step_up.window_seconds: 60` for that one scenario; the ordinary console (8094) keeps the default of 600. The fake control
plane now also accepts rollback, halt, force promote and the policy write.
`tests/e2e-managed/operations.spec.ts` runs against the real control plane at one width: a scripted node that refuses the
revision halts the rollout and an administrator promotes it by force, a publisher halts and cannot promote, the role matrix
on an open rollout, a rollback with "replace the draft", the policy, and one real `gatewayd` canary node that applies a
revision. The stack-control server of the real stack (port 8197) gained `POST /fleet`, with the actions `fresh_set` (the
next scratch set; a test that changes a set takes its own), `canary` (registers a canary node that never connects and
publishes, so the rollout stays open), `nack` (as `canary`, then a scripted node refuses the revision and the call returns
once the rollout is halted), `real_node` (sets the soak, registers a canary node, starts a real `gatewayd serve --managed`
node and publishes a revision it can apply), `publish_twice` and `reset_nodes` (stops every scripted and real node), and
`POST /idp` accepts `auth_time_offset` there too. `pnpm test:e2e:managed` now also needs the control plane's gRPC
dependencies (the control plane's lock file, `python/control-plane/requirements.lock`) in the console server's environment,
and the real node uses the same `gatewayd` binary (`ZAAF_GATEWAYD`) as the validator: the helper does not build one.
