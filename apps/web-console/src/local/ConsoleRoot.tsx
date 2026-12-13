import { useCallback, useEffect, useMemo, useState } from 'react';
import { useConsoleApi } from '../api/ApiContext';
import { ApiError, BackendUnavailable, type ConsoleApi } from '../api/client';
import type { ConsoleContext, DraftResponse, SessionInfo } from '../api/types';
import { DraftProvider } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { AppShell } from '../shell/AppShell';
import { Button } from '../ui/Button';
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

/** A session that ends mid-use (expired, or `zaaf-console reset-password`) returns to sign-in. */
function guardSession(api: ConsoleApi, onLost: (next: Mode) => void): ConsoleApi {
  const wrap =
    <A extends unknown[], R>(call: (...args: A) => Promise<R>) =>
    async (...args: A): Promise<R> => {
      try {
        return await call(...args);
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) onLost({ kind: 'signedOut', notice: strings.auth.sessionEnded });
        if (error instanceof ApiError && error.code === 'password_change_required') onLost({ kind: 'mustChange' });
        throw error;
      }
    };
  return {
    getSession: wrap(api.getSession),
    login: wrap(api.login),
    logout: wrap(api.logout),
    changePassword: wrap(api.changePassword),
    getContext: wrap(api.getContext),
    getDraft: wrap(api.getDraft),
    putDraft: wrap(api.putDraft),
    validate: wrap(api.validate),
    explain: wrap(api.explain),
  };
}

function LocalConsole({ api }: { api: ConsoleApi }) {
  const [mode, setMode] = useState<Mode>({ kind: 'checking' });
  const guarded = useMemo(() => guardSession(api, setMode), [api]);

  useEffect(() => {
    let active = true;
    void initialMode(api).then((next) => {
      if (active) setMode(next);
    });
    return () => {
      active = false;
    };
  }, [api]);

  const signedIn = useCallback((session: SessionInfo) => void modeAfterSignIn(api, session).then(setMode), [api]);
  const logout = useCallback(() => {
    void api
      .logout()
      .catch(() => undefined)
      .then(() => setMode({ kind: 'signedOut' }));
  }, [api]);

  switch (mode.kind) {
    case 'checking':
      return (
        <main id="main" className={styles.page}>
          <p role="status">{strings.local.connecting}</p>
        </main>
      );
    case 'example':
      return <ExampleConsole />;
    case 'signedOut':
      return <LoginPage api={api} notice={mode.notice} onSignedIn={signedIn} />;
    case 'mustChange':
      return <ChangePasswordPage api={api} onChanged={signedIn} onLogout={logout} />;
    case 'failed':
      return (
        <main id="main" className={styles.page}>
          <div className={styles.card}>
            <p role="alert" className={styles.error}>
              {strings.local.loadFailed(mode.message)}
            </p>
            <Button variant="primary" onPress={() => void initialMode(api).then(setMode)}>
              {strings.local.retry}
            </Button>
          </div>
        </main>
      );
    case 'ready':
      return (
        <LocalSessionContext.Provider value={{ user: mode.context.user, context: mode.context, logout }}>
          <DraftProvider initialConfig={mode.draft.draft} base={mode.draft.base}>
            <LocalSyncProvider api={guarded} initialVersion={mode.draft.version}>
              <AppShell />
            </LocalSyncProvider>
          </DraftProvider>
        </LocalSessionContext.Provider>
      );
  }
}
