import { useId, useState } from 'react';
import { Tab, TabList, TabPanel, Tabs } from 'react-aria-components';
import { Link, useParams } from 'react-router';
import type { Plugin } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { useRuntime } from '../../local/Runtime';
import { apiGatewayPath, routePath } from '../../paths';
import { LiveTrafficCard } from '../../traffic/LiveTraffic';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { matchSummary } from '../routes/routeView';
import { Search } from 'lucide-react';
import { gatewayRouteId } from './apiGateways';
import { CopyId } from './shared/CopyId';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.apiDetail;

function Breadcrumbs({ current }: { current: string }) {
  return (
    <nav aria-label={t.breadcrumbs} className={styles.breadcrumbs}>
      <ol>
        <li>
          <Link to={apiGatewayPath} className={styles.link}>
            {t.home}
          </Link>
        </li>
        <li aria-current="page">{current}</li>
      </ol>
    </nav>
  );
}

function Fact({ label, children, wide = false }: { label: string; children: React.ReactNode; wide?: boolean }) {
  return (
    <div className={wide ? styles.factWide : undefined}>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Routes() {
  const { draft } = useDraft();
  const routes = draft.spec.routes;
  if (routes.length === 0) return <p className={styles.empty}>{t.routesEmpty}</p>;
  return (
    <div className={styles.tableWrap} role="region" aria-label={t.routesRegion} tabIndex={0}>
      <table className={styles.table}>
        <caption className="visually-hidden">{t.routesTitle}</caption>
        <thead>
          <tr>
            <th scope="col">{t.route}</th>
            <th scope="col">{t.hostnames}</th>
            <th scope="col">{t.match}</th>
            <th scope="col">{t.upstream}</th>
          </tr>
        </thead>
        <tbody>
          {routes.map((route) => (
            <tr key={route.id}>
              <th scope="row">
                <Link to={routePath(route.id)} className={styles.link}>
                  {route.id}
                </Link>
              </th>
              <td>{route.hostnames.join(', ')}</td>
              <td className="mono">{matchSummary(route.matches[0])}</td>
              <td className="mono">{route.action.backend_refs.map((ref) => ref.backend_id).join(', ')}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** What a plugin runs: a Lua bundle, or a Python plugin on its server (C4a; the form comes later). */
function pluginTarget(plugin: Plugin): string {
  return plugin.kind === 'python' ? `python: ${plugin.server}/${plugin.plugin}` : plugin.bundle;
}

function Plugins() {
  const { draft } = useDraft();
  const [query, setQuery] = useState('');
  const searchId = useId();
  const reasonId = useId();
  const needle = query.trim().toLowerCase();
  const plugins = draft.spec.plugins.filter(
    (plugin) => needle === '' || plugin.id.toLowerCase().includes(needle) || pluginTarget(plugin).toLowerCase().includes(needle),
  );
  const usedBy = (id: string) => draft.spec.routes.filter((route) => route.plugin_ids.includes(id)).map((route) => route.id);
  return (
    <>
      <div className={styles.toolbar}>
        <label className={styles.search} htmlFor={searchId}>
          <Search aria-hidden="true" />
          <span className="visually-hidden">{t.pluginFilter}</span>
          <input id={searchId} type="search" value={query} placeholder={t.pluginFilter} onChange={(e) => setQuery(e.target.value)} />
        </label>
        <div className={styles.actionWithReason}>
          <Button variant="primary" isDisabled aria-describedby={reasonId}>
            {t.newPlugin}
          </Button>
          <p id={reasonId} className={styles.reason}>
            {t.newPluginReason}
          </p>
        </div>
      </div>
      {draft.spec.plugins.length === 0 ? (
        <p className={styles.empty}>{t.pluginsEmpty}</p>
      ) : plugins.length === 0 ? (
        <p className={styles.empty}>{t.pluginsNoMatch}</p>
      ) : (
        <div className={styles.tableWrap} role="region" aria-label={t.pluginsRegion} tabIndex={0}>
          <table className={styles.table}>
            <caption className="visually-hidden">{t.pluginsTitle}</caption>
            <thead>
              <tr>
                <th scope="col">{t.plugin}</th>
                <th scope="col">{t.bundle}</th>
                <th scope="col">{t.usedBy}</th>
              </tr>
            </thead>
            <tbody>
              {plugins.map((plugin) => (
                <tr key={plugin.id}>
                  <th scope="row">{plugin.id}</th>
                  <td className="mono">{pluginTarget(plugin)}</td>
                  <td>{usedBy(plugin.id).join(', ') || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

function Configuration() {
  const { draft } = useDraft();
  const { limits, timeouts } = draft.spec;
  return (
    <div className={view.pair}>
      <section aria-labelledby="gw-limits">
        <h3 id="gw-limits" className={view.subheading}>
          {t.limits}
        </h3>
        <dl className={view.facts}>
          <Fact label={t.maxInFlight}>{limits.max_in_flight}</Fact>
          <Fact label={t.maxHeaderBytes}>{limits.max_header_bytes}</Fact>
          <Fact label={t.maxBodyBytes}>{limits.max_body_bytes}</Fact>
        </dl>
      </section>
      <section aria-labelledby="gw-timeouts">
        <h3 id="gw-timeouts" className={view.subheading}>
          {t.timeouts}
        </h3>
        <dl className={view.facts}>
          <Fact label={t.connectMs}>{t.ms(timeouts.connect_ms)}</Fact>
          <Fact label={t.upstreamHeaderMs}>{t.ms(timeouts.upstream_header_ms)}</Fact>
          <Fact label={t.idleMs}>{t.ms(timeouts.idle_ms)}</Fact>
          <Fact label={t.totalMs}>{t.ms(timeouts.total_ms)}</Fact>
        </dl>
      </section>
    </div>
  );
}

function Analytics() {
  const runtime = useRuntime();
  if (!runtime) return <p className={view.quiet}>{t.analyticsLocalOnly}</p>;
  return <LiveTrafficCard title={t.analyticsTab} />;
}

/** One gateway of the draft: what it is, its routes and plugins, and its limits (all real draft data). */
export function ApiGatewayDetailPage() {
  const { draft } = useDraft();
  const { gatewayId = '' } = useParams();
  const aboutId = useId();

  if (gatewayId !== gatewayRouteId(draft.metadata.name)) {
    return (
      <>
        <PageHeader title={t.home} />
        <p className={styles.empty}>{t.notFound(gatewayId)}</p>
        <p>
          <Link to={apiGatewayPath} className={styles.link}>
            {t.back}
          </Link>
        </p>
      </>
    );
  }

  const name = draft.metadata.name.trim() === '' ? strings.gatewaysMenu.api.unnamed : draft.metadata.name;
  const listeners = draft.spec.listeners.map((l, index) => ({ key: `${index}:${l.id}`, text: strings.gateways.listener(l.id, l.address) }));
  return (
    <>
      <Breadcrumbs current={name} />
      <PageHeader
        title={name}
        actions={
          <Link to="/configuration" className={`${buttonStyles.button} ${buttonStyles.secondary}`}>
            {t.openConfiguration}
          </Link>
        }
      />
      <section className={`${card.card} ${view.stack}`} aria-labelledby={aboutId}>
        <h2 id={aboutId} className={card.cardTitle}>
          {t.about}
        </h2>
        <dl className={view.facts}>
          <Fact label={t.id}>
            <CopyId value={name} label={t.id} />
          </Fact>
          {/* Many listeners get the full row and a list in columns, not one long line of text. */}
          <Fact label={t.listeners} wide={listeners.length > 3}>
            {listeners.length === 0 ? (
              '—'
            ) : (
              <ul className={styles.listenerList}>
                {listeners.map((listener) => (
                  <li key={listener.key}>{listener.text}</li>
                ))}
              </ul>
            )}
          </Fact>
          <Fact label={t.metrics}>{draft.spec.telemetry.metrics_address || '—'}</Fact>
          <Fact label={t.logLevel}>{draft.spec.telemetry.log_level}</Fact>
        </dl>
      </section>
      <div className={styles.tabs}>
        <Tabs>
          <TabList aria-label={t.tabs} className={view.tabList}>
            <Tab id="analytics" className={view.tab}>
              {t.analyticsTab}
            </Tab>
            <Tab id="routes" className={view.tab}>
              {t.routesTab}
            </Tab>
            <Tab id="plugins" className={view.tab}>
              {t.pluginsTab}
            </Tab>
            <Tab id="configuration" className={view.tab}>
              {t.configurationTab}
            </Tab>
          </TabList>
          <TabPanel id="analytics" className={view.tabPanel}>
            <Analytics />
          </TabPanel>
          <TabPanel id="routes" className={view.tabPanel}>
            <section className={card.card}>
              <Routes />
            </section>
          </TabPanel>
          <TabPanel id="plugins" className={view.tabPanel}>
            <section className={card.card}>
              <Plugins />
            </section>
          </TabPanel>
          <TabPanel id="configuration" className={view.tabPanel}>
            <section className={card.card}>
              <Configuration />
            </section>
          </TabPanel>
        </Tabs>
      </div>
    </>
  );
}
