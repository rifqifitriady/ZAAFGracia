import { Unplug } from 'lucide-react';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { PageHeader } from '../ui/PageHeader';
import styles from './OverviewPage.module.css';

export function OverviewPage() {
  const { spec } = useDraft().draft;
  const counts = [
    { label: strings.overview.listeners, value: spec.listeners.length },
    { label: strings.overview.routes, value: spec.routes.length },
    { label: strings.overview.upstreams, value: spec.backends.length },
    { label: strings.overview.policies, value: spec.policies.length },
    { label: strings.overview.plugins, value: spec.plugins.length },
  ];
  return (
    <>
      <PageHeader title={strings.overview.title} />
      <div className={styles.banner} role="note">
        <Unplug aria-hidden="true" />
        <p>{strings.disconnectedBanner}</p>
      </div>
      <p className={styles.intro}>{strings.overview.intro}</p>
      <dl className={styles.counts}>
        {counts.map((count) => (
          <div key={count.label} className={styles.count}>
            <dt>{count.label}</dt>
            <dd>{count.value}</dd>
          </div>
        ))}
      </dl>
    </>
  );
}
