import { managedStrings } from '../../i18n/managed';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import card from '../../ui/Card.module.css';

/** Review & publish: publishing arrives with U3m-b; until then the tab says so and the button says why. */
export function ReviewTab() {
  const { session } = useManagedSet();
  const reason = session.canAtLeast('publisher')
    ? managedStrings.shell.publishUnavailable
    : managedStrings.roles.requires('publisher', session.role ?? 'none');
  return (
    <section className={`${card.card} ${styles.stack}`}>
      <p>{managedStrings.config.reviewIntro}</p>
      <DisabledWithReason variant="primary" reason={reason}>
        {managedStrings.shell.publish}
      </DisabledWithReason>
    </section>
  );
}
