import { lazy, Suspense, type ReactNode } from 'react';
import { Navigate, useLocation, type RouteObject } from 'react-router';
import { strings } from '../../i18n/strings';
import { apiGatewayPath } from '../../paths';

// The Gateways menu group: each page loads when first opened, so the main chunk does not grow.
const GatewaysPage = lazy(() => import('./GatewaysPage').then((m) => ({ default: m.GatewaysPage })));

const ApiGatewayDetailPage = lazy(() =>
  import('./ApiGatewayDetailPage').then((m) => ({ default: m.ApiGatewayDetailPage })),
);

const NetworksPage = lazy(() => import('./NetworksPage').then((m) => ({ default: m.NetworksPage })));

const EventGatewayPage = lazy(() => import('./EventGatewayPage').then((m) => ({ default: m.EventGatewayPage })));
const VirtualClusterPage = lazy(() => import('./VirtualClusterPage').then((m) => ({ default: m.VirtualClusterPage })));

const AiModelsPage = lazy(() => import('./AiModelsPage').then((m) => ({ default: m.AiModelsPage })));
const AiDashboardPage = lazy(() => import('./AiDashboardPage').then((m) => ({ default: m.AiDashboardPage })));
const AiConsumptionPage = lazy(() => import('./AiConsumptionPage').then((m) => ({ default: m.AiConsumptionPage })));

function page(element: ReactNode) {
  return <Suspense fallback={<p>{strings.shell.loadingPage}</p>}>{element}</Suspense>;
}

/** The old flat `/gateways` URL, kept alive: same query string and hash, on the API Gateway page. */
function LegacyGatewaysRedirect() {
  const { search, hash } = useLocation();
  return <Navigate to={{ pathname: apiGatewayPath, search, hash }} replace />;
}

/** Children of the console root, under `/gateways`. The old `/gateways` URL redirects to API Gateway. */
export const gatewayRoutes: RouteObject[] = [
  { path: 'gateways', element: <LegacyGatewaysRedirect /> },
  { path: 'gateways/api-gateway', element: page(<GatewaysPage />) },
  { path: 'gateways/api-gateway/:gatewayId', element: page(<ApiGatewayDetailPage />) },
  { path: 'gateways/event-gateway', element: page(<EventGatewayPage />) },
  { path: 'gateways/event-gateway/virtual-clusters/:clusterId', element: page(<VirtualClusterPage />) },
  { path: 'gateways/ai-gateway', element: page(<AiModelsPage />) },
  { path: 'gateways/ai-gateway/dashboard', element: page(<AiDashboardPage />) },
  { path: 'gateways/ai-gateway/consumption', element: page(<AiConsumptionPage />) },
  { path: 'gateways/networks', element: page(<NetworksPage />) },
];
