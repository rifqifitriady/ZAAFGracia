import { useId, type ReactNode } from 'react';
import buttons from '../ui/Button.module.css';
import styles from './Managed.module.css';

/**
 * A control the role cannot use, shown rather than hidden (spec section 7). It stays focusable
 * (`aria-disabled`, not `disabled`), does nothing when pressed and points at visible text that says why.
 */
export function DisabledWithReason({
  children,
  reason,
  variant = 'secondary',
}: {
  children: ReactNode;
  reason: string;
  variant?: 'primary' | 'secondary' | 'quiet' | 'danger';
}) {
  const id = useId();
  return (
    <span className={styles.disabledWrap}>
      <button
        type="button"
        aria-disabled="true"
        aria-describedby={id}
        className={`${buttons.button} ${buttons[variant]} ${styles.disabledControl}`}
        onClick={(event) => event.preventDefault()}
      >
        {children}
      </button>
      <span id={id} className={styles.disabledReason}>
        {reason}
      </span>
    </span>
  );
}
