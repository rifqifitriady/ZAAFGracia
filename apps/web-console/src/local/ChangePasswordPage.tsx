import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { ApiError, type ConsoleApi } from '../api/client';
import type { SessionInfo } from '../api/types';
import { strings } from '../i18n/strings';
import { Button } from '../ui/Button';
import f from '../ui/forms.module.css';
import styles from './AuthPage.module.css';
import { AuthLayout } from './AuthLayout';
import { changePasswordFailure, type AuthFailure, type PasswordField } from './authErrors';
import { MAX_PASSWORD_LENGTH } from './LoginPage';
import { useLockout } from './useLockout';

const t = strings.auth;
const MIN_LENGTH = 12;

export function ChangePasswordPage({
  api,
  user,
  onChanged,
  onLogout,
  onSessionEnded,
  voluntary = false,
  onCancel,
}: {
  api: ConsoleApi;
  /** The signed-in user, for password managers (hidden username field). */
  user: string;
  /** Resolves once the console is ready; the button stays busy until then. */
  onChanged: (session: SessionInfo) => Promise<void>;
  onLogout: () => void;
  /** The session ended while on this page (401): back to sign-in. */
  onSessionEnded: () => void;
  /** Opened from the user menu rather than forced: other wording, and Cancel instead of Log out. */
  voluntary?: boolean;
  /** Voluntary only: back to the console without changing anything. */
  onCancel?: () => void;
}) {
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [confirm, setConfirm] = useState('');
  const [failure, setFailure] = useState<AuthFailure<PasswordField> | null>(null);
  const [busy, setBusy] = useState(false);
  const lockout = useLockout();
  const rulesId = useId();
  const errorId = useId();
  const headingRef = useRef<HTMLHeadingElement>(null);
  const errorRef = useRef<HTMLParagraphElement>(null);
  const currentRef = useRef<HTMLInputElement>(null);
  const newRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);

  // A new page: start screen readers and keyboard users at its heading.
  useEffect(() => headingRef.current?.focus(), []);
  // The field to fix gets focus (its aria-describedby reads the error); otherwise the error itself.
  useEffect(() => {
    if (!failure) return;
    const fields = { current: currentRef, new: newRef, confirm: confirmRef };
    (failure.field ? fields[failure.field].current : errorRef.current)?.focus();
  }, [failure]);

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy || lockout.locked) return;
    if (next.length < MIN_LENGTH) return setFailure({ message: t.tooShort, field: 'new' });
    if (next !== confirm) return setFailure({ message: t.mismatch, field: 'confirm' });
    setBusy(true);
    setFailure(null);
    try {
      await onChanged(await api.changePassword(current, next));
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) return onSessionEnded();
      const found = changePasswordFailure(error);
      setFailure(found);
      if (found.lockSeconds) lockout.start(found.lockSeconds);
    } finally {
      setBusy(false);
    }
  };

  const fieldProps = (field: PasswordField, help?: string) => ({
    type: 'password',
    className: f.input,
    required: true,
    maxLength: MAX_PASSWORD_LENGTH,
    'aria-invalid': failure?.field === field || undefined,
    'aria-describedby': [help, failure?.field === field ? errorId : undefined].filter(Boolean).join(' ') || undefined,
  });

  return (
    <AuthLayout>
      <form className={styles.card} onSubmit={onSubmit}>
        <h1 ref={headingRef} tabIndex={-1} className={styles.title}>
          {voluntary ? t.changeVoluntaryTitle : t.changeTitle}
        </h1>
        <p className={styles.intro}>{voluntary ? t.changeVoluntaryIntro : t.changeIntro}</p>
        {/* Lets password managers store the new password under the right username. */}
        <input type="text" name="username" autoComplete="username" value={user} readOnly hidden />
        <div className={f.field}>
          <label className={f.label} htmlFor="current-password">
            {t.currentPassword}
          </label>
          <input
            id="current-password"
            ref={currentRef}
            {...fieldProps('current')}
            autoComplete="current-password"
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
            ref={newRef}
            {...fieldProps('new', rulesId)}
            autoComplete="new-password"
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
            ref={confirmRef}
            {...fieldProps('confirm')}
            autoComplete="new-password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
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
          {busy ? t.changing : t.change}
        </Button>
        {voluntary && onCancel ? (
          <Button variant="quiet" onPress={onCancel}>
            {t.cancelChange}
          </Button>
        ) : (
          <Button variant="quiet" onPress={onLogout}>
            {strings.local.logout}
          </Button>
        )}
      </form>
    </AuthLayout>
  );
}
