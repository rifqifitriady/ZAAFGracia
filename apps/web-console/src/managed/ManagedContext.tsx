import { createContext, useContext, type ReactNode } from 'react';
import type { HoldResult } from './heldDraft';
import type { ManagedApi } from './ManagedApi';
import { canAtLeast } from './roles';
import type { ManagedRole, Me, SetSummary } from './types';

/** What the page needs from the outside: the API, and how to leave the single-page app (full navigation). */
export interface ManagedEnv {
  api: ManagedApi;
  assign: (url: string) => void;
}

const EnvContext = createContext<ManagedEnv | null>(null);

/** Null means this is not the managed console (local or example mode): `ConsoleRoot` checks it first. */
export function ManagedEnvProvider({ env, children }: { env: ManagedEnv | null; children: ReactNode }) {
  return <EnvContext.Provider value={env}>{children}</EnvContext.Provider>;
}

export function useManagedEnv(): ManagedEnv | null {
  return useContext(EnvContext);
}

/** The signed-in managed session (the `useLocalSession` pattern): null outside managed mode. */
export interface ManagedSessionValue {
  /** Calls through the guard: a 401 ends the session, a 403 refreshes the roles. */
  api: ManagedApi;
  subject: string;
  display: string;
  /** The CSRF token of this session, sent with every write (`X-CSRF-Token`). Never stored, never put in a URL. */
  csrfToken: string;
  me: Me;
  sets: SetSummary[];
  /** The deployment set of the URL (`/sets/<name>`); null on the pages outside a set. */
  set: SetSummary | null;
  /** The role on the selected set; at the root, the global role. Null: no role. */
  role: ManagedRole | null;
  isGlobalAdmin: boolean;
  /** Refetches `/me` and the set list (after a 403, on focus after 5 minutes, "Refresh my access"). True when the roles were read. */
  refreshAccess: () => Promise<boolean>;
  /**
   * How the last "Refresh my access" the person asked for ended, on this address; 'idle' on any other address. It lives in the
   * root, not in the page, because a promotion from viewer to editor replaces the page while the draft loads.
   */
  accessOutcome: 'idle' | 'refreshed' | 'failed';
  reportAccessOutcome: (outcome: 'refreshed' | 'failed') => void;
  /** The data of the last access refresh failed: shown as stale. */
  accessError: unknown;
  assign: (url: string) => void;
  logout: () => Promise<void>;
  /** When the last sign-in or step-up stops being recent enough for a dangerous action (ISO time); read at load. */
  stepUpUntil: string;
  /**
   * Saves the unsaved edits in this tab, then goes to the identity provider and comes back to this page (spec D5). When the
   * edits cannot be kept (`stepUpHold` becomes 'too_large' or 'unavailable') it does not go: the next press does.
   */
  startStepUp: () => void;
  /** What keeping the unsaved edits came to at the last press of `startStepUp`; 'none' until a press found edits that could not be kept. */
  stepUpHold: HoldResult;
  /** Forgets `stepUpHold`: the panel calls it when it goes away, so the next dialog starts from what is true then. */
  clearStepUpHold: () => void;
  canAtLeast: (required: ManagedRole) => boolean;
}

export const ManagedSessionContext = createContext<ManagedSessionValue | null>(null);

/** For managed pages, which only render inside the managed root. */
export function useRequiredManaged(): ManagedSessionValue {
  const value = useContext(ManagedSessionContext);
  if (!value) throw new Error('This page must be inside the managed console');
  return value;
}

/** The selected set; the pages inside a set only render when one is selected. */
export function useManagedSet(): { session: ManagedSessionValue; set: SetSummary } {
  const session = useRequiredManaged();
  if (!session.set) throw new Error('This page needs a selected deployment set');
  return { session, set: session.set };
}

export const roleOn = (me: Me, setId: string): ManagedRole | null => me.set_roles.find((entry) => entry.set_id === setId)?.role ?? null;

export const makeCanAtLeast = (role: ManagedRole | null) => (required: ManagedRole) => canAtLeast(role, required);
