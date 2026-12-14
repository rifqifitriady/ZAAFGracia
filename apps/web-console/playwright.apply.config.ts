import { defineConfig, devices } from '@playwright/test';

/**
 * Apply (U3) end-to-end tests: the built console served by zaaf-console in apply mode against a real
 * gatewayd with its admin socket (scripts/local-e2e-apply-server.sh). The tests share one fresh server
 * state and run in order (the first one changes the default password), so there is one worker.
 *
 * Skipped unless ZAAF_E2E_APPLY=1 (needs a gatewayd with the admin socket: ZAAF_GATEWAYD, else
 * target/release/gatewayd). Port 8093, so it can run beside the live traffic suite on 8092.
 */
export default defineConfig({
  testDir: './tests/e2e-apply',
  outputDir: './test-results/apply',
  fullyParallel: false,
  workers: 1,
  // An apply waits for a real reload and its verification (up to the dialog's 60 s), and one test
  // waits out the short re-authentication window. The budget is a ceiling, not a wait.
  timeout: 90_000,
  expect: { timeout: 15_000 },
  // One retry on CI only. The tests run in order on one state, so Playwright retries the whole serial group
  // on the same server: the spec does not assume a cold start (the first sign-in accepts the password an
  // earlier attempt set, the gateway is put back on its first configuration, and it counts only this
  // attempt's audit records). Check with --repeat-each=2.
  retries: process.env.CI ? 1 : 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/apply' }]] : 'list',
  // A missing element fails in 15 s, not after the whole test budget.
  use: { baseURL: 'http://127.0.0.1:8093', trace: 'retain-on-failure', actionTimeout: 15_000 },
  projects: [{ name: 'desktop-1440', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } }],
  webServer:
    process.env.ZAAF_E2E_APPLY === '1'
      ? {
          command: 'pnpm build && sh scripts/local-e2e-apply-server.sh',
          url: 'http://127.0.0.1:8093/',
          reuseExistingServer: false,
          timeout: 180_000,
          // The script stops gatewayd with SIGINT (SIGTERM would drain for about 55 s) and removes its temp dir.
          gracefulShutdown: { signal: 'SIGTERM', timeout: 15_000 },
        }
      : undefined,
});
