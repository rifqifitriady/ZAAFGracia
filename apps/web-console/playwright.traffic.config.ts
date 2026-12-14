import { defineConfig, devices } from '@playwright/test';

/**
 * Live traffic (U3c) end to end: the built console served by zaaf-console, whose base configuration
 * points at a real gatewayd with loopback metrics and a real upstream (scripts/traffic-e2e-server.py).
 * One fresh server state, tests in order (the first one changes the default password).
 */
export default defineConfig({
  testDir: './tests/e2e-traffic',
  outputDir: './test-results/traffic',
  fullyParallel: false,
  workers: 1,
  // A test is signed in, waits for two real scrapes with traffic between them (5 s apart) plus the
  // browser's next 5 s poll, then waits again for upstream `down`. Its own waits add up to 30 s + 15 s
  // (test 1) on a fast machine and more on a slow runner, so the 30 s default test budget is too small.
  // The budget is a ceiling: a passing test takes as long as before.
  timeout: 120_000,
  expect: { timeout: 15_000 },
  // The traffic is time-dependent: one retry on CI only. In `serial` mode a retry reruns the whole group from
  // its first test on the same server state, where the default password is already changed. The first test
  // therefore signs in with the new password when `admin123` is refused (signInFirstTime), so a retry can pass.
  retries: process.env.CI ? 1 : 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/traffic' }]] : 'list',
  use: {
    // A missing element fails in 15 s, not after the whole 120 s test budget.
    actionTimeout: 15_000,
    baseURL: 'http://127.0.0.1:8092',
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'desktop-1440', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } }],
  webServer: {
    command: 'pnpm build && "${ZAAF_CONSOLE_PYTHON:-../../python/local-console/.venv/bin/python}" scripts/traffic-e2e-server.py',
    url: 'http://127.0.0.1:8092/',
    reuseExistingServer: false,
    timeout: 180_000,
    // Playwright stops the server with SIGTERM, which the script handles within about 5 s: it stops its processes and removes its temp dir.
    gracefulShutdown: { signal: 'SIGTERM', timeout: 10_000 },
  },
});
