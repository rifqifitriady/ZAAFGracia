import { expect, type Locator, type Page } from '@playwright/test';
import {
  CSP,
  PAYMENTS,
  ROLLOUT,
  SHA,
  checkAccessible,
  checkPage,
  fleetScenario,
  node,
  nodes,
  openNavigation,
  rolloutDetail,
  rolloutRow,
  signIn,
  stack,
  test,
} from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED_FAKE !== '1', 'needs the fake stack (set ZAAF_E2E_MANAGED_FAKE=1)');

const behind = { epoch: 1, generation: 4, content_sha256: 'cd'.repeat(32) };
const nack = (code: string, over: Record<string, unknown> = {}) =>
  node('node-b', { active: behind, converged: false, last_result: { status: 'nack', epoch: 1, generation: 5, at: '2026-12-16T11:30:00Z', errors: [{ code, pointer: '/spec/routes/0', message: 'route 0 refused' }] }, ...over });
const canary = (state = 'canary') => rolloutRow({ state, promoted_at: null });

/** Spec section 10: one scenario per row of the derived fleet state, the words the page must show. */
const FLEET: { name: string; text: string | RegExp; build: () => Record<string, unknown> }[] = [
  {
    name: 'unknown',
    text: 'The control plane could not be read and the console has no earlier data.',
    build: () => ({ path_faults: { nodes: { status: 500, body: { code: 'internal' } } } }),
  },
  {
    name: 'unknown-unreadable',
    text: 'The answer about the nodes could not be read, so the state cannot be confirmed.',
    build: () => ({ nodes: { [PAYMENTS]: { ...nodes([node('node-a'), node('node-b')]), summary: 'garbage' } } }),
  },
  { name: 'active', text: 'Active on 2 of 2 nodes (reported by the nodes).', build: () => ({}) },
  {
    name: 'canary-soak',
    text: /^Canary gate open since/,
    build: () =>
      fleetScenario(canary(), rolloutDetail({ state: 'canary', promoted_at: null, promote_after: '2099-01-01T00:00:00Z' }), nodes([node('node-a', { canary: true, cohort: true }), node('node-b', { active: behind, converged: false })], { cohort: 1 })),
  },
  {
    name: 'canary-gate-closed',
    text: 'Waiting for 1 canary node to be connected and on generation 5.',
    build: () =>
      fleetScenario(canary(), rolloutDetail({ state: 'canary', promoted_at: null, gate_since: null, promote_after: null }), nodes([node('node-a', { canary: true, cohort: true, connected: false, active: behind, converged: false }), node('node-b', { active: behind, converged: false })], { cohort: 1 })),
  },
  {
    name: 'halted',
    text: 'A canary node refused it or a publisher halted it. Nothing was reverted.',
    build: () =>
      fleetScenario(canary('halted'), rolloutDetail({ state: 'halted', halted_by: 'system:distributor', halt_reason: [{ node_id: 'node-b', code: 'SCHEMA_INVALID', pointer: '/spec/routes/0' }] }), nodes([node('node-a'), nack('SCHEMA_INVALID')])),
  },
  { name: 'blocked', text: 'Waiting for a node restart (restart-required change).', build: () => fleetScenario(canary('blocked'), rolloutDetail({ state: 'blocked' }), nodes([node('node-a'), node('node-b')])) },
  { name: 'refused', text: 'Refused by 1 node: SCHEMA_INVALID.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), nack('SCHEMA_INVALID')])) },
  { name: 'retrying', text: 'Waiting for nodes; a node refused temporarily and the control plane is retrying.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([nack('RELOAD_BUSY', { node_id: 'node-a' }), nack('NOT_READY')])) },
  { name: 'incompatible', text: '1 node cannot run this revision; missing managed_staleness.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), node('node-b', { compatibility: 'incompatible', missing_capabilities: ['managed_staleness'], active: null, converged: false })])) },
  { name: 'no-nodes', text: 'Published, but no node is registered to run it.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([])) },
  { name: 'partial', text: '1 of 2 nodes run generation 5.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), node('node-b', { active: behind, converged: false })])) },
  { name: 'pending', text: 'Waiting for nodes.', build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a', { active: null, converged: false }), node('node-b', { active: null, converged: false })])) },
  { name: 'stale', text: /^Last known state; 1 node not connected since/, build: () => fleetScenario(rolloutRow(), rolloutDetail(), nodes([node('node-a'), node('node-b', { connected: false })])) },
];

test.describe('sign-in', () => {
  test('a signed-out user sees the sign-in page, signs in and returns to the page they asked for', async ({ page }, testInfo) => {
    await stack.idp({ login_as: 'vera' });
    await page.goto('/sets/payments/configuration/revisions');
    await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
    await checkPage(page, 'sign-in', testInfo);
    await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
    await expect(page).toHaveURL(/\/sets\/payments\/configuration\/revisions$/);
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
    await expect(page.getByText('Your role: Viewer')).toBeVisible();
  });

  test('every sign-in failure shows fixed text and never echoes the callback parameter', async ({ page }, testInfo) => {
    await stack.idp({ deny: 'access_denied' });
    await page.goto('/');
    await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
    await expect(page.getByRole('alert')).toHaveText('Your identity provider did not grant access.');
    await checkPage(page, 'sign-in-denied', testInfo);
    await page.goto('/signin?error=%3Cimg%20src%3Dx%20onerror%3D%22window.pwned%3D1%22%3E');
    await expect(page.getByRole('alert')).toHaveText('Sign-in failed. Try again.');
    expect(await page.evaluate(() => (window as unknown as { pwned?: number }).pwned)).toBeUndefined();
  });

  test('an identity provider that goes down between sign-in and token exchange shows idp_unavailable text', async ({ page }) => {
    await stack.idp({ login_as: 'vera' });
    await page.goto('/');
    await stack.idp({ available: false });
    await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
    await expect(page.getByRole('alert')).toHaveText('Your identity provider is not reachable. Try again in a moment.');
  });

  test('signing out ends the session and returns to the sign-in page', async ({ page }) => {
    await signIn(page, 'vera');
    await page.getByRole('button', { name: /Vera|vera/ }).first().click();
    await page.getByRole('menuitem', { name: 'Sign out' }).click();
    await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
    await page.goto('/');
    await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
  });

  test('the console server sets the CSP and the cookie rules', async ({ page }) => {
    const response = await page.request.get('/');
    expect(response.headers()['content-security-policy']).toBe(CSP);
    expect(response.headers()['x-frame-options']).toBe('DENY');
    await signIn(page, 'vera');
    const cookies = await page.context().cookies();
    const session = cookies.find((c) => c.name === 'zaaf_session' || c.name === '__Host-zaaf_session');
    expect(session?.httpOnly).toBe(true);
    expect(session?.sameSite).toBe('Strict');
    expect(await page.evaluate(() => document.cookie)).not.toContain('session');
    expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toMatch(/token|eyJ/i);
  });
});

test.describe('deployment sets and roles', () => {
  test('the set list shows both sets with their fleet state, and a row opens the set', async ({ page }, testInfo) => {
    await signIn(page, 'vera');
    await expect(page.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
    const row = page.getByRole('row', { name: /payments/ });
    await expect(row.getByText('Active', { exact: true })).toBeVisible();
    await expect(page.getByRole('row', { name: /search/ }).getByText('Nothing published').first()).toBeVisible();
    await checkPage(page, 'deployment-sets', testInfo);
    await page.getByRole('link', { name: 'payments' }).click();
    await expect(page).toHaveURL(/\/sets\/payments\/$/);
    await expect(page.getByRole('heading', { name: 'payments' })).toBeVisible();
  });

  test('a user with no role anywhere is told so, and sees no set', async ({ page }, testInfo) => {
    await signIn(page, 'nobody');
    await expect(page.getByText(/Your account has no access to any deployment set/)).toBeVisible();
    await checkPage(page, 'no-access', testInfo);
    await page.goto('/sets/payments/');
    await expect(page.getByRole('heading', { name: 'Deployment set not found' })).toBeVisible();
  });

  for (const [user, role] of [
    ['vera', 'viewer'],
    ['ed', 'editor'],
    ['pub', 'publisher'],
  ] as const) {
    test(`a ${role} sees the editor entries and Publish as the role allows`, async ({ page }, testInfo) => {
      await signIn(page, user, '/sets/payments/');
      await openNavigation(page);
      const routes = page.getByRole('link', { name: /API Routes/ });
      const publish = page.getByRole('button', { name: 'Publish' }).first();
      if (role === 'viewer') {
        await expect(routes).toHaveAttribute('aria-disabled', 'true');
        await expect(routes).toHaveAccessibleDescription('Requires editor role. Your role on this set: viewer.');
      } else {
        await expect(routes).not.toHaveAttribute('aria-disabled', 'true');
      }
      if (role === 'publisher') await expect(publish).not.toHaveAttribute('aria-disabled', 'true');
      else await expect(publish).toHaveAttribute('aria-disabled', 'true');
      if (role !== 'publisher') await expect(publish).toHaveAccessibleDescription(`Requires publisher role. Your role on this set: ${role}.`);
      await checkPage(page, `role-${role}`, testInfo);
    });
  }
});

test.describe('fleet state (spec section 10)', () => {
  for (const scenario of FLEET) {
    test(`${scenario.name}`, async ({ page }, testInfo) => {
      await stack.state(scenario.build());
      await signIn(page, 'vera', '/sets/payments/');
      await expect(page.getByText(scenario.text).first()).toBeVisible();
      if (scenario.name.startsWith('unknown')) await expect(page.getByText('Status unavailable').first()).toBeVisible();
      if (scenario.name !== 'active') await expect(page.getByText('(reported by the nodes)')).toHaveCount(0);
      await checkPage(page, `fleet-${scenario.name}`, testInfo);
    });
  }

  test('a set with nothing published says so', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/search/');
    await expect(page.getByText('No revision has been published for this deployment set.')).toBeVisible();
    await checkPage(page, 'fleet-unpublished', testInfo);
  });
});

test.describe('configuration', () => {
  test('revisions: list, viewer with changes and a masked document', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/configuration/revisions');
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
    await checkPage(page, 'revisions', testInfo);
    await page.getByRole('link', { name: 'Open revision 4' }).click();
    await expect(page.getByRole('heading', { name: 'Revision 4' })).toBeVisible();
    await expect(page.getByText('Compared with generation 5, the current revision.')).toBeVisible();
    await page.getByText('Document', { exact: true }).click();
    const json = page.getByLabel('Document');
    await expect(json).toContainText('••• masked');
    await expect(json).not.toContainText('do-not-show');
    await checkPage(page, 'revision-viewer', testInfo);
  });

  test('rollouts: list and detail for a canary, with cohort and counts', async ({ page }, testInfo) => {
    await stack.state(
      fleetScenario(
        canary(),
        rolloutDetail({
          state: 'canary',
          promoted_at: null,
          promote_after: '2099-01-01T00:00:00Z',
          cohort: [{ node_id: 'node-a', registered: true, connected: true, active: { epoch: 1, generation: 5, content_sha256: SHA }, on_target: true, last_result: { status: 'ack', generation: 5, at: null, errors: [] } }],
          counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 },
        }),
        nodes([node('node-a', { canary: true, cohort: true }), node('node-b', { active: behind, converged: false })], { cohort: 1 }),
      ),
    );
    await signIn(page, 'vera', '/sets/payments/configuration/rollouts');
    await expect(page.getByRole('table', { name: 'Rollouts, newest first' })).toBeVisible();
    await checkPage(page, 'rollouts', testInfo);
    await page.getByRole('link', { name: 'Open the rollout of generation 5' }).click();
    await expect(page).toHaveURL(new RegExp(`/rollouts/${ROLLOUT}$`));
    await expect(page.getByText('Canary nodes run generation 5. Other nodes still run 4.')).toBeVisible();
    await expect(page.getByRole('table', { name: 'Canary cohort nodes' })).toBeVisible();
    await checkPage(page, 'rollout-canary', testInfo);
  });

  test('a halted rollout shows the NACK codes and never success; a missing rollout has a way back', async ({ page }, testInfo) => {
    await stack.state(
      fleetScenario(
        canary('halted'),
        rolloutDetail({
          state: 'halted',
          halted_by: 'system:distributor',
          halt_reason: [{ node_id: 'node-b', code: 'SCHEMA_INVALID', pointer: '/spec/routes/0' }],
          cohort: [{ node_id: 'node-b', registered: true, connected: true, active: behind, on_target: false, last_result: { status: 'nack', generation: 5, at: null, errors: [{ code: 'SCHEMA_INVALID', pointer: '/spec/routes/0', message: 'route 0 refused' }] } }],
          counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 },
        }),
        nodes([node('node-a'), nack('SCHEMA_INVALID')]),
      ),
    );
    await signIn(page, 'vera', `/sets/payments/configuration/rollouts/${ROLLOUT}`);
    await expect(page.getByText(/Held\. Nothing was reverted/)).toBeVisible();
    await expect(page.getByText('SCHEMA_INVALID').first()).toBeVisible();
    await expect(page.getByText('Active', { exact: true })).toHaveCount(0);
    await checkPage(page, 'rollout-halted', testInfo);
    await page.goto('/sets/payments/configuration/rollouts/99999999-9999-4999-8999-999999999999');
    await expect(page.getByRole('heading', { name: 'Rollout not found' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Back to rollouts' })).toBeVisible();
  });

  test('policy: values and rules, read-only, with Edit disabled for a non-admin', async ({ page }, testInfo) => {
    await stack.state({ policy: { [PAYMENTS]: { set_id: PAYMENTS, canary_soak_seconds: 90, max_stale_seconds: 7200, version: 3, updated_by: 'ada-admin', updated_at: '2026-12-10T08:00:00Z' } } });
    await signIn(page, 'pub', '/sets/payments/configuration/policy');
    await expect(page.getByText('90 s (1 min 30 s)')).toBeVisible();
    await expect(page.getByText('7200 s (2 h)')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Edit policy' })).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
    await checkPage(page, 'policy', testInfo);
  });
});

test.describe('nodes, activity and access', () => {
  test('API Gateway page: draft, desired and active, and every node field', async ({ page }, testInfo) => {
    await stack.state({
      nodes: {
        [PAYMENTS]: nodes([
          node('node-a', { canary: true, cohort: true, description: 'edge one' }),
          node('node-b', { connected: false, last_seen_at: '2026-12-16T08:00:00Z', stale_after: '2099-01-01T00:00:00Z' }),
          node('node-c', { connected_at: null, last_seen_at: null, connected: false, active: null, converged: false, last_result: null }),
          node('node-d', { compatibility: 'incompatible', missing_capabilities: ['managed_staleness'], certificate: { serial: '09', not_after: '2020-01-01T00:00:00Z' } }),
        ]),
      },
    });
    await signIn(page, 'vera', '/sets/payments/gateways/api-gateway');
    await expect(page.getByLabel('Draft, desired and active')).toBeVisible();
    const table = page.getByRole('table', { name: 'Nodes of this deployment set' });
    await expect(table.getByText('Never connected')).toBeVisible();
    await expect(table.getByText('Expired')).toBeVisible();
    await expect(table.getByText(/Disconnected since/)).toBeVisible();
    await checkPage(page, 'api-gateway-nodes', testInfo);
  });

  test('node-supplied text is only ever text', async ({ page }, testInfo) => {
    const hostile = '<img src=x onerror="window.pwned=1"> javascript:alert(1)';
    await stack.state({ nodes: { [PAYMENTS]: nodes([node('node-a', { description: hostile, runtime_version: hostile, last_result: { status: 'nack', epoch: 1, generation: 5, at: null, errors: [{ code: 'BAD', message: hostile }, { code: 'LONG', message: 'y'.repeat(900) }] } })]) } });
    await signIn(page, 'vera', '/sets/payments/gateways/api-gateway');
    await expect(page.getByText(hostile).first()).toBeVisible();
    expect(await page.locator('main img').count()).toBe(0);
    expect(await page.locator('main a[href^="javascript"]').count()).toBe(0);
    expect(await page.evaluate(() => (window as unknown as { pwned?: number }).pwned)).toBeUndefined();
    await expect(page.getByRole('button', { name: 'Show all' }).first()).toBeVisible();
    await checkPage(page, 'untrusted-text', testInfo);
  });

  test('activity: friendly labels, filters, the drawer with masked details and links', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/activity');
    const table = page.getByRole('table', { name: 'Audit trail, newest first' });
    await expect(table.getByText('Revision published')).toBeVisible();
    await checkPage(page, 'activity', testInfo);
    await page.getByLabel('Result').selectOption('conflict');
    await page.getByRole('button', { name: 'Apply filters' }).click();
    await expect(table.getByRole('row')).toHaveCount(2);
    await page.getByRole('button', { name: 'Clear filters' }).click();
    await page.getByRole('button', { name: 'Details of Revision published' }).click();
    const dialog = page.getByRole('dialog', { name: 'Audit entry' });
    await expect(dialog.getByRole('link', { name: '5' })).toHaveAttribute('href', '/sets/payments/configuration/revisions/5');
    await checkPage(page, 'activity-drawer', testInfo);
    await dialog.getByRole('button', { name: 'Close' }).click();
    await expect(dialog).toHaveCount(0);
  });

  test('my access lists the roles, and refreshing picks up a changed role', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/settings');
    await expect(page.getByRole('heading', { name: 'My access' })).toBeVisible();
    await checkPage(page, 'my-access', testInfo);
    await stack.state({ users: { vera: { global: null, sets: { payments: 'publisher', search: 'viewer' } } } });
    await page.getByRole('button', { name: 'Refresh my access' }).click();
    // A viewer who becomes a publisher gets the draft of an editor: the page is replaced while the draft loads, and the message
    // of the click is kept by the root, so it is still there when the page is back.
    await expect(page.getByText('Your access was refreshed.')).toBeVisible();
    await expect(page.getByRole('row', { name: /payments/ })).toContainText('Publisher');
    await expect(page.getByText('Your role: Publisher')).toBeVisible();
  });
});

test.describe('outages and expiry', () => {
  test('control plane down and back: a problem card with Try again, then the data', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/');
    await stack.controlPlane(false);
    await openNavigation(page);
    await page.getByRole('link', { name: 'Configuration' }).click();
    await page.getByRole('tab', { name: 'Revisions' }).click();
    await expect(page).toHaveURL(/\/configuration\/revisions$/);
    const alert = page.getByRole('tabpanel', { name: 'Revisions' }).getByRole('alert');
    await expect(alert).toContainText('The control plane is not reachable.');
    await expect(alert).toContainText('control_plane_unreachable');
    await checkPage(page, 'control-plane-down', testInfo);
    await stack.controlPlane(true);
    await alert.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
  });

  test('a session that ends keeps the page behind a sign-in panel, and signing in again returns', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/configuration/revisions');
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
    await stack.idp({ fail_refresh: true });
    await stack.state({ fault: { status: 401, body: { code: 'invalid_token' } } });
    await page.getByRole('tab', { name: 'Rollouts' }).click();
    await expect(page.getByRole('heading', { name: 'Your session ended' })).toBeVisible();
    await expect(page.getByRole('alert')).toHaveText('Your session ended. Sign in again.');
    await checkPage(page, 'session-ended', testInfo);
    await stack.reset();
    await stack.idp({ login_as: 'vera' });
    await page.getByRole('link', { name: 'Sign in again' }).click();
    await expect(page.getByRole('banner')).toBeVisible();
  });
});

test.describe('navigation', () => {
  /** Opens every collapsed group of the sidebar (each click removes one match, so the first is clicked until none is left). */
  async function expandGroups(nav: Locator) {
    const collapsed = nav.locator('button[aria-expanded="false"]');
    while ((await collapsed.count()) > 0) await collapsed.first().click();
  }

  /** Opens every group of the sidebar and lists the entries that can be opened: [label, address]. */
  async function openableEntries(page: Page) {
    await openNavigation(page);
    const nav = page.getByRole('navigation', { name: 'Main navigation' });
    await expandGroups(nav);
    return nav.locator('a[href]').evaluateAll((links) => links.map((link) => [link.textContent?.trim() ?? '', link.getAttribute('href') ?? ''] as const));
  }

  async function visitEveryEntry(page: Page, expected: string[]) {
    const entries = await openableEntries(page);
    expect(entries.map(([label]) => label.replace(/\s*(Planned|Sample)$/, ''))).toEqual(expect.arrayContaining(expected));
    for (const [label, href] of entries) {
      await openNavigation(page);
      const nav = page.getByRole('navigation', { name: 'Main navigation' });
      await expandGroups(nav);
      await nav.locator(`a[href="${href}"]`).click();
      // The address changes first and the page of the new route renders after it: wait for both before looking at the page,
      // or the page that was there before the click is the one that gets checked.
      await page.waitForURL((url) => url.pathname === href || url.pathname === `${href}/`);
      await page.evaluate(() => new Promise<void>((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
      await expect(page.getByRole('main'), `${label} (${href})`).toBeVisible();
      await expect(page.getByRole('heading', { level: 1 }).first(), `${label} (${href})`).toBeVisible();
      await expect(page.getByText('Page not found.'), `${label} (${href}) lands on Not found`).toHaveCount(0);
      await expect(page.getByText('Deployment set not found'), `${label} (${href})`).toHaveCount(0);
      await checkAccessible(page);
    }
    return entries;
  }

  test('no entry of the sidebar inside a set that can be opened lands on Not found, and the ones that cannot say why', async ({ page }) => {
    await signIn(page, 'adm', '/sets/payments/');
    await visitEveryEntry(page, ['Overview', 'Traffic map', 'API Routes', 'Upstreams', 'Configuration', 'Activity', 'Settings', 'API Gateway']);
  });

  test('no entry of the sidebar outside a set lands on Not found', async ({ page }) => {
    await signIn(page, 'vera', '/');
    await visitEveryEntry(page, ['Deployment sets', 'Activity', 'Settings']);
  });

  test('My access in the account menu opens the page, inside a set and outside one', async ({ page }) => {
    await signIn(page, 'vera', '/sets/payments/');
    await page.getByRole('button', { name: /Signed in as/ }).click();
    await page.getByRole('menuitem', { name: 'My access' }).click();
    await expect(page.getByRole('heading', { name: 'My access' })).toBeVisible();
    await page.goto('/');
    await page.getByRole('button', { name: /Signed in as/ }).click();
    await page.getByRole('menuitem', { name: 'My access' }).click();
    await expect(page.getByRole('heading', { name: 'My access' })).toBeVisible();
    await expect(page.getByText('Page not found.')).toHaveCount(0);
    await checkAccessible(page);
  });
});
