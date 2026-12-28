import { expect } from '@playwright/test';
import { CSP, expectNoAxeViolations, signIn, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED !== '1', 'needs the real stack (set ZAAF_E2E_MANAGED=1)');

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

  await expectNoAxeViolations(page);
});

test('a user with no role anywhere is told so by the real control plane', async ({ page }) => {
  await signIn(page, 'nobody');
  await expect(page.getByText(/Your account has no access to any deployment set/)).toBeVisible();
});

test('the editors are open for an admin of the set, and the account menu signs out', async ({ page }) => {
  await signIn(page, 'adm', '/sets/payments/');
  await expect(page.getByText('Your role: Admin')).toBeVisible();
  await expect(page.getByRole('link', { name: /API Routes/ })).not.toHaveAttribute('aria-disabled', 'true');
  await page.getByRole('button', { name: /adm/ }).first().click();
  await page.getByRole('menuitem', { name: 'Sign out' }).click();
  await expect(page.getByRole('heading', { name: 'Sign in' })).toBeVisible();
});
