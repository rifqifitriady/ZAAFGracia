import { expect, type Page } from '@playwright/test';
import { expectNoAxeViolations, fleet, signIn, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED !== '1', 'needs the real stack (set ZAAF_E2E_MANAGED=1)');
test.describe.configure({ mode: 'serial' });

async function api(page: Page, method: 'GET', path: string) {
  const response = await page.request.fetch(path, { method });
  return { status: response.status(), body: (await response.json()) as Record<string, unknown> & { items: { id: string; name: string }[] } };
}

const setIdOf = async (page: Page, name: string) =>
  ((await api(page, 'GET', '/api/managed/sets')).body.items as { id: string; name: string }[]).find((item) => item.name === name)!.id;
/** A write sent straight to the console's API with the signed-in session, the way a script of that person would send it. */
async function send(page: Page, method: 'POST', path: string, ifMatch: string, data: unknown) {
  const session = (await (await page.request.get('/api/auth/session')).json()) as { csrf_token: string };
  const response = await page.request.fetch(path, {
    method,
    headers: { origin: new URL(page.url()).origin, 'x-zaaf-console': '1', 'x-csrf-token': session.csrf_token, 'content-type': 'application/json', 'if-match': ifMatch },
    data,
  });
  return { status: response.status(), body: (await response.json()) as { code?: string; required_role?: string } };
}

/** The rollout as the control plane reports it, with the version a write has to quote. */
async function rolloutOf(page: Page, setId: string, id: string) {
  const response = await page.request.get(`/api/managed/sets/${setId}/rollouts/${id}`);
  return { etag: response.headers()['etag']!, body: (await response.json()) as { state: string; halted_by: string | null; promoted_by: string | null; halt_reason: { code: string }[] } };
}
const rolloutPage = (set: string, id: string) => `/sets/${set}/configuration/rollouts/${id}`;
const typed = (page: Page) => page.getByLabel(/Type the deployment set name, scratch-\d+, to confirm/);

test.afterEach(async () => {
  await fleet({ action: 'reset_nodes' });
});

test('a scripted canary node refuses the revision: the distributor halts the rollout, and an administrator promotes it by force', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'nack', set: name })) as { rollout_id: string };
  await signIn(page, 'adm', rolloutPage(name, id));
  // The page says who halted it and which refusal did it (the cohort table lists the same refusal again, hence the section).
  await expect(page.getByText('system:distributor')).toBeVisible();
  await expect(page.getByRole('listitem').filter({ hasText: 'Node nack-' }).getByText('ROUTE_BACKEND_MISSING')).toBeVisible();
  await page.getByRole('button', { name: 'Force promote' }).click();
  const dialog = page.getByRole('alertdialog');
  await expect(dialog.getByText('ROUTE_BACKEND_MISSING')).toBeVisible();
  await expectNoAxeViolations(page);
  const confirm = dialog.getByRole('button', { name: 'Force promote' });
  await expect(confirm).toBeDisabled();
  await typed(page).fill(name);
  await confirm.click();
  await expect(dialog).toBeHidden();
  await expect(page.getByRole('link', { name: 'See the audit row' })).toBeVisible();
  const setId = await setIdOf(page, name);
  const detail = await api(page, 'GET', `/api/managed/sets/${setId}/rollouts/${id}`);
  expect(detail.body.state).toBe('promoted');
  expect(detail.body.promoted_by).toBe('adm');
  // The audit row of the promotion says it was forced and who did it.
  const audit = await api(page, 'GET', `/api/managed/audit?set_id=${setId}&action=rollout.promote`);
  expect(audit.body.items[0]).toMatchObject({ actor: 'adm', result: 'ok', details: { forced: true, previous_state: 'halted' } });
  await expectNoAxeViolations(page);
});

test('a publisher halts an open canary rollout; the control plane records who, and a publisher cannot promote it', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'canary', set: name })) as { rollout_id: string };
  await signIn(page, 'pub', rolloutPage(name, id));
  await expect(page.getByRole('button', { name: 'Force promote' })).toHaveAttribute('aria-disabled', 'true');
  await expect(page.getByRole('button', { name: 'Force promote' })).toHaveAccessibleDescription(/Requires admin role/);
  await page.getByRole('button', { name: 'Halt rollout' }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Halt rollout' }).click();
  await expect(page.getByRole('alertdialog')).toBeHidden();
  await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
  // The page reads the halted rollout back from the control plane: the reason is the manual halt, and "Halted by" names the publisher.
  await expect(page.getByRole('listitem').filter({ hasText: 'Halted by a publisher' })).toBeVisible();
  await expect(page.getByRole('term').filter({ hasText: 'Halted by' }).locator('xpath=following-sibling::*[1]')).toHaveText('pub');
  const setId = await setIdOf(page, name);
  const halted = await rolloutOf(page, setId, id);
  expect(halted.body).toMatchObject({ state: 'halted', halted_by: 'pub', promoted_by: null });
  expect(halted.body.halt_reason.map((reason) => reason.code)).toEqual(['MANUAL_HALT']);
  const audit = await api(page, 'GET', `/api/managed/audit?set_id=${setId}&action=rollout.halt`);
  expect(audit.body.items[0]).toMatchObject({ actor: 'pub', result: 'ok' });
  // A publisher who sends the promotion anyway is refused by the control plane, and the rollout stays halted.
  const refused = await send(page, 'POST', `/api/managed/sets/${setId}/rollouts/${id}/promote`, halted.etag, {});
  expect(refused).toMatchObject({ status: 403, body: { required_role: 'admin' } });
  expect((await rolloutOf(page, setId, id)).body).toMatchObject({ state: 'halted', promoted_by: null });
  await expectNoAxeViolations(page);
});

test('the role matrix on an open rollout: what each role can press, with the control plane agreeing', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'canary', set: name })) as { rollout_id: string };
  const expected: Record<string, { role: string; halt: boolean; promote: boolean }> = {
    vera: { role: 'viewer', halt: false, promote: false },
    ed: { role: 'editor', halt: false, promote: false },
    pub: { role: 'publisher', halt: true, promote: false },
    adm: { role: 'admin', halt: true, promote: true },
  };
  for (const [user, can] of Object.entries(expected)) {
    await signIn(page, user, rolloutPage(name, id));
    const setId = await setIdOf(page, name);
    // The control plane's own answer about the role on this set, which the buttons must follow.
    const me = await api(page, 'GET', '/api/managed/me');
    expect((me.body.set_roles as { name: string; role: string }[]).find((entry) => entry.name === name)?.role).toBe(can.role);
    for (const [button, allowed] of [['Halt rollout', can.halt], ['Force promote', can.promote]] as const) {
      const control = page.getByRole('button', { name: button, exact: true });
      if (allowed) await expect(control).not.toHaveAttribute('aria-disabled', 'true');
      else await expect(control).toHaveAttribute('aria-disabled', 'true');
    }
    // What the page disables, the control plane refuses when it is sent anyway, and the rollout stays open. (What each role may do is
    // not sent here, because it would change the rollout for the next role: the halt and the forced promotion are carried out in the first two tests.)
    const { etag } = await rolloutOf(page, setId, id);
    for (const [action, allowed, required] of [['halt', can.halt, 'publisher'], ['promote', can.promote, 'admin']] as const) {
      if (allowed) continue;
      const refused = await send(page, 'POST', `/api/managed/sets/${setId}/rollouts/${id}/${action}`, etag, {});
      expect(refused, `${user} sent ${action}`).toMatchObject({ status: 403, body: { required_role: required } });
    }
    expect((await rolloutOf(page, setId, id)).body).toMatchObject({ state: 'canary', halted_by: null, promoted_by: null });
    await expectNoAxeViolations(page);
  }
});

test('an administrator rolls back to generation 1 with "replace the draft": the real control plane publishes generation 3 as a rollback', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  await fleet({ action: 'publish_twice', set: name });
  await signIn(page, 'adm', `/sets/${name}/configuration/revisions`);
  await page.getByRole('button', { name: /^Roll back to (this revision: )?generation 1$/ }).click();
  const dialog = page.getByRole('alertdialog', { name: 'Roll back to generation 1?' });
  await expect(dialog.getByText('This publishes a new generation 3 with the content of generation 1')).toBeVisible();
  await dialog.getByRole('checkbox', { name: 'Replace the draft with this revision' }).check();
  await expectNoAxeViolations(page);
  await dialog.getByRole('button', { name: 'Roll back', exact: true }).click();
  await expect(dialog.getByRole('heading', { name: 'Rolled back' })).toBeVisible();
  await expect(dialog.getByText('The draft was replaced by this revision.')).toBeVisible();
  const setId = await setIdOf(page, name);
  const revisions = await api(page, 'GET', `/api/managed/sets/${setId}/revisions`);
  expect(revisions.body.items[0]).toMatchObject({ generation: 3, kind: 'rollback', rollback_of: 1, published_by: 'adm' });
  // "Replace the draft" really replaced it: the saved draft is the content of generation 1 (the two generations differ in their name).
  const first = (await api(page, 'GET', `/api/managed/sets/${setId}/revisions/1`)).body as unknown as { document: { metadata: { name: string } } };
  const second = (await api(page, 'GET', `/api/managed/sets/${setId}/revisions/2`)).body as unknown as { document: { metadata: { name: string } } };
  const draft = (await api(page, 'GET', `/api/managed/sets/${setId}/draft`)).body as unknown as { document: unknown };
  expect(second.document.metadata.name).not.toBe(first.document.metadata.name);
  expect(draft.document).toEqual(first.document);
  await expectNoAxeViolations(page);
});

test('a publisher and an editor cannot roll back: the button is disabled, and the control plane refuses what is sent anyway', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  await fleet({ action: 'publish_twice', set: name });
  for (const [user, role] of [['pub', 'publisher'], ['ed', 'editor']] as const) {
    await signIn(page, user, `/sets/${name}/configuration/revisions/1`);
    const button = page.getByRole('button', { name: 'Roll back to this revision' });
    await expect(button).toHaveAttribute('aria-disabled', 'true');
    await expect(button).toHaveAccessibleDescription(`Requires admin role. Your role on this set: ${role}.`);
    const response = await send(page, 'POST', `/api/managed/sets/${await setIdOf(page, name)}/rollback`, '"2"', { generation: 1, reset_draft: false, draft_version: null });
    // The console's step-up check comes first (a sign-in that really authenticated the person counts as a step-up), then the control plane says the role is not enough.
    expect(response.status).toBe(403);
    expect(response.body.required_role).toBe('admin');
  }
  // Nothing was rolled back: the set still has its two generations.
  const revisions = await api(page, 'GET', `/api/managed/sets/${await setIdOf(page, name)}/revisions`);
  expect(revisions.body.items[0]).toMatchObject({ generation: 2 });
});

test('the policy: an administrator edits it through the console and the control plane keeps it', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  await signIn(page, 'adm', `/sets/${name}/configuration/policy`);
  await page.getByRole('button', { name: 'Edit policy' }).click();
  await page.getByLabel('Canary soak, in seconds').fill('120');
  await page.getByRole('radio', { name: 'Limit, in seconds' }).check();
  await page.getByRole('textbox', { name: 'Number of seconds for the limit' }).fill('3600');
  await expectNoAxeViolations(page);
  await page.getByRole('button', { name: 'Save policy' }).click();
  await expect(page.getByText('The policy was saved.')).toBeVisible();
  const policy = await api(page, 'GET', `/api/managed/sets/${await setIdOf(page, name)}/policy`);
  expect(policy.body).toMatchObject({ canary_soak_seconds: 120, max_stale_seconds: 3600, updated_by: 'adm' });
});

test('a real gatewayd canary node applies the revision and the distributor promotes it; the console shows who promoted it', async ({ page }) => {
  test.setTimeout(180_000);
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'real_node', set: name, soak: 0 })) as { rollout_id: string };
  await signIn(page, 'vera', rolloutPage(name, id));
  // With a soak of 0 the node applies and the distributor promotes within a second or two of the publish, usually before the page has loaded, so this
  // shows the promoted rollout as the page first reads it; it does not show the page picking the change up by itself (the fake-stack suite does that).
  const promotedBy = page.getByRole('term').filter({ hasText: 'Promoted by' }).locator('xpath=following-sibling::*[1]');
  await expect(promotedBy).toHaveText('system:distributor', { timeout: 90_000 });
  // The real node itself reports that it applied the revision: its row in the cohort table says ACK, not a refusal.
  const row = page.getByRole('row').filter({ hasText: `real-${name}` });
  await expect(row).toContainText('ACK for generation 1');
  await expect(page.getByText('Why it was halted')).toHaveCount(0);
  const setId = await setIdOf(page, name);
  const detail = await api(page, 'GET', `/api/managed/sets/${setId}/rollouts/${id}`);
  expect(detail.body).toMatchObject({ state: 'promoted', promoted_by: 'system:distributor' });
  // Nobody pressed a button: there is no audit row of a person to link to.
  await expect(page.getByRole('link', { name: 'See the audit row' })).toHaveCount(0);
  await expectNoAxeViolations(page);
});
