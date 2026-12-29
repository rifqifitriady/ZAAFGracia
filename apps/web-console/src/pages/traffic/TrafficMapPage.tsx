import { Activity, ChevronRight } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { liveTraffic } from '../../traffic/copy';
import { layoutTopology } from '../../traffic/layout';
import { buildTopology, highlightFor, type TrafficFeed } from '../../traffic/topology';
import { toTrafficMetrics } from '../../traffic/trafficMetrics';
import { useTraffic } from '../../traffic/useTraffic';
import { Badge } from '../../ui/Badge';
import { PageHeader } from '../../ui/PageHeader';
import { MapCanvas } from './MapCanvas';
import { TopologyTable } from './TopologyTable';
import styles from './TrafficMap.module.css';

const t = strings.traffic;

/** Why live numbers are missing in local mode; null in example mode, or while the first answer is out. */
function liveReason(traffic: ReturnType<typeof useTraffic>): string | null {
  if (!traffic || traffic.available) return null;
  const copy = liveTraffic;
  return Object.hasOwn(copy.unavailable, traffic.reason) ? copy.unavailable[traffic.reason]! : copy.unknownReason(traffic.reason);
}

/**
 * The traffic map (adapted from the reference proxy diagram). The topology is the draft's; the numbers
 * on the edges come from `feed`, or in local mode from the running gateway's telemetry (V7 + U3c, the
 * last 5 minutes). Without numbers the page says so instead of drawing invented traffic.
 */
export default function TrafficMapPage({ feed: given, fromLabel, notice }: { feed?: TrafficFeed; fromLabel?: string; notice?: string }) {
  const { draft } = useDraft();
  const traffic = useTraffic('5m');
  const live = useMemo(() => toTrafficMetrics(traffic), [traffic]);
  const feed = given ?? live ?? undefined;
  const topology = useMemo(() => buildTopology(draft), [draft]);
  const layout = useMemo(() => layoutTopology(topology, feed), [topology, feed]);
  const empty = topology.listeners.length === 0 && topology.routes.length === 0;
  const reason = feed ? null : liveReason(traffic);

  const [selected, setSelected] = useState<string | null>(null);
  const [hovered, setHovered] = useState<ReadonlySet<string> | null>(null);
  // A route that left the draft cannot stay selected.
  const selectedRoute = selected !== null && topology.routes.some((r) => r.id === selected) ? selected : null;
  const active = useMemo<ReadonlySet<string> | null>(
    () => hovered ?? (selectedRoute === null ? null : new Set([selectedRoute])),
    [hovered, selectedRoute],
  );
  const highlight = useMemo(() => (active === null ? null : highlightFor(topology, active)), [topology, active]);
  useEffect(() => {
    if (selectedRoute === null) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setSelected(null);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [selectedRoute]);

  return (
    <>
      <PageHeader
        title={t.title}
        badges={
          <>
            <Badge tone="neutral">{fromLabel ?? t.fromDraft}</Badge>
            {live && !given && <Badge tone="success">{t.liveBadge}</Badge>}
          </>
        }
      />
      <p className={styles.intro}>{live && !given ? t.introLive : t.intro}</p>
      {!feed && (
        <div className={styles.notice} role="note">
          <Activity aria-hidden="true" />
          <div>
            <p>{notice ?? t.liveNotice}</p>
            {reason && <p>{reason}</p>}
          </div>
        </div>
      )}

      {empty ? (
        <p className={styles.empty}>{t.empty}</p>
      ) : (
        <div className={styles.mapCard}>
          {/* Zooms and pans; scrolls sideways on its own when the workspace is narrower than the drawing. */}
          <MapCanvas layout={layout} highlight={highlight} />
        </div>
      )}

      <div className={styles.below}>
        <TopologyTable
          topology={topology}
          feed={feed}
          selected={selectedRoute}
          highlighted={active}
          onHover={setHovered}
          onSelect={(id) => {
            // The pointer is still over the row: without this the hover would keep a cleared route lit.
            setHovered(null);
            setSelected((current) => (current === id ? null : id));
          }}
        />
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
