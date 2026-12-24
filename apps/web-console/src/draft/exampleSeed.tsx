import { createContext, useContext, useMemo, useState, type ReactNode } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { strings } from '../i18n/strings';
import { loadExampleConfig } from './example';
import styles from './exampleSeed.module.css';

/** Makes the draft that example mode starts from (a fresh copy each time); may load it on demand. */
export type ExampleSeed = () => Promise<GatewayConfig>;

/** How long example mode waits for its seed before it settles for the small example. */
export const SEED_TIMEOUT_MS = 10_000;

/** Null means the small bundled example (`loadExampleConfig`), which is what the tests start from. */
const ExampleSeedContext = createContext<ExampleSeed | null>(null);

/** The seed, or the small example if it fails or does not answer in time. `onFallback` says that it happened. */
function withFallback(seed: ExampleSeed, onFallback: () => void): ExampleSeed {
  return () =>
    new Promise<GatewayConfig>((resolve) => {
      let settled = false;
      const settle = (config: GatewayConfig, fellBack: boolean) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (fellBack) onFallback();
        resolve(config);
      };
      const timer = setTimeout(() => settle(loadExampleConfig(), true), SEED_TIMEOUT_MS);
      seed().then(
        (config) => settle(config, false),
        () => settle(loadExampleConfig(), true),
      );
    });
}

export function ExampleSeedProvider({ seed, children }: { seed: ExampleSeed | null; children: ReactNode }) {
  // Both are tied to the seed they were about, so a new seed starts with no notice. (A seed is a function, so
  // it is set through an updater.)
  const [fellBackFor, setFellBackFor] = useState<ExampleSeed | null>(null);
  const [dismissedFor, setDismissedFor] = useState<ExampleSeed | null>(null);
  const guarded = useMemo(() => (seed ? withFallback(seed, () => setFellBackFor(() => seed)) : null), [seed]);
  const fellBack = seed !== null && fellBackFor === seed;
  const dismissed = dismissedFor === seed;
  return (
    <ExampleSeedContext.Provider value={guarded}>
      {children}
      {fellBack && !dismissed ? (
        <div role="status" className={styles.notice}>
          <span>{strings.local.demoUnavailable}</span>
          <button type="button" className={styles.dismiss} onClick={() => setDismissedFor(() => seed)}>
            {strings.local.demoUnavailableDismiss}
          </button>
        </div>
      ) : null}
    </ExampleSeedContext.Provider>
  );
}

export function useExampleSeed(): ExampleSeed | null {
  return useContext(ExampleSeedContext);
}
