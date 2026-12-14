import {
  ArrowRight,
  CircleCheck,
  Download,
  FileCheck2,
  Puzzle,
  RadioTower,
  Route as RouteIcon,
  ScanSearch,
  Server,
  ShieldCheck,
  ShieldPlus,
  TriangleAlert,
  Unplug,
  type LucideIcon,
} from 'lucide-react';
import type { ReactNode } from 'react';
import { Button as AriaButton } from 'react-aria-components';
import { Link } from 'react-router';
import { useDraft } from '../draft/DraftProvider';
import { diffDraft, type DraftChange } from '../draft/diff';
import { referencingRoutes } from '../draft/references';
import { strings } from '../i18n/strings';
import { useLocalSync, type LocalSync } from '../local/LocalSync';
import { useRuntime, useRuntimePolling } from '../local/Runtime';
import { useLocalSession } from '../local/session';
import { newPolicyPath, policyEditPath, routePath, upstreamEditPath } from '../paths';
import { downloadDraft } from '../shell/exportDraft';
import { LiveTrafficCard } from '../traffic/LiveTraffic';
import { Badge, type BadgeTone } from '../ui/Badge';
import card from '../ui/Card.module.css';
import { PageHeader } from '../ui/PageHeader';
import { Ring } from '../ui/Ring';
import styles from './OverviewPage.module.css';

const t = strings.overview;
const MAX_CHANGES = 8;

const changeTone: Record<DraftChange['change'], BadgeTone> = { added: 'success', changed: 'primary', removed: 'danger' };

function changeLink(change: DraftChange): string | null {
  if (change.change === 'removed') return null;
  if (change.group === 'route') return routePath(change.id);
  if (change.group === 'upstream') return upstreamEditPath(change.id);
  if (change.group === 'policy') return policyEditPath(change.id);
  return null;
}

function DraftChanges({ local }: { local: LocalSync | null }) {
  const { base, draft } = useDraft();
  const changes = diffDraft(base, draft);
  const shown = changes.slice(0, MAX_CHANGES);
  return (
    <section className={card.card} aria-labelledby="overview-changes">
      <div className={card.cardHeader}>
        <div>
          <h2 id="overview-changes" className={card.cardTitle}>
            {t.changesTitle}
          </h2>
          <p className={card.cardIntro}>{local ? t.changesAgainstBase : t.changesAgainstExample}</p>
        </div>
      </div>
      {changes.length === 0 ? (
        <p className={styles.quiet}>{t.noChanges}</p>
      ) : (
        <ul className={styles.changes}>
          {shown.map((change) => {
            const href = changeLink(change);
            return (
              <li key={`${change.group}:${change.id}:${change.change}`} className={styles.change}>
                <Badge tone={changeTone[change.change]}>{t.change[change.change]}</Badge>
                <span className={styles.changeGroup}>{t.group[change.group]}</span>
                {href ? (
                  <Link to={href} className={styles.changeId}>
                    {change.id}
                  </Link>
                ) : (
                  <span className={`${styles.changeId} ${styles.changeIdPlain}`}>{change.id}</span>
                )}
              </li>
            );
          })}
          {changes.length > MAX_CHANGES && <li className={styles.quiet}>{t.moreChanges(changes.length - MAX_CHANGES)}</li>}
        </ul>
      )}
    </section>
  );
}

function Check({ ok, title, result, detail }: { ok: boolean | null; title: string; result: ReactNode; detail: string }) {
  const Icon = ok === null ? FileCheck2 : ok ? CircleCheck : TriangleAlert;
  return (
    <li className={styles.check}>
      <span className={`${styles.checkIcon} ${ok === null ? '' : ok ? styles.checkOk : styles.checkBad}`} aria-hidden="true">
        <Icon />
      </span>
      <div className={styles.checkText}>
        <p className={styles.checkTitle}>{title}</p>
        <p className={styles.checkResult}>{result}</p>
        <p className={styles.quiet}>{detail}</p>
      </div>
    </li>
  );
}

function Checks({ local }: { local: LocalSync | null }) {
  const { issues } = useDraft();
  let rust: { ok: boolean | null; result: string } = { ok: null, result: strings.validation.notRun };
  if (!local) rust = { ok: null, result: t.rustUnavailable };
  else if (local.validation.state === 'running') rust = { ok: null, result: strings.validation.running };
  else if (local.validation.state === 'failed') rust = { ok: false, result: strings.validation.failed(local.validation.message) };
  else if (local.validation.state === 'done' && local.validationIsCurrent) {
    const { valid, errors } = local.validation.result;
    rust = valid ? { ok: true, result: strings.validation.ok } : { ok: false, result: strings.validation.errors(errors.length) };
  }
  return (
    <section className={card.card} aria-labelledby="overview-checks">
      <h2 id="overview-checks" className={`${card.cardTitle} ${styles.cardTitleGap}`}>
        {t.checksTitle}
      </h2>
      <ul className={styles.checks}>
        <Check
          ok={issues.length === 0}
          title={strings.schemaCheck.label}
          result={issues.length === 0 ? strings.schemaCheck.ok : strings.schemaCheck.issues(issues.length)}
          detail={t.schemaDetail}
        />
        <Check ok={rust.ok} title={strings.validation.label} result={rust.result} detail={t.rustDetail} />
      </ul>
    </section>
  );
}

function Coverage() {
  const { draft } = useDraft();
  const { spec } = draft;
  const routesWithPolicy = spec.routes.filter((r) => r.policy_ids.length > 0).length;
  const upstreamsInUse = spec.backends.filter((b) => referencingRoutes(draft, 'backend', b.id).length > 0).length;
  const policiesInUse = spec.policies.filter((p) => referencingRoutes(draft, 'policy', p.id).length > 0).length;
  const caption = (value: number, total: number, none: string) => (total === 0 ? none : t.ofTotal(value, total));
  return (
    <section className={card.card} aria-labelledby="overview-coverage">
      <h2 id="overview-coverage" className={card.cardTitle}>
        {t.coverageTitle}
      </h2>
      <p className={`${card.cardIntro} ${styles.cardTitleGap}`}>{t.coverageIntro}</p>
      <div className={styles.rings}>
        <Ring
          value={routesWithPolicy}
          total={spec.routes.length}
          label={t.routesWithPolicy}
          caption={caption(routesWithPolicy, spec.routes.length, t.noRoutes)}
        />
        <Ring
          value={upstreamsInUse}
          total={spec.backends.length}
          label={t.upstreamsInUse}
          caption={caption(upstreamsInUse, spec.backends.length, t.noUpstreams)}
        />
        <Ring
          value={policiesInUse}
          total={spec.policies.length}
          label={t.policiesInUse}
          caption={caption(policiesInUse, spec.policies.length, t.noPolicies)}
        />
      </div>
    </section>
  );
}

function Workspace({ local }: { local: LocalSync | null }) {
  const { draft } = useDraft();
  const session = useLocalSession();
  return (
    <section className={card.card} aria-labelledby="overview-workspace">
      <h2 id="overview-workspace" className={`${card.cardTitle} ${styles.cardTitleGap}`}>
        {t.workspaceTitle}
      </h2>
      <dl className={styles.facts}>
        <div>
          <dt>{t.mode}</dt>
          <dd>{session ? t.modeLocal : t.modeExample}</dd>
        </div>
        <div>
          <dt>{t.configuration}</dt>
          <dd className="mono">{draft.metadata.name}</dd>
        </div>
        <div>
          <dt>{t.draft}</dt>
          <dd>{local ? t.draftSaved(local.serverVersion) : t.draftInTab}</dd>
        </div>
      </dl>
    </section>
  );
}

type Tone = 'purple' | 'teal' | 'blue' | 'green' | 'lime';

function Tile({ icon: Icon, tone, children }: { icon: LucideIcon; tone: Tone; children: ReactNode }) {
  return (
    <>
      <span className={`${styles.tileIcon} ${styles[tone]}`} aria-hidden="true">
        <Icon />
      </span>
      <span className={styles.tileLabel}>{children}</span>
      <ArrowRight aria-hidden="true" className={styles.tileArrow} />
    </>
  );
}

/** Real actions only: each tile runs the same action as its control elsewhere in the console. */
function QuickActions({ local }: { local: LocalSync | null }) {
  const { draft } = useDraft();
  const q = t.quick;
  return (
    <section className={card.card} aria-labelledby="overview-quick">
      <h2 id="overview-quick" className={`${card.cardTitle} ${styles.cardTitleGap}`}>
        {t.quickTitle}
      </h2>
      <ul className={styles.tiles}>
        {local && (
          <li>
            <AriaButton
              className={styles.tile}
              isDisabled={local.validation.state === 'running'}
              onPress={() => void local.validate()}
            >
              <Tile icon={FileCheck2} tone="green">
                {local.validation.state === 'running' ? q.validating : q.validate}
              </Tile>
            </AriaButton>
          </li>
        )}
        {local && (
          <li>
            <Link to="/explain" className={styles.tile}>
              <Tile icon={ScanSearch} tone="teal">
                {q.explain}
              </Tile>
            </Link>
          </li>
        )}
        <li>
          <AriaButton className={styles.tile} onPress={() => downloadDraft(draft)}>
            <Tile icon={Download} tone="blue">
              {q.export}
            </Tile>
          </AriaButton>
        </li>
        <li>
          <Link to="/routes/new" className={styles.tile}>
            <Tile icon={RouteIcon} tone="purple">
              {q.addRoute}
            </Tile>
          </Link>
        </li>
        <li>
          <Link to="/upstreams/new" className={styles.tile}>
            <Tile icon={Server} tone="blue">
              {q.addUpstream}
            </Tile>
          </Link>
        </li>
        <li>
          <Link to={newPolicyPath('local_rate_limit')} className={styles.tile}>
            <Tile icon={ShieldPlus} tone="lime">
              {q.addRateLimit}
            </Tile>
          </Link>
        </li>
      </ul>
    </section>
  );
}

function TrafficMapLink() {
  return (
    <Link to="/traffic" className={styles.trafficLink}>
      {t.openTrafficMap}
      <ArrowRight aria-hidden="true" />
    </Link>
  );
}

/** Live traffic in local mode (U3c); in example mode there is no gateway, so the card says so. */
function Traffic() {
  if (useRuntime()) {
    return (
      <LiveTrafficCard title={t.trafficTitle}>
        <TrafficMapLink />
      </LiveTrafficCard>
    );
  }
  return (
    <section className={`${card.card} ${styles.traffic}`} aria-labelledby="overview-traffic">
      <h2 id="overview-traffic" className={card.cardTitle}>
        {t.trafficTitle}
      </h2>
      <div className={styles.trafficEmpty} role="note">
        <span className={styles.trafficIcon} aria-hidden="true">
          <Unplug />
        </span>
        <div>
          <p className={styles.trafficLead}>{strings.disconnectedBanner}</p>
          <p className={styles.quiet}>{t.trafficEmpty}</p>
          <TrafficMapLink />
        </div>
      </div>
    </section>
  );
}

export function OverviewPage() {
  const { spec } = useDraft().draft;
  const local = useLocalSync();
  useRuntimePolling();
  const counts: Array<{ label: string; value: number; icon: LucideIcon; tone: Tone }> = [
    { label: t.listeners, value: spec.listeners.length, icon: RadioTower, tone: 'teal' },
    { label: t.routes, value: spec.routes.length, icon: RouteIcon, tone: 'purple' },
    { label: t.upstreams, value: spec.backends.length, icon: Server, tone: 'blue' },
    { label: t.policies, value: spec.policies.length, icon: ShieldCheck, tone: 'green' },
    { label: t.plugins, value: spec.plugins.length, icon: Puzzle, tone: 'lime' },
  ];
  return (
    <>
      <PageHeader title={t.title} />
      <dl className={styles.kpis}>
        {counts.map(({ label, value, icon: Icon, tone }) => (
          <div key={label} className={`${styles.kpi} ${styles[tone]}`}>
            <dt>{label}</dt>
            <dd>
              <span className={styles.kpiTile} aria-hidden="true">
                <Icon />
              </span>
              {value}
            </dd>
          </div>
        ))}
      </dl>
      <p className={styles.intro}>{t.intro}</p>

      <div className={styles.layout}>
        <div className={styles.column}>
          <DraftChanges local={local} />
          <div className={styles.pair}>
            <Checks local={local} />
            <Coverage />
          </div>
          <Traffic />
        </div>
        <div className={styles.column}>
          <Workspace local={local} />
          <QuickActions local={local} />
        </div>
      </div>
    </>
  );
}
