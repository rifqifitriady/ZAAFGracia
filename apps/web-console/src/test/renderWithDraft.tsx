import { render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { createMemoryRouter, RouterProvider } from 'react-router';
import type { GatewayConfig } from '../contract/native-config';
import { DraftProvider } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';

/**
 * Renders one page (no shell) over a chosen draft and base, in example mode. Use it when a test
 * needs a draft that would take many editor steps to build.
 */
export function renderWithDraft(page: ReactNode, draft: GatewayConfig, base: GatewayConfig = loadExampleConfig()) {
  const router = createMemoryRouter([{ path: '*', element: <DraftProvider initialConfig={draft} base={base}>{page}</DraftProvider> }]);
  const user = userEvent.setup();
  return { ...render(<RouterProvider router={router} />), router, user };
}
