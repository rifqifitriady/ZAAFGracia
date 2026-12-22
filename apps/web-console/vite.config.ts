import { fileURLToPath } from 'node:url';
import react from '@vitejs/plugin-react';
import { defineConfig } from 'vitest/config';

// The app imports the shared schema and example config from the repository root.
const repoRoot = fileURLToPath(new URL('../..', import.meta.url));

export default defineConfig({
  plugins: [react()],
  server: { port: 5173, strictPort: true, fs: { allow: [repoRoot] } },
  // Ajv, React Aria and the shared console code make the main chunk. It reached 800.5 kB when U3c met U3b,
  // so the editor, Explain, Configuration, Gateways and Activity pages are split by route (src/routes.tsx).
  // The managed console brought it to about 778 kB (21 kB of headroom). Keep it under this limit by splitting,
  // not by raising it. U3m-b replaced Ajv's compiler with a generated validator (scripts/gen-validator.mjs), in a
  // chunk of its own, and added scripts/check-chunks.mjs, which fails the build above 790 kB.
  build: { chunkSizeWarningLimit: 800 },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    // These tests are CPU-bound (jsdom, Ajv on every keystroke). Under load (two runs in parallel,
    // CI) the 5 s default ran out and a timed-out test kept typing into the next test's DOM. The
    // budgets are ceilings, not waits: a passing test takes as long as before.
    testTimeout: 30_000,
    include: ['src/**/*.test.{ts,tsx}'],
    css: { modules: { classNameStrategy: 'non-scoped' } },
  },
});
