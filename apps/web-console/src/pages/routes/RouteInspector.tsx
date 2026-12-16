import { ArrowRight, Pencil, Trash2, TriangleAlert, Waypoints } from 'lucide-react';
import { useState, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router';
import type { Route } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { useRustIssues } from '../../local/LocalSync';
import { strings } from '../../i18n/strings';
import { routeEditPath } from '../../paths';
import { issuesUnder } from '../../schema/schemaCheck';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { ConfirmDialog } from '../../ui/ConfirmDialog';
import { policyKindLabel } from '../policies/policyKind';
import { matchSummary, routeIndex, routeMethods } from './routeView';
import styles from './RouteInspector.module.css';

/** One stage of the request path; the list is ordered, so the position number is shown. */
function Step({ label, children }: { label: string; children: ReactNode }) {
  return (
    <li className={styles.step}>
      <span className={styles.stepNumber} aria-hidden="true" />
      <div className={styles.stepText}>
        <span className={styles.stepLabel}>{label}</span>
        <div className={styles.stepBody}>{children}</div>
      </div>
    </li>
  );
}

/** One short line per active filter; a prefix rewrite names the prefixes it swaps. */
function filterFacts(route: Route): string[] {
  const s = strings.routes;
  return (route.filters ?? []).flatMap((filter) => {
    if (filter.type === 'request_header_modifier') return [s.filterRequestHeaders];
    if (filter.type === 'response_header_modifier') return [s.filterResponseHeaders];
    if (filter.type === 'request_query_modifier') return [s.filterQuery];
    // A filter the console does not know, or a rewrite that sets nothing, still gets a line.
    if (filter.type !== 'url_rewrite') return [s.filterOther];
    const facts: string[] = [];
    const path = filter.path;
    if (path?.type === 'replace_prefix_match') {
      facts.push(s.filterRewritesPrefix(route.matches[0]?.path.value ?? '/', path.value));
    } else if (path) {
      facts.push(s.filterRewritesPath(path.value));
    }
    if (filter.hostname) facts.push(s.filterRewritesHost(filter.hostname));
    return facts.length > 0 ? facts : [s.filterOther];
  });
}

export function RouteInspector({ route }: { route: Route | undefined }) {
  const { draft, issues, dispatch } = useDraft();
  const rustIssues = useRustIssues();
  const navigate = useNavigate();
  const [confirmDelete, setConfirmDelete] = useState(false);

  if (!route) {
    return (
      <aside className={styles.inspector} aria-label={strings.routes.inspectorLabel}>
        <span className={styles.emptyIcon} aria-hidden="true">
          <Waypoints />
        </span>
        <p className={styles.empty}>{strings.routes.inspectorEmpty}</p>
      </aside>
    );
  }

  const listener = draft.spec.listeners.find((l) => l.id === route.listener_id);
  const routeIssues = issuesUnder([...issues, ...rustIssues], `/spec/routes/${routeIndex(draft, route.id)}`);

  return (
    <aside className={styles.inspector} aria-labelledby="inspector-heading">
      <div className={styles.head}>
        <h2 id="inspector-heading" className={styles.title}>
          {route.id}
        </h2>
        <div className={styles.actions}>
          <Link to={routeEditPath(route.id)} className={`${buttonStyles.button} ${styles.editButton}`}>
            <Pencil aria-hidden="true" />
            {strings.routes.edit}
            <ArrowRight aria-hidden="true" />
          </Link>
          <Button variant="danger" className={styles.deleteButton} onPress={() => setConfirmDelete(true)}>
            <Trash2 aria-hidden="true" />
            {strings.routes.delete}
          </Button>
        </div>
      </div>

      <h3 className={styles.sectionTitle}>{strings.routes.requestPath}</h3>
      <ol className={styles.flow}>
        <Step label={strings.routes.listener}>
          <span className="mono">{route.listener_id}</span>
          {listener && <span className={styles.meta}> · {listener.protocol} {listener.address}</span>}
        </Step>
        <Step label={strings.routes.match}>
          <span>{route.hostnames.join(', ')}</span>
          <span className="mono">
            {routeMethods(route).join(', ')} {matchSummary(route.matches[0])}
          </span>
        </Step>
        <Step label={strings.routes.policies}>
          {route.policy_ids.length === 0 ? (
            <span className={styles.meta}>{strings.routes.noPolicies}</span>
          ) : (
            route.policy_ids.map((id) => {
              const policy = draft.spec.policies.find((p) => p.id === id);
              return (
                <span key={id}>
                  <span className="mono">{id}</span>
                  {policy && (
                    <span className={styles.meta}>
                      {' '}
                      · {policyKindLabel(policy.kind)}
                    </span>
                  )}
                </span>
              );
            })
          )}
        </Step>
        {route.filters && route.filters.length > 0 && (
          <Step label={strings.routes.filters}>
            {filterFacts(route).map((fact, i) => (
              <span key={`${i}-${fact}`}>{fact}</span>
            ))}
          </Step>
        )}
        <Step label={strings.routes.upstream}>
          {route.action.backend_refs.map((ref) => {
            const backend = draft.spec.backends.find((b) => b.id === ref.backend_id);
            return (
              <span key={ref.backend_id}>
                <span className="mono">{ref.backend_id}</span>
                {backend ? (
                  <span className={styles.meta}> · {backend.endpoints.map((e) => e.address).join(', ')}</span>
                ) : (
                  <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
                    {strings.missingUpstream}
                  </Badge>
                )}
              </span>
            );
          })}
        </Step>
      </ol>

      {routeIssues.length > 0 && (
        <section className={styles.issues}>
          <h3 className={styles.sectionTitle}>{strings.routes.issuesHeading}</h3>
          <ul>
            {routeIssues.map((issue) => (
              <li key={`${issue.source ?? 'schema'}-${issue.pointer}-${issue.code}`}>
                <code>{issue.pointer}</code> {issue.source === 'rust' && `${strings.validation.fieldPrefix} `}
                {issue.message}
              </li>
            ))}
          </ul>
        </section>
      )}

      <ConfirmDialog
        isOpen={confirmDelete}
        title={strings.routes.deleteConfirmTitle(route.id)}
        body={strings.routes.deleteConfirmBody}
        confirmLabel={strings.routes.delete}
        cancelLabel={strings.actions.cancel}
        tone="danger"
        onCancel={() => setConfirmDelete(false)}
        onConfirm={() => {
          setConfirmDelete(false);
          dispatch({ type: 'deleteRoute', id: route.id });
          navigate('/routes');
        }}
      />
    </aside>
  );
}
