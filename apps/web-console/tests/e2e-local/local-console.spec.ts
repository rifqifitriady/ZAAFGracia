import AxeBuilder from '@axe-core/playwright';
import { expect, test, type Page } from '@playwright/test';
import { expectControlBorder, expectDraftBarClear } from '../e2e/layout';

const WCAG_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];
const NEW_PASSWORD = 'correct horse battery staple';

// One server state for the whole file: the first test replaces the default password.
test.describe.configure({ mode: 'serial' });

async function expectNoAxeViolations(page: Page) {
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

const validationStatus = (page: Page) =>
  page.getByRole('status').filter({ hasText: 'Rust compiler — static validation' });

test('first sign-in forces the default password to be changed', async ({ page }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeVisible();
  await expectNoAxeViolations(page);

  await signIn(page, 'not-the-password');
  await expect(page.getByRole('alert')).toContainText('Incorrect username or password.');
  await expect(page.getByLabel('Username', { exact: true })).toBeFocused();
  await expect(page.getByLabel('Username', { exact: true })).toHaveAttribute('aria-invalid', 'true');
  await expectNoAxeViolations(page);

  await signIn(page, 'admin123');
  await expect(page.getByRole('heading', { level: 1, name: 'Change the default password' })).toBeVisible();
  await expectNoAxeViolations(page);
  expect((await page.request.get('/api/console/draft')).status()).toBe(403);

  await page.getByLabel('Current password', { exact: true }).fill('admin123');
  await page.getByLabel('New password', { exact: true }).fill(NEW_PASSWORD);
  await page.getByLabel('Repeat the new password', { exact: true }).fill(NEW_PASSWORD);
  await page.getByRole('button', { name: 'Change password' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
  await expect(page.getByText('Local console · source: file · gateway not running')).toBeVisible();
  expect((await page.request.get('/api/console/draft')).status()).toBe(200);
});

test('validate shows a Rust error on the field, and fixing it validates clean', async ({ page }) => {
  await signedIn(page);
  await page.goto('/routes/echo-route/edit');
  const path = page.getByLabel('Path', { exact: true });
  await path.fill('/api?debug');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await page.getByRole('button', { name: 'Validate' }).click();

  await expect(validationStatus(page)).toContainText('1 error');
  await expect(page.getByRole('region', { name: 'Rust compiler — static validation results' })).toContainText(
    '/spec/routes/0/matches/0/path/value',
  );
  await page.getByRole('link', { name: 'Edit route' }).click();
  await expect(path).toHaveAttribute('aria-invalid', 'true');
  await expect(page.locator('#pathValue-issues')).toContainText('Rust compiler: path must not contain');

  await path.fill('/api');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await page.getByRole('button', { name: 'Validate' }).click();
  await expect(validationStatus(page)).toContainText('No errors');
});

test('at 1200 px the local draft bar keeps all three checks clear of the actions', async ({ page }) => {
  await page.setViewportSize({ width: 1200, height: 900 });
  await signedIn(page);
  await expectDraftBarClear(page);
  await page.getByRole('button', { name: 'Validate', exact: true }).click();
  await expect(validationStatus(page)).toContainText('No errors');
  await expectDraftBarClear(page);
});

test('the user menu shows who is signed in and offers Change password and Log out', async ({ page }) => {
  await signedIn(page);
  const account = page.getByRole('button', { name: /^Signed in as admin/ });
  await expect(account).toContainText('Administrator');
  await expectControlBorder(account);
  await account.click();
  await expect(page.getByRole('menuitem', { name: 'Change password' })).toBeVisible();
  await expect(page.getByRole('menuitem', { name: 'Log out' })).toBeVisible();
  await expectNoAxeViolations(page);
  await page.getByRole('menuitem', { name: 'Change password' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Change password' })).toBeVisible();
  await expectNoAxeViolations(page);
  await page.getByRole('button', { name: 'Cancel' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Overview' })).toBeVisible();
});

test('explain shows the route the draft selects without sending traffic', async ({ page }) => {
  await signedIn(page);
  await page.getByRole('button', { name: 'Explain', exact: true }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Explain a request' })).toBeVisible();
  await page.getByLabel('Path', { exact: true }).fill('/api/orders');
  await page.getByRole('button', { name: 'Explain request' }).click();
  const result = page.getByRole('region', { name: 'Result' });
  await expect(result.getByRole('link', { name: 'echo-route' })).toBeVisible();
  await expect(result).toContainText('ip-limit');
  await expect(result).toContainText('No traffic was sent.');
  await expectNoAxeViolations(page);
});

test('E1a: the Rust check refuses * with credentials and shows it on the field', async ({ page }) => {
  await signedIn(page);
  await page.goto('/policies/new/cors');
  await page.getByLabel('Policy ID', { exact: true }).fill('any-origin');
  await page.getByLabel('Origins', { exact: true }).fill('*');
  await page.getByLabel('Allow credentials', { exact: true }).check();
  // The console's own warning is shown at once but does not block saving; the Rust check decides.
  await expect(page.locator('#policy-allow_origins-issues')).toContainText('A wildcard origin cannot be used with credentials.');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByRole('heading', { level: 1, name: 'Policies' })).toBeVisible();
  await page.getByRole('button', { name: 'Validate' }).click();
  await expect(validationStatus(page)).toContainText('1 error');
  await expect(page.getByRole('region', { name: 'Rust compiler — static validation results' })).toContainText(
    '/spec/policies/1/allow_credentials',
  );

  // Follow the link: a reload would drop the in-memory validation result.
  await page.getByRole('link', { name: 'Edit any-origin' }).click();
  await expect(page.locator('#policy-allow_credentials-issues')).toContainText(
    'Rust compiler: credentials cannot be allowed for the * origin; list the origins',
  );
  await expectNoAxeViolations(page);

  await page.getByLabel('Allow credentials', { exact: true }).uncheck();
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await page.getByRole('button', { name: 'Validate' }).click();
  await expect(validationStatus(page)).toContainText('No errors');
});

test('two tabs editing the same draft get the conflict banner', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const first = await context.newPage();
  const second = await context.newPage();
  await signedIn(first);
  await second.goto('/routes/echo-route/edit');
  await expect(second.getByLabel('Hostnames', { exact: true })).toBeVisible();

  await first.goto('/routes/echo-route/edit');
  await first.getByLabel('Hostnames', { exact: true }).fill('first-tab.localhost');
  await first.getByRole('button', { name: 'Save to draft' }).click();
  await expect(first.getByRole('status').filter({ hasText: 'Draft:' })).toContainText('Saved');
  await expect(first.getByRole('status').filter({ hasText: 'Draft:' })).not.toContainText('Unsaved');

  await second.getByLabel('Hostnames', { exact: true }).fill('second-tab.localhost');
  await second.getByRole('button', { name: 'Save to draft' }).click();
  const banner = second.getByRole('alert').filter({ hasText: 'This draft was changed in another tab or window.' });
  await expect(banner).toBeVisible();
  await expect(banner.getByRole('button', { name: 'Keep my changes and overwrite' })).toBeVisible();
  await expectNoAxeViolations(second);

  await banner.getByRole('button', { name: 'Reload server draft' }).click();
  await expect(banner).toBeHidden();
  await expect(second.getByRole('main')).toBeFocused();
  await expect(second.getByText('first-tab.localhost').first()).toBeVisible();
  await context.close();
});

test('a session that ends mid-edit keeps the edit and saves it after signing in again', async ({ page, context }) => {
  await signedIn(page);
  await page.goto('/routes/echo-route/edit');
  await expect(page.getByLabel('Hostnames', { exact: true })).toBeVisible();
  await context.clearCookies();

  await page.getByLabel('Hostnames', { exact: true }).fill('kept.localhost');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(page.getByText('Your session ended. Sign in again; your unsaved changes are kept.')).toBeVisible();
  await expectNoAxeViolations(page);

  await page.getByLabel('Username', { exact: true }).fill('admin');
  await page.getByLabel('Password', { exact: true }).fill(NEW_PASSWORD);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Draft:' })).toContainText('Saved');
  const saved = await (await page.request.get('/api/console/draft')).json();
  expect(saved.draft.spec.routes[0].hostnames).toEqual(['kept.localhost']);
  await expect(page.getByText('kept.localhost').first()).toBeVisible();
});

test('E1b: explain shows the rewrite of a route with filters, and the Rust check accepts them', async ({ page }) => {
  await signedIn(page);
  await page.goto('/routes/echo-route/edit');
  const step = page.getByRole('group', { name: /Filters$/ });
  await step.getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }).check();
  await step.getByLabel('Path', { exact: true }).selectOption('prefix');
  await step.getByLabel('With', { exact: true }).fill('/orders');
  await step.getByLabel('Upstream host', { exact: true }).fill('orders.internal');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await page.getByRole('button', { name: 'Validate' }).click();
  await expect(validationStatus(page)).toContainText('No errors');

  await page.getByRole('button', { name: 'Explain', exact: true }).click();
  await page.getByLabel('Path', { exact: true }).fill('/api/items?id=7');
  await page.getByRole('button', { name: 'Explain request' }).click();
  const result = page.getByRole('region', { name: 'Result' });
  await expect(result).toContainText('/api/items?id=7 → /orders/items?id=7');
  await expect(result).toContainText('orders.internal');
  await expectNoAxeViolations(page);
});
