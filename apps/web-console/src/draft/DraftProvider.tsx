import { createContext, useContext, useMemo, useReducer, type Dispatch, type ReactNode } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { checkSchema, type SchemaIssue } from '../schema/schemaCheck';
import { loadExampleConfig } from './example';
import { draftReducer, initialDraftState, type DraftAction, type DraftState } from './reducer';

interface DraftContextValue extends DraftState {
  dispatch: Dispatch<DraftAction>;
  /** Structure-only schema issues for the current draft. Never semantic validation. */
  issues: SchemaIssue[];
}

const DraftContext = createContext<DraftContextValue | null>(null);

export function DraftProvider({
  children,
  initialConfig,
}: {
  children: ReactNode;
  initialConfig?: GatewayConfig;
}) {
  const [state, dispatch] = useReducer(
    draftReducer,
    initialConfig ?? loadExampleConfig(),
    initialDraftState,
  );
  const issues = useMemo(() => checkSchema(state.draft), [state.draft]);
  const value = useMemo(() => ({ ...state, dispatch, issues }), [state, issues]);
  return <DraftContext.Provider value={value}>{children}</DraftContext.Provider>;
}

export function useDraft(): DraftContextValue {
  const value = useContext(DraftContext);
  if (!value) throw new Error('useDraft must be used inside <DraftProvider>');
  return value;
}
