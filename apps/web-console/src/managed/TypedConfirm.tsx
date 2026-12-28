import { useId } from 'react';
import { opsStrings } from '../i18n/managedOps';
import forms from '../ui/forms.module.css';
import styles from './Managed.module.css';

const t = opsStrings.typed;

/** The typed name matches the set name exactly (case, spaces and all). An empty set name never matches. */
export const typedMatches = (name: string, typed: string): boolean => name !== '' && typed === name;

/**
 * The confirmation field of D12: a visible label that names the set, and the sentence that says why the confirm button is
 * disabled. The button points at `reasonId` with `aria-describedby`.
 */
export function TypedConfirm({ name, value, onChange, reasonId = 'typed-reason' }: { name: string; value: string; onChange: (value: string) => void; reasonId?: string }) {
  const field = useId();
  return (
    <div className={styles.stack}>
      <label htmlFor={field}>{t.label(name)}</label>
      <input
        id={field}
        className={forms.input}
        type="text"
        value={value}
        autoComplete="off"
        autoCapitalize="off"
        spellCheck={false}
        aria-describedby={reasonId}
        onChange={(event) => onChange(event.target.value)}
      />
      <span id={reasonId} className={styles.disabledReason}>
        {t.reason}
      </span>
    </div>
  );
}
