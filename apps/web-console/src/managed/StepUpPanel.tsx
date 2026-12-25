import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import styles from './Managed.module.css';
import { useRequiredManaged } from './ManagedContext';

const t = opsStrings.stepUp;

/**
 * What a dialog shows when the action needs a recent sign-in: one button, and what is true about the unsaved edits. Every dialog
 * renders this panel and none calls `startStepUp` itself, so the sentence about the edits is said in one place. When the edits
 * could not be kept, the first press said so and did not go; the button then reads "Sign in anyway". A form that holds nothing
 * across the redirect passes `keepsEdits={false}`: the panel then makes no claim that edits are kept.
 */
export function StepUpPanel({ keepsEdits = true }: { keepsEdits?: boolean } = {}) {
  const session = useRequiredManaged();
  const hold = session.stepUpHold;
  const lost = hold === 'too_large' || hold === 'unavailable' ? hold : null;
  return (
    <div role="group" aria-label={t.title} className={styles.notice}>
      <p>
        <strong>{t.title}</strong>
      </p>
      <p>{t.body}</p>
      {lost === null ? (
        keepsEdits && <p className={styles.muted}>{t.draftKept}</p>
      ) : (
        <p role="alert">{t.holdFailed[lost]}</p>
      )}
      <Button variant="primary" onPress={session.startStepUp}>
        {lost === null ? t.start : t.startAnyway}
      </Button>
    </div>
  );
}
