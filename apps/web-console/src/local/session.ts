import { createContext, useContext } from 'react';
import type { ConsoleContext } from '../api/types';

/**
 * What the signed-in user may do. U2 has one local user, who is the administrator; C1 (admin
 * authentication and RBAC) will supply real roles through the same field.
 */
export type ConsoleRole = 'administrator';

/** The signed-in local console session. Null in example mode. */
export interface LocalSession {
  user: string;
  role: ConsoleRole;
  context: ConsoleContext;
  logout: () => void;
  /** Opens the password change page; the console and its unsaved edits stay loaded behind it. */
  changePassword?: () => void;
}

export const LocalSessionContext = createContext<LocalSession | null>(null);

export function useLocalSession(): LocalSession | null {
  return useContext(LocalSessionContext);
}
