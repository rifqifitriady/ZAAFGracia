import { useId, useState } from 'react';
import { strings } from '../../../i18n/strings';
import { Button } from '../../../ui/Button';
import view from '../../../ui/DataView.module.css';
import { niceMax } from '../../../traffic/TimeSeriesChart';
import type { Datum } from '../fixtures/aiGateway';
import styles from './Charts.module.css';

const t = strings.gatewaysMenu.common;
const SERIES = 6;
const series = (index: number) => styles[`s${index % SERIES}`];
const pct = (value: number, max: number) => `${max === 0 ? 0 : Math.max(0, Math.min(100, (value / max) * 100))}%`;
const plain = (value: number) => String(value);

function Empty() {
  return <p className={styles.empty}>{t.noData}</p>;
}

/** Horizontal bars. Each row is a list item with its label and value as text. */
export function BarList({ label, data, format = plain }: { label: string; data: Datum[]; format?: (value: number) => string }) {
  if (data.length === 0) return <Empty />;
  const max = Math.max(...data.map((d) => d.value));
  return (
    <ul className={styles.barList} aria-label={label}>
      {data.map((d, i) => (
        <li key={d.label} className={`${styles.barRow} ${series(i)}`}>
          <span className={styles.barLabel}>{d.label}</span>
          <span className={styles.track} aria-hidden="true">
            <span className={styles.bar} data-bar="" style={{ width: pct(d.value, max) }} />
          </span>
          <span className={styles.value}>{format(d.value)}</span>
        </li>
      ))}
    </ul>
  );
}

/** Vertical columns, one list item each, the value above and the label below. */
export function BarColumns({ label, data, format = plain }: { label: string; data: Datum[]; format?: (value: number) => string }) {
  if (data.length === 0) return <Empty />;
  const max = Math.max(...data.map((d) => d.value));
  return (
    <div className={styles.scroll} role="region" aria-label={t.chartRegion(label)} tabIndex={0}>
      <ul className={styles.columns} aria-label={label}>
        {data.map((d, i) => (
          <li key={d.label} className={`${styles.column} ${series(i)}`}>
            <span className={styles.columnValue}>{format(d.value)}</span>
            <span className={styles.stackBox} aria-hidden="true">
              <span className={styles.columnBar} data-bar="" style={{ height: pct(d.value, max) }} />
            </span>
            <span className={styles.columnLabel}>{d.label}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Legend({ label, names, dashes = false }: { label: string; names: string[]; dashes?: boolean }) {
  return (
    <ul className={styles.legend} aria-label={`${label}: legend`}>
      {names.map((name, i) => (
        <li key={name} className={series(i)}>
          {dashes ? (
            <span className={`${styles.legendLine} ${i % 3 === 1 ? styles.legendDash1 : i % 3 === 2 ? styles.legendDash2 : ''}`} aria-hidden="true" />
          ) : (
            <span className={styles.swatch} aria-hidden="true" />
          )}
          {name}
        </li>
      ))}
    </ul>
  );
}

export interface StackedRow {
  label: string;
  parts: Array<{ name: string; value: number }>;
}

/** Stacked columns (a security report by route): totals above, the breakdown in text, a legend below. */
export function StackedColumns({ label, rows, seriesNames }: { label: string; rows: StackedRow[]; seriesNames: string[] }) {
  if (rows.length === 0) return <Empty />;
  const totals = rows.map((row) => row.parts.reduce((sum, p) => sum + p.value, 0));
  const max = Math.max(...totals);
  return (
    <div className={styles.figure}>
      <div className={styles.scroll} role="region" aria-label={t.chartRegion(label)} tabIndex={0}>
        <ul className={styles.columns} aria-label={label}>
          {rows.map((row, r) => (
            <li key={row.label} className={styles.column}>
              <span className={styles.columnValue}>{totals[r]}</span>
              <span className={styles.stackBox} aria-hidden="true">
                {row.parts.map((part) => (
                  <span
                    key={part.name}
                    className={`${styles.segment} ${series(4 + seriesNames.indexOf(part.name))}`}
                    style={{ height: pct(part.value, max) }}
                  />
                ))}
              </span>
              <span className={styles.columnLabel}>{row.label}</span>
              <span className="visually-hidden">{row.parts.map((p) => `${p.name}: ${p.value}`).join(', ')}</span>
            </li>
          ))}
        </ul>
      </div>
      <ul className={styles.legend} aria-label={`${label}: legend`}>
        {seriesNames.map((name, i) => (
          <li key={name} className={series(4 + i)}>
            <span className={styles.swatch} aria-hidden="true" />
            {name}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** A donut: circle strokes on a 0 to 100 path, a text legend with counts and shares, the total in the middle. */
export function DonutChart({ label, data }: { label: string; data: Datum[] }) {
  const total = data.reduce((sum, d) => sum + d.value, 0);
  if (total === 0) return <Empty />;
  const summary = `${label}: ${data.map((d) => `${d.label} ${d.value} (${t.percent(d.value, total)})`).join(', ')}`;
  // Where each slice starts, as a share of the whole.
  const starts = data.map((_, i) => (data.slice(0, i).reduce((sum, d) => sum + d.value, 0) / total) * 100);
  return (
    <div className={styles.donutWrap}>
      <svg viewBox="0 0 36 36" className={styles.donut} role="img" aria-label={summary}>
        <circle cx="18" cy="18" r="15.9155" className={styles.donutTrack} />
        <g transform="rotate(-90 18 18)">
          {data.map((d, i) => {
            if (d.value === 0) return null;
            const share = (d.value / total) * 100;
            const start = starts[i]!;
            return (
              <circle
                key={d.label}
                data-segment=""
                cx="18"
                cy="18"
                r="15.9155"
                pathLength={100}
                strokeDasharray={`${share} ${100 - share}`}
                strokeDashoffset={-start}
                className={`${styles.donutSegment} ${series(i)}`}
              />
            );
          })}
        </g>
        <text x="18" y="20" className={styles.donutTotal}>
          {total}
        </text>
      </svg>
      <ul className={styles.donutLegend} aria-label={`${label}: legend`}>
        {data.map((d, i) => (
          <li key={d.label} className={`${styles.legend} ${series(i)}`}>
            <span className={styles.swatch} aria-hidden="true" />
            <span>{d.label}</span>
            <span className={styles.value}>{`${d.value} (${t.percent(d.value, total)})`}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Several series over shared time labels. Solid, dashed and dotted lines; the numbers are in the table. */
export function LineChart({
  label,
  times,
  series: lines,
  format = plain,
}: {
  label: string;
  times: string[];
  series: Array<{ name: string; values: number[] }>;
  format?: (value: number) => string;
}) {
  const [open, setOpen] = useState(false);
  const tableId = useId();
  if (times.length === 0 || lines.length === 0) return <Empty />;
  const yMax = niceMax(Math.max(0, ...lines.flatMap((l) => l.values)));
  const last = times.length - 1;
  const x = (i: number) => Number(((last === 0 ? 0.5 : i / last) * 100).toFixed(3));
  const y = (v: number) => Number((100 - (Math.max(0, v) / yMax) * 100).toFixed(3));
  const peak = (values: number[]) => Math.max(...values);
  const summary = `${label}, ${times[0]} to ${times[last]}. ${lines
    .map((l) => `${l.name}: peak ${format(peak(l.values))}, latest ${format(l.values[last] ?? 0)}`)
    .join('. ')}.`;
  return (
    <figure className={styles.figure}>
      <div className={styles.plot}>
        <div className={styles.yAxis} aria-hidden="true">
          <span style={{ top: 0 }}>{format(yMax)}</span>
          <span style={{ top: '50%' }}>{format(yMax / 2)}</span>
          <span style={{ top: '100%' }}>{format(0)}</span>
        </div>
        <div className={styles.canvas}>
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label={summary} className={styles.svg}>
            <line x1={0} y1={0} x2={100} y2={0} className={styles.grid} />
            <line x1={0} y1={50} x2={100} y2={50} className={styles.grid} />
            <line x1={0} y1={100} x2={100} y2={100} className={styles.axis} />
            {lines.map((line, i) => (
              <polyline
                key={line.name}
                data-line=""
                points={line.values.map((v, p) => `${x(p)},${y(v)}`).join(' ')}
                className={`${styles.line} ${series(i)} ${i % 3 === 1 ? styles.dash1 : i % 3 === 2 ? styles.dash2 : ''}`}
              />
            ))}
          </svg>
        </div>
        <div className={styles.xAxis} aria-hidden="true">
          <span>{times[0]}</span>
          <span>{times[last]}</span>
        </div>
      </div>
      <Legend label={label} names={lines.map((l) => l.name)} dashes />
      <Button variant="quiet" className={styles.toggle} aria-expanded={open} aria-controls={tableId} onPress={() => setOpen((v) => !v)}>
        {open ? t.hideTable : t.showTable}
      </Button>
      <div id={tableId}>
        {open && (
          <div className={`${view.tableWrap} ${styles.tableBox}`} role="region" aria-label={t.tableRegion(label)} tabIndex={0}>
            <table className={view.table}>
              <caption>{label}</caption>
              <thead>
                <tr>
                  <th scope="col">{strings.gatewaysMenu.aiDashboard.time}</th>
                  {lines.map((l) => (
                    <th key={l.name} scope="col">
                      {l.name}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {times.map((time, i) => (
                  <tr key={`${time}-${i}`}>
                    <th scope="row">{time}</th>
                    {lines.map((l) => (
                      <td key={l.name}>{format(l.values[i] ?? 0)}</td>
                    ))}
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
