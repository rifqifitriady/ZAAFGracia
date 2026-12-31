import {
  Database,
  Gauge,
  Globe,
  KeyRound,
  KeySquare,
  Pencil,
  Plus,
  ScanSearch,
  ShieldBan,
  ShieldCheck,
  Stamp,
  Trash2,
  type LucideIcon,
} from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import type { AuthorizationPolicy, Policy } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { referencingRoutes } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { newPolicyPath, policyEditPath } from '../../paths';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';
import { Segmented } from '../../ui/Segmented';
import { isReadOnlyPolicyKind, policyKindLabel, type PolicyKind } from './policyKind';
import { RESPONSE_CACHE_DEFAULTS } from './responseCacheDefaults';

const t = strings.policies;

type Filter = 'all' | PolicyKind;

const ICONS: Record<PolicyKind, LucideIcon> = {
  local_rate_limit: Gauge,
  jwt: KeyRound,
  ip_access: ShieldBan,
  cors: Globe,
  authorization: ShieldCheck,
  response_cache: Database,
  api_key: KeySquare,
  client_cert: Stamp,
  introspection: ScanSearch,
};

/** At most three origins, then "+N more". */
function originSummary(origins: string[]): string {
  if (origins.length === 1 && origins[0] === '*') return t.anyOrigin;
  const shown = origins.slice(0, 3).join(', ');
  return origins.length > 3 ? `${shown} ${t.moreOrigins(origins.length - 3)}` : shown;
}

const KEY_LABELS = {
  client_ip: t.keyClientIp,
  jwt_subject: t.keyJwtSubject,
  consumer: t.keyConsumer,
} as const;

/** The fields a side of an authorization policy sets, each with its number of entries; "None" for an empty side. */
function ruleSummary(rule: AuthorizationPolicy['require']): string {
  if (rule === undefined) return t.none;
  const fields = Object.entries(rule)
    .filter((entry): entry is [string, unknown[]] => Array.isArray(entry[1]))
    .map(([name, entries]) => `${name} (${entries.length})`);
  return fields.length === 0 ? t.none : fields.join(', ');
}

function Facts({ policy }: { policy: Policy }) {
  switch (policy.kind) {
    case 'local_rate_limit':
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
            <dd>{KEY_LABELS[policy.key]}</dd>
          </div>
        </>
      );
    case 'jwt':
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
    case 'ip_access': {
      const allow = policy.allow ?? [];
      const deny = policy.deny ?? [];
      return (
        <>
          <div>
            <dt>{t.allow}</dt>
            <dd>{allow.length === 0 ? t.everyoneNotDenied : t.ranges(allow.length)}</dd>
          </div>
          <div>
            <dt>{t.deny}</dt>
            <dd>{deny.length === 0 ? t.none : t.ranges(deny.length)}</dd>
          </div>
        </>
      );
    }
    case 'client_cert':
      // Rows and revocations come from a key set when the policy names one: the document holds neither.
      if (policy.credential_set !== undefined) {
        return (
          <div>
            <dt>{t.keySet}</dt>
            <dd className="mono">{policy.credential_set}</dd>
          </div>
        );
      }
      return (
        <>
          <div>
            <dt>{t.certMappings}</dt>
            <dd>{t.certEntries((policy.mappings ?? []).length)}</dd>
          </div>
          <div>
            <dt>{t.certRevoked}</dt>
            <dd>{(policy.revoked ?? []).length === 0 ? t.none : t.certEntries((policy.revoked ?? []).length)}</dd>
          </div>
        </>
      );
    case 'introspection':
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
            <dt>{t.introspectionEndpoint}</dt>
            <dd className="mono">{policy.endpoint}</dd>
          </div>
        </>
      );
    case 'authorization':
      return (
        <>
          <div>
            <dt>{t.requireConditions}</dt>
            <dd className="mono">{ruleSummary(policy.require)}</dd>
          </div>
          <div>
            <dt>{t.denyConditions}</dt>
            <dd className="mono">{ruleSummary(policy.deny)}</dd>
          </div>
        </>
      );
    case 'api_key':
      return (
        <>
          <div>
            <dt>{t.keySet}</dt>
            <dd className="mono">{policy.credential_set}</dd>
          </div>
          <div>
            <dt>{t.keyHeader}</dt>
            <dd className="mono">{policy.header ?? 'x-api-key'}</dd>
          </div>
          <div>
            <dt>{t.forwardsKey}</dt>
            <dd>{policy.forward_credential === true ? t.yes : t.no}</dd>
          </div>
        </>
      );
    case 'cors':
      return (
        <>
          <div>
            <dt>{t.origins}</dt>
            <dd className="mono">{originSummary(policy.allow_origins)}</dd>
          </div>
          <div>
            <dt>{t.methods}</dt>
            <dd>{policy.allow_methods.join(', ')}</dd>
          </div>
          <div>
            <dt>{t.credentials}</dt>
            <dd>{policy.allow_credentials ? t.yes : t.no}</dd>
          </div>
        </>
      );
    case 'response_cache':
      return (
        <>
          <div>
            <dt>{t.cacheTtl}</dt>
            <dd>{t.seconds(policy.ttl?.max_seconds ?? RESPONSE_CACHE_DEFAULTS.maxTtlSeconds)}</dd>
          </div>
          <div>
            <dt>{t.cacheBody}</dt>
            <dd>{t.bytes(policy.max_body_bytes ?? RESPONSE_CACHE_DEFAULTS.maxBodyBytes)}</dd>
          </div>
          <div>
            <dt>{t.cacheRevision}</dt>
            <dd>{policy.revision ?? RESPONSE_CACHE_DEFAULTS.revision}</dd>
          </div>
        </>
      );
  }
}

export function PoliciesPage() {
  const { draft, dispatch } = useDraft();
  const [blocked, setBlocked] = useState<{ id: string; routes: string[] } | null>(null);
  const [filter, setFilter] = useState<Filter>('all');

  const onDelete = (id: string) => {
    const routes = referencingRoutes(draft, 'policy', id);
    if (routes.length > 0) {
      setBlocked({ id, routes });
      return;
    }
    setBlocked(null);
    dispatch({ type: 'deletePolicy', id });
  };

  const policies = draft.spec.policies;
  const count = (kind: PolicyKind) => policies.filter((p) => p.kind === kind).length;
  const shown = filter === 'all' ? policies : policies.filter((p) => p.kind === filter);
  const secondary = `${buttonStyles.button} ${buttonStyles.secondary}`;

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
            <Link to={newPolicyPath('jwt')} className={secondary}>
              <Plus aria-hidden="true" />
              {t.newJwt}
            </Link>
            <Link to={newPolicyPath('ip_access')} className={secondary}>
              <Plus aria-hidden="true" />
              {t.newIpAccess}
            </Link>
            <Link to={newPolicyPath('cors')} className={secondary}>
              <Plus aria-hidden="true" />
              {t.newCors}
            </Link>
          </>
        }
      />
      {policies.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <>
          <div className={r.toolbar}>
            <Segmented
              label={t.filterLabel}
              value={filter}
              onChange={setFilter}
              options={[
                { value: 'all', label: t.filterAll, count: policies.length },
                { value: 'local_rate_limit', label: t.filterRateLimit, count: count('local_rate_limit') },
                { value: 'jwt', label: t.filterJwt, count: count('jwt') },
                { value: 'ip_access', label: t.filterIpAccess, count: count('ip_access') },
                { value: 'cors', label: t.filterCors, count: count('cors') },
                { value: 'authorization', label: t.filterAuthorization, count: count('authorization') },
                { value: 'api_key', label: t.filterApiKey, count: count('api_key') },
                { value: 'response_cache', label: t.filterResponseCache, count: count('response_cache') },
                { value: 'client_cert', label: t.filterClientCert, count: count('client_cert') },
                { value: 'introspection', label: t.filterIntrospection, count: count('introspection') },
              ]}
            />
          </div>
          {shown.length === 0 ? (
            <p className={r.empty}>{t.noneMatch}</p>
          ) : (
            <ul className={r.list}>
              {shown.map((policy) => {
                const usedBy = referencingRoutes(draft, 'policy', policy.id);
                const Icon = ICONS[policy.kind];
                return (
                  <li key={policy.id} className={r.item}>
                    <div className={r.ticket}>
                      <div className={r.identity}>
                        <span className={r.tile} aria-hidden="true">
                          <Icon />
                        </span>
                        <div className={r.titleBlock}>
                          <h2 className={r.itemTitle}>{policy.id}</h2>
                          <div className={r.chips}>
                            <Badge tone="primary">{policyKindLabel(policy.kind)}</Badge>
                            {policy.kind === 'local_rate_limit' && <Badge tone="neutral">{strings.status.perNode}</Badge>}
                          </div>
                        </div>
                      </div>
                      <dl className={r.facts}>
                        <Facts policy={policy} />
                        <div>
                          <dt>{t.usedBy}</dt>
                          <dd>{usedBy.length === 0 ? t.unused : usedBy.join(', ')}</dd>
                        </div>
                      </dl>
                      <div className={r.actions}>
                        {!isReadOnlyPolicyKind(policy.kind) && (
                          <Link
                            to={policyEditPath(policy.id)}
                            className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                            aria-label={`${t.edit} ${policy.id}`}
                          >
                            <Pencil aria-hidden="true" />
                            {t.edit}
                          </Link>
                        )}
                        <Button variant="danger" aria-label={`${t.delete} ${policy.id}`} onPress={() => onDelete(policy.id)}>
                          <Trash2 aria-hidden="true" />
                          {t.delete}
                        </Button>
                      </div>
                    </div>
                    {policy.kind === 'local_rate_limit' && <p className={r.note}>{t.perNodeNote}</p>}
                    {policy.kind === 'authorization' && <p className={r.note}>{t.authorizationNote}</p>}
                    {policy.kind === 'api_key' && <p className={r.note}>{t.apiKeyNote}</p>}
                    {policy.kind === 'client_cert' && <p className={r.note}>{t.clientCertNote}</p>}
                    {policy.kind === 'introspection' && <p className={r.note}>{t.introspectionNote}</p>}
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
      )}
    </>
  );
}
