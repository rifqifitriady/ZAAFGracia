import { render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { ManagedEnvProvider } from '../managed/ManagedContext';
import type { ManagedApi } from '../managed/ManagedApi';
import { rootRoutes, setRoutes } from '../managed/managedRoutes';

/**
 * Renders the managed console at `path` (a full URL: `/sets/payments/configuration` is inside the set
 * "payments", `/` is the set list) with a memory router that has the same basename main.tsx derives.
 */
export function renderManaged(path: string, api: ManagedApi, assign: (url: string) => void = () => undefined) {
  const match = /^\/sets\/([^/]+)/.exec(path);
  const basename = match ? `/sets/${match[1]}` : '';
  const setName = match ? decodeURIComponent(match[1]!) : null;
  const router = createMemoryRouter(setName === null ? rootRoutes() : setRoutes(setName), { initialEntries: [path], basename });
  const user = userEvent.setup();
  const utils = render(
    <ManagedEnvProvider env={{ api, assign }}>
      <RouterProvider router={router} />
    </ManagedEnvProvider>,
  );
  return { ...utils, router, user };
}
