import AxeBuilder from '@axe-core/playwright';
import { readFileSync } from 'node:fs';
import { request as httpRequest } from 'node:http';
import { expect, test, type Locator, type Page } from '@playwright/test';

/**
 * Apply end to end: the built console served by zaaf-console in apply mode, against a real gatewayd with
 * its admin socket and a real upstream (scripts/local-e2e-apply-server.py). One server state, tests in
 * order: each one builds on what the one before it left behind.
 */

const NEW_PASSWORD = 'correct horse battery staple';
const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];
const CSRF = { 'X-ZAAF-Console': '1' };
const OLD_HOST = 'api.localhost';
const NEW_HOST = 'api.e2e.test';

test.skip(process.env.ZAAF_E2E_APPLY !== '1', 'needs a gatewayd with the admin socket (set ZAAF_E2E_APPLY=1)');
test.describe.configure({ mode: 'serial' });

type Config = { spec: { listeners: { address: string }[]; backends: { tls?: unknown }[]; routes: { hostnames: string[]; matches: { path: { value: string } }[] }[] } };
type Status = { generation: number; config_sha256: string };

async function expectNoAxeViolations(page: Page) {
  // A button that was just enabled is still fading to its colour; axe would measure the colour in between.
  await page.waitForFunction(() => document.getAnimations().every((animation) => animation.playState !== 'running'));
  const results = await new AxeBuilder({ page }).withTags(WCAG_TAGS).analyze();
  expect(results.violations.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)).toEqual([]);
}

async function signIn(page: Page, password: string) {
  await page.goto('/');
  await page.getByLabel('Username', { exact: true }).fill('admin');
  await page.getByLabel('Password', { exact: true }).fill(password);
  await page.getByRole('button', { name: 'Sign in' }).click();
}

async function signedIn(page: Page) {
  await signIn(page, NEW_PASSWORD);
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
}

/** What the real gatewayd reports through the console's runtime endpoint. */
async function runtimeStatus(page: Page): Promise<Status> {
  const answer = await (await page.request.get('/api/console/runtime')).json();
  return answer.runtime.status as Status;
}

/** The status code of GET / on the real gateway for a Host header: 200 is routed to the upstream, 404 is not routed. */
function gatewayStatus(host: string): Promise<number> {
  const port = Number(readFileSync('.local-e2e-apply-listener', 'utf8').trim());
  return new Promise((resolve, reject) => {
    const req = httpRequest({ host: '127.0.0.1', port, path: '/api/e2e', headers: { host }, timeout: 10_000 }, (res) => {
      res.resume();
      resolve(res.statusCode ?? 0);
    });
    req.on('timeout', () => req.destroy(new Error('the gateway did not answer')));
    req.on('error', reject);
    req.end();
  });
}

async function readDraft(page: Page): Promise<{ version: number; draft: Config; base: Config }> {
  return (await page.request.get('/api/console/draft')).json();
}

/** Replaces the saved draft the way a second editor would; the page must load again to see it. */
async function saveDraft(page: Page, edit: (config: Config) => void) {
  const { version, base } = await readDraft(page);
  const next = structuredClone(base);
  edit(next);
  const answer = await page.request.put('/api/console/draft', {
    headers: { ...CSRF, 'If-Match': `"${version}"`, 'Content-Type': 'application/json' },
    data: next,
  });
  expect(answer.status()).toBe(200);
}

const applyBody = (draftVersion: number, extra: Record<string, unknown> = {}) => ({
  operation_id: crypto.randomUUID(),
  draft_version: draftVersion,
  password: NEW_PASSWORD,
  ...extra,
});

async function postApply(page: Page, extra: Record<string, unknown> = {}) {
  const { version } = await readDraft(page);
  return page.request.post('/api/console/apply', {
    headers: { ...CSRF, 'If-Match': `"${version}"`, 'Content-Type': 'application/json' },
    data: applyBody(version, extra),
  });
}

async function validateDraft(page: Page) {
  await page.getByRole('button', { name: 'Validate', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Rust compiler — static validation' })).toContainText('No errors');
}

/** Header Apply (enabled for a validated, saved draft) opens Configuration; its own Apply opens the dialog. */
async function openApplyDialog(page: Page) {
  // A full page load forgets the validation, so this goes through the app, not page.goto.
  await page.getByRole('button', { name: 'Apply', exact: true }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Configuration' })).toBeVisible();
  const apply = page.getByRole('tabpanel').getByRole('button', { name: 'Apply', exact: true });
  await expect(apply).toBeEnabled();
  await apply.click();
  const dialog = page.getByRole('alertdialog', { name: 'Apply to the live gateway?' });
  await expect(dialog).toBeVisible();
  return dialog;
}

/** Presses the dialog's confirm button; when the console asks for the password (re-authentication), gives it. */
async function confirm(dialog: Locator, label: string) {
  await dialog.getByRole('button', { name: label, exact: true }).click();
  const password = dialog.getByLabel('Password', { exact: true });
  const asked = await password.waitFor({ timeout: 2_000 }).then(
    () => true,
    () => false,
  );
  if (asked) {
    await password.fill(NEW_PASSWORD);
    await dialog.getByRole('button', { name: label, exact: true }).click();
  }
}

const resultCard = (page: Page, title: 'Apply result' | 'Rollback result') =>
  page.getByRole('region', { name: title });

test('the first sign-in forces a password change before anything else', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeVisible();
  await signIn(page, 'not-the-password');
  await expect(page.getByRole('alert')).toContainText('Incorrect username or password.');

  await signIn(page, 'admin123');
  await expect(page.getByRole('heading', { level: 1, name: 'Change the default password' })).toBeVisible();
  // Nothing of the console, Apply included, works before the password is changed.
  expect((await page.request.get('/api/console/draft')).status()).toBe(403);
  const apply = await page.request.post('/api/console/apply', {
    headers: { ...CSRF, 'If-Match': '"1"', 'Content-Type': 'application/json' },
    data: applyBody(1),
  });
  expect(apply.status()).toBe(403);
  expect((await apply.json()).code).toBe('password_change_required');
  await page.getByLabel('Current password', { exact: true }).fill('admin123');
  await page.getByLabel('New password', { exact: true }).fill(NEW_PASSWORD);
  await page.getByLabel('Repeat the new password', { exact: true }).fill(NEW_PASSWORD);
  await page.getByRole('button', { name: 'Change password' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  await expect(page.getByText('Gateway ready')).toBeVisible();
});

test('the Gateways page shows the real running gateway, in sync with the live file', async ({ page }) => {
  await signedIn(page);
  await page.goto('/gateways');
  await expect(page.getByRole('heading', { level: 1, name: 'Gateways' })).toBeVisible();
  const status = await runtimeStatus(page);
  expect(status.generation).toBeGreaterThanOrEqual(1);
  await expect(page.getByText('In sync')).toBeVisible();
  const facts = page.locator('section', { has: page.getByRole('heading', { name: 'Running gateway' }) });
  await expect(facts).toContainText(status.config_sha256.slice(0, 12));
  await expect(facts).toContainText('http 127.0.0.1:');
  expect(await gatewayStatus(OLD_HOST)).toBe(200);
  expect(await gatewayStatus(NEW_HOST)).toBe(404);
});

test('an apply asks for the password again, then the real gateway runs the new configuration', async ({ page }) => {
  await signedIn(page);
  const before = await runtimeStatus(page);
  await page.goto('/routes/echo-route/edit');
  await page.getByLabel('Hostnames', { exact: true }).fill(NEW_HOST);
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await validateDraft(page);

  const dialog = await openApplyDialog(page);
  await expect(dialog).toContainText('1 change will be written to the live file and the gateway will reload.');
  await expectNoAxeViolations(page);
  // The server asks for the password again 3 s after the sign-in in this stack (10 min in production).
  await page.waitForTimeout(3_500);
  const apply = dialog.getByRole('button', { name: 'Apply', exact: true });
  await apply.click();
  const password = dialog.getByLabel('Password', { exact: true });
  await expect(password).toBeVisible();
  await expect(password).toBeFocused();
  await expect(dialog.getByRole('alert')).toContainText('Enter your password to continue.');
  expect((await runtimeStatus(page)).generation).toBe(before.generation);
  expect(await gatewayStatus(NEW_HOST)).toBe(404);
  await expectNoAxeViolations(page);

  await password.fill('not-the-password');
  await apply.click();
  await expect(dialog.getByRole('alert')).toContainText('The password is incorrect.');
  await expect(password).toHaveAttribute('aria-invalid', 'true');
  expect((await runtimeStatus(page)).generation).toBe(before.generation);

  await password.fill(NEW_PASSWORD);
  await apply.click();
  const card = resultCard(page, 'Apply result');
  await expect(card).toContainText('Active', { timeout: 45_000 });
  await expect(card).toContainText(`The gateway confirmed the new configuration (generation ${before.generation + 1}).`);
  await expect(card).toBeFocused();

  // The runtime really changed: new generation, new sha (the one the card shows), the new host is routed.
  const after = await runtimeStatus(page);
  expect(after.generation).toBe(before.generation + 1);
  expect(after.config_sha256).not.toBe(before.config_sha256);
  await expect(card).toContainText(after.config_sha256.slice(0, 12));
  expect(await gatewayStatus(NEW_HOST)).toBe(200);
  expect(await gatewayStatus(OLD_HOST)).toBe(404);
  await expect(page.getByRole('tabpanel')).toContainText('The draft matches the applied configuration.');

  await page.goto('/gateways');
  await expect(page.getByText('In sync')).toBeVisible();
  await expect(page.getByText(after.config_sha256.slice(0, 12)).first()).toBeVisible();
  await expect(page.locator('dl > div').filter({ has: page.getByText('Generation', { exact: true }) })).toContainText(
    String(after.generation),
  );
});

test('an invalid draft is refused as CONFIG_INVALID, with the error on its field, and nothing changes', async ({ page }) => {
  await signedIn(page);
  const before = await runtimeStatus(page);
  await page.goto('/routes/echo-route/edit');
  const path = page.getByLabel('Path', { exact: true });
  await path.fill('/api?debug');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await page.getByRole('button', { name: 'Validate', exact: true }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Rust compiler — static validation' })).toContainText('1 error');
  await page.getByRole('link', { name: 'Edit route' }).click();
  await expect(path).toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#pathValue-issues')).toContainText('Rust compiler: path must not contain');

  // The console does not offer Apply for a draft that failed validation ...
  await page.getByRole('link', { name: 'Configuration', exact: true }).click();
  const apply = page.getByRole('tabpanel').getByRole('button', { name: 'Apply', exact: true });
  await expect(apply).toBeDisabled();
  await expect(page.getByRole('tabpanel')).toContainText('Validate the draft without errors first.');
  // ... and the server refuses it too, before anything is written.
  const refused = await postApply(page);
  expect(refused.status()).toBe(422);
  const problem = await refused.json();
  expect(problem.code).toBe('CONFIG_INVALID');
  expect(problem.errors.map((e: { pointer: string }) => e.pointer)).toContain('/spec/routes/0/matches/0/path/value');

  const after = await runtimeStatus(page);
  expect(after).toMatchObject({ generation: before.generation, config_sha256: before.config_sha256 });
  expect(await gatewayStatus(NEW_HOST)).toBe(200);

  // Back to the applied configuration for the next test.
  await saveDraft(page, (config) => {
    config.spec.routes[0]!.hostnames = [NEW_HOST];
  });
});

test('a configuration the gateway rejects is reported as rejected, with the file restored', async ({ page }) => {
  await signedIn(page);
  const before = await runtimeStatus(page);
  // `gatewayd check` accepts the shape; the runtime cannot read the file, so the reload is refused.
  await saveDraft(page, (config) => {
    config.spec.routes[0]!.hostnames = [NEW_HOST];
    Object.assign(config.spec.backends[0]!, { tls: { enabled: true, server_name: 'upstream.test', ca_file: '/nonexistent/ca.pem' } });
  });
  await page.goto('/');
  await validateDraft(page);
  const dialog = await openApplyDialog(page);
  await confirm(dialog, 'Apply');

  const card = resultCard(page, 'Apply result');
  await expect(card).toContainText('Rejected', { timeout: 45_000 });
  await expect(card).toContainText('The gateway kept the previous configuration.');
  await expect(card).toContainText('The previous file was restored.');
  await expect(card).toContainText('The gateway refused the configuration as invalid.');
  await expect(card.getByRole('heading', { name: 'Problems' })).toBeVisible();
  await expect(card.locator('li code').first()).toContainText('/spec/backends/0');
  await expect(card).toBeFocused();

  const after = await runtimeStatus(page);
  expect(after).toMatchObject({ generation: before.generation, config_sha256: before.config_sha256 });
  expect(await gatewayStatus(NEW_HOST)).toBe(200);
  await page.goto('/gateways');
  await expect(page.getByText('In sync')).toBeVisible();

  await saveDraft(page, (config) => {
    config.spec.routes[0]!.hostnames = [NEW_HOST];
  });
});

test('Rollback from History puts the previous revision back on the real gateway', async ({ page }) => {
  await signedIn(page);
  const before = await runtimeStatus(page);
  await page.goto('/configuration');
  await page.getByRole('tab', { name: 'History' }).click();
  const history = page.getByRole('table', { name: 'Applied revisions, newest first' });
  await expect(history).toBeVisible();
  // Newest first: the rejected attempt (kept in the history, with its result), the applied revision, and
  // the file the gateway started with (no author: it was written before the console).
  await expect(history.getByRole('cell', { name: 'Current', exact: true })).toHaveCount(1);
  await expect(history.getByRole('row').filter({ hasText: 'Rejected' })).toHaveCount(1);
  await expect(history.getByRole('row').filter({ hasText: 'Active' }).filter({ hasText: 'Current' })).toContainText('admin');
  await expectNoAxeViolations(page);

  await history.getByRole('row').last().getByRole('button', { name: /^Roll back/ }).click();
  const dialog = page.getByRole('alertdialog', { name: 'Roll back the live gateway?' });
  await expect(dialog).toBeVisible();
  await confirm(dialog, 'Roll back');

  const card = resultCard(page, 'Rollback result');
  await expect(card).toContainText('Active', { timeout: 45_000 });
  await expect(card).toContainText(`The gateway confirmed the new configuration (generation ${before.generation + 1}).`);
  const after = await runtimeStatus(page);
  expect(after.generation).toBe(before.generation + 1);
  expect(after.config_sha256).not.toBe(before.config_sha256);
  expect(await gatewayStatus(OLD_HOST)).toBe(200);
  expect(await gatewayStatus(NEW_HOST)).toBe(404);
  await page.getByRole('tab', { name: 'History' }).click();
  await expect(
    page.getByRole('table', { name: 'Applied revisions, newest first' }).getByRole('cell', { name: 'Current', exact: true }),
  ).toHaveCount(1);

  await page.goto('/gateways');
  await expect(page.getByText('In sync')).toBeVisible();
});

test('a change that needs a restart is written only after it is acknowledged, then Apply stays blocked', async ({ page }) => {
  await signedIn(page);
  const before = await runtimeStatus(page);
  const newAddress = `127.0.0.1:${Number(readFileSync('.local-e2e-apply-listener', 'utf8').trim()) + 1}`;
  await saveDraft(page, (config) => {
    config.spec.listeners[0]!.address = newAddress;
  });

  // Without the acknowledgement the server refuses and writes nothing.
  const refused = await postApply(page);
  expect(refused.status()).toBe(409);
  const problem = await refused.json();
  expect(problem.code).toBe('RESTART_REQUIRED');
  expect(problem.errors.map((e: { pointer: string }) => e.pointer)).toContain('/spec/listeners/0/address');

  await page.goto('/');
  await validateDraft(page);
  await page.getByRole('button', { name: 'Apply', exact: true }).click();
  await expect(page.getByRole('tabpanel')).toContainText('Some changes need a gateway restart.');
  await expect(page.getByRole('tabpanel').getByText('Needs restart')).toBeVisible();
  await page.getByRole('tabpanel').getByRole('button', { name: 'Apply', exact: true }).click();
  const dialog = page.getByRole('alertdialog', { name: 'Apply to the live gateway?' });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('/spec/listeners/0/address');
  const apply = dialog.getByRole('button', { name: 'Apply', exact: true });
  await expect(apply).toBeDisabled();
  await dialog.getByLabel('Write file, restart pending').check();
  await expect(apply).toBeEnabled();
  await expectNoAxeViolations(page);
  await confirm(dialog, 'Apply');

  const card = resultCard(page, 'Apply result');
  await expect(card).toContainText('Restart pending', { timeout: 45_000 });
  await expect(card).toContainText('The file is written. Restart gatewayd to load it; Apply stays blocked until then.');
  // The gateway was not reloaded: same generation, same sha, still listening where it was.
  const after = await runtimeStatus(page);
  expect(after).toMatchObject({ generation: before.generation, config_sha256: before.config_sha256 });
  expect(await gatewayStatus(OLD_HOST)).toBe(200);
  await expect(page.getByRole('tabpanel').getByRole('button', { name: 'Apply', exact: true })).toBeDisabled();
  await expect(page.getByRole('tabpanel')).toContainText('A written change waits for a gateway restart.');

  await page.goto('/gateways');
  await expect(page.getByText('Not in sync')).toBeVisible();
});

test('Activity lists what happened, with its result', async ({ page }) => {
  await signedIn(page);
  await page.goto('/activity');
  const table = page.getByRole('table', { name: 'Apply, rollback and adopt events, newest first' });
  await expect(table).toBeVisible();
  const rows = table.getByRole('row');
  await expect(rows.filter({ hasText: 'Apply (write only, restart pending)' }).filter({ hasText: 'Restart pending' })).toHaveCount(1);
  await expect(rows.filter({ hasText: 'Rollback' }).filter({ hasText: 'Active' })).toHaveCount(1);
  await expect(rows.filter({ hasText: /^.*Apply.*Rejected/ })).toHaveCount(1);
  await expect(rows.filter({ hasText: 'Apply refused' }).filter({ hasText: 'CONFIG_INVALID' })).toHaveCount(1);
  await expect(rows.filter({ hasText: 'Apply refused' }).filter({ hasText: 'RESTART_REQUIRED' })).toHaveCount(1);
  await expect(rows.filter({ hasText: 'Password check failed' })).toHaveCount(1);
  // The first apply: Active, by admin, with the generation change.
  await expect(rows.filter({ hasText: 'Apply' }).filter({ hasText: 'Active' }).filter({ hasText: 'admin' })).toHaveCount(1);

  await page.getByLabel('Result', { exact: true }).selectOption('rejected');
  await expect(rows.filter({ hasText: 'Rejected' })).toHaveCount(1);
  await expect(rows.filter({ hasText: 'Restart pending' })).toHaveCount(0);
});

test('Configuration, Gateways and Activity have no accessibility violations', async ({ page }) => {
  await signedIn(page);
  for (const [path, heading] of [
    ['/configuration', 'Configuration'],
    ['/gateways', 'Gateways'],
    ['/activity', 'Activity'],
  ] as const) {
    await page.goto(path);
    await expect(page.getByRole('heading', { level: 1, name: heading })).toBeVisible();
    await expect(page.getByRole('status').filter({ hasText: /Loading/ })).toHaveCount(0);
    await expectNoAxeViolations(page);
  }
});
