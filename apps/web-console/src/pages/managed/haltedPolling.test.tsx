import { act, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { managedStrings } from '../../i18n/managed';
import { fakeManagedApi, rolloutDetail } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';
import { ROLLOUT_POLL_MS } from './RolloutDetailPage';

const ID = '33333333-3333-4333-8333-333333333333';
const PATH = `/sets/payments/configuration/rollouts/${ID}`;
const reading = (rollout: ReturnType<typeof rolloutDetail>) => async () => ({ rollout, etag: `"${rollout.version}"`, serverNow: null });

beforeEach(() => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] }));
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

describe('a halted rollout', () => {
  it('is read every 5 s for as long as it is halted, because an administrator can still promote it', async () => {
    const api = fakeManagedApi({ getRollout: reading(rolloutDetail({ state: 'halted', version: 5, halt_reason: [{ node_id: 'a', code: 'BAD', pointer: '' }] })) }, 'admin');
    renderManaged(PATH, api);
    await tick(0);
    await tick(ROLLOUT_POLL_MS * 6);
    expect(api.getRollout.mock.calls.length).toBe(7);
  });

  it('turns into the promoted state, announced once, when another administrator force-promotes it, and then settles', async () => {
    let current = rolloutDetail({ state: 'halted', version: 5, halt_reason: [{ node_id: 'a', code: 'BAD', pointer: '' }] });
    const api = fakeManagedApi({ getRollout: async () => ({ rollout: current, etag: `"${current.version}"`, serverNow: null }) }, 'viewer');
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByText(managedStrings.rollout.explain.halted)).toBeInTheDocument();
    current = rolloutDetail({ state: 'promoted', version: 6, promoted_by: 'ada-admin', counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 } });
    await tick(ROLLOUT_POLL_MS);
    expect(screen.queryByText(managedStrings.rollout.explain.halted)).toBeNull();
    const announced = screen.getAllByRole('status').filter((el) => el.classList.contains('visually-hidden')).map((el) => el.textContent).join('|');
    expect(announced).toContain('Promoted');
    const calls = api.getRollout.mock.calls.length;
    await tick(ROLLOUT_POLL_MS * 4);
    expect(api.getRollout.mock.calls.length).toBe(calls); // promoted with every node on the target: settled
  });
});
