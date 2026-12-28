import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { SessionEndedPanel } from './SignInPages';

describe('SessionEndedPanel', () => {
  it('has the sign-in link and the original sentence when nothing was unsaved', () => {
    render(<SessionEndedPanel />);
    expect(screen.getByRole('link', { name: 'Sign in again' })).toHaveAttribute('href', expect.stringContaining('/auth/login'));
    expect(screen.getByRole('alert')).toHaveTextContent('Your session ended. Sign in again.');
    expect(screen.queryByText(/unsaved edits/i)).toBeNull();
  });

  it.each([
    ['held', /kept in this browser tab/],
    ['too_large', /too large/],
    ['unavailable', /does not let the console keep/],
  ] as const)('tells what happens to unsaved edits when the result is %s', (held, pattern) => {
    render(<SessionEndedPanel held={held} />);
    expect(screen.getByText(pattern)).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent(pattern);
  });

  it('says nothing extra for none', () => {
    render(<SessionEndedPanel held="none" />);
    expect(screen.queryByText(/unsaved edits/i)).toBeNull();
  });
});
