import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../api/client';
import { loadExampleConfig } from '../draft/example';
import { draftRead, fakeManagedApi, meWith, revision } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';

const example = loadExampleConfig();
const reads = {
  getDraft: async () => draftRead({ document: example }),
  getRevision: async (_s: string, g: number) => ({ ...revision(g), document: example }),
};

describe('"Refresh my access" and a change of role', () => {
  it('still says the access was refreshed after a viewer became an editor and the draft loaded', async () => {
    let role: 'viewer' | 'editor' = 'viewer';
    const api = fakeManagedApi({ ...reads, getMe: async () => meWith(role) }, 'viewer');
    const { user } = renderManaged('/sets/payments/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    expect(screen.getByText('Your role: Viewer')).toBeInTheDocument();
    role = 'editor';
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    // The page is replaced while the draft of an editor loads; the message outlives it.
    expect(await screen.findByText('Your access was refreshed.')).toBeInTheDocument();
    expect(screen.getByText('Your role: Editor')).toBeInTheDocument();
    expect(api.getDraft).toHaveBeenCalledTimes(1);
  });

  it('also confirms the refresh after an editor became a viewer, with the role the page now shows', async () => {
    let role: 'viewer' | 'editor' = 'editor';
    const api = fakeManagedApi({ ...reads, getMe: async () => meWith(role) }, 'editor');
    const { user } = renderManaged('/sets/payments/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    expect(screen.getByText('Your role: Editor')).toBeInTheDocument();
    role = 'viewer';
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    // The message says the refresh happened, not that anything was gained; the role beside it is the new one.
    expect(await screen.findByText('Your access was refreshed.')).toBeInTheDocument();
    expect(screen.getByText('Your role: Viewer')).toBeInTheDocument();
    expect(screen.queryByRole('group', { name: 'Draft checks' })).toBeNull();
  });

  it('says the refresh failed when it did, on the same page', async () => {
    let down = false;
    const api = fakeManagedApi({
      ...reads,
      getMe: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    const { user } = renderManaged('/sets/payments/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    down = true;
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    expect(await screen.findByText('Your access could not be refreshed. What is shown may be out of date.')).toBeInTheDocument();
  });

  it('does not show the message of one visit on the next', async () => {
    const { user, router } = renderManaged('/sets/payments/settings', fakeManagedApi(reads, 'viewer'));
    await screen.findByRole('heading', { name: 'My access' });
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    expect(await screen.findByText('Your access was refreshed.')).toBeInTheDocument();
    await router.navigate('/');
    await screen.findByRole('heading', { name: 'payments' });
    await router.navigate('/settings');
    await screen.findByRole('heading', { name: 'My access' });
    expect(screen.queryByText('Your access was refreshed.')).toBeNull();
  });
});
