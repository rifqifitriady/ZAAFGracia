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
 * generation); when none does, either that no node reports a revision at all or that none runs the desired
 * generation yet; and "unknown" when the answer cannot be read.
 */
function activeLine(snapshot: FleetSnapshot): string {
  const nodes: unknown = snapshot.nodes;
  if (!isRecord(nodes) || !isRecord(nodes.summary) || !isRecord(nodes.desired)) return t.activeUnknown;
  const { desired, summary } = nodes;
  const registered = summary.registered;
  const entries = summary.generations;
  if (!isCount(registered) || !Array.isArray(entries)) return t.activeUnknown;
  const counted = (entries as unknown[]).filter((entry): entry is Record<string, unknown> => isRecord(entry) && isCount(entry.nodes) && entry.nodes > 0);
  const on = counted.reduce((sum, entry) => (entry.generation === desired.generation && entry.epoch === desired.epoch ? sum + (entry.nodes as number) : sum), 0);
  if (on > 0 && registered > 0) return t.activeText(String(on), String(registered), numberText(desired.generation));
  // Nobody runs the desired revision. If some node runs another one, say that; the "no revision" wording is for
  // a fleet in which no node has an active revision at all (or no node is registered).
  const someRevision = counted.some((entry) => entry.generation !== null && entry.generation !== undefined);
  if (registered === 0 || !someRevision || desired.generation === 0) return t.activeNone;
  return t.activeNotYet(numberText(desired.generation));
}

/** Gateways › API Gateway for a managed set: draft, desired and active side by side, then the nodes (spec sections 10 and 12). */
export function ApiGatewayManagedPage() {
  const { session, set: known } = useManagedSet();
  // The set's own summary is polled, so a newer generation (a publish by someone else) restarts the readings.
  const live = usePolled((options) => session.api.getSet(known.id, options), `set:${known.id}`, { intervalMs: FLEET_POLL_MS });
  const answer: SetSummary | null = isRecord(live.data) ? live.data : null;
  // A record without a text id is not this set's answer: it must not reach the nodes panel or the readings.
  const set = answer !== null && typeof answer.id === 'string' && typeof answer.generation === 'number' && answer.generation >= known.generation ? answer : known;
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
