import { lazy, Suspense } from 'react';
import { publishStrings } from '../i18n/managedPublish';
import { strings } from '../i18n/strings';
import { PageHeader } from '../ui/PageHeader';
import { useDraftSource } from './DraftSource';
import { useManagedSet } from './ManagedContext';

const TrafficMapPage = lazy(() => import('../pages/traffic/TrafficMapPage'));

/** The traffic map from the draft (editors) or the current revision (viewers); there is no measured traffic in managed mode. */
export function ManagedTrafficMap() {
  const source = useDraftSource();
  const { set } = useManagedSet();
  if (source.kind === 'none') {
    return (
      <>
        <PageHeader title={strings.traffic.title} />
        <p>{set.generation > 0 ? publishStrings.overview.unreadable : publishStrings.traffic.nothing}</p>
      </>
    );
  }
  return (
    <Suspense fallback={<p>{strings.traffic.loading}</p>}>
      <TrafficMapPage fromLabel={source.kind === 'revision' ? publishStrings.traffic.fromRevision : undefined} notice={publishStrings.traffic.notice} />
    </Suspense>
  );
}
