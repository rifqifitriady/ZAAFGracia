import { useCallback, useState } from 'react';
import { strings } from '../i18n/strings';

/**
 * Shared behaviour for forms whose save can be blocked by an invalid field. On a blocked submit,
 * `block` moves focus to the first invalid field (so its aria-describedby error is read) and
 * sets a polite status message. `clear` empties the message; call it on the next edit so
 * individual keystrokes are never announced. Render `status` once inside the form.
 */
export function useBlockedSubmit() {
  const [message, setMessage] = useState('');
  const block = useCallback((field: HTMLElement | null, reason: string) => {
    field?.focus();
    setMessage(strings.form.saveBlocked(reason));
  }, []);
  const clear = useCallback(() => setMessage(''), []);
  const status = (
    <div role="status" aria-live="polite" className="visually-hidden">
      {message}
    </div>
  );
  return { block, clear, status };
}
