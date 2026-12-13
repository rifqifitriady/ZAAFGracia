import { defineConfig, devices } from '@playwright/test';

/**
 * Local console (U2) end-to-end tests: the built console served by zaaf-console with the real
 * gatewayd. The tests share one fresh server state and run in order (the first one changes the
 * default password), so there is one worker and no retries.
 */
export default defineConfig({
  testDir: './tests/e2e-local',
  outputDir: './test-results/local',
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: !!process.env.CI,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never', outputFolder: 'playwright-report/local' }]] : 'list',
  use: {
    baseURL: 'http://127.0.0.1:8091',
    trace: 'retain-on-failure',
  },
  projects: [{ name: 'desktop-1440', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } }],
  webServer: {
    command: 'pnpm build && sh scripts/local-e2e-server.sh',
    url: 'http://127.0.0.1:8091/',
    reuseExistingServer: false,
    timeout: 180_000,
  },
});
