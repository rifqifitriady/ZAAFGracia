import { useId, useState, type FormEvent } from 'react';
import { ApiError, type ConsoleApi } from '../api/client';
import type { SessionInfo } from '../api/types';
import { strings } from '../i18n/strings';
import { Button } from '../ui/Button';
import f from '../ui/forms.module.css';
import styles from './AuthPage.module.css';

const t = strings.auth;

export function signInError(error: unknown): string {
  if (error instanceof ApiError && error.code === 'login_locked') {
    return t.locked(Number(error.body.retry_after ?? 30));
  }
  if (error instanceof ApiError && error.code === 'invalid_credentials') return t.invalidCredentials;
  return t.unexpected(error instanceof Error ? error.message : String(error));
}

export function LoginPage({
  api,
  notice,
  onSignedIn,
}: {
  api: ConsoleApi;
  notice?: string;
  onSignedIn: (session: SessionInfo) => void;
}) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const errorId = useId();

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onSignedIn(await api.login(username, password));
    } catch (failure) {
      setError(signInError(failure));
      setPassword('');
    } finally {
      setBusy(false);
    }
  };

  return (
    <main id="main" className={styles.page}>
      <form className={styles.card} onSubmit={onSubmit} aria-describedby={error ? errorId : undefined}>
        <p className={styles.brand}>{strings.product}</p>
        <h1 className={styles.title}>{t.signInTitle}</h1>
        <p className={styles.intro}>{t.signInIntro}</p>
        {notice && <p className={styles.notice}>{notice}</p>}
        <div className={f.field}>
          <label className={f.label} htmlFor="login-username">
            {t.username}
          </label>
          <input
            id="login-username"
            className={f.input}
            autoComplete="username"
            required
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
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>
        <div role="alert" id={errorId}>
          {error && <p className={styles.error}>{error}</p>}
        </div>
        <Button type="submit" variant="primary" isDisabled={busy}>
          {busy ? t.signingIn : t.signIn}
        </Button>
      </form>
    </main>
  );
}
