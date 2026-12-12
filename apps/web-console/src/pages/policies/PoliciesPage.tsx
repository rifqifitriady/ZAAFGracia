import { Pencil, Plus, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import type { Policy } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { referencingRoutes } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { newPolicyPath, policyEditPath } from '../../paths';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';

const t = strings.policies;

function Facts({ policy }: { policy: Policy }) {
  if (policy.kind === 'local_rate_limit') {
    return (
      <>
        <div>
          <dt>{t.rate}</dt>
          <dd>{policy.rate_per_second}</dd>
        </div>
        <div>
          <dt>{t.burst}</dt>
          <dd>{policy.burst}</dd>
        </div>
        <div>
          <dt>{t.key}</dt>
          <dd>{policy.key === 'client_ip' ? t.keyClientIp : t.keyJwtSubject}</dd>
        </div>
      </>
    );
  }
  return (
    <>
      <div>
        <dt>{t.issuer}</dt>
        <dd>{policy.issuer}</dd>
      </div>
      <div>
        <dt>{t.audience}</dt>
        <dd>{policy.audience}</dd>
      </div>
      <div>
        <dt>{t.jwksUrl}</dt>
        <dd className="mono">{policy.jwks_url}</dd>
      </div>
    </>
  );
}

export function PoliciesPage() {
  const { draft, dispatch } = useDraft();
  const [blocked, setBlocked] = useState<{ id: string; routes: string[] } | null>(null);

  const onDelete = (id: string) => {
    const routes = referencingRoutes(draft, 'policy', id);
    if (routes.length > 0) {
      setBlocked({ id, routes });
      return;
    }
    setBlocked(null);
    dispatch({ type: 'deletePolicy', id });
  };

  return (
    <>
      <PageHeader
        title={t.title}
        actions={
          <>
            <Link to={newPolicyPath('local_rate_limit')} className={`${buttonStyles.button} ${buttonStyles.primary}`}>
              <Plus aria-hidden="true" />
              {t.newRateLimit}
            </Link>
            <Link to={newPolicyPath('jwt')} className={`${buttonStyles.button} ${buttonStyles.secondary}`}>
              <Plus aria-hidden="true" />
              {t.newJwt}
            </Link>
          </>
        }
      />
      {draft.spec.policies.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <ul className={r.list}>
          {draft.spec.policies.map((policy) => {
            const usedBy = referencingRoutes(draft, 'policy', policy.id);
            return (
              <li key={policy.id} className={r.item}>
                <div className={r.itemHeader}>
                  <h2 className={r.itemTitle}>{policy.id}</h2>
                  <Badge tone="primary">{policy.kind === 'jwt' ? t.kindJwt : t.kindRateLimit}</Badge>
                  {policy.kind === 'local_rate_limit' && <Badge tone="neutral">{strings.status.perNode}</Badge>}
                  <div className={r.actions}>
                    <Link
                      to={policyEditPath(policy.id)}
                      className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                      aria-label={`${t.edit} ${policy.id}`}
                    >
                      <Pencil aria-hidden="true" />
                      {t.edit}
                    </Link>
                    <Button variant="danger" aria-label={`${t.delete} ${policy.id}`} onPress={() => onDelete(policy.id)}>
                      <Trash2 aria-hidden="true" />
                      {t.delete}
                    </Button>
                  </div>
                </div>
                <dl className={r.facts}>
                  <Facts policy={policy} />
                  <div>
                    <dt>{t.usedBy}</dt>
                    <dd>{usedBy.length === 0 ? t.unused : usedBy.join(', ')}</dd>
                  </div>
                </dl>
                {policy.kind === 'local_rate_limit' && <p className={r.empty}>{t.perNodeNote}</p>}
                {blocked?.id === policy.id && (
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
