import { readFileSync } from 'node:fs';
import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Page } from '@playwright/test';
import { expectControlBorder, expectDraftBarClear, expectKpiCardsContainText } from './layout';

const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];

async function expectNoAxeViolations(page: Page) {
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)).toEqual([]);
}

/**
 * How far the page is wider than the viewport. Any overflow clipping on html and body is switched
 * off while measuring, so a clip can never hide overflow from this check.
 */
async function horizontalOverflow(page: Page): Promise<number> {
  return page.evaluate(() => {
    const unclip = document.createElement('style');
    unclip.textContent = 'html, body { overflow-x: visible !important; }';
    document.head.append(unclip);
    const overflow = document.documentElement.scrollWidth - window.innerWidth;
    unclip.remove();
    return overflow;
  });
}

async function expectNoHorizontalPageScroll(page: Page) {
  expect(await horizontalOverflow(page)).toBeLessThanOrEqual(0);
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
  { name: 'policy-editor-cors', path: '/policies/new/cors', heading: 'New CORS' },
  { name: 'listeners', path: '/reverse-proxy/entrypoints', heading: 'EntryPoints & Listeners' },
  { name: 'listener-editor', path: '/reverse-proxy/entrypoints/http/edit', heading: 'Edit listener http' },
  { name: 'planned-gateway-api', path: '/reverse-proxy/gateway-api', heading: 'Gateway API' },
  { name: 'traffic-map', path: '/traffic', heading: 'Traffic map' },
  { name: 'api-gateway', path: '/gateways/api-gateway', heading: 'API Gateway' },
  { name: 'api-gateway-detail', path: '/gateways/api-gateway/standalone-demo', heading: 'standalone-demo' },
  { name: 'event-gateway', path: '/gateways/event-gateway', heading: 'Event Gateway' },
  {
    name: 'virtual-cluster',
    path: '/gateways/event-gateway/virtual-clusters/7c1d9e30-48ab-4f52-b6e3-0a95d1f8e247',
    heading: 'checkout_virtual_cluster',
  },
  { name: 'ai-gateway-models', path: '/gateways/ai-gateway', heading: 'AI Gateway' },
  { name: 'ai-gateway-dashboard', path: '/gateways/ai-gateway/dashboard', heading: 'AI Gateway' },
  { name: 'ai-gateway-consumption', path: '/gateways/ai-gateway/consumption', heading: 'AI Gateway' },
  { name: 'networks', path: '/gateways/networks', heading: 'Networks' },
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

test('traffic map: keyboard reaches the route node and opens the inspector; phones get the list', async ({ page }) => {
  await page.goto('/traffic');
  await expect(page.getByRole('heading', { level: 1, name: 'Traffic map' })).toBeVisible();
  await expect(page.getByRole('note')).toContainText(
    'Live traffic appears when the console is connected to a running gateway with telemetry (V7 + U3)',
  );
  const list = page.getByRole('region', { name: 'Topology' });
  // The route's own row: an upstream card's "Used by" list links the same route.
  await expect(list.getByRole('rowheader', { name: 'echo-route' }).getByRole('link', { name: 'echo-route' })).toBeVisible();
  const diagram = page.getByRole('region', { name: 'Traffic map diagram' });
  if ((page.viewportSize()?.width ?? 0) < 768) {
    await expect(diagram).toBeHidden();
    return;
  }
  const routeNode = diagram.getByRole('link', { name: 'Route echo-route' });
  await expect(routeNode).toBeVisible();
  // Tab from the scrollable diagram region onto the first node link.
  await diagram.focus();
  await page.keyboard.press('Tab');
  await expect(routeNode).toBeFocused();
  // The focus ring is drawn around the node.
  const ring = routeNode.locator('rect').first();
  expect(await ring.evaluate((el) => getComputedStyle(el).opacity)).toBe('1');
  await page.keyboard.press('Enter');
  await expect(page.getByRole('complementary', { name: 'echo-route' })).toBeVisible();
});

test('traffic map: zoom in, out and reset by buttons, keys and Ctrl + wheel; drag pans without opening a node', async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 0) < 768, 'Phones get the list view instead of the map');
  await page.goto('/traffic');
  const diagram = page.getByRole('region', { name: 'Traffic map diagram' });
  const controls = page.getByRole('group', { name: 'Zoom' });
  const zoomIn = controls.getByRole('button', { name: 'Zoom in' });
  const zoomOut = controls.getByRole('button', { name: 'Zoom out' });
  const reset = controls.getByRole('button', { name: 'Reset zoom' });
  const drawing = diagram.locator('svg').first();
  const width = async () => (await drawing.boundingBox())!.width;
  await expect(controls).toContainText('100%');
  const base = await width();

  await zoomIn.click();
  await expect(controls).toContainText('125%');
  expect((await width()) / base).toBeCloseTo(1.25, 2);
  await expect(controls.getByRole('status')).toHaveText('Zoom 125%');
  await expectNoAxeViolations(page);

  // Drag pans the zoomed map, and the press that ends the drag does not open the node under it.
  const box = (await diagram.boundingBox())!;
  const before = await diagram.evaluate((el) => [el.scrollLeft, el.scrollTop]);
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 3);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width / 2 - 120, box.y + box.height / 3 - 40, { steps: 8 });
  await page.mouse.up();
  const after = await diagram.evaluate((el) => [el.scrollLeft, el.scrollTop]);
  expect(after[0]! + after[1]!).toBeGreaterThan(before[0]! + before[1]!);
  await expect(page).toHaveURL(/\/traffic$/);

  // Keys work while focus is on the map; Ctrl + wheel zooms around the pointer.
  await diagram.focus();
  await page.keyboard.press('-');
  await expect(controls).toContainText('100%');
  await page.keyboard.press('-');
  await expect(controls).toContainText('75%');
  await page.keyboard.press('0');
  await expect(controls).toContainText('100%');
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 3);
  await page.keyboard.down('Control');
  await page.mouse.wheel(0, -100);
  await page.keyboard.up('Control');
  await expect.poll(width).toBeGreaterThan(base * 1.1);

  await reset.click();
  await expect(controls).toContainText('100%');
  expect(await width()).toBeCloseTo(base, 0);
  await expect(reset).toHaveAttribute('aria-disabled', 'true');
  for (let i = 0; i < 2; i++) await zoomOut.click();
  await expect(controls).toContainText('50%');
  expect((await width()) / base).toBeCloseTo(0.5, 2);
  // At the limit the button says so but keeps focus.
  await expect(zoomOut).toHaveAttribute('aria-disabled', 'true');
  await zoomOut.focus();
  await page.keyboard.press('Enter');
  await expect(zoomOut).toBeFocused();
  await expect(controls).toContainText('50%');
  await expectNoHorizontalPageScroll(page);
});

test('the browser tab shows the ZAAF Gracia icon: favicon links resolve to served images', async ({ page }) => {
  await page.goto('/');
  const icons = await page.locator('link[rel="icon"], link[rel="apple-touch-icon"]').evaluateAll((links) =>
    links.map((link) => (link as HTMLLinkElement).href),
  );
  expect(icons.map((href) => new URL(href).pathname).sort()).toEqual(['/apple-touch-icon.png', '/favicon-32.png', '/favicon.ico']);
  for (const href of icons) {
    const response = await page.request.get(href);
    expect(response.status(), href).toBe(200);
    expect(response.headers()['content-type'], href).toMatch(/^image\//);
  }
});

test('the overflow check detects a too-wide element, even under overflow-x: clip', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  expect(await horizontalOverflow(page)).toBeLessThanOrEqual(0);
  await page.evaluate(() => {
    const wide = document.createElement('div');
    wide.style.width = `${window.innerWidth + 300}px`;
    wide.style.height = '1px';
    document.getElementById('main')!.append(wide);
    document.documentElement.style.overflowX = 'clip';
    document.body.style.overflowX = 'clip';
  });
  expect(await horizontalOverflow(page)).toBeGreaterThan(0);
});

test('top bar controls have a control-coloured boundary, not the separator colour', async ({ page }) => {
  await page.goto('/');
  // The field wrapper draws the boundary; the input inside it has none.
  await expectControlBorder(page.getByRole('combobox', { name: 'Find in draft' }).locator('..'));
  if (isNarrow(page)) await expectControlBorder(page.getByRole('button', { name: 'Open navigation' }));
});

test('each KPI card keeps its label and value inside the card', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  await expectKpiCardsContainText(page);
});

test('the draft bar keeps its checks clear of its actions', async ({ page }) => {
  for (const path of ['/', '/routes/echo-route']) {
    await page.goto(path);
    await expect(page.getByRole('heading', { level: 1 })).toBeVisible();
    await expectDraftBarClear(page);
  }
});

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
  // The app first asks for a local console session; wait until example mode has rendered.
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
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

interface ExportedDraft {
  spec: { routes: Array<{ id: string; action: { backend_refs: Array<{ weight: number }> } }> };
}

async function exportedDraft(page: Page): Promise<{ name: string; json: ExportedDraft }> {
  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export JSON' }).click(),
  ]);
  const path = await download.path();
  return { name: download.suggestedFilename(), json: JSON.parse(readFileSync(path, 'utf8')) as ExportedDraft };
}

test('Export JSON downloads the draft, reflecting an edit', async ({ page }) => {
  await page.goto('/');
  const before = await exportedDraft(page);
  expect(before.name).toBe('gateway-draft.json');
  expect(before.json.spec.routes[0]!.id).toBe('echo-route');
  expect(before.json.spec.routes[0]!.action.backend_refs[0]!.weight).not.toBe(3);

  await page.goto('/routes/echo-route/edit');
  await page.getByLabel('Weight').fill('3');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'API Routes' })).toBeVisible();

  const after = await exportedDraft(page);
  const expected = structuredClone(before.json);
  expected.spec.routes[0]!.action.backend_refs[0]!.weight = 3;
  expect(after.json).toEqual(expected);
});

test('Export JSON does not revoke the object URL synchronously after the click', async ({ page }) => {
  await page.addInitScript(() => {
    const w = window as unknown as { __revokedDuringClick: boolean; __inClick: boolean };
    w.__revokedDuringClick = false;
    const click = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function (this: HTMLAnchorElement) {
      w.__inClick = true;
      try {
        click.call(this);
      } finally {
        // Revoking before the call stack unwinds can cancel the download in non-Chromium browsers.
        queueMicrotask(() => (w.__inClick = false));
      }
    };
    const revoke = URL.revokeObjectURL.bind(URL);
    URL.revokeObjectURL = (url: string) => {
      if (w.__inClick) w.__revokedDuringClick = true;
      revoke(url);
    };
  });
  await page.goto('/');
  await exportedDraft(page);
  expect(await page.evaluate(() => (window as unknown as { __revokedDuringClick: boolean }).__revokedDuringClick)).toBe(false);
});

test('drawer close button shows a high-contrast focus ring (below 1200 px)', async ({ page }) => {
  test.skip(!isNarrow(page), 'Persistent sidebar at this width');
  await page.goto('/');
  await page.getByRole('button', { name: 'Open navigation' }).click();
  const close = page.getByRole('button', { name: 'Close navigation' });
  await close.focus();
  await page.keyboard.press('Shift+Tab');
  await page.keyboard.press('Tab');
  const ring = await close.evaluate((el) => {
    const style = getComputedStyle(el);
    return { color: style.outlineColor, width: style.outlineWidth, active: el.matches(':focus-visible') };
  });
  expect(ring.active).toBe(true);
  expect(ring.color).toBe('rgb(255, 255, 255)');
  expect(ring.width).toBe('3px');
});

interface ExportedEdge {
  spec: {
    listeners: Array<{ id: string; client_ip?: unknown }>;
    routes: Array<{ id: string; policy_ids: string[] }>;
    policies: Array<{ id: string; kind: string }>;
  };
}

// The draft lives in memory, so this test moves through the app by its links, never page.goto.
test('E1a: create a CORS policy, bind it to a route and trust a proxy on a listener', async ({ page }) => {
  await page.goto('/policies');
  await page.getByRole('link', { name: 'New CORS policy' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'New CORS' })).toBeVisible();
  await page.getByLabel('Policy ID', { exact: true }).fill('web-cors');
  await page.getByLabel('Origins', { exact: true }).fill('https://app.example.com\n*');
  await page.getByLabel('Allow credentials', { exact: true }).check();
  await expect(page.locator('#policy-allow_origins-issues')).toContainText(
    'A wildcard origin cannot be used with credentials. List the origins instead.',
  );
  await page.getByLabel('Origins', { exact: true }).fill('https://app.example.com');
  await page.getByRole('checkbox', { name: 'POST', exact: true }).check();
  await page.getByLabel('Allowed request headers', { exact: true }).fill('Content-Type');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Policies' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'web-cors' })).toBeVisible();

  let nav = await openNav(page);
  await nav.getByRole('link', { name: 'API Routes' }).click();
  await page.getByRole('link', { name: 'echo-route' }).locator('visible=true').click();
  await page.getByRole('link', { name: 'Edit route' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Edit route echo-route' })).toBeVisible();
  await expect(page.getByText('IP access and CORS run before authentication. A route can use one CORS policy.')).toBeVisible();
  await page.getByRole('checkbox', { name: 'web-cors (CORS)' }).check();
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'API Routes' })).toBeVisible();

  nav = await openNav(page);
  const group = nav.getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
  if ((await group.getAttribute('aria-expanded')) !== 'true') await group.click();
  await nav.getByRole('link', { name: 'EntryPoints & Listeners' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeVisible();
  await page.getByRole('link', { name: 'Edit http' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Edit listener http' })).toBeVisible();
  await page.getByLabel('Trust forwarding headers from these proxies', { exact: true }).check();
  await page.getByLabel('Trusted proxies', { exact: true }).fill('10.0.0.0/8\nnot-an-ip');
  await expect(page.locator('#listener-trusted-proxies-issues')).toContainText('Line 2: Must be an IPv4 or IPv6 address');
  await page.getByLabel('Trusted proxies', { exact: true }).fill('10.0.0.0/8');
  await page.getByLabel('Maximum hops', { exact: true }).fill('2');
  await expectNoAxeViolations(page);
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeVisible();
  await expect(page.getByText('From X-Forwarded-For via 1 trusted range, up to 2 hops')).toBeVisible();

  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export JSON' }).click(),
  ]);
  const draft = JSON.parse(readFileSync(await download.path(), 'utf8')) as ExportedEdge;
  expect(draft.spec.policies.find((p) => p.id === 'web-cors')).toEqual({
    id: 'web-cors',
    kind: 'cors',
    allow_origins: ['https://app.example.com'],
    allow_methods: ['GET', 'POST'],
    allow_headers: ['content-type'],
    allow_credentials: true,
  });
  expect(draft.spec.routes.find((r) => r.id === 'echo-route')!.policy_ids).toEqual(['ip-limit', 'web-cors']);
  expect(draft.spec.listeners.find((l) => l.id === 'http')!.client_ip).toEqual({
    trusted_proxies: ['10.0.0.0/8'],
    max_hops: 2,
  });
});

interface ExportedFilters {
  spec: { routes: Array<{ id: string; filters?: unknown[] }> };
}

test('E1b: add a prefix rewrite and header and query changes to a route, then export them', async ({ page }) => {
  await page.goto('/routes/echo-route/edit');
  await expect(page.getByRole('heading', { level: 1, name: 'Edit route echo-route' })).toBeVisible();
  const step = page.getByRole('group', { name: /Filters$/ });
  await expect(step.getByText('No changes. Headers are forwarded as received.')).toBeVisible();

  await step.getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }).check();
  await step.getByLabel('Path', { exact: true }).selectOption('prefix');
  await step.getByLabel('With', { exact: true }).fill('/orders');
  await expect(step.getByText('GET /api/example → /orders/example')).toBeVisible();

  const request = step.getByRole('group', { name: 'Request headers' });
  await request.getByRole('button', { name: 'Add change' }).click();
  await request.getByLabel('Request headers change 1 name').fill('Host');
  await expect(request.getByText('This header is managed by the gateway and cannot be changed here.')).toBeVisible();
  await request.getByLabel('Request headers change 1 name').fill('X-Api-Version');
  await request.getByLabel('Request headers change 1 value').fill('2');

  const query = step.getByRole('group', { name: 'Query parameters' });
  await query.getByRole('button', { name: 'Add change' }).click();
  await query.getByLabel('Query parameters change 1 name').fill('via');
  await query.getByLabel('Query parameters change 1 value').fill('gateway');
  await expectNoAxeViolations(page);
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('complementary', { name: 'echo-route' }).getByText('Rewrites /api → /orders')).toBeVisible();

  const [download] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Export JSON' }).click(),
  ]);
  const draft = JSON.parse(readFileSync(await download.path(), 'utf8')) as ExportedFilters;
  expect(draft.spec.routes.find((r) => r.id === 'echo-route')!.filters).toEqual([
    { type: 'url_rewrite', path: { type: 'replace_prefix_match', value: '/orders' } },
    { type: 'request_header_modifier', set: [{ name: 'x-api-version', value: '2' }] },
    { type: 'request_query_modifier', set: [{ name: 'via', value: 'gateway' }] },
  ]);
});

// ---- Gateways menu group -------------------------------------------------------------------------------------

const SAMPLE_PATHS = [
  '/gateways/event-gateway',
  '/gateways/event-gateway/virtual-clusters/7c1d9e30-48ab-4f52-b6e3-0a95d1f8e247',
  '/gateways/ai-gateway',
  '/gateways/ai-gateway/dashboard',
  '/gateways/ai-gateway/consumption',
  '/gateways/networks',
];

test('the old /gateways URL lands on API Gateway', async ({ page }) => {
  await page.goto('/gateways');
  await expect(page).toHaveURL(/\/gateways\/api-gateway$/);
  await expect(page.getByRole('heading', { level: 1, name: 'API Gateway' })).toBeVisible();
});

test('the Gateways group expands to four sub-menus in order and opens each page', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  const nav = await openNav(page);
  const group = nav.getByRole('button', { name: 'Gateways', exact: true });
  await expect(group).toHaveAttribute('aria-expanded', 'false');
  await group.click();
  await expect(group).toHaveAttribute('aria-expanded', 'true');
  const panelId = await group.getAttribute('aria-controls');
  const items = nav.locator(`[id="${panelId}"] > li`);
  await expect(items).toHaveCount(4);
  await expect(items.locator('a')).toContainText(['API Gateway', 'Event Gateway', 'AI Gateway', 'Networks']);
  await nav.getByRole('link', { name: /^Networks/ }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Networks' })).toBeVisible();
  // The group is expanded and the page marked current when a child page is open.
  const reopened = await openNav(page);
  await expect(reopened.getByRole('link', { name: /^Networks/ })).toHaveAttribute('aria-current', 'page');
});

test('sidebar at phone width: the group fits the drawer, nothing is clipped, a tap opens the page', async ({ page }) => {
  test.skip((page.viewportSize()?.width ?? 0) >= 768, 'Phone widths only');
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  await page.getByRole('button', { name: 'Open navigation' }).click();
  const dialog = page.getByRole('dialog', { name: 'Main navigation' });
  await dialog.getByRole('button', { name: 'Gateways', exact: true }).click();
  const viewport = page.viewportSize()!;
  for (const name of [/^API Gateway/, /^Event Gateway/, /^AI Gateway/, /^Networks/]) {
    const link = dialog.getByRole('link', { name });
    await expect(link).toBeVisible();
    const box = (await link.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(viewport.width);
    expect(box.height).toBeGreaterThanOrEqual(44);
    expect(await link.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  }
  await expectNoAxeViolations(page);
  await dialog.getByRole('link', { name: /^Event Gateway/ }).click();
  await expect(dialog).toBeHidden();
  await expect(page.getByRole('heading', { level: 1, name: 'Event Gateway' })).toBeVisible();
});

test('the sidebar group opens and moves focus by keyboard', async ({ page }) => {
  await page.goto('/upstreams');
  await expect(page.getByRole('heading', { level: 1, name: 'Upstreams' })).toBeVisible();
  const nav = await openNav(page);
  const group = nav.getByRole('button', { name: 'Gateways', exact: true });
  await group.focus();
  await page.keyboard.press('Enter');
  await expect(group).toHaveAttribute('aria-expanded', 'true');
  await page.keyboard.press('Tab');
  await expect(nav.getByRole('link', { name: /^API Gateway/ })).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(nav.getByRole('link', { name: /^Event Gateway/ })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { level: 1, name: 'Event Gateway' })).toBeVisible();
});

for (const path of SAMPLE_PATHS) {
  test(`${path} says it is sample data`, async ({ page }) => {
    await page.goto(path);
    const main = page.getByRole('main');
    await expect(main.getByText('Sample data', { exact: true })).toBeVisible();
    await expect(main.getByRole('note')).toContainText('has no backend in this product yet');
  });
}

test('API Gateway lists the real draft gateway and keeps New disabled with a visible reason', async ({ page }) => {
  await page.goto('/gateways/api-gateway');
  const table = page.getByRole('table', { name: 'Gateways' });
  await expect(table.getByRole('link', { name: 'standalone-demo' })).toBeVisible();
  const create = page.getByRole('button', { name: 'New', exact: true });
  await expect(create).toBeDisabled();
  await expect(page.getByText(/cannot create another one/)).toBeVisible();
  await expect(page.getByRole('main').getByText('Sample data')).toHaveCount(0);
});

test('Networks: the state segment and the filter narrow the table; a wide table scrolls in its own region', async ({ page }) => {
  await page.goto('/gateways/networks');
  const table = page.getByRole('table', { name: 'Available networks' });
  // The sample has 24 networks: 15 ready, 6 initializing, 3 terminating. 'frankfurt' is in two of the ready ones.
  await expect(table.getByRole('rowheader')).toHaveCount(24);
  await page.getByText('Ready', { exact: false }).locator('visible=true').first().click();
  await expect(table.getByRole('rowheader')).toHaveCount(15);
  await page.getByRole('searchbox', { name: 'Filter networks' }).fill('frankfurt');
  await expect(table.getByRole('rowheader')).toHaveCount(2);
  await page.getByRole('searchbox', { name: 'Filter networks' }).fill('edge-frankfurt');
  await expect(table.getByRole('rowheader')).toHaveCount(1);
  await page.getByRole('searchbox', { name: 'Filter networks' }).fill('zzz');
  await expect(page.getByText('No network matches the filter.')).toBeVisible();
  await page.getByRole('searchbox', { name: 'Filter networks' }).fill('');
  const region = page.getByRole('region', { name: 'Available networks table' });
  // Whatever the width, the page itself never scrolls sideways; the table scrolls inside its region.
  await expectNoHorizontalPageScroll(page);
  if ((page.viewportSize()?.width ?? 0) < 768) {
    expect(await region.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
    await region.focus();
    await expect(region).toBeFocused();
  }
});

test('Networks: the row menu and the preview dialog have no accessibility violations and change nothing', async ({ page }) => {
  await page.goto('/gateways/networks');
  await page.getByRole('button', { name: 'Actions for default' }).click();
  await expect(page.getByRole('menuitem', { name: 'Terminate' })).toBeVisible();
  await expectNoAxeViolations(page);
  await page.getByRole('menuitem', { name: 'Terminate' }).click();
  const dialog = page.getByRole('dialog', { name: 'Preview only' });
  await expect(dialog).toContainText('Nothing was changed.');
  await expectNoAxeViolations(page);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(page.getByRole('table', { name: 'Available networks' }).getByRole('rowheader')).toHaveCount(24);
});

test('AI Gateway: the New gateway dialog fits the screen, is accessible, and cannot create anything', async ({ page }) => {
  await page.goto('/gateways/ai-gateway');
  await page.getByRole('button', { name: 'New gateway' }).click();
  const dialog = page.getByRole('dialog', { name: 'New gateway' });
  await expect(dialog).toBeVisible();
  const viewport = page.viewportSize()!;
  const box = (await dialog.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(viewport.width + 0.5);
  expect(box.y + box.height).toBeLessThanOrEqual(viewport.height + 0.5);
  await dialog.getByRole('button', { name: 'Advanced settings' }).click();
  await expect(dialog.getByRole('textbox', { name: 'Labels' })).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'Create gateway' })).toBeDisabled();
  await expect(dialog.getByText(/Preview only: AI Gateway has no backend yet/)).toBeVisible();
  await expectNoAxeViolations(page);
  await screenshot(page, 'ai-gateway-new-gateway-dialog');
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
});

test('AI Gateway dashboard: the time range changes the numbers, and the chart has a data table', async ({ page }) => {
  await page.goto('/gateways/ai-gateway/dashboard');
  const model = page.getByRole('region', { name: 'Model usage count' });
  await expect(model.getByRole('list')).toContainText('model-large18');
  await page.getByRole('combobox', { name: 'Time range' }).selectOption('7d');
  await expect(model.getByRole('list')).toContainText('model-large117');
  const tokens = page.getByRole('region', { name: 'Token usage by provider' });
  await tokens.getByRole('button', { name: 'Show data table' }).click();
  await expect(tokens.getByRole('table', { name: 'Token usage by provider' })).toBeVisible();
  await expectNoAxeViolations(page);
  await expectNoHorizontalPageScroll(page);
});

test('AI Gateway consumption: the diagram scrolls inside its own region and has a table alternative', async ({ page }) => {
  await page.goto('/gateways/ai-gateway/consumption');
  const diagram = page.getByRole('region', { name: 'Consumption flow diagram' });
  await expect(diagram).toBeVisible();
  if ((page.viewportSize()?.width ?? 0) < 768) expect(await diagram.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
  await page.getByRole('button', { name: 'Show data table' }).click();
  await expect(page.getByRole('table', { name: 'Requests from each agent to each provider' })).toBeVisible();
  await expectNoAxeViolations(page);
  await expectNoHorizontalPageScroll(page);
});

test('Event Gateway: a virtual cluster opens from the list, shows JSON, and its Actions are a preview', async ({ page }) => {
  await page.goto('/gateways/event-gateway');
  await page.getByRole('link', { name: 'checkout_virtual_cluster' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'checkout_virtual_cluster' })).toBeVisible();
  await page.getByRole('combobox', { name: 'Format' }).selectOption('json');
  await expect(page.getByLabel('Configuration as JSON')).toContainText('"dns_label": "checkout"');
  await page.getByRole('tab', { name: 'Policies' }).click();
  await expect(page.getByRole('table', { name: 'Policies' })).toBeVisible();
  await page.getByRole('button', { name: 'Actions', exact: true }).click();
  await page.getByRole('menuitem', { name: 'Delete' }).click();
  await expect(page.getByRole('dialog', { name: 'Preview only' })).toContainText('Nothing was changed.');
  await expectNoAxeViolations(page);
});

test('API Gateway detail: tabs by keyboard, routes link to the route', async ({ page }) => {
  await page.goto('/gateways/api-gateway/standalone-demo');
  const tab = page.getByRole('tab', { name: 'Analytics' });
  await tab.focus();
  await page.keyboard.press('ArrowRight');
  await expect(page.getByRole('tab', { name: 'Routes' })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('table', { name: 'Routes' }).getByRole('link', { name: 'echo-route' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'API Routes' })).toBeVisible();
});
