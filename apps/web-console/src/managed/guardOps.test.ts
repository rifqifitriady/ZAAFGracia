import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { fakeManagedApi } from '../test/fakeManagedApi';
import { guardManaged } from './guard';

const calls = {
  haltRollout: (api: ReturnType<typeof guardManaged>) => api.haltRollout('c', 's', 'r', 1),
  promoteRollout: (api: ReturnType<typeof guardManaged>) => api.promoteRollout('c', 's', 'r', 1),
  rollback: (api: ReturnType<typeof guardManaged>) => api.rollback('c', 's', { generation: 1, currentGeneration: 2, draftVersion: null }),
  putPolicy: (api: ReturnType<typeof guardManaged>) => api.putPolicy('c', 's', { canarySoakSeconds: 0, maxStaleSeconds: null, version: 1 }),
} as const;

describe.each(Object.entries(calls))('the guard around %s', (name, run) => {
  it('ends the session on a 401 session_expired and never on a 403', async () => {
    const onSessionEnded = vi.fn();
    const onForbidden = vi.fn();
    const ended = guardManaged(fakeManagedApi({ [name]: async () => { throw new ApiError(401, 'session_expired', '', {}, null); } } as never), { onSessionEnded, onForbidden });
    await expect(run(ended)).rejects.toBeInstanceOf(ApiError);
    expect(onSessionEnded).toHaveBeenCalledTimes(1);
    const refused = guardManaged(fakeManagedApi({ [name]: async () => { throw new ApiError(403, 'step_up_required', '', {}, null); } } as never), { onSessionEnded, onForbidden });
    await expect(run(refused)).rejects.toBeInstanceOf(ApiError);
    expect(onSessionEnded).toHaveBeenCalledTimes(1);
    expect(onForbidden).toHaveBeenCalledWith({ poll: false });
  });
});
