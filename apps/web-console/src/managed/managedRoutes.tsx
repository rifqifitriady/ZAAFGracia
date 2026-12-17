import { Navigate, type RouteObject } from 'react-router';
import { DeploymentSetsPage } from '../pages/managed/DeploymentSetsPage';
import { SetOverviewPage } from '../pages/managed/SetOverviewPage';
import { gatewayRoutes } from '../pages/gateways/routes';
import { NotFoundPage } from '../pages/NotFoundPage';
import { PlannedPage } from '../pages/PlannedPage';
import { plannedItems } from '../shell/nav';
import { useManagedEnv } from './ManagedContext';
import { ManagedRoot } from './ManagedRoot';

function Entry({ setName }: { setName: string | null }) {
  const env = useManagedEnv();
  if (!env) throw new Error('The managed routes need a ManagedEnvProvider');
  return <ManagedRoot env={env} setName={setName} />;
}

/** Event Gateway, AI Gateway and Networks stay what they are in local mode (sample pages, no draft needed). */
const sampleGatewayRoutes = gatewayRoutes.filter((r) => /^gateways\/(event-gateway|ai-gateway|networks)/.test(r.path ?? ''));

const planned = plannedItems()
  .filter((item) => item.path !== '/settings')
  .map((item): RouteObject => ({ path: item.path.slice(1), element: <PlannedPage item={item} /> }));

/** Outside a set (router basename ""): the set list, the audit trail of every visible set, My access. */
export function rootRoutes(): RouteObject[] {
  return [
    {
      element: <Entry setName={null} />,
      children: [
        { index: true, element: <DeploymentSetsPage /> },
        // The identity provider's callback ends here (`/signin?error=…`); signed in, there is nothing to show.
        { path: 'signin', element: <Navigate to="/" replace /> },
        { path: '*', element: <NotFoundPage /> },
      ],
    },
  ];
}

/** Inside a set (router basename `/sets/<name>`). */
export function setRoutes(setName: string): RouteObject[] {
  return [
    {
      element: <Entry setName={setName} />,
      children: [
        { index: true, element: <SetOverviewPage /> },
        ...sampleGatewayRoutes,
        ...planned,
        { path: '*', element: <NotFoundPage /> },
      ],
    },
  ];
}
