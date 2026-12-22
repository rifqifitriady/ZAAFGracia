import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { ApiError, endsSession, type ConsoleApi } from '../api/client';
import type { ExplainRequest, ExplainResponse, ValidationResult } from '../api/types';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import type { SchemaIssue } from '../schema/schemaCheck';

/** Wait after the last edit before the draft is sent to the server. */
export const AUTOSAVE_DELAY_MS = 800;

/** The four calls the sync needs; the local console's `ConsoleApi` has them, and so does the managed adapter. */
export type DraftSyncApi = Pick<ConsoleApi, 'getDraft' | 'putDraft' | 'validate' | 'explain'>;

/**
 * Thrown by an api's `getDraft` when the server holds a draft the editors cannot open (a managed set whose draft is
 * not shaped like a configuration). It carries the version the server holds, so that a save conflict can still be
 * resolved: the edits are never stuck behind a draft nobody can read.
 */
export class ServerDraftUnreadable extends Error {
  constructor(
    readonly version: number,
    message: string,
  ) {
    super(message);
    this.name = 'ServerDraftUnreadable';
  }
}

/** What the server "holds" when it has no document: never equal to the JSON of a draft, so the draft is unsaved. */
const NO_DOCUMENT = '';

export type SaveStatus = 'saved' | 'pending' | 'saving' | 'conflict' | 'error';

export type ValidationState =
  | { state: 'idle' }
  | { state: 'running' }
  | { state: 'done'; result: ValidationResult }
  | { state: 'failed'; message: string };

export interface LocalSync {
  saveStatus: SaveStatus;
  /** Why the last save failed (status 'error'). */
  saveError: string | null;
  /** The server version the browser's draft is based on. */
  serverVersion: number;
  /** Saves now if needed. Resolves with the saved version, or null after a conflict or error. */
  flush: () => Promise<number | null>;
  /** Conflict: replace the browser draft with the server draft. Resolves true when resolved. */
  reloadServerDraft: () => Promise<boolean>;
  /** Conflict: save the browser draft over the server draft. Resolves true when saved. */
  overwriteServerDraft: () => Promise<boolean>;
  /** A conflict resolution is running; both resolutions are refused until it ends. */
  resolving: boolean;
  /** Why the last conflict resolution could not load the server draft. */
  resolveError: string | null;
  validation: ValidationState;
  /** True when `validation` is a result for exactly the draft the browser shows. */
  validationIsCurrent: boolean;
  validate: () => Promise<void>;
  /** Rust compiler errors for the current draft only; empty when the result is stale. */
  rustIssues: SchemaIssue[];
  /**
   * Set while a conflict cannot be resolved by reloading, because the server draft cannot be opened: the reason, in
   * plain words. Overwrite still works; `startFromBase` is the other way out.
   */
  unreadableServerDraft: string | null;
  /**
   * Only while `unreadableServerDraft` is set: replaces the browser draft with `base` (the current revision, or the
   * bundled example) and lets the autosave write it over the server draft. The caller asks for confirmation first,
   * because the browser edits are not kept. Resolves true when it did.
   */
  startFromBase: () => boolean;
  /** Saves, then asks gatewayd explain about the saved draft. */
  explain: (request: ExplainRequest) => Promise<ExplainResponse>;
}

const LocalSyncContext = createContext<LocalSync | null>(null);

/** Null in example mode. */
export function useLocalSync(): LocalSync | null {
  return useContext(LocalSyncContext);
}

/** Rust compiler errors to merge with schema issues in editors (empty in example mode or when stale). */
export function useRustIssues(): SchemaIssue[] {
  return useLocalSync()?.rustIssues ?? EMPTY;
}
const EMPTY: SchemaIssue[] = [];

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

interface Server {
  version: number;
  /** JSON of the draft as stored on the server at `version`. */
  json: string;
}

/**
 * Keeps the server draft in step with the browser draft: debounced PUT with If-Match, a conflict
 * state on 412 that never discards local input, and validation results tied to a version.
 *
 * When the session ends mid-save (401 or `password_change_required`) the edits stay unsaved here,
 * not failed: the local console hides this tree while the user signs in again, and the autosave
 * replays them with the same If-Match afterwards (a 412 then shows the conflict banner).
 *
 * With initialServerJson = null a draft the server does not hold yet is saved by the normal autosave.
 */
export function LocalSyncProvider({
  api,
  initialVersion,
  initialServerJson,
  onUnsavedChange,
  children,
}: {
  api: DraftSyncApi;
  initialVersion: number;
  /**
   * What the server holds at `initialVersion`. Omitted: the draft the browser starts with (local mode). A string:
   * that JSON. `null`: not known to be the browser draft (a managed set that never had a draft, or edits restored
   * after a sign-in), so the first autosave writes the browser draft with `If-Match` set to `initialVersion`; if the
   * server has moved on, the usual 412 conflict is shown. Read at mount only: a later change is ignored.
   */
  initialServerJson?: string | null;
  /** Told whether the browser holds edits the server does not have yet. */
  onUnsavedChange?: (unsaved: boolean) => void;
  children: ReactNode;
}) {
  const { draft, base, dispatch } = useDraft();
  const draftJson = useMemo(() => JSON.stringify(draft), [draft]);
  const startJson = initialServerJson === undefined ? draftJson : (initialServerJson ?? NO_DOCUMENT);
  const [server, setServer] = useState<Server>(() => ({ version: initialVersion, json: startJson }));
  const [phase, setPhase] = useState<'idle' | 'saving' | 'conflict' | 'error'>('idle');
  const [failure, setFailure] = useState<{ json: string; message: string } | null>(null);
  const [validation, setValidation] = useState<ValidationState>({ state: 'idle' });
  const [resolving, setResolving] = useState(false);
  const [resolveError, setResolveError] = useState<string | null>(null);
  const [unreadable, setUnreadable] = useState<string | null>(null);

  // Mutable mirror for the async save loop; written only in effects and callbacks.
  const sync = useRef({
    server: { version: initialVersion, json: startJson },
    conflict: false,
    resolving: false,
    inFlight: null as Promise<boolean> | null,
  });
  const latestJson = useRef(draftJson);
  useEffect(() => {
    latestJson.current = draftJson;
  }, [draftJson]);

  // The server version only ever increases, so an older answer (a late response) is ignored.
  const adopt = useCallback((next: Server): boolean => {
    if (next.version < sync.current.server.version) return false;
    sync.current.server = next;
    setServer(next);
    return true;
  }, []);

  const save = useCallback(async (): Promise<number | null> => {
    for (;;) {
      const state = sync.current;
      if (state.inFlight) {
        await state.inFlight;
        continue;
      }
      if (state.conflict) return null;
      const json = latestJson.current;
      if (json === state.server.json) return state.server.version;
      state.inFlight = (async () => {
        setPhase('saving');
        try {
          const { version } = await api.putDraft(json, state.server.version);
          if (!adopt({ version, json })) {
            // Cannot happen with a monotonic server; never loop on it, let the user choose instead.
            state.conflict = true;
            setPhase('conflict');
            return false;
          }
          setFailure(null);
          setPhase('idle');
          return true;
        } catch (error) {
          if (error instanceof ApiError && error.status === 412) {
            state.conflict = true;
            setPhase('conflict');
          } else if (endsSession(error)) {
            // Not a failed save: it is replayed after sign-in.
            setPhase('idle');
          } else {
            setFailure({ json, message: describe(error) });
            setPhase('error');
          }
          return false;
        }
      })();
      const ok = await state.inFlight;
      state.inFlight = null;
      if (!ok) return null;
    }
  }, [api, adopt]);

  // Autosave: one save AUTOSAVE_DELAY_MS after the last change. A failed save is retried on the
  // next change (or with Retry), not in a loop.
  useEffect(() => {
    if (phase === 'saving' || phase === 'conflict' || draftJson === server.json) return;
    if (phase === 'error' && failure?.json === draftJson) return;
    const timer = setTimeout(() => void save(), AUTOSAVE_DELAY_MS);
    return () => clearTimeout(timer);
  }, [draftJson, server.json, phase, failure, save]);

  // One resolution at a time: a second one (double click, Reload then Overwrite) is refused.
  const resolve = useCallback(
    async (keep: 'server' | 'mine'): Promise<boolean> => {
      const state = sync.current;
      if (state.resolving || !state.conflict) return false;
      state.resolving = true;
      setResolving(true);
      setResolveError(null);
      try {
        let fresh: Awaited<ReturnType<DraftSyncApi['getDraft']>>;
        try {
          fresh = await api.getDraft();
        } catch (error) {
          if (!(error instanceof ServerDraftUnreadable)) throw error;
          // The server holds something the editors cannot open. Its version is still known, so the edits can be
          // saved over it; they are never replaced without the user's say-so (`startFromBase`).
          if (!adopt({ version: error.version, json: NO_DOCUMENT })) return false;
          if (keep === 'server') {
            setUnreadable(error.message);
            return false;
          }
          state.conflict = false;
          setUnreadable(null);
          setPhase('idle');
          return (await save()) !== null;
        }
        if (!adopt({ version: fresh.version, json: JSON.stringify(fresh.draft) })) return false;
        state.conflict = false;
        setUnreadable(null);
        setPhase('idle');
        if (keep === 'server') {
          dispatch({ type: 'replace', draft: fresh.draft });
          return true;
        }
        return (await save()) !== null;
      } catch (error) {
        if (!endsSession(error)) setResolveError(describe(error));
        return false;
      } finally {
        state.resolving = false;
        setResolving(false);
      }
    },
    [api, adopt, dispatch, save],
  );
  const startFromBase = useCallback((): boolean => {
    const state = sync.current;
    if (!state.conflict || state.resolving || unreadable === null) return false;
    state.conflict = false;
    setUnreadable(null);
    setPhase('idle');
    dispatch({ type: 'replace', draft: base });
    return true;
  }, [unreadable, base, dispatch]);
  const reloadServerDraft = useCallback(() => resolve('server'), [resolve]);
  const overwriteServerDraft = useCallback(() => resolve('mine'), [resolve]);

  // An answer about a newer version than this tab knows means the server draft moved on elsewhere:
  // show the conflict now, not after the next edit's 412. This tab's own saves update
  // `sync.current.server` through `adopt`, so only a write from somewhere else gets here.
  const serverMovedOn = useCallback((version: number) => {
    const state = sync.current;
    if (version > state.server.version && !state.conflict) {
      state.conflict = true;
      setPhase('conflict');
    }
  }, []);

  const validate = useCallback(async () => {
    setValidation({ state: 'running' });
    const version = await save();
    if (version === null) return setValidation({ state: 'failed', message: strings.validation.notSaved });
    try {
      const result = await api.validate();
      setValidation({ state: 'done', result });
      serverMovedOn(result.version);
    } catch (error) {
      setValidation(endsSession(error) ? { state: 'idle' } : { state: 'failed', message: describe(error) });
    }
  }, [api, save, serverMovedOn]);

  const explain = useCallback(
    async (request: ExplainRequest) => {
      if ((await save()) === null) throw new Error(strings.validation.notSaved);
      const result = await api.explain(request);
      serverMovedOn(result.version);
      return result;
    },
    [api, save, serverMovedOn],
  );

  const synced = draftJson === server.json;
  const validationIsCurrent = validation.state === 'done' && synced && validation.result.version === server.version;
  const rustIssues = useMemo<SchemaIssue[]>(
    () =>
      validationIsCurrent && validation.state === 'done'
        ? validation.result.errors.map((e) => ({ ...e, source: 'rust' as const }))
        : EMPTY,
    [validation, validationIsCurrent],
  );
  const saveStatus: SaveStatus = phase !== 'idle' ? phase : synced ? 'saved' : 'pending';
  const unsaved = saveStatus !== 'saved';

  useEffect(() => {
    onUnsavedChange?.(unsaved);
  }, [unsaved, onUnsavedChange]);

  // Closing or reloading the tab would drop edits that are waiting, saving, failed or in conflict.
  useEffect(() => {
    if (!unsaved) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [unsaved]);

  const value = useMemo<LocalSync>(
    () => ({
      saveStatus,
      saveError: phase === 'error' ? (failure?.message ?? null) : null,
      serverVersion: server.version,
      flush: save,
      reloadServerDraft,
      overwriteServerDraft,
      resolving,
      resolveError,
      unreadableServerDraft: unreadable,
      startFromBase,
      validation,
      validationIsCurrent,
      validate,
      rustIssues,
      explain,
    }),
    [
      saveStatus,
      phase,
      failure,
      server.version,
      save,
      reloadServerDraft,
      overwriteServerDraft,
      resolving,
      resolveError,
      unreadable,
      startFromBase,
      validation,
      validationIsCurrent,
      validate,
      rustIssues,
      explain,
    ],
  );
  return <LocalSyncContext.Provider value={value}>{children}</LocalSyncContext.Provider>;
}
