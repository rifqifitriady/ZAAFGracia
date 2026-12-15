import { Check, Eye, FileCog, Route as RouteIcon, Search, Server } from 'lucide-react';
import { useId, useState } from 'react';
import { Link, useNavigate } from 'react-router';
import type { RuntimeSnapshot } from '../../api/types';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { apiGatewayDetailPath, routesPath } from '../../paths';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import { apiGatewayRows, filterGatewayRows, type ApiGatewayRow } from './apiGateways';
import { Chips } from './shared/Chips';
import { ColumnChooser, type ChooserColumn } from './shared/ColumnChooser';
import { RowMenu } from './shared/RowMenu';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.api;

const COLUMNS: ChooserColumn[] = [
  { id: 'gateway', label: t.columns.gateway, required: true },
  { id: 'deployment', label: t.columns.deployment },
  { id: 'source', label: t.columns.source },
  { id: 'nodes', label: t.columns.nodes },
  { id: 'services', label: t.columns.services },
  { id: 'analytics', label: t.columns.analytics },
  { id: 'labels', label: t.columns.labels },
];

const DEPLOYMENT_TEXT: Record<ApiGatewayRow['deployment'], string> = { 'self-managed': t.selfManaged };

/** The Gateways table: search, type filter, column chooser and a row menu that only navigates. */
export function GatewayTable({ runtime }: { runtime: RuntimeSnapshot | null }) {
  const { draft } = useDraft();
  const navigate = useNavigate();
  const [query, setQuery] = useState('');
  const [type, setType] = useState('all');
  const [visible, setVisible] = useState(COLUMNS.map((c) => c.id));
  const titleId = useId();
  const searchId = useId();
  const typeId = useId();

  const rows = apiGatewayRows(draft, runtime);
  const types = [...new Set(rows.map((row) => row.deployment))];
  const shown = filterGatewayRows(rows, query, type);
  const has = (id: string) => visible.includes(id);

  const onAction = (row: ApiGatewayRow) => (action: string) => {
    if (action === 'view') navigate(apiGatewayDetailPath(row.id));
    if (action === 'routes') navigate(routesPath);
    if (action === 'configuration') navigate('/configuration');
  };

  return (
    <section className={card.card} aria-labelledby={titleId}>
      <h2 id={titleId} className={`${card.cardTitle} visually-hidden`}>
        {t.tableTitle}
      </h2>
      <div className={styles.toolbar} role="group" aria-label={t.filtersLabel}>
        <label className={styles.search} htmlFor={searchId}>
          <Search aria-hidden="true" />
          <span className="visually-hidden">{t.search}</span>
          <input id={searchId} type="search" value={query} placeholder={t.search} onChange={(e) => setQuery(e.target.value)} />
        </label>
        <label className={styles.select} htmlFor={typeId}>
          <span className="visually-hidden">{t.typeFilter}</span>
          <select id={typeId} value={type} onChange={(e) => setType(e.target.value)}>
            <option value="all">{t.allTypes}</option>
            {types.map((value) => (
              <option key={value} value={value}>
                {DEPLOYMENT_TEXT[value]}
              </option>
            ))}
          </select>
        </label>
        <ColumnChooser columns={COLUMNS} visible={visible} onChange={setVisible} />
      </div>
      {shown.length === 0 ? (
        <p className={styles.empty}>{t.noMatch}</p>
      ) : (
        <div className={styles.tableWrap} role="region" aria-label={t.tableRegion} tabIndex={0}>
          <table className={styles.table}>
            <caption className="visually-hidden">{t.tableTitle}</caption>
            <thead>
              <tr>
                <th scope="col">{t.columns.gateway}</th>
                {has('deployment') && <th scope="col">{t.columns.deployment}</th>}
                {has('source') && <th scope="col">{t.columns.source}</th>}
                {has('nodes') && <th scope="col">{t.columns.nodes}</th>}
                {has('services') && <th scope="col">{t.columns.services}</th>}
                {has('analytics') && <th scope="col">{t.columns.analytics}</th>}
                {has('labels') && <th scope="col">{t.columns.labels}</th>}
                <th scope="col" className={styles.rowEnd}>
                  <span className="visually-hidden">{t.rowActionsColumn}</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {shown.map((row) => (
                <tr key={row.id}>
                  <th scope="row" className={styles.nameCell}>
                    <span className={styles.identity}>
                      <span className={styles.identityIcon} aria-hidden="true">
                        <Server />
                      </span>
                      <Link to={apiGatewayDetailPath(row.id)} className={styles.link}>
                        {row.name}
                      </Link>
                    </span>
                  </th>
                  {has('deployment') && <td>{DEPLOYMENT_TEXT[row.deployment]}</td>}
                  {has('source') && <td>{t.configFile}</td>}
                  {has('nodes') && <td>{row.nodes ?? t.unknown}</td>}
                  {has('services') && <td>{row.services}</td>}
                  {has('analytics') && (
                    <td>
                      {row.analytics ? (
                        <>
                          <Check aria-hidden="true" width={18} height={18} />
                          <span className="visually-hidden">{t.analyticsOn}</span>
                        </>
                      ) : (
                        <span className={styles.quiet}>
                          <span aria-hidden="true">{t.unknown}</span>
                          <span className="visually-hidden">{t.analyticsOff}</span>
                        </span>
                      )}
                    </td>
                  )}
                  {has('labels') && (
                    <td>
                      <Chips labels={row.labels} />
                    </td>
                  )}
                  <td className={styles.rowEnd}>
                    <RowMenu
                      label={t.rowActions(row.name)}
                      onAction={onAction(row)}
                      items={[
                        { id: 'view', label: t.viewDetails, icon: <Eye aria-hidden="true" /> },
                        { id: 'routes', label: t.openRoutes, icon: <RouteIcon aria-hidden="true" /> },
                        { id: 'configuration', label: t.openConfiguration, icon: <FileCog aria-hidden="true" /> },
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
  );
}

export function NewGatewayButton() {
  const reasonId = useId();
  return (
    <div className={styles.actionWithReason}>
      <Button variant="primary" isDisabled aria-describedby={reasonId}>
        {t.newGateway}
      </Button>
      <p id={reasonId} className={styles.reason}>
        {t.newReason}
      </p>
    </div>
  );
}
