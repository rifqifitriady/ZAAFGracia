import { lazy, Suspense, type ReactNode } from 'react';
import { Navigate, type RouteObject } from 'react-router';
import { strings } from '../../i18n/strings';
import { apiGatewayPath } from '../../paths';

// The Gateways menu group: each page loads when first opened, so the main chunk does not grow.
const GatewaysPage = lazy(() => import('./GatewaysPage').then((m) => ({ default: m.GatewaysPage })));

const ApiGatewayDetailPage = lazy(() =>
  import('./ApiGatewayDetailPage').then((m) => ({ default: m.ApiGatewayDetailPage })),
);

const NetworksPage = lazy(() => import('./NetworksPage').then((m) => ({ default: m.NetworksPage })));

function page(element: ReactNode) {
  return <Suspense fallback={<p>{strings.shell.loadingPage}</p>}>{element}</Suspense>;
}

/** Children of the console root, under `/gateways`. The old `/gateways` URL redirects to API Gateway. */
export const gatewayRoutes: RouteObject[] = [
  { path: 'gateways', element: <Navigate to={apiGatewayPath} replace /> },
  { path: 'gateways/api-gateway', element: page(<GatewaysPage />) },
  { path: 'gateways/api-gateway/:gatewayId', element: page(<ApiGatewayDetailPage />) },
  { path: 'gateways/networks', element: page(<NetworksPage />) },
];
