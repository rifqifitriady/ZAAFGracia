import { Link } from 'react-router';
import { opsStrings } from '../../i18n/managedOps';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionsTabPath, rolloutPath } from '../../managed/managedPaths';
import { cleanShort } from '../../managed/untrusted';
import { Announcer, FleetBadge } from '../../managed/ui';
import { useRolloutProgress } from '../../managed/useRolloutProgress';
import type { RevisionSummary, RolloutMode, RolloutState } from '../../managed/types';

const t = opsStrings.rollback;

export interface RollbackShown extends RevisionSummary {
  /** Null when the answer was lost and the revision was found in the revision list. */
  rollout: { id: string; mode: RolloutMode; state: RolloutState } | null;
  draft_differs: boolean | null;
}

/**
 * What a 201 (or a recovered revision) turns the dialog into. Neutral in tone: the control plane stored a revision, no node
 * is said to run it until the fleet reading (the same fail-closed one as after a publish) says so.
 */
export function RollbackResultCard({ result, recovered, resetDraft, onOpenRevisions }: { result: RollbackShown; recovered: boolean; resetDraft: boolean; onOpenRevisions: () => void }) {
  const { session, set } = useManagedSet();
  const progress = useRolloutProgress(session.api, set, result.generation);
  const found = progress.reported && !progress.superseded ? progress.data?.rollout : null;
  const rolloutId = result.rollout?.id ?? found?.id ?? null;
  return (
    <div className={styles.stack}>
      <h3>{t.resultTitle}</h3>
      <dl>
        <div>
          <dt>{t.resultGeneration}</dt>
          <dd>{cleanShort(String(result.generation), 20)}</dd>
        </div>
        <div>
          <dt>{t.resultOf}</dt>
          <dd>{cleanShort(String(result.rollback_of ?? ''), 20)}</dd>
        </div>
        {result.rollout && (
          <div>
            <dt>{t.resultRollout}</dt>
            <dd>
              {cleanShort(result.rollout.mode)} · {cleanShort(result.rollout.state)}
            </dd>
          </div>
        )}
      </dl>
      {recovered && <p className={styles.muted}>{t.recovered}</p>}
      {resetDraft && result.draft_differs !== null && <p>{t.draftReplaced}</p>}
      {result.draft_differs === true && <p role="note">{t.draftDiffers}</p>}
      {!progress.reported && <p role="status">{opsStrings.fleet.reading}</p>}
      {progress.reported && !progress.superseded && progress.fleet && (
        <>
          <p>
            {t.resultFleet}: <FleetBadge fleet={progress.fleet} />
          </p>
          <p>{progress.fleet.detail}</p>
          <Announcer text={progress.fleet.label} />
        </>
      )}
      {rolloutId && <Link to={rolloutPath(rolloutId)}>{t.resultRollout}</Link>}
      <Link to={revisionsTabPath} onClick={onOpenRevisions}>
        {t.openRevisions}
      </Link>
    </div>
  );
}
