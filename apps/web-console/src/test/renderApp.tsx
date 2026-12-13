import { render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { ApiProvider } from '../api/ApiContext';
import type { ConsoleApi } from '../api/client';
import { appRoutes } from '../routes';

/**
 * Renders the whole app (shell, provider, routes) at `path` with a memory router.
 * Without `api` the app is in example mode (U1); with one it is the local console (U2).
 */
export function renderApp(path = '/', api: ConsoleApi | null = null) {
  const router = createMemoryRouter(appRoutes, { initialEntries: [path] });
  const user = userEvent.setup();
  const utils = render(
    <ApiProvider api={api}>
      <RouterProvider router={router} />
    </ApiProvider>,
  );
  return { ...utils, router, user };
}
