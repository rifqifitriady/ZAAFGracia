import type { ReactNode } from 'react';
import type { RuntimeSnapshot } from '../../api/types';
import { strings } from '../../i18n/strings';
import { useLocalSync } from '../../local/LocalSync';
import { useRuntime, useRuntimePolling } from '../../local/Runtime';
import { Badge, type BadgeTone } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { ProblemLine } from '../configuration/ApplyResultCard';
import { GatewayTable, NewGatewayButton } from './GatewayTable';
import styles from './shared/Shared.module.css';

const t = strings.gateways;
const r = strings.runtime;
const short = (sha: string | null | undefined) => (sha ? sha.slice(0, 12) : '—');
const time = (ms: number | null | undefined) => (ms ? new Date(ms).toLocaleString() : '—');

function readiness(snapshot: RuntimeSnapshot): { tone: BadgeTone; text: string } {
  if (!snapshot.reachable) {
    return { tone: 'danger', text: snapshot.reason ? t.unreachableReason(snapshot.reason) : r.badgeUnreachable };
  }
  if (snapshot.ready) return { tone: 'success', text: r.badgeReady };
  return {
    tone: 'warning',
    text: snapshot.reasons.length > 0 ? t.notReadyReasons(snapshot.reasons.join(', ')) : r.badgeNotReady,
  };
}

/** The running gateway, read-only: readiness, generation, Draft / Desired / Active and the last reload. */
function RunningGateway({ snapshot }: { snapshot: RuntimeSnapshot }) {
  const local = useLocalSync();
  const status = snapshot.status;
  const ready = readiness(snapshot);
  const retained = (status?.retained_generations ?? [])
    .map((g) => `${g.generation}${g.draining ? ` (${t.draining})` : ''}`)
    .join(', ');
  const listeners = (Array.isArray(status?.listeners) ? status.listeners : [])
    .map((listener) => t.listener(String(listener.id), String(listener.address)))
    .join(', ');
  const reloadProblems = Array.isArray(status?.last_reload?.problems) ? status.last_reload.problems : [];
  return (
    <div className={view.pair}>
      <section className={card.card} aria-labelledby="gateway-runtime">
        <h2 id="gateway-runtime" className={`${card.cardTitle} ${view.subheading}`}>
          {t.runtimeTitle}
        </h2>
        <dl className={view.facts}>
          <div>
            <dt>{t.readiness}</dt>
            <dd>{ready.text}</dd>
          </div>
          <div>
            <dt>{t.version}</dt>
            <dd>{status?.version ?? '—'}</dd>
          </div>
          <div>
            <dt>{t.generation}</dt>
            <dd>{status?.generation ?? '—'}</dd>
          </div>
          <div>
            <dt>{t.activated}</dt>
            <dd>{time(status?.activated_at_ms)}</dd>
          </div>
          <div>
            <dt>{t.sha}</dt>
            <dd className="mono">{short(status?.config_sha256)}</dd>
          </div>
          <div>
            <dt>{t.listeners}</dt>
            <dd>{listeners || '—'}</dd>
          </div>
          <div>
            <dt>{t.retained}</dt>
            <dd>{retained || '—'}</dd>
          </div>
          <div>
            <dt>{t.lastReload}</dt>
            <dd>{status?.last_reload ? `${status.last_reload.result} · ${time(status.last_reload.at_ms)}` : '—'}</dd>
          </div>
        </dl>
        {reloadProblems.length > 0 && (
          <>
            <h3 id="gateway-reload-problems" className={view.subheading}>
              {t.lastReloadProblems}
            </h3>
            <ul className={view.list} aria-labelledby="gateway-reload-problems">
              {reloadProblems.map((problem, index) => (
                <li key={`${index}-${problem.pointer}`}>
                  <ProblemLine problem={problem} />
                </li>
              ))}
            </ul>
          </>
        )}
      </section>
      <section className={`${card.card} ${view.stack}`} aria-labelledby="gateway-states">
        <div className={card.cardHeader}>
          <h2 id="gateway-states" className={card.cardTitle}>
            {t.statesTitle}
          </h2>
          {/* in_sync can be true while inconsistent (file restored by hand, not adopted): inconsistent wins. */}
          {snapshot.flags.inconsistent ? (
            <Badge tone="danger">{strings.apply.states.inconsistent}</Badge>
          ) : (
            <Badge tone={snapshot.flags.in_sync ? 'success' : 'warning'}>
              {snapshot.flags.in_sync ? t.inSync : t.outOfSync}
            </Badge>
          )}
        </div>
        <div className={view.tableWrap}>
          <table className={view.table}>
            <caption className="visually-hidden">{t.statesCaption}</caption>
            <thead>
              <tr>
                <th scope="col">{t.draft}</th>
                <th scope="col">{t.desired}</th>
                <th scope="col">{t.active}</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>{local ? t.draftVersion(local.serverVersion) : '—'}</td>
                <td className="mono">{short(snapshot.live_sha256)}</td>
                <td className="mono">{short(status?.config_sha256)}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

/**
 * API Gateway: the Gateways table over the real draft and runtime, then the running gateway read-only.
 * The table keeps one place in the tree whatever the runtime answers, so a search typed in it survives the
 * first answer and every poll.
 */
export function GatewaysPage() {
  const runtime = useRuntime();
  useRuntimePolling();
  const snapshot = runtime?.response?.runtime ?? null;

  let badges: ReactNode = null;
  let refresh: ReactNode = null;
  let below: ReactNode;
  if (!runtime) {
    below = <p className={view.quiet}>{t.notConfigured}</p>;
  } else {
    const refreshButton = (
      <Button variant="secondary" onPress={() => void runtime.refresh()}>
        {r.refresh}
      </Button>
    );
    if (!snapshot) {
      // No answer yet, a failed first answer, or a console without --admin-socket.
      const text = runtime.response ? t.notConfigured : runtime.error ? t.failed : t.loading;
      refresh = runtime.response ? null : refreshButton;
      below = (
        <p role="status" className={view.quiet}>
          {text}
        </p>
      );
    } else {
      const ready = readiness(snapshot);
      badges = (
        <>
          <Badge tone={ready.tone}>{ready.text}</Badge>
          {runtime.stale && <Badge tone="neutral">{r.stale}</Badge>}
        </>
      );
      refresh = refreshButton;
      below = <RunningGateway snapshot={snapshot} />;
    }
  }
  return (
    <>
      <PageHeader
        title={strings.gatewaysMenu.api.title}
        badges={badges}
        actions={
          <>
            <NewGatewayButton />
            {refresh}
          </>
        }
      />
      <div className={styles.pageStack}>
        <GatewayTable runtime={snapshot} />
        {below}
      </div>
    </>
  );
}
