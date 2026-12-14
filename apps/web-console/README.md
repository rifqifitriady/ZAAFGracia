# ZAAF Gracia web console

Browser console for editing one draft `GatewayConfig`, following `docs/ui/DESIGN_SYSTEM.md` and
`docs/ui/WEB_CONSOLE_DESIGN.md`. It runs in two modes:

- **Local console (U2)** when served by `zaaf-console` ([python/local-console](../../python/local-console/README.md)):
  sign-in, the draft is saved on the server (autosave with `If-Match`; a conflict banner offers
  "Reload server draft" or "Keep my changes and overwrite"), **Validate** shows Rust compiler errors
  on the same fields as the schema check, and **Explain** shows which route a request selects.
  Apply stays disabled until runtime apply (U3). **Not connected to any running gateway.**
- **Example mode (U1)** when no local console API answers, for example `pnpm dev` alone: the
  bundled example in memory; Validate, Explain and Apply are disabled.

```sh
pnpm install
pnpm dev            # http://localhost:5173
pnpm test           # unit and component tests (Vitest)
pnpm test:e2e       # Playwright at 1440/1024/768/390 px with axe checks (example mode)
pnpm test:e2e:local # Playwright against zaaf-console + gatewayd (needs both built; see below)
pnpm test:e2e:traffic # live traffic against a running gatewayd with loopback metrics (see below)
pnpm gen:types      # regenerate src/contract/native-config.ts after a schema change
```

- In example mode the draft starts from `examples/standalone/gateway.json` and lives in memory. Export JSON and run
  `gatewayd check --config gateway-draft.json` to validate it with the Rust compiler.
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
the samples as a table. Without numbers the console says why (no `metrics_address`, not loopback,
port 0, not answering, still collecting the first samples).
