import { screen } from '@testing-library/react';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { mountTracked, unmountMounted, warmManagedChunk, WARM_LIMIT_MS } from './test/bootRoots';

const managedFetch = (async (url: string) => {
  if (url === '/api/auth/session') {
    return new Response(JSON.stringify({ mode: 'managed', login_url: '/auth/login' }), {
      status: 401,
      headers: { 'content-type': 'application/problem+json' },
    });
  }
  throw new Error(`unexpected ${url}`);
}) as unknown as typeof fetch;

beforeAll(warmManagedChunk, WARM_LIMIT_MS);

afterEach(async () => {
  await unmountMounted();
  document.body.innerHTML = '';
  window.history.pushState({}, '', '/');
});

describe('mountConsole', () => {
  it('mounts the managed console at the root when the console server answers', async () => {
    const root = document.body.appendChild(document.createElement('div'));
    await mountTracked(root, { fetch: managedFetch, pathname: '/' });
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toHaveAttribute('href', '/auth/login?return=%2F');
  });

  it('uses /sets/<name> as the router basename inside a set', async () => {
    window.history.pushState({}, '', '/sets/payments/configuration');
    const root = document.body.appendChild(document.createElement('div'));
    await mountTracked(root, { fetch: managedFetch, pathname: '/sets/payments/configuration' });
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toHaveAttribute(
      'href',
      '/auth/login?return=%2Fsets%2Fpayments%2Fconfiguration',
    );
  });
});
