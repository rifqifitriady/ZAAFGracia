import { loadExampleConfig } from '../draft/example';
import type { ManagedApi } from '../managed/ManagedApi';
import { draftRead } from './fakeManagedApi';

/**
 * What an editor's draft boundary reads first: a draft the editors can open. The default fake draft is not shaped like a
 * configuration, so a test that signs in as an editor or above and wants the shell around its page spreads this in.
 */
export const exampleDraftReads: Pick<ManagedApi, 'getDraft'> = {
  getDraft: async () => draftRead({ document: loadExampleConfig() }),
};
