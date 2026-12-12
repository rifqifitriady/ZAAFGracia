# ZAAF Gracia Web Console U1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the U1 browser console in `apps/web-console`: a React prototype that edits one versioned draft of the native `GatewayConfig`, with the purple/lavender DT Flow design, honest disabled actions and a full navigation skeleton.

**Architecture:** One `DraftProvider` (React context + pure reducer) holds `{ base, draft, version, dirty }` loaded from `examples/standalone/gateway.json`; every page is a view over that one document. TypeScript types are generated from `contracts/config/native-v1alpha1.schema.json`, and Ajv runs a structure-only check against the same schema, reporting `{code, pointer, message}` with JSON pointers. Navigation, pages and forms use React Router (data router), React Aria Components for buttons/dialogs, CSS variables + CSS Modules for styling.

**Tech Stack:** Node 24, pnpm 12.14.0, Vite 8.4.0, React 19.3.1, TypeScript 6.0.3, React Router 8.5.3, React Aria Components 1.22.1, lucide-react 1.82.0, Ajv 8.20.0, json-schema-to-typescript 16.0.0, Vitest 5.1.2 + Testing Library, Playwright 1.65.1 + @axe-core/playwright 4.14.1, ESLint 10.16.0 + typescript-eslint 8.74.0.

**Spec:** `docs/superpowers/specs/2026-12-12-core-v2-and-console-u1-design.md` §1, §2, §4, §5, §6.

## Global Constraints

- All commands run from `apps/web-console/` unless a step says otherwise. Do not push; commit only.
- Exact dependency versions (no ranges) as in Task 1 `package.json`. TypeScript must stay below 6.1 (typescript-eslint 8.74.0 peer range `>=4.8.4 <6.1.0`); React must be ≥19.2.7 (React Router 8 peer).
- Palette tokens, verbatim from `docs/ui/DESIGN_SYSTEM.md` §2: canvas `#F6F4FB`, surface `#FFFFFF`, surface-subtle `#F0EBF9`, sidebar-top `#35236B`, sidebar-bottom `#24164F`, primary `#6941C6`, primary-hover `#5530AA`, selection `#EDE5FA`, sidebar-selection `#5B438F`, ink `#201A32`, muted `#655B78`, sidebar-muted `#D2C8E8`, border `#E5DFEF`, control-border `#9485AF`, success `#176B4A`, warning `#805500`, danger `#B42336`.
- Spacing 4/8/12/16/24/32 px; card radius 20–24 px (use 22); control radius 10–12 px (use 11); pills only for badges/filters; sidebar 224–240 px (use 232); table rows ≥52 px.
- Font: `@font-face` with `src: local(...)` only, weights 400/500/600/700, fallback `system-ui, sans-serif`. Never commit font binaries. Verified local names on the reference machine: `DT Flow Regular`/`DTFlow-Regular`, `DT Flow Medium`/`DTFlow-Medium`, `DT Flow Semibold`/`DTFlow-Semibold`, `DT Flow Bold`/`DTFlow-Bold`.
- UI copy is English and lives only in `src/i18n/strings.ts`. Verbatim strings: workspace context `Example workspace · source: file · not connected`; schema check label `Schema check — structure only`; disabled reasons `Requires local console (U2)` (Validate, Explain) and `Requires runtime apply (U3)` (Apply); banner `No gateway is connected. Configuration changes are not live.`; empty routes `Create your first route to connect requests to an upstream.`; missing upstream `This route refers to an upstream that does not exist.`; nav group `Reverse Proxy & Ingress Controller`.
- The browser never imitates Rust validation or route matching. Only referential integrity (non-empty, unique IDs; no deleting referenced upstreams/policies) blocks saving. Schema-invalid drafts may be saved.
- No admin tokens or secrets in browser storage; the draft lives in memory only.
- Status is never conveyed by colour alone; every interactive control has a visible label (search uses an icon + visually hidden label, which is the one exception, and still has a placeholder hint).
- Breakpoints: ≥1200 px persistent sidebar + main/inspector 2:1; <1200 px sidebar becomes a drawer and the inspector stacks below; <768 px routes render as cards and forms are one column.
- Commit messages end with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## File Structure

```text
apps/web-console/
├── package.json, pnpm-lock.yaml, tsconfig.json, vite.config.ts, eslint.config.js, index.html
├── playwright.config.ts, README.md
├── scripts/gen-types.mjs            # schema → src/contract/native-config.ts (+ --check drift mode)
├── src/
│   ├── main.tsx                     # browser router entry
│   ├── routes.tsx                   # route table shared by app and tests
│   ├── contract/native-config.ts    # GENERATED types; committed
│   ├── styles/{tokens,fonts,global}.css, tokens.test.ts
│   ├── i18n/strings.ts              # every UI string
│   ├── draft/{example,references,reducer}.ts, DraftProvider.tsx, reducer.test.ts
│   ├── schema/schemaCheck.ts, schemaCheck.test.ts
│   ├── ui/                          # Badge, Button, ConfirmDialog, PageHeader, FieldIssues,
│   │                                # UnsavedChangesGuard + CSS modules (Card, forms, ResourceList)
│   ├── shell/{nav.ts,Sidebar,Header,AppShell}.tsx, exportDraft.ts, AppShell.test.tsx
│   ├── pages/OverviewPage, PlannedPage, NotFoundPage
│   ├── pages/routes/{routeView,routeForm}.ts, RoutesPage, RouteInspector, RouteEditorPage (+ tests)
│   ├── pages/upstreams/UpstreamsPage, UpstreamEditorPage (+ test)
│   ├── pages/policies/policyForm.ts, PoliciesPage, PolicyEditorPage (+ tests)
│   └── test/{setup.ts,renderApp.tsx}
└── tests/e2e/console.spec.ts
.github/workflows/web.yml
```

Responsibilities: `draft/` owns state and integrity rules and knows nothing about React Router; `schema/` is the only place Ajv is used; `shell/` owns navigation and global actions; each `pages/<area>/` owns its list, editor and pure form-mapping helpers (`*Form.ts`, `routeView.ts`) so mapping logic is unit-tested without rendering. Responsive behaviour lives in each component's CSS module next to the component (no separate responsive task); Task 9 verifies it in real browsers.

---

### Task 1: Scaffold the app, design tokens and generated contract types

**Files:**
- Create: `apps/web-console/{package.json,tsconfig.json,vite.config.ts,eslint.config.js,index.html}`
- Create: `apps/web-console/scripts/gen-types.mjs`, `apps/web-console/src/contract/native-config.ts` (generated)
- Create: `apps/web-console/src/styles/{tokens.css,fonts.css,global.css,tokens.test.ts}`, `apps/web-console/src/test/setup.ts`
- Modify: `.gitignore` (repo root)

**Interfaces:**
- Consumes: `contracts/config/native-v1alpha1.schema.json`, `docs/ui/DESIGN_SYSTEM.md` §2.
- Produces: types `GatewayConfig, Listener, ListenerTls, Backend, BackendTls, Endpoint, Route, RouteMatch, PathMatch, HeaderMatch, QueryParamMatch, ForwardAction, BackendRef, Policy (= LocalRateLimitPolicy | JwtPolicy), LocalRateLimitPolicy, JwtPolicy, Plugin` exported from `src/contract/native-config.ts` (arrays are plain `T[]`, never non-empty tuples); CSS custom properties `--color-<token>` for all 17 palette tokens plus `--color-success-tint`, `--color-warning-tint`, `--color-danger-tint`, `--space-1..8`, `--radius-card|control|pill`, `--sidebar-width`, `--row-min-height`, `--control-height`, `--font-ui`, `--font-mono`, `--shadow-card`, `--transition-fast`; global class `.visually-hidden` and `.mono`; scripts `pnpm gen:types | check:types | typecheck | lint | test | test:e2e | build | dev | preview`.

- [ ] **Step 1: Create the project files**

Create the directory `apps/web-console/` with these files.

`apps/web-console/package.json`:

```json
{
  "name": "@zaaf-gracia/web-console",
  "version": "0.1.0",
  "private": true,
  "type": "module",
  "packageManager": "pnpm@12.14.0",
  "engines": {
    "node": ">=24"
  },
  "scripts": {
    "gen:types": "node scripts/gen-types.mjs",
    "check:types": "node scripts/gen-types.mjs --check",
    "dev": "vite",
    "build": "node scripts/gen-types.mjs --check && tsc -p tsconfig.json && vite build",
    "preview": "vite preview --port 4173 --strictPort",
    "typecheck": "tsc -p tsconfig.json",
    "lint": "eslint .",
    "test": "vitest run",
    "test:e2e": "playwright test"
  },
  "dependencies": {
    "ajv": "8.20.0",
    "lucide-react": "1.82.0",
    "react": "19.3.1",
    "react-aria-components": "1.22.1",
    "react-dom": "19.3.1",
    "react-router": "8.5.3"
  },
  "devDependencies": {
    "@axe-core/playwright": "4.14.1",
    "@eslint/js": "10.0.1",
    "@playwright/test": "1.65.1",
    "@testing-library/dom": "10.4.2",
    "@testing-library/jest-dom": "8.0.0",
    "@testing-library/react": "16.3.3",
    "@testing-library/user-event": "14.6.13",
    "@types/node": "24.19.5",
    "@types/react": "19.3.3",
    "@types/react-dom": "19.3.0",
    "@vitejs/plugin-react": "6.3.0",
    "eslint": "10.16.0",
    "eslint-plugin-react-hooks": "7.1.1",
    "globals": "17.14.0",
    "jsdom": "31.0.1",
    "json-schema-to-typescript": "16.0.0",
    "typescript": "6.0.3",
    "typescript-eslint": "8.74.0",
    "vite": "8.4.0",
    "vitest": "5.1.2"
  }
}
```

`apps/web-console/tsconfig.json`:

```json
{
  "compilerOptions": {
    "target": "ES2023",
    "lib": ["ES2023", "DOM", "DOM.Iterable"],
    "module": "ESNext",
    "moduleResolution": "bundler",
    "jsx": "react-jsx",
    "strict": true,
    "noUncheckedIndexedAccess": true,
    "noUnusedLocals": true,
    "noUnusedParameters": true,
    "noFallthroughCasesInSwitch": true,
    "exactOptionalPropertyTypes": false,
    "resolveJsonModule": true,
    "isolatedModules": true,
    "verbatimModuleSyntax": true,
    "skipLibCheck": true,
    "noEmit": true,
    "types": ["vite/client", "vitest/globals", "@testing-library/jest-dom/vitest", "node"]
  },
  "include": ["src", "tests", "scripts", "vite.config.ts", "playwright.config.ts"]
}
```

`apps/web-console/vite.config.ts`:

```ts
import { fileURLToPath } from 'node:url';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

// The app imports the shared schema and example config from the repository root.
const repoRoot = fileURLToPath(new URL('../..', import.meta.url));

export default defineConfig({
  plugins: [react()],
  server: { port: 5173, strictPort: true, fs: { allow: [repoRoot] } },
  // Ajv and React Aria make one ~600 kB chunk; acceptable for an admin console prototype.
  build: { chunkSizeWarningLimit: 800 },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.test.{ts,tsx}'],
    css: { modules: { classNameStrategy: 'non-scoped' } },
  },
});
```

`apps/web-console/eslint.config.js`:

```js
import js from '@eslint/js';
import globals from 'globals';
import reactHooks from 'eslint-plugin-react-hooks';
import tseslint from 'typescript-eslint';

export default tseslint.config(
  { ignores: ['dist', 'playwright-report', 'test-results', 'src/contract/native-config.ts'] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ['**/*.{ts,tsx,js,mjs}'],
    languageOptions: { globals: { ...globals.browser, ...globals.node } },
    plugins: { 'react-hooks': reactHooks },
    rules: {
      ...reactHooks.configs.recommended.rules,
    },
  },
);
```

`apps/web-console/index.html`:

```html
<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>ZAAF Gracia Console</title>
  </head>
  <body>
    <div id="root"></div>
    <script type="module" src="/src/main.tsx"></script>
  </body>
</html>
```

`apps/web-console/src/test/setup.ts`:

```ts
import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

afterEach(() => cleanup());
```


Append to the repository-root `.gitignore`:

```gitignore
# Web console
apps/web-console/node_modules/
apps/web-console/dist/
apps/web-console/test-results/
apps/web-console/playwright-report/
```

- [ ] **Step 2: Install dependencies**

Run: `cd apps/web-console && pnpm install`
Expected: `Done in …s using pnpm v12.14.0`, and `pnpm-lock.yaml` is created. Peer warnings must not mention `typescript`, `react` or `vite`.

- [ ] **Step 3: Write the failing token test**

`apps/web-console/src/styles/tokens.test.ts`:

```ts
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, '../../../..');
const designSystem = readFileSync(resolve(repoRoot, 'docs/ui/DESIGN_SYSTEM.md'), 'utf8');
const tokens = readFileSync(resolve(here, 'tokens.css'), 'utf8');

/** Rows like: | canvas | `#F6F4FB` | ... | from DESIGN_SYSTEM.md §2. */
const palette = [...designSystem.matchAll(/^\| ([a-z-]+) \| `(#[0-9A-F]{6})` \|/gm)].map((m) => ({
  name: m[1]!,
  value: m[2]!.toLowerCase(),
}));

describe('design tokens', () => {
  it('finds all 17 palette rows in the design system', () => {
    expect(palette).toHaveLength(17);
  });

  it.each(palette)('defines --color-$name as $value', ({ name, value }) => {
    expect(tokens).toContain(`--color-${name}: ${value};`);
  });

  it('uses DT Flow with a system-ui fallback', () => {
    expect(tokens).toContain("--font-ui: 'DT Flow', system-ui, sans-serif;");
  });
});
```

- [ ] **Step 4: Run it to verify it fails**

Run: `pnpm vitest run src/styles`
Expected: FAIL with `ENOENT: no such file or directory` for `tokens.css`.

- [ ] **Step 5: Write the tokens, font faces and global styles**

`apps/web-console/src/styles/tokens.css`:

```css
/* ZAAF Gracia design tokens — values copied verbatim from docs/ui/DESIGN_SYSTEM.md §2 and §4. */
:root {
  --color-canvas: #f6f4fb;
  --color-surface: #ffffff;
  --color-surface-subtle: #f0ebf9;
  --color-sidebar-top: #35236b;
  --color-sidebar-bottom: #24164f;
  --color-primary: #6941c6;
  --color-primary-hover: #5530aa;
  --color-selection: #ede5fa;
  --color-sidebar-selection: #5b438f;
  --color-ink: #201a32;
  --color-muted: #655b78;
  --color-sidebar-muted: #d2c8e8;
  --color-border: #e5dfef;
  --color-control-border: #9485af;
  --color-success: #176b4a;
  --color-warning: #805500;
  --color-danger: #b42336;

  /* Status tints: text uses the status colour above on these backgrounds. */
  --color-success-tint: #e3f4ec;
  --color-warning-tint: #fbf0d9;
  --color-danger-tint: #fbe6e9;

  --space-1: 4px;
  --space-2: 8px;
  --space-3: 12px;
  --space-4: 16px;
  --space-6: 24px;
  --space-8: 32px;

  --radius-card: 22px;
  --radius-control: 11px;
  --radius-pill: 999px;

  --sidebar-width: 232px;
  --row-min-height: 52px;
  --control-height: 42px;

  --font-ui: 'DT Flow', system-ui, sans-serif;
  --font-mono: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;

  --shadow-card: 0 1px 2px rgb(32 26 50 / 6%), 0 4px 16px rgb(32 26 50 / 5%);
  --transition-fast: 150ms ease;
}

@media (prefers-reduced-motion: reduce) {
  :root {
    --transition-fast: 0ms linear;
  }
}
```

`apps/web-console/src/styles/fonts.css`:

```css
/*
 * DT Flow is loaded only from the viewer's installed fonts. No font binaries are
 * shipped (redistribution rights are not yet available). Fallback: system-ui.
 * local() names were verified against the installed OTF files (full name, then PostScript name).
 */
@font-face {
  font-family: 'DT Flow';
  font-style: normal;
  font-weight: 400;
  font-display: swap;
  src: local('DT Flow Regular'), local('DTFlow-Regular');
}
@font-face {
  font-family: 'DT Flow';
  font-style: normal;
  font-weight: 500;
  font-display: swap;
  src: local('DT Flow Medium'), local('DTFlow-Medium');
}
@font-face {
  font-family: 'DT Flow';
  font-style: normal;
  font-weight: 600;
  font-display: swap;
  src: local('DT Flow Semibold'), local('DTFlow-Semibold');
}
@font-face {
  font-family: 'DT Flow';
  font-style: normal;
  font-weight: 700;
  font-display: swap;
  src: local('DT Flow Bold'), local('DTFlow-Bold');
}
```

`apps/web-console/src/styles/global.css`:

```css
@import './fonts.css';
@import './tokens.css';

*,
*::before,
*::after {
  box-sizing: border-box;
}

html,
body,
#root {
  height: 100%;
}

body {
  margin: 0;
  background: var(--color-canvas);
  color: var(--color-ink);
  font-family: var(--font-ui);
  font-size: 15px;
  line-height: 1.5;
  font-variant-numeric: tabular-nums;
}

h1,
h2,
h3 {
  margin: 0;
  line-height: 1.2;
  font-weight: 600;
}

button,
input,
select,
textarea {
  font: inherit;
  color: inherit;
}

code,
.mono {
  font-family: var(--font-mono);
  font-size: 0.92em;
}

:focus-visible {
  outline: 3px solid var(--color-primary);
  outline-offset: 2px;
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
```


- [ ] **Step 6: Run the token test to verify it passes**

Run: `pnpm vitest run src/styles`
Expected: PASS, `Tests  19 passed (19)`.

- [ ] **Step 7: Write the contract type generator**

`apps/web-console/scripts/gen-types.mjs`:

```js
// Generates src/contract/native-config.ts from the shared native config schema.
// Usage: node scripts/gen-types.mjs          (write)
//        node scripts/gen-types.mjs --check  (fail if the committed file is stale)
import { readFileSync, writeFileSync, existsSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { compile } from 'json-schema-to-typescript';

const here = dirname(fileURLToPath(import.meta.url));
const appRoot = resolve(here, '..');
const schemaPath = resolve(appRoot, '../../contracts/config/native-v1alpha1.schema.json');
const outPath = resolve(appRoot, 'src/contract/native-config.ts');

const schema = JSON.parse(readFileSync(schemaPath, 'utf8'));
// Stable, readable type names. These titles exist only for code generation.
delete schema.title;
delete schema.$id;
const defs = schema.$defs;
defs.policy.oneOf[0].title = 'LocalRateLimitPolicy';
defs.policy.oneOf[1].title = 'JwtPolicy';
defs.backend.properties.endpoints.items.title = 'Endpoint';
defs.backend.properties.tls.title = 'BackendTls';
defs.listener.properties.tls.title = 'ListenerTls';
defs.route.properties.matches.items.title = 'RouteMatch';
defs.route.properties.matches.items.properties.path.title = 'PathMatch';
defs.route.properties.matches.items.properties.headers.items.title = 'HeaderMatch';
defs.route.properties.matches.items.properties.query_params.items.title = 'QueryParamMatch';
defs.route.properties.action.title = 'ForwardAction';
defs.route.properties.action.properties.backend_refs.items.title = 'BackendRef';

// Drafts may be temporarily empty (e.g. after deleting the last route). Emit plain
// arrays instead of non-empty tuples; the Ajv schema check still enforces minItems.
function stripMinItems(node) {
  if (Array.isArray(node)) node.forEach(stripMinItems);
  else if (node && typeof node === 'object') {
    delete node.minItems;
    Object.values(node).forEach(stripMinItems);
  }
}
stripMinItems(schema);

const banner =
  '// GENERATED by scripts/gen-types.mjs from contracts/config/native-v1alpha1.schema.json.\n' +
  '// Do not edit by hand. Run `pnpm gen:types` after changing the schema.\n';

const body = await compile(schema, 'GatewayConfig', {
  bannerComment: '',
  additionalProperties: false,
  unreachableDefinitions: true,
  format: true,
  style: { singleQuote: true, printWidth: 100 },
});
const output = banner + body;

if (process.argv.includes('--check')) {
  const current = existsSync(outPath) ? readFileSync(outPath, 'utf8') : '';
  if (current !== output) {
    console.error('src/contract/native-config.ts is stale. Run `pnpm gen:types` and commit the result.');
    process.exit(1);
  }
  console.log('Contract types are up to date.');
} else {
  writeFileSync(outPath, output);
  console.log(`Wrote ${outPath}`);
}
```

- [ ] **Step 8: Verify the drift check fails before generation, then generate**

Run: `pnpm check:types`
Expected: exit 1, with a message starting `src/contract/native-config.ts is stale.`

Run: `mkdir -p src/contract && pnpm gen:types && pnpm check:types`
Expected: `Wrote …/src/contract/native-config.ts` then `Contract types are up to date.`

Open `src/contract/native-config.ts` and confirm it exports `interface GatewayConfig` whose `spec.routes` is `Route[]` (not a tuple) and `type Policy = LocalRateLimitPolicy | JwtPolicy`.

- [ ] **Step 9: Typecheck and lint the scaffold**

Run: `pnpm typecheck && pnpm lint`
Expected: both exit 0 with no output.

- [ ] **Step 10: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add .gitignore apps/web-console
git commit -m "feat(console): scaffold web console with design tokens and contract types" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Draft document model and reducer

**Files:**
- Create: `apps/web-console/src/draft/example.ts`, `apps/web-console/src/draft/references.ts`, `apps/web-console/src/draft/reducer.ts`
- Test: `apps/web-console/src/draft/reducer.test.ts`

**Interfaces:**
- Consumes: types from `src/contract/native-config.ts` (Task 1).
- Produces:
  - `loadExampleConfig(): GatewayConfig` — fresh clone of `examples/standalone/gateway.json`.
  - `type ResourceKind = 'route' | 'backend' | 'policy'`; `referencingRoutes(config, kind, id): string[]`; `idInUse(config, kind, id, exceptId: string | null): boolean`.
  - `interface DraftState { base; draft; version: number; dirty: boolean }`; `type DraftAction` = `upsertRoute {previousId: string | null; route}` | `deleteRoute {id}` | `upsertBackend {previousId; backend}` | `deleteBackend {id}` | `upsertPolicy {previousId; policy}` | `deletePolicy {id}` | `reset`; `initialDraftState(base): DraftState`; `draftReducer(state, action): DraftState`. `previousId: null` means create. Refused actions return the **same state object**.

- [ ] **Step 1: Write the failing reducer tests**

`apps/web-console/src/draft/reducer.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import type { Backend, Policy, Route } from '../contract/native-config';
import { loadExampleConfig } from './example';
import { draftReducer, initialDraftState } from './reducer';
import { idInUse, referencingRoutes } from './references';

const fresh = () => initialDraftState(loadExampleConfig());

const newBackend: Backend = {
  id: 'orders',
  protocol: 'HTTP1',
  load_balancing: 'round_robin',
  endpoints: [{ address: '127.0.0.1:9100', weight: 1 }],
  tls: { enabled: false },
};

describe('initialDraftState', () => {
  it('starts clean at version 0 with a draft equal to but not the same object as base', () => {
    const state = fresh();
    expect(state.version).toBe(0);
    expect(state.dirty).toBe(false);
    expect(state.draft).toEqual(state.base);
    expect(state.draft).not.toBe(state.base);
  });
});

describe('draftReducer', () => {
  it('adds a backend, bumps the version and marks the draft dirty', () => {
    const next = draftReducer(fresh(), { type: 'upsertBackend', previousId: null, backend: newBackend });
    expect(next.draft.spec.backends.map((b) => b.id)).toEqual(['echo', 'orders']);
    expect(next.version).toBe(1);
    expect(next.dirty).toBe(true);
  });

  it('becomes clean again when a change is undone', () => {
    const added = draftReducer(fresh(), { type: 'upsertBackend', previousId: null, backend: newBackend });
    const removed = draftReducer(added, { type: 'deleteBackend', id: 'orders' });
    expect(removed.dirty).toBe(false);
    expect(removed.version).toBe(2);
  });

  it('refuses a duplicate ID and returns the same state object', () => {
    const state = fresh();
    const duplicate = { ...newBackend, id: 'echo' };
    expect(draftReducer(state, { type: 'upsertBackend', previousId: null, backend: duplicate })).toBe(state);
  });

  it('refuses to delete a backend that a route references', () => {
    const state = fresh();
    expect(referencingRoutes(state.draft, 'backend', 'echo')).toEqual(['echo-route']);
    expect(draftReducer(state, { type: 'deleteBackend', id: 'echo' })).toBe(state);
  });

  it('refuses to delete a policy that a route references', () => {
    const state = fresh();
    expect(referencingRoutes(state.draft, 'policy', 'ip-limit')).toEqual(['echo-route']);
    expect(draftReducer(state, { type: 'deletePolicy', id: 'ip-limit' })).toBe(state);
  });

  it('propagates a backend rename to route backend_refs', () => {
    const state = fresh();
    const echo = state.draft.spec.backends[0]!;
    const next = draftReducer(state, {
      type: 'upsertBackend',
      previousId: 'echo',
      backend: { ...echo, id: 'echo-v2' },
    });
    expect(next.draft.spec.backends.map((b) => b.id)).toEqual(['echo-v2']);
    expect(next.draft.spec.routes[0]!.action.backend_refs[0]!.backend_id).toBe('echo-v2');
  });

  it('propagates a policy rename to route policy_ids', () => {
    const state = fresh();
    const policy = state.draft.spec.policies[0]! as Policy;
    const next = draftReducer(state, {
      type: 'upsertPolicy',
      previousId: 'ip-limit',
      policy: { ...policy, id: 'edge-limit' },
    });
    expect(next.draft.spec.routes[0]!.policy_ids).toEqual(['edge-limit']);
  });

  it('updates a route in place and deletes it', () => {
    const state = fresh();
    const route: Route = { ...state.draft.spec.routes[0]!, hostnames: ['shop.localhost'] };
    const updated = draftReducer(state, { type: 'upsertRoute', previousId: 'echo-route', route });
    expect(updated.draft.spec.routes[0]!.hostnames).toEqual(['shop.localhost']);
    const deleted = draftReducer(updated, { type: 'deleteRoute', id: 'echo-route' });
    expect(deleted.draft.spec.routes).toEqual([]);
  });

  it('ignores an update whose previousId does not exist', () => {
    const state = fresh();
    expect(draftReducer(state, { type: 'upsertBackend', previousId: 'ghost', backend: newBackend })).toBe(state);
  });

  it('reset restores the base and clears dirty while still bumping the version', () => {
    const changed = draftReducer(fresh(), { type: 'deleteRoute', id: 'echo-route' });
    const reset = draftReducer(changed, { type: 'reset' });
    expect(reset.draft).toEqual(reset.base);
    expect(reset.dirty).toBe(false);
    expect(reset.version).toBe(2);
  });

  it('never mutates the previous state', () => {
    const state = fresh();
    const snapshot = JSON.stringify(state);
    draftReducer(state, { type: 'deleteRoute', id: 'echo-route' });
    expect(JSON.stringify(state)).toBe(snapshot);
  });
});

describe('idInUse', () => {
  it('ignores the resource being edited', () => {
    const { draft } = fresh();
    expect(idInUse(draft, 'route', 'echo-route', null)).toBe(true);
    expect(idInUse(draft, 'route', 'echo-route', 'echo-route')).toBe(false);
  });
});
```

- [ ] **Step 2: Run them to verify they fail**

Run: `pnpm vitest run src/draft`
Expected: FAIL, `Failed to resolve import "./example"`.

- [ ] **Step 3: Implement the example loader, reference helpers and reducer**

`apps/web-console/src/draft/example.ts`:

```ts
import type { GatewayConfig } from '../contract/native-config';
import exampleJson from '../../../../examples/standalone/gateway.json';

/** The bundled example configuration. Always cloned before use; never mutated. */
export function loadExampleConfig(): GatewayConfig {
  return structuredClone(exampleJson as GatewayConfig);
}
```

`apps/web-console/src/draft/references.ts`:

```ts
import type { GatewayConfig } from '../contract/native-config';

export type ResourceKind = 'route' | 'backend' | 'policy';

/** IDs of routes that reference the given backend or policy. Routes are never referenced. */
export function referencingRoutes(config: GatewayConfig, kind: ResourceKind, id: string): string[] {
  if (kind === 'route') return [];
  return config.spec.routes
    .filter((route) =>
      kind === 'backend'
        ? route.action.backend_refs.some((ref) => ref.backend_id === id)
        : route.policy_ids.includes(id),
    )
    .map((route) => route.id);
}

/** True when another resource of the same kind already uses `id`. `exceptId` is the resource being edited. */
export function idInUse(
  config: GatewayConfig,
  kind: ResourceKind,
  id: string,
  exceptId: string | null,
): boolean {
  const list =
    kind === 'route'
      ? config.spec.routes
      : kind === 'backend'
        ? config.spec.backends
        : config.spec.policies;
  return list.some((item) => item.id === id && item.id !== exceptId);
}
```

`apps/web-console/src/draft/reducer.ts`:

```ts
import type { Backend, GatewayConfig, Policy, Route } from '../contract/native-config';
import { idInUse, referencingRoutes } from './references';

export interface DraftState {
  /** The configuration the draft started from (the bundled example in U1). */
  base: GatewayConfig;
  /** The single versioned draft document. Routes, upstreams and policies are views over it. */
  draft: GatewayConfig;
  /** Increments on every change that alters the draft. */
  version: number;
  /** True when the draft differs from `base`. */
  dirty: boolean;
}

export type DraftAction =
  | { type: 'upsertRoute'; previousId: string | null; route: Route }
  | { type: 'deleteRoute'; id: string }
  | { type: 'upsertBackend'; previousId: string | null; backend: Backend }
  | { type: 'deleteBackend'; id: string }
  | { type: 'upsertPolicy'; previousId: string | null; policy: Policy }
  | { type: 'deletePolicy'; id: string }
  | { type: 'reset' };

export function initialDraftState(base: GatewayConfig): DraftState {
  return { base, draft: structuredClone(base), version: 0, dirty: false };
}

function sameConfig(a: GatewayConfig, b: GatewayConfig): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

function commit(state: DraftState, draft: GatewayConfig): DraftState {
  return { ...state, draft, version: state.version + 1, dirty: !sameConfig(draft, state.base) };
}

function upsert<T extends { id: string }>(list: T[], previousId: string | null, item: T): T[] {
  if (previousId === null) return [...list, item];
  return list.map((existing) => (existing.id === previousId ? item : existing));
}

/**
 * Pure reducer. Changes that would break referential integrity are ignored (state is returned
 * unchanged); the UI checks `idInUse` / `referencingRoutes` first and explains the refusal.
 */
export function draftReducer(state: DraftState, action: DraftAction): DraftState {
  const { draft } = state;
  switch (action.type) {
    case 'reset':
      return { ...state, draft: structuredClone(state.base), version: state.version + 1, dirty: false };

    case 'upsertRoute': {
      if (idInUse(draft, 'route', action.route.id, action.previousId)) return state;
      if (action.previousId !== null && !draft.spec.routes.some((r) => r.id === action.previousId)) {
        return state;
      }
      const routes = upsert(draft.spec.routes, action.previousId, structuredClone(action.route));
      return commit(state, { ...draft, spec: { ...draft.spec, routes } });
    }

    case 'deleteRoute': {
      if (!draft.spec.routes.some((r) => r.id === action.id)) return state;
      const routes = draft.spec.routes.filter((r) => r.id !== action.id);
      return commit(state, { ...draft, spec: { ...draft.spec, routes } });
    }

    case 'upsertBackend': {
      const { previousId, backend } = action;
      if (idInUse(draft, 'backend', backend.id, previousId)) return state;
      if (previousId !== null && !draft.spec.backends.some((b) => b.id === previousId)) return state;
      const backends = upsert(draft.spec.backends, previousId, structuredClone(backend));
      const renamed = previousId !== null && previousId !== backend.id;
      const routes = renamed
        ? draft.spec.routes.map((route) => ({
            ...route,
            action: {
              ...route.action,
              backend_refs: route.action.backend_refs.map((ref) =>
                ref.backend_id === previousId ? { ...ref, backend_id: backend.id } : ref,
              ),
            },
          }))
        : draft.spec.routes;
      return commit(state, { ...draft, spec: { ...draft.spec, backends, routes } });
    }

    case 'deleteBackend': {
      if (!draft.spec.backends.some((b) => b.id === action.id)) return state;
      if (referencingRoutes(draft, 'backend', action.id).length > 0) return state;
      const backends = draft.spec.backends.filter((b) => b.id !== action.id);
      return commit(state, { ...draft, spec: { ...draft.spec, backends } });
    }

    case 'upsertPolicy': {
      const { previousId, policy } = action;
      if (idInUse(draft, 'policy', policy.id, previousId)) return state;
      if (previousId !== null && !draft.spec.policies.some((p) => p.id === previousId)) return state;
      const policies = upsert(draft.spec.policies, previousId, structuredClone(policy));
      const renamed = previousId !== null && previousId !== policy.id;
      const routes = renamed
        ? draft.spec.routes.map((route) => ({
            ...route,
            policy_ids: route.policy_ids.map((id) => (id === previousId ? policy.id : id)),
          }))
        : draft.spec.routes;
      return commit(state, { ...draft, spec: { ...draft.spec, policies, routes } });
    }

    case 'deletePolicy': {
      if (!draft.spec.policies.some((p) => p.id === action.id)) return state;
      if (referencingRoutes(draft, 'policy', action.id).length > 0) return state;
      const policies = draft.spec.policies.filter((p) => p.id !== action.id);
      return commit(state, { ...draft, spec: { ...draft.spec, policies } });
    }
  }
}
```


- [ ] **Step 4: Run the tests to verify they pass**

Run: `pnpm vitest run src/draft`
Expected: PASS, `Tests  13 passed (13)`.

- [ ] **Step 5: Typecheck and lint**

Run: `pnpm typecheck && pnpm lint`
Expected: exit 0.

- [ ] **Step 6: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/src/draft
git commit -m "feat(console): add versioned draft reducer with referential integrity" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Structure-only schema check and the draft provider

**Files:**
- Create: `apps/web-console/src/schema/schemaCheck.ts`, `apps/web-console/src/draft/DraftProvider.tsx`
- Test: `apps/web-console/src/schema/schemaCheck.test.ts`

**Interfaces:**
- Consumes: `loadExampleConfig`, `draftReducer`, `initialDraftState`, `DraftAction`, `DraftState` (Task 2).
- Produces:
  - `interface SchemaIssue { code: string; pointer: string; message: string }` (pointer is RFC 6901, same shape as the Rust compiler errors).
  - `checkSchema(document: unknown): SchemaIssue[]` — codes `schema.required`, `schema.unknown_field`, `schema.min_items`, `schema.pattern`, otherwise `schema.<ajv keyword>`; policy `oneOf` errors filtered to the branch matching `kind`.
  - `issuesUnder(issues, pointer): SchemaIssue[]` — issues at `pointer` or below it (`/spec/routes/1` does not match `/spec/routes/10`).
  - `<DraftProvider initialConfig?>` and `useDraft(): DraftState & { dispatch; issues: SchemaIssue[] }`.

- [ ] **Step 1: Write the failing schema-check tests**

`apps/web-console/src/schema/schemaCheck.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../draft/example';
import { checkSchema, issuesUnder } from './schemaCheck';

describe('checkSchema', () => {
  it('accepts the bundled example', () => {
    expect(checkSchema(loadExampleConfig())).toEqual([]);
  });

  it('reports a missing required field with a JSON pointer to the field', () => {
    const config = loadExampleConfig() as unknown as { spec: { routes: Record<string, unknown>[] } };
    delete config.spec.routes[0]!.listener_id;
    expect(checkSchema(config)).toContainEqual({
      code: 'schema.required',
      pointer: '/spec/routes/0/listener_id',
      message: 'This field is required.',
    });
  });

  it('reports an unknown field', () => {
    const config = loadExampleConfig() as unknown as { spec: { backends: Record<string, unknown>[] } };
    config.spec.backends[0]!.colour = 'purple';
    expect(checkSchema(config)).toContainEqual({
      code: 'schema.unknown_field',
      pointer: '/spec/backends/0/colour',
      message: 'Unknown field "colour".',
    });
  });

  it('reports an invalid ID pattern and a path that does not start with a slash', () => {
    const config = loadExampleConfig();
    config.spec.routes[0]!.id = 'Echo Route';
    config.spec.routes[0]!.matches[0]!.path.value = 'api';
    const pointers = checkSchema(config).map((issue) => `${issue.code} ${issue.pointer}`);
    expect(pointers).toContain('schema.pattern /spec/routes/0/id');
    expect(pointers).toContain('schema.pattern /spec/routes/0/matches/0/path/value');
  });

  it('reports an empty routes list as minItems', () => {
    const config = loadExampleConfig();
    config.spec.routes = [];
    expect(checkSchema(config)).toContainEqual({
      code: 'schema.min_items',
      pointer: '/spec/routes',
      message: 'Add at least 1 item.',
    });
  });

  it('only reports errors from the policy branch that matches its kind', () => {
    const config = loadExampleConfig();
    const policy = config.spec.policies[0]!;
    if (policy.kind !== 'local_rate_limit') throw new Error('example changed');
    policy.burst = 0;
    const issues = checkSchema(config);
    expect(issues).toEqual([
      { code: 'schema.minimum', pointer: '/spec/policies/0/burst', message: 'Value must be >= 1.' },
    ]);
  });
});

describe('issuesUnder', () => {
  it('selects issues for one resource without matching sibling prefixes', () => {
    const issues = [
      { code: 'a', pointer: '/spec/routes/1/id', message: '' },
      { code: 'b', pointer: '/spec/routes/10/id', message: '' },
      { code: 'c', pointer: '/spec/routes/1', message: '' },
    ];
    expect(issuesUnder(issues, '/spec/routes/1').map((i) => i.code)).toEqual(['a', 'c']);
  });
});
```

- [ ] **Step 2: Run them to verify they fail**

Run: `pnpm vitest run src/schema`
Expected: FAIL, `Failed to resolve import "./schemaCheck"`.

- [ ] **Step 3: Implement the schema check**

`strictRequired` must be `false`: the schema's `if/then` blocks require `tls`/`server_name`, which are declared on the parent object, and Ajv strict mode otherwise refuses to compile it.

`apps/web-console/src/schema/schemaCheck.ts`:

```ts
import Ajv2020, { type ErrorObject } from 'ajv/dist/2020';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';

/** Same shape as the Rust compiler's errors so U2 can map both onto the same fields. */
export interface SchemaIssue {
  code: string;
  /** RFC 6901 JSON pointer into the draft document. */
  pointer: string;
  message: string;
}

// strictRequired is off: the schema's if/then blocks require properties declared on the parent.
const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false });
const validate = ajv.compile(schema);

const POLICY_BRANCH = /^#\/\$defs\/policy\/oneOf\/(\d+)\//;
const POLICY_KINDS = ['local_rate_limit', 'jwt'] as const;

function valueAt(document: unknown, pointer: string): unknown {
  if (pointer === '') return document;
  return pointer
    .slice(1)
    .split('/')
    .map((part) => part.replace(/~1/g, '/').replace(/~0/g, '~'))
    .reduce<unknown>(
      (node, key) => (node !== null && typeof node === 'object' ? (node as Record<string, unknown>)[key] : undefined),
      document,
    );
}

/** Policies are a oneOf; keep only errors from the branch that matches the policy's `kind`. */
function relevant(error: ErrorObject, document: unknown): boolean {
  const branch = POLICY_BRANCH.exec(error.schemaPath);
  if (!branch) return true;
  const policyPointer = error.instancePath.split('/').slice(0, 4).join('/');
  const kind = (valueAt(document, policyPointer) as { kind?: unknown } | undefined)?.kind;
  const index = POLICY_KINDS.indexOf(kind as (typeof POLICY_KINDS)[number]);
  return index === -1 || index === Number(branch[1]);
}

function describe(error: ErrorObject): SchemaIssue {
  const { keyword, params, instancePath } = error;
  switch (keyword) {
    case 'required': {
      const property = (params as { missingProperty: string }).missingProperty;
      return { code: 'schema.required', pointer: `${instancePath}/${property}`, message: 'This field is required.' };
    }
    case 'additionalProperties': {
      const property = (params as { additionalProperty: string }).additionalProperty;
      return {
        code: 'schema.unknown_field',
        pointer: `${instancePath}/${property}`,
        message: `Unknown field "${property}".`,
      };
    }
    case 'minItems': {
      const limit = (params as { limit: number }).limit;
      return {
        code: 'schema.min_items',
        pointer: instancePath,
        message: `Add at least ${limit} item${limit === 1 ? '' : 's'}.`,
      };
    }
    case 'pattern':
      return {
        code: 'schema.pattern',
        pointer: instancePath,
        message: instancePath.endsWith('/value')
          ? 'Must start with "/".'
          : instancePath.endsWith('/jwks_url')
            ? 'Must be an https:// URL.'
            : 'Use lowercase letters, digits and hyphens, starting with a letter (max 63).',
      };
    default:
      return { code: `schema.${keyword}`, pointer: instancePath, message: `Value ${error.message ?? 'is invalid'}.` };
  }
}

/** Structure-only check against the shared JSON Schema. Semantic validation belongs to the Rust compiler (U2). */
export function checkSchema(document: unknown): SchemaIssue[] {
  if (validate(document)) return [];
  const seen = new Set<string>();
  const issues: SchemaIssue[] = [];
  for (const error of validate.errors ?? []) {
    if (error.keyword === 'oneOf' || error.keyword === 'if' || !relevant(error, document)) continue;
    const issue = describe(error);
    const key = `${issue.pointer}|${issue.code}`;
    if (!seen.has(key)) {
      seen.add(key);
      issues.push(issue);
    }
  }
  return issues;
}

/** Issues at `pointer` or below it, e.g. issuesUnder(issues, '/spec/routes/0'). */
export function issuesUnder(issues: SchemaIssue[], pointer: string): SchemaIssue[] {
  return issues.filter((issue) => issue.pointer === pointer || issue.pointer.startsWith(`${pointer}/`));
}
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `pnpm vitest run src/schema`
Expected: PASS, `Tests  7 passed (7)`.

- [ ] **Step 5: Add the draft provider**

The provider is exercised through the full-app tests from Task 4 onward.

`apps/web-console/src/draft/DraftProvider.tsx`:

```tsx
import { createContext, useContext, useMemo, useReducer, type Dispatch, type ReactNode } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { checkSchema, type SchemaIssue } from '../schema/schemaCheck';
import { loadExampleConfig } from './example';
import { draftReducer, initialDraftState, type DraftAction, type DraftState } from './reducer';

interface DraftContextValue extends DraftState {
  dispatch: Dispatch<DraftAction>;
  /** Structure-only schema issues for the current draft. Never semantic validation. */
  issues: SchemaIssue[];
}

const DraftContext = createContext<DraftContextValue | null>(null);

export function DraftProvider({
  children,
  initialConfig,
}: {
  children: ReactNode;
  initialConfig?: GatewayConfig;
}) {
  const [state, dispatch] = useReducer(
    draftReducer,
    initialConfig ?? loadExampleConfig(),
    initialDraftState,
  );
  const issues = useMemo(() => checkSchema(state.draft), [state.draft]);
  const value = useMemo(() => ({ ...state, dispatch, issues }), [state, issues]);
  return <DraftContext.Provider value={value}>{children}</DraftContext.Provider>;
}

export function useDraft(): DraftContextValue {
  const value = useContext(DraftContext);
  if (!value) throw new Error('useDraft must be used inside <DraftProvider>');
  return value;
}
```

- [ ] **Step 6: Typecheck, lint and run all unit tests**

Run: `pnpm typecheck && pnpm lint && pnpm test`
Expected: exit 0; `Tests  39 passed (39)`.

- [ ] **Step 7: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/src/schema apps/web-console/src/draft/DraftProvider.tsx
git commit -m "feat(console): add structure-only schema check and draft provider" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: App shell, navigation skeleton, header actions, Overview and Planned pages

**Files:**
- Create: `apps/web-console/src/i18n/strings.ts`
- Create: `apps/web-console/src/ui/{Badge.tsx,Badge.module.css,Button.tsx,Button.module.css,ConfirmDialog.tsx,ConfirmDialog.module.css,Card.module.css,PageHeader.tsx,PageHeader.module.css,FieldIssues.tsx,FieldIssues.module.css,forms.module.css}`
- Create: `apps/web-console/src/shell/{nav.ts,Sidebar.tsx,Sidebar.module.css,exportDraft.ts,Header.tsx,Header.module.css,AppShell.tsx,AppShell.module.css}`
- Create: `apps/web-console/src/pages/{PlannedPage.tsx,NotFoundPage.tsx,OverviewPage.tsx,OverviewPage.module.css}`
- Create: `apps/web-console/src/routes.tsx`, `apps/web-console/src/main.tsx`, `apps/web-console/src/test/renderApp.tsx`
- Test: `apps/web-console/src/shell/AppShell.test.tsx`, `apps/web-console/src/pages/OverviewPage.test.tsx`

**Interfaces:**
- Consumes: `useDraft`, `DraftProvider` (Task 3); `SchemaIssue` (Task 3).
- Produces:
  - `strings` (all UI copy; later tasks read `strings.routes`, `strings.routeEditor`, `strings.upstreams`, `strings.policies`).
  - UI primitives: `Badge({tone: 'neutral'|'primary'|'success'|'warning'|'danger', icon?, children})`, `Button(ButtonProps & {variant?: 'primary'|'secondary'|'quiet'|'danger'})` (React Aria button), `ConfirmDialog({isOpen,title,body,confirmLabel,cancelLabel,tone?,onConfirm,onCancel})` (role `alertdialog`), `PageHeader({title,badges?,actions?})`, `FieldIssues({id, issues})`; CSS modules `Card.module.css` (`card`, `cardHeader`, `cardTitle`), `forms.module.css` (`form, fieldset, legend, step, field, row, label, help, input, select, textarea, checkboxes, checkbox, note, formActions`), `Button.module.css` classes `button primary secondary quiet danger` (used to style `<Link>`s as buttons).
  - Navigation: `navigation: NavEntry[]`, `isGroup`, `plannedItems(): NavItem[]` (17 planned pages; the group has 12 children); group panel id generated per Sidebar instance with `useId()` and referenced by the toggle's `aria-controls` (amended during execution: the Sidebar renders twice, persistent + drawer, so a literal id would be duplicated).
  - `appRoutes: RouteObject[]` in `src/routes.tsx` (later tasks replace this file with a version that adds their routes); `renderApp(path): { router, user, ...RenderResult }` test helper.
  - `draftToJson(config): string`, `downloadDraft(config, filename?)`.

- [ ] **Step 1: Write the failing shell and Overview tests**

`apps/web-console/src/shell/AppShell.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { strings } from '../i18n/strings';
import { renderApp } from '../test/renderApp';
import { navigation, plannedItems } from './nav';

describe('app shell', () => {
  it('shows the workspace context and honest status badges', async () => {
    renderApp('/');
    expect(await screen.findByText('Example workspace · source: file · not connected')).toBeInTheDocument();
    expect(screen.getByText('Configuration example')).toBeInTheDocument();
    expect(screen.getByText('Not connected')).toBeInTheDocument();
    expect(screen.getByText('Draft matches example')).toBeInTheDocument();
  });

  it('renders Validate, Explain and Apply disabled with a written reason', async () => {
    renderApp('/');
    for (const [name, reason] of [
      ['Validate', 'Requires local console (U2)'],
      ['Explain', 'Requires local console (U2)'],
      ['Apply', 'Requires runtime apply (U3)'],
    ] as const) {
      const button = await screen.findByRole('button', { name });
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(reason);
    }
  });

  it('announces the structure-only schema check result', async () => {
    renderApp('/');
    const status = await screen.findByRole('status');
    expect(status).toHaveTextContent('Schema check — structure only');
    expect(status).toHaveTextContent('No structural issues');
  });

  it('lists every navigation entry including the Reverse Proxy & Ingress Controller group', async () => {
    const { user } = renderApp('/');
    const nav = await screen.findByRole('navigation', { name: strings.nav.main });
    for (const entry of navigation) {
      if ('children' in entry) continue;
      expect(within(nav).getByRole('link', { name: new RegExp(`^${entry.label}`) })).toBeInTheDocument();
    }
    const group = within(nav).getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
    expect(group).toHaveAttribute('aria-expanded', 'false');
    await user.click(group);
    expect(group).toHaveAttribute('aria-expanded', 'true');
    expect(within(nav).getByRole('link', { name: /^Diagnostics & Topology/ })).toBeInTheDocument();
  });

  it('has twelve Reverse Proxy children and seventeen planned pages', () => {
    const group = navigation.find((e) => 'children' in e);
    expect(group && 'children' in group ? group.children.length : 0).toBe(12);
    expect(plannedItems().length).toBe(17);
  });

  it('renders a planned page with no actions and its prerequisites', async () => {
    renderApp('/reverse-proxy/tcp-udp-routers');
    expect(await screen.findByRole('heading', { level: 1, name: 'TCP & UDP Routers' })).toBeInTheDocument();
    expect(screen.getByText('R6 L4 profile; FR-76, FR-77.')).toBeInTheDocument();
    const main = screen.getByRole('main');
    expect(within(main).queryByRole('button')).toBeNull();
    // The group is expanded and the child marked current when a child page is open.
    expect(screen.getByRole('link', { name: /^TCP & UDP Routers/ })).toHaveAttribute('aria-current', 'page');
  });

  it('marks the active top-level item', async () => {
    renderApp('/upstreams');
    expect(await screen.findByRole('link', { name: 'Upstreams' })).toHaveAttribute('aria-current', 'page');
  });
});
```

`apps/web-console/src/pages/OverviewPage.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../test/renderApp';

describe('Overview', () => {
  it('shows configuration counts and the disconnected banner, no traffic metrics', async () => {
    renderApp('/');
    expect(await screen.findByText('No gateway is connected. Configuration changes are not live.')).toBeInTheDocument();
    const main = screen.getByRole('main');
    const count = (label: string) => within(main).getByText(label).nextElementSibling?.textContent;
    expect(count('Listeners')).toBe('1');
    expect(count('Routes')).toBe('1');
    expect(count('Upstreams')).toBe('1');
    expect(count('Policies')).toBe('1');
    expect(count('Plugins')).toBe('0');
    expect(within(main).queryByText(/req\/s|latency|error rate/i)).toBeNull();
  });
});
```

- [ ] **Step 2: Run them to verify they fail**

Run: `pnpm vitest run src/shell src/pages/OverviewPage.test.tsx`
Expected: FAIL, `Failed to resolve import "../i18n/strings"` / `"../test/renderApp"`.

- [ ] **Step 3: Write the string catalogue**

`apps/web-console/src/i18n/strings.ts`:

```ts
/**
 * English UI copy. Every user-visible string lives here so an Indonesian catalogue can be added
 * later without touching components. Strings marked VERBATIM come from the spec/design docs.
 */
export const strings = {
  product: 'ZAAF Gracia',
  productSubtitle: 'API Gateway console',
  skipToContent: 'Skip to main content',

  // VERBATIM (spec §4.3 header)
  workspaceContext: 'Example workspace · source: file · not connected',

  actions: {
    validate: 'Validate',
    explain: 'Explain',
    apply: 'Apply',
    // VERBATIM (spec §4.3)
    requiresLocalConsole: 'Requires local console (U2)',
    requiresRuntimeApply: 'Requires runtime apply (U3)',
    resetToExample: 'Reset to example',
    exportJson: 'Export JSON',
    resetConfirmTitle: 'Reset the draft to the example?',
    resetConfirmBody: 'All changes in this draft will be lost.',
    resetConfirm: 'Reset draft',
    cancel: 'Cancel',
  },

  schemaCheck: {
    // VERBATIM (spec §4.2)
    label: 'Schema check — structure only',
    ok: 'No structural issues',
    issues: (count: number) => `${count} structural issue${count === 1 ? '' : 's'}`,
  },

  status: {
    example: 'Configuration example',
    notConnected: 'Not connected',
    draftUnchanged: 'Draft matches example',
    draftModified: 'Draft modified',
    planned: 'Planned',
    perNode: 'Per node',
  },

  // VERBATIM (docs/ui/WEB_CONSOLE_DESIGN.md §6)
  disconnectedBanner: 'No gateway is connected. Configuration changes are not live.',
  emptyRoutes: 'Create your first route to connect requests to an upstream.',
  missingUpstream: 'This route refers to an upstream that does not exist.',

  nav: {
    main: 'Main navigation',
    openMenu: 'Open navigation',
    closeMenu: 'Close navigation',
    reverseProxyGroup: 'Reverse Proxy & Ingress Controller',
  },

  overview: {
    title: 'Overview',
    intro: 'Counts come from the draft configuration. Traffic metrics appear only when a gateway is connected.',
    listeners: 'Listeners',
    routes: 'Routes',
    upstreams: 'Upstreams',
    policies: 'Policies',
    plugins: 'Plugins',
  },

  routes: {
    title: 'API Routes',
    newRoute: 'New route',
    search: 'Search routes',
    methodFilter: 'Method',
    allMethods: 'All methods',
    noResults: 'No routes match the current search and filter.',
    columns: { route: 'Route', hostnames: 'Hostnames', match: 'Match', methods: 'Methods', upstream: 'Upstream', policies: 'Policies' },
    inspectorEmpty: 'Select a route to see how requests flow through it.',
    requestPath: 'Request path',
    listener: 'Listener',
    match: 'Match',
    policies: 'Policies',
    upstream: 'Upstream',
    noPolicies: 'No policies',
    edit: 'Edit route',
    delete: 'Delete route',
    deleteConfirmTitle: (id: string) => `Delete route ${id}?`,
    deleteConfirmBody: 'The route is removed from the draft. Nothing changes on any gateway.',
    issuesHeading: 'Schema issues for this route',
  },

  routeEditor: {
    createTitle: 'New route',
    editTitle: (id: string) => `Edit route ${id}`,
    identity: 'Identity',
    match: 'Match',
    upstream: 'Upstream',
    policy: 'Policy',
    id: 'Route ID',
    idHelp: 'Lowercase letters, digits and hyphens; starts with a letter.',
    listener: 'Listener',
    hostnames: 'Hostnames',
    hostnamesHelp: 'One hostname per line.',
    pathType: 'Path match type',
    pathValue: 'Path',
    methods: 'Methods',
    backend: 'Upstream',
    weight: 'Weight',
    policies: 'Policies applied to this route',
    noPoliciesDefined: 'No policies are defined in this draft.',
    extraMatches: (count: number) =>
      `This route has ${count} matches. The editor changes the first one; the others are kept unchanged.`,
    extraBackends: (count: number) =>
      `This route has ${count} upstream references. The editor changes the first one; the others are kept unchanged.`,
    duplicateId: 'Another route already uses this ID.',
    save: 'Save to draft',
    cancel: 'Cancel',
    unsavedTitle: 'Discard unsaved changes?',
    unsavedBody: 'Your edits to this form have not been saved to the draft.',
    keepEditing: 'Keep editing',
    discard: 'Discard changes',
  },

  upstreams: {
    title: 'Upstreams',
    newUpstream: 'New upstream',
    empty: 'No upstreams in this draft.',
    endpoints: 'Endpoints',
    tls: 'TLS',
    tlsOn: (serverName: string) => `On (${serverName})`,
    tlsOff: 'Off',
    usedBy: 'Used by',
    unused: 'Not used by any route',
    edit: 'Edit',
    delete: 'Delete',
    deleteBlocked: (routes: string[]) =>
      `Cannot delete: used by ${routes.join(', ')}. Change those routes first.`,
    createTitle: 'New upstream',
    editTitle: (id: string) => `Edit upstream ${id}`,
    id: 'Upstream ID',
    protocol: 'Protocol',
    loadBalancing: 'Load balancing',
    roundRobin: 'Round robin',
    address: 'Address',
    addressHelp: 'host:port, for example 127.0.0.1:9000',
    weight: 'Weight',
    addEndpoint: 'Add endpoint',
    removeEndpoint: (n: number) => `Remove endpoint ${n}`,
    tlsEnabled: 'Use TLS to this upstream',
    serverName: 'TLS server name',
    duplicateId: 'Another upstream already uses this ID.',
    save: 'Save to draft',
    cancel: 'Cancel',
  },

  policies: {
    title: 'Policies',
    newRateLimit: 'New rate limit',
    newJwt: 'New JWT policy',
    empty: 'No policies in this draft.',
    kindRateLimit: 'Local rate limit',
    kindJwt: 'JWT (RS256)',
    rate: 'Rate (requests/second)',
    burst: 'Burst (tokens)',
    key: 'Limit key',
    keyClientIp: 'Client IP',
    keyJwtSubject: 'JWT subject',
    perNodeNote: 'Enforced separately on each gateway node; not a cluster-wide quota.',
    issuer: 'Issuer',
    audience: 'Audience',
    jwksUrl: 'JWKS URL',
    refresh: 'JWKS refresh (seconds)',
    maxStale: 'Maximum key age (seconds)',
    skew: 'Clock skew (seconds)',
    usedBy: 'Used by',
    unused: 'Not used by any route',
    edit: 'Edit',
    delete: 'Delete',
    deleteBlocked: (routes: string[]) =>
      `Cannot delete: used by ${routes.join(', ')}. Change those routes first.`,
    createTitle: (kind: string) => `New ${kind}`,
    editTitle: (id: string) => `Edit policy ${id}`,
    id: 'Policy ID',
    duplicateId: 'Another policy already uses this ID.',
    save: 'Save to draft',
    cancel: 'Cancel',
  },

  planned: {
    badge: 'Planned',
    intro: 'This area is not available yet. Nothing on this page changes the configuration.',
    willDo: 'What this page will do',
    prerequisites: 'Prerequisites',
  },

  notFound: 'Page not found.',
} as const;
```

- [ ] **Step 4: Write the UI primitives**

`apps/web-console/src/ui/Badge.tsx`:

```tsx
import type { ReactNode } from 'react';
import styles from './Badge.module.css';

export type BadgeTone = 'neutral' | 'primary' | 'success' | 'warning' | 'danger';

/** Status pill. Always carries text; colour is never the only signal. */
export function Badge({ tone = 'neutral', icon, children }: { tone?: BadgeTone; icon?: ReactNode; children: ReactNode }) {
  return (
    <span className={`${styles.badge} ${styles[tone]}`}>
      {icon}
      {children}
    </span>
  );
}
```

`apps/web-console/src/ui/Badge.module.css`:

```css
.badge {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: 2px var(--space-3);
  border-radius: var(--radius-pill);
  font-size: 13px;
  font-weight: 500;
  line-height: 1.6;
  white-space: nowrap;
}
.badge svg {
  width: 14px;
  height: 14px;
}
.neutral {
  background: var(--color-surface-subtle);
  color: var(--color-muted);
}
.primary {
  background: var(--color-selection);
  color: var(--color-primary-hover);
}
.success {
  background: var(--color-success-tint);
  color: var(--color-success);
}
.warning {
  background: var(--color-warning-tint);
  color: var(--color-warning);
}
.danger {
  background: var(--color-danger-tint);
  color: var(--color-danger);
}
```

`apps/web-console/src/ui/Button.tsx`:

```tsx
import { Button as AriaButton, type ButtonProps } from 'react-aria-components';
import styles from './Button.module.css';

export type ButtonVariant = 'primary' | 'secondary' | 'quiet' | 'danger';

export function Button({ variant = 'secondary', className, ...props }: ButtonProps & { variant?: ButtonVariant }) {
  return <AriaButton {...props} className={`${styles.button} ${styles[variant]} ${className ?? ''}`} />;
}
```

`apps/web-console/src/ui/Button.module.css`:

```css
.button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  min-height: var(--control-height);
  padding: 0 var(--space-4);
  border-radius: var(--radius-control);
  border: 1px solid transparent;
  font-weight: 500;
  font-size: 14px;
  cursor: pointer;
  text-decoration: none;
  transition:
    background-color var(--transition-fast),
    border-color var(--transition-fast);
}
.button svg {
  width: 16px;
  height: 16px;
}
.button[data-focus-visible] {
  outline: 3px solid var(--color-primary);
  outline-offset: 2px;
}
.button[data-disabled],
.button:disabled {
  cursor: not-allowed;
  opacity: 1;
  background: var(--color-surface-subtle);
  border-color: var(--color-border);
  color: var(--color-muted);
}
.primary {
  background: var(--color-primary);
  color: #ffffff;
}
.primary[data-hovered] {
  background: var(--color-primary-hover);
}
.secondary {
  background: var(--color-surface);
  border-color: var(--color-control-border);
  color: var(--color-ink);
}
.secondary[data-hovered] {
  background: var(--color-selection);
}
.quiet {
  background: transparent;
  color: var(--color-primary-hover);
}
.quiet[data-hovered] {
  background: var(--color-selection);
}
.danger {
  background: var(--color-surface);
  border-color: var(--color-danger);
  color: var(--color-danger);
}
.danger[data-hovered] {
  background: var(--color-danger-tint);
}
```

`apps/web-console/src/ui/ConfirmDialog.tsx`:

```tsx
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { Button } from './Button';
import styles from './ConfirmDialog.module.css';

export interface ConfirmDialogProps {
  isOpen: boolean;
  title: string;
  body: string;
  confirmLabel: string;
  cancelLabel: string;
  tone?: 'primary' | 'danger';
  onConfirm: () => void;
  onCancel: () => void;
}

/** Modal confirmation with focus trap, Escape to cancel and focus return (React Aria). */
export function ConfirmDialog({
  isOpen,
  title,
  body,
  confirmLabel,
  cancelLabel,
  tone = 'primary',
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  return (
    <ModalOverlay
      isOpen={isOpen}
      isDismissable
      onOpenChange={(open) => !open && onCancel()}
      className={styles.overlay}
    >
      <Modal className={styles.modal}>
        <Dialog role="alertdialog" className={styles.dialog}>
          <Heading slot="title" className={styles.title}>
            {title}
          </Heading>
          <p className={styles.body}>{body}</p>
          <div className={styles.actions}>
            <Button variant="secondary" onPress={onCancel} autoFocus>
              {cancelLabel}
            </Button>
            <Button variant={tone === 'danger' ? 'danger' : 'primary'} onPress={onConfirm}>
              {confirmLabel}
            </Button>
          </div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}
```

`apps/web-console/src/ui/ConfirmDialog.module.css`:

```css
.overlay {
  position: fixed;
  inset: 0;
  z-index: 50;
  display: grid;
  place-items: center;
  padding: var(--space-4);
  background: rgb(32 26 50 / 45%);
}
.modal {
  width: min(440px, 100%);
}
.dialog {
  background: var(--color-surface);
  border-radius: var(--radius-card);
  padding: var(--space-6);
  box-shadow: var(--shadow-card);
  outline: none;
}
.title {
  font-size: 19px;
  margin-bottom: var(--space-2);
}
.body {
  margin: 0 0 var(--space-6);
  color: var(--color-muted);
}
.actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-3);
  flex-wrap: wrap;
}
```

`apps/web-console/src/ui/Card.module.css`:

```css
.card {
  background: var(--color-surface);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-card);
  padding: var(--space-6);
}
.cardHeader {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
  margin-bottom: var(--space-4);
}
.cardTitle {
  font-size: 19px;
}
```

`apps/web-console/src/ui/PageHeader.tsx`:

```tsx
import type { ReactNode } from 'react';
import styles from './PageHeader.module.css';

export function PageHeader({ title, badges, actions }: { title: string; badges?: ReactNode; actions?: ReactNode }) {
  return (
    <div className={styles.header}>
      <div className={styles.titleRow}>
        <h1 className={styles.title}>{title}</h1>
        {badges && <div className={styles.badges}>{badges}</div>}
      </div>
      {actions && <div className={styles.actions}>{actions}</div>}
    </div>
  );
}
```

`apps/web-console/src/ui/PageHeader.module.css`:

```css
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-4);
  flex-wrap: wrap;
  margin-bottom: var(--space-6);
}
.titleRow {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.title {
  font-size: 30px;
}
.badges,
.actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}
```

`apps/web-console/src/ui/FieldIssues.tsx`:

```tsx
import type { SchemaIssue } from '../schema/schemaCheck';
import styles from './FieldIssues.module.css';

/** Inline schema issues for one field. `id` is referenced by the field's aria-describedby. */
export function FieldIssues({ id, issues }: { id: string; issues: SchemaIssue[] }) {
  if (issues.length === 0) return null;
  return (
    <ul id={id} className={styles.issues}>
      {issues.map((issue) => (
        <li key={`${issue.pointer}-${issue.code}`}>{issue.message}</li>
      ))}
    </ul>
  );
}
```

`apps/web-console/src/ui/FieldIssues.module.css`:

```css
.issues {
  margin: var(--space-1) 0 0;
  padding: 0;
  list-style: none;
  color: var(--color-danger);
  font-size: 13px;
}
.issues li::before {
  content: '⚠ ';
}
```

`apps/web-console/src/ui/forms.module.css`:

```css
.form {
  display: grid;
  gap: var(--space-6);
}
.fieldset {
  border: 1px solid var(--color-border);
  border-radius: var(--radius-card);
  padding: var(--space-6);
  margin: 0;
  display: grid;
  gap: var(--space-4);
  background: var(--color-surface);
}
.legend {
  font-weight: 600;
  font-size: 18px;
  padding: 0 var(--space-2);
}
.step {
  color: var(--color-muted);
  font-weight: 500;
  margin-right: var(--space-2);
}
.field {
  display: grid;
  gap: var(--space-1);
}
.row {
  display: grid;
  gap: var(--space-4);
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
}
.label {
  font-weight: 500;
  font-size: 14px;
}
.help {
  color: var(--color-muted);
  font-size: 13px;
}
.input,
.select,
.textarea {
  min-height: var(--control-height);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--color-control-border);
  border-radius: var(--radius-control);
  background: var(--color-surface);
  width: 100%;
}
.textarea {
  min-height: 88px;
  resize: vertical;
}
.input[aria-invalid='true'],
.select[aria-invalid='true'],
.textarea[aria-invalid='true'] {
  border-color: var(--color-danger);
}
.checkboxes {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3) var(--space-4);
  border: 0;
  padding: 0;
  margin: 0;
}
.checkbox {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  min-height: 24px;
}
.checkbox input {
  width: 18px;
  height: 18px;
  accent-color: var(--color-primary);
}
.note {
  margin: 0;
  padding: var(--space-3) var(--space-4);
  border-radius: var(--radius-control);
  background: var(--color-warning-tint);
  color: var(--color-warning);
  font-size: 14px;
}
.formActions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-3);
  flex-wrap: wrap;
}
```


- [ ] **Step 5: Write the navigation model and shell**

Sidebar order and the twelve children follow `docs/ui/REVERSE_PROXY_INGRESS_MENU.md` §1–§2. Below 1200 px the persistent sidebar is hidden and the same `Sidebar` renders inside a React Aria modal drawer, which provides the focus trap, Escape to close and focus return.

`apps/web-console/src/shell/nav.ts`:

```ts
import {
  Activity,
  FileCog,
  LayoutDashboard,
  Network,
  Puzzle,
  Route as RouteIcon,
  Server,
  Settings,
  ShieldCheck,
  Waypoints,
  type LucideIcon,
} from 'lucide-react';

export interface PlannedInfo {
  /** What the page will do once its backend exists. */
  description: string;
  /** Task IDs and requirements from docs/IMPLEMENTATION_PLAN.md and the PRD. */
  prerequisites: string;
}

export interface NavItem {
  label: string;
  path: string;
  icon?: LucideIcon;
  planned?: PlannedInfo;
}

export interface NavGroup {
  label: string;
  icon: LucideIcon;
  /** Path prefix shared by all children; used to expand the group when a child is active. */
  basePath: string;
  children: NavItem[];
}

export type NavEntry = NavItem | NavGroup;

export function isGroup(entry: NavEntry): entry is NavGroup {
  return 'children' in entry;
}

const rp = (slug: string) => `/reverse-proxy/${slug}`;

/** Sidebar order follows docs/ui/REVERSE_PROXY_INGRESS_MENU.md §1. */
export const navigation: NavEntry[] = [
  { label: 'Overview', path: '/', icon: LayoutDashboard },
  { label: 'API Routes', path: '/routes', icon: RouteIcon },
  { label: 'Upstreams', path: '/upstreams', icon: Server },
  { label: 'Policies', path: '/policies', icon: ShieldCheck },
  {
    label: 'Plugins',
    path: '/plugins',
    icon: Puzzle,
    planned: {
      description: 'Manage Lua plugin bundles: capability, budget, binding to routes and versions.',
      prerequisites: 'V5 bounded Lua executor; U2 local console.',
    },
  },
  {
    label: 'Reverse Proxy & Ingress Controller',
    icon: Network,
    basePath: '/reverse-proxy',
    children: [
      {
        label: 'Overview',
        path: rp('overview'),
        planned: {
          description: 'Entry point, router, service and provider counts from the configuration, source freshness and items that need attention.',
          prerequisites: 'R8; FR-58, FR-81.',
        },
      },
      {
        label: 'EntryPoints & Listeners',
        path: rp('entrypoints'),
        planned: {
          description: 'Bind address, protocol, trusted proxies, limits and TLS defaults, showing which changes need a restart.',
          prerequisites: 'R1, R4; FR-59.',
        },
      },
      {
        label: 'HTTP Routers',
        path: rp('http-routers'),
        planned: {
          description: 'Host, path, header, query and method matching with priority and effective-match explain. Same routes as API Routes.',
          prerequisites: 'R1, R4, R8; FR-60, FR-70.',
        },
      },
      {
        label: 'TCP & UDP Routers',
        path: rp('tcp-udp-routers'),
        planned: {
          description: 'TCP, SNI, TLS termination or passthrough and UDP targets with limits and protocol applicability.',
          prerequisites: 'R6 L4 profile; FR-76, FR-77.',
        },
      },
      {
        label: 'Services & Load Balancing',
        path: rp('services'),
        planned: {
          description: 'Endpoints, pools, transport, health, weighted, hash and sticky balancing. Same backends as Upstreams.',
          prerequisites: 'R4; FR-67, FR-68, FR-75.',
        },
      },
      {
        label: 'Middlewares',
        path: rp('middlewares'),
        planned: {
          description: 'Versioned middleware chains with order, phase and protocol scope; mandatory security policies cannot be removed.',
          prerequisites: 'R4; FR-70, FR-71, FR-72, FR-83.',
        },
      },
      {
        label: 'TLS & Certificates',
        path: rp('tls'),
        planned: {
          description: 'Certificate references, issuers, challenges, renewal and expiry, showing safe metadata only.',
          prerequisites: 'V3, R5; FR-73, FR-74, FR-75.',
        },
      },
      {
        label: 'Service Discovery & Providers',
        path: rp('providers'),
        planned: {
          description: 'Provider scope, source owner, permissions, watch status, last sync, lease and errors.',
          prerequisites: 'R1, R2; FR-61, FR-62, FR-63, FR-66.',
        },
      },
      {
        label: 'Kubernetes Ingress',
        path: rp('kubernetes-ingress'),
        planned: {
          description: 'IngressClass, Ingress, Service, EndpointSlice and TLS Secret provenance and status. Kubernetes-owned resources are read-only.',
          prerequisites: 'K1–K3, R3; FR-64, FR-82, FR-85.',
        },
      },
      {
        label: 'Gateway API',
        path: rp('gateway-api'),
        planned: {
          description: 'GatewayClass, Gateway, HTTPRoute and GRPCRoute attachment, grants, conditions and supported profile.',
          prerequisites: 'K1–K4, R3; FR-20–24, FR-65, FR-85.',
        },
      },
      {
        label: 'Traffic Policies',
        path: rp('traffic-policies'),
        planned: {
          description: 'Canary, shadow, failover, retry and limit profiles with mirror redaction and attempt budgets.',
          prerequisites: 'R4, E3, E8; FR-69, FR-80.',
        },
      },
      {
        label: 'Diagnostics & Topology',
        path: rp('diagnostics'),
        planned: {
          description: 'Source → listener → router → chain → service → TLS graph with explain, desired versus active state and errors.',
          prerequisites: 'R8, U4, V7; FR-81, FR-82, FR-84.',
        },
      },
    ],
  },
  {
    label: 'Gateways',
    path: '/gateways',
    icon: Waypoints,
    planned: {
      description: 'Gateway nodes with desired and active revision, connection and staleness.',
      prerequisites: 'V6 runtime apply; C2/C3 managed distribution; U4.',
    },
  },
  {
    label: 'Configuration',
    path: '/configuration',
    icon: FileCog,
    planned: {
      description: 'Draft, validation, diff, publish and rollback of configuration revisions.',
      prerequisites: 'U2 local console for validation; U3 for apply.',
    },
  },
  {
    label: 'Activity',
    path: '/activity',
    icon: Activity,
    planned: {
      description: 'Audit trail of configuration changes and management events.',
      prerequisites: 'C1 control plane audit store.',
    },
  },
  {
    label: 'Settings',
    path: '/settings',
    icon: Settings,
    planned: {
      description: 'Administrator identity, roles, certificates and preferences.',
      prerequisites: 'C1 admin authentication and RBAC; U3.',
    },
  },
];

/** Every planned page, flattened, for routing and tests. */
export function plannedItems(entries: NavEntry[] = navigation): NavItem[] {
  return entries.flatMap((entry) =>
    isGroup(entry) ? entry.children.filter((c) => c.planned) : entry.planned ? [entry] : [],
  );
}
```

`apps/web-console/src/shell/Sidebar.tsx`:

```tsx
import { ChevronDown, ChevronRight } from 'lucide-react';
import { useState } from 'react';
import { NavLink, useLocation } from 'react-router';
import { strings } from '../i18n/strings';
import { isGroup, navigation, type NavEntry, type NavGroup, type NavItem } from './nav';
import styles from './Sidebar.module.css';

function ItemLink({ item, onNavigate }: { item: NavItem; onNavigate?: () => void }) {
  const Icon = item.icon;
  return (
    <NavLink
      to={item.path}
      end={item.path === '/'}
      className={({ isActive }) => `${styles.link} ${isActive ? styles.active : ''}`}
      onClick={onNavigate}
    >
      {Icon && <Icon aria-hidden="true" className={styles.icon} />}
      <span className={styles.label}>{item.label}</span>
      {item.planned && <span className={styles.planned}>{strings.status.planned}</span>}
    </NavLink>
  );
}

function Group({ group, onNavigate }: { group: NavGroup; onNavigate?: () => void }) {
  const { pathname } = useLocation();
  const containsActive = pathname.startsWith(group.basePath);
  const [open, setOpen] = useState(containsActive);
  const expanded = open || containsActive;
  const Icon = group.icon;
  const panelId = 'nav-group-reverse-proxy';
  return (
    <li>
      <button
        type="button"
        className={`${styles.link} ${styles.groupToggle} ${containsActive ? styles.groupActive : ''}`}
        aria-expanded={expanded}
        aria-controls={panelId}
        onClick={() => setOpen(!expanded)}
      >
        <Icon aria-hidden="true" className={styles.icon} />
        <span className={styles.label}>{group.label}</span>
        {expanded ? (
          <ChevronDown aria-hidden="true" className={styles.chevron} />
        ) : (
          <ChevronRight aria-hidden="true" className={styles.chevron} />
        )}
      </button>
      <ul id={panelId} className={styles.children} hidden={!expanded}>
        {group.children.map((child) => (
          <li key={child.path}>
            <ItemLink item={child} onNavigate={onNavigate} />
          </li>
        ))}
      </ul>
    </li>
  );
}

export function Sidebar({ entries = navigation, onNavigate }: { entries?: NavEntry[]; onNavigate?: () => void }) {
  return (
    <nav aria-label={strings.nav.main} className={styles.sidebar}>
      <div className={styles.brand}>
        <span className={styles.logo} aria-hidden="true">
          Z
        </span>
        <span>
          <span className={styles.product}>{strings.product}</span>
          <span className={styles.subtitle}>{strings.productSubtitle}</span>
        </span>
      </div>
      <ul className={styles.list}>
        {entries.map((entry) =>
          isGroup(entry) ? (
            <Group key={entry.basePath} group={entry} onNavigate={onNavigate} />
          ) : (
            <li key={entry.path}>
              <ItemLink item={entry} onNavigate={onNavigate} />
            </li>
          ),
        )}
      </ul>
    </nav>
  );
}
```

`apps/web-console/src/shell/Sidebar.module.css`:

```css
.sidebar {
  height: 100%;
  overflow-y: auto;
  padding: var(--space-6) var(--space-3);
  background: linear-gradient(180deg, var(--color-sidebar-top), var(--color-sidebar-bottom));
  color: #ffffff;
}
.brand {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: 0 var(--space-3) var(--space-6);
}
.logo {
  display: grid;
  place-items: center;
  width: 36px;
  height: 36px;
  border-radius: var(--radius-control);
  background: var(--color-primary);
  font-weight: 700;
}
.product {
  display: block;
  font-weight: 600;
  font-size: 17px;
}
.subtitle {
  display: block;
  font-size: 12px;
  color: var(--color-sidebar-muted);
}
.list,
.children {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 2px;
}
.children {
  margin: 2px 0 var(--space-2) var(--space-6);
}
.children[hidden] {
  display: none;
}
.link {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  width: 100%;
  min-height: 40px;
  padding: var(--space-2) var(--space-3);
  border: 0;
  border-radius: var(--radius-pill);
  background: transparent;
  color: var(--color-sidebar-muted);
  font-weight: 500;
  font-size: 14px;
  text-align: left;
  text-decoration: none;
  cursor: pointer;
  transition: background-color var(--transition-fast);
}
.link:hover {
  background: rgb(255 255 255 / 8%);
  color: #ffffff;
}
.link:focus-visible {
  outline: 3px solid #ffffff;
  outline-offset: 1px;
}
.active,
.groupActive {
  color: #ffffff;
}
.active {
  background: var(--color-sidebar-selection);
  font-weight: 600;
  box-shadow: inset 3px 0 0 #ffffff;
}
.icon {
  flex: none;
  width: 18px;
  height: 18px;
}
.label {
  flex: 1;
  line-height: 1.3;
}
.chevron {
  flex: none;
  width: 16px;
  height: 16px;
}
.planned {
  flex: none;
  font-size: 11px;
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-sidebar-muted);
  color: var(--color-sidebar-muted);
}
```

`apps/web-console/src/shell/exportDraft.ts`:

```ts
import type { GatewayConfig } from '../contract/native-config';

/** Serialises the draft exactly as `gatewayd check --config FILE` expects it. */
export function draftToJson(config: GatewayConfig): string {
  return `${JSON.stringify(config, null, 2)}\n`;
}

export function downloadDraft(config: GatewayConfig, filename = 'gateway-draft.json'): void {
  const url = URL.createObjectURL(new Blob([draftToJson(config)], { type: 'application/json' }));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}
```

`apps/web-console/src/shell/Header.tsx`:

```tsx
import { CircleCheck, Download, Menu, RotateCcw, TriangleAlert, Unplug } from 'lucide-react';
import { useState } from 'react';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { downloadDraft } from './exportDraft';
import styles from './Header.module.css';

const disabledActions = [
  { id: 'validate', label: strings.actions.validate, reason: strings.actions.requiresLocalConsole },
  { id: 'explain', label: strings.actions.explain, reason: strings.actions.requiresLocalConsole },
  { id: 'apply', label: strings.actions.apply, reason: strings.actions.requiresRuntimeApply },
] as const;

export function Header({ onOpenMenu }: { onOpenMenu: () => void }) {
  const { draft, dirty, issues, dispatch } = useDraft();
  const [confirmReset, setConfirmReset] = useState(false);

  return (
    <header className={styles.header}>
      <div className={styles.context}>
        <button type="button" className={styles.menuButton} onClick={onOpenMenu}>
          <Menu aria-hidden="true" />
          <span className="visually-hidden">{strings.nav.openMenu}</span>
        </button>
        <p className={styles.workspace}>{strings.workspaceContext}</p>
        <div className={styles.badges}>
          <Badge tone="primary">{strings.status.example}</Badge>
          <Badge tone="warning" icon={<Unplug aria-hidden="true" />}>
            {strings.status.notConnected}
          </Badge>
          <Badge tone={dirty ? 'primary' : 'neutral'}>
            {dirty ? strings.status.draftModified : strings.status.draftUnchanged}
          </Badge>
        </div>
      </div>

      <div className={styles.toolbar}>
        <div className={styles.schemaStatus} role="status" aria-live="polite" aria-atomic="true">
          <span className={styles.schemaLabel}>{strings.schemaCheck.label}:</span>{' '}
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

        <div className={styles.actions}>
          {disabledActions.map((action) => (
            <div key={action.id} className={styles.disabledAction}>
              <Button variant="secondary" isDisabled aria-describedby={`reason-${action.id}`}>
                {action.label}
              </Button>
              <span id={`reason-${action.id}`} className={styles.reason}>
                {action.reason}
              </span>
            </div>
          ))}
          <Button variant="quiet" onPress={() => downloadDraft(draft)}>
            <Download aria-hidden="true" />
            {strings.actions.exportJson}
          </Button>
          <Button variant="quiet" isDisabled={!dirty} onPress={() => setConfirmReset(true)}>
            <RotateCcw aria-hidden="true" />
            {strings.actions.resetToExample}
          </Button>
        </div>
      </div>

      <ConfirmDialog
        isOpen={confirmReset}
        title={strings.actions.resetConfirmTitle}
        body={strings.actions.resetConfirmBody}
        confirmLabel={strings.actions.resetConfirm}
        cancelLabel={strings.actions.cancel}
        tone="danger"
        onCancel={() => setConfirmReset(false)}
        onConfirm={() => {
          dispatch({ type: 'reset' });
          setConfirmReset(false);
        }}
      />
    </header>
  );
}
```

`apps/web-console/src/shell/Header.module.css`:

```css
.header {
  display: grid;
  gap: var(--space-4);
  padding: var(--space-6) var(--space-8) var(--space-4);
  border-bottom: 1px solid var(--color-border);
  background: var(--color-canvas);
}
.context {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.menuButton {
  display: none;
  place-items: center;
  width: 44px;
  height: 44px;
  border: 1px solid var(--color-control-border);
  border-radius: var(--radius-control);
  background: var(--color-surface);
  cursor: pointer;
}
.workspace {
  margin: 0;
  font-weight: 500;
}
.badges {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}
.toolbar {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-4);
  flex-wrap: wrap;
}
.schemaStatus {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  font-size: 14px;
}
.schemaLabel {
  color: var(--color-muted);
}
.actions {
  display: flex;
  align-items: flex-start;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.disabledAction {
  display: grid;
  gap: 2px;
  justify-items: start;
}
.reason {
  font-size: 12px;
  color: var(--color-muted);
  max-width: 160px;
}
@media (max-width: 1199px) {
  .menuButton {
    display: grid;
  }
}
@media (max-width: 767px) {
  .header {
    padding: var(--space-4);
  }
}
```

`apps/web-console/src/shell/AppShell.tsx`:

```tsx
import { X } from 'lucide-react';
import { useState } from 'react';
import { Dialog, Modal, ModalOverlay } from 'react-aria-components';
import { Outlet } from 'react-router';
import { strings } from '../i18n/strings';
import { Header } from './Header';
import { Sidebar } from './Sidebar';
import styles from './AppShell.module.css';

export function AppShell() {
  const [drawerOpen, setDrawerOpen] = useState(false);
  return (
    <div className={styles.shell}>
      <a href="#main" className={styles.skipLink}>
        {strings.skipToContent}
      </a>
      <aside className={styles.sidebar}>
        <Sidebar />
      </aside>

      <ModalOverlay isOpen={drawerOpen} onOpenChange={setDrawerOpen} isDismissable className={styles.drawerOverlay}>
        <Modal className={styles.drawer}>
          <Dialog aria-label={strings.nav.main} className={styles.drawerDialog}>
            <button type="button" className={styles.closeButton} onClick={() => setDrawerOpen(false)}>
              <X aria-hidden="true" />
              <span className="visually-hidden">{strings.nav.closeMenu}</span>
            </button>
            <Sidebar onNavigate={() => setDrawerOpen(false)} />
          </Dialog>
        </Modal>
      </ModalOverlay>

      <div className={styles.main}>
        <Header onOpenMenu={() => setDrawerOpen(true)} />
        <main id="main" tabIndex={-1} className={styles.content}>
          <Outlet />
        </main>
      </div>
    </div>
  );
}
```

`apps/web-console/src/shell/AppShell.module.css`:

```css
.shell {
  display: grid;
  grid-template-columns: var(--sidebar-width) minmax(0, 1fr);
  min-height: 100%;
}
.sidebar {
  position: sticky;
  top: 0;
  height: 100vh;
}
.main {
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.content {
  flex: 1;
  padding: var(--space-6) var(--space-8) var(--space-8);
  outline: none;
}
.skipLink {
  position: absolute;
  left: var(--space-4);
  top: -100px;
  z-index: 60;
  padding: var(--space-2) var(--space-4);
  background: var(--color-surface);
  border-radius: var(--radius-control);
}
.skipLink:focus {
  top: var(--space-4);
}
.drawerOverlay {
  position: fixed;
  inset: 0;
  z-index: 40;
  background: rgb(32 26 50 / 45%);
}
.drawer {
  position: fixed;
  inset: 0 auto 0 0;
  width: min(300px, 86vw);
}
.drawerDialog {
  position: relative;
  height: 100%;
  outline: none;
}
.closeButton {
  position: absolute;
  top: var(--space-4);
  right: var(--space-3);
  z-index: 1;
  display: grid;
  place-items: center;
  width: 44px;
  height: 44px;
  border: 0;
  border-radius: var(--radius-control);
  background: rgb(255 255 255 / 12%);
  color: #ffffff;
  cursor: pointer;
}
@media (max-width: 1199px) {
  .shell {
    grid-template-columns: minmax(0, 1fr);
  }
  .sidebar {
    display: none;
  }
}
@media (max-width: 767px) {
  .content {
    padding: var(--space-4);
  }
}
```


- [ ] **Step 6: Write the Overview, Planned and Not-found pages**

`apps/web-console/src/pages/PlannedPage.tsx`:

```tsx
import { Clock } from 'lucide-react';
import { strings } from '../i18n/strings';
import type { NavItem } from '../shell/nav';
import { Badge } from '../ui/Badge';
import card from '../ui/Card.module.css';
import { PageHeader } from '../ui/PageHeader';

/** Template for navigation areas that have no real flow yet. No actions, by design. */
export function PlannedPage({ item }: { item: NavItem }) {
  if (!item.planned) throw new Error(`${item.path} is not a planned page`);
  return (
    <>
      <PageHeader
        title={item.label}
        badges={
          <Badge tone="neutral" icon={<Clock aria-hidden="true" />}>
            {strings.planned.badge}
          </Badge>
        }
      />
      <section className={card.card}>
        <p>{strings.planned.intro}</p>
        <h2 className={card.cardTitle}>{strings.planned.willDo}</h2>
        <p>{item.planned.description}</p>
        <h2 className={card.cardTitle}>{strings.planned.prerequisites}</h2>
        <p>{item.planned.prerequisites}</p>
      </section>
    </>
  );
}
```

`apps/web-console/src/pages/NotFoundPage.tsx`:

```tsx
import { strings } from '../i18n/strings';
import { PageHeader } from '../ui/PageHeader';

export function NotFoundPage() {
  return <PageHeader title={strings.notFound} />;
}
```

`apps/web-console/src/pages/OverviewPage.tsx`:

```tsx
import { Unplug } from 'lucide-react';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { PageHeader } from '../ui/PageHeader';
import styles from './OverviewPage.module.css';

export function OverviewPage() {
  const { spec } = useDraft().draft;
  const counts = [
    { label: strings.overview.listeners, value: spec.listeners.length },
    { label: strings.overview.routes, value: spec.routes.length },
    { label: strings.overview.upstreams, value: spec.backends.length },
    { label: strings.overview.policies, value: spec.policies.length },
    { label: strings.overview.plugins, value: spec.plugins.length },
  ];
  return (
    <>
      <PageHeader title={strings.overview.title} />
      <div className={styles.banner} role="note">
        <Unplug aria-hidden="true" />
        <p>{strings.disconnectedBanner}</p>
      </div>
      <p className={styles.intro}>{strings.overview.intro}</p>
      <dl className={styles.counts}>
        {counts.map((count) => (
          <div key={count.label} className={styles.count}>
            <dt>{count.label}</dt>
            <dd>{count.value}</dd>
          </div>
        ))}
      </dl>
    </>
  );
}
```

`apps/web-console/src/pages/OverviewPage.module.css`:

```css
.banner {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-4) var(--space-6);
  border-radius: var(--radius-card);
  background: linear-gradient(90deg, var(--color-sidebar-top), var(--color-primary));
  color: #ffffff;
  font-weight: 500;
}
.banner p {
  margin: 0;
}
.banner svg {
  flex: none;
}
.intro {
  color: var(--color-muted);
}
.counts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: var(--space-6);
  margin: 0;
}
.count {
  background: var(--color-surface);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-card);
  padding: var(--space-6);
}
.count dt {
  color: var(--color-muted);
  font-size: 14px;
}
.count dd {
  margin: var(--space-1) 0 0;
  font-size: 32px;
  font-weight: 600;
}
```


- [ ] **Step 7: Write the route table, entry point and test helper**

`src/routes.tsx` (this version is replaced in Tasks 5–8 as pages are added):

```tsx
import type { RouteObject } from 'react-router';
import { DraftProvider } from './draft/DraftProvider';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { AppShell } from './shell/AppShell';
import { plannedItems } from './shell/nav';

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: (
      <DraftProvider>
        <AppShell />
      </DraftProvider>
    ),
    children: [
      { index: true, element: <OverviewPage /> },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
```

`apps/web-console/src/main.tsx`:

```tsx
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router';
import { appRoutes } from './routes';
import './styles/global.css';

const root = document.getElementById('root');
if (!root) throw new Error('#root element missing from index.html');

createRoot(root).render(
  <StrictMode>
    <RouterProvider router={createBrowserRouter(appRoutes)} />
  </StrictMode>,
);
```

`apps/web-console/src/test/renderApp.tsx`:

```tsx
import { render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { appRoutes } from '../routes';

/** Renders the whole app (shell, provider, routes) at `path` with a memory router. */
export function renderApp(path = '/') {
  const router = createMemoryRouter(appRoutes, { initialEntries: [path] });
  const user = userEvent.setup();
  const utils = render(<RouterProvider router={router} />);
  return { ...utils, router, user };
}
```

- [ ] **Step 8: Run the tests to verify they pass**

Run: `pnpm vitest run src/shell src/pages/OverviewPage.test.tsx`
Expected: PASS, `Tests  8 passed (8)`.

- [ ] **Step 9: Run everything and look at it**

Run: `pnpm typecheck && pnpm lint && pnpm test`
Expected: exit 0; `Tests  47 passed (47)`.

Run: `pnpm dev`, open `http://localhost:5173/` and check by eye against `docs/ui/concepts/zaaf-gracia-routes-purple-v2.png`: dark purple gradient sidebar with pill-shaped active item, lavender workspace, white rounded cards, header badges, three disabled actions each with its reason text underneath. Stop the server.

- [ ] **Step 10: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/src
git commit -m "feat(console): add app shell, navigation skeleton and overview" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: API Routes list, filters and request-path inspector

**Files:**
- Create: `apps/web-console/src/pages/routes/{routeView.ts,RoutesPage.tsx,RoutesPage.module.css,RouteInspector.tsx,RouteInspector.module.css}`
- Modify: `apps/web-console/src/routes.tsx` (add `/routes` and `/routes/:routeId`)
- Test: `apps/web-console/src/pages/routes/{routeView.test.ts,RoutesPage.test.tsx}`

**Interfaces:**
- Consumes: `useDraft`, `issuesUnder`, `strings`, `Badge`, `Button`, `ConfirmDialog`, `PageHeader`, `Button.module.css`.
- Produces: `matchSummary(match?): string` (`prefix /api` or `= /healthz`), `routeMethods(route): string[]`, `filterRoutes(routes, query, method): Route[]`, `routeIndex(config, id): number`; `RoutesPage` (selection via URL `/routes/:routeId`); `RouteInspector({route})` — an `<aside>` named by the route ID, with Edit link to `/routes/:id/edit` and a confirmed Delete.

- [ ] **Step 1: Write the failing tests**

`apps/web-console/src/pages/routes/routeView.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import type { Route } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { filterRoutes, matchSummary, routeMethods } from './routeView';

const echo = loadExampleConfig().spec.routes[0]!;
const health: Route = {
  ...echo,
  id: 'health',
  hostnames: ['status.localhost'],
  matches: [{ path: { type: 'Exact', value: '/healthz' }, methods: ['HEAD'] }],
};

describe('routeView', () => {
  it('summarises prefix and exact matches', () => {
    expect(matchSummary(echo.matches[0])).toBe('prefix /api');
    expect(matchSummary(health.matches[0])).toBe('= /healthz');
  });

  it('lists distinct methods', () => {
    expect(routeMethods(echo)).toEqual(['GET', 'POST']);
  });

  it('filters by text across id, hostname and path', () => {
    expect(filterRoutes([echo, health], 'STATUS', '').map((r) => r.id)).toEqual(['health']);
    expect(filterRoutes([echo, health], '/api', '').map((r) => r.id)).toEqual(['echo-route']);
  });

  it('filters by method', () => {
    expect(filterRoutes([echo, health], '', 'HEAD').map((r) => r.id)).toEqual(['health']);
    expect(filterRoutes([echo, health], '', '').length).toBe(2);
  });
});
```

`apps/web-console/src/pages/routes/RoutesPage.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

describe('API Routes', () => {
  it('lists the example route and filters by search and method', async () => {
    const { user } = renderApp('/routes');
    const table = await screen.findByRole('table');
    expect(within(table).getByRole('link', { name: 'echo-route' })).toBeInTheDocument();

    await user.type(screen.getByRole('searchbox', { name: 'Search routes' }), 'nothing-matches');
    expect(screen.getByText('No routes match the current search and filter.')).toBeInTheDocument();
    await user.clear(screen.getByRole('searchbox', { name: 'Search routes' }));

    await user.selectOptions(screen.getByRole('combobox', { name: 'Method' }), 'DELETE');
    expect(screen.getByText('No routes match the current search and filter.')).toBeInTheDocument();
    await user.selectOptions(screen.getByRole('combobox', { name: 'Method' }), 'POST');
    expect(screen.getByRole('table')).toBeInTheDocument();
  });

  it('shows the request path for the selected route in the inspector', async () => {
    renderApp('/routes/echo-route');
    const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
    expect(within(inspector).getByText('Listener')).toBeInTheDocument();
    expect(within(inspector).getByText('GET, POST prefix /api')).toBeInTheDocument();
    expect(within(inspector).getByText('ip-limit')).toBeInTheDocument();
    expect(within(inspector).getByText(/127\.0\.0\.1:9000/)).toBeInTheDocument();
  });

  it('asks before deleting a route and shows the empty state afterwards', async () => {
    const { user } = renderApp('/routes/echo-route');
    await user.click(await screen.findByRole('button', { name: 'Delete route' }));
    const dialog = screen.getByRole('alertdialog', { name: 'Delete route echo-route?' });
    await user.click(within(dialog).getByRole('button', { name: 'Delete route' }));
    expect(await screen.findByText('Create your first route to connect requests to an upstream.')).toBeInTheDocument();
    expect(screen.getByText('Draft modified')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('1 structural issue');
  });
});
```

- [ ] **Step 2: Run them to verify they fail**

Run: `pnpm vitest run src/pages/routes`
Expected: FAIL, `Failed to resolve import "./routeView"`; the page test fails because `/routes` renders "Page not found.".

- [ ] **Step 3: Implement the view helpers, page and inspector**

The table renders at ≥768 px and a card list renders below 768 px (CSS `display` switch, so only one is exposed to assistive technology at a time). The request path is an ordered list of four steps; the connectors between steps are CSS pseudo-elements, not markup.

`apps/web-console/src/pages/routes/routeView.ts`:

```ts
import type { GatewayConfig, Route, RouteMatch } from '../../contract/native-config';

export function matchSummary(match: RouteMatch | undefined): string {
  if (!match) return '—';
  return `${match.path.type === 'Exact' ? '=' : 'prefix'} ${match.path.value}`;
}

export function routeMethods(route: Route): string[] {
  return [...new Set(route.matches.flatMap((m) => m.methods))];
}

/** Case-insensitive search over ID, hostnames and paths, plus an optional method filter. */
export function filterRoutes(routes: Route[], query: string, method: string): Route[] {
  const needle = query.trim().toLowerCase();
  return routes.filter((route) => {
    const haystack = [route.id, ...route.hostnames, ...route.matches.map((m) => m.path.value)]
      .join(' ')
      .toLowerCase();
    const methodOk = method === '' || routeMethods(route).includes(method);
    return methodOk && (needle === '' || haystack.includes(needle));
  });
}

export function routeIndex(config: GatewayConfig, id: string): number {
  return config.spec.routes.findIndex((route) => route.id === id);
}
```

`apps/web-console/src/pages/routes/RoutesPage.tsx`:

```tsx
import { Plus, Search } from 'lucide-react';
import { useState } from 'react';
import { Link, useParams } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { PageHeader } from '../../ui/PageHeader';
import buttonStyles from '../../ui/Button.module.css';
import { RouteInspector } from './RouteInspector';
import { filterRoutes, matchSummary, routeMethods } from './routeView';
import styles from './RoutesPage.module.css';

const METHODS = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'CONNECT', 'TRACE'];

export function RoutesPage() {
  const { draft } = useDraft();
  const { routeId } = useParams();
  const [query, setQuery] = useState('');
  const [method, setMethod] = useState('');
  const routes = filterRoutes(draft.spec.routes, query, method);
  const selected = draft.spec.routes.find((route) => route.id === routeId);

  return (
    <>
      <PageHeader
        title={strings.routes.title}
        actions={
          <Link to="/routes/new" className={`${buttonStyles.button} ${buttonStyles.primary}`}>
            <Plus aria-hidden="true" />
            {strings.routes.newRoute}
          </Link>
        }
      />
      <div className={styles.layout}>
        <section className={styles.listCard} aria-labelledby="routes-list-heading">
          <h2 id="routes-list-heading" className="visually-hidden">
            {strings.routes.title}
          </h2>
          <div className={styles.filters}>
            <label className={styles.search}>
              <Search aria-hidden="true" />
              <span className="visually-hidden">{strings.routes.search}</span>
              <input
                type="search"
                value={query}
                placeholder={strings.routes.search}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
            <label className={styles.methodFilter}>
              <span>{strings.routes.methodFilter}</span>
              <select value={method} onChange={(event) => setMethod(event.target.value)}>
                <option value="">{strings.routes.allMethods}</option>
                {METHODS.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            </label>
          </div>

          {draft.spec.routes.length === 0 ? (
            <p className={styles.empty}>{strings.emptyRoutes}</p>
          ) : routes.length === 0 ? (
            <p className={styles.empty}>{strings.routes.noResults}</p>
          ) : (
            <>
              <div className={styles.tableWrap} role="region" aria-label={strings.routes.title} tabIndex={0}>
                <table className={styles.table}>
                  <thead>
                    <tr>
                      <th scope="col">{strings.routes.columns.route}</th>
                      <th scope="col">{strings.routes.columns.hostnames}</th>
                      <th scope="col">{strings.routes.columns.match}</th>
                      <th scope="col">{strings.routes.columns.methods}</th>
                      <th scope="col">{strings.routes.columns.upstream}</th>
                      <th scope="col">{strings.routes.columns.policies}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {routes.map((route) => (
                      <tr key={route.id} className={route.id === routeId ? styles.selected : undefined}>
                        <th scope="row">
                          <Link
                            to={`/routes/${route.id}`}
                            aria-current={route.id === routeId ? 'true' : undefined}
                            className={styles.routeLink}
                          >
                            {route.id}
                          </Link>
                        </th>
                        <td>{route.hostnames.join(', ')}</td>
                        <td className="mono">{matchSummary(route.matches[0])}</td>
                        <td>{routeMethods(route).join(', ')}</td>
                        <td>{route.action.backend_refs.map((ref) => ref.backend_id).join(', ')}</td>
                        <td>{route.policy_ids.length === 0 ? '—' : route.policy_ids.join(', ')}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <ul className={styles.cards}>
                {routes.map((route) => (
                  <li key={route.id} className={route.id === routeId ? styles.selected : undefined}>
                    <Link
                      to={`/routes/${route.id}`}
                      aria-current={route.id === routeId ? 'true' : undefined}
                      className={styles.routeLink}
                    >
                      {route.id}
                    </Link>
                    <span>{route.hostnames.join(', ')}</span>
                    <span className="mono">
                      {routeMethods(route).join(', ')} {matchSummary(route.matches[0])}
                    </span>
                    <span>→ {route.action.backend_refs.map((ref) => ref.backend_id).join(', ')}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>

        <RouteInspector route={selected} />
      </div>
    </>
  );
}
```

`apps/web-console/src/pages/routes/RoutesPage.module.css`:

```css
.layout {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);
  gap: var(--space-6);
  align-items: start;
}
.listCard {
  background: var(--color-surface);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-card);
  padding: var(--space-6);
  min-width: 0;
}
.filters {
  display: flex;
  gap: var(--space-3);
  flex-wrap: wrap;
  margin-bottom: var(--space-4);
}
.search {
  flex: 1 1 220px;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-height: var(--control-height);
  padding: 0 var(--space-3);
  border: 1px solid var(--color-control-border);
  border-radius: var(--radius-control);
}
.search input {
  flex: 1;
  border: 0;
  outline: none;
  min-width: 0;
  background: transparent;
}
.search:focus-within {
  outline: 3px solid var(--color-primary);
  outline-offset: 2px;
}
.methodFilter {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-weight: 500;
  font-size: 14px;
}
.methodFilter select {
  min-height: var(--control-height);
  padding: 0 var(--space-3);
  border: 1px solid var(--color-control-border);
  border-radius: var(--radius-control);
  background: var(--color-surface);
}
.empty {
  color: var(--color-muted);
  margin: var(--space-6) 0;
}
.tableWrap {
  overflow-x: auto;
}
.table {
  width: 100%;
  border-collapse: collapse;
  font-size: 14px;
}
.table th,
.table td {
  text-align: left;
  padding: var(--space-3);
  min-height: var(--row-min-height);
  height: var(--row-min-height);
  border-bottom: 1px solid var(--color-border);
  vertical-align: middle;
}
.table thead th {
  background: var(--color-surface-subtle);
  color: var(--color-muted);
  font-weight: 500;
}
.table thead th:first-child {
  border-radius: var(--radius-control) 0 0 var(--radius-control);
}
.table thead th:last-child {
  border-radius: 0 var(--radius-control) var(--radius-control) 0;
}
.selected {
  background: var(--color-selection);
}
.routeLink {
  color: var(--color-primary-hover);
  font-weight: 600;
  text-decoration: none;
}
.routeLink:hover {
  text-decoration: underline;
}
.cards {
  display: none;
  list-style: none;
  margin: 0;
  padding: 0;
  gap: var(--space-3);
}
.cards li {
  display: grid;
  gap: var(--space-1);
  padding: var(--space-4);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-control);
  font-size: 14px;
}
@media (max-width: 1199px) {
  .layout {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 767px) {
  .tableWrap {
    display: none;
  }
  .cards {
    display: grid;
  }
}
```

`apps/web-console/src/pages/routes/RouteInspector.tsx`:

```tsx
import { Pencil, Trash2, TriangleAlert } from 'lucide-react';
import { useState, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router';
import type { Route } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { issuesUnder } from '../../schema/schemaCheck';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { ConfirmDialog } from '../../ui/ConfirmDialog';
import { matchSummary, routeIndex, routeMethods } from './routeView';
import styles from './RouteInspector.module.css';

function Step({ label, children }: { label: string; children: ReactNode }) {
  return (
    <li className={styles.step}>
      <span className={styles.stepLabel}>{label}</span>
      <div className={styles.stepBody}>{children}</div>
    </li>
  );
}

export function RouteInspector({ route }: { route: Route | undefined }) {
  const { draft, issues, dispatch } = useDraft();
  const navigate = useNavigate();
  const [confirmDelete, setConfirmDelete] = useState(false);

  if (!route) {
    return (
      <aside className={styles.inspector} aria-label="Route inspector">
        <p className={styles.empty}>{strings.routes.inspectorEmpty}</p>
      </aside>
    );
  }

  const listener = draft.spec.listeners.find((l) => l.id === route.listener_id);
  const routeIssues = issuesUnder(issues, `/spec/routes/${routeIndex(draft, route.id)}`);

  return (
    <aside className={styles.inspector} aria-labelledby="inspector-heading">
      <div className={styles.head}>
        <h2 id="inspector-heading" className={styles.title}>
          {route.id}
        </h2>
        <div className={styles.actions}>
          <Link to={`/routes/${route.id}/edit`} className={`${buttonStyles.button} ${buttonStyles.secondary}`}>
            <Pencil aria-hidden="true" />
            {strings.routes.edit}
          </Link>
          <Button variant="danger" onPress={() => setConfirmDelete(true)}>
            <Trash2 aria-hidden="true" />
            {strings.routes.delete}
          </Button>
        </div>
      </div>

      <h3 className={styles.sectionTitle}>{strings.routes.requestPath}</h3>
      <ol className={styles.flow}>
        <Step label={strings.routes.listener}>
          <span className="mono">{route.listener_id}</span>
          {listener && <span className={styles.meta}> · {listener.protocol} {listener.address}</span>}
        </Step>
        <Step label={strings.routes.match}>
          <span>{route.hostnames.join(', ')}</span>
          <span className="mono">
            {routeMethods(route).join(', ')} {matchSummary(route.matches[0])}
          </span>
        </Step>
        <Step label={strings.routes.policies}>
          {route.policy_ids.length === 0 ? (
            <span className={styles.meta}>{strings.routes.noPolicies}</span>
          ) : (
            route.policy_ids.map((id) => {
              const policy = draft.spec.policies.find((p) => p.id === id);
              return (
                <span key={id}>
                  <span className="mono">{id}</span>
                  {policy && (
                    <span className={styles.meta}>
                      {' '}
                      · {policy.kind === 'jwt' ? strings.policies.kindJwt : strings.policies.kindRateLimit}
                    </span>
                  )}
                </span>
              );
            })
          )}
        </Step>
        <Step label={strings.routes.upstream}>
          {route.action.backend_refs.map((ref) => {
            const backend = draft.spec.backends.find((b) => b.id === ref.backend_id);
            return (
              <span key={ref.backend_id}>
                <span className="mono">{ref.backend_id}</span>
                {backend ? (
                  <span className={styles.meta}> · {backend.endpoints.map((e) => e.address).join(', ')}</span>
                ) : (
                  <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
                    {strings.missingUpstream}
                  </Badge>
                )}
              </span>
            );
          })}
        </Step>
      </ol>

      {routeIssues.length > 0 && (
        <section className={styles.issues}>
          <h3 className={styles.sectionTitle}>{strings.routes.issuesHeading}</h3>
          <ul>
            {routeIssues.map((issue) => (
              <li key={`${issue.pointer}-${issue.code}`}>
                <code>{issue.pointer}</code> {issue.message}
              </li>
            ))}
          </ul>
        </section>
      )}

      <ConfirmDialog
        isOpen={confirmDelete}
        title={strings.routes.deleteConfirmTitle(route.id)}
        body={strings.routes.deleteConfirmBody}
        confirmLabel={strings.routes.delete}
        cancelLabel={strings.actions.cancel}
        tone="danger"
        onCancel={() => setConfirmDelete(false)}
        onConfirm={() => {
          setConfirmDelete(false);
          dispatch({ type: 'deleteRoute', id: route.id });
          navigate('/routes');
        }}
      />
    </aside>
  );
}
```

`apps/web-console/src/pages/routes/RouteInspector.module.css`:

```css
.inspector {
  background: var(--color-surface);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-card);
  padding: var(--space-6);
  min-width: 0;
}
.empty {
  color: var(--color-muted);
  margin: 0;
}
.head {
  display: grid;
  gap: var(--space-3);
  margin-bottom: var(--space-4);
}
.title {
  font-size: 20px;
  overflow-wrap: anywhere;
}
.actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}
.sectionTitle {
  font-size: 15px;
  color: var(--color-muted);
  font-weight: 500;
  margin: var(--space-4) 0 var(--space-3);
}
.flow {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  justify-items: stretch;
}
.step {
  border: 1px solid var(--color-border);
  border-left: 4px solid var(--color-primary);
  border-radius: var(--radius-control);
  padding: var(--space-3) var(--space-4);
  background: var(--color-surface);
}
.stepLabel {
  display: block;
  font-size: 12px;
  font-weight: 600;
  color: var(--color-primary-hover);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.stepBody {
  display: grid;
  gap: 2px;
  font-size: 14px;
  overflow-wrap: anywhere;
}
.meta {
  color: var(--color-muted);
}
.flow {
  gap: var(--space-6);
}
/* Arrow between steps; decorative, so it is drawn with CSS rather than markup. */
.step + .step {
  position: relative;
}
.step + .step::before {
  content: '';
  position: absolute;
  left: 50%;
  top: calc(-1 * var(--space-6) + 4px);
  height: calc(var(--space-6) - 8px);
  border-left: 2px solid var(--color-control-border);
}
.issues ul {
  margin: 0;
  padding-left: var(--space-4);
  color: var(--color-danger);
  font-size: 14px;
}
```


- [ ] **Step 4: Register the routes**

Replace `apps/web-console/src/routes.tsx` with:

```tsx
import type { RouteObject } from 'react-router';
import { DraftProvider } from './draft/DraftProvider';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { RoutesPage } from './pages/routes/RoutesPage';
import { AppShell } from './shell/AppShell';
import { plannedItems } from './shell/nav';

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: (
      <DraftProvider>
        <AppShell />
      </DraftProvider>
    ),
    children: [
      { index: true, element: <OverviewPage /> },
      { path: 'routes', element: <RoutesPage /> },
      { path: 'routes/:routeId', element: <RoutesPage /> },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `pnpm vitest run src/pages/routes`
Expected: PASS, `Tests  7 passed (7)`.

- [ ] **Step 6: Typecheck, lint, all tests**

Run: `pnpm typecheck && pnpm lint && pnpm test`
Expected: exit 0; `Tests  54 passed (54)`.

- [ ] **Step 7: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/src
git commit -m "feat(console): add API routes list and request-path inspector" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Route editor (Identity → Match → Upstream → Policy) with unsaved-changes guard

**Files:**
- Create: `apps/web-console/src/pages/routes/routeForm.ts`, `apps/web-console/src/pages/routes/RouteEditorPage.tsx`, `apps/web-console/src/ui/UnsavedChangesGuard.tsx`
- Modify: `apps/web-console/src/routes.tsx` (add `/routes/new`, `/routes/:routeId/edit`)
- Test: `apps/web-console/src/pages/routes/{routeForm.test.ts,RouteEditorPage.test.tsx}`

**Interfaces:**
- Consumes: `useDraft`, `idInUse`, `checkSchema`, `issuesUnder`, `SchemaIssue`, `FieldIssues`, `forms.module.css`, `PageHeader`, `Button`, `ConfirmDialog`, `strings.routeEditor`.
- Produces:
  - `type Method`, `ALL_METHODS: Method[]`, `interface RouteForm { id; listenerId; hostnames (newline-separated); pathType; pathValue; methods: Method[]; backendId; weight (string); policyIds: string[] }`.
  - `newRoute(config): Route`, `toForm(route): RouteForm`, `fromForm(form, original): Route` (edits the first match and first backend ref; everything else preserved), `draftWithRoute(config, previousId, route): GatewayConfig`, `fieldForPointer(routePointer, pointer): keyof RouteForm | 'form'`.
  - `UnsavedChangesGuard({when})` — blocks in-app navigation with a confirm dialog (`Discard unsaved changes?` / `Keep editing` / `Discard changes`) and warns on tab close. Requires a data router.
  - Saving rule used by all editors: block only on empty or duplicate ID; dispatch, then navigate in an effect after `savedTo` is set so the guard is already released.

- [ ] **Step 1: Write the failing tests**

`apps/web-console/src/pages/routes/routeForm.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import type { Route } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { checkSchema } from '../../schema/schemaCheck';
import { draftWithRoute, fieldForPointer, fromForm, newRoute, toForm, type RouteForm } from './routeForm';

const config = loadExampleConfig();
const echo = config.spec.routes[0]!;

describe('routeForm', () => {
  it('round-trips a route through the form unchanged', () => {
    expect(fromForm(toForm(echo), echo)).toEqual(echo);
  });

  it('keeps extra matches, extra backend refs and optional fields', () => {
    const rich: Route = {
      ...echo,
      total_timeout_ms: 2000,
      matches: [...echo.matches, { path: { type: 'Exact', value: '/v2' }, methods: ['PUT'] }],
      action: { type: 'forward', backend_refs: [...echo.action.backend_refs, { backend_id: 'other', weight: 3 }] },
    };
    const form = { ...toForm(rich), pathValue: '/v1' };
    const result = fromForm(form, rich);
    expect(result.matches[0]!.path.value).toBe('/v1');
    expect(result.matches[1]).toEqual(rich.matches[1]);
    expect(result.action.backend_refs[1]).toEqual({ backend_id: 'other', weight: 3 });
    expect(result.total_timeout_ms).toBe(2000);
  });

  it('splits hostnames by line and orders methods canonically', () => {
    const form: RouteForm = { ...toForm(echo), hostnames: ' a.localhost \n\n b.localhost ', methods: ['POST', 'GET'] };
    const result = fromForm(form, echo);
    expect(result.hostnames).toEqual(['a.localhost', 'b.localhost']);
    expect(result.matches[0]!.methods).toEqual(['GET', 'POST']);
  });

  it('a new route is schema-invalid only because of its empty ID and hostnames', () => {
    const route = newRoute(config);
    const pointers = checkSchema(draftWithRoute(config, null, route)).map((i) => i.pointer);
    expect(pointers).toEqual(['/spec/routes/1/id', '/spec/routes/1/hostnames']);
  });

  it('maps schema pointers to form fields', () => {
    const base = '/spec/routes/1';
    expect(fieldForPointer(base, '/spec/routes/1/id')).toBe('id');
    expect(fieldForPointer(base, '/spec/routes/1/hostnames/0')).toBe('hostnames');
    expect(fieldForPointer(base, '/spec/routes/1/matches/0/path/value')).toBe('pathValue');
    expect(fieldForPointer(base, '/spec/routes/1/matches/0/methods')).toBe('methods');
    expect(fieldForPointer(base, '/spec/routes/1/action/backend_refs/0/weight')).toBe('weight');
    expect(fieldForPointer(base, '/spec/routes/1/policy_ids/0')).toBe('policyIds');
    expect(fieldForPointer(base, '/spec/routes/1/plugin_ids')).toBe('form');
  });
});
```

`apps/web-console/src/pages/routes/RouteEditorPage.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

describe('route editor', () => {
  it('creates a route through the four steps and shows it in the inspector', async () => {
    const { user, router } = renderApp('/routes/new');
    await screen.findByRole('heading', { level: 1, name: 'New route' });
    const steps = Array.from(document.querySelectorAll('form > fieldset > legend')).map((l) => l.textContent);
    expect(steps).toEqual(['1Identity', '2Match', '3Upstream', '4Policy']);

    await user.type(screen.getByLabelText('Route ID'), 'orders');
    await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
    await user.clear(screen.getByLabelText('Path'));
    await user.type(screen.getByLabelText('Path'), '/orders');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));

    expect(await screen.findByRole('complementary', { name: 'orders' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/routes/orders');
  });

  it('shows schema issues next to the fields after a save attempt and blocks an empty ID', async () => {
    const { user, router } = renderApp('/routes/new');
    await user.click(await screen.findByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/routes/new');
    const id = screen.getByLabelText('Route ID');
    expect(id).toHaveAttribute('aria-invalid', 'true');
    expect(id).toHaveAccessibleDescription(/Use lowercase letters/);
    expect(screen.getByLabelText('Hostnames')).toHaveAccessibleDescription(/Add at least 1 item/);
  });

  it('rejects a duplicate route ID', async () => {
    const { user, router } = renderApp('/routes/new');
    await user.type(await screen.findByLabelText('Route ID'), 'echo-route');
    expect(screen.getByLabelText('Route ID')).toHaveAccessibleDescription(/Another route already uses this ID/);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/routes/new');
  });

  it('allows saving a schema-invalid route because drafts may be invalid', async () => {
    const { user } = renderApp('/routes/echo-route/edit');
    const path = await screen.findByLabelText('Path');
    await user.clear(path);
    await user.type(path, 'no-slash');
    expect(path).toHaveAccessibleDescription(/Must start with "\/"/);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
    expect(within(inspector).getByText('Schema issues for this route')).toBeInTheDocument();
  });

  it('asks before discarding unsaved changes', async () => {
    const { user, router } = renderApp('/routes/echo-route/edit');
    await user.type(await screen.findByLabelText('Hostnames'), '{enter}b.localhost');
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' });
    await user.click(within(dialog).getByRole('button', { name: 'Keep editing' }));
    expect(router.state.location.pathname).toBe('/routes/echo-route/edit');

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(router.state.location.pathname).toBe('/routes/echo-route');
  });
});
```

- [ ] **Step 2: Run them to verify they fail**

Run: `pnpm vitest run src/pages/routes/routeForm.test.ts src/pages/routes/RouteEditorPage.test.tsx`
Expected: FAIL, `Failed to resolve import "./routeForm"`.

- [ ] **Step 3: Implement the form mapping, guard and editor**

Schema issues are shown immediately when editing an existing route, and for a new route only on fields the user has touched or after the first save attempt. The editor runs `checkSchema` on the candidate draft (draft with this route saved), so field errors use the same pointers as the header status.

`apps/web-console/src/pages/routes/routeForm.ts`:

```ts
import type { GatewayConfig, Route, RouteMatch } from '../../contract/native-config';

export type Method = RouteMatch['methods'][number];
export const ALL_METHODS: Method[] = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'CONNECT', 'TRACE'];

/** Flat form state for the first match and first backend reference of a route. */
export interface RouteForm {
  id: string;
  listenerId: string;
  hostnames: string;
  pathType: 'Exact' | 'PathPrefix';
  pathValue: string;
  methods: Method[];
  backendId: string;
  weight: string;
  policyIds: string[];
}

export function newRoute(config: GatewayConfig): Route {
  return {
    id: '',
    listener_id: config.spec.listeners[0]?.id ?? '',
    hostnames: [],
    matches: [{ path: { type: 'PathPrefix', value: '/' }, methods: ['GET'] }],
    action: { type: 'forward', backend_refs: [{ backend_id: config.spec.backends[0]?.id ?? '', weight: 1 }] },
    policy_ids: [],
    plugin_ids: [],
  };
}

export function toForm(route: Route): RouteForm {
  const match = route.matches[0];
  const ref = route.action.backend_refs[0];
  return {
    id: route.id,
    listenerId: route.listener_id,
    hostnames: route.hostnames.join('\n'),
    pathType: match?.path.type ?? 'PathPrefix',
    pathValue: match?.path.value ?? '/',
    methods: match ? [...match.methods] : ['GET'],
    backendId: ref?.backend_id ?? '',
    weight: String(ref?.weight ?? 1),
    policyIds: [...route.policy_ids],
  };
}

/**
 * Applies the form to the original route. Matches and backend refs beyond the first,
 * plugin_ids and optional fields are preserved unchanged. Numbers that do not parse are
 * kept as NaN-free integers where possible; invalid values surface through the schema check.
 */
export function fromForm(form: RouteForm, original: Route): Route {
  const [firstMatch, ...otherMatches] = original.matches;
  const [, ...otherRefs] = original.action.backend_refs;
  const weight = Number.parseInt(form.weight, 10);
  const match: RouteMatch = {
    ...firstMatch,
    path: { type: form.pathType, value: form.pathValue },
    methods: ALL_METHODS.filter((m) => form.methods.includes(m)),
  };
  return {
    ...original,
    id: form.id.trim(),
    listener_id: form.listenerId,
    hostnames: form.hostnames
      .split('\n')
      .map((h) => h.trim())
      .filter((h) => h !== ''),
    matches: [match, ...otherMatches],
    action: {
      ...original.action,
      backend_refs: [{ backend_id: form.backendId, weight: Number.isNaN(weight) ? 0 : weight }, ...otherRefs],
    },
    policy_ids: form.policyIds,
  };
}

/** The draft as it would look with `route` saved; used to run the schema check before saving. */
export function draftWithRoute(config: GatewayConfig, previousId: string | null, route: Route): GatewayConfig {
  const routes =
    previousId === null
      ? [...config.spec.routes, route]
      : config.spec.routes.map((r) => (r.id === previousId ? route : r));
  return { ...config, spec: { ...config.spec, routes } };
}

/** Maps a schema pointer under one route to the form field that edits it. */
export function fieldForPointer(routePointer: string, pointer: string): keyof RouteForm | 'form' {
  const rest = pointer.slice(routePointer.length);
  if (rest === '/id') return 'id';
  if (rest === '/listener_id') return 'listenerId';
  if (rest.startsWith('/hostnames')) return 'hostnames';
  if (rest.startsWith('/matches/0/path')) return 'pathValue';
  if (rest.startsWith('/matches/0/methods')) return 'methods';
  if (rest.startsWith('/action/backend_refs/0/weight')) return 'weight';
  if (rest.startsWith('/action/backend_refs/0')) return 'backendId';
  if (rest.startsWith('/policy_ids')) return 'policyIds';
  return 'form';
}
```

`apps/web-console/src/ui/UnsavedChangesGuard.tsx`:

```tsx
import { useEffect } from 'react';
import { useBlocker } from 'react-router';
import { strings } from '../i18n/strings';
import { ConfirmDialog } from './ConfirmDialog';

/**
 * Blocks in-app navigation (and warns on tab close) while a form has unsaved edits.
 * Requires a data router (createBrowserRouter / createMemoryRouter).
 */
export function UnsavedChangesGuard({ when }: { when: boolean }) {
  const blocker = useBlocker(
    ({ currentLocation, nextLocation }) => when && currentLocation.pathname !== nextLocation.pathname,
  );

  useEffect(() => {
    if (!when) return;
    const onBeforeUnload = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, [when]);

  return (
    <ConfirmDialog
      isOpen={blocker.state === 'blocked'}
      title={strings.routeEditor.unsavedTitle}
      body={strings.routeEditor.unsavedBody}
      confirmLabel={strings.routeEditor.discard}
      cancelLabel={strings.routeEditor.keepEditing}
      tone="danger"
      onConfirm={() => blocker.proceed?.()}
      onCancel={() => blocker.reset?.()}
    />
  );
}
```

`apps/web-console/src/pages/routes/RouteEditorPage.tsx`:

```tsx
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { idInUse } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { checkSchema, issuesUnder, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import {
  ALL_METHODS,
  draftWithRoute,
  fieldForPointer,
  fromForm,
  newRoute,
  toForm,
  type Method,
  type RouteForm,
} from './routeForm';

const t = strings.routeEditor;

export function RouteEditorPage() {
  const { routeId } = useParams();
  const { draft, dispatch } = useDraft();
  const navigate = useNavigate();
  const isNew = routeId === undefined;
  const original = useMemo(
    () => (isNew ? newRoute(draft) : draft.spec.routes.find((r) => r.id === routeId)),
    // The original is captured once per route; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [routeId],
  );
  const [form, setForm] = useState<RouteForm | null>(() => (original ? toForm(original) : null));
  const [touched, setTouched] = useState<Set<keyof RouteForm>>(() => new Set());
  const [submitted, setSubmitted] = useState(false);
  // Navigate only after the guard has re-rendered with saving complete, so it does not block.
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to="/routes" replace />;

  const previousId = isNew ? null : original.id;
  const candidate = fromForm(form, original);
  const candidateDraft = draftWithRoute(draft, previousId, candidate);
  const index = candidateDraft.spec.routes.findIndex((r) => r === candidate);
  const routePointer = `/spec/routes/${index}`;
  const issues = issuesUnder(checkSchema(candidateDraft), routePointer);
  const duplicate = candidate.id !== '' && idInUse(draft, 'route', candidate.id, previousId);
  const dirty = JSON.stringify(candidate) !== JSON.stringify(original);

  const visible = (field: keyof RouteForm) => submitted || !isNew || touched.has(field);
  const fieldIssues = (field: keyof RouteForm): SchemaIssue[] =>
    visible(field) ? issues.filter((issue) => fieldForPointer(routePointer, issue.pointer) === field) : [];
  const describedBy = (field: keyof RouteForm, help?: string) =>
    [help, fieldIssues(field).length > 0 ? `${field}-issues` : undefined].filter(Boolean).join(' ') || undefined;

  const update = <K extends keyof RouteForm>(field: K, value: RouteForm[K]) => {
    setForm({ ...form, [field]: value });
    setTouched(new Set(touched).add(field));
  };

  const toggle = (list: string[], value: string) =>
    list.includes(value) ? list.filter((v) => v !== value) : [...list, value];

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    // Only referential integrity blocks saving. Schema issues are allowed in a draft.
    if (candidate.id === '' || duplicate) return;
    dispatch({ type: 'upsertRoute', previousId, route: candidate });
    setSavedTo(`/routes/${candidate.id}`);
  };

  const idIssues: SchemaIssue[] = duplicate
    ? [{ code: 'console.duplicate_id', pointer: `${routePointer}/id`, message: t.duplicateId }, ...fieldIssues('id')]
    : fieldIssues('id');

  return (
    <>
      <PageHeader title={isNew ? t.createTitle : t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>1</span>
            {t.identity}
          </legend>
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-id">
                {t.id}
              </label>
              <input
                id="route-id"
                className={f.input}
                value={form.id}
                aria-invalid={idIssues.length > 0}
                aria-describedby={idIssues.length > 0 ? 'route-id-help id-issues' : 'route-id-help'}
                onChange={(e) => update('id', e.target.value)}
              />
              <span id="route-id-help" className={f.help}>
                {t.idHelp}
              </span>
              <FieldIssues id="id-issues" issues={idIssues} />
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-listener">
                {t.listener}
              </label>
              <select
                id="route-listener"
                className={f.select}
                value={form.listenerId}
                aria-invalid={fieldIssues('listenerId').length > 0}
                aria-describedby={describedBy('listenerId')}
                onChange={(e) => update('listenerId', e.target.value)}
              >
                {draft.spec.listeners.map((l) => (
                  <option key={l.id} value={l.id}>
                    {l.id} ({l.protocol} {l.address})
                  </option>
                ))}
              </select>
              <FieldIssues id="listenerId-issues" issues={fieldIssues('listenerId')} />
            </div>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>2</span>
            {t.match}
          </legend>
          {original.matches.length > 1 && <p className={f.note}>{t.extraMatches(original.matches.length)}</p>}
          <div className={f.field}>
            <label className={f.label} htmlFor="route-hostnames">
              {t.hostnames}
            </label>
            <textarea
              id="route-hostnames"
              className={f.textarea}
              value={form.hostnames}
              aria-invalid={fieldIssues('hostnames').length > 0}
              aria-describedby={describedBy('hostnames', 'route-hostnames-help')}
              onChange={(e) => update('hostnames', e.target.value)}
            />
            <span id="route-hostnames-help" className={f.help}>
              {t.hostnamesHelp}
            </span>
            <FieldIssues id="hostnames-issues" issues={fieldIssues('hostnames')} />
          </div>
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-path-type">
                {t.pathType}
              </label>
              <select
                id="route-path-type"
                className={f.select}
                value={form.pathType}
                onChange={(e) => update('pathType', e.target.value as RouteForm['pathType'])}
              >
                <option value="PathPrefix">PathPrefix</option>
                <option value="Exact">Exact</option>
              </select>
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-path-value">
                {t.pathValue}
              </label>
              <input
                id="route-path-value"
                className={`${f.input} mono`}
                value={form.pathValue}
                aria-invalid={fieldIssues('pathValue').length > 0}
                aria-describedby={describedBy('pathValue')}
                onChange={(e) => update('pathValue', e.target.value)}
              />
              <FieldIssues id="pathValue-issues" issues={fieldIssues('pathValue')} />
            </div>
          </div>
          <fieldset className={f.checkboxes} aria-describedby={describedBy('methods')}>
            <legend className={f.label}>{t.methods}</legend>
            {ALL_METHODS.map((method) => (
              <label key={method} className={f.checkbox}>
                <input
                  type="checkbox"
                  checked={form.methods.includes(method)}
                  onChange={() => update('methods', toggle(form.methods, method) as Method[])}
                />
                {method}
              </label>
            ))}
          </fieldset>
          <FieldIssues id="methods-issues" issues={fieldIssues('methods')} />
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>3</span>
            {t.upstream}
          </legend>
          {original.action.backend_refs.length > 1 && (
            <p className={f.note}>{t.extraBackends(original.action.backend_refs.length)}</p>
          )}
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-backend">
                {t.backend}
              </label>
              <select
                id="route-backend"
                className={f.select}
                value={form.backendId}
                aria-invalid={fieldIssues('backendId').length > 0}
                aria-describedby={describedBy('backendId')}
                onChange={(e) => update('backendId', e.target.value)}
              >
                {!draft.spec.backends.some((b) => b.id === form.backendId) && (
                  <option value={form.backendId}>{form.backendId || '—'}</option>
                )}
                {draft.spec.backends.map((b) => (
                  <option key={b.id} value={b.id}>
                    {b.id}
                  </option>
                ))}
              </select>
              <FieldIssues id="backendId-issues" issues={fieldIssues('backendId')} />
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-weight">
                {t.weight}
              </label>
              <input
                id="route-weight"
                className={f.input}
                inputMode="numeric"
                value={form.weight}
                aria-invalid={fieldIssues('weight').length > 0}
                aria-describedby={describedBy('weight')}
                onChange={(e) => update('weight', e.target.value)}
              />
              <FieldIssues id="weight-issues" issues={fieldIssues('weight')} />
            </div>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>4</span>
            {t.policy}
          </legend>
          {draft.spec.policies.length === 0 ? (
            <p className={f.help}>{t.noPoliciesDefined}</p>
          ) : (
            <fieldset className={f.checkboxes}>
              <legend className={f.label}>{t.policies}</legend>
              {draft.spec.policies.map((policy) => (
                <label key={policy.id} className={f.checkbox}>
                  <input
                    type="checkbox"
                    checked={form.policyIds.includes(policy.id)}
                    onChange={() => update('policyIds', toggle(form.policyIds, policy.id))}
                  />
                  {policy.id} ({policy.kind === 'jwt' ? strings.policies.kindJwt : strings.policies.kindRateLimit})
                </label>
              ))}
            </fieldset>
          )}
        </fieldset>

        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate(isNew ? '/routes' : `/routes/${original.id}`)}>
            {t.cancel}
          </Button>
          <Button variant="primary" type="submit">
            {t.save}
          </Button>
        </div>
      </form>
      <UnsavedChangesGuard when={dirty && savedTo === null} />
    </>
  );
}
```


- [ ] **Step 4: Register the editor routes**

Replace `apps/web-console/src/routes.tsx` with:

```tsx
import type { RouteObject } from 'react-router';
import { DraftProvider } from './draft/DraftProvider';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { RouteEditorPage } from './pages/routes/RouteEditorPage';
import { RoutesPage } from './pages/routes/RoutesPage';
import { AppShell } from './shell/AppShell';
import { plannedItems } from './shell/nav';

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: (
      <DraftProvider>
        <AppShell />
      </DraftProvider>
    ),
    children: [
      { index: true, element: <OverviewPage /> },
      { path: 'routes', element: <RoutesPage /> },
      { path: 'routes/new', element: <RouteEditorPage /> },
      { path: 'routes/:routeId', element: <RoutesPage /> },
      { path: 'routes/:routeId/edit', element: <RouteEditorPage /> },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `pnpm vitest run src/pages/routes`
Expected: PASS, `Tests  17 passed (17)`.

- [ ] **Step 6: Typecheck, lint, all tests**

Run: `pnpm typecheck && pnpm lint && pnpm test`
Expected: exit 0; `Tests  64 passed (64)`.

- [ ] **Step 7: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/src
git commit -m "feat(console): add route editor with field errors and unsaved-changes guard" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Upstreams list and editor

**Files:**
- Create: `apps/web-console/src/ui/ResourceList.module.css`, `apps/web-console/src/pages/upstreams/{UpstreamsPage.tsx,UpstreamEditorPage.tsx}`
- Modify: `apps/web-console/src/routes.tsx` (add `/upstreams`, `/upstreams/new`, `/upstreams/:upstreamId/edit`)
- Test: `apps/web-console/src/pages/upstreams/UpstreamsPage.test.tsx`

**Interfaces:**
- Consumes: `useDraft`, `referencingRoutes`, `idInUse`, `checkSchema`, `issuesUnder`, `FieldIssues`, `UnsavedChangesGuard`, `forms.module.css`, `strings.upstreams`.
- Produces: `ResourceList.module.css` classes `list, item, itemHeader, itemTitle, facts, actions, blocked, empty` (also used by Task 8); Upstreams page with per-item `Edit <id>` link and `Delete <id>` button; deleting a referenced upstream shows `role="alert"` text `Cannot delete: used by <routes>. Change those routes first.`; editor edits id, protocol, endpoints (add/remove, address + weight), TLS enabled + server name; renaming updates route `backend_refs` through the reducer.

- [ ] **Step 1: Write the failing tests**

`apps/web-console/src/pages/upstreams/UpstreamsPage.test.tsx`:

```tsx
import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

describe('Upstreams', () => {
  it('refuses to delete an upstream that a route uses and says which route', async () => {
    const { user } = renderApp('/upstreams');
    await user.click(await screen.findByRole('button', { name: 'Delete echo' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Cannot delete: used by echo-route. Change those routes first.');
    expect(screen.getByRole('heading', { name: 'echo' })).toBeInTheDocument();
  });

  it('renames an upstream and updates the route that references it', async () => {
    const { user } = renderApp('/upstreams/echo/edit');
    const id = await screen.findByLabelText('Upstream ID');
    await user.clear(id);
    await user.type(id, 'echo-v2');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'echo-v2' })).toBeInTheDocument();
    await user.click(screen.getByRole('link', { name: 'API Routes' }));
    const table = await screen.findByRole('table');
    expect(within(table).getByText('echo-v2')).toBeInTheDocument();
  });

  it('adds an endpoint and reports a missing address after saving is attempted', async () => {
    const { user } = renderApp('/upstreams/new');
    await user.type(await screen.findByLabelText('Upstream ID'), 'orders');
    await user.click(screen.getByRole('button', { name: 'Add endpoint' }));
    expect(screen.getByLabelText('Address 2')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'orders' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('structural issue');
  });
});
```

- [ ] **Step 2: Run them to verify they fail**

Run: `pnpm vitest run src/pages/upstreams`
Expected: FAIL; `/upstreams` renders "Page not found." so `Delete echo` is not found.

- [ ] **Step 3: Implement the list and editor**

`apps/web-console/src/ui/ResourceList.module.css`:

```css
.list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: var(--space-4);
}
.item {
  background: var(--color-surface);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-card);
  padding: var(--space-6);
  display: grid;
  gap: var(--space-3);
}
.itemHeader {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}
.itemTitle {
  font-size: 19px;
  overflow-wrap: anywhere;
}
.facts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: var(--space-3) var(--space-6);
  margin: 0;
}
.facts dt {
  color: var(--color-muted);
  font-size: 13px;
}
.facts dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}
.blocked {
  margin: 0;
  color: var(--color-danger);
  font-size: 14px;
}
.empty {
  color: var(--color-muted);
}
```

`apps/web-console/src/pages/upstreams/UpstreamsPage.tsx`:

```tsx
import { Pencil, Plus, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { referencingRoutes } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';

const t = strings.upstreams;

export function UpstreamsPage() {
  const { draft, dispatch } = useDraft();
  const [blocked, setBlocked] = useState<{ id: string; routes: string[] } | null>(null);

  const onDelete = (id: string) => {
    const routes = referencingRoutes(draft, 'backend', id);
    if (routes.length > 0) {
      setBlocked({ id, routes });
      return;
    }
    setBlocked(null);
    dispatch({ type: 'deleteBackend', id });
  };

  return (
    <>
      <PageHeader
        title={t.title}
        actions={
          <Link to="/upstreams/new" className={`${buttonStyles.button} ${buttonStyles.primary}`}>
            <Plus aria-hidden="true" />
            {t.newUpstream}
          </Link>
        }
      />
      {draft.spec.backends.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <ul className={r.list}>
          {draft.spec.backends.map((backend) => {
            const usedBy = referencingRoutes(draft, 'backend', backend.id);
            return (
              <li key={backend.id} className={r.item}>
                <div className={r.itemHeader}>
                  <h2 className={r.itemTitle}>{backend.id}</h2>
                  <div className={r.actions}>
                    <Link
                      to={`/upstreams/${backend.id}/edit`}
                      className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                      aria-label={`${t.edit} ${backend.id}`}
                    >
                      <Pencil aria-hidden="true" />
                      {t.edit}
                    </Link>
                    <Button variant="danger" aria-label={`${t.delete} ${backend.id}`} onPress={() => onDelete(backend.id)}>
                      <Trash2 aria-hidden="true" />
                      {t.delete}
                    </Button>
                  </div>
                </div>
                <dl className={r.facts}>
                  <div>
                    <dt>{t.protocol}</dt>
                    <dd>{backend.protocol}</dd>
                  </div>
                  <div>
                    <dt>{t.loadBalancing}</dt>
                    <dd>{t.roundRobin}</dd>
                  </div>
                  <div>
                    <dt>{t.endpoints}</dt>
                    <dd className="mono">
                      {backend.endpoints.map((e) => `${e.address} (w${e.weight})`).join(', ')}
                    </dd>
                  </div>
                  <div>
                    <dt>{t.tls}</dt>
                    <dd>{backend.tls.enabled ? t.tlsOn(backend.tls.server_name ?? '') : t.tlsOff}</dd>
                  </div>
                  <div>
                    <dt>{t.usedBy}</dt>
                    <dd>{usedBy.length === 0 ? t.unused : usedBy.join(', ')}</dd>
                  </div>
                </dl>
                {blocked?.id === backend.id && (
                  <p className={r.blocked} role="alert">
                    {t.deleteBlocked(blocked.routes)}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}
```

`apps/web-console/src/pages/upstreams/UpstreamEditorPage.tsx`:

```tsx
import { Plus, Trash2 } from 'lucide-react';
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import type { Backend, GatewayConfig } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { idInUse } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { checkSchema, issuesUnder, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';

const t = strings.upstreams;

interface UpstreamForm {
  id: string;
  protocol: Backend['protocol'];
  endpoints: { address: string; weight: string }[];
  tlsEnabled: boolean;
  serverName: string;
}

const blankBackend: Backend = {
  id: '',
  protocol: 'HTTP1',
  load_balancing: 'round_robin',
  endpoints: [{ address: '', weight: 1 }],
  tls: { enabled: false },
};

function toForm(backend: Backend): UpstreamForm {
  return {
    id: backend.id,
    protocol: backend.protocol,
    endpoints: backend.endpoints.map((e) => ({ address: e.address, weight: String(e.weight) })),
    tlsEnabled: backend.tls.enabled,
    serverName: backend.tls.server_name ?? '',
  };
}

function fromForm(form: UpstreamForm, original: Backend): Backend {
  const caFile = original.tls.ca_file;
  return {
    ...original,
    id: form.id.trim(),
    protocol: form.protocol,
    endpoints: form.endpoints.map((e) => {
      const weight = Number.parseInt(e.weight, 10);
      return { address: e.address.trim(), weight: Number.isNaN(weight) ? 0 : weight };
    }),
    tls: {
      enabled: form.tlsEnabled,
      ...(form.tlsEnabled ? { server_name: form.serverName.trim() } : {}),
      ...(caFile !== undefined ? { ca_file: caFile } : {}),
    },
  };
}

function withBackend(config: GatewayConfig, previousId: string | null, backend: Backend): GatewayConfig {
  const backends =
    previousId === null ? [...config.spec.backends, backend] : config.spec.backends.map((b) => (b.id === previousId ? backend : b));
  return { ...config, spec: { ...config.spec, backends } };
}

export function UpstreamEditorPage() {
  const { upstreamId } = useParams();
  const { draft, dispatch } = useDraft();
  const navigate = useNavigate();
  const isNew = upstreamId === undefined;
  const original = useMemo(
    () => (isNew ? blankBackend : draft.spec.backends.find((b) => b.id === upstreamId)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [upstreamId],
  );
  const [form, setForm] = useState<UpstreamForm | null>(() => (original ? toForm(original) : null));
  const [submitted, setSubmitted] = useState(false);
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to="/upstreams" replace />;

  const previousId = isNew ? null : original.id;
  const candidate = fromForm(form, original);
  const candidateDraft = withBackend(draft, previousId, candidate);
  const pointer = `/spec/backends/${candidateDraft.spec.backends.indexOf(candidate)}`;
  const show = submitted || !isNew;
  const issues = show ? issuesUnder(checkSchema(candidateDraft), pointer) : [];
  const at = (suffix: string): SchemaIssue[] =>
    issues.filter((i) => i.pointer === `${pointer}${suffix}` || i.pointer.startsWith(`${pointer}${suffix}/`));
  const duplicate = candidate.id !== '' && idInUse(draft, 'backend', candidate.id, previousId);
  const idIssues: SchemaIssue[] = duplicate
    ? [{ code: 'console.duplicate_id', pointer: `${pointer}/id`, message: t.duplicateId }, ...at('/id')]
    : at('/id');
  const dirty = JSON.stringify(candidate) !== JSON.stringify(original);

  const setEndpoint = (index: number, patch: Partial<UpstreamForm['endpoints'][number]>) =>
    setForm({ ...form, endpoints: form.endpoints.map((e, i) => (i === index ? { ...e, ...patch } : e)) });

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    if (candidate.id === '' || duplicate) return;
    dispatch({ type: 'upsertBackend', previousId, backend: candidate });
    setSavedTo('/upstreams');
  };

  return (
    <>
      <PageHeader title={isNew ? t.createTitle : t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{strings.routeEditor.identity}</legend>
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="upstream-id">
                {t.id}
              </label>
              <input
                id="upstream-id"
                className={f.input}
                value={form.id}
                aria-invalid={idIssues.length > 0}
                aria-describedby={idIssues.length > 0 ? 'upstream-id-issues' : undefined}
                onChange={(e) => setForm({ ...form, id: e.target.value })}
              />
              <FieldIssues id="upstream-id-issues" issues={idIssues} />
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="upstream-protocol">
                {t.protocol}
              </label>
              <select
                id="upstream-protocol"
                className={f.select}
                value={form.protocol}
                onChange={(e) => setForm({ ...form, protocol: e.target.value as Backend['protocol'] })}
              >
                <option value="HTTP1">HTTP1</option>
                <option value="HTTP2">HTTP2</option>
              </select>
            </div>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.endpoints}</legend>
          <FieldIssues id="endpoints-issues" issues={issues.filter((i) => i.pointer === `${pointer}/endpoints`)} />
          {form.endpoints.map((endpoint, index) => {
            const addressIssues = at(`/endpoints/${index}/address`);
            const weightIssues = at(`/endpoints/${index}/weight`);
            return (
              <div key={index} className={f.row}>
                <div className={f.field}>
                  <label className={f.label} htmlFor={`endpoint-${index}-address`}>
                    {t.address} {index + 1}
                  </label>
                  <input
                    id={`endpoint-${index}-address`}
                    className={`${f.input} mono`}
                    value={endpoint.address}
                    aria-invalid={addressIssues.length > 0}
                    aria-describedby={`endpoint-${index}-help${addressIssues.length > 0 ? ` endpoint-${index}-address-issues` : ''}`}
                    onChange={(e) => setEndpoint(index, { address: e.target.value })}
                  />
                  <span id={`endpoint-${index}-help`} className={f.help}>
                    {t.addressHelp}
                  </span>
                  <FieldIssues id={`endpoint-${index}-address-issues`} issues={addressIssues} />
                </div>
                <div className={f.field}>
                  <label className={f.label} htmlFor={`endpoint-${index}-weight`}>
                    {t.weight} {index + 1}
                  </label>
                  <input
                    id={`endpoint-${index}-weight`}
                    className={f.input}
                    inputMode="numeric"
                    value={endpoint.weight}
                    aria-invalid={weightIssues.length > 0}
                    aria-describedby={weightIssues.length > 0 ? `endpoint-${index}-weight-issues` : undefined}
                    onChange={(e) => setEndpoint(index, { weight: e.target.value })}
                  />
                  <FieldIssues id={`endpoint-${index}-weight-issues`} issues={weightIssues} />
                </div>
                <div className={f.field}>
                  <Button
                    variant="quiet"
                    isDisabled={form.endpoints.length === 1}
                    onPress={() => setForm({ ...form, endpoints: form.endpoints.filter((_, i) => i !== index) })}
                  >
                    <Trash2 aria-hidden="true" />
                    {t.removeEndpoint(index + 1)}
                  </Button>
                </div>
              </div>
            );
          })}
          <div>
            <Button
              variant="secondary"
              onPress={() => setForm({ ...form, endpoints: [...form.endpoints, { address: '', weight: '1' }] })}
            >
              <Plus aria-hidden="true" />
              {t.addEndpoint}
            </Button>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.tls}</legend>
          <label className={f.checkbox}>
            <input
              type="checkbox"
              checked={form.tlsEnabled}
              onChange={(e) => setForm({ ...form, tlsEnabled: e.target.checked })}
            />
            {t.tlsEnabled}
          </label>
          {form.tlsEnabled && (
            <div className={f.field}>
              <label className={f.label} htmlFor="upstream-server-name">
                {t.serverName}
              </label>
              <input
                id="upstream-server-name"
                className={f.input}
                value={form.serverName}
                aria-invalid={at('/tls').length > 0}
                aria-describedby={at('/tls').length > 0 ? 'upstream-tls-issues' : undefined}
                onChange={(e) => setForm({ ...form, serverName: e.target.value })}
              />
              <FieldIssues id="upstream-tls-issues" issues={at('/tls')} />
            </div>
          )}
        </fieldset>

        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate('/upstreams')}>
            {t.cancel}
          </Button>
          <Button variant="primary" type="submit">
            {t.save}
          </Button>
        </div>
      </form>
      <UnsavedChangesGuard when={dirty && savedTo === null} />
    </>
  );
}
```


- [ ] **Step 4: Register the routes**

Replace `apps/web-console/src/routes.tsx` with:

```tsx
import type { RouteObject } from 'react-router';
import { DraftProvider } from './draft/DraftProvider';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { RouteEditorPage } from './pages/routes/RouteEditorPage';
import { RoutesPage } from './pages/routes/RoutesPage';
import { UpstreamEditorPage } from './pages/upstreams/UpstreamEditorPage';
import { UpstreamsPage } from './pages/upstreams/UpstreamsPage';
import { AppShell } from './shell/AppShell';
import { plannedItems } from './shell/nav';

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: (
      <DraftProvider>
        <AppShell />
      </DraftProvider>
    ),
    children: [
      { index: true, element: <OverviewPage /> },
      { path: 'routes', element: <RoutesPage /> },
      { path: 'routes/new', element: <RouteEditorPage /> },
      { path: 'routes/:routeId', element: <RoutesPage /> },
      { path: 'routes/:routeId/edit', element: <RouteEditorPage /> },
      { path: 'upstreams', element: <UpstreamsPage /> },
      { path: 'upstreams/new', element: <UpstreamEditorPage /> },
      { path: 'upstreams/:upstreamId/edit', element: <UpstreamEditorPage /> },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `pnpm vitest run src/pages/upstreams`
Expected: PASS, `Tests  3 passed (3)`.

- [ ] **Step 6: Typecheck, lint, all tests**

Run: `pnpm typecheck && pnpm lint && pnpm test`
Expected: exit 0; `Tests  67 passed (67)`.

- [ ] **Step 7: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/src
git commit -m "feat(console): add upstreams list and editor" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Policies list and editor (local rate limit per node, JWT RS256)

**Files:**
- Create: `apps/web-console/src/pages/policies/{policyForm.ts,PoliciesPage.tsx,PolicyEditorPage.tsx}`
- Modify: `apps/web-console/src/routes.tsx` (final version: adds `/policies`, `/policies/new/:kind`, `/policies/:policyId/edit`)
- Test: `apps/web-console/src/pages/policies/{policyForm.test.ts,PoliciesPage.test.tsx}`

**Interfaces:**
- Consumes: `useDraft`, `referencingRoutes`, `idInUse`, `checkSchema`, `issuesUnder`, `Badge`, `FieldIssues`, `UnsavedChangesGuard`, `ResourceList.module.css`, `forms.module.css`, `strings.policies`, `strings.status.perNode`.
- Produces: `blankPolicy(kind): Policy` (rate limit 100 r/s, burst 200, key `client_ip`; JWT RS256 with refresh 300 s, max stale 900 s, skew 30 s per TECHNICAL_DESIGN §7), `NUMERIC_FIELDS`, `type PolicyForm = Record<string,string>`, `toForm(policy)`, `fromForm(form, original): Policy` (unparsable numbers stay strings so the schema check reports `schema.type`). New-policy URLs: `/policies/new/local_rate_limit`, `/policies/new/jwt`.

- [ ] **Step 1: Write the failing tests**

`apps/web-console/src/pages/policies/policyForm.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { checkSchema } from '../../schema/schemaCheck';
import { blankPolicy, fromForm, toForm } from './policyForm';

describe('policyForm', () => {
  it('round-trips the example rate limit', () => {
    const policy = loadExampleConfig().spec.policies[0]!;
    expect(fromForm(toForm(policy), policy)).toEqual(policy);
  });

  it('keeps unparsable numbers as text so the schema check reports them', () => {
    const config = loadExampleConfig();
    const policy = config.spec.policies[0]!;
    const edited = fromForm({ ...toForm(policy), burst: 'lots' }, policy);
    config.spec.policies[0] = edited;
    expect(checkSchema(config)).toContainEqual({
      code: 'schema.type',
      pointer: '/spec/policies/0/burst',
      message: 'Value must be integer.',
    });
  });

  it('blank JWT policy fails only on the fields the user must fill in', () => {
    const config = loadExampleConfig();
    config.spec.policies = [{ ...blankPolicy('jwt'), id: 'auth' }];
    config.spec.routes[0]!.policy_ids = [];
    const pointers = checkSchema(config).map((i) => i.pointer);
    expect(pointers).toEqual(['/spec/policies/0/issuer', '/spec/policies/0/audience']);
  });
});
```

`apps/web-console/src/pages/policies/PoliciesPage.test.tsx`:

```tsx
import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

describe('Policies', () => {
  it('labels local rate limits as per node and shows rate and burst', async () => {
    renderApp('/policies');
    expect(await screen.findByRole('heading', { name: 'ip-limit' })).toBeInTheDocument();
    expect(screen.getByText('Per node')).toBeInTheDocument();
    expect(screen.getByText('Enforced separately on each gateway node; not a cluster-wide quota.')).toBeInTheDocument();
    expect(screen.getByText('100')).toBeInTheDocument();
    expect(screen.getByText('200')).toBeInTheDocument();
  });

  it('refuses to delete a policy in use', async () => {
    const { user } = renderApp('/policies');
    await user.click(await screen.findByRole('button', { name: 'Delete ip-limit' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Cannot delete: used by echo-route.');
  });

  it('creates a JWT policy', async () => {
    const { user } = renderApp('/policies/new/jwt');
    await user.type(await screen.findByLabelText('Policy ID'), 'orders-jwt');
    await user.type(screen.getByLabelText('Issuer'), 'https://idp.example.org/');
    await user.type(screen.getByLabelText('Audience'), 'orders-api');
    await user.type(screen.getByLabelText('JWKS URL'), 'idp.example.org/jwks.json');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'orders-jwt' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('No structural issues');
  });
});
```

- [ ] **Step 2: Run them to verify they fail**

Run: `pnpm vitest run src/pages/policies`
Expected: FAIL, `Failed to resolve import "./policyForm"`.

- [ ] **Step 3: Implement the form mapping, list and editor**

`apps/web-console/src/pages/policies/policyForm.ts`:

```ts
import type { JwtPolicy, LocalRateLimitPolicy, Policy } from '../../contract/native-config';

export function blankPolicy(kind: Policy['kind']): Policy {
  return kind === 'jwt'
    ? {
        id: '',
        kind: 'jwt',
        algorithm: 'RS256',
        issuer: '',
        audience: '',
        jwks_url: 'https://',
        refresh_seconds: 300,
        max_stale_seconds: 900,
        clock_skew_seconds: 30,
      }
    : { id: '', kind: 'local_rate_limit', rate_per_second: 100, burst: 200, key: 'client_ip' };
}

/** Numeric policy fields, edited as text and parsed on save so invalid input reaches the schema check. */
export const NUMERIC_FIELDS = {
  local_rate_limit: ['rate_per_second', 'burst'] as const satisfies (keyof LocalRateLimitPolicy)[],
  jwt: ['refresh_seconds', 'max_stale_seconds', 'clock_skew_seconds'] as const satisfies (keyof JwtPolicy)[],
};

export type PolicyForm = Record<string, string>;

export function toForm(policy: Policy): PolicyForm {
  return Object.fromEntries(Object.entries(policy).map(([k, v]) => [k, String(v)]));
}

export function fromForm(form: PolicyForm, original: Policy): Policy {
  const numeric = new Set<string>(NUMERIC_FIELDS[original.kind]);
  const parsed = Object.fromEntries(
    Object.entries(form).map(([k, v]) => {
      if (!numeric.has(k)) return [k, k === 'id' ? v.trim() : v];
      const n = Number(v);
      return [k, v.trim() !== '' && Number.isFinite(n) ? n : v];
    }),
  );
  return { ...original, ...parsed } as Policy;
}
```

`apps/web-console/src/pages/policies/PoliciesPage.tsx`:

```tsx
import { Pencil, Plus, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import type { Policy } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { referencingRoutes } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';

const t = strings.policies;

function Facts({ policy }: { policy: Policy }) {
  if (policy.kind === 'local_rate_limit') {
    return (
      <>
        <div>
          <dt>{t.rate}</dt>
          <dd>{policy.rate_per_second}</dd>
        </div>
        <div>
          <dt>{t.burst}</dt>
          <dd>{policy.burst}</dd>
        </div>
        <div>
          <dt>{t.key}</dt>
          <dd>{policy.key === 'client_ip' ? t.keyClientIp : t.keyJwtSubject}</dd>
        </div>
      </>
    );
  }
  return (
    <>
      <div>
        <dt>{t.issuer}</dt>
        <dd>{policy.issuer}</dd>
      </div>
      <div>
        <dt>{t.audience}</dt>
        <dd>{policy.audience}</dd>
      </div>
      <div>
        <dt>{t.jwksUrl}</dt>
        <dd className="mono">{policy.jwks_url}</dd>
      </div>
    </>
  );
}

export function PoliciesPage() {
  const { draft, dispatch } = useDraft();
  const [blocked, setBlocked] = useState<{ id: string; routes: string[] } | null>(null);

  const onDelete = (id: string) => {
    const routes = referencingRoutes(draft, 'policy', id);
    if (routes.length > 0) {
      setBlocked({ id, routes });
      return;
    }
    setBlocked(null);
    dispatch({ type: 'deletePolicy', id });
  };

  return (
    <>
      <PageHeader
        title={t.title}
        actions={
          <>
            <Link to="/policies/new/local_rate_limit" className={`${buttonStyles.button} ${buttonStyles.primary}`}>
              <Plus aria-hidden="true" />
              {t.newRateLimit}
            </Link>
            <Link to="/policies/new/jwt" className={`${buttonStyles.button} ${buttonStyles.secondary}`}>
              <Plus aria-hidden="true" />
              {t.newJwt}
            </Link>
          </>
        }
      />
      {draft.spec.policies.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <ul className={r.list}>
          {draft.spec.policies.map((policy) => {
            const usedBy = referencingRoutes(draft, 'policy', policy.id);
            return (
              <li key={policy.id} className={r.item}>
                <div className={r.itemHeader}>
                  <h2 className={r.itemTitle}>{policy.id}</h2>
                  <Badge tone="primary">{policy.kind === 'jwt' ? t.kindJwt : t.kindRateLimit}</Badge>
                  {policy.kind === 'local_rate_limit' && <Badge tone="neutral">{strings.status.perNode}</Badge>}
                  <div className={r.actions}>
                    <Link
                      to={`/policies/${policy.id}/edit`}
                      className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                      aria-label={`${t.edit} ${policy.id}`}
                    >
                      <Pencil aria-hidden="true" />
                      {t.edit}
                    </Link>
                    <Button variant="danger" aria-label={`${t.delete} ${policy.id}`} onPress={() => onDelete(policy.id)}>
                      <Trash2 aria-hidden="true" />
                      {t.delete}
                    </Button>
                  </div>
                </div>
                <dl className={r.facts}>
                  <Facts policy={policy} />
                  <div>
                    <dt>{t.usedBy}</dt>
                    <dd>{usedBy.length === 0 ? t.unused : usedBy.join(', ')}</dd>
                  </div>
                </dl>
                {policy.kind === 'local_rate_limit' && <p className={r.empty}>{t.perNodeNote}</p>}
                {blocked?.id === policy.id && (
                  <p className={r.blocked} role="alert">
                    {t.deleteBlocked(blocked.routes)}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}
```

`apps/web-console/src/pages/policies/PolicyEditorPage.tsx`:

```tsx
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import type { GatewayConfig, Policy } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { idInUse } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { checkSchema, issuesUnder, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { blankPolicy, fromForm, toForm, type PolicyForm } from './policyForm';

const t = strings.policies;

interface FieldSpec {
  name: string;
  label: string;
  type: 'text' | 'number' | 'select';
  options?: { value: string; label: string }[];
  help?: string;
}

const FIELDS: Record<Policy['kind'], FieldSpec[]> = {
  local_rate_limit: [
    { name: 'rate_per_second', label: t.rate, type: 'number' },
    { name: 'burst', label: t.burst, type: 'number' },
    {
      name: 'key',
      label: t.key,
      type: 'select',
      options: [
        { value: 'client_ip', label: t.keyClientIp },
        { value: 'jwt_subject', label: t.keyJwtSubject },
      ],
    },
  ],
  jwt: [
    { name: 'issuer', label: t.issuer, type: 'text' },
    { name: 'audience', label: t.audience, type: 'text' },
    { name: 'jwks_url', label: t.jwksUrl, type: 'text' },
    { name: 'refresh_seconds', label: t.refresh, type: 'number' },
    { name: 'max_stale_seconds', label: t.maxStale, type: 'number' },
    { name: 'clock_skew_seconds', label: t.skew, type: 'number' },
  ],
};

function withPolicy(config: GatewayConfig, previousId: string | null, policy: Policy): GatewayConfig {
  const policies =
    previousId === null ? [...config.spec.policies, policy] : config.spec.policies.map((p) => (p.id === previousId ? policy : p));
  return { ...config, spec: { ...config.spec, policies } };
}

export function PolicyEditorPage() {
  const { policyId, kind } = useParams();
  const { draft, dispatch } = useDraft();
  const navigate = useNavigate();
  const isNew = policyId === undefined;
  const original = useMemo(
    () =>
      isNew
        ? kind === 'jwt' || kind === 'local_rate_limit'
          ? blankPolicy(kind)
          : undefined
        : draft.spec.policies.find((p) => p.id === policyId),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [policyId, kind],
  );
  const [form, setForm] = useState<PolicyForm | null>(() => (original ? toForm(original) : null));
  const [submitted, setSubmitted] = useState(false);
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to="/policies" replace />;

  const previousId = isNew ? null : original.id;
  const candidate = fromForm(form, original);
  const candidateDraft = withPolicy(draft, previousId, candidate);
  const pointer = `/spec/policies/${candidateDraft.spec.policies.indexOf(candidate)}`;
  const issues = submitted || !isNew ? issuesUnder(checkSchema(candidateDraft), pointer) : [];
  const at = (name: string): SchemaIssue[] => issues.filter((i) => i.pointer === `${pointer}/${name}`);
  const duplicate = candidate.id !== '' && idInUse(draft, 'policy', candidate.id, previousId);
  const idIssues: SchemaIssue[] = duplicate
    ? [{ code: 'console.duplicate_id', pointer: `${pointer}/id`, message: t.duplicateId }, ...at('id')]
    : at('id');
  const dirty = JSON.stringify(candidate) !== JSON.stringify(original);
  const kindLabel = original.kind === 'jwt' ? t.kindJwt : t.kindRateLimit;

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    if (candidate.id === '' || duplicate) return;
    dispatch({ type: 'upsertPolicy', previousId, policy: candidate });
    setSavedTo('/policies');
  };

  const fields: FieldSpec[] = [{ name: 'id', label: t.id, type: 'text' }, ...FIELDS[original.kind]];

  return (
    <>
      <PageHeader title={isNew ? t.createTitle(kindLabel) : t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{kindLabel}</legend>
          {original.kind === 'local_rate_limit' && <p className={f.help}>{t.perNodeNote}</p>}
          <div className={f.row}>
            {fields.map((field) => {
              const fieldIssues = field.name === 'id' ? idIssues : at(field.name);
              const inputId = `policy-${field.name}`;
              const common = {
                id: inputId,
                value: form[field.name] ?? '',
                'aria-invalid': fieldIssues.length > 0,
                'aria-describedby': fieldIssues.length > 0 ? `${inputId}-issues` : undefined,
              };
              return (
                <div key={field.name} className={f.field}>
                  <label className={f.label} htmlFor={inputId}>
                    {field.label}
                  </label>
                  {field.type === 'select' ? (
                    <select
                      {...common}
                      className={f.select}
                      onChange={(e) => setForm({ ...form, [field.name]: e.target.value })}
                    >
                      {field.options?.map((o) => (
                        <option key={o.value} value={o.value}>
                          {o.label}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      {...common}
                      className={f.input}
                      inputMode={field.type === 'number' ? 'numeric' : undefined}
                      onChange={(e) => setForm({ ...form, [field.name]: e.target.value })}
                    />
                  )}
                  <FieldIssues id={`${inputId}-issues`} issues={fieldIssues} />
                </div>
              );
            })}
          </div>
        </fieldset>
        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate('/policies')}>
            {t.cancel}
          </Button>
          <Button variant="primary" type="submit">
            {t.save}
          </Button>
        </div>
      </form>
      <UnsavedChangesGuard when={dirty && savedTo === null} />
    </>
  );
}
```


- [ ] **Step 4: Register the routes (final route table)**

`apps/web-console/src/routes.tsx`:

```tsx
import type { RouteObject } from 'react-router';
import { DraftProvider } from './draft/DraftProvider';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { PoliciesPage } from './pages/policies/PoliciesPage';
import { PolicyEditorPage } from './pages/policies/PolicyEditorPage';
import { RouteEditorPage } from './pages/routes/RouteEditorPage';
import { RoutesPage } from './pages/routes/RoutesPage';
import { UpstreamEditorPage } from './pages/upstreams/UpstreamEditorPage';
import { UpstreamsPage } from './pages/upstreams/UpstreamsPage';
import { AppShell } from './shell/AppShell';
import { plannedItems } from './shell/nav';

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: (
      <DraftProvider>
        <AppShell />
      </DraftProvider>
    ),
    children: [
      { index: true, element: <OverviewPage /> },
      { path: 'routes', element: <RoutesPage /> },
      { path: 'routes/new', element: <RouteEditorPage /> },
      { path: 'routes/:routeId', element: <RoutesPage /> },
      { path: 'routes/:routeId/edit', element: <RouteEditorPage /> },
      { path: 'upstreams', element: <UpstreamsPage /> },
      { path: 'upstreams/new', element: <UpstreamEditorPage /> },
      { path: 'upstreams/:upstreamId/edit', element: <UpstreamEditorPage /> },
      { path: 'policies', element: <PoliciesPage /> },
      { path: 'policies/new/:kind', element: <PolicyEditorPage /> },
      { path: 'policies/:policyId/edit', element: <PolicyEditorPage /> },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `pnpm vitest run src/pages/policies`
Expected: PASS, `Tests  6 passed (6)`.

- [ ] **Step 6: Typecheck, lint, all tests, production build**

Run: `pnpm typecheck && pnpm lint && pnpm test && pnpm build`
Expected: exit 0; `Test Files  12 passed (12)`, `Tests  73 passed (73)`; build ends with `✓ built in …` and no chunk-size warning.

- [ ] **Step 7: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/src
git commit -m "feat(console): add policies list and editor" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: Browser tests at four widths, CI workflow and README

**Files:**
- Create: `apps/web-console/playwright.config.ts`, `apps/web-console/tests/e2e/console.spec.ts`, `apps/web-console/README.md`, `.github/workflows/web.yml`
- Modify: `README.md` (repo root, Status section)

**Interfaces:**
- Consumes: the built app (`pnpm build && pnpm preview` on `127.0.0.1:4173`).
- Produces: Playwright projects `desktop-1440`, `laptop-1024`, `tablet-768`, `mobile-390`; screenshots attached per page under `apps/web-console/test-results/`; CI job `web-console`.

- [ ] **Step 1: Install the browser**

Run: `pnpm exec playwright install chromium`
Expected: `Chrome Headless Shell … downloaded to …/ms-playwright/…`.

- [ ] **Step 2: Write the Playwright config and the browser tests**

The tests cover: axe (WCAG 2.0/2.1/2.2 A+AA tags) with zero violations and no page-level horizontal scroll on six pages, with a full-page screenshot each; disabled actions with visible reasons; skip link; keyboard-only flow to the route editor; drawer focus trap and focus return below 1200 px; table vs cards at 768 px; the twelve-child nav group; DT Flow computed font with fallback (records an annotation saying which was used); reduced motion.

`apps/web-console/playwright.config.ts`:

```ts
import { defineConfig, devices } from '@playwright/test';

/** The four widths required by docs/ui/DESIGN_SYSTEM.md §4 and NFR-11. */
const widths = [
  { name: 'desktop-1440', width: 1440, height: 900 },
  { name: 'laptop-1024', width: 1024, height: 768 },
  { name: 'tablet-768', width: 768, height: 1024 },
  { name: 'mobile-390', width: 390, height: 844 },
];

export default defineConfig({
  testDir: './tests/e2e',
  outputDir: './test-results',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  use: {
    baseURL: 'http://127.0.0.1:4173',
    trace: 'retain-on-failure',
  },
  projects: widths.map(({ name, width, height }) => ({
    name,
    use: { ...devices['Desktop Chrome'], viewport: { width, height } },
  })),
  webServer: {
    command: 'pnpm build && pnpm preview --host 127.0.0.1',
    url: 'http://127.0.0.1:4173',
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});
```

`apps/web-console/tests/e2e/console.spec.ts`:

```ts
import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Page } from '@playwright/test';

const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

async function expectNoAxeViolations(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)).toEqual([]);
}

async function expectNoHorizontalPageScroll(page: Page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
}

async function screenshot(page: Page, name: string) {
  const path = test.info().outputPath(`${name}.png`);
  await page.screenshot({ path, fullPage: true });
  await test.info().attach(name, { path, contentType: 'image/png' });
}

const isNarrow = (page: Page) => (page.viewportSize()?.width ?? 0) < 1200;

async function openNav(page: Page) {
  if (isNarrow(page)) await page.getByRole('button', { name: 'Open navigation' }).click();
  return page.getByRole('navigation', { name: 'Main navigation' });
}

const pages = [
  { name: 'overview', path: '/', heading: 'Overview' },
  { name: 'routes', path: '/routes/echo-route', heading: 'API Routes' },
  { name: 'route-editor', path: '/routes/echo-route/edit', heading: 'Edit route echo-route' },
  { name: 'upstreams', path: '/upstreams', heading: 'Upstreams' },
  { name: 'policies', path: '/policies', heading: 'Policies' },
  { name: 'planned-gateway-api', path: '/reverse-proxy/gateway-api', heading: 'Gateway API' },
];

for (const { name, path, heading } of pages) {
  test(`${name}: accessible, no page-level horizontal scroll, screenshot`, async ({ page }) => {
    await page.goto(path);
    await expect(page.getByRole('heading', { level: 1, name: heading })).toBeVisible();
    await expectNoAxeViolations(page);
    await expectNoHorizontalPageScroll(page);
    await screenshot(page, name);
  });
}

test('disabled actions explain why in visible text', async ({ page }) => {
  await page.goto('/');
  for (const [action, reason] of [
    ['Validate', 'Requires local console (U2)'],
    ['Explain', 'Requires local console (U2)'],
    ['Apply', 'Requires runtime apply (U3)'],
  ] as const) {
    const button = page.getByRole('button', { name: action, exact: true });
    await expect(button).toBeDisabled();
    await expect(button).toHaveAccessibleDescription(reason);
  }
  await expect(page.getByText('Requires runtime apply (U3)')).toBeVisible();
});

test('skip link moves focus to main content', async ({ page }) => {
  await page.goto('/');
  await page.keyboard.press('Tab');
  const skip = page.getByRole('link', { name: 'Skip to main content' });
  await expect(skip).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.locator('#main')).toBeFocused();
});

test('keyboard-only: open API Routes, select a route, open the editor', async ({ page }) => {
  await page.goto('/');
  const nav = await openNav(page);
  const routesLink = nav.getByRole('link', { name: 'API Routes' });
  await routesLink.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { level: 1, name: 'API Routes' })).toBeVisible();
  const routeLink = page.getByRole('link', { name: 'echo-route' }).locator('visible=true');
  await routeLink.focus();
  await page.keyboard.press('Enter');
  const edit = page.getByRole('link', { name: 'Edit route' });
  await edit.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { level: 1, name: 'Edit route echo-route' })).toBeVisible();
  await expect(page.getByLabel('Route ID')).toHaveValue('echo-route');
});

test('navigation drawer traps focus and returns it on Escape (below 1200 px)', async ({ page }) => {
  test.skip(!isNarrow(page), 'Persistent sidebar at this width');
  await page.goto('/');
  const menu = page.getByRole('button', { name: 'Open navigation' });
  await menu.click();
  const dialog = page.getByRole('dialog', { name: 'Main navigation' });
  await expect(dialog).toBeVisible();
  // Focus moves into the drawer and Tab cannot leave it.
  const focusInside = () => dialog.evaluate((el) => el.contains(document.activeElement));
  expect(await focusInside()).toBe(true);
  for (let i = 0; i < 25; i++) await page.keyboard.press('Tab');
  expect(await focusInside()).toBe(true);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(menu).toBeFocused();
});

test('routes become cards below 768 px and stay a table above', async ({ page }) => {
  await page.goto('/routes');
  const width = page.viewportSize()?.width ?? 0;
  if (width < 768) {
    await expect(page.getByRole('table')).toBeHidden();
    await expect(page.getByRole('listitem').filter({ hasText: 'echo-route' })).toBeVisible();
  } else {
    await expect(page.getByRole('table')).toBeVisible();
  }
});

test('the Reverse Proxy & Ingress Controller group expands to twelve children', async ({ page }) => {
  await page.goto('/');
  const nav = await openNav(page);
  const group = nav.getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
  await group.click();
  await expect(group).toHaveAttribute('aria-expanded', 'true');
  const panelId = await group.getAttribute('aria-controls');
  expect(panelId).toBeTruthy();
  await expect(nav.locator(`[id="${panelId}"] > li`)).toHaveCount(12);
});

test('DT Flow is the computed UI font when installed; fallback stays readable when not', async ({ page }) => {
  await page.goto('/');
  const heading = page.getByRole('heading', { level: 1, name: 'Overview' });
  await expect(heading).toBeVisible();
  const result = await page.evaluate(async () => {
    await document.fonts.ready;
    const h1 = document.querySelector('h1')!;
    const loaded = [...document.fonts].filter((f) => f.family.replace(/"/g, '') === 'DT Flow' && f.status === 'loaded');
    return {
      family: getComputedStyle(h1).fontFamily,
      weightsLoaded: loaded.map((f) => f.weight).sort(),
      dtFlowAvailable: document.fonts.check('400 16px "DT Flow"') && loaded.length > 0,
    };
  });
  expect(result.family).toContain('DT Flow');
  expect(result.family).toContain('system-ui');
  test.info().annotations.push({
    type: 'font',
    description: result.dtFlowAvailable ? `DT Flow loaded, weights ${result.weightsLoaded.join(',')}` : 'DT Flow not installed; fallback system-ui in use',
  });
  if (result.dtFlowAvailable) {
    expect(result.weightsLoaded).toContain('600');
  }
  const box = await heading.boundingBox();
  expect(box?.height ?? 0).toBeGreaterThan(20);
});

test('reduced motion removes transitions', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/');
  const link = page.getByRole('link', { name: 'Overview' }).first();
  if (isNarrow(page)) await openNav(page);
  const duration = await link.evaluate((el) => getComputedStyle(el).transitionDuration);
  expect(duration.split(',').every((d) => parseFloat(d) === 0)).toBe(true);
});
```

- [ ] **Step 3: Run the browser tests**

Run: `pnpm test:e2e`
Expected: `55 passed`, `1 skipped` (the drawer test is skipped at 1440 px, where the sidebar is persistent).

If any axe violation appears, fix the component (contrast, label or role); do not disable rules.

- [ ] **Step 4: Check the font and the screenshots by eye**

Run: `pnpm exec playwright test -g "DT Flow" --project desktop-1440 --reporter=json | grep -o '"description": "[^"]*"'`
Expected on a machine with DT Flow installed: `"description": "DT Flow loaded, weights 400,500,600,700"`. On a machine without it: `"description": "DT Flow not installed; fallback system-ui in use"` and the test still passes.

Open `test-results/*desktop-1440/routes.png` and `test-results/*mobile-390/routes.png`. Compare the desktop one with `docs/ui/concepts/zaaf-gracia-routes-purple-v2.png` (sidebar gradient, pill active item, lavender canvas, white cards, 2:1 table/inspector). The mobile one must show the menu button, route cards and the inspector stacked below.

- [ ] **Step 5: Add the CI workflow**

`.github/workflows/web.yml` (repository root):

```yaml
name: web-console

on:
  push:
    branches: [main]
    paths:
      - 'apps/web-console/**'
      - 'contracts/config/**'
      - 'examples/standalone/**'
      - 'docs/ui/DESIGN_SYSTEM.md'
      - '.github/workflows/web.yml'
  pull_request:
    paths:
      - 'apps/web-console/**'
      - 'contracts/config/**'
      - 'examples/standalone/**'
      - 'docs/ui/DESIGN_SYSTEM.md'
      - '.github/workflows/web.yml'

permissions:
  contents: read

jobs:
  web-console:
    runs-on: ubuntu-24.04
    defaults:
      run:
        working-directory: apps/web-console
    steps:
      - uses: actions/checkout@v7.0.1
      - uses: pnpm/action-setup@v6.1.1
        with:
          package_json_file: apps/web-console/package.json
      - uses: actions/setup-node@v7.1.0
        with:
          node-version: 24
          cache: pnpm
          cache-dependency-path: apps/web-console/pnpm-lock.yaml
      - run: pnpm install --frozen-lockfile
      - run: pnpm check:types
      - run: pnpm typecheck
      - run: pnpm lint
      - run: pnpm test
      - run: pnpm exec playwright install --with-deps chromium
      - run: pnpm test:e2e
        env:
          CI: 'true'
      - name: Upload browser screenshots and report
        if: always()
        uses: actions/upload-artifact@v7.0.2
        with:
          name: web-console-e2e
          path: |
            apps/web-console/test-results/
            apps/web-console/playwright-report/
          retention-days: 14
```

- [ ] **Step 6: Document the console**

`apps/web-console/README.md`:

````markdown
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
````

In the repository-root `README.md`, add this table at the end of the `## Status` section:

```markdown
| Component | State |
|---|---|
| Web console U1 (`apps/web-console`) | Prototype: edits one in-memory draft of the example config; structure-only schema check; not connected to a gateway. Validate/Explain/Apply disabled (need U2/U3). |
```

- [ ] **Step 7: Run the full local gate once more**

Run: `pnpm install --frozen-lockfile && pnpm check:types && pnpm typecheck && pnpm lint && pnpm test && pnpm test:e2e`
Expected: every command exits 0; `Tests  73 passed (73)`; `55 passed`, `1 skipped`.

- [ ] **Step 8: Commit**

```bash
cd "$(git rev-parse --show-toplevel)"
git add apps/web-console/playwright.config.ts apps/web-console/tests apps/web-console/README.md .github/workflows/web.yml README.md
git commit -m "test(console): add browser accessibility and responsive tests and CI" -m "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```


---

## Spec coverage

| Spec requirement (§4 unless noted) | Task |
|---|---|
| §1 stack: React + TS + Vite, CSS variables + CSS Modules, React Aria, React Router | 1, 4 |
| §2 shared contract: TS types generated from schema, drift fails CI; `{code, pointer, message}` | 1, 3, 9 |
| 4.1 tokens exactly as DESIGN_SYSTEM; `local()` DT Flow 400–700, fallback; no binaries | 1 |
| 4.1 one English string catalogue | 4 |
| 4.2 `DraftProvider` reducer `{base, draft, version, dirty}` from example | 2, 3 |
| 4.2 referential integrity (blocked delete with route list; rename updates refs) | 2, 7, 8 |
| 4.2 Ajv structure-only check, label, JSON-pointer field mapping, `aria-live` | 3, 4, 6–8 |
| 4.2 Reset to example, Export JSON, nothing in browser storage | 4 |
| 4.3 Overview counts + banner, no traffic metrics | 4 |
| 4.3 API Routes table, search, method filter, inspector 2:1 with request-path diagram | 5 |
| 4.3 Route editor Identity → Match → Upstream → Policy, field errors, unsaved guard | 6 |
| 4.3 Upstreams list/editor with "used by" | 7 |
| 4.3 Policies (JWT, local rate limit r/B labelled per node) with "used by" | 8 |
| 4.3 Planned pages incl. Reverse Proxy & Ingress Controller with 12 children, no actions | 4 |
| 4.3 Header context; Validate/Explain/Apply disabled with written reasons | 4, 9 |
| 4.4 breakpoints 1200/768, drawer focus management, cards on mobile, reduced motion | 4, 5, 9 |
| 4.5 Vitest + Testing Library; Playwright 1440/1024/768/390, axe, keyboard, screenshots, font check | 2–9 |
| 4.5 `.github/workflows/web.yml` | 9 |
| §6 README status updated | 9 |
