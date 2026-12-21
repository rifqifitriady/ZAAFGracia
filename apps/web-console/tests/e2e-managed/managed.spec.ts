import AxeBuilder from '@axe-core/playwright';
import { expect, test as base, type Page } from '@playwright/test';

/** `test` that fails on any Content Security Policy violation the page reports. */
const test = base.extend<{ cspGate: void }>({
  cspGate: [
    async ({ page }, use) => {
      const violations: string[] = [];
      page.on('console', (message) => {
        if (/content security policy/i.test(message.text())) violations.push(message.text());
      });
      await use();
      expect(violations, 'Content Security Policy violations').toEqual([]);
    },
    { auto: true },
  ],
});

test.skip(process.env.ZAAF_E2E_MANAGED !== '1', 'needs the real stack (set ZAAF_E2E_MANAGED=1)');

const CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";

async function loginAs(subject: string | null) {
  const response = await fetch('http://127.0.0.1:8197/idp', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ login_as: subject }) });
  if (!response.ok) throw new Error(`stack control answered ${response.status}`);
}

async function signIn(page: Page, subject: string, path = '/') {
  await loginAs(subject);
  await page.goto(path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

test('a viewer signs in against the real control plane and reads sets, revisions and activity', async ({ page }) => {
  const served = await page.request.get('/');
  expect(served.headers()['content-security-policy']).toBe(CSP);

  await signIn(page, 'vera');
  await expect(page.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
  const row = page.getByRole('row', { name: /payments/ });
  await expect(row).toBeVisible();

  await page.getByRole('link', { name: 'payments' }).click();
  await expect(page.getByText('Your role: Viewer')).toBeVisible();

  await page.goto('/sets/payments/configuration/revisions');
  const revisions = page.getByRole('table', { name: 'Revisions, newest first' });
  await expect(revisions).toBeVisible();
  await expect(revisions.getByRole('row')).toHaveCount(3);
  await page.getByRole('link', { name: 'Open revision 2' }).click();
  await expect(page.getByRole('heading', { name: 'Revision 2' })).toBeVisible();

  await page.goto('/sets/payments/activity');
  const audit = page.getByRole('table', { name: 'Audit trail, newest first' });
  await expect(audit.getByText('Revision published').first()).toBeVisible();

  const results = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
  expect(results.violations).toEqual([]);
});

test('a user with no role anywhere is told so by the real control plane', async ({ page }) => {
  await signIn(page, 'nobody');
  await expect(page.getByText(/Your account has no access to any deployment set/)).toBeVisible();
});

test('the editor family stays disabled for an admin, and the account menu signs out', async ({ page }) => {
  await signIn(page, 'adm', '/sets/payments/');
  await expect(page.getByText('Your role: Admin')).toBeVisible();
  await expect(page.getByRole('link', { name: /API Routes/ })).toHaveAttribute('aria-disabled', 'true');
  await page.getByRole('button', { name: /adm/ }).first().click();
  await page.getByRole('menuitem', { name: 'Sign out' }).click();
  await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
});
