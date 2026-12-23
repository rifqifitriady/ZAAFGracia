import { createContext, useContext, type ReactNode } from 'react';
import type { GatewayConfig } from '../contract/native-config';

/** Makes the draft that example mode starts from; each call returns a fresh copy. */
export type ExampleSeed = () => GatewayConfig;

/** Null means the small bundled example (`loadExampleConfig`), which is what the tests start from. */
const ExampleSeedContext = createContext<ExampleSeed | null>(null);

export function ExampleSeedProvider({ seed, children }: { seed: ExampleSeed | null; children: ReactNode }) {
  return <ExampleSeedContext.Provider value={seed}>{children}</ExampleSeedContext.Provider>;
}

export function useExampleSeed(): ExampleSeed | null {
  return useContext(ExampleSeedContext);
}
