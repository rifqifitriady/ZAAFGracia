import { useId, useState } from 'react';
import { Button } from '../ui/Button';
import view from '../ui/DataView.module.css';
import { liveTraffic } from './copy';
import styles from './TimeSeriesChart.module.css';

const t = liveTraffic;

/** The plot's own units: 0–100 on both axes, stretched to the box by CSS (strokes do not stretch). */
const SIZE = 100;

export interface Point {
  t: number;
  v: number | null;
  /** True when `v` is only a lower bound (a p95 above the largest latency bucket). Never set for a gap. */
  capped?: boolean;
  /** Only with `v: null`: the step measured zero requests, so a ratio or p95 has nothing to divide ("no requests", not "not measured"). */
  idle?: boolean;
}

/** Splits at nulls: a gap means "nothing measured", never a line drawn across it. */
export function segments(points: Point[]): Point[][] {
  const out: Point[][] = [];
  let run: Point[] = [];
  for (const point of points) {
    if (point.v === null) {
      if (run.length > 0) out.push(run);
      run = [];
    } else run.push(point);
  }
  if (run.length > 0) out.push(run);
  return out;
}

/** Upper axis bound: the data maximum rounded up to 1, 2 or 5 × 10^n. The axis always starts at 0. */
export function niceMax(max: number): number {
  if (!(max > 0)) return 1;
  const power = 10 ** Math.floor(Math.log10(max));
  for (const step of [1, 2, 5]) {
    // Rounded, so 2 × 0.1 is 0.2 and not 0.20000000000000004.
    const bound = Number((step * power).toPrecision(12));
    if (max <= bound) return bound;
  }
  return Number((10 * power).toPrecision(12));
}

const clock = (time: number) =>
  new Date(time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });

const coordinate = (value: number) => Number(value.toFixed(3));

/**
 * One measured series as straight segments between real samples: no smoothing, no line across a gap
 * (a lone sample is a dot), y from 0. The SVG is one image with a summary as its name; the samples are
 * also offered as a table, for screen readers and anyone who wants the exact numbers.
 */
export function TimeSeriesChart({ title, points, format }: { title: string; points: Point[]; format: (v: number) => string }) {
  const [open, setOpen] = useState(false);
  const tableId = useId();
  if (points.length === 0) {
    return (
      <figure className={styles.figure}>
        <figcaption className={styles.caption}>{title}</figcaption>
        <p className={view.quiet}>{t.noData}</p>
      </figure>
    );
  }
  const values = points.flatMap((p) => (p.v === null ? [] : [p.v]));
  const yMax = niceMax(Math.max(0, ...values));
  const t0 = points[0]!.t;
  const t1 = points[points.length - 1]!.t;
  const x = (time: number) => coordinate(t1 === t0 ? SIZE / 2 : ((time - t0) / (t1 - t0)) * SIZE);
  const y = (value: number) => coordinate(SIZE - (Math.max(0, value) / yMax) * SIZE);
  // A capped value is a lower bound: it is written "≥ 30000 ms" everywhere it is read, never as exact.
  const show = (p: Point & { v: number }) => (p.capped ? t.capped(format(p.v)) : format(p.v));
  const measuredPoints = points.filter((p): p is Point & { v: number } => p.v !== null);
  const cappedPoints = measuredPoints.filter((p) => p.capped);
  const peak = measuredPoints.reduce<(Point & { v: number }) | null>(
    (best, p) => (best === null || p.v > best.v || (p.v === best.v && p.capped) ? p : best),
    null,
  );
  const lastMeasured = measuredPoints[measuredPoints.length - 1]!;
  const nullPoints = points.filter((p) => p.v === null);
  const holes = { gaps: nullPoints.some((p) => !p.idle), idle: nullPoints.some((p) => p.idle) };
  const newestPoint = points[points.length - 1]!;
  const summary =
    peak === null
      ? holes.gaps
        ? t.summaryEmpty(title)
        : t.summaryIdle(title)
      : t.summary(
          title,
          show(lastMeasured),
          show(peak),
          holes,
          cappedPoints.length,
          // "Latest" is the last measured value; when the newest step has no value it says when that was.
          newestPoint.v === null ? { at: clock(lastMeasured.t), idle: newestPoint.idle === true } : undefined,
        );

  return (
    <figure className={styles.figure}>
      <figcaption className={styles.caption}>{title}</figcaption>
      <div className={styles.plot}>
        <div className={styles.yAxis} aria-hidden="true">
          <span className={styles.yTop}>{format(yMax)}</span>
          <span className={styles.yMiddle}>{format(yMax / 2)}</span>
          <span className={styles.yBottom}>{format(0)}</span>
        </div>
        <div className={styles.canvas}>
          <svg viewBox={`0 0 ${SIZE} ${SIZE}`} preserveAspectRatio="none" role="img" aria-label={summary} className={styles.svg}>
            <line x1={0} y1={0} x2={SIZE} y2={0} className={styles.grid} />
            <line x1={0} y1={SIZE / 2} x2={SIZE} y2={SIZE / 2} className={styles.grid} />
            <line x1={0} y1={SIZE} x2={SIZE} y2={SIZE} className={styles.axis} />
            {segments(points).map((run) => {
              // A lone sample is a zero-length segment: its round cap draws a dot, joined to nothing.
              const [first, ...rest] = run.length === 1 ? [run[0]!, run[0]!] : run;
              const d = [`M ${x(first!.t)} ${y(first!.v!)}`, ...rest.map((p) => `L ${x(p.t)} ${y(p.v!)}`)].join(' ');
              return <path key={first!.t} data-run="" d={d} className={run.length === 1 ? styles.dot : styles.line} />;
            })}
          </svg>
          {/* A capped point is drawn as a hollow diamond over the line, so it is not told apart by colour alone. */}
          {cappedPoints.map((p) => (
            <span
              key={p.t}
              data-capped=""
              aria-hidden="true"
              title={show(p)}
              className={styles.cap}
              style={{ left: `${x(p.t)}%`, top: `${y(p.v)}%` }}
            />
          ))}
        </div>
        <div className={styles.xAxis} aria-hidden="true">
          <span>{clock(t0)}</span>
          <span>{clock(t1)}</span>
        </div>
      </div>
      <Button variant="quiet" className={styles.toggle} aria-expanded={open} aria-controls={tableId} onPress={() => setOpen((v) => !v)}>
        {open ? t.hideTable : t.showTable}
      </Button>
      <div id={tableId}>
        {open && (
          <div className={`${view.tableWrap} ${styles.tableWrap}`} role="region" aria-label={t.tableRegion(title)} tabIndex={0}>
            <table className={view.table}>
              <caption>{title}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.time}</th>
                  <th scope="col">{title}</th>
                </tr>
              </thead>
              <tbody>
                {points.map((p, i) => (
                  <tr key={`${p.t}-${i}`}>
                    <th scope="row">{clock(p.t)}</th>
                    <td>{p.v === null ? (p.idle ? t.noRequests : t.notMeasured) : show(p as Point & { v: number })}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </figure>
  );
}
