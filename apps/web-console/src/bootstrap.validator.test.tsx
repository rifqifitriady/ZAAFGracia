import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const load = vi.hoisted(() => vi.fn<() => Promise<void>>());
vi.mock('./schema/schemaCheck', async (original) => ({ ...(await original<typeof import('./schema/schemaCheck')>()), loadSchemaValidator: load }));

import { mountTracked, unmountMounted } from './test/bootRoots';

const actFlag = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean };
let before: boolean | undefined;
beforeEach(() => {
  before = actFlag.IS_REACT_ACT_ENVIRONMENT;
  actFlag.IS_REACT_ACT_ENVIRONMENT = false;
});
afterEach(async () => {
  await unmountMounted();
  load.mockReset();
  actFlag.IS_REACT_ACT_ENVIRONMENT = before;
  document.body.innerHTML = '';
});

describe('mountConsole: the schema validator chunk does not load', () => {
  it('says so with Try again, and Try again starts the console once the chunk can be loaded', async () => {
    load.mockRejectedValueOnce(new TypeError('Failed to fetch dynamically imported module')).mockResolvedValue(undefined);
    const fetchLocal = (async () => new Response('{}', { status: 404 })) as unknown as typeof fetch;
    await mountTracked(document.body.appendChild(document.createElement('div')), { fetch: fetchLocal, pathname: '/' });
    expect(await screen.findByRole('alert')).toHaveTextContent('The console files could not be loaded.');
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('navigation')).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(2);
  });
});
