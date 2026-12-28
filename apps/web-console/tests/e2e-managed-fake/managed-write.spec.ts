import { expect, type Page } from '@playwright/test';
import { EXAMPLE_HOST, PAYMENTS, checkAccessible, checkPage, openNavigation, readExample, signIn, stack, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED_FAKE !== '1', 'needs the fake stack (set ZAAF_E2E_MANAGED_FAKE=1)');

const ROUTE_EDITOR = '/sets/payments/routes/echo-route/edit';
const draftStatus = (page: Page) => page.getByRole('status').filter({ hasText: 'Draft:' });

/** Types a new host over the first route and saves it into the draft (the autosave sends it to the control plane). */
async function editHost(page: Page, host: string) {
  await page.getByLabel('Hostnames', { exact: true }).fill(host);
  await page.getByRole('button', { name: 'Save to draft' }).click();
  await expect(draftStatus(page)).toContainText('Saved');
}

/** In-app navigation to the review, the way a publisher does it: the header button. */
async function openReview(page: Page) {
  await page.getByRole('button', { name: 'Publish' }).first().click();
  await expect(page).toHaveURL(/\/sets\/payments\/configuration\/review$/);
  await expect(page.getByRole('button', { name: 'Refresh the review' })).toBeVisible();
}

/**
 * Another machine draws the same text wider (other fonts, other metrics); wider letters stand in for that. The sheet is a
 * constructed one, because the Content-Security-Policy of the page refuses a style element added from outside.
 */
async function widerLetters(page: Page) {
  await page.evaluate(() => {
    const sheet = new CSSStyleSheet();
    sheet.replaceSync('* { letter-spacing: 0.05em !important; }');
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
  });
}

const writes = async (path: string) => (await stack.calls()).filter((call) => call.path.endsWith(path));

test.describe('publishing from the console', () => {
  test.beforeEach(async () => {
    await stack.scenario('editing');
  });

  test('edit a route, validate and publish with a canary node, and watch the fleet follow', async ({ page }, testInfo) => {
    // The wait for the fleet below can take 45 s: the default 60 s for the whole test is not enough for it and the steps before it.
    test.slow();
    // The standalone validator is a chunk of its own: loading it and running it under the policy (no eval) is part of what this proves.
    const chunks: { url: string; status: number }[] = [];
    page.on('response', (response) => {
      if (/\/assets\/nativeValidator-[^/]+\.js$/.test(response.url())) chunks.push({ url: response.url(), status: response.status() });
    });
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'new.example');
    await expect(page.getByRole('group', { name: 'Draft checks' }).getByRole('status').filter({ hasText: 'Schema check' })).toContainText('No structural issues');
    expect(chunks.length, 'the standalone validator chunk was fetched').toBeGreaterThan(0);
    expect(chunks.every((chunk) => chunk.status === 200)).toBe(true);
    // One save, with the version the page read (3); nothing is sent that nobody asked for.
    const saves = await writes('/draft');
    expect(saves.filter((call) => call.method === 'PUT')).toHaveLength(1);
    expect(saves.find((call) => call.method === 'PUT')?.if_match).toBe('"3"');

    await openReview(page);
    const routes = page.getByRole('region', { name: 'Routes' });
    await expect(routes.getByText('/spec/routes/0/hostnames/0')).toBeVisible();
    await expect(routes.getByText(`"${EXAMPLE_HOST}"`)).toBeVisible();
    await expect(routes.getByText('"new.example"')).toBeVisible();
    await expect(page.getByText('Not validated for the running gateway')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await checkPage(page, 'review-valid', testInfo);

    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await expect(dialog.getByText(/1 canary node gets it first/)).toBeVisible();
    await checkAccessible(page);
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();

    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    // The review and the button that was pressed are gone: focus is on the heading of the result, where a screen reader starts reading.
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeFocused();
    await expect(page.getByText('Configuration sent. Waiting for gateway confirmation.')).toBeVisible();
    // The control plane wants generation 6 on the canary node, which still runs 5: the page says the gate is closed and does not say any node runs 6.
    await expect(page.getByText('Canary gate closed')).toBeVisible();
    await expect(page.getByText('Waiting for 1 canary node to be connected and on generation 6.')).toBeVisible();
    await expect(page.getByText('Some gateways are still using the previous revision.')).toBeVisible();
    await expect(page.getByText('(reported by the nodes)')).toHaveCount(0);
    await checkPage(page, 'publish-result', testInfo);
    for (let step = 0; step < 3; step += 1) await stack.scenario('advance');
    // The fleet is read every 10 s with a 10 s deadline; one read that overruns on a slow machine backs the next off to 20 s, so two clean reads can take 30 s.
    await expect(page.getByText('Active on 2 of 2 nodes (reported by the nodes).')).toBeVisible({ timeout: 45_000 });

    // One publish call, with the generation the page reviewed (5) and the draft version it saved (4).
    const publishes = await writes('/publish');
    expect(publishes).toHaveLength(1);
    expect(publishes[0]).toMatchObject({ if_match: '"5"', draft_version: 4, status: 201 });
  });

  test('the publish dialog gives focus back to its button, and scrolls when the screen is too short for it', async ({ page }, testInfo) => {
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'focus.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    const trigger = page.getByRole('button', { name: 'Publish this draft' });
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    // Cancel, then Escape: both return to the button that opened the dialog.
    await trigger.click();
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeEnabled();
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(dialog).toHaveCount(0);
    await expect(trigger).toBeFocused();
    await trigger.click();
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeEnabled();
    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await expect(trigger).toBeFocused();

    // A screen as short as a phone on its side, or text at 200%: the dialog scrolls inside the overlay and every button can be reached.
    const width = page.viewportSize()!.width;
    await page.setViewportSize({ width, height: 320 });
    await trigger.click();
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeEnabled();
    const metrics = await dialog.evaluate((element) => ({
      client: element.clientHeight,
      scroll: element.scrollHeight,
      overflowY: getComputedStyle(element).overflowY,
      top: element.getBoundingClientRect().top,
      bottom: element.getBoundingClientRect().bottom,
    }));
    expect(metrics.overflowY).toBe('auto');
    expect(metrics.scroll, 'the dialog is taller than this screen, so it has to scroll').toBeGreaterThan(metrics.client);
    expect(metrics.top).toBeGreaterThanOrEqual(0);
    expect(metrics.bottom).toBeLessThanOrEqual(320);
    await dialog.getByRole('button', { name: 'Publish', exact: true }).scrollIntoViewIfNeeded();
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeInViewport({ ratio: 1 });
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeInViewport({ ratio: 1 });
    await checkPage(page, 'publish-dialog-short-screen', testInfo);
    await dialog.getByRole('button', { name: 'Cancel' }).click();
    await expect(trigger).toBeFocused();
  });

  test('a draft the validator refuses shows why and cannot be published', async ({ page }, testInfo) => {
    const document = readExample();
    document.spec.routes[0]!.id = 'bad-route';
    await stack.state({ drafts: { [PAYMENTS]: { version: 3, document, updated_by: 'ed-editor', updated_at: '2026-12-16T11:00:00Z' } } });
    await signIn(page, 'pub', '/sets/payments/configuration/review');
    await page.getByRole('button', { name: 'Validate' }).first().click();
    const review = page.getByRole('tabpanel', { name: 'Review & publish' });
    await expect(review.getByText('1 error', { exact: true })).toBeVisible();
    await expect(review.getByText('ROUTE_INVALID')).toBeVisible();
    const publish = page.getByRole('button', { name: 'Publish this draft' });
    await expect(publish).toHaveAttribute('aria-disabled', 'true');
    await expect(publish).toHaveAccessibleDescription('The control plane found 1 error in this draft. Fix it first.');
    await checkPage(page, 'review-invalid', testInfo);
    expect(await writes('/publish')).toHaveLength(0);
  });

  test('somebody else saves the draft: the conflict banner offers both ways out and nothing is lost silently', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'the conflict banner is the local console banner; one width is enough');
    await signIn(page, 'ed', ROUTE_EDITOR);
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue(EXAMPLE_HOST);
    await stack.scenario('other_saves');
    await page.getByLabel('Hostnames', { exact: true }).fill('mine.example');
    await page.getByRole('button', { name: 'Save to draft' }).click();
    const banner = page.getByRole('alert').filter({ hasText: 'This draft was changed in another tab or window.' });
    await expect(banner).toBeVisible();
    await checkAccessible(page);
    await banner.getByRole('button', { name: 'Keep my changes and overwrite' }).click();
    await expect(draftStatus(page)).toContainText('Saved');
    const puts = (await writes('/draft')).filter((call) => call.method === 'PUT');
    expect(puts.map((call) => [call.if_match, call.status])).toEqual([['"3"', 412], ['"4"', 200]]);
  });

  test('somebody else publishes while the review is open: publishing waits until the review is read again', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'mine.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.scenario('other_publishes');
    const publish = page.getByRole('button', { name: 'Publish this draft' });
    await expect(page.getByText('A newer revision (generation 6) exists.')).toBeVisible({ timeout: 25_000 });
    await expect(publish).toHaveAttribute('aria-disabled', 'true');
    await checkAccessible(page);
    await page.getByRole('button', { name: 'Refresh the review' }).click();
    await expect(publish).not.toHaveAttribute('aria-disabled', 'true');
    await publish.click();
    await page.getByRole('alertdialog', { name: 'Publish generation 7' }).getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Published as generation 7' })).toBeVisible();
  });

  test('the answer to a publish is lost and the revision exists: the console finds it and never publishes twice', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'the unknown outcome takes a few seconds; one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'lost-answer.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.faults([{ match: 'POST publish', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    // The first read of the revisions finds it at once, so the result card says the answer was lost and the revision exists.
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible({ timeout: 25_000 });
    await expect(page.getByText('The control plane did not answer, but the revision was created. Published as generation 6.')).toBeVisible();
    expect(await writes('/publish')).toHaveLength(1);
  });

  test('the answer is lost and nothing was created: the console says so, and offers no retry', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'nothing-created.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.faults([{ match: 'POST publish', mode: 'drop_uncommitted' }]);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    // Two reads of the revisions, three seconds apart, settle it; meanwhile the dialog says what it is doing.
    await expect(dialog.getByText('The control plane did not answer. Checking whether the revision was created…')).toBeVisible();
    await expect(dialog.getByText(/No new generation has appeared yet/)).toBeVisible({ timeout: 25_000 });
    await expect(dialog.getByRole('button', { name: 'Try again' })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: /Published as generation/ })).toHaveCount(0);
    expect(await writes('/publish')).toHaveLength(1);
    await checkAccessible(page);
  });

  test('a refused publish publishes nothing, and Try again is a new request', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'busy.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.faults([{ match: 'POST publish', mode: 'reject', status: 503, body: { code: 'set_busy' } }]);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog.getByText('Nothing was published. The control plane was busy; try again in a moment.')).toBeVisible();
    await dialog.getByRole('button', { name: 'Try again' }).click();
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    expect((await writes('/publish')).map((call) => call.status)).toEqual([503, 201]);
  });

  test('a 5xx on publish is an unknown outcome: the problem text, the check of the revisions, and no way to send it again', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'the check takes a few seconds; one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'five-hundred.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await stack.faults([{ match: 'POST publish', mode: 'reject', status: 500, body: { code: 'internal' } }]);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog.getByText(/No new generation has appeared yet/)).toBeVisible({ timeout: 25_000 });
    await expect(dialog.getByText(/did not give a clear answer to the publish request/)).toBeVisible();
    await expect(dialog.getByText('internal').first()).toBeVisible();
    // The control plane may have written before it failed, so the page never offers to send the publish again.
    await expect(dialog.getByRole('button', { name: /try again|retry|publish again/i })).toHaveCount(0);
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toHaveCount(0);
    await checkAccessible(page);
    expect(await writes('/publish')).toHaveLength(1);
  });

  test('the answer is lost and the revisions cannot be read either: the console says it cannot tell, and points to the revisions', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'cannot-tell.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeEnabled();
    // The write is applied and its answer dropped, and the list of revisions is unreadable: nothing can settle it.
    await stack.faults([{ match: 'POST publish', mode: 'drop' }]);
    await stack.state({ path_faults: { revisions: { status: 502, body: { code: 'internal' } } } });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog.getByText(/could not find out whether the revision was created/)).toBeVisible({ timeout: 25_000 });
    await expect(dialog.getByRole('link', { name: 'Open the revisions' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: /try again|retry|publish again/i })).toHaveCount(0);
    await expect(page.getByRole('heading', { name: /Published as generation/ })).toHaveCount(0);
    await checkAccessible(page);
    expect(await writes('/publish')).toHaveLength(1);
  });

  test('the control plane has not reported the new generation yet: the result says it is waiting, and shows no fleet', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'waiting.example');
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeEnabled();
    await stack.state({ path_faults: { nodes: { status: 500, body: { code: 'internal' } } } });
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    await expect(page.getByText('Waiting for the control plane to report generation 6.')).toBeVisible();
    await expect(page.getByText('(reported by the nodes)')).toHaveCount(0);
    await expect(page.getByText('Canary gate closed')).toHaveCount(0);
    await checkAccessible(page);
  });

  test('the review masks a secret in the changes and has no way to show it', async ({ page }, testInfo) => {
    const document = readExample();
    Object.assign(document.spec.routes[0]!, { api_key: 'do-not-show' });
    await stack.state({ drafts: { [PAYMENTS]: { version: 3, document, updated_by: 'ed-editor', updated_at: '2026-12-16T11:00:00Z' } } });
    await signIn(page, 'pub', '/sets/payments/configuration/review');
    const routes = page.getByRole('region', { name: 'Routes' });
    await expect(routes.getByText('/spec/routes/0/api_key')).toBeVisible();
    await expect(routes.getByText('••• masked').first()).toBeVisible();
    await expect(page.getByText('do-not-show')).toHaveCount(0);
    await expect(page.getByRole('button', { name: /reveal|show secret/i })).toHaveCount(0);
    await checkPage(page, 'review-masked', testInfo);
  });

  test('a revision becomes the draft, and the comparison shows what differs', async ({ page }, testInfo) => {
    await signIn(page, 'ed', '/sets/payments/configuration/revisions/4');
    await page.getByRole('button', { name: 'Compare with the draft' }).click();
    await expect(page.getByRole('region', { name: 'Routes' }).getByText('"older.example"')).toBeVisible();
    await checkPage(page, 'revision-compare', testInfo);
    await page.getByRole('button', { name: 'Use as draft: generation 4' }).click();
    const replace = page.getByRole('alertdialog');
    await expect(replace.getByRole('button', { name: 'Replace the draft' })).toBeVisible();
    await checkPage(page, 'revision-use-as-draft-dialog', testInfo);
    await replace.getByRole('button', { name: 'Replace the draft' }).click();
    await expect(page.getByText('The draft now holds the content of generation 4 and is saved.')).toBeVisible({ timeout: 10_000 });
    const puts = (await writes('/draft')).filter((call) => call.method === 'PUT');
    expect(puts).toHaveLength(1);
    expect(puts[0]).toMatchObject({ if_match: '"3"', status: 200 });
  });
});

test.describe('unsaved edits and the session', () => {
  test.beforeEach(async () => {
    await stack.scenario('editing');
  });

  test('an edit that could not be saved because the session ended is offered back after signing in', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'the redirect is the same at every width; one is enough');
    await signIn(page, 'ed', ROUTE_EDITOR);
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue(EXAMPLE_HOST);
    await stack.idp({ fail_refresh: true });
    await stack.faults([{ match: 'PUT draft', mode: 'reject', status: 401, body: { code: 'invalid_token' } }]);
    await page.getByLabel('Hostnames', { exact: true }).fill('restored.example');
    await page.getByRole('button', { name: 'Save to draft' }).click();
    await expect(page.getByRole('heading', { name: 'Your session ended' })).toBeVisible();
    await expect(page.getByText('Your unsaved edits are kept in this browser tab.', { exact: false })).toBeVisible();
    await checkPage(page, 'session-ended-unsaved', testInfo);

    await stack.reset();
    await stack.scenario('editing');
    await stack.idp({ login_as: 'ed' });
    await page.getByRole('link', { name: 'Sign in again' }).click();
    await expect(page.getByRole('heading', { name: 'You have unsaved edits from before you signed out' })).toBeVisible();
    await checkPage(page, 'held-draft-prompt', testInfo);
    await page.getByRole('button', { name: 'Restore my edits' }).click();
    // Saving the route leaves the form for the route's page; the restored host is there, and in the saved draft.
    await expect(page.getByRole('main').getByText('restored.example').first()).toBeVisible();
    await expect(draftStatus(page)).toContainText('Saved');
    const puts = (await writes('/draft')).filter((call) => call.method === 'PUT');
    expect(puts.at(-1)).toMatchObject({ if_match: '"3"', status: 200 });
    // The control plane holds the restored document: a fresh read of the page shows it.
    await page.reload();
    await expect(page.getByRole('main').getByText('restored.example').first()).toBeVisible();
  });

  test('Discard drops them for good', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await signIn(page, 'ed', ROUTE_EDITOR);
    await expect(page.getByLabel('Hostnames', { exact: true })).toHaveValue(EXAMPLE_HOST);
    await stack.idp({ fail_refresh: true });
    await stack.faults([{ match: 'PUT draft', mode: 'reject', status: 401, body: { code: 'invalid_token' } }]);
    await page.getByLabel('Hostnames', { exact: true }).fill('dropped.example');
    await page.getByRole('button', { name: 'Save to draft' }).click();
    await expect(page.getByRole('heading', { name: 'Your session ended' })).toBeVisible();
    await stack.reset();
    await stack.scenario('editing');
    await stack.idp({ login_as: 'ed' });
    await page.getByRole('link', { name: 'Sign in again' }).click();
    await page.getByRole('button', { name: 'Discard them' }).click();
    await expect(page.getByRole('main').getByText(EXAMPLE_HOST).first()).toBeVisible();
    await expect(page.getByText('dropped.example')).toHaveCount(0);
    expect(await page.evaluate(() => sessionStorage.length)).toBe(0);
  });
});

test.describe('roles', () => {
  test.beforeEach(async () => {
    await stack.scenario('editing');
  });

  test('an editor edits and cannot publish; the button says which role it needs', async ({ page }, testInfo) => {
    await signIn(page, 'ed', '/sets/payments/');
    await openNavigation(page);
    const routes = page.getByRole('link', { name: /API Routes/ });
    await expect(routes).not.toHaveAttribute('aria-disabled', 'true');
    const publish = page.getByRole('button', { name: 'Publish' }).first();
    await expect(publish).toHaveAttribute('aria-disabled', 'true');
    await expect(publish).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');
    await checkPage(page, 'role-editor-enabled', testInfo);
  });

  test('a publisher edits and publishes', async ({ page }, testInfo) => {
    await signIn(page, 'pub', '/sets/payments/');
    await openNavigation(page);
    await expect(page.getByRole('link', { name: /API Routes/ })).not.toHaveAttribute('aria-disabled', 'true');
    await expect(page.getByRole('button', { name: 'Publish' }).first()).not.toHaveAttribute('aria-disabled', 'true');
    await checkPage(page, 'role-publisher-enabled', testInfo);
  });

  test('a viewer who follows an editor link reads why, not "Page not found"', async ({ page }, testInfo) => {
    await signIn(page, 'vera', '/sets/payments/routes');
    await expect(page.getByRole('heading', { name: 'You cannot edit this deployment set' })).toBeVisible();
    await expect(page.locator('#main').getByText('Requires editor role. Your role on this set: viewer.')).toBeVisible();
    await expect(page.getByText('Page not found.')).toHaveCount(0);
    await checkPage(page, 'editor-link-as-viewer', testInfo);
  });

  test('a viewer still sees the overview and the traffic map, drawn from the current revision', async ({ page }) => {
    await signIn(page, 'vera', '/sets/payments/traffic');
    await expect(page.getByText('From the current revision')).toBeVisible();
    await expect(page.getByText('The managed console draws the configuration only. Live traffic is not shown.')).toBeVisible();
    await checkAccessible(page);
  });

  test('a global admin creates a deployment set and lands in it', async ({ page }, testInfo) => {
    await signIn(page, 'adm', '/');
    await page.getByRole('button', { name: 'New deployment set' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'New deployment set' });
    await dialog.getByRole('textbox', { name: 'Name' }).fill('Bad Name');
    await expect(dialog.getByRole('button', { name: 'Create' })).toBeDisabled();
    await dialog.getByRole('textbox', { name: 'Name' }).fill('payments');
    await dialog.getByRole('button', { name: 'Create' }).click();
    await expect(dialog.getByRole('alert')).toContainText('A deployment set with that name already exists.');
    await checkPage(page, 'new-set-taken', testInfo);
    await dialog.getByRole('textbox', { name: 'Name' }).fill('edge-eu');
    await dialog.getByRole('button', { name: 'Create' }).click();
    await expect(page).toHaveURL(/\/sets\/edge-eu\/$/);
    await expect(page.getByRole('heading', { name: 'This deployment set has no draft yet' })).toBeVisible();
    await checkPage(page, 'new-set-empty-draft', testInfo);
  });

  test('an editor sees the new-set button disabled with the role it needs', async ({ page }) => {
    await signIn(page, 'ed', '/');
    const button = page.getByRole('button', { name: 'New deployment set' });
    await expect(button).toHaveAttribute('aria-disabled', 'true');
    await expect(button).toHaveAccessibleDescription('Requires the global admin role.');
  });
});

test.describe('the browser validator and the first reads', () => {
  test.beforeEach(async () => {
    await stack.scenario('editing');
  });

  test('the standalone validator runs in the page under the policy: a draft with a wrong type shows a structural issue', async ({ page }, testInfo) => {
    const document = readExample();
    (document.spec as unknown as { timeouts: Record<string, unknown> }).timeouts.connect_ms = 'soon';
    await stack.state({ drafts: { [PAYMENTS]: { version: 3, document, updated_by: 'ed-editor', updated_at: '2026-12-16T11:00:00Z' } } });
    await signIn(page, 'ed', '/sets/payments/');
    const schemaCheck = page.getByRole('group', { name: 'Draft checks' }).getByRole('status').filter({ hasText: 'Schema check' });
    await expect(schemaCheck).toContainText('1 structural issue');
    await checkPage(page, 'schema-check-issue', testInfo);
  });

  test('a viewer whose first read fails sees the problem and Try again on the overview and the traffic map, and the read is tried again by itself', async ({ page }, testInfo) => {
    await stack.state({ path_faults: { 'revisions/5': { status: 502, body: { code: 'internal' } } } });
    await signIn(page, 'vera', '/sets/payments/');
    const main = page.locator('#main');
    await expect(main.getByText('The current revision could not be read.')).toBeVisible();
    await expect(main.getByRole('button', { name: 'Try again' })).toBeVisible();
    await checkPage(page, 'viewer-read-failed-overview', testInfo);
    await openNavigation(page);
    await page.getByRole('link', { name: 'Traffic map' }).click();
    await expect(page).toHaveURL(/\/sets\/payments\/traffic$/);
    await expect(main.getByText('The current revision could not be read.')).toBeVisible();
    await expect(main.getByRole('button', { name: 'Try again' })).toBeVisible();
    await checkPage(page, 'viewer-read-failed-traffic', testInfo);
    // Nobody presses anything: the console reads again after a few seconds and draws the configuration.
    await stack.state({ path_faults: {} });
    await expect(main.getByText('The current revision could not be read.')).toHaveCount(0, { timeout: 45_000 });
    await expect(main.getByText('From the current revision')).toBeVisible();
  });

  test('Try again reads the revision at once', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width is enough');
    await stack.state({ path_faults: { 'revisions/5': { status: 502, body: { code: 'internal' } } } });
    await signIn(page, 'vera', '/sets/payments/traffic');
    const main = page.locator('#main');
    await expect(main.getByRole('button', { name: 'Try again' })).toBeVisible();
    await stack.state({ path_faults: {} });
    await main.getByRole('button', { name: 'Try again' }).click();
    await expect(main.getByText('From the current revision')).toBeVisible({ timeout: 4_000 });
  });

  test('an editor whose saved draft cannot be opened keeps the shell and can still open the revisions and the rollouts', async ({ page }, testInfo) => {
    await stack.state({ drafts: { [PAYMENTS]: { version: 3, document: { apiVersion: 'gateway.example.org/v1alpha1', kind: 'GatewayConfig', spec: 'not an object' }, updated_by: 'ed-editor', updated_at: '2026-12-16T11:00:00Z' } } });
    await signIn(page, 'ed', '/sets/payments/');
    await expect(page.getByRole('heading', { name: 'The saved draft cannot be opened' })).toBeVisible();
    await expect(page.getByRole('banner')).toBeVisible();
    await checkPage(page, 'unopenable-draft', testInfo);
    await openNavigation(page);
    await page.getByRole('link', { name: 'Configuration' }).click();
    await page.getByRole('tab', { name: 'Revisions' }).click();
    await expect(page.getByRole('table', { name: 'Revisions, newest first' })).toBeVisible();
    await page.getByRole('tab', { name: 'Rollouts' }).click();
    await expect(page.getByRole('table', { name: 'Rollouts, newest first' })).toBeVisible();
    await checkAccessible(page);
  });

  test('the review, the publish dialog, the result and the comparison stay inside a 360 px screen with wider letters', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w390', 'the narrowest project is enough for this check');
    await page.setViewportSize({ width: 360, height: 740 });
    await signIn(page, 'pub', ROUTE_EDITOR);
    await editHost(page, 'narrow.example');
    await widerLetters(page);
    await openReview(page);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await checkAccessible(page);
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publish generation 6' });
    await expect(dialog.getByRole('button', { name: 'Publish', exact: true })).toBeEnabled();
    await checkAccessible(page);
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    await checkAccessible(page);
    await page.goto('/sets/payments/configuration/revisions/4');
    await widerLetters(page);
    await page.getByRole('button', { name: 'Compare with the draft' }).click();
    await expect(page.getByRole('region', { name: 'Routes' })).toBeVisible();
    await checkAccessible(page);
    await page.getByRole('button', { name: 'Use as draft: generation 4' }).click();
    await expect(page.getByRole('alertdialog').getByRole('button', { name: 'Replace the draft' })).toBeVisible();
    await checkAccessible(page);
  });

  test('the choice of where a draft starts stays inside a 360 px screen, also with wider letters than this machine draws', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w390', 'the narrowest project is enough for this check');
    await page.setViewportSize({ width: 360, height: 740 });
    await stack.state({ drafts: { [PAYMENTS]: { version: 3, document: { apiVersion: 'gateway.example.org/v1alpha1', kind: 'GatewayConfig', spec: 'not an object' }, updated_by: 'ed-editor', updated_at: '2026-12-16T11:00:00Z' } } });
    await signIn(page, 'ed', '/sets/payments/');
    await expect(page.getByRole('heading', { name: 'The saved draft cannot be opened' })).toBeVisible();
    await widerLetters(page);
    await expect(page.getByRole('button', { name: /Start from the current revision/ })).toBeVisible();
    await checkAccessible(page);
    const box = await page.getByRole('button', { name: /Start from the current revision/ }).boundingBox();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width, 'the whole button is inside the screen').toBeLessThanOrEqual(360);
  });
});
