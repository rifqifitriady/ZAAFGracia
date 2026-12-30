import { describe, expect, it, vi } from 'vitest';
import { ApiError, type ConsoleApi } from '../api/client';
import { fakeApi } from '../test/fakeApi';
import { guardSession } from './guardSession';

const ID = '00000000-0000-4000-8000-00000000000a';

/** Every U3 call with its arguments: each must be guarded, live traffic (U3c) included. */
const CALLS: Array<[keyof ConsoleApi, (api: ConsoleApi) => Promise<unknown>]> = [
  ['getDiff', (api) => api.getDiff()],
  ['getRuntime', (api) => api.getRuntime()],
  ['apply', (api) => api.apply(1, ID, { password: 'pw' })],
  ['getApplyOperation', (api) => api.getApplyOperation(ID)],
  ['rollback', (api) => api.rollback('1700000000001-aaaaaaaaaaaa', 3, ID, {})],
  ['getHistory', (api) => api.getHistory()],
  ['getActivity', (api) => api.getActivity({ kind: 'apply' })],
  ['adoptLive', (api) => api.adoptLive(2, ID)],
  ['getTraffic', (api) => api.getTraffic('15m')],
  ['getTrafficHistory', (api) => api.getTrafficHistory('orders')],
];

describe('guardSession', () => {
  it.each(CALLS)('%s returns to sign-in on a 401 and rethrows', async (name, call) => {
    const api = fakeApi();
    const lost = new ApiError(401, 'unauthenticated', 'Sign in', {});
    vi.mocked(api[name]).mockRejectedValue(lost);
    const onLost = vi.fn();
    await expect(call(guardSession(api, onLost))).rejects.toBe(lost);
    expect(onLost).toHaveBeenCalledWith('signedOut');
  });

  it.each(CALLS)('%s sends a forced password change to that page', async (name, call) => {
    const api = fakeApi();
    vi.mocked(api[name]).mockRejectedValue(new ApiError(403, 'password_change_required', 'x', {}));
    const onLost = vi.fn();
    await expect(call(guardSession(api, onLost))).rejects.toBeInstanceOf(ApiError);
    expect(onLost).toHaveBeenCalledWith('mustChange');
  });

  it.each(CALLS)('%s keeps the session on a 403 re-auth answer and passes the arguments through', async (name, call) => {
    const api = fakeApi();
    const reauth = new ApiError(403, 'reauth_required', 'x', {});
    vi.mocked(api[name]).mockRejectedValue(reauth);
    const onLost = vi.fn();
    await expect(call(guardSession(api, onLost))).rejects.toBe(reauth);
    expect(onLost).not.toHaveBeenCalled();
    await call(api).catch(() => undefined);
    expect(vi.mocked(api[name]).mock.calls[0]).toEqual(vi.mocked(api[name]).mock.calls[1]);
  });
});
