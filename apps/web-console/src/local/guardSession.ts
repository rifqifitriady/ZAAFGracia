import { ApiError, endsSession, type ActivityQuery, type ConsoleApi } from '../api/client';
import type { ApplyOptions, ExplainRequest, TrafficWindow } from '../api/types';

/** How a session ended: signed out (401), or a password change is required first. */
export type Lost = 'signedOut' | 'mustChange';

/**
 * A session that ends mid-use (expired, or `zaaf-console reset-password`) returns to sign-in. Only the
 * calls made with a session are guarded: a 401 from `login` is a wrong password, not a lost session.
 */
export function guardSession(api: ConsoleApi, onLost: (kind: Lost) => void): ConsoleApi {
  const guard =
    <A extends unknown[], R>(call: (...args: A) => Promise<R>) =>
    async (...args: A): Promise<R> => {
      try {
        return await call(...args);
      } catch (error) {
        if (endsSession(error)) onLost(error instanceof ApiError && error.status === 401 ? 'signedOut' : 'mustChange');
        throw error;
      }
    };
  return {
    getSession: () => api.getSession(),
    login: (username, password) => api.login(username, password),
    logout: () => api.logout(),
    changePassword: (current, next) => api.changePassword(current, next),
    getContext: guard(() => api.getContext()),
    getDraft: guard(() => api.getDraft()),
    putDraft: guard((json: string, version: number) => api.putDraft(json, version)),
    validate: guard(() => api.validate()),
    explain: guard((request: ExplainRequest) => api.explain(request)),
    getDiff: guard(() => api.getDiff()),
    getRuntime: guard(() => api.getRuntime()),
    // A 403 reauth_required / reauth_failed is not a lost session (endsSession ignores it).
    apply: guard((version: number, id: string, options?: ApplyOptions) => api.apply(version, id, options)),
    getApplyOperation: guard((id: string) => api.getApplyOperation(id)),
    rollback: guard((historyId: string, seq: number, id: string, options?: ApplyOptions) =>
      api.rollback(historyId, seq, id, options),
    ),
    getHistory: guard(() => api.getHistory()),
    getActivity: guard((query?: ActivityQuery) => api.getActivity(query)),
    adoptLive: guard((seq: number, id: string) => api.adoptLive(seq, id)),
    getTraffic: guard((window: TrafficWindow) => api.getTraffic(window)),
    getTrafficHistory: guard((route?: string) => api.getTrafficHistory(route)),
  };
}
