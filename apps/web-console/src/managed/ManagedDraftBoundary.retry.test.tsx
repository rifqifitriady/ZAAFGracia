import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { loadExampleConfig } from '../draft/example';
import { draftRead, fakeManagedApi, revision } from '../test/fakeManagedApi';
import { fakeSessionValue } from '../test/sessionValue';
import { useDraftSource } from './DraftSource';
import { DraftUnavailable } from './DraftUnavailable';
import { clearHeldDraft, type HoldResult } from './heldDraft';
import { ManagedDraftBoundary } from './ManagedDraftBoundary';
import { BOUNDARY_RETRY_MS } from './useBoundaryData';

const example = loadExampleConfig();
const unreachable = () => new ApiError(502, 'control_plane_unreachable', 't', {});

const timers = ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] as const;
beforeEach(() => {
  clearHeldDraft();
  vi.useFakeTimers({ toFake: [...timers] });
});
afterEach(() => {
  vi.useRealTimers();
  clearHeldDraft();
});
const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

function Probe() {
  return (
    <>
      <p data-testid="source">{useDraftSource().kind}</p>
      <DraftUnavailable />
    </>
  );
}

function mount(role: 'viewer' | 'editor', over: Parameters<typeof fakeManagedApi>[0]) {
  const api = fakeManagedApi({ getDraft: async () => draftRead({ document: example }), getRevision: async (_s, g) => ({ ...revision(g), document: example }), ...over }, role);
  const holder = { current: null as (() => HoldResult) | null };
  render(
    <ManagedDraftBoundary session={fakeSessionValue({ api, role })} holder={holder}>
      <Probe />
    </ManagedDraftBoundary>,
  );
  return api;
}

describe('the boundary reads again when a read failed', () => {
  it('retries a viewer whose first read failed by itself, soon, and the page recovers', async () => {
    const getRevision = vi.fn().mockRejectedValueOnce(unreachable()).mockImplementation(async (_s: string, g: number) => ({ ...revision(g), document: example }));
    mount('viewer', { getRevision });
    await tick(0);
    expect(screen.getByTestId('source')).toHaveTextContent('none');
    expect(screen.getByText('The current revision could not be read.')).toBeInTheDocument();
    expect(getRevision).toHaveBeenCalledTimes(1);
    await tick(BOUNDARY_RETRY_MS - 1);
    expect(getRevision).toHaveBeenCalledTimes(1);
    await tick(1);
    expect(getRevision).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('source')).toHaveTextContent('revision');
    expect(screen.queryByText('The current revision could not be read.')).toBeNull();
  });

  it('retries an editor the same way, and waits longer after each failure, never past a minute', async () => {
    const getDraft = vi.fn().mockRejectedValue(unreachable());
    mount('editor', { getDraft });
    await tick(0);
    expect(getDraft).toHaveBeenCalledTimes(1);
    await tick(BOUNDARY_RETRY_MS);
    expect(getDraft).toHaveBeenCalledTimes(2);
    // The second wait is twice the first.
    await tick(BOUNDARY_RETRY_MS * 2 - 1);
    expect(getDraft).toHaveBeenCalledTimes(2);
    await tick(1);
    expect(getDraft).toHaveBeenCalledTimes(3);
    await tick(10 * 60_000);
    const calls = getDraft.mock.calls.length;
    await tick(60_000);
    expect(getDraft.mock.calls.length).toBe(calls + 1);
  });

  it('stops reading after the first answer', async () => {
    const getRevision = vi.fn().mockRejectedValueOnce(unreachable()).mockImplementation(async (_s: string, g: number) => ({ ...revision(g), document: example }));
    const api = mount('viewer', { getRevision });
    await tick(0);
    await tick(BOUNDARY_RETRY_MS);
    expect(screen.getByTestId('source')).toHaveTextContent('revision');
    const reads = { revision: getRevision.mock.calls.length, set: api.getSet.mock.calls.length };
    await tick(30 * 60_000);
    expect(getRevision.mock.calls.length).toBe(reads.revision);
    expect(api.getSet.mock.calls.length).toBe(reads.set);
  });

  it('reads again at once when Try again is pressed, without waiting for the timer', async () => {
    const getRevision = vi.fn().mockRejectedValueOnce(unreachable()).mockImplementation(async (_s: string, g: number) => ({ ...revision(g), document: example }));
    mount('viewer', { getRevision });
    await tick(0);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await tick(0);
    expect(getRevision).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('source')).toHaveTextContent('revision');
  });
});
