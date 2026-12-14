import { act, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ActivityRecord } from '../../api/types';
import { ApiError } from '../../api/client';
import { applyModeApi, fakeApi, runtimeResponse } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';

const record = (seq: number, extra: Partial<ActivityRecord> = {}): ActivityRecord => ({
  seq,
  ts_ms: 1_700_000_000_000 + seq,
  kind: 'apply',
  state: 'active',
  user: 'admin',
  generation_before: seq,
  generation_after: seq + 1,
  ...extra,
});

describe('Activity page without --admin-socket (Task 9 I2)', () => {
  it('says Apply is not configured and does not ask for the log', async () => {
    const api = fakeApi({
      getActivity: vi.fn(async () => Promise.reject(new ApiError(409, 'apply_not_configured', 'x', {}))),
    });
    renderApp('/activity', api);
    expect(await screen.findByText('Start zaaf-console with --admin-socket to enable Apply.')).toBeInTheDocument();
    expect(screen.queryByText('The activity log could not be loaded.')).toBeNull();
    expect(api.getActivity).not.toHaveBeenCalled();
    for (const alert of screen.queryAllByRole('alert')) expect(alert).toHaveTextContent('');
  });

  it('treats a 409 apply_not_configured answer as not configured, not as an error', async () => {
    const api = fakeApi({
      getRuntime: vi.fn(async () => runtimeResponse()),
      getActivity: vi.fn(async () => Promise.reject(new ApiError(409, 'apply_not_configured', 'x', {}))),
    });
    renderApp('/activity', api);
    await waitFor(() => expect(api.getActivity).toHaveBeenCalled());
    expect(await screen.findByText('Start zaaf-console with --admin-socket to enable Apply.')).toBeInTheDocument();
    expect(screen.queryByText('The activity log could not be loaded.')).toBeNull();
  });
});

describe('Activity page', () => {
  it('filters by event and result through the API', async () => {
    const api = applyModeApi({ getActivity: vi.fn(async () => ({ records: [record(9)] })) });
    const { user } = renderApp('/activity', api);
    await screen.findByRole('table', { name: 'Apply, rollback and adopt events, newest first' });
    await user.selectOptions(screen.getByLabelText('Event'), 'rollback');
    await user.selectOptions(screen.getByLabelText('Result'), 'rejected');
    await waitFor(() => expect(api.getActivity).toHaveBeenLastCalledWith({ kind: 'rollback', state: 'rejected' }));
  });

  it('shows the result code next to the state', async () => {
    const api = applyModeApi({
      getActivity: vi.fn(async () => ({ records: [record(3, { kind: 'rollback', state: 'rejected', code: 'busy', generation_after: null })] })),
    });
    renderApp('/activity', api);
    const table = await screen.findByRole('table', { name: 'Apply, rollback and adopt events, newest first' });
    expect(within(table).getByText('Rejected (busy)')).toBeInTheDocument();
    expect(within(table).getByText('Rollback')).toBeInTheDocument();
    expect(within(table).getByText('3 → —')).toBeInTheDocument();
  });

  it('loads older events by seq until a page comes back empty', async () => {
    const getActivity = vi.fn(async (query?: { before?: number }) => {
      if (query?.before === undefined) return { records: [record(9), record(8)] };
      if (query.before === 8) return { records: [record(7)] };
      return { records: [] };
    });
    const { user } = renderApp('/activity', applyModeApi({ getActivity }));
    const table = await screen.findByRole('table');
    await user.click(screen.getByRole('button', { name: 'Load older events' }));
    await waitFor(() => expect(within(table).getAllByRole('row')).toHaveLength(4));
    expect(getActivity).toHaveBeenLastCalledWith({ before: 8 });
    await user.click(screen.getByRole('button', { name: 'Load older events' }));
    expect(await screen.findByText('No older events.')).toBeInTheDocument();
    expect(getActivity).toHaveBeenLastCalledWith({ before: 7 });
  });

  it('filters by the refused state and shows the duration (Task 5 E1, E3)', async () => {
    const api = applyModeApi({
      getActivity: vi.fn(async () => ({
        records: [record(4, { kind: 'apply', phase: 'finished', state: 'refused', code: 'file_write_failed', duration_ms: 1234, http_status: 500 })],
      })),
    });
    const { user } = renderApp('/activity', api);
    const table = await screen.findByRole('table', { name: 'Apply, rollback and adopt events, newest first' });
    expect(within(table).getByText('Refused (file_write_failed, HTTP 500)')).toBeInTheDocument();
    expect(within(table).getByText('1.2 s')).toBeInTheDocument();
    await user.selectOptions(screen.getByLabelText('Result'), 'refused');
    await waitFor(() => expect(api.getActivity).toHaveBeenLastCalledWith({ state: 'refused' }));
  });

  it('in example mode says Apply is not available, not a blank page (Task 8 M8)', async () => {
    renderApp('/activity');
    expect(await screen.findByRole('heading', { level: 1, name: 'Activity' })).toBeInTheDocument();
    expect(screen.getAllByText('Requires runtime apply (U3)').length).toBeGreaterThan(0);
  });

  it('shows a write-time refusal with its HTTP status and a write-only apply (contract §7)', async () => {
    const api = applyModeApi({
      getActivity: vi.fn(async () => ({
        records: [
          record(6, { state: 'refused', code: 'live_file_bind_mounted', http_status: 409 }),
          record(5, { state: 'restart_pending', acknowledge_restart: true, http_status: 200 }),
        ],
      })),
    });
    renderApp('/activity', api);
    const table = await screen.findByRole('table', { name: 'Apply, rollback and adopt events, newest first' });
    expect(within(table).getByText('Refused (live_file_bind_mounted, HTTP 409)')).toBeInTheDocument();
    expect(within(table).getByText('Apply (write only, restart pending)')).toBeInTheDocument();
  });

  it('drops a "Load older" answer that arrives after the filter changed, and never shows a seq twice (Task 9 M5)', async () => {
    let older: (value: { records: ActivityRecord[] }) => void = () => undefined;
    const getActivity = vi.fn(async (query?: { kind?: string; before?: number }) => {
      if (query?.before !== undefined) return new Promise<{ records: ActivityRecord[] }>((resolve) => (older = resolve));
      if (query?.kind === 'rollback') return { records: [record(5, { kind: 'rollback' })] };
      return { records: [record(9), record(8)] };
    });
    const { user } = renderApp('/activity', applyModeApi({ getActivity }));
    await screen.findByRole('table');
    await user.click(screen.getByRole('button', { name: 'Load older events' }));
    await user.selectOptions(screen.getByLabelText('Event'), 'rollback');
    const table = await screen.findByRole('table');
    await waitFor(() => expect(within(table).getAllByRole('row')).toHaveLength(2));
    await act(async () => older({ records: [record(7)] }));
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(2);
    expect(within(screen.getByRole('table')).queryByRole('cell', { name: 'Apply' })).toBeNull();
  });

  it('adds an overlapping older page without repeating a seq (Task 9 M5)', async () => {
    const getActivity = vi.fn(async (query?: { before?: number }) =>
      query?.before === undefined ? { records: [record(9), record(8)] } : { records: [record(8), record(7)] },
    );
    const { user } = renderApp('/activity', applyModeApi({ getActivity }));
    const table = await screen.findByRole('table');
    await user.click(screen.getByRole('button', { name: 'Load older events' }));
    await waitFor(() => expect(within(table).getAllByRole('row')).toHaveLength(4));
  });

  it('says so when the log cannot be loaded', async () => {
    renderApp('/activity', applyModeApi({ getActivity: vi.fn(async () => Promise.reject(new Error('boom'))) }));
    const message = await screen.findByText('The activity log could not be loaded.');
    expect(message.closest('[role="alert"]')).not.toBeNull();
  });
});
