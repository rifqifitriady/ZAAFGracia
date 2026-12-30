import { Activity, ChevronRight } from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { liveTraffic } from '../../traffic/copy';
import { layoutTopology } from '../../traffic/layout';
import { buildTopology, highlightFor, type TrafficFeed } from '../../traffic/topology';
import { TrafficLoad } from '../../traffic/TrafficLoadCard';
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
export default function TrafficMapPage({ feed: given, fromLabel, notice, managed = false }: { feed?: TrafficFeed; fromLabel?: string; notice?: string; managed?: boolean }) {
  const { draft } = useDraft();
  const traffic = useTraffic('5m');
  const live = useMemo(() => toTrafficMetrics(traffic), [traffic]);
  const feed = given ?? live ?? undefined;
  const topology = useMemo(() => buildTopology(draft), [draft]);
  const layout = useMemo(() => layoutTopology(topology, feed), [topology, feed]);
  const empty = topology.listeners.length === 0 && topology.routes.length === 0;
  const reason = feed ? null : liveReason(traffic);

  const [selected, setSelected] = useState<string | null>(null);
  // The chart's route: the selected row's, or a route only the history knows (not in the draft).
  const [chartRoute, setChartRoute] = useState<string | undefined>(undefined);
  const selectRoute = useCallback((id: string | null) => {
    setSelected(id);
    setChartRoute(id ?? undefined);
  }, []);
  const [hovered, setHovered] = useState<string | null>(null);
  const [focused, setFocused] = useState<string | null>(null);
  // Setting is for one row, clearing only if that row is still the one on record.
  const hoverRoute = useCallback((id: string, on: boolean) => setHovered((current) => (on ? id : current === id ? null : current)), []);
  const focusRoute = useCallback((id: string, on: boolean) => setFocused((current) => (on ? id : current === id ? null : current)), []);
  // A route that left the draft cannot stay hovered, focused or selected.
  const known = (id: string | null) => (id !== null && topology.routes.some((r) => r.id === id) ? id : null);
  const hoveredRoute = known(hovered);
  const focusedRoute = known(focused);
  const selectedRoute = known(selected);
  // The pointer wins, then keyboard focus, then the selection.
  const activeRoute = hoveredRoute ?? focusedRoute ?? selectedRoute;
  const active = useMemo<ReadonlySet<string> | null>(() => (activeRoute === null ? null : new Set([activeRoute])), [activeRoute]);
  const highlight = useMemo(() => (active === null ? null : highlightFor(topology, active)), [topology, active]);
  useEffect(() => {
    if (selectedRoute === null) return;
    const onKey = (event: KeyboardEvent) => {
      // An Esc that an open select, menu or dialog already handled is not ours.
      if (event.key === 'Escape' && !event.defaultPrevented) selectRoute(null);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [selectedRoute, selectRoute]);
  const draftRoutes = useMemo(() => topology.routes.map((route) => route.id), [topology.routes]);
  const onChartRoute = useCallback(
    (id: string | undefined) => {
      setChartRoute(id);
      setSelected(id !== undefined && draftRoutes.includes(id) ? id : null);
    },
    [draftRoutes],
  );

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

      {!managed && <TrafficLoad draftRoutes={draftRoutes} route={chartRoute} onRouteChange={onChartRoute} />}

      <div className={styles.below}>
        <TopologyTable
          topology={topology}
          feed={feed}
          selected={selectedRoute}
          highlighted={active}
          onHover={hoverRoute}
          onFocusRoute={focusRoute}
          onSelect={(id) => {
            // The pointer may still be over the row: without this the hover would keep a cleared route lit.
            setHovered((current) => (current === id ? null : current));
            selectRoute(selectedRoute === id ? null : id);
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
