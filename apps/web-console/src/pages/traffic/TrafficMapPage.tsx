import { Activity, ChevronRight } from 'lucide-react';
import { useMemo } from 'react';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { layoutTopology } from '../../traffic/layout';
import { buildTopology, type TrafficFeed } from '../../traffic/topology';
import { Badge } from '../../ui/Badge';
import { PageHeader } from '../../ui/PageHeader';
import { TopologyList } from './TopologyList';
import { TrafficDiagram } from './TrafficDiagram';
import styles from './TrafficMap.module.css';

const t = strings.traffic;

/**
 * The traffic map (adapted from the reference proxy diagram), built from the draft only. `feed` is
 * for live numbers once a running gateway with telemetry is reachable (V7 + U3); nothing passes
 * it yet, so the page says so instead of drawing invented traffic.
 */
export default function TrafficMapPage({ feed }: { feed?: TrafficFeed }) {
  const { draft } = useDraft();
  const topology = useMemo(() => buildTopology(draft), [draft]);
  const layout = useMemo(() => layoutTopology(topology, feed), [topology, feed]);
  const empty = topology.listeners.length === 0 && topology.routes.length === 0;

  return (
    <>
      <PageHeader title={t.title} badges={<Badge tone="neutral">{t.fromDraft}</Badge>} />
      <p className={styles.intro}>{t.intro}</p>
      {!feed && (
        <div className={styles.notice} role="note">
          <Activity aria-hidden="true" />
          <p>{t.liveNotice}</p>
        </div>
      )}

      {empty ? (
        <p className={styles.empty}>{t.empty}</p>
      ) : (
        <div className={styles.mapCard}>
          {/* Scrolls sideways on its own when the workspace is narrower than the drawing. */}
          <div className={styles.scroller} role="region" aria-label={t.region} tabIndex={0}>
            <TrafficDiagram layout={layout} />
          </div>
        </div>
      )}

      <div className={styles.below}>
        <TopologyList topology={topology} />
        <details className={styles.planned}>
          <summary>
            <ChevronRight aria-hidden="true" className={styles.summaryIcon} />
            {t.plannedTitle}
          </summary>
          <p className={styles.cardIntro}>{t.plannedIntro}</p>
          <ul className={styles.plannedList}>
            {t.planned.map((item) => (
              <li key={item.name}>
                <span className={styles.plannedPill}>{item.name}</span>
                <span className={styles.plannedTask}>{item.task}</span>
              </li>
            ))}
          </ul>
        </details>
      </div>
    </>
  );
}
