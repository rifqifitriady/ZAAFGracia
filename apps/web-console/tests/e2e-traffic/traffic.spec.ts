import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Page } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { request as httpRequest } from 'node:http';

const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];
const NEW_PASSWORD = 'correct horse battery staple';

test.describe.configure({ mode: 'serial' });

/** One request through the real gateway (node:http, so the Host header is ours to set). */
function send(path: string): Promise<number> {
  const port = Number(readFileSync('.local-e2e-traffic-listener', 'utf8').trim());
  return new Promise((resolve, reject) => {
    const req = httpRequest({ host: '127.0.0.1', port, path, headers: { host: 'api.e2e.test' } }, (res) => {
      res.resume();
      res.on('end', () => resolve(res.statusCode ?? 0));
    });
    req.on('error', reject);
    req.end();
  });
}

/**
 * Keeps traffic flowing while a test waits for the console: the console scrapes every 5 s and needs
 * two scrapes with requests between them. Mostly 200s, some upstream 404 and 500, and requests to an
 * upstream nothing listens on (upstream failures).
 */
function generateTraffic() {
  let running = true;
  const statuses: number[] = [];
  const loop = (async () => {
    for (let i = 0; running; i++) {
      const path = i % 10 === 3 ? '/api/e2e/missing' : i % 10 === 6 ? '/api/e2e/fail' : i % 10 === 9 ? '/down' : '/api/e2e';
      statuses.push(await send(path));
      await new Promise((r) => setTimeout(r, 100));
    }
  })();
  return {
    statuses,
    stop: async () => {
      running = false;
      await loop;
    },
  };
}

async function signIn(page: Page, password: string) {
  await page.goto('/');
  await page.getByLabel('Username', { exact: true }).fill('admin');
  await page.getByLabel('Password', { exact: true }).fill(password);
  await page.getByRole('button', { name: 'Sign in' }).click();
}

async function expectNoAxeViolations(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)).toEqual([]);
}

/**
 * The first sign-in, safe to run again. Playwright retries a failed serial group from its first test on the
 * same server state, where the default password was already changed; so when `admin123` is refused, an
 * earlier attempt changed it and the new password is used.
 */
async function signInFirstTime(page: Page) {
  await signIn(page, 'admin123');
  const mustChange = page.getByLabel('Current password', { exact: true });
  const refused = page.getByRole('alert').filter({ hasText: 'Incorrect username or password.' });
  await expect(mustChange.or(refused)).toBeVisible();
  if (await refused.isVisible()) {
    await signIn(page, NEW_PASSWORD);
  } else {
    await mustChange.fill('admin123');
    await page.getByLabel('New password', { exact: true }).fill(NEW_PASSWORD);
    await page.getByLabel('Repeat the new password', { exact: true }).fill(NEW_PASSWORD);
    await page.getByRole('button', { name: 'Change password' }).click();
  }
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
}

test('live traffic appears on the overview (V7)', async ({ page }) => {
  await signInFirstTime(page);

  const traffic = generateTraffic();
  try {
    await expect(page.getByRole('img', { name: /Requests per second: latest/ })).toBeVisible({ timeout: 30_000 });
    const routes = page.getByRole('table', { name: 'Routes' });
    await expect(routes.getByRole('rowheader', { name: 'echo-route' })).toBeVisible();
    await expect(routes.getByRole('rowheader', { name: 'down-route' })).toBeVisible();
    // Upstream failures are their own column: `down` never answers, so its share is 100% and its 5xx share 0%.
    const down = page.getByRole('table', { name: 'Upstreams' }).getByRole('row', { name: /^down / });
    await expect(down.getByRole('cell').nth(4)).toHaveText('100.0%', { timeout: 15_000 });
    await expect(down.getByRole('cell').nth(3)).toHaveText('0.0%');
    await expectNoAxeViolations(page);
    await page.screenshot({ path: 'test-results/traffic/overview.png', fullPage: true });
    // On a retry the charts already have data and appear at once, so wait until this run has sent both kinds.
    await expect.poll(() => traffic.statuses.includes(200) && traffic.statuses.includes(502), { timeout: 15_000 }).toBe(true);
  } finally {
    await traffic.stop();
  }
});

test('the traffic map draws the measured numbers on its edges', async ({ page }) => {
  await signIn(page, NEW_PASSWORD);
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  const traffic = generateTraffic();
  try {
    await page.goto('/traffic');
    await expect(page.getByText('Live · last 5 min')).toBeVisible({ timeout: 30_000 });
    const list = page.getByRole('region', { name: 'Topology' });
    // The route's Live cell writes its measured rate and 5xx share, e.g. "12.5 req/s" and "< 0.1% 5xx".
    const echoRow = list.getByRole('row').filter({ has: page.getByRole('rowheader', { name: 'echo-route' }) });
    await expect(echoRow.getByText(/^(< )?[\d.]+ req\/s$/)).toBeVisible();
    await expect(echoRow.getByText(/^(< )?[\d.]+% 5xx$/)).toBeVisible();
    // The upstream card for `echo` writes its live line, e.g. "Live: 12.5 req/s · < 0.1% errors · p95 3.2 ms".
    const echoCard = list.getByRole('listitem', { name: 'Service echo' });
    await expect(echoCard.getByText(/^Live: (< )?[\d.]+ req\/s/)).toBeVisible();
    // WCAG 2.2.2: the dashes on live edges move for at most 5 s (4 x 1.2 s), never forever.
    const motion = await page.evaluate(() => {
      const edge = document.querySelector('svg path[class*="live"]');
      if (!edge) return null;
      const style = getComputedStyle(edge);
      const seconds = (style.animationDuration.split(',')[0] ?? '0s').trim();
      return { count: style.animationIterationCount, duration: Number.parseFloat(seconds) * (seconds.endsWith('ms') ? 0.001 : 1) };
    });
    expect(motion).not.toBeNull();
    expect(motion?.count).not.toBe('infinite');
    expect(Number(motion?.count) * (motion?.duration ?? 0)).toBeLessThanOrEqual(5);
    await expectNoAxeViolations(page);
  } finally {
    await traffic.stop();
  }
});

test('a route detail shows its charts and their data tables', async ({ page }) => {
  await signIn(page, NEW_PASSWORD);
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  const traffic = generateTraffic();
  try {
    await page.goto('/routes/echo-route');
    const section = page.getByRole('region', { name: 'Traffic: echo-route' });
    for (const name of ['Requests per second', 'p95 latency', '4xx share', '5xx share']) {
      await expect(section.getByRole('img', { name: new RegExp(`^${name}: latest`) })).toBeVisible({ timeout: 30_000 });
    }
    await section.getByRole('button', { name: 'Show data table' }).first().click();
    await expect(section.getByRole('table', { name: 'Requests per second' })).toBeVisible();
    await expectNoAxeViolations(page);
    await page.screenshot({ path: 'test-results/traffic/route-detail.png', fullPage: true });

    // At phone width the charts stack and the page itself never scrolls sideways.
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(section.getByRole('img', { name: /^Requests per second: latest/ })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.goto('/');
    await expect(page.getByRole('img', { name: /Requests per second: latest/ })).toBeVisible({ timeout: 30_000 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: 'test-results/traffic/overview-390.png', fullPage: true });

    // WCAG 1.4.10 reflow: 320 px wide, still no sideways page scroll (the data tables scroll in their own region).
    await page.setViewportSize({ width: 320, height: 640 });
    await expect(page.getByRole('img', { name: /Requests per second: latest/ })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.goto('/routes/echo-route');
    await expect(section.getByRole('img', { name: /^Requests per second: latest/ })).toBeVisible({ timeout: 30_000 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  } finally {
    await traffic.stop();
  }
});
