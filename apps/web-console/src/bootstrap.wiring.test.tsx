import { screen, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import userEvent from '@testing-library/user-event';
import { type ManagedModules } from './bootstrap';
import { mountTracked, unmountMounted, warmManagedChunk, WARM_LIMIT_MS } from './test/bootRoots';
import { loadExampleConfig } from './draft/example';
import { draftRead, meWith, revision, SET_ID, session, setSummary } from './test/fakeManagedApi';
import { OTHER_SET_ID } from './test/fakeManagedApi';

const problem = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/problem+json' } });
const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });

/** A console server with a signed-in user who is an editor on "payments" and a viewer on "search". */
const signedIn = (async (url: string) => {
  if (url === '/api/auth/session') return ok(session());
  if (url === '/api/managed/me') return ok(meWith('editor'));
  if (url === '/api/managed/sets') return ok({ items: [setSummary(), setSummary({ id: OTHER_SET_ID, name: 'search' })] });
  // What the draft boundary of an editor reads on opening a set.
  if (url === `/api/managed/sets/${SET_ID}`) return ok(setSummary());
  if (url === `/api/managed/sets/${SET_ID}/draft`) return ok(draftRead({ document: loadExampleConfig() }));
  if (url === `/api/managed/sets/${SET_ID}/revisions/5`) return ok({ ...revision(5), document: loadExampleConfig() });
  throw new Error(`unexpected ${url}`);
}) as unknown as typeof fetch;

const container = () => document.body.appendChild(document.createElement('div'));
const mount = async (deps: Parameters<typeof mountTracked>[1]) => void (await mountTracked(container(), deps));

// The start-up renders by itself, like in a browser, not inside a test's act().
const actFlag = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean };
let before: boolean | undefined;
beforeAll(warmManagedChunk, WARM_LIMIT_MS);
beforeEach(() => {
  before = actFlag.IS_REACT_ACT_ENVIRONMENT;
  actFlag.IS_REACT_ACT_ENVIRONMENT = false;
});

afterEach(async () => {
  await unmountMounted();
  actFlag.IS_REACT_ACT_ENVIRONMENT = before;
  document.body.innerHTML = '';
  window.history.pushState({}, '', '/');
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('mountConsole: the managed router', () => {
  it('opens a set at /sets/<name>/ with the set routes under the /sets/<name> basename', async () => {
    window.history.pushState({}, '', '/sets/payments/');
    await mount({ fetch: signedIn, pathname: '/sets/payments/' });
    expect(await screen.findByRole('heading', { name: 'payments' })).toBeInTheDocument();
    const nav = screen.getByRole('navigation', { name: 'Main navigation' });
    expect(within(nav).getByRole('link', { name: 'Configuration' })).toHaveAttribute('href', '/sets/payments/configuration');
    expect(within(nav).getByRole('link', { name: 'Overview' })).toHaveAttribute('href', '/sets/payments');
    expect(screen.queryByRole('heading', { name: 'Deployment sets' })).toBeNull();
  });

  it('opens the set list at the root, with links that stay at the root', async () => {
    await mount({ fetch: signedIn, pathname: '/' });
    expect(await screen.findByRole('heading', { name: 'Deployment sets' })).toBeInTheDocument();
    const nav = screen.getByRole('navigation', { name: 'Main navigation' });
    expect(within(nav).getByRole('link', { name: 'Activity' })).toHaveAttribute('href', '/activity');
  });

  it('says a set is not found when its name in the address cannot be decoded', async () => {
    window.history.pushState({}, '', '/sets/%E0%A4%A/');
    await mount({ fetch: signedIn, pathname: '/sets/%E0%A4%A/' });
    expect(await screen.findByRole('heading', { name: 'Deployment set not found' })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Deployment sets' })).toBeNull();
  });

  it('shows Loading the console while the first look is out', async () => {
    let answer!: (response: Response) => void;
    let calls = 0;
    // Only the first look is held back; the managed page's own session check is answered at once.
    const slow = (() =>
      ++calls === 1 ? new Promise<Response>((resolve) => void (answer = resolve)) : Promise.resolve(problem(401, { mode: 'managed' }))) as unknown as typeof fetch;
    const pending = mount({ fetch: slow, pathname: '/' });
    expect(await screen.findByRole('status')).toHaveTextContent('Loading the console…');
    answer(problem(401, { mode: 'managed', login_url: '/auth/login' }));
    await pending;
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toBeInTheDocument();
  });
});

describe('mountConsole: the other consoles', () => {
  const loadManaged = vi.fn<() => Promise<ManagedModules>>();

  afterEach(() => loadManaged.mockReset());

  it('mounts the local console for a local answer, and never loads the managed chunk', async () => {
    const local = (async (url: string) => {
      if (url === '/api/auth/session') return problem(401, { code: 'unauthenticated', title: 'x' });
      throw new Error(`unexpected ${url}`);
    }) as unknown as typeof fetch;
    await mount({ fetch: local, pathname: '/', loadManaged });
    expect(await screen.findByRole('heading', { name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
    expect(screen.queryByText('Sign in with your organisation account')).toBeNull();
    expect(loadManaged).not.toHaveBeenCalled();
  });

  it('mounts the example console for an answer that is not JSON, and never loads the managed chunk', async () => {
    const page = (async () => new Response('<html></html>', { status: 200, headers: { 'content-type': 'text/html' } })) as unknown as typeof fetch;
    await mount({ fetch: page, pathname: '/', loadManaged });
    expect(await screen.findByRole('navigation', { name: 'Main navigation' })).toBeInTheDocument();
    expect(screen.queryByText('Sign in with your organisation account')).toBeNull();
    expect(screen.queryByRole('heading', { name: 'Deployment sets' })).toBeNull();
    expect(loadManaged).not.toHaveBeenCalled();
  });
});

describe('mountConsole: example mode data', () => {
  const page = (async () => new Response('<html></html>', { status: 200, headers: { 'content-type': 'text/html' } })) as unknown as typeof fetch;

  it('starts from the demonstration configuration, not the small example', async () => {
    window.history.pushState({}, '', '/routes');
    await mount({ fetch: page });
    expect(await screen.findByText('30 routes')).toBeInTheDocument();
    expect(screen.queryByText('1 route')).toBeNull();
  });
});

describe('mountConsole: the managed chunk does not load', () => {
  const managedAnswer = (async () => problem(401, { mode: 'managed', login_url: '/auth/login' })) as unknown as typeof fetch;

  it('shows a failure with Try again instead of a blank page, and Try again loads the chunk once it can', async () => {
    const real = await import('./managed/ManagedApi');
    const context = await import('./managed/ManagedContext');
    const routes = await import('./managed/managedRoutes');
    let up = false;
    const loadManaged = vi.fn(async (): Promise<ManagedModules> => {
      if (!up) throw new TypeError('Failed to fetch dynamically imported module');
      return { createManagedHttpApi: real.createManagedHttpApi, ManagedEnvProvider: context.ManagedEnvProvider, managedRouting: routes.managedRouting };
    });
    await mount({ fetch: managedAnswer, pathname: '/', loadManaged });
    expect(await screen.findByRole('alert')).toHaveTextContent('The console could not load: The console files could not be loaded.');
    expect(screen.getByRole('heading', { name: 'The console could not load' })).toBeInTheDocument();
    up = true;
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toBeInTheDocument();
    expect(loadManaged).toHaveBeenCalledTimes(2);
  });

  it('shows the failure panel, not a Loading panel for good, when something throws after the look', async () => {
    const real = await import('./managed/ManagedApi');
    const context = await import('./managed/ManagedContext');
    const routes = await import('./managed/managedRoutes');
    let broken = true;
    const loadManaged = vi.fn(
      async (): Promise<ManagedModules> => ({
        createManagedHttpApi: real.createManagedHttpApi,
        ManagedEnvProvider: context.ManagedEnvProvider,
        managedRouting: (pathname) => {
          if (broken) throw new Error('route table failed');
          return routes.managedRouting(pathname);
        },
      }),
    );
    await mount({ fetch: managedAnswer, pathname: '/', loadManaged });
    expect(await screen.findByRole('alert')).toHaveTextContent('The console could not load: The request failed (code unexpected).');
    expect(screen.queryByText('Loading the console…')).toBeNull();
    broken = false;
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toBeInTheDocument();
  });

  it('shows Loading again while Try again is out', async () => {
    let answer!: (response: Response) => void;
    let calls = 0;
    const fetchImpl = (() => {
      calls += 1;
      if (calls === 1) throw new TypeError('network down');
      return calls === 2 ? new Promise<Response>((resolve) => void (answer = resolve)) : Promise.resolve(problem(401, { mode: 'managed' }));
    }) as unknown as typeof fetch;
    await mount({ fetch: fetchImpl, pathname: '/' });
    const button = await screen.findByRole('button', { name: 'Try again' });
    await userEvent.setup().click(button);
    expect(await screen.findByRole('status')).toHaveTextContent('Loading the console…');
    expect(screen.queryByRole('alert')).toBeNull();
    answer(problem(401, { mode: 'managed' }));
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toBeInTheDocument();
  });
});
