import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { utcTime } from './format';
import { Time } from './Time';

describe('Time', () => {
  it('gives the machine value and the UTC form as the title', () => {
    render(<Time value="2026-12-14T10:00:00Z" />);
    const time = document.querySelector('time')!;
    expect(time).toHaveAttribute('datetime', '2026-12-14T10:00:00.000Z');
    expect(time).toHaveAttribute('title', '2026-12-14 10:00:00 UTC');
  });

  it('shows a dash, and does not throw, for a value that is not a time', () => {
    for (const value of ['not a time', '', null, undefined, 12 as never, `${'9'.repeat(5000)}`]) {
      const { container, unmount } = render(<Time value={value} />);
      expect(container.querySelector('time')).toBeNull();
      expect(screen.getByText('—')).toBeInTheDocument();
      unmount();
    }
    expect(utcTime('not a time')).toBe('');
    expect(utcTime(null)).toBe('');
  });
});
