import { useState } from 'react';
import { Link, useParams } from 'react-router';
import { ApiError } from '../../api/client';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import styles from '../../managed/Managed.module.css';
import { useManagedSet } from '../../managed/ManagedContext';
import { rolloutsTabPath } from '../../managed/managedPaths';
import { isRecord, numberText } from '../../managed/shape';
import { UntrustedText } from '../../managed/untrusted';
import { Announcer, FleetBadge, ProblemCard, Skeleton, StaleBanner, StatusBadge, UpdatedAgo } from '../../managed/ui';
import { useNow } from '../../managed/useNow';
import { usePolled } from '../../managed/usePolled';
import { useLiveSet } from '../../managed/useLiveSet';
import { useSetFleet } from '../../managed/useSetFleet';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { BarList } from '../gateways/charts/Charts';
import { humanDuration, localTime } from './format';
import { RolloutActions } from './RolloutActions';
import { RolloutStateBadge, rolloutStateText } from './RolloutStateBadge';
import { Time } from './Time';
import { COUNT_KEYS, ResultCell, explanation, isSettled, progressSteps, readCounts, rowKeys, stepWord, targetText } from './RolloutParts';

export { isSettled, progressSteps } from './RolloutParts';

const t = managedStrings.rollout;

/** The open rollout is read this often (spec D14); the control plane evaluates its gate every 5 s. */
export const ROLLOUT_POLL_MS = 5_000;

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const isNotFound = (error: unknown) => error instanceof ApiError && error.code === 'rollout_not_found';

/** `/configuration/rollouts/<id>`: one rollout, read-only, polled every 5 s until it settles. */
export function RolloutDetailPage() {
  const { rolloutId } = useParams();
  const { session, set: known } = useManagedSet();
  const valid = UUID.test(rolloutId ?? '');
  // A newer generation (a publish by someone else) is seen even when this rollout is settled and its own reading
  // has stopped: it restarts below, and the fleet reading restarts with it.
  const { set } = useLiveSet(session.api, known, { enabled: valid });
  // The key is the rollout of the address plus the generation of the set. Opening another rollout is the user's own
  // read; a new generation of the same rollout is a background restart (it is made as a poll), so it names the subject.
  const subject = `rollout:${set.id}:${rolloutId}`;
  const read = usePolled((options) => session.api.getRollout(set.id, rolloutId!, options), `rollout:${set.id}:${rolloutId}:${set.generation}`, {
    intervalMs: ROLLOUT_POLL_MS,
    subject,
    enabled: valid,
    done: (answer) => isSettled(answer.rollout),
    stopOnError: isNotFound,
  });
  const fleet = useSetFleet(session.api, set, { enabled: valid });
  const now = useNow();
  // A new generation restarts the read and `usePolled` forgets the old answer while the new one is out. This rollout is
  // still the one open, and a confirmation dialog may be open on it (decision 21: it stays, says the rollout changed and
  // turns Confirm off), so the last answer for this rollout stays on screen until the new one replaces it.
  const [lastAnswer, setLastAnswer] = useState<{ subject: string; answer: NonNullable<typeof read.data> } | null>(null);
  if (read.data && lastAnswer?.answer !== read.data) setLastAnswer({ subject, answer: read.data });
  const kept = read.data ?? (lastAnswer?.subject === subject ? lastAnswer.answer : null);
  const rollout = kept?.rollout ?? null;

  if (!valid || isNotFound(read.error)) {
    return (
      <section className={`${card.card} ${styles.stack}`} aria-label={t.notFoundTitle}>
        <h2 className={card.cardTitle}>{t.notFoundTitle}</h2>
        <ProblemCard error={new ApiError(404, 'rollout_not_found', '', {})} />
        <Link to={rolloutsTabPath}>{t.backToRollouts}</Link>
      </section>
    );
  }

  const generation = rollout ? targetText(rollout) : '';
  const counts = rollout ? readCounts(rollout) : null;
  // A list that is not a list is said to be unreadable (never "none"); an entry that is not an object is skipped,
  // and a list in which none is readable is unreadable too.
  const entriesOf = (list: unknown): Record<string, unknown>[] | null => {
    if (!Array.isArray(list)) return null;
    const entries = list.filter(isRecord);
    return entries.length === 0 && list.length > 0 ? null : entries;
  };
  const cohort = rollout ? entriesOf(rollout.cohort) : null;
  const cohortKeys = cohort ? rowKeys(cohort) : [];
  const haltReasons = rollout ? entriesOf(rollout.halt_reason) : null;
  // The fleet speaks for this rollout only when it is the set's newest one and the fleet reading is its own and fresh.
  const newest = rollout !== null && isRecord(rollout.target) && rollout.target.generation === set.generation && fleet.data?.rollout?.id === rollout.id;
  const fleetState = newest ? fleet.fleet : null;
  const fleetActive = fleetState !== null && !fleet.stale && fleetState.key === 'active';
  // The countdown is the promotion time less the server's own clock. The server's clock is ours plus a fixed offset,
  // taken once from the newest answer (the time its Date header gave, less our clock when it arrived); `now` is only
  // the 15 s tick that redraws, and never counts as earlier than that answer. Without the header, or when the view is
  // out of date, there is no countdown.
  const serverNow = kept?.serverNow ?? null;
  const offset = serverNow !== null && read.updatedAt !== null ? serverNow - read.updatedAt : null;
  const promoteAt = rollout?.promote_after ? Date.parse(rollout.promote_after) : NaN;
  const minutesLeft =
    rollout?.state === 'canary' && offset !== null && read.updatedAt !== null && !read.stale && Number.isFinite(promoteAt)
      ? Math.round((promoteAt - (Math.max(now, read.updatedAt) + offset)) / 60_000)
      : null;

  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={rollout ? t.title(generation) : t.loading}>
      <div className={styles.row}>
        <Link to={rolloutsTabPath}>{t.backToRollouts}</Link>
        <Button variant="quiet" onPress={() => void read.refresh()}>
          {t.refresh}
        </Button>
      </div>
      <StaleBanner stale={read.stale} />
      {/* Mounted for as long as this rollout is open, so the last state is remembered while the view restarts for a new generation; another rollout starts clean. */}
      <Announcer key={rolloutId} text={rollout ? `${t.title(generation)}: ${rolloutStateText(rollout.state)}` : ''} />
      {read.loading && read.error === null && !rollout && <Skeleton label={t.loading} />}
      {read.error !== null && !rollout && <ProblemCard error={read.error} onRetry={() => void read.refresh()} />}
      {rollout && (
        <>
          <div className={styles.row}>
            <h2 className={card.cardTitle}>{t.title(generation)}</h2>
            <RolloutStateBadge state={rollout.state} />
          </div>
          {read.stale && read.updatedAt !== null && (
            <p className={styles.muted}>
              {managedStrings.common.asOf} <Time value={new Date(read.updatedAt).toISOString()} />
            </p>
          )}
          <p>{explanation(rollout)}</p>
          <RolloutActions rollout={rollout} onChanged={() => void read.refresh()} />

          <ol className={styles.strip} aria-label={t.progress}>
            {progressSteps(rollout, fleetActive).map((step) => (
              <li key={step.id} aria-current={step.state === 'current' ? 'step' : undefined}>
                {t.steps[step.id]}
                <span className="visually-hidden"> ({stepWord(step.state, rollout.state)})</span>
              </li>
            ))}
          </ol>
          {fleetState && (
            <p className={styles.row}>
              <span>{t.fleet}:</span> <FleetBadge fleet={fleetState} asOf={fleet.stale && fleet.updatedAt ? localTime(new Date(fleet.updatedAt).toISOString()) : null} />
              <span className={styles.muted}>{fleetState.detail}</span>
            </p>
          )}

          <h3>{t.gate}</h3>
          {rollout.mode === 'immediate' ? (
            <p>{t.gateNotApplicable}</p>
          ) : rollout.mode !== 'canary' ? (
            <p>{t.gateUnknown}</p>
          ) : (
            <>
              <p>
                {rollout.state === 'canary' || rollout.state === 'blocked'
                  ? rollout.gate_since
                    ? t.gateOpen(localTime(rollout.gate_since))
                    : t.gateClosed
                  : rollout.gate_since
                    ? t.gateWasOpen(localTime(rollout.gate_since))
                    : t.gateWasNotOpen}
              </p>
              <p>{t.soak(humanDuration(rollout.soak_seconds))}</p>
              {rollout.promote_after && rollout.gate_since && rollout.state === 'canary' && (
                <p>
                  {t.promoteAfter(localTime(rollout.promote_after), minutesLeft === null ? null : t.aboutMinutes(minutesLeft))}{' '}
                  <span className={styles.muted}>{t.advisory}</span>
                </p>
              )}
            </>
          )}

          <dl className={view.facts}>
            <div>
              <dt>{t.createdBy}</dt>
              <dd>
                <UntrustedText value={rollout.created_by} />
              </dd>
            </div>
            <div>
              <dt>{t.createdAt}</dt>
              <dd>
                <Time value={rollout.created_at} />
              </dd>
            </div>
            {rollout.promoted_at && (
              <>
                <div>
                  <dt>{t.promotedBy}</dt>
                  <dd>
                    <UntrustedText value={rollout.promoted_by} />
                  </dd>
                </div>
                <div>
                  <dt>{t.promotedAt}</dt>
                  <dd>
                    <Time value={rollout.promoted_at} />
                  </dd>
                </div>
              </>
            )}
            {rollout.halted_by && (
              <div>
                <dt>{t.haltedBy}</dt>
                <dd>
                  <UntrustedText value={rollout.halted_by} />
                </dd>
              </div>
            )}
            {rollout.ended_at && (
              <div>
                <dt>{t.endedAt}</dt>
                <dd>
                  <Time value={rollout.ended_at} />
                </dd>
              </div>
            )}
          </dl>
          {rollout.state === 'promoted' && typeof rollout.promoted_by === 'string' && rollout.promoted_by !== 'system:distributor' && (
            <p>
              <Link to="/activity">{opsStrings.promote.auditLink}</Link>
            </p>
          )}

          {haltReasons === null ? (
            <>
              <h3>{t.halt}</h3>
              <p>{t.haltUnreadable}</p>
            </>
          ) : (
            haltReasons.length > 0 && (
              <>
                <h3>{t.halt}</h3>
                <ul>
                  {haltReasons.map((reason, i) => (
                    <li key={i}>
                      {reason.code === 'MANUAL_HALT' ? (
                        t.haltManual
                      ) : (
                        <>
                          {reason.node_id ? <UntrustedText value={t.haltNode(String(reason.node_id))} /> : t.haltNode(null)}: <UntrustedText value={reason.code} code />
                          {reason.pointer ? (
                            <>
                              {' '}
                              <UntrustedText value={reason.pointer} code />
                            </>
                          ) : null}
                        </>
                      )}
                    </li>
                  ))}
                </ul>
              </>
            )
          )}

          <h3>{t.cohort}</h3>
          {cohort === null ? (
            <p>{t.cohortUnreadable}</p>
          ) : cohort.length === 0 ? (
            <p>{t.noCohort}</p>
          ) : (
            <div className={styles.region} tabIndex={0} role="region" aria-label={t.cohortLabel}>
              <table className={styles.table}>
                <caption className="visually-hidden">{t.cohortLabel}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t.cohortColumns.node}</th>
                    <th scope="col">{t.cohortColumns.registered}</th>
                    <th scope="col">{t.cohortColumns.connected}</th>
                    <th scope="col">{t.cohortColumns.active}</th>
                    <th scope="col">{t.cohortColumns.onTarget}</th>
                    <th scope="col">{t.cohortColumns.last}</th>
                  </tr>
                </thead>
                <tbody>
                  {cohort.map((entry, i) => (
                    <tr key={cohortKeys[i]}>
                      <th scope="row">
                        <UntrustedText value={entry.node_id} code />
                      </th>
                      <td>{entry.registered === true ? t.yes : t.no}</td>
                      <td>{entry.connected === true ? t.yes : t.no}</td>
                      <td>{isRecord(entry.active) ? numberText(entry.active.generation) : managedStrings.common.none}</td>
                      <td>
                        <StatusBadge tone={entry.on_target === true ? 'success' : 'neutral'}>{entry.on_target === true ? t.yes : t.no}</StatusBadge>
                      </td>
                      <td>
                        <ResultCell entry={entry} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          <h3>{t.counts}</h3>
          {counts ? (
            <>
              <BarList label={t.countsLabel} data={COUNT_KEYS.map((key) => ({ label: t.countLabels[key], value: counts[key] }))} />
              <div className={styles.region} tabIndex={0} role="region" aria-label={t.countsLabel}>
                <table className={styles.table}>
                  <caption className="visually-hidden">{t.countsLabel}</caption>
                  <thead>
                    <tr>
                      <th scope="col">{t.countsColumns.revision}</th>
                      <th scope="col">{t.countsColumns.nodes}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {COUNT_KEYS.map((key) => (
                      <tr key={key}>
                        <th scope="row">{t.countLabels[key]}</th>
                        <td>{counts[key]}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          ) : (
            <p className={styles.muted}>{t.countsUnreadable}</p>
          )}
          <UpdatedAgo at={read.updatedAt} />
        </>
      )}
    </section>
  );
}
