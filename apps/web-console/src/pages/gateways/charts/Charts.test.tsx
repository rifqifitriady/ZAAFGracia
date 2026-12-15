import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { BarList, BarColumns, DonutChart, LineChart, StackedColumns } from './Charts';

describe('BarList', () => {
  it('prints every label and value as text, with bar widths relative to the largest', () => {
    render(
      <BarList
        label="Model usage"
        data={[
          { label: 'a', value: 20 },
          { label: 'b', value: 5 },
        ]}
      />,
    );
    const list = screen.getByRole('list', { name: 'Model usage' });
    const items = within(list).getAllByRole('listitem');
    expect(items.map((i) => i.textContent)).toEqual(['a20', 'b5']);
    const bars = list.querySelectorAll<HTMLElement>('[data-bar]');
    expect(bars[0]!.style.width).toBe('100%');
    expect(bars[1]!.style.width).toBe('25%');
  });

  it('formats values and says so when there is no data', () => {
    const { rerender } = render(<BarList label="Cost" data={[{ label: 'x', value: 1.5 }]} format={(v) => `$${v.toFixed(2)}`} />);
    expect(screen.getByText('$1.50')).toBeInTheDocument();
    rerender(<BarList label="Cost" data={[]} />);
    expect(screen.getByText('No data')).toBeInTheDocument();
  });
});

describe('BarColumns', () => {
  it('prints the values as text under a labelled list', () => {
    render(<BarColumns label="Provider usage" data={[{ label: 'azure', value: 21 }, { label: 'openai', value: 17 }]} />);
    const items = within(screen.getByRole('list', { name: 'Provider usage' })).getAllByRole('listitem');
    expect(items.map((i) => i.textContent)).toEqual(['21azure', '17openai']);
  });
});

describe('StackedColumns', () => {
  const rows = [
    { label: 'route-a', parts: [{ name: '400', value: 2 }, { name: '429', value: 2 }] },
    { label: 'route-b', parts: [{ name: '400', value: 1 }, { name: '429', value: 0 }] },
  ];
  it('gives each column a text breakdown and a legend', () => {
    render(<StackedColumns label="Security report" rows={rows} seriesNames={['400', '429']} />);
    const list = screen.getByRole('list', { name: 'Security report' });
    expect(within(list).getByText('route-a')).toBeInTheDocument();
    expect(list).toHaveTextContent('400: 2, 429: 2');
    expect(within(screen.getByRole('list', { name: 'Security report: legend' })).getAllByRole('listitem').map((i) => i.textContent)).toEqual(['400', '429']);
  });
});

describe('DonutChart', () => {
  it('names the image, lists each slice with its share, and shows the total', () => {
    render(<DonutChart label="Status codes" data={[{ label: '2xx', value: 38 }, { label: '4xx', value: 6 }, { label: '5xx', value: 0 }]} />);
    const image = screen.getByRole('img', { name: /Status codes: 2xx 38 \(86%\), 4xx 6 \(14%\), 5xx 0 \(0%\)/ });
    expect(image).toBeInTheDocument();
    const legend = screen.getByRole('list', { name: 'Status codes: legend' });
    expect(within(legend).getAllByRole('listitem').map((i) => i.textContent)).toEqual(['2xx38 (86%)', '4xx6 (14%)', '5xx0 (0%)']);
    // Zero slices draw no segment.
    expect(image.querySelectorAll('[data-segment]')).toHaveLength(2);
  });

  it('draws nothing but a message for an all-zero chart', () => {
    render(<DonutChart label="Status codes" data={[{ label: '2xx', value: 0 }]} />);
    expect(screen.getByText('No data')).toBeInTheDocument();
    expect(screen.queryByRole('img')).toBeNull();
  });
});

describe('LineChart', () => {
  const props = {
    label: 'Token usage',
    times: ['10:00', '11:00', '12:00'],
    series: [
      { name: 'openai', values: [10, 40, 20] },
      { name: 'azure', values: [5, 5, 30] },
    ],
  };

  it('has a text summary, a legend, axis labels and one line per series', () => {
    render(<LineChart {...props} />);
    const image = screen.getByRole('img', { name: /Token usage.*openai.*peak 40.*azure.*peak 30/ });
    expect(image.querySelectorAll('[data-line]')).toHaveLength(2);
    expect(within(screen.getByRole('list', { name: 'Token usage: legend' })).getAllByRole('listitem').map((i) => i.textContent)).toEqual(['openai', 'azure']);
    expect(screen.getAllByText('10:00').length).toBeGreaterThan(0);
  });

  it('offers the numbers as a data table on request', async () => {
    const user = userEvent.setup();
    render(<LineChart {...props} />);
    expect(screen.queryByRole('table')).toBeNull();
    const toggle = screen.getByRole('button', { name: 'Show data table' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await user.click(toggle);
    const table = screen.getByRole('table', { name: 'Token usage' });
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual(['Time', 'openai', 'azure']);
    expect(within(table).getAllByRole('row')).toHaveLength(4);
    expect(screen.getByRole('button', { name: 'Hide data table' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('region', { name: 'Token usage: data table' })).toHaveAttribute('tabindex', '0');
  });

  it('says so when there are no points', () => {
    render(<LineChart label="Token usage" times={[]} series={[]} />);
    expect(screen.getByText('No data')).toBeInTheDocument();
  });
});
