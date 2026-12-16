import { sampleBackendClusters, type Authentication, type SampleVirtualCluster } from './fixtures/eventGateway';

export type AuthenticationFilter = 'all' | Authentication;

/** Filter text matches name, DNS label, description, backend cluster and labels (case-insensitive). */
export function filterVirtualClusters(
  clusters: SampleVirtualCluster[],
  query: string,
  authentication: AuthenticationFilter,
  backendName: (id: string) => string,
): SampleVirtualCluster[] {
  const needle = query.trim().toLowerCase();
  return clusters.filter((cluster) => {
    if (authentication !== 'all' && cluster.authentication !== authentication) return false;
    if (needle === '') return true;
    return [cluster.name, cluster.dnsLabel, cluster.description ?? '', backendName(cluster.backendClusterId), ...cluster.labels]
      .join(' ')
      .toLowerCase()
      .includes(needle);
  });
}

/** "14 Oct 2026, 09:20 UTC": fixed zone, so a sample date reads the same everywhere. */
export function formatSampleTime(iso: string, locale: string): string {
  return `${new Intl.DateTimeFormat(locale, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'UTC' }).format(new Date(iso))} UTC`;
}

/** The sample backend cluster's name; an unknown ID is shown as it is. */
export const backendClusterName = (id: string) => sampleBackendClusters.find((b) => b.id === id)?.name ?? id;
