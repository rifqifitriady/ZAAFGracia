import { Plus, Search } from 'lucide-react';
import { useState } from 'react';
import { Link, useParams } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { routePath } from '../../paths';
import { PageHeader } from '../../ui/PageHeader';
import buttonStyles from '../../ui/Button.module.css';
import { RouteInspector } from './RouteInspector';
import { filterRoutes, matchSummary, routeMethods } from './routeView';
import styles from './RoutesPage.module.css';

const METHODS = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'CONNECT', 'TRACE'];

export function RoutesPage() {
  const { draft } = useDraft();
  const { routeId } = useParams();
  const [query, setQuery] = useState('');
  const [method, setMethod] = useState('');
  const routes = filterRoutes(draft.spec.routes, query, method);
  const selected = draft.spec.routes.find((route) => route.id === routeId);

  return (
    <>
      <PageHeader
        title={strings.routes.title}
        actions={
          <Link to="/routes/new" className={`${buttonStyles.button} ${buttonStyles.primary}`}>
            <Plus aria-hidden="true" />
            {strings.routes.newRoute}
          </Link>
        }
      />
      <div className={styles.layout}>
        <section className={styles.listCard} aria-labelledby="routes-list-heading">
          <h2 id="routes-list-heading" className="visually-hidden">
            {strings.routes.title}
          </h2>
          <div className={styles.filters}>
            <label className={styles.search}>
              <Search aria-hidden="true" />
              <span className="visually-hidden">{strings.routes.search}</span>
              <input
                type="search"
                value={query}
                placeholder={strings.routes.search}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
            <label className={styles.methodFilter}>
              <span>{strings.routes.methodFilter}</span>
              <select value={method} onChange={(event) => setMethod(event.target.value)}>
                <option value="">{strings.routes.allMethods}</option>
                {METHODS.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            </label>
          </div>

          {draft.spec.routes.length === 0 ? (
            <p className={styles.empty}>{strings.emptyRoutes}</p>
          ) : routes.length === 0 ? (
            <p className={styles.empty}>{strings.routes.noResults}</p>
          ) : (
            <>
              <div className={styles.tableWrap} role="region" aria-label={strings.routes.title} tabIndex={0}>
                <table className={styles.table}>
                  <thead>
                    <tr>
                      <th scope="col">{strings.routes.columns.route}</th>
                      <th scope="col">{strings.routes.columns.hostnames}</th>
                      <th scope="col">{strings.routes.columns.match}</th>
                      <th scope="col">{strings.routes.columns.methods}</th>
                      <th scope="col">{strings.routes.columns.upstream}</th>
                      <th scope="col">{strings.routes.columns.policies}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {routes.map((route) => (
                      <tr key={route.id} className={route.id === routeId ? styles.selected : undefined}>
                        <th scope="row">
                          <Link
                            to={routePath(route.id)}
                            aria-current={route.id === routeId ? 'true' : undefined}
                            className={styles.routeLink}
                          >
                            {route.id}
                          </Link>
                        </th>
                        <td>{route.hostnames.join(', ')}</td>
                        <td className="mono">{matchSummary(route.matches[0])}</td>
                        <td>{routeMethods(route).join(', ')}</td>
                        <td>{route.action.backend_refs.map((ref) => ref.backend_id).join(', ')}</td>
                        <td>{route.policy_ids.length === 0 ? '—' : route.policy_ids.join(', ')}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <ul className={styles.cards}>
                {routes.map((route) => (
                  <li key={route.id} className={route.id === routeId ? styles.selected : undefined}>
                    <Link
                      to={routePath(route.id)}
                      aria-current={route.id === routeId ? 'true' : undefined}
                      className={styles.routeLink}
                    >
                      {route.id}
                    </Link>
                    <span>{route.hostnames.join(', ')}</span>
                    <span className="mono">
                      {routeMethods(route).join(', ')} {matchSummary(route.matches[0])}
                    </span>
                    <span>→ {route.action.backend_refs.map((ref) => ref.backend_id).join(', ')}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>

        <RouteInspector route={selected} />
      </div>
    </>
  );
}
