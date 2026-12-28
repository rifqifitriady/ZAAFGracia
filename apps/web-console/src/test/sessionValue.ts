import { makeCanAtLeast, type ManagedSessionValue } from '../managed/ManagedContext';
import type { ManagedApi } from '../managed/ManagedApi';
import type { ManagedRole } from '../managed/types';
import { fakeManagedApi, meWith, OTHER_SET_ID, SET_ID, setSummary } from './fakeManagedApi';

/** A `ManagedSessionValue` for a test that mounts one component, with the fake API unless one is given. */
export function fakeSessionValue(
  over: Partial<ManagedSessionValue> & { role?: ManagedRole | null; api?: ManagedApi } = {},
): ManagedSessionValue {
  const { role = 'editor', api = fakeManagedApi({}, role), ...rest } = over;
  const set = setSummary();
  return {
    api,
    subject: 'user-1',
    display: 'Vera Viewer',
    csrfToken: 'csrf-1',
    me: meWith(role),
    sets: [set, setSummary({ id: OTHER_SET_ID, name: 'search', generation: 0, draft_version: 0 })],
    set,
    role,
    isGlobalAdmin: false,
    refreshAccess: async () => true,
    accessOutcome: 'idle',
    reportAccessOutcome: () => undefined,
    accessError: null,
    assign: () => undefined,
    logout: async () => undefined,
    stepUpUntil: '2999-01-01T00:00:00Z',
    startStepUp: () => undefined,
    stepUpHold: 'none',
    clearStepUpHold: () => undefined,
    canAtLeast: makeCanAtLeast(role),
    ...rest,
  };
}

export { SET_ID };
