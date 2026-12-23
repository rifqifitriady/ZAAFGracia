import { Plus, Search } from 'lucide-react';
import { useId, useState, type ReactNode } from 'react';
import { Link } from 'react-router';
import { strings } from '../../i18n/strings';
import { virtualClusterPath } from '../../paths';
import { Badge, type BadgeTone } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { backendClusterName, filterVirtualClusters, formatSampleTime, type AuthenticationFilter } from './eventGatewayView';
import {
  sampleBackendClusters,
  sampleEventGateway,
  sampleVirtualClusters,
  type Authentication,
  type ClusterStatus,
} from './fixtures/eventGateway';
import { Chips } from './shared/Chips';
import { CopyId } from './shared/CopyId';
import { PreviewDialog } from './shared/PreviewDialog';
import { SampleBadge, SampleNote, WillDoCard } from './shared/SampleNotice';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.eventGateway;

const statusTone: Record<ClusterStatus, BadgeTone> = { online: 'success', degraded: 'warning', offline: 'danger' };

/** A name that may wrap after an underscore, so a long one breaks between words and not inside one. The text is unchanged. */
function breakAfterUnderscores(name: string): ReactNode[] {
  return name.split('_').flatMap((part, i, parts) => (i < parts.length - 1 ? [`${part}_`, <wbr key={i} />] : [part]));
}

export function EventGatewayPage() {
  const [query, setQuery] = useState('');
  const [authentication, setAuthentication] = useState<AuthenticationFilter>('all');
  const [preview, setPreview] = useState<string | null>(null);
  const aboutId = useId();
  const healthId = useId();
  const searchId = useId();
  const authId = useId();

  const virtual = filterVirtualClusters(sampleVirtualClusters, query, authentication, backendClusterName);
  const policyCount = sampleVirtualClusters.reduce((sum, c) => sum + c.policies.length, 0);
  const counters: Array<[string, number]> = [
    [t.counters.virtualClusters, sampleVirtualClusters.length],
    [t.counters.backendClusters, sampleBackendClusters.length],
    [t.counters.listeners, sampleEventGateway.listeners],
    [t.counters.policies, policyCount],
  ];
  const authentications = [...new Set(sampleVirtualClusters.map((c) => c.authentication))];

  return (
    <>
      <PageHeader title={t.title} badges={<SampleBadge />} />
      <SampleNote area={t.area} />
      <div className={styles.stackGap}>
        <section className={card.card} aria-labelledby={aboutId}>
          <h2 id={aboutId} className={`${card.cardTitle} ${view.subheading}`}>
            {t.about}
          </h2>
          <dl className={view.facts}>
            <div>
              <dt>{t.id}</dt>
              <dd>
                <CopyId value={sampleEventGateway.id} label={t.id} />
              </dd>
            </div>
            <div>
              <dt>{t.labels}</dt>
              <dd>
                <Chips labels={sampleEventGateway.labels} max={3} />
              </dd>
            </div>
            <div>
              <dt>{t.created}</dt>
              <dd>{formatSampleTime(sampleEventGateway.createdAt, strings.shell.locale)}</dd>
            </div>
          </dl>
        </section>

        <section className={card.card} aria-labelledby={healthId}>
          <h2 id={healthId} className={`${card.cardTitle} ${view.subheading}`}>
            {t.health}
          </h2>
          <dl className={styles.counters}>
            {counters.map(([label, value]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
        </section>

        <div className={styles.pair}>
          <section className={card.card} id="backend-clusters" aria-labelledby="backend-clusters-title">
            <div className={styles.sectionHeader}>
              <h2 id="backend-clusters-title" className={card.cardTitle}>
                {t.backendClusters}
              </h2>
              <Button variant="primary" onPress={() => setPreview(t.newBackendAction)}>
                <Plus aria-hidden="true" />
                {t.newBackendCluster}
              </Button>
            </div>
            <div className={styles.tableWrap} role="region" aria-label={t.backendTableRegion} tabIndex={0}>
              <table className={styles.table}>
                <caption className="visually-hidden">{t.backendClusters}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t.columns.name}</th>
                    <th scope="col">{t.columns.status}</th>
                    <th scope="col">{t.columns.brokers}</th>
                  </tr>
                </thead>
                <tbody>
                  {sampleBackendClusters.map((cluster) => (
                    <tr key={cluster.id}>
                      <th scope="row">{cluster.name}</th>
                      <td>
                        <Badge tone={statusTone[cluster.status]}>{t.status[cluster.status]}</Badge>
                      </td>
                      <td>{cluster.brokers}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          <section className={card.card} aria-labelledby="virtual-clusters-title">
            <div className={styles.sectionHeader}>
              <h2 id="virtual-clusters-title" className={card.cardTitle}>
                {t.virtualClusters}
              </h2>
              <Button variant="primary" onPress={() => setPreview(t.newVirtualAction)}>
                <Plus aria-hidden="true" />
                {t.newVirtualCluster}
              </Button>
            </div>
            <div className={styles.toolbar}>
              <label className={styles.search} htmlFor={searchId}>
                <Search aria-hidden="true" />
                <span className="visually-hidden">{t.filter}</span>
                <input id={searchId} type="search" value={query} placeholder={t.filter} onChange={(e) => setQuery(e.target.value)} />
              </label>
              <label className={styles.select} htmlFor={authId}>
                <span className="visually-hidden">{t.authFilter}</span>
                <select id={authId} value={authentication} onChange={(e) => setAuthentication(e.target.value as AuthenticationFilter)}>
                  <option value="all">{t.allAuth}</option>
                  {authentications.map((value: Authentication) => (
                    <option key={value} value={value}>
                      {t.auth[value]}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            {virtual.length === 0 ? (
              <p className={styles.empty}>{t.noMatch}</p>
            ) : (
              <div className={styles.tableWrap} role="region" aria-label={t.virtualTableRegion} tabIndex={0}>
                <table className={styles.table}>
                  <caption className="visually-hidden">{t.virtualClusters}</caption>
                  <thead>
                    <tr>
                      <th scope="col">{t.columns.name}</th>
                      <th scope="col">{t.columns.dnsLabel}</th>
                      <th scope="col">{t.columns.backendCluster}</th>
                      <th scope="col">{t.columns.authentication}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {virtual.map((cluster) => (
                      <tr key={cluster.id}>
                        <th scope="row">
                          <Link to={virtualClusterPath(cluster.id)} className={styles.link}>
                            {breakAfterUnderscores(cluster.name)}
                          </Link>
                        </th>
                        <td className="mono">{cluster.dnsLabel}</td>
                        <td>{backendClusterName(cluster.backendClusterId)}</td>
                        <td>{t.auth[cluster.authentication]}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      </div>
      <WillDoCard description={t.willDo} prerequisites={t.prerequisites} />
      <PreviewDialog isOpen={preview !== null} action={preview ?? ''} onClose={() => setPreview(null)} />
    </>
  );
}
