import { expect, type Page } from '@playwright/test';
import { checkAccessible, checkPage, signIn, stack, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED_FAKE !== '1', 'needs the fake stack (set ZAAF_E2E_MANAGED_FAKE=1)');

const rolloutUrl = (id: string) => `/sets/payments/configuration/rollouts/${id}`;
const REVISIONS = '/sets/payments/configuration/revisions';
const POLICY = '/sets/payments/configuration/policy';
const REVIEW = '/sets/payments/configuration/review';
const lastWrite = async (suffix: string) => [...(await stack.calls())].reverse().find((call) => call.path.endsWith(suffix));
const writes = async (suffix: string) => (await stack.calls()).filter((call) => call.path.endsWith(suffix));

/** An open canary rollout of generation 6 (version 1), and the page of it opened as `user`. */
async function openRolloutAs(page: Page, user: string, scenarios: Parameters<typeof stack.scenario>[0][] = []) {
  await stack.scenario('editing');
  await stack.scenario('open_rollout');
  for (const name of scenarios) await stack.scenario(name);
  const { id } = await stack.rollout();
  await signIn(page, user, rolloutUrl(id));
  await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeVisible();
  return id;
}

test.describe('halt and force promote', () => {
  test('a publisher halts an open rollout; the page shows the state it reads afterwards', async ({ page }, testInfo) => {
    await openRolloutAs(page, 'pub');
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Halt the rollout of generation 6?' });
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeFocused();
    await checkPage(page, 'halt-dialog', testInfo);
    await dialog.getByRole('button', { name: 'Halt rollout' }).click();
    await expect(dialog).toBeHidden();
    // The control that opened the dialog is a disabled one now: the focus is on the group of actions, not lost to the page.
    await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeFocused();
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAccessibleDescription('Only a rollout that is canary or blocked can be halted.');
    const call = await lastWrite('/halt');
    expect(call).toMatchObject({ method: 'POST', subject: 'pub', if_match: '"1"', status: 200 });
    expect(await writes('/halt')).toHaveLength(1);
    await checkAccessible(page);
  });

  test('Cancel sends nothing, and Escape closes the dialog', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.getByRole('button', { name: 'Cancel' }).click();
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('alertdialog')).toBeHidden();
    expect(await writes('/halt')).toHaveLength(0);
  });

  test('somebody else halted it while the dialog was open: the page reads it again, Confirm turns off and nothing is sent', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    const dialog = page.getByRole('alertdialog');
    await stack.scenario('other_halts');
    // The page polls every 5 s; the dialog stays, says the rollout changed and refuses to send against the version it was opened on.
    await expect(dialog.getByText('The rollout changed since you opened this.')).toBeVisible({ timeout: 20_000 });
    await expect(dialog.getByRole('button', { name: 'Halt rollout' })).toBeDisabled();
    expect(await writes('/halt')).toHaveLength(0);
    await dialog.getByRole('button', { name: 'Read again' }).click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
  });

  test('an administrator force promotes a halted rollout: the refusals are listed, the set name is typed, and the audit link appears', async ({ page }, testInfo) => {
    await openRolloutAs(page, 'adm', ['nack']);
    await page.getByRole('button', { name: 'Force promote' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Force promote generation 6?' });
    await expect(dialog.getByText('ROUTE_BACKEND_MISSING')).toBeVisible();
    await expect(dialog.getByText('The canary is a safety net against mistakes, not a security boundary.')).toBeVisible();
    const confirm = dialog.getByRole('button', { name: 'Force promote' });
    await expect(confirm).toBeDisabled();
    const field = dialog.getByLabel('Type the deployment set name, payments, to confirm');
    await field.fill('payment');
    await expect(confirm).toBeDisabled();
    await checkPage(page, 'promote-dialog', testInfo);
    await field.fill('payments');
    await expect(confirm).toBeEnabled();
    await confirm.click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeFocused();
    await expect(page.getByRole('link', { name: 'See the audit row' })).toBeVisible();
    expect(await lastWrite('/promote')).toMatchObject({ method: 'POST', subject: 'adm', if_match: '"2"', status: 200 });
    await checkAccessible(page);
  });

  test('every role sees the controls it can use and the reason for the others', async ({ page }) => {
    const expectations: Record<string, { halt: string | null; promote: string | null }> = {
      vera: { halt: 'Requires publisher role. Your role on this set: viewer.', promote: 'Requires admin role. Your role on this set: viewer.' },
      ed: { halt: 'Requires publisher role. Your role on this set: editor.', promote: 'Requires admin role. Your role on this set: editor.' },
      pub: { halt: null, promote: 'Requires admin role. Your role on this set: publisher.' },
      adm: { halt: null, promote: null },
    };
    const id = await openRolloutAs(page, 'vera');
    for (const [user, expected] of Object.entries(expectations)) {
      await page.context().clearCookies();
      await signIn(page, user, rolloutUrl(id));
      for (const [name, reason] of [['Halt rollout', expected.halt], ['Force promote', expected.promote]] as const) {
        const button = page.getByRole('button', { name, exact: true });
        if (reason === null) {
          // The control must exist and be usable, not merely be free of the disabled mark.
          await expect(button).toBeVisible();
          await expect(button).not.toHaveAttribute('aria-disabled', 'true');
          await expect(button).toBeEnabled();
        }
        else {
          await expect(button).toHaveAttribute('aria-disabled', 'true');
          await expect(button).toHaveAccessibleDescription(reason);
        }
      }
      await checkAccessible(page);
    }
    // Pressing a disabled control opens nothing and sends nothing.
    await page.context().clearCookies();
    await signIn(page, 'vera', rolloutUrl(id));
    // A disabled control here is aria-disabled, so a person can press it; Playwright treats it as disabled and would wait, hence force.
    const pressed = page.getByRole('button', { name: 'Force promote' });
    await pressed.click({ force: true });
    // The press landed (the control has the focus) and still no dialog is there: the refusal is the state, not a race.
    await expect(pressed).toBeFocused();
    await expect(page.getByRole('alertdialog')).toHaveCount(0);
    await expect(pressed).toHaveAttribute('aria-disabled', 'true');
    expect(await writes('/promote')).toHaveLength(0);
  });

  test('a halted rollout is read again every few seconds and shows the promotion of another administrator', async ({ page }) => {
    const id = await openRolloutAs(page, 'vera', ['nack']);
    await expect(page.getByRole('button', { name: 'Force promote' })).toBeVisible();
    await stack.scenario('other_promotes');
    // The page polls every 5 s; the buttons go away when it reads the promoted rollout.
    await expect(page.getByRole('button', { name: 'Force promote' })).toBeHidden({ timeout: 20_000 });
    await expect(page).toHaveURL(new RegExp(id));
    await checkAccessible(page);
  });
});

test.describe('when the answer is lost', () => {
  test('halt: the write went through, the page finds it and closes the dialog without claiming anything', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await stack.faults([{ match: 'POST halt', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Halt rollout' }).click();
    await expect(page.getByRole('alertdialog')).toBeHidden({ timeout: 30_000 });
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
    // The page proved the halt itself: it does not say somebody else did it, and the rollout it reads is halted.
    await expect(page.getByText('Someone else changed it')).toHaveCount(0);
    expect((await stack.rollout()).state).toBe('halted');
    expect(await writes('/halt')).toHaveLength(1);
  });

  test('halt: the write never arrived, the page says no halt was seen and does not send again by itself', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await stack.faults([{ match: 'POST halt', mode: 'drop_uncommitted' }]);
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Halt rollout' }).click();
    await expect(page.getByText('No halt was seen, and the rollout is still open. A slow control plane can still apply it, so read the rollout again before you try again.')).toBeVisible({ timeout: 30_000 });
    // The shipped dialog offers Read again and Close, no second Halt: nothing is sent again by itself or by one press.
    const dialog = page.getByRole('alertdialog');
    await expect(dialog.getByRole('button', { name: 'Read again' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Halt rollout' })).toHaveCount(0);
    expect(await writes('/halt')).toHaveLength(1);
  });

  test('force promote: the write went through and somebody else cannot be blamed for it', async ({ page }) => {
    await openRolloutAs(page, 'adm', ['nack']);
    await stack.faults([{ match: 'POST promote', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Force promote' }).click();
    await page.getByLabel('Type the deployment set name, payments, to confirm').fill('payments');
    await page.getByRole('alertdialog').getByRole('button', { name: 'Force promote' }).click();
    await expect(page.getByRole('alertdialog')).toBeHidden({ timeout: 30_000 });
    // The write went through: the control plane holds a promoted rollout, the page's promote control is disabled now and nobody else is blamed.
    expect((await stack.rollout()).state).toBe('promoted');
    await expect(page.getByRole('button', { name: 'Force promote' })).toHaveAttribute('aria-disabled', 'true');
    await expect(page.getByText('Someone else changed it')).toHaveCount(0);
    expect(await writes('/promote')).toHaveLength(1);
  });

  test('policy: a lost answer is read back and the saved values are shown', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', POLICY);
    await stack.faults([{ match: 'PUT policy', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Edit policy' }).click();
    await page.getByLabel('Canary soak, in seconds').fill('90');
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The saved policy has the values you entered, so the save went through.')).toBeVisible({ timeout: 30_000 });
    expect(await writes('/policy')).toHaveLength(1);
  });

  test('rollback: a lost answer is found in the revision list', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await stack.faults([{ match: 'POST rollback', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Roll back to this revision: generation 4' }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(page.getByText('The answer was lost; the revision list shows that it happened.')).toBeVisible({ timeout: 30_000 });
    expect(await writes('/rollback')).toHaveLength(1);
  });
});

test.describe('rollback', () => {
  test('an administrator rolls back to generation 4: the dialog says what changes, the draft box is unchecked, and the result is neutral', async ({ page }, testInfo) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await page.getByRole('button', { name: 'Roll back to this revision: generation 4' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Roll back to generation 4?' });
    await expect(dialog.getByText('This publishes a new generation 6 with the content of generation 4')).toBeVisible();
    await expect(dialog.getByText('There is no canary: every node is told to run it now.')).toBeVisible();
    await expect(dialog.getByRole('checkbox', { name: 'Replace the draft with this revision' })).not.toBeChecked();
    await checkPage(page, 'rollback-dialog', testInfo);
    await dialog.getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(dialog.getByRole('heading', { name: 'Rolled back' })).toBeVisible();
    await expect(dialog.getByText('Your draft differs from the rolled-back content.')).toBeVisible();
    expect(await lastWrite('/rollback')).toMatchObject({ subject: 'adm', if_match: '"5"', generation: 4, reset_draft: false, draft_version: null, status: 201 });
    await checkAccessible(page);
  });

  test('with "replace the draft" ticked the draft version the dialog read is sent, and the page says the draft was replaced', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await page.getByRole('button', { name: 'Roll back to this revision: generation 4' }).click();
    const dialog = page.getByRole('alertdialog');
    await dialog.getByRole('checkbox', { name: 'Replace the draft with this revision' }).check();
    await expect(dialog.getByText('The saved draft is replaced by this revision.')).toBeVisible();
    await dialog.getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(dialog.getByText('The draft was replaced by this revision.')).toBeVisible();
    expect(await lastWrite('/rollback')).toMatchObject({ generation: 4, reset_draft: true, draft_version: 3, status: 201 });
  });

  test('another generation was published while the dialog was open: the console says the dialog is out of date and sends nothing new', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await page.getByRole('button', { name: 'Roll back to this revision: generation 4' }).click();
    await expect(page.getByRole('alertdialog').getByText('This publishes a new generation 6')).toBeVisible();
    await stack.scenario('other_publishes');
    await page.getByRole('alertdialog').getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(page.getByText('A newer generation was published since you opened this dialog.')).toBeVisible();
    expect((await writes('/rollback')).filter((call) => call.status === 201)).toHaveLength(0);
  });

  test('a publisher sees the button disabled with the reason, a viewer sees a single sentence and no button', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'pub', '/sets/payments/configuration/revisions/4');
    const disabled = page.getByRole('button', { name: 'Roll back to this revision' });
    await expect(disabled).toHaveAttribute('aria-disabled', 'true');
    await expect(disabled).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
    await page.context().clearCookies();
    await signIn(page, 'vera', REVISIONS);
    await expect(page.getByText('Only an administrator can roll back.')).toBeVisible();
    await expect(page.getByRole('button', { name: /Roll back to this revision/ })).toHaveCount(0);
    await checkAccessible(page);
  });
});

test.describe('the rollout policy', () => {
  test('an administrator edits it: bounds are checked on the page, the version is sent, the second edit uses the new version', async ({ page }, testInfo) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', POLICY);
    await page.getByRole('button', { name: 'Edit policy' }).click();
    const soak = page.getByLabel('Canary soak, in seconds');
    await soak.fill('86401');
    await expect(page.getByText('Enter a whole number from 0 to 86 400.')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Save policy' })).toBeDisabled();
    await soak.fill('90');
    await expect(page.getByText('1 min 30 s', { exact: true })).toBeVisible();
    await checkPage(page, 'policy-editor', testInfo);
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The policy was saved.')).toBeVisible();
    expect(await lastWrite('/policy')).toMatchObject({ method: 'PUT', if_match: '"2"', status: 200 });
    await page.getByRole('button', { name: 'Edit policy' }).click();
    await page.getByLabel('Canary soak, in seconds').fill('120');
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The policy was saved.')).toBeVisible();
    expect(await lastWrite('/policy')).toMatchObject({ if_match: '"3"', status: 200 });
  });

  test('somebody else saved it first: the page reads it again, says so and shows their values', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', POLICY);
    await page.getByRole('button', { name: 'Edit policy' }).click();
    await stack.scenario('other_policy');
    await page.getByLabel('Canary soak, in seconds').fill('90');
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The policy was changed by someone else while you edited.')).toBeVisible();
    // Their values, not the 90 s that was typed: the fake adds 60 s to the 600 s soak.
    await expect(page.getByText('660 s (11 min)')).toBeVisible();
    expect(await writes('/policy')).toHaveLength(1);
    expect((await writes('/policy'))[0]).toMatchObject({ status: 412 });
  });

  test('a publisher sees the control disabled with the reason', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'pub', POLICY);
    const edit = page.getByRole('button', { name: 'Edit policy' });
    await expect(edit).toHaveAttribute('aria-disabled', 'true');
    await expect(edit).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
  });
});

test.describe('skip canary', () => {
  async function toPublishDialog(page: Page, user: string) {
    await stack.scenario('editing');
    await stack.scenario('other_saves');
    await signIn(page, user, REVIEW);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    return page.getByRole('alertdialog', { name: 'Publish generation 6' });
  }

  test('an administrator publishes to every node at once after typing the set name', async ({ page }, testInfo) => {
    const dialog = await toPublishDialog(page, 'adm');
    const box = dialog.getByRole('checkbox', { name: 'Publish to every node at once' });
    await expect(box).not.toBeChecked();
    await box.check();
    await expect(dialog.getByText('This publishes generation 6 to every node at once.')).toBeVisible();
    const confirm = dialog.getByRole('button', { name: 'Publish without a canary' });
    await expect(confirm).toBeDisabled();
    const typed = dialog.getByLabel('Type the deployment set name, payments, to confirm');
    await typed.fill('payment');
    await expect(confirm).toBeDisabled();
    await checkPage(page, 'skip-canary', testInfo);
    await typed.fill('payments');
    await expect(confirm).toBeEnabled();
    await confirm.click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    await expect(page.getByText('immediate rollout, 0 canary nodes')).toBeVisible();
    expect(await lastWrite('/publish')).toMatchObject({ subject: 'adm', mode: 'immediate', status: 201 });
  });

  test('a publisher sees the box disabled with the reason, and the ordinary publish is the canary one', async ({ page }) => {
    const dialog = await toPublishDialog(page, 'pub');
    const box = dialog.getByRole('checkbox', { name: 'Publish to every node at once' });
    await expect(box).toBeDisabled();
    await expect(box).toHaveAccessibleDescription(/Only an administrator can skip the canary/);
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('heading', { name: 'Published as generation 6' })).toBeVisible();
    expect(await lastWrite('/publish')).toMatchObject({ subject: 'pub', mode: null, status: 201 });
  });
});

// The second console of the fake stack: the step-up window is 60 s there and 600 s on the one every other test uses.
const STALE = 'http://127.0.0.1:8098';

async function signInAtStale(page: Page, user: string, path: string) {
  await expect.poll(async () => (await fetch(`${STALE}/health/ready`).catch(() => null))?.status ?? 0, { timeout: 30_000 }).toBe(200);
  await stack.idp({ login_as: user });
  await page.goto(STALE + path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

test.describe('step-up', () => {
  test('a sign-in older than the window makes the dialog ask for a new one; the round trip returns with a notice and the action then works', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width: the wait is 61 s');
    test.setTimeout(150_000);
    await stack.scenario('editing');
    await stack.scenario('open_rollout');
    await stack.scenario('nack');
    const { id } = await stack.rollout();
    await signInAtStale(page, 'adm', rolloutUrl(id));
    await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeVisible();
    await page.waitForTimeout(61_000);
    await page.getByRole('button', { name: 'Force promote' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Force promote generation 6?' });
    await dialog.getByLabel('Type the deployment set name, payments, to confirm').fill('payments');
    await expect(dialog.getByText('Confirm it is you')).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Force promote' })).toBeDisabled();
    await checkPage(page, 'step-up-panel', testInfo);
    await dialog.getByRole('button', { name: 'Sign in again' }).click();
    await expect(page.getByText('The sign-in again step finished. You can repeat the action now.')).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`${id}$`));
    expect(await stack.idpQueries()).toContainEqual({ prompt: 'login', max_age: '0' });
    expect(await writes('/promote')).toHaveLength(0);
    await checkAccessible(page);
    await page.getByRole('button', { name: 'Force promote' }).click();
    await expect(page.getByRole('alertdialog').getByText('Confirm it is you')).toHaveCount(0);
    await page.getByLabel('Type the deployment set name, payments, to confirm').fill('payments');
    await page.getByRole('alertdialog').getByRole('button', { name: 'Force promote' }).click();
    await expect(page.getByRole('alertdialog')).toBeHidden();
    expect(await lastWrite('/promote')).toMatchObject({ subject: 'adm', status: 200 });
  });

  test('an identity check that does not match changes nothing and says so', async ({ page }) => {
    const id = await openRolloutAs(page, 'adm', ['nack']);
    const cases: { setting: Parameters<typeof stack.idp>[0]; text: string }[] = [
      { setting: { auth_time_offset: -300 }, text: 'The identity check did not complete, so nothing changed. Try again and sign in as yourself when the identity provider asks. If it keeps failing, ask an administrator to check the identity provider settings.' },
      { setting: { auth_time_offset: 0, login_as: 'vera' }, text: 'The identity check did not complete, so nothing changed. Try again and sign in as yourself when the identity provider asks. If it keeps failing, ask an administrator to check the identity provider settings.' },
      { setting: { login_as: 'adm', deny: 'access_denied' }, text: 'The identity provider refused the sign-in. Nothing changed.' },
    ];
    for (const { setting, text } of cases) {
      await stack.idp(setting);
      await page.goto(`/auth/step-up?return=${encodeURIComponent(rolloutUrl(id))}`);
      await expect(page.getByText(text)).toBeVisible();
      await expect(page).toHaveURL(new RegExp(`${id}$`));
      await checkAccessible(page);
    }
    // The session is the original one: after a reload the page still knows the administrator (the viewer of the second case did not replace
    // it), and the promote control is usable for that role. Nothing was promoted.
    await stack.idp({ login_as: 'adm', deny: null, auth_time_offset: 0 });
    await page.reload();
    await expect(page.getByRole('button', { name: 'Signed in as adm' })).toBeVisible();
    const promote = page.getByRole('button', { name: 'Force promote' });
    await expect(promote).toBeVisible();
    await expect(promote).not.toHaveAttribute('aria-disabled', 'true');
    await expect(promote).toBeEnabled();
    expect(await writes('/promote')).toHaveLength(0);
  });

  test('a step-up with no session signs in and returns to the page, and an unknown state is a fixed error', async ({ page }) => {
    await stack.idp({ login_as: 'adm' });
    await page.goto('/auth/step-up?return=%2Fsets%2Fpayments');
    await expect(page).toHaveURL(/\/sets\/payments$/);
    await expect(page.getByRole('banner')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Signed in as adm' })).toBeVisible();
    await page.context().clearCookies();
    await page.goto('/auth/callback?code=x&state=unknown');
    await expect(page).toHaveURL(/\/signin\?error=state_invalid/);
    await expect(page.getByText('The sign-in attempt expired or did not match this browser. Try again.')).toBeVisible();
    await checkAccessible(page);
  });
});
