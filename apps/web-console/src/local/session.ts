import { createContext, useContext } from 'react';
import type { ConsoleContext } from '../api/types';

/** The signed-in local console session. Null in example mode. */
export interface LocalSession {
  user: string;
  context: ConsoleContext;
  logout: () => void;
}

export const LocalSessionContext = createContext<LocalSession | null>(null);

export function useLocalSession(): LocalSession | null {
  return useContext(LocalSessionContext);
}
