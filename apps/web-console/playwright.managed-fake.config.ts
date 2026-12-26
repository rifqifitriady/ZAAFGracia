import { defineConfig, devices } from '@playwright/test';

/**
 * Managed console (U3m) end to end against a scripted fake: the built console served by the real
 * zaaf-console-managed server, a fake OIDC identity provider and a fake control plane whose answers a test
 * sets through the stack-control server (scripts/managed-fake-stack.py). Every hard-to-produce state is
 * deterministic: canary soak, halted with NACK codes, stale nodes, control plane down, session expiry.
 *
 * Skipped unless ZAAF_E2E_MANAGED_FAKE=1. Port 8094 (the console server), 8194 (fake control plane), 8196
 * (stack control) and 8098 (a second console server with a 60 s step-up window, for the one stale step-up
 * scenario; the stack starts it on every run, and stops if any console process ends, so the port must be free). One worker; every test starts from `POST /reset`. The four projects are the four widths of
 * the responsive rules (1440, 1024, 768, 390). Screenshots go to test-results/managed-fake; with ZAAF_E2E_EVIDENCE=1
 * each project saves them to docs/evidence/console-u3-managed instead.
 */
const widths = [
  { name: 'w1440', width: 1440, height: 900 },
  { name: 'w1024', width: 1024, height: 800 },
  { name: 'w768', width: 768, height: 1024 },
  { name: 'w390', width: 390, height: 844 },
];

export default defineConfig({
  testDir: './tests/e2e-managed-fake',
  outputDir: './test-results/managed-fake',
  fullyParallel: false,
  workers: 1,
  timeout: 60_000,
  expect: { timeout: 15_000 },
  retries: process.env.CI ? 1 : 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/managed-fake' }]] : 'list',
  use: { baseURL: 'http://127.0.0.1:8094', actionTimeout: 15_000, trace: 'retain-on-failure', ignoreHTTPSErrors: true },
  projects: widths.map(({ name, width, height }) => ({ name, use: { ...devices['Desktop Chrome'], viewport: { width, height } } })),
  webServer:
    process.env.ZAAF_E2E_MANAGED_FAKE === '1'
      ? {
          command: 'pnpm build && "${ZAAF_CONSOLE_MANAGED_PYTHON:-../../python/managed-console/.venv/bin/python}" scripts/managed-fake-stack.py',
          url: 'http://127.0.0.1:8094/health/ready',
          reuseExistingServer: false,
          timeout: 180_000,
          stdout: 'ignore',
          // A start that fails (a build error, a port in use) must show why; the stack itself is silent unless ZAAF_E2E_STACK_LOG=1.
          stderr: 'pipe',
          gracefulShutdown: { signal: 'SIGTERM', timeout: 15_000 },
        }
      : undefined,
});
