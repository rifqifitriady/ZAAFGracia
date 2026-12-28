import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { mountTracked, unmountMounted, warmManagedChunk, WARM_LIMIT_MS } from './test/bootRoots';

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/problem+json' } });

beforeAll(warmManagedChunk, WARM_LIMIT_MS);

afterEach(async () => {
  await unmountMounted();
  document.body.innerHTML = '';
  window.history.pushState({}, '', '/');
});

describe('mountConsole when the first look gets no usable answer', () => {
  it('shows a failure with Try again and does not fall back to another console', async () => {
    let up = false;
    const fetchImpl = (async (url: string) => {
      if (url !== '/api/auth/session') throw new Error(`unexpected ${url}`);
      if (!up) throw new TypeError('network down');
      return json(401, { mode: 'managed', login_url: '/auth/login' });
    }) as unknown as typeof fetch;
    const root = document.body.appendChild(document.createElement('div'));
    await mountTracked(root, { fetch: fetchImpl, pathname: '/' });
    expect(await screen.findByRole('alert')).toHaveTextContent('The console could not load: The console server did not answer.');
    // Neither the local console's sign-in nor its example mode is shown.
    expect(screen.queryByText(/local console/i)).toBeNull();
    up = true;
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it.each([500, 503, 429])('treats HTTP %s as a failure too', async (status) => {
    const fetchImpl = (async () => json(status, { code: 'x' })) as unknown as typeof fetch;
    const root = document.body.appendChild(document.createElement('div'));
    await mountTracked(root, { fetch: fetchImpl, pathname: '/' });
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });
});
