import { useId, useState, type FormEvent } from 'react';
import { ApiError, type ConsoleApi } from '../api/client';
import type { SessionInfo } from '../api/types';
import { strings } from '../i18n/strings';
import { Button } from '../ui/Button';
import f from '../ui/forms.module.css';
import styles from './AuthPage.module.css';
import { signInError } from './LoginPage';

const t = strings.auth;
const MIN_LENGTH = 12;

function changeError(error: unknown): string {
  if (error instanceof ApiError && error.code === 'invalid_current_password') return t.wrongCurrent;
  if (error instanceof ApiError && error.code === 'password_policy') return error.message;
  return signInError(error);
}

export function ChangePasswordPage({
  api,
  onChanged,
  onLogout,
}: {
  api: ConsoleApi;
  onChanged: (session: SessionInfo) => void;
  onLogout: () => void;
}) {
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirm, setConfirm] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const rulesId = useId();

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (next.length < MIN_LENGTH) return setError(t.tooShort);
    if (next !== confirm) return setError(t.mismatch);
    setBusy(true);
    setError(null);
    try {
      onChanged(await api.changePassword(current, next));
    } catch (failure) {
      setError(changeError(failure));
    } finally {
      setBusy(false);
    }
  };

  return (
    <main id="main" className={styles.page}>
      <form className={styles.card} onSubmit={onSubmit}>
        <p className={styles.brand}>{strings.product}</p>
        <h1 className={styles.title}>{t.changeTitle}</h1>
        <p className={styles.intro}>{t.changeIntro}</p>
        <div className={f.field}>
          <label className={f.label} htmlFor="current-password">
            {t.currentPassword}
          </label>
          <input
            id="current-password"
            type="password"
            className={f.input}
            autoComplete="current-password"
            required
            value={current}
            onChange={(e) => setCurrent(e.target.value)}
          />
        </div>
        <div className={f.field}>
          <label className={f.label} htmlFor="new-password">
            {t.newPassword}
          </label>
          <input
            id="new-password"
            type="password"
            className={f.input}
            autoComplete="new-password"
            required
            aria-describedby={rulesId}
            value={next}
            onChange={(e) => setNext(e.target.value)}
          />
          <span id={rulesId} className={f.help}>
            {t.passwordRules}
          </span>
        </div>
        <div className={f.field}>
          <label className={f.label} htmlFor="confirm-password">
            {t.confirmPassword}
          </label>
          <input
            id="confirm-password"
            type="password"
            className={f.input}
            autoComplete="new-password"
            required
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
          />
        </div>
        <div role="alert">{error && <p className={styles.error}>{error}</p>}</div>
        <Button type="submit" variant="primary" isDisabled={busy}>
          {busy ? t.changing : t.change}
        </Button>
        <Button variant="quiet" onPress={onLogout}>
          {strings.local.logout}
        </Button>
      </form>
    </main>
  );
}
