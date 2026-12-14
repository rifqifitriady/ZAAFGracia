import { useId, useState, type ReactNode } from 'react';
import type { BackendTrafficSeries, TrafficResponse, TrafficSeries, TrafficWindow } from '../api/types';
import { strings } from '../i18n/strings';
import { liveTraffic } from './copy';
import card from '../ui/Card.module.css';
import view from '../ui/DataView.module.css';
import { Segmented } from '../ui/Segmented';
import { TimeSeriesChart, type Point } from './TimeSeriesChart';
import styles from './TimeSeriesChart.module.css';
import { useTraffic, type TrafficView } from './useTraffic';

const t = liveTraffic;
type Live = Extract<TrafficResponse, { available: true }>;

// A small non-zero number is never printed as zero: below the smallest step shown it reads "< step".
// Exact zero stays zero.
export const formatRate = (v: number) => (v > 0 && v < 0.01 ? '< 0.01/s' : `${v.toFixed(v < 10 ? 2 : v < 100 ? 1 : 0)}/s`);
export const formatMs = (v: number) => (v > 0 && v < 0.1 ? '< 0.1 ms' : v === 0 ? '0 ms' : `${v < 10 ? v.toFixed(1) : Math.round(v)} ms`);
export const formatShare = (v: number) => (v > 0 && v < 0.001 ? '< 0.1%' : `${(v * 100).toFixed(1)}%`);

const WINDOWS: TrafficWindow[] = ['1m', '5m', '15m'];

/** Sum of per-route req/s at each scrape. A step where no route was measured stays a gap (null), not 0. */
export function totalRps(traffic: Live): Point[] {
  const byTime = new Map<number, number | null>();
  for (const route of traffic.routes) {
    route.series.t.forEach((time, i) => {
      const value = route.series.rps[i] ?? null;
      const sum = byTime.get(time) ?? null;
      byTime.set(time, value === null ? sum : (sum ?? 0) + value);
    });
  }
  return [...byTime.entries()].sort(([a], [b]) => a - b).map(([time, v]) => ({ t: time, v }));
}

type SeriesKey = keyof Omit<BackendTrafficSeries, 't'>;

/**
 * One series as chart points; a key a row does not carry gives no measured points. A null ratio or p95 on a
 * step that measured zero requests is `idle` ("no requests"); any other null is a gap ("not measured").
 */
export function seriesPoints(series: TrafficSeries | BackendTrafficSeries, key: Exclude<SeriesKey, 'p95_capped'>): Point[] {
  const values = (series as Partial<Record<SeriesKey, Array<number | boolean | null>>>)[key] ?? [];
  // Only p95 can be capped; the flag is per step and a gap never carries it.
  const capped = key === 'p95_ms' ? series.p95_capped : undefined;
  const rps = (series as Partial<Record<SeriesKey, Array<number | boolean | null>>>).rps;
  return series.t.map((time, i) => {
    const v = (values[i] as number | null | undefined) ?? null;
    if (v === null && key !== 'rps' && rps?.[i] === 0) return { t: time, v, idle: true };
    return v !== null && capped ? { t: time, v, capped: capped[i] === true } : { t: time, v };
  });
}

/** Why there are no numbers, in words; an unknown reason is named, not hidden. */
function statusText(traffic: TrafficView): string {
  if (!traffic) return strings.liveTraffic.loading;
  if (traffic.available) return '';
  return Object.hasOwn(t.unavailable, traffic.reason) ? t.unavailable[traffic.reason]! : t.unknownReason(traffic.reason);
}

/**
 * A live region that stays in the page (visually hidden while there are numbers), so a later change of
 * state, such as the gateway's metrics going away, is announced.
 */
function TrafficStatus({ traffic }: { traffic: TrafficView }) {
  const text = statusText(traffic);
  return (
    <p role="status" className={text ? view.quiet : 'visually-hidden'}>
      {text}
    </p>
  );
}

/** An unmeasured number reads "—"; the words that explain it are for screen readers. */
function Dash({ label }: { label: string }) {
  return (
    <>
      <span aria-hidden="true">—</span>
      <span className="visually-hidden">{label}</span>
    </>
  );
}

const measured = (value: number | null, format: (v: number) => string) => (value === null ? <Dash label={t.notMeasured} /> : format(value));

/** A ratio is null when there were no responses to divide: "no requests" on a route that was measured, "not measured" otherwise. */
const ratio = (value: number | null, rps: number | null) =>
  value === null ? <Dash label={rps === null ? t.notMeasured : t.noRequests} /> : formatShare(value);

function latency(row: { p95_ms: number | null; p95_capped: boolean }): ReactNode {
  if (row.p95_ms === null) return <Dash label={t.notMeasured} />;
  return row.p95_capped ? t.capped(formatMs(row.p95_ms)) : formatMs(row.p95_ms);
}

const routeName = (id: string) => (Object.hasOwn(t.routeNames, id) ? t.routeNames[id]! : id);

function Table({ caption, head, children }: { caption: string; head: string[]; children: ReactNode }) {
  return (
    <div className={view.tableWrap} role="region" aria-label={caption} tabIndex={0}>
      <table className={view.table}>
        <caption>{caption}</caption>
        <thead>
          <tr>
            {head.map((label) => (
              <th key={label} scope="col">
                {label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

function LiveOverview({ traffic }: { traffic: Live }) {
  return (
    <>
      <TimeSeriesChart title={t.rps} points={totalRps(traffic)} format={formatRate} />
      {traffic.routes.length > 0 && (
        <>
          <Table caption={t.routes} head={[t.route, t.rps, t.p95, t.ratio4xx, t.ratio5xx]}>
            {traffic.routes.map((route) => (
              <tr key={route.route_id}>
                <th scope="row" className={styles.name}>
                  {routeName(route.route_id)}
                </th>
                <td>{measured(route.rps, formatRate)}</td>
                <td>{latency(route)}</td>
                <td>{ratio(route.ratio_4xx, route.rps)}</td>
                <td>{ratio(route.ratio_5xx, route.rps)}</td>
              </tr>
            ))}
          </Table>
          <p className={view.quiet}>{t.routes5xxNote}</p>
        </>
      )}
      {traffic.backends.length > 0 && (
        <>
          <Table caption={t.upstreams} head={[t.upstream, t.rps, t.p95, t.ratio4xx, t.ratio5xx, t.ratioError]}>
            {traffic.backends.map((backend) => (
              <tr key={backend.backend_id}>
                <th scope="row" className={styles.name}>
                  {backend.backend_id}
                </th>
                <td>{measured(backend.rps, formatRate)}</td>
                <td>{latency(backend)}</td>
                <td>{ratio(backend.ratio_4xx, backend.rps)}</td>
                <td>{ratio(backend.ratio_5xx, backend.rps)}</td>
                <td>{ratio(backend.ratio_error, backend.rps)}</td>
              </tr>
            ))}
          </Table>
          <p className={view.quiet}>{t.upstreamFailuresNote}</p>
        </>
      )}
    </>
  );
}

/**
 * Overview: total req/s over time, then every route and upstream with rate, p95 and error shares.
 * Local mode only (through `LiveTrafficCard`); says why when there is nothing to show.
 */
export function TrafficCard({ title, children }: { title: string; children?: ReactNode }) {
  const [window, setWindow] = useState<TrafficWindow>('5m');
  const traffic = useTraffic(window);
  return (
    <section className={`${card.card} ${view.stack}`} aria-labelledby="overview-traffic">
      <div className={styles.header}>
        <h2 id="overview-traffic" className={card.cardTitle}>
          {title}
        </h2>
        <Segmented
          label={t.window}
          value={window}
          options={WINDOWS.map((w) => ({ value: w, label: t.windows[w] }))}
          onChange={setWindow}
        />
      </div>
      <TrafficStatus traffic={traffic} />
      {traffic?.available && <LiveOverview traffic={traffic} />}
      {children}
    </section>
  );
}

/** One route's charts on its detail (local mode, through `LiveRouteTraffic`): req/s, p95, 4xx and 5xx shares. */
export function RouteTraffic({ routeId }: { routeId: string }) {
  const traffic = useTraffic('15m');
  const headingId = useId();
  const row = traffic?.available ? traffic.routes.find((r) => r.route_id === routeId) : undefined;
  return (
    <section className={`${card.card} ${view.stack} ${styles.section}`} aria-labelledby={headingId}>
      <div>
        <h2 id={headingId} className={card.cardTitle}>
          {t.section(routeId)}
        </h2>
        <p className={card.cardIntro}>{t.routeIntro}</p>
      </div>
      <TrafficStatus traffic={traffic} />
      {traffic?.available &&
        (!row ? (
          <p className={view.quiet}>{t.noData}</p>
        ) : (
          <>
            <div className={styles.charts}>
              <TimeSeriesChart title={t.rps} points={seriesPoints(row.series, 'rps')} format={formatRate} />
              <TimeSeriesChart title={t.p95} points={seriesPoints(row.series, 'p95_ms')} format={formatMs} />
              <TimeSeriesChart title={t.ratio4xx} points={seriesPoints(row.series, 'ratio_4xx')} format={formatShare} />
              <TimeSeriesChart title={t.ratio5xx} points={seriesPoints(row.series, 'ratio_5xx')} format={formatShare} />
            </div>
            {(row.p95_capped || row.series.p95_capped.includes(true)) && <p className={view.quiet}>{t.cappedNote}</p>}
          </>
        ))}
    </section>
  );
}
