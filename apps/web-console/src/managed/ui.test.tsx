import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { NoAnswer } from '../api/client';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { Announcer, AnnouncementRegion, CopyValue, FleetBadge, LoadMore, useAnnounceChange, useAnnouncements } from './ui';
import type { FleetState } from './fleet';

describe('Announcer', () => {
  it('says nothing on the first render, and nothing while the text stays the same', () => {
    const { rerender } = render(<Announcer text="payments: Active" />);
    expect(screen.getByRole('status')).toHaveTextContent('');
    rerender(<Announcer text="payments: Active" />);
    rerender(<Announcer text="payments: Active" />);
    expect(screen.getByRole('status')).toHaveTextContent('');
  });

  it('announces a change once, and not again when a later poll brings the same text', () => {
    const { rerender } = render(<Announcer text="Active" />);
    rerender(<Announcer text="Refused by 1 node" />);
    expect(screen.getByRole('status').querySelectorAll('p')).toHaveLength(1);
    expect(screen.getByRole('status')).toHaveTextContent('Refused by 1 node');
    rerender(<Announcer text="Refused by 1 node" />);
    rerender(<Announcer text="Refused by 1 node" />);
    expect(screen.getByRole('status').querySelectorAll('p')).toHaveLength(1);
  });

  it('does not announce the first text that follows an empty one, and compares with the last known text after a gap', () => {
    const { rerender } = render(<Announcer text="" />);
    rerender(<Announcer text="Active" />);
    expect(screen.getByRole('status')).toHaveTextContent('');
    // The view restarts (text unknown for a moment) and comes back with the same state: no news.
    rerender(<Announcer text="" />);
    rerender(<Announcer text="Active" />);
    expect(screen.getByRole('status')).toHaveTextContent('');
    // It comes back with another state: that is a change.
    rerender(<Announcer text="" />);
    rerender(<Announcer text="Waiting for nodes" />);
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for nodes');
  });

  it('is a polite status region and is hidden visually only', () => {
    render(<Announcer text="x" />);
    expect(screen.getByRole('status')).toHaveClass('visually-hidden');
  });

  it('keeps only the last five messages', () => {
    const { rerender } = render(<Announcer text="s0" />);
    for (let i = 1; i <= 8; i += 1) rerender(<Announcer text={`s${i}`} />);
    const kept = [...screen.getByRole('status').querySelectorAll('p')].map((p) => p.textContent);
    expect(kept).toEqual(['s4', 's5', 's6', 's7', 's8']);
  });
});

describe('Announcer: only what is shown is spoken', () => {
  const Row = ({ text, shown }: { text: string; shown: boolean }) => {
    const { messages, announce } = useAnnouncements();
    useAnnounceChange(text, announce, shown);
    return <AnnouncementRegion messages={messages} />;
  };

  it('follows a hidden row without announcing, and does not announce a change that happened while it was hidden', () => {
    const { rerender } = render(<Row text="payments: Active" shown />);
    rerender(<Row text="payments: Stale" shown={false} />);
    expect(screen.getByRole('status')).toHaveTextContent('');
    rerender(<Row text="payments: Stale" shown />);
    expect(screen.getByRole('status')).toHaveTextContent('');
    rerender(<Row text="payments: Active" shown />);
    expect(screen.getByRole('status')).toHaveTextContent('payments: Active');
  });
});

describe('CopyValue', () => {
  it('shows the short form, copies the whole value and says it was copied', async () => {
    const user = userEvent.setup();
    render(<CopyValue value={'ab'.repeat(32)} shown="abababababab" label="content hash" />);
    expect(screen.getByText('abababababab')).toHaveAttribute('title', 'ab'.repeat(32));
    await user.click(screen.getByRole('button', { name: 'Copy content hash' }));
    expect(await navigator.clipboard.readText()).toBe('ab'.repeat(32));
    expect(await screen.findByText('Copied')).toBeInTheDocument();
  });

  it('says so when copying did not work', async () => {
    const user = userEvent.setup();
    vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('denied'));
    render(<CopyValue value="abc" label="content hash" />);
    await user.click(screen.getByRole('button', { name: 'Copy content hash' }));
    expect(await screen.findByText('Copy failed')).toBeInTheDocument();
    vi.restoreAllMocks();
  });
});

describe('LoadMore', () => {
  const base = { next: null, loadingMore: false, moreError: null, loadMore: async () => undefined, items: [] as unknown[] };

  it('shows no button when there is no further page and no failure', () => {
    render(<LoadMore paged={base} />);
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('keeps the button focusable while a page is on its way, and does nothing when it is pressed', async () => {
    const user = userEvent.setup();
    const loadMore = vi.fn(async () => undefined);
    const { rerender } = render(<LoadMore paged={{ ...base, next: 4, loadMore }} />);
    const button = screen.getByRole('button', { name: 'Load more' });
    button.focus();
    expect(button).toBeEnabled();
    rerender(<LoadMore paged={{ ...base, next: 4, loadingMore: true, loadMore }} />);
    const busy = screen.getByRole('button', { name: 'Loading…' });
    expect(busy).toHaveAttribute('aria-disabled', 'true');
    expect(busy).not.toBeDisabled();
    expect(busy).toHaveFocus();
    await user.click(busy);
    expect(loadMore).not.toHaveBeenCalled();
  });

  it('says how many rows a page added, politely, and nothing when it added none', () => {
    const rows = (n: number) => Array.from({ length: n }, (_, i) => i);
    const { rerender } = render(<LoadMore paged={{ ...base, next: 4, items: rows(50) }} />);
    expect(screen.getByRole('status')).toHaveTextContent('');
    rerender(<LoadMore paged={{ ...base, next: 4, loadingMore: true, items: rows(50) }} />);
    rerender(<LoadMore paged={{ ...base, next: null, items: rows(53) }} />);
    expect(screen.getByRole('status')).toHaveTextContent('3 more rows loaded');
    rerender(<LoadMore paged={{ ...base, next: 4, loadingMore: true, items: rows(53) }} />);
    rerender(<LoadMore paged={{ ...base, next: 4, moreError: new NoAnswer(), items: rows(53) }} />);
    expect(screen.getByRole('status')).toHaveTextContent('');
  });

  it('says nothing about a refresh that replaces the rows while a page was on its way, however the count changed', () => {
    const rows = (n: number) => Array.from({ length: n }, (_, i) => ({ id: i }));
    const { rerender } = render(<LoadMore paged={{ ...base, next: 4, items: rows(50) }} />);
    rerender(<LoadMore paged={{ ...base, next: 4, loadingMore: true, items: rows(50) }} />);
    // A refresh ended the read and brought a new first page (new row objects) with more rows than before.
    rerender(<LoadMore paged={{ ...base, next: 4, loadingMore: false, items: rows(53) }} />);
    expect(screen.getByRole('status')).toHaveTextContent('');
  });

  it('has the busy button look disabled: the stylesheet gives an aria-disabled button the disabled rule', () => {
    // The CSS cannot be rendered here, so this reads the rule: the three selectors share one block.
    const buttonStyles = readFileSync(resolve(__dirname, '../ui/Button.module.css'), 'utf8');
    expect(buttonStyles).toMatch(/\.button\[data-disabled\],\s*\.button\[aria-disabled='true'\],\s*\.button:disabled\s*\{/);
  });

  it('says what failed and keeps the button to try again', () => {
    render(<LoadMore paged={{ ...base, next: 4, moreError: new NoAnswer() }} />);
    expect(screen.getByRole('alert')).toHaveTextContent('The console server did not answer.');
    expect(screen.getByRole('button', { name: 'Load more' })).toBeInTheDocument();
  });
});

describe('FleetBadge', () => {
  const fleet = (tone: FleetState['tone']) => ({ key: 'active', label: 'Active', tone, detail: '', retrying: false, success: tone === 'success' }) as FleetState;

  it('keeps its tone when the view is current, and does not keep the success tone of one that is out of date', () => {
    const { rerender } = render(<FleetBadge fleet={fleet('success')} />);
    const badge = () => screen.getByText('Active', { exact: false }).closest('span')!;
    const fresh = badge().className;
    rerender(<FleetBadge fleet={fleet('success')} asOf="16 Dec 2026, 11:00" />);
    expect(screen.getByText(/as of/i)).toBeInTheDocument();
    expect(badge().className).not.toBe(fresh);
    // A warning or an error stays one when old: bad news does not become calm with age.
    rerender(<FleetBadge fleet={fleet('danger')} asOf="16 Dec 2026, 11:00" />);
    const danger = badge().className;
    rerender(<FleetBadge fleet={fleet('danger')} />);
    expect(badge().className).toBe(danger);
  });
});
