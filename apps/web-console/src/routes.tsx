import { lazy, Suspense, type ReactNode } from 'react';
import type { RouteObject } from 'react-router';
import { ConsoleRoot } from './local/ConsoleRoot';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlannedPage } from './pages/PlannedPage';
import { PoliciesPage } from './pages/policies/PoliciesPage';
import { RoutesPage } from './pages/routes/RoutesPage';
import { UpstreamsPage } from './pages/upstreams/UpstreamsPage';
import { plannedItems } from './shell/nav';
import { strings } from './i18n/strings';

// Route-level code splitting keeps the main chunk under Vite's 800 kB warning (it was 800.5 kB after the
// U3c merge). The landing pages (Overview and the Routes, Upstreams and Policies lists) stay in the main
// chunk; the editors, Explain, Configuration (with the Apply dialog and its tabs), Gateways and Activity load
// when first opened. The traffic map (SVG layout and drawing) has its own chunk too.
const ActivityPage = lazy(() => import('./pages/activity/ActivityPage').then((m) => ({ default: m.ActivityPage })));
const ConfigurationPage = lazy(() =>
  import('./pages/configuration/ConfigurationPage').then((m) => ({ default: m.ConfigurationPage })),
);
const ExplainPage = lazy(() => import('./pages/explain/ExplainPage').then((m) => ({ default: m.ExplainPage })));
const GatewaysPage = lazy(() => import('./pages/gateways/GatewaysPage').then((m) => ({ default: m.GatewaysPage })));
const ListenersPage = lazy(() => import('./pages/listeners/ListenersPage').then((m) => ({ default: m.ListenersPage })));
const ListenerEditorPage = lazy(() =>
  import('./pages/listeners/ListenerEditorPage').then((m) => ({ default: m.ListenerEditorPage })),
);
const PolicyEditorPage = lazy(() =>
  import('./pages/policies/PolicyEditorPage').then((m) => ({ default: m.PolicyEditorPage })),
);
const RouteEditorPage = lazy(() => import('./pages/routes/RouteEditorPage').then((m) => ({ default: m.RouteEditorPage })));
const UpstreamEditorPage = lazy(() =>
  import('./pages/upstreams/UpstreamEditorPage').then((m) => ({ default: m.UpstreamEditorPage })),
);
const TrafficMapPage = lazy(() => import('./pages/traffic/TrafficMapPage'));

function page(element: ReactNode, loading: string = strings.shell.loadingPage) {
  return <Suspense fallback={<p>{loading}</p>}>{element}</Suspense>;
}

/** Route table shared by the browser router (main.tsx) and memory routers in tests. */
export const appRoutes: RouteObject[] = [
  {
    element: <ConsoleRoot />,
    children: [
      { index: true, element: <OverviewPage /> },
      { path: 'traffic', element: page(<TrafficMapPage />, strings.traffic.loading) },
      { path: 'routes', element: <RoutesPage /> },
      { path: 'routes/new', element: page(<RouteEditorPage />) },
      { path: 'routes/:routeId', element: <RoutesPage /> },
      { path: 'routes/:routeId/edit', element: page(<RouteEditorPage />) },
      { path: 'upstreams', element: <UpstreamsPage /> },
      { path: 'upstreams/new', element: page(<UpstreamEditorPage />) },
      { path: 'upstreams/:upstreamId/edit', element: page(<UpstreamEditorPage />) },
      { path: 'policies', element: <PoliciesPage /> },
      { path: 'policies/new/:kind', element: page(<PolicyEditorPage />) },
      { path: 'policies/:policyId/edit', element: page(<PolicyEditorPage />) },
      { path: 'reverse-proxy/entrypoints', element: page(<ListenersPage />) },
      { path: 'reverse-proxy/entrypoints/:listenerId/edit', element: page(<ListenerEditorPage />) },
      { path: 'explain', element: page(<ExplainPage />) },
      { path: 'gateways', element: page(<GatewaysPage />) },
      { path: 'configuration', element: page(<ConfigurationPage />) },
      { path: 'activity', element: page(<ActivityPage />) },
      ...plannedItems().map((item) => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> })),
      { path: '*', element: <NotFoundPage /> },
    ],
  },
];
