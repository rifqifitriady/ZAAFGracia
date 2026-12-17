import { ChevronDown, LogOut, Menu as MenuIcon, UserRound } from 'lucide-react';
import { Activity, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Button as AriaButton, Menu, MenuItem, MenuTrigger, Popover, type Key } from 'react-aria-components';
import { useNavigate } from 'react-router';
import { ApiError } from '../api/client';
import { managedStrings } from '../i18n/managed';
import { strings } from '../i18n/strings';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { AppShell } from '../shell/AppShell';
import { Sidebar } from '../shell/Sidebar';
import { Avatar } from '../shell/UserMenu';
import headerStyles from '../shell/Header.module.css';
import userStyles from '../shell/UserMenu.module.css';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { DisabledWithReason } from './DisabledWithReason';
import { guardManaged } from './guard';
import { ManagedSessionContext, makeCanAtLeast, roleOn, type ManagedEnv, type ManagedSessionValue } from './ManagedContext';
import type { ReadOptions } from './ManagedApi';
import { describeProblem, isRetryable, isSessionEnded } from './managedErrors';
import { rootNavigation, setNavigation } from './managedNav';
import { LOGIN_PATH, safeLoginUrl, safeLogoutUrl, setHref } from './safeUrl';
import { roleName } from '../pages/managed/roleLabel';
import { cleanText, UntrustedText } from './untrusted';
import type { ManagedRole, ManagedSession, Me, SetSummary } from './types';
import styles from './Managed.module.css';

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

/** The sign-in link: the console server's `login_url` with `return` set to the page the user was on. */
export function loginHref(loginUrl: string, location: Pick<Location, 'pathname' | 'search'>): string {
  const { pathname } = location;
  // The sign-in route itself is not a page to come back to, and only a path of this site can be one.
  const here = pathname === '/signin' || !pathname.startsWith('/') || pathname.startsWith('//') || pathname.includes('\\');
  const params = new URLSearchParams(location.search);
  params.delete('error');
  const rest = params.toString();
  const back = here ? '/' : `${pathname}${rest ? `?${rest}` : ''}`;
  return `${loginUrl}?${new URLSearchParams({ return: back }).toString()}`;
}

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
  const [accessError, setAccessError] = useState<unknown>(null);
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
        if (isSessionEnded(error)) setEnded(true);
        else {
          accessFailures.set(accessFailures.get() + 1);
          setAccessError(error);
        }
        return false;
      }
    },
    [env, lastRefetch, accessFailures],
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
  const onSessionEnded = useCallback(() => setEnded(true), []);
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
  if (setName !== null && !selected) return ended ? <SessionEndedPanel /> : <SetNotFoundPage name={setName} />;
  const role: ManagedRole | null = selected ? roleOn(mode.me, selected.id) : mode.me.global_role;

  const value: ManagedSessionValue = {
    api: guarded,
    subject: mode.session.subject,
    display: mode.session.display,
    me: mode.me,
    sets: mode.sets,
    set: selected,
    role,
    isGlobalAdmin: mode.me.global_role === 'admin',
    refreshAccess,
    accessError,
    assign: env.assign,
    logout,
    canAtLeast: makeCanAtLeast(role),
  };
  const entries = selected ? setNavigation(role) : rootNavigation;

  return (
    <>
      {ended && <SessionEndedPanel />}
      <Activity mode={ended ? 'hidden' : 'visible'}>
        <ManagedSessionContext.Provider value={value}>
          <AppShell
            sidebar={(variant, onNavigate) => <Sidebar entries={entries} variant={variant} onNavigate={onNavigate} />}
            header={(onOpenMenu) => <ManagedHeader value={value} onOpenMenu={onOpenMenu} signingOut={signingOut} />}
            banners={
              <>
                {accessError !== null && <AccessStaleBanner error={accessError} onRefresh={() => void refreshAccess()} />}
                {signOutFailed && (
                  <p role="alert" className={styles.problem}>
                    {t.signIn.signOutFailed}
                  </p>
                )}
              </>
            }
          />
        </ManagedSessionContext.Provider>
      </Activity>
    </>
  );
}

function AccessStaleBanner({ error, onRefresh }: { error: unknown; onRefresh: () => void }) {
  // The identity provider being down has its own sentence (spec section 6.6); the page stays and the roles are retried.
  const idpDown = error instanceof ApiError && error.code === 'idp_unavailable';
  return (
    <div role="status" className={styles.banner}>
      <span>{idpDown ? t.problems.idp_unavailable : t.shell.accessStale}</span>
      <Button variant="secondary" onPress={onRefresh}>
        {t.shell.refreshAccess}
      </Button>
    </div>
  );
}

function SignInPage({ loginUrl, error, onRetry }: { loginUrl: string | null; error: string | null; onRetry: () => Promise<void> }) {
  const message = error ? (Object.hasOwn(t.signIn.errors, error) ? t.signIn.errors[error]! : t.signIn.unknownError) : null;
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.title}</h1>
        <p className={authStyles.intro}>{t.signIn.intro}</p>
        {message && (
          <p role="alert" className={authStyles.error}>
            {message}
          </p>
        )}
        {loginUrl === null ? (
          <Button variant="primary" onPress={() => void onRetry()}>
            {t.signIn.retry}
          </Button>
        ) : (
          <a className={styles.signInLink} href={loginHref(loginUrl, window.location)}>
            {t.signIn.button}
          </a>
        )}
      </div>
    </AuthLayout>
  );
}

function SessionEndedPanel() {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.sessionEndedTitle}</h1>
        <p role="alert" className={authStyles.notice}>
          {t.signIn.sessionEnded}
        </p>
        <a className={styles.signInLink} href={loginHref(LOGIN_PATH, window.location)}>
          {t.signIn.signInAgain}
        </a>
      </div>
    </AuthLayout>
  );
}

function FailedPage({ message, onRetry }: { message: string; onRetry: () => Promise<void> }) {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.failedTitle}</h1>
        <p role="alert" className={authStyles.error}>
          {t.signIn.loadFailed(message)}
        </p>
        <Button variant="primary" onPress={() => void onRetry()}>
          {t.signIn.retry}
        </Button>
      </div>
    </AuthLayout>
  );
}

function SetNotFoundPage({ name }: { name: string }) {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.shell.setNotFoundTitle}</h1>
        {/* The name came from the address bar: control and bidirectional characters are replaced, and it is cut. */}
        <p className={authStyles.intro}>{t.shell.setNotFound([...cleanText(name)].slice(0, 100).join(''))}</p>
        <a className={styles.signInLink} href="/">
          {t.shell.backToSets}
        </a>
      </div>
    </AuthLayout>
  );
}

function ManagedHeader({ value, onOpenMenu, signingOut }: { value: ManagedSessionValue; onOpenMenu: () => void; signingOut: boolean }) {
  const roleText = value.role ? roleName(value.role) : t.roles.none;
  const navigate = useNavigate();
  const onAction = (key: Key) => {
    // My access is a page of the set the user is in (or of the root): the router's basename already says which.
    if (key === 'access') void navigate('/settings');
    if (key === 'logout') void value.logout();
  };
  return (
    <header className={headerStyles.header}>
      <div className={headerStyles.topBar}>
        <button type="button" className={headerStyles.menuButton} onClick={onOpenMenu}>
          <MenuIcon aria-hidden="true" />
          <span className="visually-hidden">{strings.nav.openMenu}</span>
        </button>
        <div className={headerStyles.context}>
          <p className={headerStyles.workspace}>{t.shell.workspace}</p>
          <div className={headerStyles.badges}>
            <label className={styles.switcher}>
              <span className="visually-hidden">{t.shell.setSwitcher}</span>
              <select
                value={value.set?.name ?? ''}
                onChange={(event) => value.assign(setHref(event.target.value))}
              >
                <option value="">{t.shell.allSets}</option>
                {value.sets.map((s) => (
                  <option key={s.id} value={s.name}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>
            {(value.set || value.role) && <Badge tone="primary">{t.shell.roleOnSet(roleText)}</Badge>}
          </div>
        </div>
        <div className={headerStyles.user}>
          <MenuTrigger>
            <AriaButton className={userStyles.trigger} isDisabled={signingOut}>
              <Avatar name={value.display} />
              <span className={userStyles.text}>
                <span className={userStyles.name}>
                  <span className="visually-hidden">{strings.shell.signedInAs}</span> <UntrustedText value={value.display} />
                </span>
              </span>
              <ChevronDown aria-hidden="true" className={userStyles.chevron} />
            </AriaButton>
            <Popover className={userStyles.popover} placement="bottom end" offset={8}>
              <Menu className={userStyles.menu} aria-label={t.shell.userMenu} onAction={onAction}>
                <MenuItem id="access" className={userStyles.item} textValue={t.shell.myAccess}>
                  <UserRound aria-hidden="true" />
                  {t.shell.myAccess}
                </MenuItem>
                <MenuItem id="logout" className={userStyles.item} textValue={t.signIn.signOut}>
                  <LogOut aria-hidden="true" />
                  {t.signIn.signOut}
                </MenuItem>
              </Menu>
            </Popover>
          </MenuTrigger>
        </div>
      </div>
      {value.set && (
        <div className={headerStyles.draftBar}>
          <div className={headerStyles.actions}>
            <DisabledWithReason variant="primary" reason={value.canAtLeast('publisher') ? t.shell.publishUnavailable : t.roles.requires('publisher', value.role ?? 'none')}>
              {t.shell.publish}
            </DisabledWithReason>
          </div>
        </div>
      )}
    </header>
  );
}
