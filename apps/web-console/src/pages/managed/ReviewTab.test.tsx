import { act, cleanup, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { loadExampleConfig } from '../../draft/example';
import type { ManagedApi } from '../../managed/ManagedApi';
import type { ManagedRole } from '../../managed/types';
import { draftRead, fakeManagedApi, node, nodesResponse, revision, setSummary, SHA, validationRead } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const BASE = loadExampleConfig();
const EDITED = (() => {
  const doc = structuredClone(BASE);
  doc.spec.routes[0]!.hostnames = ['new.example'];
  return doc;
})();
const PATH = '/sets/payments/configuration/review';

function reviewApi(role: ManagedRole, over: Partial<ManagedApi> = {}, state = { validated: true, generation: 5 }) {
  return fakeManagedApi(
    {
      getSet: async () => setSummary({ generation: state.generation }),
      getDraft: async () => draftRead({ version: 3, document: EDITED, content_sha256: SHA, validation: state.validated ? { valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-21T10:00:00Z' } : null }),
      getRevision: async (_s, g) => ({ ...revision(g, { content_sha256: 'cd'.repeat(32) }), document: BASE }),
      validateDraft: async () => {
        state.validated = true;
        return validationRead({ content_sha256: SHA });
      },
      listNodes: async () => nodesResponse([node('a', { canary: true }), node('b')]),
      ...over,
    },
    role,
  );
}

afterEach(() => vi.useRealTimers());

describe('Review & publish', () => {
  it('shows a publisher the diff, the validation of this content and the effect, and a Publish button that works', async () => {
    renderManaged(PATH, reviewApi('publisher'));
    const routes = await screen.findByRole('region', { name: 'Routes' });
    expect(within(routes).getByText('/spec/routes/0/hostnames/0')).toBeInTheDocument();
    expect(await screen.findByText('Valid')).toBeInTheDocument();
    expect(screen.getByText(SHA.slice(0, 12))).toBeInTheDocument();
    expect(screen.getByText('This publishes generation 6. 1 canary node gets it first and stays connected for 600 seconds before every other node gets it.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish this draft' })).not.toHaveAttribute('aria-disabled');
  });

  it('publishes through the dialog and shows the result card with the new generation, then goes back to the review', async () => {
    const api = reviewApi('publisher', {
      publish: async () => ({ ...revision(6, { content_sha256: SHA, published_by: 'user-1' }), rollout: { id: 'r6', mode: 'canary', state: 'canary', cohort_size: 1, soak_seconds: 600 } }),
    });
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Publish this draft' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Publish generation 6' });
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Publish' })).toBeEnabled());
    await user.click(within(dialog).getByRole('button', { name: 'Publish' }));
    const result = await screen.findByRole('heading', { name: 'Published as generation 6' });
    // The review and the pressed button are gone: focus is on the heading of the result.
    await waitFor(() => expect(result).toHaveFocus());
    expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5 });
    expect(screen.getByText('Waiting for the control plane to report generation 6.')).toBeInTheDocument();
    // The sets are read again so that the generation in every other page moves on at once.
    await waitFor(() => expect(api.listSets.mock.calls.length).toBeGreaterThan(1));
    await user.click(screen.getByRole('button', { name: 'Back to the review' }));
    expect(await screen.findByRole('button', { name: 'Publish this draft' })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Publish this draft' })).toHaveFocus());
    expect(screen.queryByRole('heading', { name: 'Published as generation 6' })).toBeNull();
  });

  it('returns focus to Publish this draft when the dialog is closed with Cancel or Escape, and keeps one Publish button while it is open', async () => {
    const { user } = renderManaged(PATH, reviewApi('publisher'));
    const trigger = await screen.findByRole('button', { name: 'Publish this draft' });
    await user.click(trigger);
    const dialog = await screen.findByRole('alertdialog', { name: 'Publish generation 6' });
    // The trigger is the same element, not a disabled copy of it: that is the element focus can return to.
    expect(screen.getAllByRole('button', { name: 'Publish this draft', hidden: true })).toEqual([trigger]);
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(trigger).toBeInTheDocument();
    await waitFor(() => expect(trigger).toHaveFocus());
    await user.click(trigger);
    await screen.findByRole('alertdialog', { name: 'Publish generation 6' });
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it('gives an editor the diff and the reason Publish is not for them', async () => {
    renderManaged(PATH, reviewApi('editor'));
    await screen.findByRole('region', { name: 'Routes' });
    const button = screen.getByRole('button', { name: 'Publish this draft' });
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');
  });

  it('tells a viewer the draft is not theirs, and reads nothing of it', async () => {
    const api = reviewApi('viewer');
    renderManaged(PATH, api);
    expect(await screen.findByText('The draft is for editors. Requires editor role. Your role on this set: viewer.')).toBeInTheDocument();
    expect(api.getDraft).not.toHaveBeenCalled();
  });

  it('disables Publish with "validate first" until the validation is for this content, then enables it after Validate', async () => {
    const state = { validated: false, generation: 5 };
    const { user } = renderManaged(PATH, reviewApi('publisher', {}, state));
    const button = await screen.findByRole('button', { name: 'Publish this draft' });
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveAccessibleDescription('This draft has not been validated by the control plane yet. Validate it first.');
    expect(screen.getByText('Not validated for the running gateway')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Validate' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Publish this draft' })).not.toHaveAttribute('aria-disabled'));
    expect(screen.getByText('Valid')).toBeInTheDocument();
  });

  it('says there is nothing to publish when the draft equals the current revision', async () => {
    const api = reviewApi('publisher', { getRevision: async (_s, g) => ({ ...revision(g, { content_sha256: SHA }), document: EDITED }) });
    renderManaged(PATH, api);
    expect(await screen.findByText('The draft equals generation 5. There is nothing to publish.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText('There are no changes.')).toBeInTheDocument();
  });

  it('shows a set that was never published as additions, with the "every node at once" effect', async () => {
    const api = reviewApi('publisher', {
      getSet: async () => setSummary({ generation: 0 }),
      listSets: async () => ({ items: [setSummary({ generation: 0 })] }),
      listNodes: async () => nodesResponse([node('a')]),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText('This is the first revision of this deployment set: everything in the draft is new.')).toBeInTheDocument();
    expect(screen.getByText('No canary node is registered: this goes to every node at once.')).toBeInTheDocument();
    expect(api.getRevision).not.toHaveBeenCalled();
  });

  it('says it could not read the draft, with a retry, instead of an empty review', async () => {
    renderManaged(PATH, reviewApi('publisher', { getPolicy: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 't', {})) }));
    expect(await screen.findByText('The control plane is not reachable.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('blocks Publish when another publisher has published since the review was read, and offers a refresh', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const state = { validated: true, generation: 5 };
    renderManaged(PATH, reviewApi('publisher', {}, state));
    await screen.findByRole('region', { name: 'Routes' });
    state.generation = 6;
    await act(async () => void (await vi.advanceTimersByTimeAsync(11_000)));
    expect(await screen.findByText('A newer revision (generation 6) was published. Refresh the review, then publish again.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish this draft' })).toHaveAttribute('aria-disabled', 'true');
    cleanup();
  });

  it('says the page could not refresh and blocks Publish when the set poll fails, although the review itself read fine', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const state = { fail: false };
    const api = reviewApi('publisher', {
      getSet: async () => {
        if (state.fail) throw new ApiError(502, 'control_plane_unreachable', 't', {});
        return setSummary({ generation: 5 });
      },
    });
    renderManaged(PATH, api);
    await screen.findByRole('region', { name: 'Routes' });
    state.fail = true;
    await act(async () => void (await vi.advanceTimersByTimeAsync(11_000)));
    const button = await screen.findByRole('button', { name: 'Publish this draft' });
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveAccessibleDescription('The page could not refresh from the control plane. Publishing is paused until it can.');
    cleanup();
  });

  it('says so when the control plane answered a publish that was lost, and the revision was found', async () => {
    const api = reviewApi('publisher', {
      publish: async () => Promise.reject(new ApiError(500, 'internal_error', 't', {})),
      listRevisions: async () => ({ items: [revision(6, { content_sha256: SHA, published_by: 'user-1', kind: 'publish' })], next_before: null }),
    });
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Publish this draft' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Publish generation 6' });
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Publish' })).toBeEnabled());
    await user.click(within(dialog).getByRole('button', { name: 'Publish' }));
    expect(await screen.findByRole('heading', { name: 'Published as generation 6' })).toBeInTheDocument();
    expect(screen.getByText('The control plane did not answer, but the revision was created. Published as generation 6.')).toBeInTheDocument();
    expect(api.publish).toHaveBeenCalledTimes(1);
  });

  it('stops the dialog when a newer generation was published before it opened, and reviews against it after Review again', async () => {
    const state = { validated: true, generation: 5 };
    const api = reviewApi('publisher', {}, state);
    const { user } = renderManaged(PATH, api);
    const button = await screen.findByRole('button', { name: 'Publish this draft' });
    // The set poll has not noticed yet: only the read the dialog makes does.
    state.generation = 6;
    await user.click(button);
    const dialog = await screen.findByRole('alertdialog', { name: 'Publish generation 7' });
    expect(await within(dialog).findByText('A newer revision (generation 6) was published after you reviewed this draft. Review again.')).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Publish' })).toBeNull();
    await user.click(within(dialog).getByRole('button', { name: 'Review again' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(await screen.findByText('Changes since generation 6')).toBeInTheDocument();
    expect(api.publish).not.toHaveBeenCalled();
  });

  it('reads the review again after a validation ends, so the badge is for this content', async () => {
    const state = { validated: false, generation: 5 };
    const api = reviewApi('publisher', {}, state);
    const { user } = renderManaged(PATH, api);
    await screen.findByText('Not validated for the running gateway');
    const before = api.getDraft.mock.calls.length;
    await user.click(within(screen.getByRole('banner')).getByRole('button', { name: 'Validate' }));
    expect(await screen.findByText('Valid')).toBeInTheDocument();
    expect(api.getDraft.mock.calls.length).toBeGreaterThan(before);
  });

  it('reads the review again, and shows the new draft version, when a save moved the draft past what the review shows', async () => {
    let reads = 0;
    let saved = false;
    const api = reviewApi('publisher', {
      getDraft: async () => {
        reads += 1;
        // Reads: 1 is the boundary's, 2 is the review's own and still sees the replica from before the save.
        return draftRead({ version: saved && reads > 2 ? 4 : 3, document: EDITED, content_sha256: SHA });
      },
      putDraft: async (_c, _s, _d, version) => {
        saved = true;
        return { version: version + 1, content_sha256: SHA, updated_by: 'user-1', updated_at: '2026-12-21T10:00:00Z' };
      },
    });
    const { user, router } = renderManaged('/sets/payments/routes/new', api);
    await screen.findByRole('heading', { level: 1, name: 'New route' });
    await user.type(screen.getByLabelText('Route ID'), 'orders');
    await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(within(screen.getByRole('banner')).getByText('Saved')).toBeInTheDocument());
    // The router's basename is the set, so the path is relative to it.
    await router.navigate('/configuration/review');
    expect(await screen.findByText(/Draft version 4/)).toBeInTheDocument();
  });

  it('keeps the shell and says why when the saved draft cannot be opened, without a review', async () => {
    const api = reviewApi('publisher', { getDraft: async () => draftRead({ version: 6, document: { spec: [] } }) });
    renderManaged(PATH, api);
    expect(await screen.findByRole('heading', { name: 'The saved draft cannot be opened' })).toBeInTheDocument();
    expect(within(screen.getByRole('banner')).getByRole('combobox', { name: 'Deployment set' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Publish this draft' })).toBeNull();
  });

  it('keeps the shell and offers to try again when the draft cannot be read', async () => {
    renderManaged(PATH, reviewApi('publisher', { getDraft: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 't', {})) }));
    expect(await screen.findByText('The control plane is not reachable.')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Try again' }).length).toBeGreaterThan(0);
    expect(within(screen.getByRole('banner')).getByRole('combobox', { name: 'Deployment set' })).toBeInTheDocument();
  });

  it('says a large configuration may take a moment, and shows a very long value cut', async () => {
    const big = structuredClone(EDITED);
    big.spec.plugins = [...(big.spec.plugins ?? []), { id: 'big', note: 'x'.repeat(1_200_000) } as never];
    renderManaged(PATH, reviewApi('publisher', { getDraft: async () => draftRead({ version: 3, document: big, content_sha256: SHA }) }));
    expect(await screen.findByText('This configuration is large. The comparison may take a moment.')).toBeInTheDocument();
    const plugins = await screen.findByRole('region', { name: 'Plugins' });
    expect(plugins.textContent!.length).toBeLessThan(5_000);
  });

  it('shows no value of a secret-looking key or a bearer token anywhere on the page, only the masked form', async () => {
    const withPlugin = (config: Record<string, unknown>) => {
      const doc = structuredClone(BASE);
      doc.spec.plugins = [{ id: 'auth', config } as never];
      return doc;
    };
    const base = withPlugin({ api_key: 'sk-live-OLD456', note: 'Bearer old-token-value-789', mode: 'strict' });
    const draft = withPlugin({ api_key: 'sk-live-NEW123', note: 'Bearer new-token-value-321', mode: 'lax' });
    renderManaged(
      PATH,
      reviewApi('publisher', {
        getDraft: async () => draftRead({ version: 3, document: draft, content_sha256: SHA }),
        getRevision: async (_s, g) => ({ ...revision(g, { content_sha256: 'cd'.repeat(32) }), document: base }),
      }),
    );
    const plugins = await screen.findByRole('region', { name: 'Plugins' });
    // The ordinary value on the same plugin is shown, so the page is not simply empty.
    expect(within(plugins).getByText('"lax"')).toBeInTheDocument();
    expect(within(plugins).getAllByText(/masked/).length).toBeGreaterThanOrEqual(4);
    const text = document.body.textContent ?? '';
    for (const secret of ['sk-live-OLD456', 'sk-live-NEW123', 'old-token-value-789', 'new-token-value-321']) expect(text).not.toContain(secret);
  });

  it('keeps focus on the list when the rest of the changes is shown', async () => {
    const many = (value: string) => {
      const doc = structuredClone(BASE);
      doc.spec.routes = Array.from({ length: 250 }, (_, i) => ({ ...BASE.spec.routes[0]!, id: `r${i}`, hostnames: [value] }));
      return doc;
    };
    const { user } = renderManaged(
      PATH,
      reviewApi('publisher', {
        getDraft: async () => draftRead({ version: 3, document: many('b.example'), content_sha256: SHA }),
        getRevision: async (_s, g) => ({ ...revision(g, { content_sha256: 'cd'.repeat(32) }), document: many('a.example') }),
      }),
    );
    const routes = await screen.findByRole('region', { name: 'Routes' });
    await user.click(within(routes).getByRole('button', { name: 'Show all 250 changes' }));
    const items = within(routes).getAllByRole('listitem');
    expect(items).toHaveLength(250);
    expect(items[200]).toHaveFocus();
  });

  it('has a heading for the validation and for the publish card, and shows Refresh the review once when the page has moved', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const state = { validated: true, generation: 5 };
    renderManaged(PATH, reviewApi('publisher', {}, state));
    await screen.findByRole('region', { name: 'Routes' });
    expect(screen.getByRole('region', { name: 'Validation' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Publish' })).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'Refresh the review' })).toHaveLength(1);
    state.generation = 6;
    await act(async () => void (await vi.advanceTimersByTimeAsync(11_000)));
    await screen.findByText('A newer revision (generation 6) exists.');
    expect(screen.getAllByRole('button', { name: 'Refresh the review' })).toHaveLength(1);
    cleanup();
  });
});
