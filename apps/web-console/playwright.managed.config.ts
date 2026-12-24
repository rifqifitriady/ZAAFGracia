import { defineConfig, devices } from '@playwright/test';

/**
 * Managed console (U3m) smoke against the real stack: PostgreSQL 17, the real control plane, the real gatewayd,
 * a fake identity provider and the real console server on port 8095 (scripts/managed-real-stack.py). One
 * viewport (1440): the responsive and every-state checks run against the scripted fake (playwright.managed-fake).
 *
 * Skipped unless ZAAF_E2E_MANAGED=1. Needs PostgreSQL 17 (PG_BIN or GATEWAY_CONTROL_TEST_DSN) and ZAAF_GATEWAYD (see scripts/managed-real-stack.py).
 */
export default defineConfig({
  testDir: './tests/e2e-managed',
  outputDir: './test-results/managed',
  fullyParallel: false,
  workers: 1,
  timeout: 90_000,
  expect: { timeout: 15_000 },
  // No retries: the scenarios are serial and each leaves the real stack changed (generations, the draft, the sets it created), so a
  // retry would start from test 1 against that state, fail on its own, and bury the failure that mattered.
  retries: 0,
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
