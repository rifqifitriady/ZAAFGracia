import { Clock } from 'lucide-react';
import { strings } from '../i18n/strings';
import type { NavItem } from '../shell/nav';
import { Badge } from '../ui/Badge';
import card from '../ui/Card.module.css';
import { PageHeader } from '../ui/PageHeader';
import styles from './PlannedPage.module.css';

/** Template for navigation areas that have no real flow yet. No actions, by design. */
export function PlannedPage({ item }: { item: NavItem }) {
  if (!item.planned) throw new Error(`${item.path} is not a planned page`);
  return (
    <>
      <PageHeader
        title={item.label}
        badges={
          <Badge tone="neutral" icon={<Clock aria-hidden="true" />}>
            {strings.planned.badge}
          </Badge>
        }
      />
      <section className={`${card.card} ${styles.body}`}>
        <p className={styles.intro}>{strings.planned.intro}</p>
        <h2 className={card.cardTitle}>{strings.planned.willDo}</h2>
        <p>{item.planned.description}</p>
        <h2 className={card.cardTitle}>{strings.planned.prerequisites}</h2>
        <p>{item.planned.prerequisites}</p>
      </section>
    </>
  );
}
