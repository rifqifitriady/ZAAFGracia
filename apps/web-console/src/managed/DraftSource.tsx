import { createContext, useContext } from 'react';
import type { GatewayConfig } from '../contract/native-config';

/**
 * Where the pages inside a set get their configuration: the draft (editors), the current revision (viewers), or
 * nothing. An editor whose draft cannot be had is told so in the page area (`failed`, `unopenable`), never by
 * replacing the shell: the read-only pages must stay reachable (a roll back may be what the person came for).
 */
export type DraftSource =
  | { kind: 'draft' }
  | { kind: 'revision'; generation: number }
  | { kind: 'none' }
  /** The draft could not be read; `retry` reads it again (it is also retried by itself). */
  | { kind: 'failed'; error: unknown; retry: () => void }
  /** The control plane holds no draft, or one the editors cannot open: the person chooses where it starts. */
  | {
      kind: 'unopenable';
      reason: 'empty' | 'shape';
      example: GatewayConfig;
      /** The current revision as a configuration the editors can open; null when there is none. */
      revision: GatewayConfig | null;
      generation: number;
      onStart: (config: GatewayConfig) => void;
    };

const NONE: DraftSource = { kind: 'none' };
const SourceContext = createContext<DraftSource>(NONE);

export const DraftSourceProvider = SourceContext.Provider;

export function useDraftSource(): DraftSource {
  return useContext(SourceContext);
}

/** True when there is no draft to work on and the page area says why (the two kinds `DraftUnavailable` draws). */
export function isUnavailable(source: DraftSource): boolean {
  return source.kind === 'failed' || source.kind === 'unopenable';
}
