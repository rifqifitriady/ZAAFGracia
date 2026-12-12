# ZAAF Gracia web console (U1 prototype)

Browser console for editing one draft `GatewayConfig`, following `docs/ui/DESIGN_SYSTEM.md` and
`docs/ui/WEB_CONSOLE_DESIGN.md`. **Not connected to any gateway.** Validate, Explain and Apply are
disabled until the local console (U2) and runtime apply (U3) exist.

```sh
pnpm install
pnpm dev            # http://localhost:5173
pnpm test           # unit and component tests (Vitest)
pnpm test:e2e       # Playwright at 1440/1024/768/390 px with axe checks
pnpm gen:types      # regenerate src/contract/native-config.ts after a schema change
```

- The draft starts from `examples/standalone/gateway.json` and lives in memory. Export JSON and run
  `gatewayd check --config gateway-draft.json` to validate it with the Rust compiler.
- The schema check in the header is structure-only (Ajv against
  `contracts/config/native-v1alpha1.schema.json`). It is not semantic validation.
- DT Flow is used only when installed locally; no font files are shipped. The fallback is
  `system-ui, sans-serif`.
