import { ApiError } from '../api/client';
import type { ManagedApi, ReadOptions } from './ManagedApi';
import { isSessionEnded } from './managedErrors';

export interface GuardHooks {
  /** The console server answered 401: the session is gone. */
  onSessionEnded: () => void;
  /**
   * The control plane answered 403: the role may have changed, refetch `/me`. `poll` says the failing call was
   * a background read, so the refetch must carry the poll mark too (it must not restart the idle timer).
   */
  onForbidden: (call: { poll: boolean }) => void;
}

/** The read options are the last argument of every call; `poll: true` there marks a background read. */
const isPoll = (args: unknown[]): boolean => {
  const last = args[args.length - 1];
  return typeof last === 'object' && last !== null && (last as ReadOptions).poll === true;
};

/**
 * Wraps every call that needs a session. Only a 401 from the console server ends the session; a 403
 * from the control plane never does (it may mean the role changed, so the roles are refetched).
 * `getSession` and `logout` are not guarded: the first is the check itself, the second ends it on purpose.
 */
export function guardManaged(api: ManagedApi, hooks: GuardHooks): ManagedApi {
  const guard =
    <A extends unknown[], R>(call: (...args: A) => Promise<R>) =>
    async (...args: A): Promise<R> => {
      try {
        return await call(...args);
      } catch (error) {
        if (isSessionEnded(error)) hooks.onSessionEnded();
        else if (error instanceof ApiError && error.status === 403) hooks.onForbidden({ poll: isPoll(args) });
        throw error;
      }
    };
  type Args<K extends keyof ManagedApi> = Parameters<ManagedApi[K]>;
  // Every argument is passed on as it came, the read options (the poll mark) included.
  return {
    getSession: (...args: Args<'getSession'>) => api.getSession(...args),
    logout: (...args: Args<'logout'>) => api.logout(...args),
    getMe: guard((...args: Args<'getMe'>) => api.getMe(...args)),
    listSets: guard((...args: Args<'listSets'>) => api.listSets(...args)),
    getSet: guard((...args: Args<'getSet'>) => api.getSet(...args)),
    listRevisions: guard((...args: Args<'listRevisions'>) => api.listRevisions(...args)),
    getRevision: guard((...args: Args<'getRevision'>) => api.getRevision(...args)),
    listRollouts: guard((...args: Args<'listRollouts'>) => api.listRollouts(...args)),
    getRollout: guard((...args: Args<'getRollout'>) => api.getRollout(...args)),
    getPolicy: guard((...args: Args<'getPolicy'>) => api.getPolicy(...args)),
    listNodes: guard((...args: Args<'listNodes'>) => api.listNodes(...args)),
    listAudit: guard((...args: Args<'listAudit'>) => api.listAudit(...args)),
    getDraft: guard((...args: Args<'getDraft'>) => api.getDraft(...args)),
    putDraft: guard((...args: Args<'putDraft'>) => api.putDraft(...args)),
    validateDraft: guard((...args: Args<'validateDraft'>) => api.validateDraft(...args)),
    publish: guard((...args: Args<'publish'>) => api.publish(...args)),
    rollback: guard((...args: Args<'rollback'>) => api.rollback(...args)),
    haltRollout: guard((...args: Args<'haltRollout'>) => api.haltRollout(...args)),
    promoteRollout: guard((...args: Args<'promoteRollout'>) => api.promoteRollout(...args)),
    putPolicy: guard((...args: Args<'putPolicy'>) => api.putPolicy(...args)),
    createSet: guard((...args: Args<'createSet'>) => api.createSet(...args)),
  };
}
