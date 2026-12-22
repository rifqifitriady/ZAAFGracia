import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { DraftProvider, useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { strings } from '../i18n/strings';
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
  const type = (host: string) => dispatch({ type: 'upsertRoute', previousId: route.id, route: { ...route, hostnames: [host] } });
  return (
    <>
      <button onClick={() => type('typed.example.test')}>type</button>
      <button onClick={() => type('typed.again.example.test')}>type again</button>
    </>
  );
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
  await screen.findByRole('alert', {});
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

    await user.click(screen.getByRole('button', { name: strings.sync.startFromBase }));
    // The confirmation: nothing is replaced yet, and the page says the old draft is not kept.
    expect(screen.getByLabelText('hosts')).toHaveTextContent('typed.example.test');
    expect(screen.getByText(strings.sync.startFromBaseWarning)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: strings.sync.keepMyEdits }));
    expect(screen.getByLabelText('hosts')).toHaveTextContent('typed.example.test');
    expect(putDraft).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole('button', { name: strings.sync.startFromBase }));
    await user.click(screen.getByRole('button', { name: strings.sync.startFromBaseConfirm }));
    expect(screen.getByLabelText('hosts')).toHaveTextContent('api.localhost');
    await waitFor(() => expect(putDraft).toHaveBeenCalledTimes(2));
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

  it('starts the replace question over for a later conflict, however the first one ended', async () => {
    const putDraft = vi
      .fn<DraftSyncApi['putDraft']>()
      .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Someone saved a newer draft.', { code: 'version_conflict' }))
      .mockResolvedValueOnce({ version: 10 })
      .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Someone saved a newer draft.', { code: 'version_conflict' }))
      .mockResolvedValue({ version: 13 });
    const getDraft = vi
      .fn<DraftSyncApi['getDraft']>()
      .mockRejectedValueOnce(new ServerDraftUnreadable(9, REASON)) // Reload
      .mockRejectedValueOnce(new ServerDraftUnreadable(9, REASON)) // Overwrite, which saves at version 9 and gets 10
      .mockRejectedValue(new ServerDraftUnreadable(12, REASON)); // the later conflict
    const user = userEvent.setup();
    render(
      <DraftProvider initialConfig={loadExampleConfig()} base={loadExampleConfig()}>
        <LocalSyncProvider api={fakeApi({ putDraft, getDraft })} initialVersion={3} initialServerJson={null}>
          <LocalBanners />
          <Typer />
          <Hosts />
        </LocalSyncProvider>
      </DraftProvider>,
    );
    await user.click(screen.getByRole('button', { name: 'type' }));
    await screen.findByRole('alert', {});
    // First conflict: the Replace question is opened, then the user chooses Overwrite instead, which succeeds.
    await user.click(screen.getByRole('button', { name: 'Reload server draft' }));
    await user.click(screen.getByRole('button', { name: strings.sync.startFromBase }));
    expect(screen.getByRole('button', { name: strings.sync.startFromBaseConfirm })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Keep my changes and overwrite' }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    // Later conflict, Reload again: the question starts at its first step, with no live "Replace and save".
    await user.click(screen.getByRole('button', { name: 'type again' }));
    await screen.findByRole('alert', {});
    await user.click(screen.getByRole('button', { name: 'Reload server draft' }));
    expect(await screen.findByRole('button', { name: strings.sync.startFromBase })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: strings.sync.startFromBaseConfirm })).toBeNull();
    expect(screen.queryByText(strings.sync.startFromBaseWarning)).toBeNull();
    expect(screen.getByLabelText('hosts')).toHaveTextContent('typed.again.example.test');
  });
});
