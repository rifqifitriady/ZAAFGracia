import { Pencil, Plus, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { referencingRoutes } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { upstreamEditPath } from '../../paths';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';

const t = strings.upstreams;

export function UpstreamsPage() {
  const { draft, dispatch } = useDraft();
  const [blocked, setBlocked] = useState<{ id: string; routes: string[] } | null>(null);

  const onDelete = (id: string) => {
    const routes = referencingRoutes(draft, 'backend', id);
    if (routes.length > 0) {
      setBlocked({ id, routes });
      return;
    }
    setBlocked(null);
    dispatch({ type: 'deleteBackend', id });
  };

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
      {draft.spec.backends.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <ul className={r.list}>
          {draft.spec.backends.map((backend) => {
            const usedBy = referencingRoutes(draft, 'backend', backend.id);
            return (
              <li key={backend.id} className={r.item}>
                <div className={r.itemHeader}>
                  <h2 className={r.itemTitle}>{backend.id}</h2>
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
                <dl className={r.facts}>
                  <div>
                    <dt>{t.protocol}</dt>
                    <dd>{backend.protocol}</dd>
                  </div>
                  <div>
                    <dt>{t.loadBalancing}</dt>
                    <dd>{t.roundRobin}</dd>
                  </div>
                  <div>
                    <dt>{t.endpoints}</dt>
                    <dd className="mono">
                      {backend.endpoints.map((e) => `${e.address} (w${e.weight})`).join(', ')}
                    </dd>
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
                {blocked?.id === backend.id && (
                  <p className={r.blocked} role="alert">
                    {t.deleteBlocked(blocked.routes)}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}
