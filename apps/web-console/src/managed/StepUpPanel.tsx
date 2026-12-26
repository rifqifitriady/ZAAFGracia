import { useEffect } from 'react';
import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import styles from './Managed.module.css';
import { useRequiredManaged } from './ManagedContext';

const t = opsStrings.stepUp;

/**
 * What a dialog shows when the action needs a recent sign-in: one button, and what is true about the unsaved edits. Every dialog
 * renders this panel and none calls `startStepUp` itself, so the sentence about the edits is said in one place. When the edits
 * could not be kept, the first press said so and did not go; the button then reads "Sign in anyway". A form that holds nothing
 * across the redirect passes `keepsEdits={false}`: the panel then says, from the catalogue, that the entries are not kept and
 * that the form is closed when the person is back, and makes no claim that edits are kept.
 */
export function StepUpPanel({ keepsEdits = true }: { keepsEdits?: boolean } = {}) {
  const session = useRequiredManaged();
  const hold = session.stepUpHold;
  // A failed hold is about the edits of the moment the button was pressed. Once the panel is gone (the dialog was closed, the
  // edits may have been saved since) the next dialog must not repeat it.
  const { clearStepUpHold } = session;
  useEffect(() => clearStepUpHold, [clearStepUpHold]);
  const lost = hold === 'too_large' || hold === 'unavailable' ? hold : null;
  return (
    <div role="group" aria-label={t.title} className={styles.notice}>
      <p>
        <strong>{t.title}</strong>
      </p>
      <p>{keepsEdits ? t.body : t.bodyInline}</p>
      {lost === null ? keepsEdits && <p className={styles.muted}>{t.draftKept}</p> : <p role="alert">{t.holdFailed[lost]}</p>}
      {!keepsEdits && <p className={styles.muted}>{t.editsNotKept}</p>}
      <Button variant="primary" onPress={session.startStepUp}>
        {lost === null ? t.start : t.startAnyway}
      </Button>
    </div>
  );
}
