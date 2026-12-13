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
    // These tests are CPU-bound (jsdom, Ajv on every keystroke). Under load (two runs in parallel,
    // CI) the 5 s default ran out and a timed-out test kept typing into the next test's DOM. The
    // budgets are ceilings, not waits: a passing test takes as long as before.
    testTimeout: 30_000,
    include: ['src/**/*.test.{ts,tsx}'],
    css: { modules: { classNameStrategy: 'non-scoped' } },
  },
});
