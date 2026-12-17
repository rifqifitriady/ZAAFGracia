import { StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { createBrowserRouter, RouterProvider } from 'react-router';
import { ApiProvider } from './api/ApiContext';
import { createHttpConsoleApi } from './api/client';
import { basenameFor, discoverMode, setNameOf } from './managed/discovery';
import { managedStrings } from './i18n/managed';
import { AuthLayout } from './local/AuthLayout';
import authStyles from './local/AuthPage.module.css';
import { appRoutes } from './routes';
import { Button } from './ui/Button';

export interface BootDeps {
  fetch?: typeof fetch;
  pathname?: string;
  assign?: (url: string) => void;
}

function BootFailed({ onRetry }: { onRetry: () => void }) {
  const t = managedStrings.signIn;
  return (
    <AuthLayout note={t.bootNote}>
      <div className={authStyles.card}>
        <h1 className={authStyles.title}>{t.failedTitle}</h1>
        <p role="alert" className={authStyles.error}>
          {t.loadFailed(managedStrings.problems.noAnswer)}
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
 * the local console or example mode, exactly as before. When the look gets no usable answer (no network, a
 * server error, a busy answer) the page says so and offers Try again: it never guesses a console.
 */
export async function mountConsole(container: HTMLElement, deps: BootDeps = {}): Promise<Root> {
  const root = createRoot(container);
  await start(root, deps);
  return root;
}

async function start(root: Root, deps: BootDeps): Promise<void> {
  const found = await discoverMode(deps.fetch);
  if (found.mode === 'unreachable') {
    root.render(<BootFailed onRetry={() => void start(root, deps)} />);
    return;
  }
  if (found.mode === 'managed') {
    // The managed console is its own chunk: local and example mode never download it.
    const [{ createManagedHttpApi }, { ManagedEnvProvider }, { rootRoutes, setRoutes }] = await Promise.all([
      import('./managed/ManagedApi'),
      import('./managed/ManagedContext'),
      import('./managed/managedRoutes'),
    ]);
    const basename = basenameFor(deps.pathname ?? window.location.pathname);
    const name = setNameOf(basename);
    const router = createBrowserRouter(name === null ? rootRoutes() : setRoutes(name), { basename });
    const env = { api: createManagedHttpApi(deps.fetch), assign: deps.assign ?? ((url: string) => window.location.assign(url)) };
    root.render(
      <StrictMode>
        <ManagedEnvProvider env={env}>
          <RouterProvider router={router} />
        </ManagedEnvProvider>
      </StrictMode>,
    );
    return;
  }
  root.render(
    <StrictMode>
      <ApiProvider api={createHttpConsoleApi()}>
        <RouterProvider router={createBrowserRouter(appRoutes)} />
      </ApiProvider>
    </StrictMode>,
  );
}
