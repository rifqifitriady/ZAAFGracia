import { StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router';
import { ApiProvider } from './api/ApiContext';
import { createHttpConsoleApi } from './api/client';
import { ExampleSeedProvider, type ExampleSeed } from './draft/exampleSeed';
import { discoverMode } from './managed/discovery';
import { bootStrings } from './i18n/boot';
import { AuthLayout } from './local/AuthLayout';
import authStyles from './local/AuthPage.module.css';
import { appRoutes } from './routes';
import { loadSchemaValidator } from './schema/schemaCheck';
import { Button } from './ui/Button';

/** What the managed console needs, loaded together from its own chunk. */
export interface ManagedModules {
  createManagedHttpApi: typeof import('./managed/ManagedApi').createManagedHttpApi;
  ManagedEnvProvider: typeof import('./managed/ManagedContext').ManagedEnvProvider;
  managedRouting: typeof import('./managed/managedRoutes').managedRouting;
}

export interface BootDeps {
  fetch?: typeof fetch;
  pathname?: string;
  assign?: (url: string) => void;
  /** Loads the managed chunk; tests replace it. Called only when the managed console server answers. */
  loadManaged?: () => Promise<ManagedModules>;
}

async function loadManagedChunk(): Promise<ManagedModules> {
  const [api, context, routes] = await Promise.all([
    import('./managed/ManagedApi'),
    import('./managed/ManagedContext'),
    import('./managed/managedRoutes'),
  ]);
  return { createManagedHttpApi: api.createManagedHttpApi, ManagedEnvProvider: context.ManagedEnvProvider, managedRouting: routes.managedRouting };
}

/**
 * Example mode (no console API answering) starts from the larger demonstration configuration. A build made with
 * VITE_EXAMPLE_DATA=small keeps the small example instead: the browser tests are written against it.
 */
function exampleSeed(): ExampleSeed | null {
  // Its own chunk: only example mode downloads the demonstration configuration.
  return import.meta.env.VITE_EXAMPLE_DATA === 'small' ? null : () => import('./draft/demo').then((m) => m.loadDemoConfig());
}

function BootLoading() {
  const t = bootStrings;
  return (
    <AuthLayout note={t.note}>
      <div className={authStyles.card} aria-busy="true">
        <h1 className={authStyles.title}>{t.title}</h1>
        <p role="status" className={authStyles.intro}>
          {t.checking}
        </p>
      </div>
    </AuthLayout>
  );
}

function BootFailed({ message, onRetry }: { message: string; onRetry: () => void }) {
  const t = bootStrings;
  return (
    <AuthLayout note={t.note}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.failedTitle}</h1>
        <p role="alert" className={authStyles.error}>
          {t.loadFailed(message)}
        </p>
        <Button variant="primary" onPress={onRetry}>
          {t.retry}
        </Button>
      </div>
    </AuthLayout>
  );
}

/**
 * Starts the console. One look at `GET /api/auth/session` says whether the managed console server is behind
 * this origin; if so the router gets `/sets/<name>` as its basename and the managed routes. Otherwise it is
 * the local console or example mode, exactly as before. While the look is out the page says it is loading.
 * When it gets no usable answer (no network, a server error, a busy answer), or the managed chunk cannot be
 * loaded, the page says so and offers Try again: it never guesses a console and never stays blank, so this
 * promise does not reject.
 */
export async function mountConsole(container: HTMLElement, deps: BootDeps = {}): Promise<Root> {
  const root = createRoot(container);
  await start(root, deps);
  return root;
}

async function start(root: Root, deps: BootDeps): Promise<void> {
  const retry = () => void start(root, deps);
  root.render(<BootLoading />);
  try {
    await boot(root, deps, retry);
  } catch {
    // Anything that throws after the look (a route table, a router, the API object) must not leave the loading panel up for good.
    root.render(<BootFailed message={bootStrings.unknown('unexpected')} onRetry={retry} />);
  }
}

async function boot(root: Root, deps: BootDeps, retry: () => void): Promise<void> {
  // The draft check needs the generated validator, a chunk of its own; it loads while the look at the session is out.
  const validator = loadSchemaValidator().then(() => true, () => false);
  const found = await discoverMode(deps.fetch);
  if (found.mode === 'unreachable') {
    root.render(<BootFailed message={bootStrings.noAnswer} onRetry={retry} />);
    return;
  }
  if (!(await validator)) {
    root.render(<BootFailed message={bootStrings.chunkFailed} onRetry={retry} />);
    return;
  }
  if (found.mode === 'managed') {
    let modules: ManagedModules;
    try {
      // The managed console is its own chunk: local and example mode never download it.
      modules = await (deps.loadManaged ?? loadManagedChunk)();
    } catch {
      root.render(<BootFailed message={bootStrings.chunkFailed} onRetry={retry} />);
      return;
    }
    const { routes, basename } = modules.managedRouting(deps.pathname ?? window.location.pathname);
    const router = createBrowserRouter(routes, { basename });
    const env = { api: modules.createManagedHttpApi(deps.fetch), assign: deps.assign ?? ((url: string) => window.location.assign(url)) };
    root.render(
      <StrictMode>
        <modules.ManagedEnvProvider env={env}>
          <RouterProvider router={router} />
        </modules.ManagedEnvProvider>
      </StrictMode>,
    );
    return;
  }
  root.render(
    <StrictMode>
      <ApiProvider api={createHttpConsoleApi(deps.fetch)}>
        <ExampleSeedProvider seed={exampleSeed()}>
          <RouterProvider router={createBrowserRouter(appRoutes)} />
        </ExampleSeedProvider>
      </ApiProvider>
    </StrictMode>,
  );
}
