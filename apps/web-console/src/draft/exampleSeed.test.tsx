import { render, screen, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { ApiProvider } from '../api/ApiContext';
import { appRoutes } from '../routes';
import { loadDemoConfig } from './example';
import { ExampleSeedProvider } from './exampleSeed';

function renderExample(path: string, seed: Parameters<typeof ExampleSeedProvider>[0]['seed'] | undefined) {
  const router = createMemoryRouter(appRoutes, { initialEntries: [path] });
  const app = <RouterProvider router={router} />;
  return render(
    <ApiProvider api={null}>{seed === undefined ? app : <ExampleSeedProvider seed={seed}>{app}</ExampleSeedProvider>}</ApiProvider>,
  );
}

describe('the draft example mode starts from', () => {
  it('is the small example when nothing provides a seed, which is what the tests rely on', async () => {
    renderExample('/routes', undefined);
    expect(await screen.findByText('1 route')).toBeInTheDocument();
  });

  it('is the small example when the seed is null', async () => {
    renderExample('/routes', null);
    expect(await screen.findByText('1 route')).toBeInTheDocument();
  });

  it('is the seed when one is provided, made once for the mounted console', async () => {
    const seed = vi.fn(loadDemoConfig);
    renderExample('/routes', seed);
    expect(await screen.findByText('30 routes')).toBeInTheDocument();
    expect((await screen.findAllByRole('link', { name: 'storefront-home' })).length).toBeGreaterThan(0);
    expect(screen.queryByRole('link', { name: 'echo-route' })).toBeNull();
    expect(seed).toHaveBeenCalledTimes(1);
  });

  it('shows the seed on the Overview counts, and keeps the schema check clean', async () => {
    renderExample('/', loadDemoConfig);
    expect((await screen.findAllByText('No structural issues')).length).toBeGreaterThan(0);
    const main = screen.getByRole('main');
    const count = (label: string) => within(main).getByText(label).nextElementSibling?.textContent;
    expect([count('Listeners'), count('Routes'), count('Upstreams'), count('Policies'), count('Plugins')]).toEqual(['21', '30', '26', '27', '8']);
  });
});
