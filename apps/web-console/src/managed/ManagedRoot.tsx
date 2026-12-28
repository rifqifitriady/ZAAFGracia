import { useLocation } from 'react-router';
import { Activity, type MutableRefObject, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError } from '../api/client';
import { managedStrings } from '../i18n/managed';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { LocalBanners } from '../local/LocalBanners';
import { AppShell } from '../shell/AppShell';
import { Sidebar } from '../shell/Sidebar';
import { guardManaged } from './guard';
import { clearHeldDraft, purgeHeldDraft, type HoldResult } from './heldDraft';
import { ManagedSessionContext, makeCanAtLeast, roleOn, type ManagedEnv, type ManagedSessionValue } from './ManagedContext';
import type { ReadOptions } from './ManagedApi';
import { describeProblem, isRetryable, isSessionEnded } from './managedErrors';
import { rootNavigation, setNavigation } from './managedNav';
import { LOGIN_PATH, safeLoginUrl, safeLogoutUrl } from './safeUrl';
import { StepUpNotice } from './StepUpNotice';
import { stepUpHref } from './stepUp';
import type { ManagedRole, ManagedSession, Me, SetSummary } from './types';
import styles from './Managed.module.css';
import { AccessStaleBanner, FailedPage, SessionEndedPanel, SetNotFoundPage, SignInPage } from './SignInPages';
import { ManagedDraftBoundary } from './ManagedDraftBoundary';
import { ManagedHeader } from './ManagedHeader';

export { loginHref } from './SignInPages';

const t = managedStrings;

/** The roles are refetched on focus after this long (spec section 6.3). */
export const ACCESS_REFETCH_AFTER_MS = 5 * 60_000;
/** A burst of 403s refetches the roles once. */
const FORBIDDEN_REFETCH_GAP_MS = 30_000;
/** After a failed refresh the roles are fetched again by themselves: 5 s, then twice as long, never past 60 s. */
const ACCESS_RETRY_BASE_MS = 5_000;
const ACCESS_RETRY_MAX_MS = 60_000;

type Mode =
  | { kind: 'checking' }
  /** `loginUrl` is null when the server named a sign-in address the page does not accept. */
  | { kind: 'signedOut'; loginUrl: string | null; error: string | null }
  | { kind: 'failed'; message: string }
  | { kind: 'ready'; session: ManagedSession; me: Me; sets: SetSummary[] };

function createCell() {
  let value = 0;
  return { get: () => value, set: (next: number) => void (value = next) };
}

async function loadAccess(env: ManagedEnv, options?: ReadOptions) {
  // A user's own read carries no options at all; a timer's read carries the poll mark.
  const args = options ? [options] : [];
  const [me, sets] = await Promise.all([env.api.getMe(...args), env.api.listSets(...args)]);
  return { me, sets: sets.items };
}

/** The route element of every managed page: sign-in, the session lifecycle, and the shell around the outlet. */
export function ManagedRoot({ env, setName }: { env: ManagedEnv; setName: string | null }) {
  const [mode, setMode] = useState<Mode>({ kind: 'checking' });
  const [ended, setEnded] = useState(false);
  // The draft boundary (Task 9) fills this with a function that keeps unsaved edits; it is called before the page is replaced.
  // A plain object in state rather than a `useRef`: the session callbacks below read it, and they are handed to the guard during render.
  const [endedOnce] = useState(createCell);
  const [holder] = useState<MutableRefObject<(() => HoldResult) | null>>(() => ({ current: null }));
  const [heldResult, setHeldResult] = useState<HoldResult>('none');
  // What the last press of "Sign in again" found out about keeping the unsaved edits; 'none' until it was pressed with edits to lose.
  const [stepUpHold, setStepUpHold] = useState<HoldResult>('none');
  const clearStepUpHold = useCallback(() => setStepUpHold('none'), []);
  /** The session is over: keep what the editors hold that the control plane does not, then replace the page. */
  const endSession = useCallback(() => {
    // Parallel 401s (an autosave and a refresh) end the session once: the second call must not hold again.
    if (endedOnce.get() === 1) return;
    endedOnce.set(1);
    setHeldResult(holder.current?.() ?? 'none');
    setEnded(true);
  }, [holder, endedOnce]);
  const [accessError, setAccessError] = useState<unknown>(null);
  // The outcome of the person's own "Refresh my access" belongs to the address it was asked on, and outlives the page: a promotion
  // from viewer to editor swaps the draft boundary, which replaces the page while the draft loads.
  const location = useLocation();
  const [reported, setReported] = useState<{ key: string; outcome: 'refreshed' | 'failed' } | null>(null);
  const accessOutcome = reported !== null && reported.key === location.key ? reported.outcome : 'idle';
  const reportAccessOutcome = useCallback((outcome: 'refreshed' | 'failed') => setReported({ key: location.key, outcome }), [location.key]);
  const [signingOut, setSigningOut] = useState(false);
  const [signOutFailed, setSignOutFailed] = useState(false);
  // How many refreshes of the roles failed in a row: the wait before the next one by itself grows with it.
  const [accessFailures] = useState(createCell);
  // When the roles were last refreshed: a closure cell, like the local console's flags.
  const [lastRefetch] = useState(createCell);
  const blurredAt = useRef<number | null>(null);
  const modeRef = useRef(mode);
  useEffect(() => {
    modeRef.current = mode;
  });
  // Edits kept in this tab for another person, or for too long, are removed as soon as a session is ready.
  const readySubject = mode.kind === 'ready' ? mode.session.subject : null;
  useEffect(() => {
    if (readySubject !== null) purgeHeldDraft({ subject: readySubject });
  }, [readySubject]);

  const load = useCallback(async (): Promise<Mode> => {
    try {
      const session = await env.api.getSession();
      const access = await loadAccess(env);
      return { kind: 'ready', session, ...access };
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        const code = new URLSearchParams(window.location.search).get('error');
        const loginUrl = safeLoginUrl(error.body.login_url, window.location.origin);
        return loginUrl === null ? { kind: 'signedOut', loginUrl: null, error: 'login_url_refused' } : { kind: 'signedOut', loginUrl, error: code };
      }
      return { kind: 'failed', message: describeProblem(error).text };
    }
  }, [env]);
  const retry = useCallback(async () => {
    setMode({ kind: 'checking' });
    setMode(await load());
  }, [load]);

  useEffect(() => {
    let active = true;
    void load().then((next) => {
      if (active) setMode(next);
    });
    return () => {
      active = false;
    };
  }, [load]);

  const refreshAccess = useCallback(
    async (options?: ReadOptions): Promise<boolean> => {
      lastRefetch.set(Date.now());
      try {
        const access = await loadAccess(env, options);
        accessFailures.set(0);
        setAccessError(null);
        setMode((m) => (m.kind === 'ready' ? { ...m, ...access } : m));
        return true;
      } catch (error) {
        // Only a 401 ends the session. A 503 from an identity provider that is down, or a control plane that
        // cannot be reached, keeps the page and its data: the roles are fetched again below.
        if (isSessionEnded(error)) endSession();
        else {
          accessFailures.set(accessFailures.get() + 1);
          setAccessError(error);
        }
        return false;
      }
    },
    [env, lastRefetch, accessFailures, endSession],
  );

  // A failed refresh that waiting can fix is tried again by itself, as a background read.
  useEffect(() => {
    if (accessError === null || ended || !isRetryable(accessError)) return;
    const asked = accessError instanceof ApiError && accessError.retryAfter !== null ? accessError.retryAfter * 1000 : 0;
    const backoff = ACCESS_RETRY_BASE_MS * 2 ** Math.min(Math.max(accessFailures.get() - 1, 0), 4);
    const wait = Math.min(Math.max(asked, backoff), ACCESS_RETRY_MAX_MS);
    // Like every poll, the retry waits for a visible tab: a hidden tab tries once it is shown again.
    let due = false;
    const fire = () => {
      if (document.visibilityState === 'hidden') due = true;
      else void refreshAccess({ poll: true });
    };
    const onVisible = () => {
      if (due && document.visibilityState === 'visible') {
        due = false;
        void refreshAccess({ poll: true });
      }
    };
    const timer = setTimeout(fire, wait);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [accessError, ended, refreshAccess, accessFailures]);

  const onForbidden = useCallback(
    ({ poll }: { poll: boolean }) => {
      // A 403 that answered a background read is followed by a background read: the refetch must not count as activity.
      if (Date.now() - lastRefetch.get() > FORBIDDEN_REFETCH_GAP_MS) void refreshAccess(poll ? { poll: true } : undefined);
    },
    [refreshAccess, lastRefetch],
  );
  const onSessionEnded = endSession;
  const guarded = useMemo(() => guardManaged(env.api, { onSessionEnded, onForbidden }), [env.api, onSessionEnded, onForbidden]);

  // Roles are refetched when the window gets focus after five minutes.
  useEffect(() => {
    const onBlur = () => void (blurredAt.current = Date.now());
    const onFocus = () => {
      const away = blurredAt.current;
      blurredAt.current = null;
      if (away !== null && Date.now() - away >= ACCESS_REFETCH_AFTER_MS && modeRef.current.kind === 'ready') void refreshAccess();
    };
    window.addEventListener('blur', onBlur);
    window.addEventListener('focus', onFocus);
    return () => {
      window.removeEventListener('blur', onBlur);
      window.removeEventListener('focus', onFocus);
    };
  }, [refreshAccess]);

  const csrf = mode.kind === 'ready' ? mode.session.csrf_token : '';
  const logout = useCallback(async () => {
    // Signing out removes the edits kept for the next sign-in.
    clearHeldDraft();
    setSigningOut(true);
    setSignOutFailed(false);
    let target = safeLogoutUrl(null);
    try {
      target = safeLogoutUrl(await env.api.logout(csrf));
    } catch (error) {
      // A 401 means the session is already gone, which is what was asked for. Anything else means it may not be.
      if (!isSessionEnded(error)) {
        setSigningOut(false);
        setSignOutFailed(true);
        return;
      }
    }
    if (!target.ok) {
      // The session is over, but the page does not go where the server pointed: it says so and offers sign-in.
      setSigningOut(false);
      setMode({ kind: 'signedOut', loginUrl: LOGIN_PATH, error: 'logout_url_refused' });
      return;
    }
    env.assign(target.url ?? '/');
  }, [env, csrf]);

  if (mode.kind === 'checking') {
    return (
      <AuthLayout note={t.signIn.panelNote}>
        <div className={authStyles.card} aria-busy="true">
          <h1 className={authStyles.title}>{t.signIn.bootTitle}</h1>
          <p role="status" className={authStyles.intro}>
            {t.signIn.checking}
          </p>
        </div>
      </AuthLayout>
    );
  }
  if (mode.kind === 'signedOut') return <SignInPage loginUrl={mode.loginUrl} error={mode.error} onRetry={retry} />;
  if (mode.kind === 'failed') return <FailedPage message={mode.message} onRetry={retry} />;

  const selected = setName === null ? null : (mode.sets.find((s) => s.name === setName) ?? null);
  if (setName !== null && !selected) return ended ? <SessionEndedPanel held={heldResult} /> : <SetNotFoundPage name={setName} />;
  const role: ManagedRole | null = selected ? roleOn(mode.me, selected.id) : mode.me.global_role;

  const value: ManagedSessionValue = {
    api: guarded,
    subject: mode.session.subject,
    display: mode.session.display,
    csrfToken: mode.session.csrf_token,
    me: mode.me,
    sets: mode.sets,
    set: selected,
    role,
    isGlobalAdmin: mode.me.global_role === 'admin',
    refreshAccess,
    accessOutcome,
    reportAccessOutcome,
    accessError,
    assign: env.assign,
    logout,
    stepUpUntil: mode.session.step_up_until,
    stepUpHold,
    clearStepUpHold,
    startStepUp: () => {
      // The same hold as an ended session: unsaved edits survive the redirect in this tab (spec section 6 item 4).
      const held = holder.current?.() ?? 'none';
      // Edits that could not be kept are not lost without being told: the first press only says so (the panel reads `stepUpHold`),
      // and the press after it goes on anyway.
      if ((held === 'too_large' || held === 'unavailable') && stepUpHold === 'none') {
        setStepUpHold(held);
        return;
      }
      env.assign(stepUpHref(window.location));
    },
    canAtLeast: makeCanAtLeast(role),
  };
  const entries = selected ? setNavigation(role) : rootNavigation;

  return (
    <>
      {ended && <SessionEndedPanel held={heldResult} />}
      <Activity mode={ended ? 'hidden' : 'visible'}>
        <ManagedSessionContext.Provider value={value}>
          <ManagedDraftBoundary session={value} holder={holder}>
            <AppShell
              sidebar={(variant, onNavigate) => <Sidebar entries={entries} variant={variant} onNavigate={onNavigate} />}
              header={(onOpenMenu) => <ManagedHeader value={value} onOpenMenu={onOpenMenu} signingOut={signingOut} />}
              banners={
                <>
                  <LocalBanners />
                  <StepUpNotice />
                  {accessError !== null && <AccessStaleBanner error={accessError} onRefresh={() => void refreshAccess()} />}
                  {signOutFailed && (
                    <p role="alert" className={styles.problem}>
                      {t.signIn.signOutFailed}
                    </p>
                  )}
                </>
              }
            />
          </ManagedDraftBoundary>
        </ManagedSessionContext.Provider>
      </Activity>
    </>
  );
}
