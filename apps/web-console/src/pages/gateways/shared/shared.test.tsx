import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { Chips } from './Chips';
import { ColumnChooser } from './ColumnChooser';
import { CopyId } from './CopyId';
import { PreviewDialog } from './PreviewDialog';
import { RowMenu } from './RowMenu';
import { SampleBadge, SampleNote, WillDoCard } from './SampleNotice';

describe('Chips', () => {
  it('shows None when there are no labels', () => {
    render(<Chips labels={[]} />);
    expect(screen.getByText('None')).toBeInTheDocument();
  });

  it('shows up to the limit and names the rest in a +N overflow', () => {
    render(<Chips labels={['a:1', 'b:2', 'c:3', 'd:4']} max={2} />);
    expect(screen.getByText('a:1')).toBeInTheDocument();
    expect(screen.getByText('b:2')).toBeInTheDocument();
    expect(screen.queryByText('c:3')).toBeNull();
    const more = screen.getByText('+2');
    expect(more.parentElement).toHaveTextContent('+2 more labels: c:3, d:4');
  });
});

describe('RowMenu', () => {
  it('opens from a labelled button, runs the chosen action, and skips disabled items', async () => {
    const user = userEvent.setup();
    const onAction = vi.fn();
    render(
      <RowMenu
        label="Actions for alpha"
        onAction={onAction}
        items={[
          { id: 'view', label: 'View details' },
          { id: 'attach', label: 'Attach', isDisabled: true },
          { id: 'terminate', label: 'Terminate', tone: 'danger' },
        ]}
      />,
    );
    const trigger = screen.getByRole('button', { name: 'Actions for alpha' });
    await user.click(trigger);
    const menu = await screen.findByRole('menu');
    expect(within(menu).getAllByRole('menuitem').map((i) => i.textContent)).toEqual(['View details', 'Attach', 'Terminate']);
    expect(within(menu).getByRole('menuitem', { name: 'Attach' })).toHaveAttribute('aria-disabled', 'true');
    await user.click(within(menu).getByRole('menuitem', { name: 'Terminate' }));
    expect(onAction).toHaveBeenCalledWith('terminate');
  });

  it('opens with the keyboard', async () => {
    const user = userEvent.setup();
    render(<RowMenu label="Actions" onAction={() => undefined} items={[{ id: 'a', label: 'One' }]} />);
    await user.tab();
    await user.keyboard('{Enter}');
    expect(await screen.findByRole('menuitem', { name: 'One' })).toBeInTheDocument();
  });
});

describe('ColumnChooser', () => {
  it('toggles optional columns and keeps the required one on', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <ColumnChooser
        columns={[
          { id: 'name', label: 'Name', required: true },
          { id: 'region', label: 'Region' },
        ]}
        visible={['name', 'region']}
        onChange={onChange}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Choose columns' }));
    const items = await screen.findAllByRole('menuitemcheckbox');
    expect(items.map((i) => i.textContent)).toEqual(['Name', 'Region']);
    expect(items[0]).toHaveAttribute('aria-disabled', 'true');
    expect(items[1]).toHaveAttribute('aria-checked', 'true');
    await user.click(items[1]!);
    expect(onChange).toHaveBeenCalledWith(['name']);
  });
});

describe('PreviewDialog', () => {
  it('says it is a preview, changes nothing, and closes', async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    render(<PreviewDialog isOpen action="Terminate network" onClose={onClose} />);
    const dialog = await screen.findByRole('dialog', { name: 'Preview only' });
    expect(dialog).toHaveTextContent('Terminate network is not available yet. Nothing was changed.');
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(onClose).toHaveBeenCalled();
  });
});

describe('CopyId', () => {
  it('copies the id and announces it', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    render(<CopyId value="abc-123" label="Gateway ID" />);
    expect(screen.getByText('abc-123')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Copy Gateway ID' }));
    expect(writeText).toHaveBeenCalledWith('abc-123');
    expect(await screen.findByText('Copied')).toBeInTheDocument();
  });

  it('says so when the clipboard is unavailable', async () => {
    const user = userEvent.setup();
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
    render(<CopyId value="abc" label="ID" />);
    await user.click(screen.getByRole('button', { name: 'Copy ID' }));
    expect(await screen.findByText('Copy failed')).toBeInTheDocument();
  });
});

describe('sample data markers', () => {
  it('has a badge and a note that names the area', () => {
    render(
      <MemoryRouter>
        <SampleBadge />
        <SampleNote area="Event Gateway" />
        <WillDoCard description="Do things." prerequisites="Backend X." />
      </MemoryRouter>,
    );
    expect(screen.getByText('Sample data')).toBeInTheDocument();
    expect(screen.getByRole('note')).toHaveTextContent(/Event Gateway has no backend in this product yet/);
    expect(screen.getByText('Do things.')).toBeInTheDocument();
    expect(screen.getByText('Backend X.')).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'What this page will do' })).toBeInTheDocument();
  });
});
