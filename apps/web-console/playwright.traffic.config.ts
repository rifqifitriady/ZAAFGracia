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
  retries: 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/traffic' }]] : 'list',
  use: {
    baseURL: 'http://127.0.0.1:8092',
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'desktop-1440', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } }],
  webServer: {
    command: 'pnpm build && "${ZAAF_CONSOLE_PYTHON:-../../python/local-console/.venv/bin/python}" scripts/traffic-e2e-server.py',
    url: 'http://127.0.0.1:8092/',
    reuseExistingServer: false,
    timeout: 180_000,
  },
});
