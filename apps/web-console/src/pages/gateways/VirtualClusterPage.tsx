import { Pencil, Trash2 } from 'lucide-react';
import { useId, useState } from 'react';
import { Tab, TabList, TabPanel, Tabs } from 'react-aria-components';
import { Link, useParams } from 'react-router';
import { strings } from '../../i18n/strings';
import { eventGatewayPath } from '../../paths';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { backendClusterName, formatSampleTime } from './eventGatewayView';
import { sampleVirtualClusters, type SampleVirtualCluster } from './fixtures/eventGateway';
import { Chips } from './shared/Chips';
import { CopyId } from './shared/CopyId';
import { PreviewDialog } from './shared/PreviewDialog';
import { RowMenu } from './shared/RowMenu';
import { SampleBadge, SampleNote } from './shared/SampleNotice';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.virtualCluster;
const area = strings.gatewaysMenu.eventGateway.area;
const f = t.fields;

function Breadcrumbs({ current }: { current: string }) {
  return (
    <nav aria-label={t.breadcrumbs} className={styles.breadcrumbs}>
      <ol>
        <li>
          <Link to={eventGatewayPath} className={styles.link}>
            {t.home}
          </Link>
        </li>
        <li aria-current="page">{current}</li>
      </ol>
    </nav>
  );
}

const locale = strings.shell.locale;

/** The configuration as one object: what Structured lists and JSON prints. */
function configurationOf(cluster: SampleVirtualCluster) {
  return {
    id: cluster.id,
    name: cluster.name,
    updated_at: cluster.updatedAt,
    created_at: cluster.createdAt,
    description: cluster.description,
    backend_cluster: backendClusterName(cluster.backendClusterId),
    dns_label: cluster.dnsLabel,
    authentication: cluster.authentication,
    acl_mode: cluster.aclMode,
  };
}

function Configuration({ cluster }: { cluster: SampleVirtualCluster }) {
  const [format, setFormat] = useState<'structured' | 'json'>('structured');
  const formatId = useId();
  const titleId = useId();
  return (
    <section className={card.card} aria-labelledby={titleId}>
      <div className={styles.sectionHeader}>
        <h2 id={titleId} className={card.cardTitle}>
          {t.configuration}
        </h2>
        <label className={styles.select} htmlFor={formatId}>
          <span>{t.format}</span>
          <select id={formatId} value={format} onChange={(e) => setFormat(e.target.value as 'structured' | 'json')}>
            <option value="structured">{t.structured}</option>
            <option value="json">{t.json}</option>
          </select>
        </label>
      </div>
      {format === 'json' ? (
        <pre className={styles.json} tabIndex={0} aria-label={t.jsonLabel}>
          {JSON.stringify(configurationOf(cluster), null, 2)}
        </pre>
      ) : (
        <>
          <dl className={styles.kv}>
            <div>
              <dt>{f.id}</dt>
              <dd>
                <CopyId value={cluster.id} label={f.id} />
              </dd>
            </div>
            <div>
              <dt>{f.name}</dt>
              <dd>{cluster.name}</dd>
            </div>
            <div>
              <dt>{f.lastUpdated}</dt>
              <dd>{formatSampleTime(cluster.updatedAt, locale)}</dd>
            </div>
            <div>
              <dt>{f.created}</dt>
              <dd>{formatSampleTime(cluster.createdAt, locale)}</dd>
            </div>
            <div>
              <dt>{f.description}</dt>
              <dd>{cluster.description ?? '—'}</dd>
            </div>
            <div>
              <dt>{f.backend}</dt>
              <dd>
                <Link to={{ pathname: eventGatewayPath, hash: 'backend-clusters' }} className={styles.link}>
                  {backendClusterName(cluster.backendClusterId)}
                </Link>
              </dd>
            </div>
            <div>
              <dt>{f.dns}</dt>
              <dd>{cluster.dnsLabel}</dd>
            </div>
            <div>
              <dt>{f.auth}</dt>
              <dd>{strings.gatewaysMenu.eventGateway.auth[cluster.authentication]}</dd>
            </div>
          </dl>
          <h3 className={`${view.subheading} ${styles.advanced}`}>{t.advanced}</h3>
          <dl className={styles.kv}>
            <div>
              <dt>{t.aclMode}</dt>
              <dd>{cluster.aclMode}</dd>
            </div>
          </dl>
        </>
      )}
    </section>
  );
}

function Policies({ cluster, onNew }: { cluster: SampleVirtualCluster; onNew: () => void }) {
  return (
    <section className={card.card}>
      <div className={styles.sectionHeader}>
        <h2 className={card.cardTitle}>{t.policiesTitle}</h2>
        <Button variant="primary" onPress={onNew}>
          {t.newPolicy}
        </Button>
      </div>
      {cluster.policies.length === 0 ? (
        <p className={styles.empty}>{t.noPolicies}</p>
      ) : (
        <div className={styles.tableWrap} role="region" aria-label={t.policiesRegion} tabIndex={0}>
          <table className={styles.table}>
            <caption className="visually-hidden">{t.policiesTitle}</caption>
            <thead>
              <tr>
                <th scope="col">{t.policy}</th>
                <th scope="col">{t.type}</th>
                <th scope="col">{t.status}</th>
              </tr>
            </thead>
            <tbody>
              {cluster.policies.map((policy) => (
                <tr key={policy.id}>
                  <th scope="row">{policy.name}</th>
                  <td>{policy.type}</td>
                  <td>
                    <Badge tone={policy.enabled ? 'success' : 'neutral'}>{policy.enabled ? t.enabled : t.disabled}</Badge>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

/** One virtual cluster of the sample Event Gateway: About card and Configuration / Policies tabs. */
export function VirtualClusterPage() {
  const { clusterId = '' } = useParams();
  const [preview, setPreview] = useState<string | null>(null);
  const aboutId = useId();
  const cluster = sampleVirtualClusters.find((c) => c.id === clusterId);

  if (!cluster) {
    return (
      <>
        <PageHeader title={t.home} badges={<SampleBadge />} />
        <SampleNote area={area} />
        <p className={styles.empty}>{t.notFound(clusterId)}</p>
        <p>
          <Link to={eventGatewayPath} className={styles.link}>
            {t.back}
          </Link>
        </p>
      </>
    );
  }

  return (
    <>
      <Breadcrumbs current={cluster.name} />
      <PageHeader
        title={cluster.name}
        badges={<SampleBadge />}
        actions={
          <RowMenu
            label={t.actions}
            triggerText={t.actions}
            onAction={(id) => setPreview(id === 'edit' ? t.editAction : t.deleteAction)}
            items={[
              { id: 'edit', label: t.edit, icon: <Pencil aria-hidden="true" /> },
              { id: 'delete', label: t.delete, icon: <Trash2 aria-hidden="true" />, tone: 'danger' },
            ]}
          />
        }
      />
      <SampleNote area={area} />
      <section className={`${card.card} ${view.stack}`} aria-labelledby={aboutId}>
        <h2 id={aboutId} className={card.cardTitle}>
          {t.about}
        </h2>
        <dl className={view.facts}>
          <div>
            <dt>{f.id}</dt>
            <dd>
              <CopyId value={cluster.id} label={f.id} />
            </dd>
          </div>
          <div>
            <dt>{strings.gatewaysMenu.eventGateway.labels}</dt>
            <dd>
              <Chips labels={cluster.labels} max={3} />
            </dd>
          </div>
          <div>
            <dt>{f.created}</dt>
            <dd>{formatSampleTime(cluster.createdAt, locale)}</dd>
          </div>
        </dl>
      </section>
      <div className={styles.tabs}>
        <Tabs>
          <TabList aria-label={t.tabs} className={view.tabList}>
            <Tab id="configuration" className={view.tab}>
              {t.configurationTab}
            </Tab>
            <Tab id="policies" className={view.tab}>
              {t.policiesTab}
            </Tab>
          </TabList>
          <TabPanel id="configuration" className={view.tabPanel}>
            <Configuration cluster={cluster} />
          </TabPanel>
          <TabPanel id="policies" className={view.tabPanel}>
            <Policies cluster={cluster} onNew={() => setPreview(t.newPolicyAction)} />
          </TabPanel>
        </Tabs>
      </div>
      <PreviewDialog isOpen={preview !== null} action={preview ?? ''} onClose={() => setPreview(null)} />
    </>
  );
}
