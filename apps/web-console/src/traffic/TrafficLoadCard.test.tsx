import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import type { TrafficHistoryHour, TrafficHistoryResponse } from '../api/types';
import { TrafficLoadCard } from './TrafficLoadCard';

const WEEK_MS = 7 * 24 * 3_600_000;
const monday9 = Date.UTC(2026, 11, 14, 9);
const tuesday10 = Date.UTC(2026, 11, 15, 10);

/** The same local hour on five consecutive weeks. */
function weekly(first: number, requests: number, r5xx: number[]): TrafficHistoryHour[] {
  return r5xx.map((count, week) => ({ t_ms: first - week * WEEK_MS, requests, r4xx: 0, r5xx: count, covered_s: 3600 }));
}

const history = (hours: TrafficHistoryHour[], routes = ['orders', 'site']): TrafficHistoryResponse => ({
  available: true,
  days: 35,
  now_ms: Date.UTC(2026, 11, 14, 12),
  hours,
  routes,
});

// Monday 09:00: 1,240 requests/hour on 5 days, no errors. Tuesday 10:00: 2,480 requests/hour, 52 of 12,400 are 5xx.
const FULL = history([...weekly(monday9, 1240, [0, 0, 0, 0, 0]), ...weekly(tuesday10, 2480, [10, 10, 10, 11, 11])]);

function show(view: Parameters<typeof TrafficLoadCard>[0]['history'], overrides: Partial<Parameters<typeof TrafficLoadCard>[0]> = {}) {
  const onRouteChange = vi.fn();
  const user = userEvent.setup();
  render(
    <TrafficLoadCard history={view} draftRoutes={['orders', 'site']} route={undefined} onRouteChange={onRouteChange} timeZone="UTC" {...overrides} />,
  );
  return { user, onRouteChange };
}
const cell = (name: string) => screen.getByRole('gridcell', { name });
const MON9 = 'Mon 09:00–10:00 · 1,240 requests/hour · 5 of 5 days';
const TUE10 = 'Tue 10:00–11:00 · 2,480 requests/hour · 5 of 5 days';

describe('TrafficLoadCard', () => {
  it('has a title, the 35-day subtitle and a 7 x 24 grid with Monday first', () => {
    show(FULL);
    const card = screen.getByRole('region', { name: 'Traffic load' });
    expect(within(card).getByText('Requests per hour by weekday and hour, average of the last 35 days')).toBeInTheDocument();
    const grid = within(card).getByRole('grid', { name: 'Traffic load by weekday and hour' });
    const rows = within(grid).getAllByRole('row');
    expect(rows).toHaveLength(7);
    expect(rows.map((row) => within(row).getByRole('rowheader').textContent)).toEqual(['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']);
    expect(within(grid).getAllByRole('gridcell')).toHaveLength(168);
  });

  it('labels each cell with the weekday, the hour range, the value and how many days contributed', () => {
    show(FULL);
    expect(cell(MON9)).toBeInTheDocument();
    expect(cell(TUE10)).toBeInTheDocument();
    expect(cell('Wed 03:00–04:00 · no data')).toBeInTheDocument();
    expect(cell('Sun 23:00–00:00 · no data')).toBeInTheDocument();
  });

  it('colours by share of the busiest cell and draws "no data" as an empty outline, never as zero', () => {
    show(FULL);
    expect(cell(TUE10)).toHaveAttribute('data-step', '5');
    expect(cell(MON9)).toHaveAttribute('data-step', '3'); // 1,240 of 2,480 = 50 %
    expect(cell('Wed 03:00–04:00 · no data')).toHaveAttribute('data-step', '0');
  });

  it('reads a measured cell without requests as zero, not as missing', () => {
    const zero = history([{ t_ms: monday9, requests: 0, r4xx: 0, r5xx: 0, covered_s: 3600 }]);
    show(zero);
    const quiet = screen.getByRole('gridcell', { name: 'Mon 09:00–10:00 · 0 requests/hour · 1 of 5 days' });
    expect(quiet).toHaveAttribute('data-step', '1');
  });

  it('shows the same text in a readout on hover and on keyboard focus', async () => {
    const { user } = show(FULL);
    const readout = screen.getByTestId('load-readout');
    expect(readout).toHaveTextContent('Hover or focus a cell');
    await user.hover(cell(TUE10));
    expect(readout).toHaveTextContent(TUE10);
    await user.unhover(cell(TUE10));
    act(() => cell(MON9).focus());
    expect(readout).toHaveTextContent(MON9);
  });

  it('keeps the readout of the focused cell when the pointer passes over another cell and leaves', async () => {
    const { user } = show(FULL);
    act(() => cell(MON9).focus());
    const readout = screen.getByTestId('load-readout');
    await user.hover(cell(TUE10));
    expect(readout).toHaveTextContent(TUE10);
    await user.unhover(cell(TUE10));
    expect(readout).toHaveTextContent(MON9);
    act(() => cell(MON9).blur());
    expect(readout).toHaveTextContent('Hover or focus a cell');
  });

  it('writes the new numbers into the readout of a focused cell when the history is refreshed', () => {
    const view = (requests: number) => history(weekly(monday9, requests, [0, 0, 0, 0, 0]));
    const props = { draftRoutes: ['orders', 'site'], route: undefined, onRouteChange: vi.fn(), timeZone: 'UTC' };
    const { rerender } = render(<TrafficLoadCard history={view(1240)} {...props} />);
    act(() => cell(MON9).focus());
    expect(screen.getByTestId('load-readout')).toHaveTextContent(MON9);
    rerender(<TrafficLoadCard history={view(600)} {...props} />);
    const fresh = 'Mon 09:00–10:00 · 600 requests/hour · 5 of 5 days';
    expect(cell(fresh)).toHaveFocus();
    expect(screen.getByTestId('load-readout')).toHaveTextContent(fresh);
    expect(screen.getByTestId('load-readout')).not.toHaveTextContent('1,240');
  });

  it('keeps the grid and the focus while the answer for another route is out, without the old numbers', () => {
    const props = { draftRoutes: ['orders', 'site'], route: undefined, onRouteChange: vi.fn(), timeZone: 'UTC' };
    const { rerender } = render(<TrafficLoadCard history={FULL} {...props} />);
    act(() => cell(MON9).focus());
    rerender(<TrafficLoadCard history={null} {...props} />);
    const waiting = screen.getByRole('gridcell', { name: 'Mon 09:00–10:00 · loading' });
    expect(waiting).toHaveFocus();
    expect(screen.getByRole('region', { name: 'Traffic load' })).toHaveAttribute('aria-busy', 'true');
    expect(screen.getAllByRole('gridcell')).toHaveLength(168);
    expect(screen.getByTestId('load-readout')).toHaveTextContent('Hover or focus a cell');
    expect(screen.queryByRole('table', { hidden: true })).toBeNull();
    rerender(<TrafficLoadCard history={FULL} {...props} />);
    expect(cell(MON9)).toHaveFocus();
    expect(screen.getByTestId('load-readout')).toHaveTextContent(MON9);
  });

  it('switches to the error rate: thresholds, the 5xx share in the label and a "no requests" cell', async () => {
    const base = FULL.available ? FULL.hours : [];
    const hours = [...base, { t_ms: Date.UTC(2026, 11, 16, 10), requests: 0, r4xx: 0, r5xx: 0, covered_s: 3600 }];
    const { user } = show(history(hours));
    await user.click(screen.getByRole('radio', { name: 'Error rate' }));
    expect(screen.getByText('Share of 5xx responses by weekday and hour, over the last 35 days')).toBeInTheDocument();
    const tuesday = screen.getByRole('gridcell', { name: 'Tue 10:00–11:00 · 0.42 % errors (52 of 12,400) · 5 of 5 days' });
    expect(tuesday).toHaveAttribute('data-step', '3');
    expect(screen.getByRole('gridcell', { name: 'Mon 09:00–10:00 · 0 % errors (0 of 6,200) · 5 of 5 days' })).toHaveAttribute('data-step', '1');
    const idle = screen.getByRole('gridcell', { name: 'Wed 10:00–11:00 · no requests · 1 of 5 days' });
    expect(idle).toHaveAttribute('data-step', '1');
    expect(screen.getByRole('gridcell', { name: 'Wed 03:00–04:00 · no data' })).toHaveAttribute('data-step', '0');
  });

  it('explains the colours: a Fewer to More legend, the error thresholds and a "No data" swatch', async () => {
    const { user } = show(FULL);
    const legend = screen.getByRole('group', { name: 'Legend' });
    expect(within(legend).getByText('Fewer')).toBeInTheDocument();
    expect(within(legend).getByText('More')).toBeInTheDocument();
    expect(within(legend).getByText('No data')).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'Error rate' }));
    for (const label of ['0 %', '< 0.1 %', '< 1 %', '< 5 %', '≥ 5 %']) expect(within(legend).getByText(label)).toBeInTheDocument();
  });

  it('moves between cells with the arrow keys, Home, End and Ctrl+Home, and keeps one cell in the tab order', async () => {
    const { user } = show(FULL);
    const grid = screen.getByRole('grid');
    expect(within(grid).getAllByRole('gridcell').filter((c) => c.tabIndex === 0)).toHaveLength(1);
    const first = cell('Mon 00:00–01:00 · no data');
    expect(first.tabIndex).toBe(0);
    act(() => first.focus());
    await user.keyboard('{ArrowRight}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Mon 01:00/));
    await user.keyboard('{ArrowDown}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Tue 01:00/));
    await user.keyboard('{End}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Tue 23:00/));
    await user.keyboard('{ArrowRight}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Tue 23:00/)); // no wrap
    await user.keyboard('{Home}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Tue 00:00/));
    await user.keyboard('{ArrowUp}{ArrowUp}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Mon 00:00/));
    await user.keyboard('{ArrowDown}{ArrowDown}{ArrowDown}{ArrowDown}{ArrowDown}{ArrowDown}{ArrowDown}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Sun 00:00/));
    await user.keyboard('{Control>}{Home}{/Control}');
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Mon 00:00/));
    expect(within(grid).getAllByRole('gridcell').filter((c) => c.tabIndex === 0)).toHaveLength(1);
  });

  it('offers the same numbers as a table for screen readers', async () => {
    const { user } = show(FULL);
    const table = screen.getByRole('table', { name: 'Traffic load, numbers' });
    const rows = within(table).getAllByRole('row');
    expect(rows).toHaveLength(8); // the hour header and 7 weekdays
    expect(within(rows[1]!).getByRole('rowheader')).toHaveTextContent('Mon');
    expect(within(rows[1]!).getAllByRole('cell')[9]).toHaveTextContent('1,240');
    expect(within(rows[1]!).getAllByRole('cell')[0]).toHaveTextContent('No data');
    await user.click(screen.getByRole('radio', { name: 'Error rate' }));
    expect(within(within(table).getAllByRole('row')[2]!).getAllByRole('cell')[10]).toHaveTextContent('0.42 %');
  });

  it('writes a non-zero error rate below 0.005 % as "< 0.01 %", and keeps "0 %" for exactly zero errors', async () => {
    const tiny = history([
      { t_ms: monday9, requests: 100_000, r4xx: 0, r5xx: 1, covered_s: 3600 },
      { t_ms: tuesday10, requests: 100_000, r4xx: 0, r5xx: 0, covered_s: 3600 },
    ]);
    const { user } = show(tiny);
    await user.click(screen.getByRole('radio', { name: 'Error rate' }));
    const monday = screen.getByRole('gridcell', { name: 'Mon 09:00–10:00 · < 0.01 % errors (1 of 100,000) · 1 of 5 days' });
    expect(monday).toHaveAttribute('data-step', '2');
    expect(screen.getByRole('gridcell', { name: 'Tue 10:00–11:00 · 0 % errors (0 of 100,000) · 1 of 5 days' })).toHaveAttribute('data-step', '1');
    const table = screen.getByRole('table', { name: 'Traffic load, numbers' });
    const rows = within(table).getAllByRole('row');
    expect(within(rows[1]!).getAllByRole('cell')[9]).toHaveTextContent('< 0.01 %');
    expect(within(rows[2]!).getAllByRole('cell')[10]).toHaveTextContent(/^0 %$/);
  });

  it('leaves browser shortcuts alone: Alt, Meta and Shift with an arrow or Home/End neither move focus nor are prevented', () => {
    show(FULL);
    const first = cell('Mon 00:00–01:00 · no data');
    act(() => first.focus());
    for (const init of [
      { key: 'ArrowLeft', altKey: true },
      { key: 'ArrowRight', metaKey: true },
      { key: 'ArrowRight', shiftKey: true },
      { key: 'ArrowDown', altKey: true },
      { key: 'Home', metaKey: true },
      { key: 'End', altKey: true },
      { key: 'ArrowRight', ctrlKey: true },
    ]) {
      const notPrevented = fireEvent.keyDown(first, init);
      expect(notPrevented, JSON.stringify(init)).toBe(true);
      expect(document.activeElement).toBe(first);
    }
    expect(fireEvent.keyDown(first, { key: 'ArrowRight' })).toBe(false);
    expect(document.activeElement).toHaveAttribute('aria-label', expect.stringMatching(/^Mon 01:00/));
  });

  it('counts 25 columns, the row header and the 24 hours, in every row', () => {
    show(FULL);
    const grid = screen.getByRole('grid');
    expect(grid).toHaveAttribute('aria-colcount', '25');
    expect(grid).toHaveAttribute('aria-rowcount', '7');
    for (const row of within(grid).getAllByRole('row')) {
      expect(row.querySelectorAll('[role="rowheader"], [role="gridcell"]')).toHaveLength(25);
    }
  });

  it('carries the metric on the card, so the grid and the legend share one accent', async () => {
    const { user } = show(FULL);
    const card = screen.getByRole('region', { name: 'Traffic load' });
    expect(card).toHaveAttribute('data-metric', 'requests');
    await user.click(screen.getByRole('radio', { name: 'Error rate' }));
    expect(card).toHaveAttribute('data-metric', 'errors');
  });

  it('wraps the numbers table in a visually hidden block, so the table itself cannot widen the page', () => {
    show(FULL);
    const table = screen.getByRole('table', { name: 'Traffic load, numbers' });
    expect(table.parentElement?.className).toMatch(/visuallyHidden/);
    expect(table.className).not.toMatch(/visuallyHidden/);
  });

  it('keeps the reason a polite status region that is in the page and empty while there are numbers', () => {
    const { unmount } = render(
      <TrafficLoadCard history={{ available: false, reason: 'telemetry_disabled' }} draftRoutes={[]} route={undefined} onRouteChange={() => undefined} timeZone="UTC" />,
    );
    expect(screen.getByRole('status')).toHaveTextContent('The traffic load needs telemetry.metrics_address in the configuration the gateway runs.');
    unmount();
    show(FULL);
    expect(screen.getByRole('status')).toBeEmptyDOMElement();
  });

  it('shows a skeleton while the first answer is on its way, with no grid to read', () => {
    show(null);
    expect(screen.getByText('Loading the traffic load…')).toBeInTheDocument();
    expect(screen.queryByRole('grid')).toBeNull();
    expect(screen.getByRole('region', { name: 'Traffic load' })).toHaveAttribute('aria-busy', 'true');
  });

  it.each([
    ['history_unavailable', 'The traffic history file cannot be read or written, so there is nothing to show yet.'],
    ['telemetry_disabled', 'The traffic load needs telemetry.metrics_address in the configuration the gateway runs.'],
    ['request_failed', 'The console did not answer the history request. Trying again in 5 minutes.'],
    ['something_new', 'The traffic load is not available (something_new).'],
  ])('says why there is nothing to show: %s', (reason, text) => {
    show({ available: false, reason });
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.queryByRole('grid')).toBeNull();
  });

  it('notes that averages are unsteady with fewer than 7 days of history, and not otherwise', () => {
    const few = history([
      { t_ms: Date.UTC(2026, 11, 14, 9), requests: 10, r4xx: 0, r5xx: 0, covered_s: 3600 },
      { t_ms: Date.UTC(2026, 11, 15, 9), requests: 10, r4xx: 0, r5xx: 0, covered_s: 3600 },
    ]);
    const { unmount } = render(
      <TrafficLoadCard history={few} draftRoutes={[]} route={undefined} onRouteChange={() => undefined} timeZone="UTC" />,
    );
    expect(screen.getByText('Averages become steadier after 35 days of history')).toBeInTheDocument();
    unmount();
    show(history(weekly(monday9, 5, [0, 0, 0, 0, 0]).concat(weekly(tuesday10, 5, [0, 0, 0, 0, 0]))));
    expect(screen.queryByText('Averages become steadier after 35 days of history')).toBeNull();
  });

  it('says in which time zone the hours are shown and what a part-hour offset means', () => {
    show(FULL);
    expect(screen.getByText(/Hours are shown in UTC\./)).toBeInTheDocument();
    expect(screen.getByText(/not a whole hour/)).toBeInTheDocument();
  });

  it('lists the routes: the draft first, then routes only the history knows, then the gateway’s own ids', async () => {
    const view = history([], ['legacy', '_none', '(other)', 'orders', 'site', '_other']);
    show(view);
    const select = screen.getByRole('combobox', { name: 'Route' });
    expect(within(select).getAllByRole('option').map((o) => o.textContent)).toEqual([
      'All routes',
      'orders',
      'site',
      'legacy (not in configuration)',
      'No route matched',
      'Other routes',
      'More routes (over the hourly limit)',
    ]);
  });

  it('reports a chosen route, or all routes, and keeps a route that is not in the lists yet selectable', async () => {
    const { user, onRouteChange } = show(FULL);
    await user.selectOptions(screen.getByRole('combobox', { name: 'Route' }), 'site');
    expect(onRouteChange).toHaveBeenLastCalledWith('site');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Route' }), 'All routes');
    expect(onRouteChange).toHaveBeenLastCalledWith(undefined);
  });

  it('selects the given route in the list, also while its answer is on its way', () => {
    show(null, { route: 'orders' });
    expect(screen.getByRole('combobox', { name: 'Route' })).toHaveValue('orders');
  });
});

describe('TrafficLoadCard styles', () => {
  const css = readFileSync(resolve(__dirname, 'TrafficLoadCard.module.css'), 'utf8');

  it('mixes the two existing tokens with color-mix and uses no colour literal', () => {
    expect(css).toMatch(/color-mix\(in srgb, var\(--accent\)/);
    expect(css).toContain('var(--color-surface-subtle)');
    expect(css).toContain('var(--color-primary)');
    expect(css).toContain('var(--color-danger)');
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\brgba?\(|\bhsla?\(/);
  });

  it('keeps the steps apart in forced colours with system colours and a frame that grows with the step', () => {
    const forced = /@media \(forced-colors: active\)\s*\{([\s\S]*)\}\s*$/.exec(css)?.[1] ?? '';
    expect(forced).toContain('forced-color-adjust: none');
    expect(forced).toMatch(/color-mix\(in srgb, Highlight var\(--mix, 0%\), Canvas\)/);
    for (const [step, frame] of [['3', '1px'], ['4', '2px'], ['5', '3px']]) {
      expect(forced).toMatch(new RegExp(`\\.cell\\[data-step='${step}'\\][^{]*\\{\\s*--frame:\\s*${frame};`));
    }
    expect(forced).toMatch(/\.cell\[data-step='0'\][^{]*\{[^}]*dashed CanvasText/);
  });

  it('hides the numbers table visually without taking it out of the accessibility tree', () => {
    expect(css).toMatch(/\.visuallyHidden\s*\{[^}]*clip-path:\s*inset\(50%\)/);
    expect(css).not.toMatch(/\.visuallyHidden\s*\{[^}]*display:\s*none/);
  });

  it('declares the accent on the card for both metrics, not only on the grid, so the legend swatches get a fill', () => {
    const rule = (selector: string) => {
      const escaped = selector.replace(/[.[\]'=()]/g, '\\$&');
      return new RegExp(`(?:^|\\})\\s*${escaped}\\s*\\{([^}]*)\\}`, 'm').exec(css)?.[1] ?? '';
    };
    expect(rule('.card')).toMatch(/--accent:\s*var\(--color-primary\)/);
    expect(rule(".card[data-metric='errors']")).toMatch(/--accent:\s*var\(--color-danger\)/);
    expect(rule('.grid')).not.toContain('--accent');
    expect(css).not.toMatch(/\.grid\[data-metric/);
  });

  it('hides with the standard visually hidden rule', () => {
    const body = /\.visuallyHidden\s*\{([^}]*)\}/.exec(css)?.[1] ?? '';
    for (const declaration of [
      /position:\s*absolute/,
      /width:\s*1px/,
      /height:\s*1px/,
      /overflow:\s*hidden/,
      /clip:\s*rect\(0,\s*0,\s*0,\s*0\)/,
      /clip-path:\s*inset\(50%\)/,
      /white-space:\s*nowrap/,
      /margin:\s*-1px/,
      /border:\s*0/,
      /padding:\s*0/,
    ]) {
      expect(body).toMatch(declaration);
    }
  });

  it('draws the five steps and the empty step, keeps cells at least 14 px with a 3 px gap, and scrolls sideways', () => {
    for (const step of [0, 1, 2, 3, 4, 5]) expect(css).toContain(`data-step='${step}'`);
    expect(css).toMatch(/min-width:\s*14px/);
    expect(css).toMatch(/gap:\s*3px/);
    expect(css).toMatch(/overflow-x:\s*auto/);
  });
});
