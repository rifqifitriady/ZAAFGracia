import { act, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { loadExampleConfig } from '../draft/example';
import { draftRead, fakeManagedApi, meWith, revision } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';
import { readHeldDraft } from './heldDraft';
import { ACCESS_REFETCH_AFTER_MS } from './ManagedRoot';

const example = loadExampleConfig();
const ended = () => new ApiError(401, 'session_expired', 'x', { code: 'session_expired' });
const KEY = 'zaaf.managed.heldDraft';

beforeEach(() => window.sessionStorage.clear());
afterEach(() => {
  vi.restoreAllMocks();
  window.sessionStorage.clear();
  window.history.pushState({}, '', '/');
});

const blurAndFocusAfter = async (ms: number) => {
  await act(async () => undefined);
  const now = Date.now();
  const clock = vi.spyOn(Date, 'now');
  clock.mockReturnValue(now);
  act(() => void window.dispatchEvent(new Event('blur')));
  clock.mockReturnValue(now + ms);
  act(() => void window.dispatchEvent(new Event('focus')));
};

/** An editor adds a route; the autosave that follows is answered with the end of the session. */
async function editUntilSessionEnds(over: Parameters<typeof fakeManagedApi>[0] = {}) {
  const api = fakeManagedApi(
    {
      getDraft: async () => draftRead({ document: example }),
      getRevision: async (_s, g) => ({ ...revision(g), document: example }),
      putDraft: async () => Promise.reject(ended()),
      ...over,
    },
    'editor',
  );
  const view = renderManaged('/sets/payments/routes/new', api);
  await screen.findByRole('heading', { level: 1, name: 'New route' });
  await view.user.type(screen.getByLabelText('Route ID'), 'orders');
  await view.user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
  await view.user.click(screen.getByRole('button', { name: 'Save to draft' }));
  return { api, ...view };
}

describe('the managed console when the session ends under unsaved edits', () => {
  it('keeps them in the tab, says so, and keeps the version they were based on', async () => {
    await editUntilSessionEnds();
    expect(await screen.findByRole('heading', { name: 'Your session ended' })).toBeInTheDocument();
    expect(screen.getByText('Your unsaved edits are kept in this browser tab. After you sign in you can restore them or discard them.')).toBeInTheDocument();
    const held = readHeldDraft({ subject: 'user-1', setId: '11111111-1111-4111-8111-111111111111' });
    expect(held).toMatchObject({ baseVersion: 3 });
    expect((held!.draft as typeof example).spec.routes.map((route) => route.id)).toContain('orders');
  });

  it('keeps them once, and still says so, when a second 401 arrives after the first', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    let expired = false;
    const { api } = await editUntilSessionEnds({
      getMe: async () => {
        if (expired) throw ended();
        return meWith('editor');
      },
    });
    await screen.findByRole('heading', { name: 'Your session ended' });
    const writes = () => setItem.mock.calls.filter(([key]) => key === KEY).length;
    expect(writes()).toBe(1);
    // The roles refresh runs into the same 401: the session is already over, so nothing is held again.
    expired = true;
    await blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    // The refresh did run, and it was answered with the 401: the guard, not a missing second call, is what keeps the edits.
    await waitFor(() => expect(api.getMe).toHaveBeenCalledTimes(2));
    expect(window.sessionStorage.getItem(KEY)).not.toBeNull();
    await act(async () => void (await new Promise((resolve) => setTimeout(resolve, 50))));
    expect(writes()).toBe(1);
    expect(screen.getAllByRole('heading', { name: 'Your session ended' })).toHaveLength(1);
    // The hidden editors no longer answer for the edits, so a second call would have replaced "kept" with "nothing to keep".
    expect(screen.getByText('Your unsaved edits are kept in this browser tab. After you sign in you can restore them or discard them.')).toBeInTheDocument();
  });

  it('keeps nothing when every edit was saved', async () => {
    let expired = false;
    const api = fakeManagedApi(
      {
        getDraft: async () => draftRead({ document: example }),
        getRevision: async (_s, g) => ({ ...revision(g), document: example }),
        getMe: async () => {
          if (expired) throw ended();
          return meWith('editor');
        },
      },
      'editor',
    );
    renderManaged('/sets/payments/', api);
    await screen.findByRole('heading', { name: 'payments' });
    expired = true;
    await blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    expect(await screen.findByRole('heading', { name: 'Your session ended' })).toBeInTheDocument();
    expect(window.sessionStorage.getItem(KEY)).toBeNull();
    expect(screen.queryByText(/unsaved edits/)).toBeNull();
  });
});
