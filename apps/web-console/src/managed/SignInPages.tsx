import { ApiError } from '../api/client';
import { managedStrings } from '../i18n/managed';
import { publishStrings } from '../i18n/managedPublish';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { Button } from '../ui/Button';
import type { HoldResult } from './heldDraft';
import { LOGIN_PATH } from './safeUrl';
import { cleanText } from './untrusted';
import styles from './Managed.module.css';

const t = managedStrings;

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

export function AccessStaleBanner({ error, onRefresh }: { error: unknown; onRefresh: () => void }) {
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

export function SignInPage({ loginUrl, error, onRetry }: { loginUrl: string | null; error: string | null; onRetry: () => Promise<void> }) {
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

export function SessionEndedPanel({ held = 'none' }: { held?: HoldResult }) {
  return (
    <AuthLayout note={t.signIn.panelNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.signIn.sessionEndedTitle}</h1>
        <p role="alert" className={authStyles.notice}>
          {t.signIn.sessionEnded}
        </p>
        {held !== 'none' && (
          <p role="status" className={authStyles.intro}>
            {publishStrings.held.sessionEnded[held]}
          </p>
        )}
        <a className={styles.signInLink} href={loginHref(LOGIN_PATH, window.location)}>
          {t.signIn.signInAgain}
        </a>
      </div>
    </AuthLayout>
  );
}

export function FailedPage({ message, onRetry }: { message: string; onRetry: () => Promise<void> }) {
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

export function SetNotFoundPage({ name }: { name: string }) {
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
