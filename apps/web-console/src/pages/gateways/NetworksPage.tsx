import { Eye, Network as NetworkIcon, Search, Unplug, Link2 } from 'lucide-react';
import { useId, useState } from 'react';
import { strings } from '../../i18n/strings';
import { Badge, type BadgeTone } from '../../ui/Badge';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { Segmented } from '../../ui/Segmented';
import { sampleNetworks, type NetworkState, type SampleNetwork } from './fixtures/networks';
import { countByState, filterNetworks, sortNetworks, type NetworkSortKey, type NetworkStateFilter } from './networksView';
import { ColumnChooser, type ChooserColumn } from './shared/ColumnChooser';
import { InfoDialog } from './shared/InfoDialog';
import { PreviewDialog } from './shared/PreviewDialog';
import { RowMenu } from './shared/RowMenu';
import { SampleBadge, SampleNote, WillDoCard } from './shared/SampleNotice';
import styles from './shared/Shared.module.css';
import { SortHeader, type SortDirection } from './shared/SortHeader';

const t = strings.gatewaysMenu.networks;

const COLUMNS: ChooserColumn[] = [
  { id: 'name', label: t.columns.name, required: true },
  { id: 'gateways', label: t.columns.gateways },
  { id: 'provider', label: t.columns.provider },
  { id: 'region', label: t.columns.region },
  { id: 'cidr', label: t.columns.cidr },
  { id: 'zones', label: t.columns.zones },
  { id: 'transit', label: t.columns.transit },
];

const SORTABLE: NetworkSortKey[] = ['name', 'gateways', 'provider', 'region', 'cidr', 'zones'];
const stateTone: Record<NetworkState, BadgeTone> = { ready: 'success', initializing: 'primary', terminating: 'warning' };

type Pending = { kind: 'preview'; action: string } | { kind: 'details'; network: SampleNetwork } | null;

export function NetworksPage() {
  const [query, setQuery] = useState('');
  const [state, setState] = useState<NetworkStateFilter>('all');
  const [visible, setVisible] = useState(COLUMNS.map((c) => c.id));
  const [sort, setSort] = useState<{ key: NetworkSortKey; direction: SortDirection } | null>(null);
  const [pending, setPending] = useState<Pending>(null);
  const titleId = useId();
  const searchId = useId();

  const counts = countByState(sampleNetworks);
  const filtered = filterNetworks(sampleNetworks, query, state);
  const rows = sort ? sortNetworks(filtered, sort.key, sort.direction) : filtered;
  const has = (id: string) => visible.includes(id);
  const toggleSort = (key: NetworkSortKey) =>
    setSort((current) => (current?.key === key && current.direction === 'asc' ? { key, direction: 'desc' } : { key, direction: 'asc' }));
  const header = (key: NetworkSortKey, label: string) =>
    SORTABLE.includes(key) && (
      <SortHeader label={label} active={sort?.key === key} direction={sort?.direction ?? 'asc'} onSort={() => toggleSort(key)} />
    );

  const onAction = (network: SampleNetwork) => (action: string) => {
    if (action === 'details') setPending({ kind: 'details', network });
    if (action === 'attach') setPending({ kind: 'preview', action: t.attachAction });
    if (action === 'terminate') setPending({ kind: 'preview', action: t.terminateAction });
  };

  return (
    <>
      <PageHeader title={t.title} badges={<SampleBadge />} />
      <SampleNote area={t.area} />
      <section className={card.card} aria-labelledby={titleId}>
        <h2 id={titleId} className={`${card.cardTitle} ${view.subheading}`}>
          {t.tableTitle}
        </h2>
        <div className={styles.toolbar}>
          <label className={styles.search} htmlFor={searchId}>
            <Search aria-hidden="true" />
            <span className="visually-hidden">{t.filter}</span>
            <input id={searchId} type="search" value={query} placeholder={t.filter} onChange={(e) => setQuery(e.target.value)} />
          </label>
          <Segmented<NetworkStateFilter>
            label={t.stateFilter}
            value={state}
            onChange={setState}
            options={(['all', 'ready', 'initializing', 'terminating'] as const).map((value) => ({
              value,
              label: t.states[value],
              count: counts[value],
            }))}
          />
          <ColumnChooser columns={COLUMNS} visible={visible} onChange={setVisible} />
        </div>
        <p role="status" className={styles.count}>
          {t.showing(rows.length, sampleNetworks.length)}
        </p>
        {rows.length === 0 ? (
          <p className={styles.empty}>{t.noMatch}</p>
        ) : (
          <div className={styles.tableWrap} role="region" aria-label={t.tableRegion} tabIndex={0}>
            <table className={styles.table}>
              <caption className="visually-hidden">{t.tableTitle}</caption>
              <thead>
                <tr>
                  {header('name', t.columns.name)}
                  {has('gateways') && header('gateways', t.columns.gateways)}
                  {has('provider') && header('provider', t.columns.provider)}
                  {has('region') && header('region', t.columns.region)}
                  {has('cidr') && header('cidr', t.columns.cidr)}
                  {has('zones') && header('zones', t.columns.zones)}
                  {has('transit') && <th scope="col">{t.columns.transit}</th>}
                  <th scope="col" className={styles.rowEnd}>
                    <span className="visually-hidden">{t.rowActionsColumn}</span>
                  </th>
                </tr>
              </thead>
              <tbody>
                {rows.map((network) => (
                  <tr key={network.id}>
                    <th scope="row" className={styles.nameCell}>
                      <span className={styles.identity}>
                        <span className={styles.identityIcon} aria-hidden="true">
                          <NetworkIcon />
                        </span>
                        <span>{network.name}</span>
                        <Badge tone={stateTone[network.state]}>{t.states[network.state]}</Badge>
                      </span>
                    </th>
                    {has('gateways') && <td>{network.gateways}</td>}
                    {has('provider') && <td>{network.provider}</td>}
                    {has('region') && <td>{network.region}</td>}
                    {has('cidr') && <td className="mono">{network.cidr}</td>}
                    {has('zones') && <td>{network.zones.join(', ')}</td>}
                    {has('transit') && (
                      <td>{network.transitGateway ?? <span className={styles.quiet}>{t.noTransit}</span>}</td>
                    )}
                    <td className={styles.rowEnd}>
                      <RowMenu
                        label={t.rowActions(network.name)}
                        onAction={onAction(network)}
                        items={[
                          { id: 'attach', label: t.attach, icon: <Link2 aria-hidden="true" /> },
                          { id: 'details', label: t.details, icon: <Eye aria-hidden="true" /> },
                          { id: 'terminate', label: t.terminate, icon: <Unplug aria-hidden="true" />, tone: 'danger' },
                        ]}
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <WillDoCard description={t.willDo} prerequisites={t.prerequisites} />
      <PreviewDialog isOpen={pending?.kind === 'preview'} action={pending?.kind === 'preview' ? pending.action : ''} onClose={() => setPending(null)} />
      <InfoDialog
        isOpen={pending?.kind === 'details'}
        title={pending?.kind === 'details' ? t.detailsTitle(pending.network.name) : ''}
        onClose={() => setPending(null)}
      >
        {pending?.kind === 'details' && (
          <dl className={view.facts}>
            <div>
              <dt>{t.id}</dt>
              <dd className="mono">{pending.network.id}</dd>
            </div>
            <div>
              <dt>{t.state}</dt>
              <dd>{t.states[pending.network.state]}</dd>
            </div>
            <div>
              <dt>{t.columns.gateways}</dt>
              <dd>{pending.network.gateways}</dd>
            </div>
            <div>
              <dt>{t.columns.provider}</dt>
              <dd>{pending.network.provider}</dd>
            </div>
            <div>
              <dt>{t.columns.region}</dt>
              <dd>{pending.network.region}</dd>
            </div>
            <div>
              <dt>{t.columns.cidr}</dt>
              <dd className="mono">{pending.network.cidr}</dd>
            </div>
            <div>
              <dt>{t.columns.zones}</dt>
              <dd>{pending.network.zones.join(', ')}</dd>
            </div>
            <div>
              <dt>{t.columns.transit}</dt>
              <dd>{pending.network.transitGateway ?? t.noTransit}</dd>
            </div>
          </dl>
        )}
      </InfoDialog>
    </>
  );
}
