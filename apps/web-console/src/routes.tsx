import { lazy, Suspense } from 'react';
import type { RouteObject } from 'react-router';
import { ConsoleRoot } from './local/ConsoleRoot';
import { ActivityPage } from './pages/activity/ActivityPage';
import { ConfigurationPage } from './pages/configuration/ConfigurationPage';
import { ExplainPage } from './pages/explain/ExplainPage';
import { GatewaysPage } from './pages/gateways/GatewaysPage';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { PoliciesPage } from './pages/policies/PoliciesPage';
import { PolicyEditorPage } from './pages/policies/PolicyEditorPage';
import { RouteEditorPage } from './pages/routes/RouteEditorPage';
import { RoutesPage } from './pages/routes/RoutesPage';
import { UpstreamEditorPage } from './pages/upstreams/UpstreamEditorPage';
import { UpstreamsPage } from './pages/upstreams/UpstreamsPage';
import { plannedItems } from './shell/nav';
import { strings } from './i18n/strings';

// The traffic map (SVG layout and drawing) loads in its own chunk.
const TrafficMapPage = lazy(() => import('./pages/traffic/TrafficMapPage'));

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: <ConsoleRoot />,
    children: [
      { index: true, element: <OverviewPage /> },
      {
        path: 'traffic',
        element: (
          <Suspense fallback={<p>{strings.traffic.loading}</p>}>
            <TrafficMapPage />
          </Suspense>
        ),
      },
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
      { path: 'explain', element: <ExplainPage /> },
      { path: 'gateways', element: <GatewaysPage /> },
      { path: 'configuration', element: <ConfigurationPage /> },
      { path: 'activity', element: <ActivityPage /> },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
