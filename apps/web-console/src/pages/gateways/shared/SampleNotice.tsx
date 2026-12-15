import { FlaskConical } from 'lucide-react';
import { useId } from 'react';
import { strings } from '../../../i18n/strings';
import { Badge } from '../../../ui/Badge';
import card from '../../../ui/Card.module.css';
import styles from './Shared.module.css';

const t = strings.gatewaysMenu.common;

/** The "Sample data" badge for a page header's `badges`. */
export function SampleBadge() {
  return (
    <Badge tone="warning" icon={<FlaskConical aria-hidden="true" />}>
      {t.sampleBadge}
    </Badge>
  );
}

/** The note under a sample page's header: the values are samples and nothing on the page is real. */
export function SampleNote({ area }: { area: string }) {
  return (
    <p role="note" className={styles.notice}>
      {t.sampleNote(area)}
    </p>
  );
}

/** What the page will do once its backend exists (the PlannedPage pattern), placed after the page content. */
export function WillDoCard({ description, prerequisites }: { description: string; prerequisites: string }) {
  const id = useId();
  return (
    <section className={`${card.card} ${styles.willDo}`} aria-labelledby={id}>
      <h2 id={id} className={card.cardTitle}>
        {strings.planned.willDo}
      </h2>
      <p>{description}</p>
      <h2 className={card.cardTitle}>{strings.planned.prerequisites}</h2>
      <p>{prerequisites}</p>
    </section>
  );
}
