import { render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { ManagedEnvProvider } from '../managed/ManagedContext';
import type { ManagedApi } from '../managed/ManagedApi';
import { managedRouting } from '../managed/managedRoutes';

/**
 * Renders the managed console at `path` (a full URL: `/sets/payments/configuration` is inside the set
 * "payments", `/` is the set list) with a memory router whose route table and basename come from the same
 * function the browser start-up uses.
 */
export function renderManaged(path: string, api: ManagedApi, assign: (url: string) => void = () => undefined) {
  const { routes, basename } = managedRouting(path.split(/[?#]/, 1)[0]!);
  const router = createMemoryRouter(routes, { initialEntries: [path], basename });
  const user = userEvent.setup();
  const utils = render(
    <ManagedEnvProvider env={{ api, assign }}>
      <RouterProvider router={router} />
    </ManagedEnvProvider>,
  );
  return { ...utils, router, user };
}
