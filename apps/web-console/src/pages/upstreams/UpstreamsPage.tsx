import { Pencil, Plus, Server, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { referencingRoutes } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { upstreamEditPath } from '../../paths';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';
import { Segmented } from '../../ui/Segmented';

const t = strings.upstreams;

type Filter = 'all' | 'inUse' | 'unused';

export function UpstreamsPage() {
  const { draft, dispatch } = useDraft();
  const [blocked, setBlocked] = useState<{ id: string; routes: string[] } | null>(null);
  const [filter, setFilter] = useState<Filter>('all');

  const onDelete = (id: string) => {
    const routes = referencingRoutes(draft, 'backend', id);
    if (routes.length > 0) {
      setBlocked({ id, routes });
      return;
    }
    setBlocked(null);
    dispatch({ type: 'deleteBackend', id });
  };

  const backends = draft.spec.backends.map((backend) => ({ backend, usedBy: referencingRoutes(draft, 'backend', backend.id) }));
  const inUse = backends.filter((b) => b.usedBy.length > 0).length;
  const shown = backends.filter(({ usedBy }) =>
    filter === 'all' ? true : filter === 'inUse' ? usedBy.length > 0 : usedBy.length === 0,
  );

  return (
    <>
      <PageHeader
        title={t.title}
        actions={
          <Link to="/upstreams/new" className={`${buttonStyles.button} ${buttonStyles.primary}`}>
            <Plus aria-hidden="true" />
            {t.newUpstream}
          </Link>
        }
      />
      {backends.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <>
          <div className={r.toolbar}>
            <Segmented
              label={t.filterLabel}
              value={filter}
              onChange={setFilter}
              options={[
                { value: 'all', label: t.filterAll, count: backends.length },
                { value: 'inUse', label: t.filterInUse, count: inUse },
                { value: 'unused', label: t.filterUnused, count: backends.length - inUse },
              ]}
            />
          </div>
          {shown.length === 0 ? (
            <p className={r.empty}>{t.noneMatch}</p>
          ) : (
            <ul className={r.list}>
              {shown.map(({ backend, usedBy }) => (
                <li key={backend.id} className={r.item}>
                  <div className={r.ticket}>
                    <div className={r.identity}>
                      <span className={r.tile} aria-hidden="true">
                        <Server />
                      </span>
                      <div className={r.titleBlock}>
                        <h2 className={r.itemTitle}>{backend.id}</h2>
                        <div className={r.chips}>
                          <Badge tone={usedBy.length > 0 ? 'success' : 'neutral'}>
                            {usedBy.length > 0 ? t.filterInUse : t.filterUnused}
                          </Badge>
                        </div>
                      </div>
                    </div>
                    <dl className={r.facts}>
                      <div>
                        <dt>{t.endpoints}</dt>
                        <dd className="mono">{backend.endpoints.map((e) => `${e.address} (w${e.weight})`).join(', ')}</dd>
                      </div>
                      <div>
                        <dt>{t.protocol}</dt>
                        <dd>{backend.protocol}</dd>
                      </div>
                      <div>
                        <dt>{t.loadBalancing}</dt>
                        <dd>{t.roundRobin}</dd>
                      </div>
                      <div>
                        <dt>{t.tls}</dt>
                        <dd>{backend.tls.enabled ? t.tlsOn(backend.tls.server_name ?? '') : t.tlsOff}</dd>
                      </div>
                      <div>
                        <dt>{t.usedBy}</dt>
                        <dd>{usedBy.length === 0 ? t.unused : usedBy.join(', ')}</dd>
                      </div>
                    </dl>
                    <div className={r.actions}>
                      <Link
                        to={upstreamEditPath(backend.id)}
                        className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                        aria-label={`${t.edit} ${backend.id}`}
                      >
                        <Pencil aria-hidden="true" />
                        {t.edit}
                      </Link>
                      <Button variant="danger" aria-label={`${t.delete} ${backend.id}`} onPress={() => onDelete(backend.id)}>
                        <Trash2 aria-hidden="true" />
                        {t.delete}
                      </Button>
                    </div>
                  </div>
                  {blocked?.id === backend.id && (
                    <p className={r.blocked} role="alert">
                      {t.deleteBlocked(blocked.routes)}
                    </p>
                  )}
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </>
  );
}
