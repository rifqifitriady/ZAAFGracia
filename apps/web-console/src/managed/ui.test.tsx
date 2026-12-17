import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { Announcer, AnnouncementRegion, useAnnounceChange, useAnnouncements } from './ui';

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
