import { lazy, Suspense, type ReactNode } from 'react';
import { strings } from '../i18n/strings';
import { useRuntime } from '../local/Runtime';
import card from '../ui/Card.module.css';

// The charts and tables load in their own chunk, and only in local mode (example mode has no traffic).
const TrafficCard = lazy(() => import('./TrafficCard').then((m) => ({ default: m.TrafficCard })));
const RouteTraffic = lazy(() => import('./TrafficCard').then((m) => ({ default: m.RouteTraffic })));

function Loading() {
  return (
    <div className={card.card}>
      <p role="status">{strings.liveTraffic.loading}</p>
    </div>
  );
}

/** The Overview's live traffic card; null in example mode. */
export function LiveTrafficCard({ title, children }: { title: string; children?: ReactNode }) {
  if (!useRuntime()) return null;
  return (
    <Suspense fallback={<Loading />}>
      <TrafficCard title={title}>{children}</TrafficCard>
    </Suspense>
  );
}

/** One route's live traffic on its detail; nothing in example mode. */
export function LiveRouteTraffic({ routeId }: { routeId: string }) {
  if (!useRuntime()) return null;
  return (
    <Suspense fallback={<Loading />}>
      <RouteTraffic routeId={routeId} />
    </Suspense>
  );
}
