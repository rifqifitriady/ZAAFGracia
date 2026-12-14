import { useId, type Ref } from 'react';
import { Link } from 'react-router';
import type { ApplyResult, Problem } from '../../api/types';
import { strings } from '../../i18n/strings';
import { Badge, type BadgeTone } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import button from '../../ui/Button.module.css';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { problemText, resultCodeText, warningText } from './applyOutcome';

const t = strings.apply;
const o = strings.applyOutcome;

const TONE: Record<ApplyResult['state'], BadgeTone> = {
  active: 'success',
  rejected: 'danger',
  restart_pending: 'warning',
  unverified: 'warning',
  unknown: 'warning',
  inconsistent: 'danger',
};

function body(result: ApplyResult): string {
  switch (result.state) {
    case 'active':
      return t.activeBody(result.generation.after);
    case 'rejected':
      return t.rejectedBody;
    case 'restart_pending':
      return t.restartBody;
    case 'unverified':
      return t.unverifiedBody;
    case 'unknown':
      return t.unknownBody;
    case 'inconsistent':
      return t.inconsistentBody;
    default:
      return t.unknownBody;
  }
}

const short = (sha: string | null | undefined) => (sha ? sha.slice(0, 12) : '—');

/** `pointer  message (code)`; an empty message or code (rebuilt results, invalid_request items) is left out. */
export function ProblemLine({ problem }: { problem: Problem }) {
  const text = problemText(problem);
  return (
    <>
      <code>{problem.pointer || '/'}</code>
      {text && ` ${text}`}
      {problem.code && ` (${problem.code})`}
    </>
  );
}

/**
 * The terminal state of one Apply or Rollback. Only `active` is a success; every other state says
 * what is true instead (the old configuration kept, a restart needed, not verified, unknown, a failed
 * revert). Focused by the page when it appears, so it is read out.
 */
export function ApplyResultCard({
  result,
  restoreFallback = null,
  onCheckStatus,
  ref,
}: {
  result: ApplyResult;
  /** The revision `applied.json` names while inconsistent; used when the result names none (rebuilt). */
  restoreFallback?: string | null;
  onCheckStatus: () => void;
  ref?: Ref<HTMLElement>;
}) {
  const headingId = useId();
  const needsCheck = result.state === 'unknown' || result.state === 'unverified' || result.state === 'inconsistent';
  // An older server can replay another kind's outcome for a reused id; never read missing fields.
  const generation = result.generation ?? { before: null, after: null };
  const kind = result.kind === 'rollback' ? 'rollback' : 'apply';
  const restore = result.restore_history_id ?? restoreFallback;
  const warnings = Array.isArray(result.warnings) ? result.warnings : [];
  const problems = Array.isArray(result.problems) ? result.problems : [];
  return (
    <section ref={ref} tabIndex={-1} className={`${card.card} ${view.stack}`} aria-labelledby={headingId}>
      <div className={card.cardHeader}>
        <h2 id={headingId} className={card.cardTitle}>
          {o.resultTitle[kind]}
        </h2>
        <Badge tone={Object.hasOwn(TONE, result.state) ? TONE[result.state] : 'warning'}>
          {Object.hasOwn(t.states, result.state) ? t.states[result.state] : t.states.unknown}
        </Badge>
      </div>
      <p className={view.lead}>{body(result)}</p>
      {result.state === 'inconsistent' && <p>{restore ? o.restoreRevision(restore) : o.restoreLast}</p>}
      {result.code && (
        <p>
          {o.reason}: {resultCodeText(result.code)}
        </p>
      )}
      {result.file_reverted && <p>{t.reverted}</p>}
      <dl className={view.facts}>
        <div>
          <dt>{o.generation}</dt>
          <dd>{o.generationChange(generation.before, generation.after)}</dd>
        </div>
        <div>
          <dt>{o.sha}</dt>
          <dd className="mono">{short(result.sha256)}</dd>
        </div>
        <div>
          <dt>{o.previousSha}</dt>
          <dd className="mono">{short(result.previous_sha256)}</dd>
        </div>
      </dl>
      {problems.length > 0 && (
        <div>
          <h3 className={view.subheading}>{t.problems}</h3>
          <ul className={view.list}>
            {problems.map((problem, index) => (
              <li key={`${index}-${problem.pointer}`}>
                <ProblemLine problem={problem} />
              </li>
            ))}
          </ul>
        </div>
      )}
      {warnings.length > 0 && (
        <div>
          <h3 className={view.subheading}>{t.warnings}</h3>
          <ul className={view.list}>
            {warnings.map((warning, index) => (
              <li key={`${index}-${warning.code}`}>
                {warning.pointer && (
                  <>
                    <code>{warning.pointer}</code>{' '}
                  </>
                )}
                {warningText(warning)}
              </li>
            ))}
          </ul>
        </div>
      )}
      {needsCheck && (
        <div className={view.actions}>
          <Button variant="secondary" onPress={onCheckStatus}>
            {t.checkStatus}
          </Button>
        </div>
      )}
    </section>
  );
}

/**
 * The dialog was closed while the outcome was still unknown (§6): no result came back in 60 s. Says
 * so, offers one more look-up by operation id and points at Activity. Never reads as a failure.
 */
export function ApplyUnresolvedCard({
  kind,
  operationId,
  note,
  checking,
  onCheckAgain,
  ref,
}: {
  kind: 'apply' | 'rollback';
  /** What Check again looks up; also the id to find in Activity. */
  operationId: string;
  note: string | null;
  checking: boolean;
  onCheckAgain: () => void;
  ref?: Ref<HTMLElement>;
}) {
  const headingId = useId();
  return (
    <section ref={ref} tabIndex={-1} className={`${card.card} ${view.stack}`} aria-labelledby={headingId}>
      <div className={card.cardHeader}>
        <h2 id={headingId} className={card.cardTitle}>
          {o.resultTitle[kind]}
        </h2>
        <Badge tone="warning">{t.states.unknown}</Badge>
      </div>
      <p className={view.lead}>{o.unresolved}</p>
      <p>{o.unresolvedDetail}</p>
      <p>
        {o.operationId}: <code className="mono">{operationId}</code>
      </p>
      <p role="status" aria-live="polite" className={view.quiet}>
        {checking ? o.checking : (note ?? '')}
      </p>
      <div className={view.actions}>
        <Button variant="secondary" isDisabled={checking} onPress={onCheckAgain}>
          {o.checkAgain}
        </Button>
        <Link to="/activity" className={`${button.button} ${button.quiet}`}>
          {o.openActivity}
        </Link>
      </div>
    </section>
  );
}
