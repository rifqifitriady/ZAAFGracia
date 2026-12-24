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
  /**
   * No configuration to draw. `failure` is set when that is because the read failed (a viewer's current revision): it has the
   * same retries as `failed`, and the pages that draw the configuration offer Try again.
   */
  | { kind: 'none'; failure?: { error: unknown; retry: () => void } }
  /**
   * The draft (or the current revision it starts from) could not be read: `part` says which. `retry` reads again at once; the
   * boundary also reads again by itself, after 5 s and then after longer waits up to a minute, until one read answers.
   */
  | { kind: 'failed'; part: 'draft' | 'revision'; error: unknown; retry: () => void }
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

/** True when there is no configuration to work on and the page area says why (what `DraftUnavailable` draws). */
export function isUnavailable(source: DraftSource): boolean {
  return source.kind === 'failed' || source.kind === 'unopenable' || (source.kind === 'none' && source.failure !== undefined);
}
