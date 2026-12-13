import { createContext, useContext, type ReactNode } from 'react';
import type { ConsoleApi } from './client';

/** Null means example mode: no local console API is configured (U1 behaviour, and most tests). */
const ApiContext = createContext<ConsoleApi | null>(null);

export function ApiProvider({ api, children }: { api: ConsoleApi | null; children: ReactNode }) {
  return <ApiContext.Provider value={api}>{children}</ApiContext.Provider>;
}

export function useConsoleApi(): ConsoleApi | null {
  return useContext(ApiContext);
}
