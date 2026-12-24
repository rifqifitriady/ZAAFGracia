import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import styles from './Managed.module.css';
import { useRequiredManaged } from './ManagedContext';

const t = opsStrings.stepUp;

/** What a dialog shows when the action needs a recent sign-in: one button, and the sentence that edits are kept. */
export function StepUpPanel() {
  const session = useRequiredManaged();
  return (
    <div role="group" aria-label={t.title} className={styles.notice}>
      <p>
        <strong>{t.title}</strong>
      </p>
      <p>{t.body}</p>
      <p className={styles.muted}>{t.draftKept}</p>
      <Button variant="primary" onPress={session.startStepUp}>
        {t.start}
      </Button>
    </div>
  );
}
