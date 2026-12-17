import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { rolloutPath } from '../../managed/managedPaths';
import { isCount, isRecord, numberText } from '../../managed/shape';
import type { SetSummary } from '../../managed/types';
import { Announcer, FleetBadge, Skeleton, StaleBanner } from '../../managed/ui';
import { cleanShort } from '../../managed/untrusted';
import { usePolled } from '../../managed/usePolled';
import { FLEET_POLL_MS, useSetFleet, type FleetSnapshot } from '../../managed/useSetFleet';
import card from '../../ui/Card.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { localTime } from './format';
import { NodesPanel } from './NodesPanel';

const t = managedStrings.gatewayPage;
const n = managedStrings.nodes;

/**
 * What the Active column says: how many of the registered nodes report the desired revision (epoch and
 * generation), "none" when no node does, and "unknown" when the answer cannot be read.
 */
function activeLine(snapshot: FleetSnapshot): string {
  const nodes: unknown = snapshot.nodes;
  if (!isRecord(nodes) || !isRecord(nodes.summary) || !isRecord(nodes.desired) || !isCount(nodes.summary.registered)) return t.activeUnknown;
  const { desired, summary } = nodes;
  const entries = Array.isArray(summary.generations) ? summary.generations : [];
  const on = entries.reduce<number>(
    (sum, entry) => (isRecord(entry) && isCount(entry.nodes) && entry.generation === desired.generation && entry.epoch === desired.epoch ? sum + entry.nodes : sum),
    0,
  );
  if (on === 0 || summary.registered === 0) return t.activeNone;
  return t.activeText(String(on), String(summary.registered), numberText(desired.generation));
}

/** Gateways › API Gateway for a managed set: draft, desired and active side by side, then the nodes (spec sections 10 and 12). */
export function ApiGatewayManagedPage() {
  const { session, set: known } = useManagedSet();
  // The set's own summary is polled, so a newer generation (a publish by someone else) restarts the readings.
  const live = usePolled((options) => session.api.getSet(known.id, options), `set:${known.id}`, { intervalMs: FLEET_POLL_MS });
  const answer: SetSummary | null = isRecord(live.data) ? live.data : null;
  const set = answer !== null && typeof answer.generation === 'number' && answer.generation >= known.generation ? answer : known;
  const { fleet, data, error, stale, updatedAt } = useSetFleet(session.api, set);
  const asOf = stale && updatedAt !== null ? localTime(new Date(updatedAt).toISOString()) : null;
  const rollout = data && isRecord(data.rollout) ? data.rollout : null;
  return (
    <>
      <PageHeader title={t.title} badges={fleet ? <FleetBadge fleet={fleet} asOf={asOf} /> : undefined} />
      <StaleBanner stale={stale} />
      <Announcer text={fleet ? fleet.label : ''} />
      <section className={`${card.card} ${styles.stack}`} aria-label={t.columnsLabel}>
        <div className={styles.threeCols}>
          <div>
            <h2 className={card.cardTitle}>{t.draft}</h2>
            <p>{t.draftText(numberText(set.draft_version))}</p>
            <p className={styles.muted}>{t.draftHelp}</p>
          </div>
          <div>
            <h2 className={card.cardTitle}>{t.desired}</h2>
            <p>{set.generation === 0 ? t.desiredNone : t.desiredText(numberText(set.generation))}</p>
            {rollout && (
              <p>
                {t.rollout}: {managedStrings.overview.rolloutLine(cleanShort(rollout.state), cleanShort(rollout.mode), numberText(rollout.target_generation))}{' '}
                {typeof rollout.id === 'string' && <Link to={rolloutPath(rollout.id)}>{managedStrings.overview.viewRollout}</Link>}
              </p>
            )}
            <p className={styles.muted}>{t.desiredHelp}</p>
          </div>
          <div>
            <h2 className={card.cardTitle}>{t.active}</h2>
            {data ? <p>{activeLine(data)}</p> : error !== null ? <p>{t.activeUnknown}</p> : <Skeleton label={n.loading} />}
            <p className={styles.muted}>{t.activeHelp}</p>
          </div>
        </div>
        {fleet && <p>{fleet.detail}</p>}
      </section>
      <section className={`${card.card} ${styles.stack}`} aria-label={n.title}>
        <h2 className={card.cardTitle}>{n.title}</h2>
        <NodesPanel api={session.api} setId={set.id} generation={set.generation} />
      </section>
    </>
  );
}
