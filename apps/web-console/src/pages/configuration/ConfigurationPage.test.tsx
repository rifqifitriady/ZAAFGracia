import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import type { ApplyResult } from '../../api/types';
import { loadExampleConfig } from '../../draft/example';
import { applyModeApi, applyResult, draftResponse, fakeApi, runtimeResponse } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';

/** Apply mode with a draft that differs from the applied base (one route renamed). */
function applyApi(overrides: Parameters<typeof fakeApi>[0] = {}) {
  const applied = loadExampleConfig();
  const draft = structuredClone(applied);
  draft.spec.routes[0]!.id = 'renamed-route';
  return applyModeApi({
    getDraft: vi.fn(async () => ({ ...draftResponse(1), draft, base: applied })),
    getRuntime: vi.fn(async () => runtimeResponse()),
    getDiff: async () => ({
      version: 1,
      changes: [{ op: 'replace', pointer: '/spec/routes/0/id', before: 'echo-route', after: 'renamed-route' }],
      restart_required: [],
    }),
    ...overrides,
  });
}

async function openApply(user: ReturnType<typeof renderApp>['user']) {
  await user.click(await screen.findByRole('button', { name: 'Validate' }));
  const review = await screen.findByRole('tabpanel');
  const apply = within(review).getByRole('button', { name: 'Apply' });
  await waitFor(() => expect(apply).toBeEnabled());
  await user.click(apply);
  return screen.findByRole('alertdialog', { name: 'Apply to the live gateway?' });
}

const HISTORY = {
  applied_seq: 3,
  entries: [
    { history_id: '1700000000002-bbbbbbbbbbbb', sha256: 'b'.repeat(64), saved_at_ms: 1_700_000_002_000, current: true },
    { history_id: '1700000000001-aaaaaaaaaaaa', sha256: 'a'.repeat(64), saved_at_ms: 1_700_000_001_000, current: false },
  ],
};

describe('Configuration page', () => {
  it('shows the changes in tables with headers, and the reason while Apply is blocked', async () => {
    renderApp('/configuration', applyApi());
    const review = await screen.findByRole('tabpanel');
    const table = await within(review).findByRole('table', { name: 'Routes' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual(['Pointer', 'Before', 'After']);
    expect(within(table).getByRole('rowheader')).toHaveTextContent('/spec/routes/0/id');
    expect(within(review).getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription(
      'Validate this version of the draft first.',
    );
  });

  it('after a lost answer shows "Checking the result…" and then the stored result, never a failure', async () => {
    let answer: (value: ApplyResult) => void = () => {};
    const api = applyApi({
      apply: vi.fn(async () => Promise.reject(new NoAnswer())),
      getApplyOperation: vi.fn(() => new Promise<ApplyResult>((resolve) => (answer = resolve))),
    });
    const { user } = renderApp('/configuration', api);
    const dialog = await openApply(user);
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    expect(await within(dialog).findByText('Checking the result…')).toBeInTheDocument();
    expect(screen.queryByText(/failed/i)).not.toBeInTheDocument();
    const id = vi.mocked(api.apply).mock.calls[0]![1];
    expect(api.getApplyOperation).toHaveBeenCalledWith(id);
    answer(applyResult({ operation_id: id }));
    const card = await screen.findByRole('region', { name: 'Apply result' });
    expect(card).toHaveTextContent('The gateway confirmed the new configuration (generation 5).');
    await waitFor(() => expect(card).toHaveFocus());
  });

  it('moves focus to the result once the dialog closes', async () => {
    const api = applyApi({ apply: vi.fn(async () => applyResult({ state: 'unverified' })) });
    const { user } = renderApp('/configuration', api);
    const dialog = await openApply(user);
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    const card = await screen.findByRole('region', { name: 'Apply result' });
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    await waitFor(() => expect(card).toHaveFocus());
    expect(card).toHaveTextContent('Not verified');
    expect(card).not.toHaveTextContent(/confirmed the new configuration/);
  });

  it('applies the version that was reviewed', async () => {
    const api = applyApi();
    const { user } = renderApp('/configuration', api);
    const dialog = await openApply(user);
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    await screen.findByRole('region', { name: 'Apply result' });
    expect(api.apply).toHaveBeenCalledWith(1, expect.any(String), {});
  });

  it('rolls back from History with the applied seq and shows the result', async () => {
    const api = applyApi({
      getHistory: vi.fn(async () => HISTORY),
      rollback: vi.fn(async () => applyResult({ kind: 'rollback' })),
    });
    const { user } = renderApp('/configuration', api);
    await user.click(await screen.findByRole('tab', { name: 'History' }));
    const panel = await screen.findByRole('tabpanel');
    const table = await within(panel).findByRole('table', { name: 'Applied revisions, newest first' });
    const [, currentRow, olderRow] = within(table).getAllByRole('row');
    expect(currentRow).toHaveTextContent('Current');
    expect(within(currentRow!).queryByRole('button')).not.toBeInTheDocument();
    expect(within(olderRow!).getByRole('button', { name: /^Roll back/ })).toBeInTheDocument();
    const rollBack = within(table).getByRole('button', { name: /^Roll back/ });
    await user.click(rollBack);
    const dialog = await screen.findByRole('alertdialog', { name: 'Roll back the live gateway?' });
    expect(dialog).toHaveTextContent('aaaaaaaaaaaa');
    await user.click(within(dialog).getByRole('button', { name: 'Roll back' }));
    expect(await screen.findByRole('region', { name: 'Rollback result' })).toBeInTheDocument();
    expect(api.rollback).toHaveBeenCalledWith('1700000000001-aaaaaaaaaaaa', 3, expect.stringMatching(/^[0-9a-f-]{36}$/), {});
  });

  it('keeps Roll back disabled with the reason when Apply is not possible', async () => {
    const off = runtimeResponse({}, { enabled: false, reason: 'gateway_unreachable' });
    const api = applyApi({ getRuntime: vi.fn(async () => off), getHistory: vi.fn(async () => HISTORY) });
    const { user } = renderApp('/configuration', api);
    await user.click(await screen.findByRole('tab', { name: 'History' }));
    const panel = await screen.findByRole('tabpanel');
    const rollBack = await within(panel).findByRole('button', { name: /^Roll back/ });
    await waitFor(() => expect(rollBack).toBeDisabled());
    expect(rollBack).toHaveAccessibleDescription('The gateway admin socket is not answering.');
  });

  it('without --admin-socket the History tab says so and does not ask (Task 9 I2)', async () => {
    const api = fakeApi({
      getHistory: vi.fn(async () => Promise.reject(new ApiError(409, 'apply_not_configured', 'x', {}))),
    });
    const { user } = renderApp('/configuration', api);
    await user.click(await screen.findByRole('tab', { name: 'History' }));
    const panel = await screen.findByRole('tabpanel');
    expect(await within(panel).findByText('Start zaaf-console with --admin-socket to enable Apply.')).toBeInTheDocument();
    expect(within(panel).queryByText('The history could not be loaded.')).toBeNull();
    expect(api.getHistory).not.toHaveBeenCalled();
  });

  it('reads a 409 apply_not_configured history answer as not configured', async () => {
    const api = applyApi({ getHistory: vi.fn(async () => Promise.reject(new ApiError(409, 'apply_not_configured', 'x', {}))) });
    const { user } = renderApp('/configuration', api);
    await user.click(await screen.findByRole('tab', { name: 'History' }));
    const panel = await screen.findByRole('tabpanel');
    expect(await within(panel).findByText('Start zaaf-console with --admin-socket to enable Apply.')).toBeInTheDocument();
    expect(within(panel).queryByText('The history could not be loaded.')).toBeNull();
  });

  it('Close while checking leaves "Outcome unknown" with the operation id, and Check again says what it found (Task 9 I1, M4)', async () => {
    const api = applyApi({
      apply: vi.fn(async () => Promise.reject(new NoAnswer())),
      getApplyOperation: vi.fn(async () => Promise.reject(new ApiError(409, 'apply_in_progress', 'x', {}))),
    });
    const { user } = renderApp('/configuration', api);
    const dialog = await openApply(user);
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    await within(dialog).findByText('Checking the result…');
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    const id = vi.mocked(api.apply).mock.calls[0]![1];
    const card = await screen.findByRole('region', { name: 'Apply result' });
    expect(card).toHaveTextContent('Outcome unknown — check Activity');
    expect(card).toHaveTextContent(`Operation id: ${id}`);
    expect(card).not.toHaveTextContent(/failed/i);

    const checkAgain = within(card).getByRole('button', { name: 'Check again' });
    await user.click(checkAgain);
    expect(await within(card).findByText('The operation is still running. Check again in a moment.')).toBeInTheDocument();
    vi.mocked(api.getApplyOperation).mockRejectedValueOnce(new ApiError(404, 'operation_unknown', 'x', {}));
    await user.click(checkAgain);
    expect(await within(card).findByText(/The console has no record of this request/)).toBeInTheDocument();
    vi.mocked(api.getApplyOperation).mockRejectedValueOnce(new NoAnswer());
    await user.click(checkAgain);
    expect(await within(card).findByText('Still no answer. Try again in a moment, or open Activity.')).toBeInTheDocument();
    expect(api.getApplyOperation).toHaveBeenLastCalledWith(id);
  });

  it('says the changes could not be loaded as the Apply reason, and loads them again (Task 9 M3)', async () => {
    const getDiff = vi.fn(async () => Promise.reject(new NoAnswer()));
    const api = applyApi({ getDiff });
    const { user } = renderApp('/configuration', api);
    await user.click(await screen.findByRole('button', { name: 'Validate' }));
    const review = await screen.findByRole('tabpanel');
    await within(review).findByRole('heading', { name: 'The changes could not be loaded.' });
    // Saved, changed and validated: the only thing missing is the diff, and the reason says so.
    await waitFor(() =>
      expect(within(review).getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription('The changes could not be loaded.'),
    );
    getDiff.mockResolvedValue({
      version: 1,
      changes: [{ op: 'replace', pointer: '/spec/routes/0/id', before: 'echo-route', after: 'renamed-route' }],
    } as never);
    await user.click(within(review).getByRole('button', { name: 'Load the changes again' }));
    expect(await within(review).findByRole('table', { name: 'Routes' })).toBeInTheDocument();
  });

  it('shows who applied each revision and how it ended, from the audit log (Task 9 M6)', async () => {
    const api = applyApi({
      getHistory: vi.fn(async () => HISTORY),
      getActivity: vi.fn(async () => ({
        records: [
          { seq: 9, ts_ms: 9, kind: 'apply', phase: 'finished', state: 'active' as const, user: 'alice', sha_after: 'b'.repeat(64) },
          { seq: 8, ts_ms: 8, kind: 'apply', phase: 'started', user: 'alice', sha_after: 'b'.repeat(64) },
          { seq: 7, ts_ms: 7, kind: 'apply', phase: 'finished', state: 'refused' as const, user: 'eve', sha_after: 'a'.repeat(64) },
          { seq: 6, ts_ms: 6, kind: 'adopt_base', phase: 'single', user: 'bob', sha_after: 'a'.repeat(64) },
        ],
      })),
    });
    const { user } = renderApp('/configuration', api);
    await user.click(await screen.findByRole('tab', { name: 'History' }));
    const table = await within(await screen.findByRole('tabpanel')).findByRole('table', { name: 'Applied revisions, newest first' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Saved',
      'sha256',
      'Applied by',
      'Result',
      'Current',
      'Action',
    ]);
    const [, current, older] = within(table).getAllByRole('row');
    await waitFor(() => expect(current).toHaveTextContent('alice'));
    expect(current).toHaveTextContent('Active');
    expect(older).toHaveTextContent('bob');
    expect(older).toHaveTextContent('Adopted');
    expect(older).not.toHaveTextContent('eve');
  });

  it('says Apply is not available in example mode', async () => {
    renderApp('/configuration');
    expect(await screen.findByRole('heading', { level: 1, name: 'Configuration' })).toBeInTheDocument();
    expect(screen.getAllByText('Requires runtime apply (U3)').length).toBeGreaterThan(0);
  });
});
