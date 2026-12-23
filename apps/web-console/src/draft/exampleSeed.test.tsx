import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiProvider } from '../api/ApiContext';
import { appRoutes } from '../routes';
import { loadDemoConfig } from './demo';
import { ExampleSeedProvider, SEED_TIMEOUT_MS } from './exampleSeed';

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
    const seed = vi.fn(async () => loadDemoConfig());
    renderExample('/routes', seed);
    expect(await screen.findByText('30 routes')).toBeInTheDocument();
    expect((await screen.findAllByRole('link', { name: 'storefront-home' })).length).toBeGreaterThan(0);
    expect(screen.queryByRole('link', { name: 'echo-route' })).toBeNull();
    expect(seed).toHaveBeenCalledTimes(1);
  });

  it('falls back to the small example when the seed cannot be loaded, instead of a blank page', async () => {
    renderExample('/routes', () => Promise.reject(new TypeError('Failed to fetch dynamically imported module')));
    expect(await screen.findByText('1 route')).toBeInTheDocument();
    expect((await screen.findAllByRole('link', { name: 'echo-route' })).length).toBeGreaterThan(0);
    const notice = await screen.findByText('The small example is shown because the demo data could not be loaded.');
    expect(notice.closest('[role="status"]')).not.toBeNull();
  });

  it('says it is opening the console while the seed is loading', async () => {
    let answer!: (config: ReturnType<typeof loadDemoConfig>) => void;
    renderExample('/routes', () => new Promise((resolve) => void (answer = resolve)));
    expect(await screen.findByRole('status')).toHaveTextContent('Checking the session and loading the draft…');
    expect(screen.queryByRole('navigation', { name: 'Main navigation' })).toBeNull();
    answer(loadDemoConfig());
    expect(await screen.findByText('30 routes')).toBeInTheDocument();
  });

  it('shows the seed on the Overview counts, and keeps the schema check clean', async () => {
    renderExample('/', async () => loadDemoConfig());
    expect((await screen.findAllByText('No structural issues')).length).toBeGreaterThan(0);
    const main = screen.getByRole('main');
    const count = (label: string) => within(main).getByText(label).nextElementSibling?.textContent;
    expect([count('Listeners'), count('Routes'), count('Upstreams'), count('Policies'), count('Plugins')]).toEqual(['21', '30', '26', '27', '8']);
  });

  describe('when the seed does not answer', () => {
    const notice = 'The small example is shown because the demo data could not be loaded.';
    afterEach(() => vi.useRealTimers());

    it('waits for the load timeout, then shows the small example and a short notice', async () => {
      vi.useFakeTimers();
      renderExample('/routes', () => new Promise(() => {}));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(SEED_TIMEOUT_MS - 1);
      });
      expect(screen.getByText('Checking the session and loading the draft…')).toBeInTheDocument();
      expect(screen.queryByText(notice)).toBeNull();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(screen.getByText('1 route')).toBeInTheDocument();
      expect(screen.getByText(notice).closest('[role="status"]')).not.toBeNull();
    });

    it('does not replace the draft with the demo if the seed arrives after the timeout', async () => {
      vi.useFakeTimers();
      let answer!: (config: ReturnType<typeof loadDemoConfig>) => void;
      renderExample('/routes', () => new Promise((resolve) => void (answer = resolve)));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(SEED_TIMEOUT_MS);
      });
      expect(screen.getByText('1 route')).toBeInTheDocument();
      await act(async () => {
        answer(loadDemoConfig());
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText('1 route')).toBeInTheDocument();
      expect(screen.queryByText('30 routes')).toBeNull();
    });

    it('shows no notice when the seed answers in time, and the notice can be dismissed', async () => {
      vi.useFakeTimers();
      renderExample('/routes', async () => loadDemoConfig());
      await act(async () => {
        await vi.advanceTimersByTimeAsync(SEED_TIMEOUT_MS * 2);
      });
      expect(screen.getByText('30 routes')).toBeInTheDocument();
      expect(screen.queryByText(notice)).toBeNull();
      cleanup();

      renderExample('/routes', () => Promise.reject(new Error('offline')));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(screen.getByText(notice)).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
      expect(screen.queryByText(notice)).toBeNull();
      expect(screen.getByText('1 route')).toBeInTheDocument();
    });
  });
});
