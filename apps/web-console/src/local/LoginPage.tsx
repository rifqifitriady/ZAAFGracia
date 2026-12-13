import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import type { ConsoleApi } from '../api/client';
import type { SessionInfo } from '../api/types';
import { strings } from '../i18n/strings';
import { Button } from '../ui/Button';
import f from '../ui/forms.module.css';
import styles from './AuthPage.module.css';
import { signInFailure, type AuthFailure } from './authErrors';
import { useLockout } from './useLockout';

const t = strings.auth;

export const MAX_USERNAME_LENGTH = 128;
export const MAX_PASSWORD_LENGTH = 1024;

export function LoginPage({
  api,
  notice,
  onSignedIn,
}: {
  api: ConsoleApi;
  notice?: string;
  /** Resolves once the next page (password change or console) is ready; the button stays busy until then. */
  onSignedIn: (session: SessionInfo) => Promise<void>;
}) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [failure, setFailure] = useState<AuthFailure<'username'> | null>(null);
  const [busy, setBusy] = useState(false);
  const lockout = useLockout();
  const errorId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const usernameRef = useRef<HTMLInputElement>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);

  // A new page: start screen readers and keyboard users at its heading.
  useEffect(() => headingRef.current?.focus(), []);
  // The field to fix gets focus (its aria-describedby reads the error); otherwise the error itself.
  useEffect(() => {
    if (failure) (failure.field ? usernameRef.current : errorRef.current)?.focus();
  }, [failure]);

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || lockout.locked) return;
    setBusy(true);
    setFailure(null);
    try {
      await onSignedIn(await api.login(username, password));
    } catch (error) {
      const next = signInFailure(error);
      setFailure(next);
      setPassword('');
      if (next.lockSeconds) lockout.start(next.lockSeconds);
    } finally {
      setBusy(false);
    }
  };

  const invalid = failure?.field === 'username';
  const described = invalid ? errorId : undefined;

  return (
    <main className={styles.page}>
      <form className={styles.card} onSubmit={onSubmit}>
        <p className={styles.brand}>{strings.product}</p>
        <h1 ref={headingRef} tabIndex={-1} className={styles.title}>
          {t.signInTitle}
        </h1>
        <p className={styles.intro}>{t.signInIntro}</p>
        {notice && <p className={styles.notice}>{notice}</p>}
        <div className={f.field}>
          <label className={f.label} htmlFor="login-username">
            {t.username}
          </label>
          <input
            id="login-username"
            ref={usernameRef}
            className={f.input}
            autoComplete="username"
            required
            maxLength={MAX_USERNAME_LENGTH}
            aria-invalid={invalid || undefined}
            aria-describedby={described}
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
        </div>
        <div className={f.field}>
          <label className={f.label} htmlFor="login-password">
            {t.password}
          </label>
          <input
            id="login-password"
            type="password"
            className={f.input}
            autoComplete="current-password"
            required
            maxLength={MAX_PASSWORD_LENGTH}
            aria-invalid={invalid || undefined}
            aria-describedby={described}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>
        <div role="alert">
          {failure && (
            <p ref={errorRef} id={errorId} tabIndex={-1} className={styles.error}>
              {failure.message}
            </p>
          )}
        </div>
        <Button type="submit" variant="primary" isDisabled={busy || lockout.locked}>
          {busy ? t.signingIn : t.signIn}
        </Button>
      </form>
    </main>
  );
}
