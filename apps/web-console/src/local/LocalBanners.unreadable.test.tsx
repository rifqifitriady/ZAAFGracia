import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { DraftProvider, useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { publishStrings } from '../i18n/managedPublish';
import { fakeApi } from '../test/fakeApi';
import { LocalBanners } from './LocalBanners';
import { LocalSyncProvider, ServerDraftUnreadable, type DraftSyncApi } from './LocalSync';

const REASON = 'The saved draft is not shaped like a gateway configuration, so the editors cannot open it.';

function Hosts() {
  const { draft } = useDraft();
  return <output aria-label="hosts">{draft.spec.routes[0]!.hostnames.join(',')}</output>;
}
function Typer() {
  const { draft, dispatch } = useDraft();
  const route = draft.spec.routes[0]!;
  return <button onClick={() => dispatch({ type: 'upsertRoute', previousId: route.id, route: { ...route, hostnames: ['typed.example.test'] } })}>type</button>;
}

async function conflicted() {
  const putDraft = vi
    .fn<DraftSyncApi['putDraft']>()
    .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Someone saved a newer draft.', { code: 'version_conflict' }))
    .mockResolvedValue({ version: 10 });
  const api = fakeApi({ putDraft, getDraft: async () => Promise.reject(new ServerDraftUnreadable(9, REASON)) });
  const user = userEvent.setup();
  render(
    <DraftProvider initialConfig={loadExampleConfig()} base={loadExampleConfig()}>
      <LocalSyncProvider api={api} initialVersion={3} initialServerJson={null}>
        <LocalBanners />
        <Typer />
        <Hosts />
      </LocalSyncProvider>
    </DraftProvider>,
  );
  await user.click(screen.getByRole('button', { name: 'type' }));
  await screen.findByRole('alert', {}, { timeout: 3000 });
  return { api, putDraft, user };
}

describe('the conflict banner when the server draft cannot be opened', () => {
  it('says why, keeps the edits on Reload, and asks before it replaces them', async () => {
    const { putDraft, user } = await conflicted();
    const banner = screen.getByRole('alert');
    await user.click(within(banner).getByRole('button', { name: 'Reload server draft' }));
    expect(within(screen.getByRole('alert')).getByText(REASON)).toBeInTheDocument();
    expect(screen.getByLabelText('hosts')).toHaveTextContent('typed.example.test');
    expect(within(screen.getByRole('alert')).queryByRole('button', { name: 'Reload server draft' })).toBeNull();

    await user.click(screen.getByRole('button', { name: publishStrings.draft.startFromBase }));
    // The confirmation: nothing is replaced yet, and the page says the old draft is not kept.
    expect(screen.getByLabelText('hosts')).toHaveTextContent('typed.example.test');
    expect(screen.getByText(publishStrings.draft.startFromBaseWarning)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: publishStrings.draft.keepMyEdits }));
    expect(screen.getByLabelText('hosts')).toHaveTextContent('typed.example.test');
    expect(putDraft).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole('button', { name: publishStrings.draft.startFromBase }));
    await user.click(screen.getByRole('button', { name: publishStrings.draft.startFromBaseConfirm }));
    expect(screen.getByLabelText('hosts')).toHaveTextContent('api.localhost');
    await waitFor(() => expect(putDraft).toHaveBeenCalledTimes(2), { timeout: 3000 });
    expect(putDraft.mock.calls[1]![1]).toBe(9);
  });

  it('still offers Overwrite, which saves the edits', async () => {
    const { putDraft, user } = await conflicted();
    await user.click(screen.getByRole('button', { name: 'Keep my changes and overwrite' }));
    expect(putDraft).toHaveBeenCalledTimes(2);
    expect(putDraft.mock.calls[1]![1]).toBe(9);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByLabelText('hosts')).toHaveTextContent('typed.example.test');
  });
});
