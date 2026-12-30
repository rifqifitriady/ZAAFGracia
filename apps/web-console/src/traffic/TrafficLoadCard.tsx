import { useId, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import f from '../ui/forms.module.css';
import { Segmented } from '../ui/Segmented';
import { loadChart } from './copy';
import { errorStep, foldHeatmap, requestStep, WEEKDAYS, type HeatCell, type Heatmap } from './heatmap';
import { browserTimeZone, useTrafficHistory, type TrafficHistoryView } from './useTrafficHistory';
import styles from './TrafficLoadCard.module.css';

type Metric = 'requests' | 'errors';

const pad = (hour: number) => String(hour).padStart(2, '0');
const whole = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });
const tenth = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 });
/** 1,240 for a busy cell, 0.4 for a nearly idle one. */
const formatPerHour = (value: number) => (value >= 10 ? whole.format(value) : tenth.format(value));
/** 0.42 % is written `0.42`, a round 8 % as `8`; a rate that rounds to nothing is not written as 0. */
function formatPercent(rate: number): string {
  const rounded = Number((rate * 100).toFixed(2));
  return rate > 0 && rounded === 0 ? '< 0.01' : String(rounded);
}

/** The text of a cell: its aria-label, its readout and (in parts) the hidden table. */
function cellText(cell: HeatCell, metric: Metric, weeks: number): string {
  const day = WEEKDAYS[cell.weekday]!;
  const from = `${pad(cell.hour)}:00`;
  const to = `${pad((cell.hour + 1) % 24)}:00`;
  if (cell.coveredSeconds === 0) return loadChart.noDataText(day, from, to);
  if (metric === 'requests') return loadChart.requestsText(day, from, to, formatPerHour(cell.perHour ?? 0), cell.days, weeks);
  if (cell.errorRate === null) return loadChart.idleText(day, from, to, cell.days, weeks);
  return loadChart.errorsText(day, from, to, formatPercent(cell.errorRate), whole.format(cell.r5xx), whole.format(cell.requests), cell.days, weeks);
}

function stepOf(cell: HeatCell, metric: Metric, heat: Heatmap): 0 | 1 | 2 | 3 | 4 | 5 {
  if (cell.coveredSeconds === 0) return 0;
  if (metric === 'requests') return requestStep(cell.perHour, heat.maxPerHour);
  return cell.errorRate === null ? 1 : errorStep(cell.errorRate);
}

/** The value as the hidden table writes it. */
function tableText(cell: HeatCell, metric: Metric): string {
  if (cell.coveredSeconds === 0) return loadChart.noData;
  if (metric === 'requests') return formatPerHour(cell.perHour ?? 0);
  return cell.errorRate === null ? loadChart.noRequests : `${formatPercent(cell.errorRate)} %`;
}

/** Where a navigation key leads from `from`; null for any other key. `move` clamps at the edges (no wrapping). */
function nextCell(key: string, ctrl: boolean, from: { weekday: number; hour: number }): { weekday: number; hour: number } | null {
  switch (key) {
    case 'ArrowRight':
      return { weekday: from.weekday, hour: from.hour + 1 };
    case 'ArrowLeft':
      return { weekday: from.weekday, hour: from.hour - 1 };
    case 'ArrowDown':
      return { weekday: from.weekday + 1, hour: from.hour };
    case 'ArrowUp':
      return { weekday: from.weekday - 1, hour: from.hour };
    case 'Home':
      return ctrl ? { weekday: 0, hour: 0 } : { weekday: from.weekday, hour: 0 };
    case 'End':
      return ctrl ? { weekday: 6, hour: 23 } : { weekday: from.weekday, hour: 23 };
    default:
      return null;
  }
}

const RESERVED_LAST = ['_none', '_other', '(other)'];

function routeOptions(history: TrafficHistoryView, draftRoutes: readonly string[], selected: string | undefined) {
  const draft = [...new Set(draftRoutes)].sort((a, b) => a.localeCompare(b, 'en', { numeric: true }));
  const known = history?.available ? history.routes : [];
  const reserved = new Set(RESERVED_LAST);
  const onlyHistory = known
    .filter((id) => !draft.includes(id) && !reserved.has(id))
    .sort((a, b) => a.localeCompare(b, 'en', { numeric: true }));
  const gateway = RESERVED_LAST.filter((id) => known.includes(id) || id === selected);
  const options = [
    ...draft.map((id) => ({ id, label: id })),
    ...onlyHistory.map((id) => ({ id, label: loadChart.notInConfiguration(id) })),
    ...gateway.map((id) => ({ id, label: loadChart.routeLabels[id]! })),
  ];
  if (selected !== undefined && !options.some((option) => option.id === selected)) {
    options.push({ id: selected, label: loadChart.notInConfiguration(selected) });
  }
  return options;
}

function reasonText(reason: string): string {
  return Object.hasOwn(loadChart.unavailable, reason) ? loadChart.unavailable[reason]! : loadChart.unknownReason(reason);
}

export interface TrafficLoadCardProps {
  /** null while the first answer is on its way. */
  history: TrafficHistoryView;
  /** The route ids of the draft, so the select can offer routes without traffic and mark the others. */
  draftRoutes: readonly string[];
  route: string | undefined;
  onRouteChange: (route: string | undefined) => void;
  /** An IANA zone; the browser's by default. */
  timeZone?: string;
}

export function TrafficLoadCard({ history, draftRoutes, route, onRouteChange, timeZone = browserTimeZone() }: TrafficLoadCardProps) {
  const titleId = useId();
  const routeId = useId();
  const [metric, setMetric] = useState<Metric>('requests');
  const [active, setActive] = useState<{ weekday: number; hour: number }>({ weekday: 0, hour: 0 });
  // The readout is worked out while rendering from the cell under the pointer or, failing that, the focused one,
  // so a refresh of the history changes it along with the grid.
  const [hovered, setHovered] = useState<{ weekday: number; hour: number } | null>(null);
  const [gridFocused, setGridFocused] = useState(false);
  const cells = useRef<Array<HTMLDivElement | null>>([]);
  const available = history?.available ? history : null;
  const heat = useMemo(() => (available ? foldHeatmap(available.hours, timeZone, available.days) : null), [available, timeZone]);
  const options = routeOptions(history, draftRoutes, route);
  // While the answer for another route is on its way the grid stays in the page, without numbers, so a focused
  // cell keeps its focus; only a card that has not shown a grid yet draws the skeleton.
  const [gridShown, setGridShown] = useState(false);
  if (history !== null && gridShown !== (heat !== null)) setGridShown(heat !== null);
  const holding = history === null && gridShown;
  const showGrid = heat !== null || holding;
  if (!showGrid && gridFocused) setGridFocused(false);
  const readoutCell = hovered ?? (gridFocused ? active : null);
  const readout = heat && readoutCell ? cellText(heat.cells[readoutCell.weekday]![readoutCell.hour]!, metric, heat.weeks) : null;

  const move = (weekday: number, hour: number) => {
    const next = { weekday: Math.min(6, Math.max(0, weekday)), hour: Math.min(23, Math.max(0, hour)) };
    setActive(next);
    cells.current[next.weekday * 24 + next.hour]?.focus();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    // Browser and system shortcuts (Alt+Left, Cmd+Right, Shift+arrows) are not ours; Ctrl only extends Home and End.
    if (event.altKey || event.metaKey || event.shiftKey) return;
    if (event.ctrlKey && event.key !== 'Home' && event.key !== 'End') return;
    const target = nextCell(event.key, event.ctrlKey, active);
    if (!target) return;
    event.preventDefault();
    move(target.weekday, target.hour);
  };

  const days = available?.days ?? 35;
  const legendSteps = [1, 2, 3, 4, 5] as const;

  return (
    <section className={styles.card} aria-labelledby={titleId} aria-busy={history === null ? 'true' : undefined} data-metric={metric}>
      <div className={styles.head}>
        <div>
          <h2 id={titleId} className={styles.title}>
            {loadChart.title}
          </h2>
          <p className={styles.subtitle}>{metric === 'requests' ? loadChart.subtitle.requests(days) : loadChart.subtitle.errors(days)}</p>
        </div>
        <div className={styles.controls}>
          <Segmented<Metric>
            label={loadChart.metric}
            value={metric}
            options={[
              { value: 'requests', label: loadChart.metrics.requests },
              { value: 'errors', label: loadChart.metrics.errors },
            ]}
            onChange={setMetric}
          />
          <div className={styles.routeField}>
            <label htmlFor={routeId}>{loadChart.route}</label>
            <select id={routeId} className={f.select} value={route ?? ''} onChange={(event) => onRouteChange(event.target.value === '' ? undefined : event.target.value)}>
              <option value="">{loadChart.allRoutes}</option>
              {options.map((option) => (
                <option key={option.id} value={option.id}>
                  {option.label}
                </option>
              ))}
            </select>
          </div>
        </div>
      </div>

      {history === null && !gridShown && (
        <div className={`${styles.scroll} ${styles.skeleton}`}>
          <p className={styles.visuallyHidden}>{loadChart.loading}</p>
          <div className={styles.grid} aria-hidden="true">
            {WEEKDAYS.map((day) => (
              <div key={day} className={styles.row}>
                <span className={styles.rowHeader}>{day}</span>
                {Array.from({ length: 24 }, (_, hour) => (
                  <div key={hour} className={styles.cell} data-step="1" />
                ))}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Stays in the page, empty while there are numbers, so a later change of state is announced. */}
      <p role="status" className={history !== null && !history.available ? styles.unavailable : styles.visuallyHidden}>
        {history !== null && !history.available ? reasonText(history.reason) : ''}
      </p>

      {showGrid && (
        <>
          <div className={holding ? `${styles.scroll} ${styles.skeleton}` : styles.scroll}>
            <div className={styles.axis} aria-hidden="true">
              {Array.from({ length: 24 }, (_, hour) => (
                <span key={hour}>{hour % 6 === 0 ? hour : ''}</span>
              ))}
            </div>
            <div
              className={styles.grid}
              role="grid"
              aria-label={loadChart.grid}
              aria-rowcount={7}
              aria-colcount={25}
              onKeyDown={onKeyDown}
            >
              {WEEKDAYS.map((day, weekday) => (
                <div key={day} className={styles.row} role="row">
                  <span className={styles.rowHeader} role="rowheader">
                    {day}
                  </span>
                  {Array.from({ length: 24 }, (_, hour) => {
                    const cell = heat?.cells[weekday]![hour] ?? null;
                    const current = active.weekday === weekday && active.hour === hour;
                    return (
                      <div
                        key={hour}
                        ref={(node) => {
                          cells.current[weekday * 24 + hour] = node;
                        }}
                        className={styles.cell}
                        role="gridcell"
                        tabIndex={current ? 0 : -1}
                        aria-label={heat && cell ? cellText(cell, metric, heat.weeks) : loadChart.loadingCell(day, `${pad(hour)}:00`, `${pad((hour + 1) % 24)}:00`)}
                        data-step={heat && cell ? stepOf(cell, metric, heat) : 1}
                        onMouseEnter={() => setHovered({ weekday, hour })}
                        onMouseLeave={() => setHovered(null)}
                        onFocus={() => {
                          setActive({ weekday, hour });
                          setGridFocused(true);
                        }}
                        onBlur={() => setGridFocused(false)}
                      />
                    );
                  })}
                </div>
              ))}
            </div>
          </div>
          <p className={styles.readout} data-testid="load-readout">
            {readout ?? loadChart.hint}
          </p>
          <fieldset className={styles.legend}>
            <legend className={styles.visuallyHidden}>{loadChart.legend}</legend>
            {metric === 'requests' ? (
              <span className={styles.legendRamp}>
                <span>{loadChart.fewer}</span>
                {legendSteps.map((step) => (
                  <span key={step} className={styles.swatch} data-step={step} aria-hidden="true" />
                ))}
                <span>{loadChart.more}</span>
              </span>
            ) : (
              legendSteps.map((step) => (
                <span key={step} className={styles.legendItem}>
                  <span className={styles.swatch} data-step={step} aria-hidden="true" />
                  {loadChart.errorSteps[step - 1]}
                </span>
              ))
            )}
            <span className={styles.legendItem}>
              <span className={styles.swatch} data-step="0" aria-hidden="true" />
              {loadChart.noData}
            </span>
          </fieldset>
          {heat && heat.coveredDays < 7 && <p className={styles.note}>{loadChart.fewDays(days)}</p>}
          <p className={styles.note}>{loadChart.zone(timeZone)}</p>
          {heat && (
            <div className={styles.visuallyHidden}>
              <table aria-label={loadChart.numbers}>
                <thead>
                  <tr>
                    <th scope="col">{loadChart.weekday}</th>
                    {Array.from({ length: 24 }, (_, hour) => (
                      <th key={hour} scope="col">{`${pad(hour)}:00`}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {heat.cells.map((row, weekday) => (
                    <tr key={WEEKDAYS[weekday]}>
                      <th scope="row">{WEEKDAYS[weekday]}</th>
                      {row.map((cell) => (
                        <td key={cell.hour}>{tableText(cell, metric)}</td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  );
}

/** The card with its data: the console's history in local mode, the example history otherwise. */
export function TrafficLoad({ draftRoutes, route, onRouteChange }: Pick<TrafficLoadCardProps, 'draftRoutes' | 'route' | 'onRouteChange'>) {
  const history = useTrafficHistory(route, draftRoutes);
  return <TrafficLoadCard history={history} draftRoutes={draftRoutes} route={route} onRouteChange={onRouteChange} />;
}
