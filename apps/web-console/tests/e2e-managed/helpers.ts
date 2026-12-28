import AxeBuilder from '@axe-core/playwright';
import { expect, test as base, type Page } from '@playwright/test';

/** `test` that fails on any Content Security Policy violation the page reports. */
export const test = base.extend<{ cspGate: void }>({
  cspGate: [
    async ({ page }, use) => {
      const violations: string[] = [];
      page.on('console', (message) => {
        if (/content security policy/i.test(message.text())) violations.push(message.text());
      });
      page.on('pageerror', (error) => violations.push(`Uncaught exception: ${error.message}`));
      await use();
      expect(violations, 'Content Security Policy violations or uncaught exceptions').toEqual([]);
    },
    { auto: true },
  ],
});

export const CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'";

export async function loginAs(subject: string | null) {
  const response = await fetch('http://127.0.0.1:8197/idp', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ login_as: subject }) });
  if (!response.ok) throw new Error(`stack control answered ${response.status}`);
}

/** Asks the stack-control server (POST /fleet, see scripts/managed-real-stack.py) to set up nodes, rollouts and scratch sets. */
export async function fleet(body: Record<string, unknown>): Promise<Record<string, unknown>> {
  const response = await fetch('http://127.0.0.1:8197/fleet', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`stack control /fleet answered ${response.status}: ${await response.text()}`);
  return (await response.json()) as Record<string, unknown>;
}

/** Signs in as `subject`; a test may call it for several users in a row, so it starts from a browser with no session. */
export async function signIn(page: Page, subject: string, path = '/') {
  await page.context().clearCookies();
  await loginAs(subject);
  await page.goto(path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

export async function expectNoAxeViolations(page: Page) {
  // A button that has just become enabled is still fading to its colour for a moment, and axe would measure the contrast halfway: wait for
  // every finite transition and animation to end first.
  await page.evaluate(() =>
    Promise.all(document.getAnimations().filter((animation) => animation.effect?.getComputedTiming().iterations !== Infinity).map((animation) => animation.finished.catch(() => undefined))),
  );
  const results = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa']).analyze();
  expect(results.violations).toEqual([]);
}
