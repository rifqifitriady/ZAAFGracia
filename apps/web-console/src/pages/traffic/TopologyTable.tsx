import { Search } from 'lucide-react';
import { useEffect, useId, useMemo, useState } from 'react';
import { Link } from 'react-router';
import { strings } from '../../i18n/strings';
import { routePath } from '../../paths';
import {
  formatNumber,
  formatShare,
  groupListeners,
  listenerGroup,
  listenerTransport,
  routeMatchesQuery,
  type ListenerGroupKey,
  type PipelineStep,
  type Topology,
  type TopoListener,
  type TopoRoute,
  type TrafficFeed,
  type TrafficMetrics,
} from '../../traffic/topology';
import { Badge, type BadgeTone } from '../../ui/Badge';
import styles from './TopologyTable.module.css';
import { UpstreamCards } from './UpstreamCards';

const t = strings.traffic;

/** More pipeline chips than this fold into one "+N" chip. */
const MAX_PIPELINE_CHIPS = 3;
const GROUP_TONE: Record<ListenerGroupKey, BadgeTone> = { https: 'success', http: 'neutral', grpc: 'primary' };

function PipelineChips({ steps }: { steps: PipelineStep[] }) {
  if (steps.length === 0) return <span className={styles.quiet}>{t.noPipeline}</span>;
  const shown = steps.slice(0, MAX_PIPELINE_CHIPS);
  const rest = steps.slice(MAX_PIPELINE_CHIPS);
  const describe = (step: PipelineStep) => t.pipelineStep(t.pipeline[step.kind], step.ids);
  return (
    <span className={styles.chips}>
      {/* The ids are also real text for keyboard, touch and screen reader users; the title is for the pointer. */}
      {shown.map((step, i) => (
        <span key={`${step.kind}-${i}`} title={describe(step)}>
          <Badge>{t.pipeline[step.kind]}</Badge>
          <span className="visually-hidden">{t.pipelineIds(step.ids)}</span>
        </span>
      ))}
      {rest.length > 0 && (
        <span title={rest.map(describe).join('; ')}>
          <Badge>{t.pipelineMore(rest.length)}</Badge>
          <span className="visually-hidden">{t.pipelineIds(rest.map(describe))}</span>
        </span>
      )}
    </span>
  );
}

function liveParts(metrics: TrafficMetrics | undefined): string[] {
  if (!metrics) return [];
  const parts: string[] = [];
  if (metrics.requestsPerSecond !== undefined) parts.push(t.liveRps(formatNumber(metrics.requestsPerSecond)));
  if (metrics.errorRate !== undefined) parts.push(t.live5xx(formatNumber(metrics.errorRate * 100)));
  if (metrics.p95LatencyMs !== undefined) parts.push(t.liveP95(formatNumber(metrics.p95LatencyMs), metrics.p95Capped === true));
  return parts;
}

function LiveCell({ metrics }: { metrics: TrafficMetrics | undefined }) {
  const parts = liveParts(metrics);
  if (parts.length === 0) {
    return (
      <>
        <span aria-hidden="true">—</span>
        <span className="visually-hidden">{t.notMeasured}</span>
      </>
    );
  }
  return (
    <span className={styles.live}>
      {parts.map((part) => (
        <span key={part}>{part}</span>
      ))}
    </span>
  );
}

interface Tie {
  selected: string | null;
  highlighted: ReadonlySet<string> | null;
  /** The pointer entered (`true`) or left (`false`) a route's row, or the row went away. */
  onHover: (routeId: string, on: boolean) => void;
  /** A route's row gained (`true`) or lost (`false`) keyboard focus, or the row went away. */
  onFocusRoute: (routeId: string, on: boolean) => void;
  onSelect: (routeId: string) => void;
}

const noop = () => undefined;

function RouteRow({ route, feed, selected, highlighted, onHover, onFocusRoute, onSelect }: { route: TopoRoute; feed?: TrafficFeed } & Tie) {
  const routeId = route.id;
  // A row that unmounts (the route left the draft, or the search hid it) gets no mouseleave or blur.
  useEffect(
    () => () => {
      onHover(routeId, false);
      onFocusRoute(routeId, false);
    },
    [routeId, onHover, onFocusRoute],
  );
  const lit = highlighted === null ? undefined : highlighted.has(route.id);
  const isSelected = selected === route.id;
  const host = route.hostnames.length > 0 ? route.hostnames.join(', ') : t.anyHost;
  return (
    <tr
      role="row"
      data-route={route.id}
      data-lit={lit === undefined ? undefined : String(lit)}
      aria-current={isSelected ? 'true' : undefined}
      tabIndex={0}
      className={`${styles.routeRow} ${isSelected ? styles.selected : ''} ${lit ? styles.lit : ''}`}
      onMouseEnter={() => onHover(route.id, true)}
      onMouseLeave={() => onHover(route.id, false)}
      onFocus={() => onFocusRoute(route.id, true)}
      onBlur={() => onFocusRoute(route.id, false)}
      onClick={(event) => {
        // The link opens the route; only the rest of the row selects it.
        if ((event.target as HTMLElement).closest('a')) return;
        // A click focuses the row too; the pointer's choice must not stay lit as "focus" after a second click.
        onFocusRoute(route.id, false);
        onSelect(route.id);
      }}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          // The row has the focus: it keeps lighting the map after Enter or Space deselects it.
          onFocusRoute(route.id, true);
          onSelect(route.id);
        }
      }}
    >
      <th role="rowheader" scope="row" data-label={t.column.route} className={styles.routeCell}>
        <Link to={routePath(route.id)} className={styles.link}>
          {route.id}
        </Link>
      </th>
      <td role="cell" data-label={t.column.match}>
        <span className={styles.match}>
          <span className={styles.chips}>
            {route.methods.map((method) => (
              <Badge key={method}>{method}</Badge>
            ))}
          </span>
          <span className={styles.host}>{host}</span>
          <span className={`mono ${styles.path}`} title={route.match}>
            {route.match}
          </span>
          {route.paths.slice(1).map((path, i) => (
            <span key={`${path}-${i}`} className={`mono ${styles.path}`}>
              {path}
            </span>
          ))}
        </span>
      </td>
      <td role="cell" data-label={t.column.pipeline}>
        <PipelineChips steps={route.pipeline} />
      </td>
      <td role="cell" data-label={t.column.upstreams}>
        <ul className={styles.upstreams}>
          {route.backends.map((ref, i) => (
            <li key={`${ref.backendId}-${i}`}>
              <span className={`mono ${styles.upstreamId}`}>{ref.backendId}</span>
              <span className={styles.bar} data-bar aria-hidden="true">
                <span className={styles.barFill} style={{ inlineSize: `${Math.round(ref.share * 100)}%` }} />
              </span>
              <span className={styles.share}>{formatShare(ref.share)}</span>
            </li>
          ))}
        </ul>
      </td>
      <td role="cell" data-label={t.column.live}>
        <LiveCell metrics={feed?.routes?.[route.id]} />
      </td>
    </tr>
  );
}

function listenerRate(routes: TopoRoute[], feed?: TrafficFeed): number | undefined {
  let total: number | undefined;
  for (const route of routes) {
    const rate = feed?.routes?.[route.id]?.requestsPerSecond;
    if (rate !== undefined) total = (total ?? 0) + rate;
  }
  return total;
}

function ListenerHeader({ listener, routes, feed }: { listener: TopoListener; routes: TopoRoute[]; feed?: TrafficFeed }) {
  const group = listenerGroup(listener);
  const rate = listenerRate(routes, feed);
  return (
    <tr role="row" className={styles.listenerRow}>
      <th role="rowheader" scope="rowgroup" colSpan={5}>
        <span className={styles.listenerHead}>
          <span className={styles.listenerId}>{listener.id}</span>
          <Badge tone={GROUP_TONE[group]}>{t.listenerGroup[group]}</Badge>
          <span className="mono">{listener.address}</span>
          <span className={styles.meta}>{listenerTransport(listener)}</span>
          <span className={styles.meta}>
            {listener.streams.length > 0 ? listener.streams.map((kind) => t.streams[kind]).join(', ') : t.noStreamKinds}
          </span>
          <span className={styles.meta}>{t.routeTotal(routes.length)}</span>
          {rate !== undefined && <span className={styles.meta}>{t.listenerRate(formatNumber(rate))}</span>}
        </span>
      </th>
    </tr>
  );
}

/**
 * The topology as a table: routes under listener header rows (in the order HTTPS, HTTP, gRPC / HTTP/2), and the
 * diagram's full text alternative, live numbers included.
 */
export function TopologyTable({
  topology,
  feed,
  selected = null,
  highlighted = null,
  onHover = noop,
  onFocusRoute = noop,
  onSelect = noop,
}: { topology: Topology; feed?: TrafficFeed } & Partial<Tie>) {
  const tie: Tie = { selected, highlighted, onHover, onFocusRoute, onSelect };
  const hintId = useId();
  const [query, setQuery] = useState('');
  const searching = query.trim() !== '';
  const visible = useMemo(() => topology.routes.filter((route) => routeMatchesQuery(route, query)), [topology.routes, query]);
  const listeners = useMemo(() => groupListeners(topology.listeners).flatMap((group) => group.listeners), [topology.listeners]);
  const unknownIds = [...new Set(topology.routes.filter((r) => !r.listenerKnown).map((r) => r.listenerId))];
  const empty = topology.listeners.length === 0 && topology.routes.length === 0;
  const nothingShown = searching && visible.length === 0;

  return (
    <section className={styles.card} aria-labelledby="topology-title">
      <h2 id="topology-title" className={styles.title}>
        {t.tableTitle}
      </h2>
      <p className={styles.intro}>{t.tableIntro}</p>

      <div className={styles.toolbar}>
        <label className={styles.search}>
          <Search aria-hidden="true" />
          <span className="visually-hidden">{t.search}</span>
          <input type="search" value={query} placeholder={t.searchPlaceholder} onChange={(event) => setQuery(event.target.value)} />
        </label>
        <p className={styles.count} role="status">
          {t.routeCount(visible.length, topology.routes.length)}
        </p>
      </div>

      {empty ? (
        <p className={styles.quiet}>{t.nothing}</p>
      ) : nothingShown ? (
        <p className={styles.quiet}>{t.noMatch}</p>
      ) : (
        <div className={styles.tableWrap}>
          {/* The roles are written out: below 900 px the cells are laid out as blocks, which can drop the native table roles. */}
          <p id={hintId} className="visually-hidden">
            {t.tableHint}
          </p>
          <table role="table" className={styles.table} aria-describedby={hintId}>
            <caption className="visually-hidden">{t.tableCaption}</caption>
            <thead role="rowgroup">
              <tr role="row">
                <th role="columnheader" scope="col">{t.column.route}</th>
                <th role="columnheader" scope="col">{t.column.match}</th>
                <th role="columnheader" scope="col">{t.column.pipeline}</th>
                <th role="columnheader" scope="col">{t.column.upstreams}</th>
                <th role="columnheader" scope="col">{t.column.live}</th>
              </tr>
            </thead>
            {listeners.map((listener) => {
              const all = topology.routes.filter((r) => r.listenerKnown && r.listenerId === listener.id);
              const shown = visible.filter((r) => r.listenerKnown && r.listenerId === listener.id);
              if (searching && shown.length === 0) return null;
              return (
                <tbody role="rowgroup" key={listener.id}>
                  <ListenerHeader listener={listener} routes={all} feed={feed} />
                  {all.length === 0 ? (
                    <tr role="row" className={styles.emptyRow}>
                      <td role="cell" colSpan={5}>{t.noRoutesRow}</td>
                    </tr>
                  ) : (
                    shown.map((route) => <RouteRow key={route.id} route={route} feed={feed} {...tie} />)
                  )}
                </tbody>
              );
            })}
            {unknownIds.map((id) => {
              const shown = visible.filter((r) => !r.listenerKnown && r.listenerId === id);
              if (shown.length === 0) return null;
              return (
                <tbody role="rowgroup" key={`unknown-${id}`}>
                  <tr role="row" className={`${styles.listenerRow} ${styles.unknown}`}>
                    <th role="rowheader" scope="rowgroup" colSpan={5}>
                      {t.unknownListenerRow(id)}
                    </th>
                  </tr>
                  {shown.map((route) => (
                    <RouteRow key={route.id} route={route} feed={feed} {...tie} />
                  ))}
                </tbody>
              );
            })}
          </table>
        </div>
      )}
      {topology.services.length > 0 && <UpstreamCards services={topology.services} feed={feed} />}
    </section>
  );
}
