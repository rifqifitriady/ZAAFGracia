import type { RouteObject } from 'react-router';
import { DraftProvider } from './draft/DraftProvider';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { PoliciesPage } from './pages/policies/PoliciesPage';
import { PolicyEditorPage } from './pages/policies/PolicyEditorPage';
import { RouteEditorPage } from './pages/routes/RouteEditorPage';
import { RoutesPage } from './pages/routes/RoutesPage';
import { UpstreamEditorPage } from './pages/upstreams/UpstreamEditorPage';
import { UpstreamsPage } from './pages/upstreams/UpstreamsPage';
import { AppShell } from './shell/AppShell';
import { plannedItems } from './shell/nav';

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: (
      <DraftProvider>
        <AppShell />
      </DraftProvider>
    ),
    children: [
      { index: true, element: <OverviewPage /> },
      { path: 'routes', element: <RoutesPage /> },
      { path: 'routes/new', element: <RouteEditorPage /> },
      { path: 'routes/:routeId', element: <RoutesPage /> },
      { path: 'routes/:routeId/edit', element: <RouteEditorPage /> },
      { path: 'upstreams', element: <UpstreamsPage /> },
      { path: 'upstreams/new', element: <UpstreamEditorPage /> },
      { path: 'upstreams/:upstreamId/edit', element: <UpstreamEditorPage /> },
      { path: 'policies', element: <PoliciesPage /> },
      { path: 'policies/new/:kind', element: <PolicyEditorPage /> },
      { path: 'policies/:policyId/edit', element: <PolicyEditorPage /> },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
