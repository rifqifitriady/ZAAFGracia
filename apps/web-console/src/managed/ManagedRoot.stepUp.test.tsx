import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { loadExampleConfig } from '../draft/example';
import { opsStrings } from '../i18n/managedOps';
import { draftRead, fakeManagedApi, revision } from '../test/fakeManagedApi';
import { readHeldDraft } from './heldDraft';
import { ManagedEnvProvider } from './ManagedContext';
import type { ManagedApi } from './ManagedApi';
import { setRoutes } from './managedRoutes';
import { StepUpPanel } from './StepUpPanel';

const example = loadExampleConfig();
const SET_ID = '11111111-1111-4111-8111-111111111111';
const BASENAME = '/sets/payments';
const PROBE = `${BASENAME}/stepup-probe`;
const t = opsStrings.stepUp;

beforeEach(() => window.sessionStorage.clear());
afterEach(() => {
  vi.restoreAllMocks();
  window.sessionStorage.clear();
  window.history.pushState({}, '', '/');
});

/** The set routes plus one page that shows the "sign in again" block, standing in for a dialog of a later page. */
function mountAt(path: string, api: ManagedApi, assign: (url: string) => void) {
  const routes = setRoutes('payments');
  routes[0]!.children!.push({ path: 'stepup-probe', element: <StepUpPanel /> });
  const router = createMemoryRouter(routes, { initialEntries: [path], basename: BASENAME });
  const utils = render(
    <ManagedEnvProvider env={{ api, assign }}>
      <RouterProvider router={router} />
    </ManagedEnvProvider>,
  );
  return { router, ...utils };
}

const serverApi = (over: Partial<ManagedApi> = {}) =>
  fakeManagedApi(
    {
      getDraft: async () => draftRead({ document: example }),
      getRevision: async (_s, g) => ({ ...revision(g), document: example }),
      ...over,
    },
    'editor',
  );

/** An editor with an edit the control plane has not got (the save never answers), then the page that shows the panel. */
async function editThenOpenPanel(document: typeof example = example) {
  const assign = vi.fn();
  const api = serverApi({
    getDraft: async () => draftRead({ document }),
    getRevision: async (_s, g) => ({ ...revision(g), document }),
    putDraft: () => new Promise<never>(() => undefined),
  });
  const user = userEvent.setup();
  const { router } = mountAt(`${BASENAME}/routes/new`, api, assign);
  await screen.findByRole('heading', { level: 1, name: 'New route' });
  await user.type(screen.getByLabelText('Route ID'), 'orders');
  await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
  await user.click(screen.getByRole('button', { name: 'Save to draft' }));
  await waitFor(() => expect(api.putDraft).toHaveBeenCalled());
  window.history.pushState({}, '', `${PROBE}?a=1`);
  await router.navigate('/stepup-probe?a=1');
  await screen.findByRole('group', { name: t.title });
  return { api, assign, user };
}

describe('the step-up round trip keeps the edits that were not saved', () => {
  it('holds them in this tab before it leaves, goes to the identity provider and comes back to the same page', async () => {
    // The save never answers, so the edit is not on the control plane when the person presses the button.
    const { assign, user } = await editThenOpenPanel();
    expect(screen.getByText(t.draftKept)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: t.start }));

    expect(assign).toHaveBeenCalledTimes(1);
    expect(assign).toHaveBeenCalledWith(`/auth/step-up?return=${encodeURIComponent(`${PROBE}?a=1`)}`);
    const held = readHeldDraft({ subject: 'user-1', setId: SET_ID });
    expect(held).not.toBeNull();
    expect((held!.draft as typeof example).spec.routes.map((route) => route.id)).toContain('orders');
  });

  it('offers them again after the return, and restoring puts the same edit back and sends it to the control plane', async () => {
    // What the first page left in the tab: an edit that was never saved.
    const edited = structuredClone(example);
    edited.spec.routes[0]!.hostnames = ['kept.example'];
    sessionStorage.setItem(
      'zaaf.managed.heldDraft',
      JSON.stringify({ v: 1, set_id: SET_ID, subject: 'user-1', base_version: 3, saved_at: Date.now(), draft: edited }),
    );
    const api = serverApi();
    // The full-page return: a new page load at the address the step-up came back to, with the result in it.
    mountAt(`${PROBE}?stepup=ok`, api, vi.fn());
    expect(await screen.findByRole('heading', { name: /unsaved edits/i })).toBeInTheDocument();
    // The sign-in again step did not remove the edits: the root only purges what is another person's or too old.
    expect(readHeldDraft({ subject: 'user-1', setId: SET_ID })).not.toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Restore my edits' }));
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1));
    expect(api.putDraft.mock.calls[0]![3]).toBe(3);
    expect((api.putDraft.mock.calls[0]![2] as typeof example).spec.routes[0]!.hostnames).toEqual(['kept.example']);
    expect(await screen.findByText(t.results.ok!)).toBeInTheDocument();
  });

  it('says the edits are lost, and does not go, when this browser cannot keep them; the next press goes on', async () => {
    const real = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key: string, value: string) {
      if (key === 'zaaf.managed.heldDraft') throw new Error('storage blocked');
      return real.call(this, key, value);
    });
    const { assign, user } = await editThenOpenPanel();
    expect(screen.getByText(t.draftKept)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: t.start }));
    // Said, not gone: the claim is replaced by the loss warning and the button changes.
    expect(await screen.findByText(t.holdFailed.unavailable)).toBeInTheDocument();
    expect(screen.queryByText(t.draftKept)).toBeNull();
    expect(assign).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: t.startAnyway }));
    expect(assign).toHaveBeenCalledTimes(1);
    expect(assign).toHaveBeenCalledWith(`/auth/step-up?return=${encodeURIComponent(`${PROBE}?a=1`)}`);
  });

  it('says the edits are too large to keep, and does not go, until the second press', async () => {
    const big = structuredClone(example);
    big.spec.routes[0]!.hostnames = ['x'.repeat(2_100_000)];
    const { assign, user } = await editThenOpenPanel(big);
    await user.click(screen.getByRole('button', { name: t.start }));
    expect(await screen.findByText(t.holdFailed.too_large)).toBeInTheDocument();
    expect(screen.queryByText(t.draftKept)).toBeNull();
    expect(assign).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: t.startAnyway }));
    expect(assign).toHaveBeenCalledTimes(1);
  });

  it('goes on the first press when there is nothing to lose', async () => {
    const assign = vi.fn();
    const user = userEvent.setup();
    mountAt(`${PROBE}`, serverApi(), assign);
    await user.click(await screen.findByRole('button', { name: t.start }));
    expect(assign).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(t.holdFailed.too_large)).toBeNull();
  });
});
