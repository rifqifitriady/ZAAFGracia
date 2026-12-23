import { defineConfig, devices } from '@playwright/test';

/**
 * The four widths required by docs/ui/DESIGN_SYSTEM.md §4 and NFR-11, plus 1200 px: the narrowest
 * width with the rail sidebar, where the workspace is tightest.
 */
const widths = [
  { name: 'desktop-1440', width: 1440, height: 900 },
  { name: 'rail-1200', width: 1200, height: 900 },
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
    // Example mode starts from the small example here: these tests are written against it (see bootstrap.tsx).
    command: 'VITE_EXAMPLE_DATA=small pnpm build && pnpm preview --host 127.0.0.1',
    url: 'http://127.0.0.1:4173',
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});
