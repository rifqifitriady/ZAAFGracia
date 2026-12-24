import { expect, type Page } from '@playwright/test';
import { expectNoAxeViolations, signIn, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED !== '1', 'needs the real stack (set ZAAF_E2E_MANAGED=1)');
test.describe.configure({ mode: 'serial' });

const ROUTE_EDITOR = '/sets/payments/routes/echo-route/edit';
const draftStatus = (page: Page) => page.getByRole('status').filter({ hasText: 'Draft:' });

/** A call through the console server with the signed-in session of `page`, the way the console itself makes it. */
async function api(page: Page, method: 'GET' | 'POST' | 'PUT', path: string, options: { body?: unknown; headers?: Record<string, string> } = {}) {
  let headers: Record<string, string> = {};
  if (method !== 'GET') {
    const session = (await (await page.request.get('/api/auth/session')).json()) as { csrf_token: string };
    headers = { origin: new URL(page.url()).origin, 'x-zaaf-console': '1', 'x-csrf-token': session.csrf_token, 'content-type': 'application/json' };
  }
  const response = await page.request.fetch(path, {
    method,
    headers: { ...headers, ...options.headers },
    data: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  const text = await response.text();
  if (text !== '' && !text.trimStart().startsWith('{')) throw new Error(`${method} ${path} answered ${response.status()} with something that is not JSON: ${text.slice(0, 120)}`);
  return { status: response.status(), body: text === '' ? null : (JSON.parse(text) as Record<string, unknown>) };
}

const setId = async (page: Page, name: string) => {
  const list = await api(page, 'GET', '/api/managed/sets');
  return (list.body!.items as { id: string; name: string }[]).find((item) => item.name === name)?.id;
};

test('an editor edits, the real gatewayd validates, a publisher publishes generation 3', async ({ page, browser }) => {
  // The editor changes a host and the autosave stores it as draft version 3.
  await signIn(page, 'ed', ROUTE_EDITOR);
  await page.getByLabel('Hostnames', { exact: true }).fill('real-stack.example');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
  const publishAsEditor = page.getByRole('button', { name: 'Publish' }).first();
  await expect(publishAsEditor).toHaveAttribute('aria-disabled', 'true');
  await expect(publishAsEditor).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');

  // The publisher reads the same draft from the control plane, validates it with the real gatewayd and publishes it.
  const other = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const publisher = await other.newPage();
  await signIn(publisher, 'pub', '/sets/payments/configuration/review');
  const routes = publisher.getByRole('region', { name: 'Routes' });
  await expect(routes.getByText('/spec/routes/0/hostnames/0')).toBeVisible();
  await expect(routes.getByText('"real-stack.example"')).toBeVisible();
  await publisher.getByRole('button', { name: 'Validate' }).first().click();
  await expect(publisher.getByText('Valid', { exact: true })).toBeVisible();
  await expectNoAxeViolations(publisher);
  await publisher.getByRole('button', { name: 'Publish this draft' }).click();
  const dialog = publisher.getByRole('alertdialog', { name: 'Publish generation 3' });
  await expect(dialog.getByText('No canary node is registered: this goes to every node at once.')).toBeVisible();
  await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
  await expect(publisher.getByRole('heading', { name: 'Published as generation 3' })).toBeVisible();
  // The control plane answered a publish to a set with no node as an immediate rollout, and the result card says so.
  await expect(publisher.getByText(/immediate rollout, 0 canary nodes/)).toBeVisible();
  await expect(publisher.getByRole('link', { name: 'View the rollout' })).toBeVisible();

  // Generation 3 exists and the draft now equals it: the review says there is nothing to publish.
  await publisher.goto('/sets/payments/configuration/revisions');
  await expect(publisher.getByRole('link', { name: 'Open revision 3' })).toBeVisible();
  await publisher.goto('/sets/payments/configuration/review');
  await expect(publisher.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
  await expect(publisher.getByText('The draft equals generation 3. There is nothing to publish.')).toBeVisible();
  await publisher.goto('/sets/payments/activity');
  await expect(publisher.getByRole('table', { name: 'Audit trail, newest first' }).getByText('Revision published').first()).toBeVisible();
  await other.close();
});

test('the control plane refuses a publish of a draft that equals the current revision (409 no_changes)', async ({ page }) => {
  // State on entry: the draft equals generation 3 (the test before published it).
  await signIn(page, 'pub', '/sets/payments/');
  const id = (await setId(page, 'payments'))!;
  const draft = await api(page, 'GET', `/api/managed/sets/${id}/draft`);
  expect(draft.status).toBe(200);
  const version = draft.body!.version as number;
  const checked = await api(page, 'POST', `/api/managed/sets/${id}/draft/validate`, { body: {}, headers: { 'if-match': `"${version}"` } });
  expect(checked.status).toBe(200);
  expect(checked.body!.valid).toBe(true);
  const refused = await api(page, 'POST', `/api/managed/sets/${id}/publish`, { body: { draft_version: version }, headers: { 'if-match': '"3"' } });
  expect(refused.status).toBe(409);
  expect(refused.body!.code).toBe('no_changes');
  // Nothing was created: generation 3 is still the newest.
  const revisions = await api(page, 'GET', `/api/managed/sets/${id}/revisions`);
  expect((revisions.body!.items as { generation: number }[]).map((item) => item.generation)).toEqual([3, 2, 1]);
});

test('the real validator refuses a path with a query, names the pointer, and publishing waits', async ({ page }) => {
  await signIn(page, 'pub', ROUTE_EDITOR);
  await page.getByLabel('Path', { exact: true }).fill('/api?debug');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
  await page.getByRole('button', { name: 'Publish' }).first().click();
  await expect(page.getByRole('button', { name: 'Refresh the review' })).toBeVisible();
  await page.getByRole('button', { name: 'Validate' }).first().click();
  const review = page.getByRole('tabpanel', { name: 'Review & publish' });
  await expect(review.getByText('1 error', { exact: true })).toBeVisible();
  // The finding is the one that names the pointer and is not a change line of the diff.
  const finding = review.getByRole('listitem').filter({ hasText: '/spec/routes/0/matches/0/path/value' }).filter({ hasNotText: 'Before:' });
  await expect(finding).toBeVisible();
  const publish = page.getByRole('button', { name: 'Publish this draft' });
  await expect(publish).toHaveAttribute('aria-disabled', 'true');
  await expect(publish).toHaveAccessibleDescription('The control plane found 1 error in this draft. Fix it first.');
  await expectNoAxeViolations(page);
  // Put the draft back so the tests after this one start from a valid draft.
  await page.goto(ROUTE_EDITOR);
  await page.getByLabel('Path', { exact: true }).fill('/api');
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
});

test('two tabs of the same editor: the second save gets the conflict banner from the real control plane', async ({ browser }) => {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  const first = await context.newPage();
  const second = await context.newPage();
  await signIn(first, 'ed', ROUTE_EDITOR);
  await second.goto(ROUTE_EDITOR);
  await expect(second.getByLabel('Hostnames', { exact: true })).toBeVisible();
  await first.getByLabel('Hostnames', { exact: true }).fill('first-tab.example');
  await first.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(first)).toContainText('Saved');
  await second.getByLabel('Hostnames', { exact: true }).fill('second-tab.example');
  await second.getByRole('button', { name: 'Save to draft' }).click();
  const banner = second.getByRole('alert').filter({ hasText: 'This draft was changed in another tab or window.' });
  await expect(banner).toBeVisible();
  await expectNoAxeViolations(second);
  await banner.getByRole('button', { name: 'Keep my changes and overwrite' }).click();
  await expect(draftStatus(second)).toContainText('Saved');
  await context.close();
});

test('a revision is published while the review is open: the real control plane answers 412 and publishes nothing', async ({ page }) => {
  // State on entry: the draft is the second tab's host, saved over generation 3.
  await signIn(page, 'pub', '/sets/payments/configuration/review');
  await expect(page.getByRole('region', { name: 'Routes' }).getByText('"second-tab.example"')).toBeVisible();
  await page.getByRole('button', { name: 'Validate' }).first().click();
  await expect(page.getByText('Valid', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Publish this draft' }).click();
  const dialog = page.getByRole('alertdialog', { name: 'Publish generation 4' });
  // The dialog reads the review again when it opens; the rival publish must come after that read, or the dialog would already say the generation moved.
  await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeEnabled();
  // Somebody else publishes the same draft as generation 4 before this person confirms.
  const id = (await setId(page, 'payments'))!;
  const draft = await api(page, 'GET', `/api/managed/sets/${id}/draft`);
  const other = await api(page, 'POST', `/api/managed/sets/${id}/publish`, { body: { draft_version: draft.body!.version }, headers: { 'if-match': '"3"' } });
  expect(other.status).toBe(201);
  await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
  await expect(dialog.getByText('A new revision was published since you opened this page. Review your draft against it, then publish again.')).toBeVisible();
  await expectNoAxeViolations(page);
  const revisions = await api(page, 'GET', `/api/managed/sets/${id}/revisions`);
  expect((revisions.body!.items as { generation: number }[]).map((item) => item.generation)).toEqual([4, 3, 2, 1]);
});

test('roles: a viewer reads why an editor link is closed, and only a global admin creates a deployment set', async ({ page }) => {
  await signIn(page, 'vera', '/sets/payments/routes');
  await expect(page.locator('#main').getByText('Requires editor role. Your role on this set: viewer.')).toBeVisible();
  await expect(page.getByText('Page not found.')).toHaveCount(0);

  await signIn(page, 'adm', '/');
  const disabled = page.getByRole('button', { name: 'New deployment set' });
  await expect(disabled).toHaveAttribute('aria-disabled', 'true');
  await expect(disabled).toHaveAccessibleDescription('Requires the global admin role.');

  await signIn(page, 'root', '/');
  await page.getByRole('button', { name: 'New deployment set' }).click();
  const dialog = page.getByRole('alertdialog', { name: 'New deployment set' });
  await dialog.getByRole('textbox', { name: 'Name' }).fill('payments');
  await dialog.getByRole('button', { name: 'Create' }).click();
  await expect(dialog.getByRole('alert')).toContainText('A deployment set with that name already exists.');
  await dialog.getByRole('textbox', { name: 'Name' }).fill('edge-eu');
  await dialog.getByRole('button', { name: 'Create' }).click();
  await expect(page).toHaveURL(/\/sets\/edge-eu\/$/);
  await expect(page.getByRole('heading', { name: 'This deployment set has no draft yet' })).toBeVisible();
  await expectNoAxeViolations(page);
});

test('a set the person has no role on: the control plane answers 403, and the console says there is no such set for them', async ({ page }) => {
  // State on entry: edge-eu exists (created above) and no group is mapped to it.
  await signIn(page, 'root', '/');
  const id = (await setId(page, 'edge-eu'))!;
  for (const user of ['vera', 'ed', 'adm']) {
    await signIn(page, user, '/');
    await expect(page.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
    await expect(page.getByRole('row', { name: /payments/ })).toBeVisible();
    await expect(page.getByRole('row', { name: /edge-eu/ })).toHaveCount(0);
    // The set exists, so the real control plane refuses with 403 and names the role it needed; it does not pretend the set is unknown.
    const direct = await api(page, 'GET', `/api/managed/sets/${id}`);
    expect(direct.status).toBe(403);
    expect(direct.body).toMatchObject({ code: 'forbidden', required_role: 'viewer' });
    // The console finds no such set in the person's own list and says so, without showing a blank page.
    await page.goto('/sets/edge-eu/');
    await expect(page.getByRole('heading', { name: 'Deployment set not found' })).toBeVisible();
    await expect(page.getByText('There is no deployment set named "edge-eu" that you can see.')).toBeVisible();
    await expectNoAxeViolations(page);
  }
});

test('the real control plane refuses a write by a viewer with 403 and the role that was needed', async ({ page }) => {
  await signIn(page, 'vera', '/sets/payments/');
  const id = (await setId(page, 'payments'))!;
  // Even reading the draft needs the editor role: a viewer reads revisions, not the draft.
  const draft = await api(page, 'GET', `/api/managed/sets/${id}/draft`);
  expect(draft.status).toBe(403);
  expect(draft.body).toMatchObject({ code: 'forbidden', required_role: 'editor' });
  const put = await api(page, 'PUT', `/api/managed/sets/${id}/draft`, { body: { document: {} }, headers: { 'if-match': '"1"' } });
  expect(put.status).toBe(403);
  expect(put.body).toMatchObject({ code: 'forbidden', required_role: 'editor' });
  const publish = await api(page, 'POST', `/api/managed/sets/${id}/publish`, { body: { draft_version: 1 }, headers: { 'if-match': '"4"' } });
  expect(publish.status).toBe(403);
  expect(publish.body).toMatchObject({ code: 'forbidden', required_role: 'publisher' });
});

test('the name rule of the new-set dialog is the one the control plane applies', async ({ page }) => {
  await signIn(page, 'root', '/');
  const accepted = 'a'.repeat(63);
  const refused = ['Edge', '-edge', 'edge_eu', 'a'.repeat(64), 'edge eu'];
  // The control plane refuses each of them on its own as well.
  for (const name of refused) {
    const answer = await api(page, 'POST', '/api/managed/sets', { body: { name } });
    expect(answer.status, `the control plane answer for "${name}"`).toBe(422);
    expect(answer.body!.code).toBe('request_invalid');
  }
  await page.getByRole('button', { name: 'New deployment set' }).click();
  const dialog = page.getByRole('alertdialog', { name: 'New deployment set' });
  const field = dialog.getByRole('textbox', { name: 'Name' });
  for (const name of refused) {
    await field.fill(name);
    await expect(dialog.getByRole('button', { name: 'Create' })).toBeDisabled();
    await expect(field).toHaveAttribute('aria-invalid', 'true');
  }
  // The longest name both accept: the control plane creates it and the console opens it.
  await field.fill(accepted);
  await expect(dialog.getByRole('button', { name: 'Create' })).toBeEnabled();
  await dialog.getByRole('button', { name: 'Create' }).click();
  await expect(page).toHaveURL(new RegExp(`/sets/${accepted}/$`));
  await expect(page.getByRole('heading', { name: 'This deployment set has no draft yet' })).toBeVisible();
});
