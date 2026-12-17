import { Navigate, type RouteObject } from 'react-router';
import { ActivityManagedPage } from '../pages/managed/ActivityManagedPage';
import { MyAccessPage } from '../pages/managed/MyAccessPage';
import { ApiGatewayManagedPage } from '../pages/managed/ApiGatewayManagedPage';
import { ConfigurationLayout } from '../pages/managed/ConfigurationLayout';
import { PolicyTab } from '../pages/managed/PolicyTab';
import { ReviewTab } from '../pages/managed/ReviewTab';
import { RevisionsTab } from '../pages/managed/RevisionsTab';
import { RevisionViewerPage } from '../pages/managed/RevisionViewerPage';
import { RolloutDetailPage } from '../pages/managed/RolloutDetailPage';
import { RolloutsTab } from '../pages/managed/RolloutsTab';
import { DeploymentSetsPage } from '../pages/managed/DeploymentSetsPage';
import { SetOverviewPage } from '../pages/managed/SetOverviewPage';
import { gatewayRoutes } from '../pages/gateways/routes';
import { NotFoundPage } from '../pages/NotFoundPage';
import { PlannedPage } from '../pages/PlannedPage';
import { plannedItems } from '../shell/nav';
import { basenameFor, setNameOf } from './discovery';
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
        { path: 'activity', element: <ActivityManagedPage /> },
        { path: 'settings', element: <MyAccessPage /> },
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
        {
          path: 'configuration',
          element: <ConfigurationLayout />,
          children: [
            { index: true, element: <Navigate to="review" replace /> },
            { path: 'review', element: <ReviewTab /> },
            { path: 'revisions', element: <RevisionsTab /> },
            { path: 'revisions/:generation', element: <RevisionViewerPage /> },
            { path: 'rollouts', element: <RolloutsTab /> },
            { path: 'rollouts/:rolloutId', element: <RolloutDetailPage /> },
            { path: 'policy', element: <PolicyTab /> },
          ],
        },
        { path: 'activity', element: <ActivityManagedPage /> },
        { path: 'settings', element: <MyAccessPage /> },
        { path: 'gateways/api-gateway', element: <ApiGatewayManagedPage /> },
        { path: 'gateways', element: <Navigate to="api-gateway" replace /> },
        ...sampleGatewayRoutes,
        ...planned,
        { path: '*', element: <NotFoundPage /> },
      ],
    },
  ];
}

/**
 * The route table and the router basename for the page at `pathname`: the one place that derives them, used
 * by the browser start-up and by the test renderer. `/sets/<name>` is the basename inside a set. A set
 * segment that cannot be decoded (`/sets/%E0`) is still a set URL: it gets the set routes, so the page says
 * "not found" instead of showing the set list under a basename that no URL matches.
 */
export function managedRouting(pathname: string): { routes: RouteObject[]; basename: string } {
  const basename = basenameFor(pathname);
  if (basename === '') return { routes: rootRoutes(), basename };
  const name = setNameOf(basename) ?? basename.slice('/sets/'.length);
  return { routes: setRoutes(name), basename };
}
