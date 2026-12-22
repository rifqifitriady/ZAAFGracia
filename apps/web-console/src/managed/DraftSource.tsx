import { createContext, useContext } from 'react';

/** Where the pages inside a set get their configuration: the draft (editors), the current revision (viewers), or nothing. */
export type DraftSource = { kind: 'draft' } | { kind: 'revision'; generation: number } | { kind: 'none' };

const NONE: DraftSource = { kind: 'none' };
const SourceContext = createContext<DraftSource>(NONE);

export const DraftSourceProvider = SourceContext.Provider;

export function useDraftSource(): DraftSource {
  return useContext(SourceContext);
}
