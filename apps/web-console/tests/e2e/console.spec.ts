import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Page } from '@playwright/test';

const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

async function expectNoAxeViolations(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)).toEqual([]);
}

async function expectNoHorizontalPageScroll(page: Page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
}

async function screenshot(page: Page, name: string) {
  const path = test.info().outputPath(`${name}.png`);
  await page.screenshot({ path, fullPage: true });
  await test.info().attach(name, { path, contentType: 'image/png' });
}

const isNarrow = (page: Page) => (page.viewportSize()?.width ?? 0) < 1200;

async function openNav(page: Page) {
  if (isNarrow(page)) await page.getByRole('button', { name: 'Open navigation' }).click();
  return page.getByRole('navigation', { name: 'Main navigation' });
}

const pages = [
  { name: 'overview', path: '/', heading: 'Overview' },
  { name: 'routes', path: '/routes/echo-route', heading: 'API Routes' },
  { name: 'route-editor', path: '/routes/echo-route/edit', heading: 'Edit route echo-route' },
  { name: 'upstreams', path: '/upstreams', heading: 'Upstreams' },
  { name: 'policies', path: '/policies', heading: 'Policies' },
  { name: 'planned-gateway-api', path: '/reverse-proxy/gateway-api', heading: 'Gateway API' },
];

for (const { name, path, heading } of pages) {
  test(`${name}: accessible, no page-level horizontal scroll, screenshot`, async ({ page }) => {
    await page.goto(path);
    await expect(page.getByRole('heading', { level: 1, name: heading })).toBeVisible();
    await expectNoAxeViolations(page);
    await expectNoHorizontalPageScroll(page);
    await screenshot(page, name);
  });
}

test('disabled actions explain why in visible text', async ({ page }) => {
  await page.goto('/');
  for (const [action, reason] of [
    ['Validate', 'Requires local console (U2)'],
    ['Explain', 'Requires local console (U2)'],
    ['Apply', 'Requires runtime apply (U3)'],
  ] as const) {
    const button = page.getByRole('button', { name: action, exact: true });
    await expect(button).toBeDisabled();
    await expect(button).toHaveAccessibleDescription(reason);
  }
  await expect(page.getByText('Requires runtime apply (U3)')).toBeVisible();
});

test('skip link moves focus to main content', async ({ page }) => {
  await page.goto('/');
  await page.keyboard.press('Tab');
  const skip = page.getByRole('link', { name: 'Skip to main content' });
  await expect(skip).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.locator('#main')).toBeFocused();
});

test('keyboard-only: open API Routes, select a route, open the editor', async ({ page }) => {
  await page.goto('/');
  const nav = await openNav(page);
  const routesLink = nav.getByRole('link', { name: 'API Routes' });
  await routesLink.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { level: 1, name: 'API Routes' })).toBeVisible();
  const routeLink = page.getByRole('link', { name: 'echo-route' }).locator('visible=true');
  await routeLink.focus();
  await page.keyboard.press('Enter');
  const edit = page.getByRole('link', { name: 'Edit route' });
  await edit.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { level: 1, name: 'Edit route echo-route' })).toBeVisible();
  await expect(page.getByLabel('Route ID')).toHaveValue('echo-route');
});

test('navigation drawer traps focus and returns it on Escape (below 1200 px)', async ({ page }) => {
  test.skip(!isNarrow(page), 'Persistent sidebar at this width');
  await page.goto('/');
  const menu = page.getByRole('button', { name: 'Open navigation' });
  await menu.click();
  const dialog = page.getByRole('dialog', { name: 'Main navigation' });
  await expect(dialog).toBeVisible();
  // Focus moves into the drawer and Tab cannot leave it.
  const focusInside = () => dialog.evaluate((el) => el.contains(document.activeElement));
  expect(await focusInside()).toBe(true);
  for (let i = 0; i < 25; i++) await page.keyboard.press('Tab');
  expect(await focusInside()).toBe(true);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(menu).toBeFocused();
});

test('routes become cards below 768 px and stay a table above', async ({ page }) => {
  await page.goto('/routes');
  const width = page.viewportSize()?.width ?? 0;
  if (width < 768) {
    await expect(page.getByRole('table')).toBeHidden();
    await expect(page.getByRole('listitem').filter({ hasText: 'echo-route' })).toBeVisible();
  } else {
    await expect(page.getByRole('table')).toBeVisible();
  }
});

test('the Reverse Proxy & Ingress Controller group expands to twelve children', async ({ page }) => {
  await page.goto('/');
  const nav = await openNav(page);
  const group = nav.getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
  await group.click();
  await expect(group).toHaveAttribute('aria-expanded', 'true');
  const panelId = await group.getAttribute('aria-controls');
  expect(panelId).toBeTruthy();
  await expect(nav.locator(`[id="${panelId}"] > li`)).toHaveCount(12);
});

test('DT Flow is the computed UI font when installed; fallback stays readable when not', async ({ page }) => {
  await page.goto('/');
  const heading = page.getByRole('heading', { level: 1, name: 'Overview' });
  await expect(heading).toBeVisible();
  const result = await page.evaluate(async () => {
    await document.fonts.ready;
    const h1 = document.querySelector('h1')!;
    const loaded = [...document.fonts].filter((f) => f.family.replace(/"/g, '') === 'DT Flow' && f.status === 'loaded');
    return {
      family: getComputedStyle(h1).fontFamily,
      weightsLoaded: loaded.map((f) => f.weight).sort(),
      dtFlowAvailable: document.fonts.check('400 16px "DT Flow"') && loaded.length > 0,
    };
  });
  expect(result.family).toContain('DT Flow');
  expect(result.family).toContain('system-ui');
  test.info().annotations.push({
    type: 'font',
    description: result.dtFlowAvailable ? `DT Flow loaded, weights ${result.weightsLoaded.join(',')}` : 'DT Flow not installed; fallback system-ui in use',
  });
  if (result.dtFlowAvailable) {
    expect(result.weightsLoaded).toContain('600');
  }
  const box = await heading.boundingBox();
  expect(box?.height ?? 0).toBeGreaterThan(20);
});

test('reduced motion removes transitions', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/');
  const link = page.getByRole('link', { name: 'Overview' }).first();
  if (isNarrow(page)) await openNav(page);
  const duration = await link.evaluate((el) => getComputedStyle(el).transitionDuration);
  expect(duration.split(',').every((d) => parseFloat(d) === 0)).toBe(true);
});
