import { Activity, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useConsoleApi } from '../api/ApiContext';
import { ApiError, BackendUnavailable, endsSession, type ConsoleApi } from '../api/client';
import type { ConsoleContext, DraftResponse, ExplainRequest, SessionInfo } from '../api/types';
import { DraftProvider } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { AppShell } from '../shell/AppShell';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { createUnsavedForms, UnsavedFormsContext } from '../ui/unsavedForms';
import styles from './AuthPage.module.css';
import { ChangePasswordPage } from './ChangePasswordPage';
import { LocalSyncProvider } from './LocalSync';
import { LoginPage } from './LoginPage';
import { LocalSessionContext } from './session';

type Mode =
  | { kind: 'checking' }
  | { kind: 'example' }
  | { kind: 'signedOut'; notice?: string }
  | { kind: 'mustChange' }
  | { kind: 'ready'; context: ConsoleContext; draft: DraftResponse }
  | { kind: 'failed'; message: string };

/** Root of the route tree: example mode without an API (U1), otherwise the local console (U2). */
export function ConsoleRoot() {
  const api = useConsoleApi();
  if (!api) return <ExampleConsole />;
  return <LocalConsole api={api} />;
}

function ExampleConsole() {
  return (
    <DraftProvider>
      <AppShell />
    </DraftProvider>
  );
}

const message = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** After a successful sign-in or password change: the forced change, or the loaded console. */
async function modeAfterSignIn(api: ConsoleApi, session: SessionInfo): Promise<Mode> {
  if (session.must_change_password) return { kind: 'mustChange' };
  try {
    const [context, draft] = await Promise.all([api.getContext(), api.getDraft()]);
    return { kind: 'ready', context, draft };
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return { kind: 'signedOut', notice: strings.auth.sessionEnded };
    if (error instanceof ApiError && error.code === 'password_change_required') return { kind: 'mustChange' };
    return { kind: 'failed', message: message(error) };
  }
}

/** On start: GET /api/auth/session, then context and draft. No API answering means example mode. */
async function initialMode(api: ConsoleApi): Promise<Mode> {
  try {
    return await modeAfterSignIn(api, await api.getSession());
  } catch (error) {
    if (error instanceof BackendUnavailable) return { kind: 'example' };
    if (error instanceof ApiError && error.status === 401) return { kind: 'signedOut' };
    return { kind: 'failed', message: message(error) };
  }
}

type Lost = 'signedOut' | 'mustChange';

function createFlag() {
  let value = false;
  return { get: () => value, set: (next: boolean) => void (value = next) };
}

/**
 * A session that ends mid-use (expired, or `zaaf-console reset-password`) returns to sign-in. Only the
 * calls made with a session are guarded: a 401 from `login` is a wrong password, not a lost session.
 */
function guardSession(api: ConsoleApi, onLost: (kind: Lost) => void): ConsoleApi {
  const guard =
    <A extends unknown[], R>(call: (...args: A) => Promise<R>) =>
    async (...args: A): Promise<R> => {
      try {
        return await call(...args);
      } catch (error) {
        if (endsSession(error)) onLost(error instanceof ApiError && error.status === 401 ? 'signedOut' : 'mustChange');
        throw error;
      }
    };
  return {
    getSession: () => api.getSession(),
    login: (username, password) => api.login(username, password),
    logout: () => api.logout(),
    changePassword: (current, next) => api.changePassword(current, next),
    getContext: guard(() => api.getContext()),
    getDraft: guard(() => api.getDraft()),
    putDraft: guard((json: string, version: number) => api.putDraft(json, version)),
    validate: guard(() => api.validate()),
    explain: guard((request: ExplainRequest) => api.explain(request)),
  };
}

interface Loaded {
  /** Remounts the console when a fresh draft is loaded. */
  id: number;
  context: ConsoleContext;
  draft: DraftResponse;
}

interface State {
  mode: Mode;
  /**
   * The loaded console. It stays mounted (hidden) while the user signs in again after the session
   * ended, so unsaved edits, open forms and the save queue survive; only logout drops it.
   */
  loaded: Loaded | null;
  /** The hidden console holds edits the server does not have. */
  heldUnsaved: boolean;
}

function LocalConsole({ api }: { api: ConsoleApi }) {
  const [state, setState] = useState<State>({ mode: { kind: 'checking' }, loaded: null, heldUnsaved: false });
  const [forms] = useState(createUnsavedForms);
  const [confirmLogout, setConfirmLogout] = useState(false);
  // Whether the draft holds edits the server does not have (reported by LocalSyncProvider).
  const [draftUnsaved] = useState(createFlag);
  const loads = useRef(0);
  const focusMainOnResume = useRef(false);
  const { mode, loaded, heldUnsaved } = state;

  const show = useCallback((next: Mode) => {
    if (next.kind === 'ready') {
      const id = ++loads.current;
      setState({ mode: next, loaded: { id, context: next.context, draft: next.draft }, heldUnsaved: false });
    } else {
      setState((s) => ({ ...s, mode: next }));
    }
  }, []);

  const onLost = useCallback(
    (kind: Lost) => {
      const unsaved = draftUnsaved.get() || forms.any();
      setState((s) => {
        const held = s.heldUnsaved || (s.loaded !== null && s.mode.kind === 'ready' && unsaved);
        const notice = held ? strings.auth.sessionEndedKept : strings.auth.sessionEnded;
        return { ...s, mode: kind === 'signedOut' ? { kind, notice } : { kind }, heldUnsaved: held };
      });
    },
    [forms, draftUnsaved],
  );
  const guarded = useMemo(() => guardSession(api, onLost), [api, onLost]);
  const onUnsavedChange = draftUnsaved.set;

  useEffect(() => {
    let active = true;
    void initialMode(api).then((next) => {
      if (active) show(next);
    });
    return () => {
      active = false;
    };
  }, [api, show]);

  // While the user signs in again, the hidden console's own guards are paused.
  const holding = loaded !== null && mode.kind !== 'ready' && heldUnsaved;
  useEffect(() => {
    if (!holding) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [holding]);

  useEffect(() => {
    if (mode.kind === 'ready' && focusMainOnResume.current) {
      focusMainOnResume.current = false;
      document.getElementById('main')?.focus();
    }
  }, [mode.kind]);

  const signedIn = useCallback(
    async (session: SessionInfo) => {
      if (loaded && !session.must_change_password) {
        // Back to the console that was held: its autosave replays the unsaved edits.
        focusMainOnResume.current = true;
        setState((s) => ({ ...s, mode: { kind: 'ready', context: s.loaded!.context, draft: s.loaded!.draft }, heldUnsaved: false }));
        return;
      }
      show(await modeAfterSignIn(api, session));
    },
    [api, loaded, show],
  );

  const logout = useCallback(() => {
    setConfirmLogout(false);
    void api
      .logout()
      .catch(() => undefined)
      .then(() => setState({ mode: { kind: 'signedOut' }, loaded: null, heldUnsaved: false }));
  }, [api]);
  // From the change-password page the console may still hold unsaved edits: ask first.
  const logoutFromAuthPage = useCallback(() => (heldUnsaved ? setConfirmLogout(true) : logout()), [heldUnsaved, logout]);

  let page: ReactNode = null;
  switch (mode.kind) {
    case 'checking':
      page = (
        <main id="main" className={styles.page}>
          <p role="status">{strings.local.connecting}</p>
        </main>
      );
      break;
    case 'example':
      return <ExampleConsole />;
    case 'signedOut':
      page = <LoginPage api={api} notice={mode.notice} onSignedIn={signedIn} />;
      break;
    case 'mustChange':
      page = <ChangePasswordPage api={api} onChanged={signedIn} onLogout={logoutFromAuthPage} />;
      break;
    case 'failed':
      page = (
        <main id="main" className={styles.page}>
          <div className={styles.card}>
            <p role="alert" className={styles.error}>
              {strings.local.loadFailed(mode.message)}
            </p>
            <Button variant="primary" onPress={() => void initialMode(api).then(show)}>
              {strings.local.retry}
            </Button>
          </div>
        </main>
      );
      break;
    case 'ready':
      break;
  }

  return (
    <>
      {page}
      {loaded && (
        <Activity key={loaded.id} mode={mode.kind === 'ready' ? 'visible' : 'hidden'}>
          <UnsavedFormsContext.Provider value={forms}>
            <LocalSessionContext.Provider value={{ user: loaded.context.user, context: loaded.context, logout }}>
              <DraftProvider initialConfig={loaded.draft.draft} base={loaded.draft.base}>
                <LocalSyncProvider api={guarded} initialVersion={loaded.draft.version} onUnsavedChange={onUnsavedChange}>
                  <AppShell />
                </LocalSyncProvider>
              </DraftProvider>
            </LocalSessionContext.Provider>
          </UnsavedFormsContext.Provider>
        </Activity>
      )}
      <ConfirmDialog
        isOpen={confirmLogout}
        title={strings.local.logoutConfirmTitle}
        body={strings.local.logoutConfirmBody}
        confirmLabel={strings.local.logoutConfirm}
        cancelLabel={strings.local.logoutCancel}
        tone="danger"
        onConfirm={logout}
        onCancel={() => setConfirmLogout(false)}
      />
    </>
  );
}
