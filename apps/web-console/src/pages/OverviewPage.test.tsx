import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../test/renderApp';

describe('Overview', () => {
  it('shows configuration counts and the disconnected banner, no traffic metrics', async () => {
    renderApp('/');
    expect(await screen.findByText('No gateway is connected. Configuration changes are not live.')).toBeInTheDocument();
    const main = screen.getByRole('main');
    const count = (label: string) => within(main).getByText(label).nextElementSibling?.textContent;
    expect(count('Listeners')).toBe('1');
    expect(count('Routes')).toBe('1');
    expect(count('Upstreams')).toBe('1');
    expect(count('Policies')).toBe('1');
    expect(count('Plugins')).toBe('0');
    expect(within(main).queryByText(/req\/s|latency|error rate/i)).toBeNull();
  });
});
