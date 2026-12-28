import { useId, useRef, useState } from 'react';
import { opsStrings } from '../../i18n/managedOps';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import { OperationDialog, CancelButton, OutcomeProblem } from '../../managed/OperationDialog';
import { haltRollout, promoteRollout, type Outcome, type RolloutDone } from '../../managed/opsFlow';
import { isRecord } from '../../managed/shape';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { useRecheckWait } from '../../managed/useRecheckWait';
import { stepUpFresh } from '../../managed/stepUp';
import { TypedConfirm, typedMatches } from '../../managed/TypedConfirm';
import type { RolloutDetail } from '../../managed/types';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import styles from '../../managed/Managed.module.css';
import { rolloutStateText } from './RolloutStateBadge';
import { targetText } from './RolloutParts';

type Settled = Exclude<Outcome<RolloutDone>, { kind: 'done' }>;
type Phase =
  | { name: 'confirm' }
  | { name: 'sending' }
  | { name: 'checking' }
  | { name: 'done'; outcome: Settled }
  /** Our halt is proven, but the rollout is no longer halted: the dialog says what it is now. */
  | { name: 'applied'; state: string };

/** What the person was looking at when the dialog opened: the operation is sent against this, not against whatever the next poll reads. */
interface Seen {
  version: number;
  state: string;
}

const TYPED_REASON = 'typed-reason';

/**
 * Halt (publisher) and Force promote (admin, step-up, typed set name). The action is sent once, against the version the
 * dialog was opened on; whatever comes back, the page reads the rollout again and shows the state it finds, never a
 * message of its own that says it worked. The one exception is a halt that landed and was then followed by a publish or a
 * promotion: the dialog says that the halt was applied and what the rollout is now. The dialog stays mounted when the
 * page's poll changes the rollout under it: the trigger may turn into a disabled control, Confirm turns off and the
 * dialog says to read again.
 */
export function RolloutOperation({ kind, rollout, disabledReason, onEngage, onChanged }: {
  kind: 'halt' | 'promote';
  rollout: RolloutDetail;
  /** Why the trigger is disabled (the role or the state), or null when it can be used. */
  disabledReason: string | null;
  /** Called when a dialog is opened, so the parent keeps this component mounted while the rollout changes. */
  onEngage: () => void;
  /** The page is to read the rollout again, and the focus is to go back to the group of actions. */
  onChanged: () => void;
}) {
  const { session, set } = useManagedSet();
  const s = kind === 'halt' ? opsStrings.halt : opsStrings.promote;
  const staleId = useId();
  const stepUpReasonId = useId();
  const [open, setOpen] = useState(false);
  const [seen, setSeen] = useState<Seen | null>(null);
  const [phase, setPhase] = useState<Phase>({ name: 'confirm' });
  const [typed, setTyped] = useState('');
  const [needStepUp, setNeedStepUp] = useState(false);
  const sending = useRef(false);
  const recheck = useRecheckWait();
  const busy = phase.name === 'sending' || phase.name === 'checking';
  const outcome = phase.name === 'done' ? phase.outcome : null;
  const applied = phase.name === 'applied' ? phase : null;
  const settled = outcome !== null || applied !== null;
  // What the nodes said: a manual halt is the person's, not a node's, so it is not in the list.
  const reasons = Array.isArray(rollout.halt_reason) ? rollout.halt_reason.filter(isRecord).filter((reason) => reason.code !== 'MANUAL_HALT') : [];
  const typedOk = kind === 'halt' || typedMatches(set.name, typed);
  const stale = open && phase.name === 'confirm' && seen !== null && (rollout.version !== seen.version || rollout.state !== seen.state);

  const show = () => {
    setSeen({ version: rollout.version, state: rollout.state });
    setPhase({ name: 'confirm' });
    setTyped('');
    setNeedStepUp(kind === 'promote' && !stepUpFresh(session.stepUpUntil, Date.now()));
    setOpen(true);
    onEngage();
  };
  const close = () => setOpen(false);
  const readAgain = () => {
    setOpen(false);
    onChanged();
  };
  // The state is new to the person: closing reads the rollout, so the page and the dialog agree.
  const dismiss = applied ? readAgain : close;

  const send = async () => {
    if (sending.current || seen === null) return;
    sending.current = true;
    try {
      setPhase({ name: 'sending' });
      const run = kind === 'halt' ? haltRollout : promoteRollout;
      const result = await run(
        {
          api: session.api,
          csrfToken: session.csrfToken,
          wait: (ms) => {
            setPhase({ name: 'checking' });
            return recheck(ms);
          },
        },
        { setId: set.id, rolloutId: rollout.id, version: seen.version, subject: session.subject },
      );
      if (result.kind === 'done') {
        const state = result.value.rollout.state;
        if (kind === 'halt' && state !== 'halted') {
          setPhase({ name: 'applied', state });
          return;
        }
        setOpen(false);
        onChanged();
        return;
      }
      if (result.kind === 'refused' && result.next === 'step_up') {
        setNeedStepUp(true);
        setPhase({ name: 'confirm' });
        return;
      }
      setPhase({ name: 'done', outcome: result });
    } finally {
      sending.current = false;
    }
  };

  const status = applied ? opsStrings.halt.appliedThenMoved(rolloutStateText(applied.state)) : phase.name === 'sending' ? s.sending : phase.name === 'checking' ? opsStrings.common.checking : '';
  // `version_conflict` is the draft's sentence in the shared catalogue; here it is about the rollout.
  const refusedText =
    outcome?.kind === 'refused' && outcome.state !== null ? s.notOpen(outcome.state) : outcome?.kind === 'refused' && outcome.problem.code === 'version_conflict' ? opsStrings.common.stale('The rollout') : undefined;
  const confirmDisabled = busy || needStepUp || !typedOk || stale;
  // Confirm points at the visible sentence that says why it is off.
  const reasonId = stale ? staleId : needStepUp ? stepUpReasonId : !typedOk ? TYPED_REASON : undefined;
  const asksAgain = stale || outcome?.kind === 'refused' || outcome?.kind === 'changed_by_other' || outcome?.kind === 'not_applied' || outcome?.kind === 'cannot_tell';

  return (
    <>
      {disabledReason !== null ? (
        <DisabledWithReason variant={kind === 'halt' ? 'secondary' : 'danger'} reason={disabledReason}>
          {s.button}
        </DisabledWithReason>
      ) : (
        <Button variant={kind === 'halt' ? 'secondary' : 'danger'} onPress={show}>
          {s.button}
        </Button>
      )}
      <OperationDialog
        isOpen={open}
        title={s.title(targetText(rollout))}
        busy={busy}
        onClose={dismiss}
        actions={
          <>
            {asksAgain && (
              <Button variant="primary" onPress={readAgain}>
                {opsStrings.common.reload}
              </Button>
            )}
            {outcome?.kind === 'not_done' && (
              <Button variant="primary" onPress={() => setPhase({ name: 'confirm' })}>
                {opsStrings.common.tryAgain}
              </Button>
            )}
            <CancelButton busy={busy} onPress={dismiss} label={settled ? opsStrings.common.close : opsStrings.common.cancel} />
            {!settled && (
              <Button variant="danger" isDisabled={confirmDisabled} aria-describedby={reasonId} onPress={() => void send()}>
                {s.confirm}
              </Button>
            )}
          </>
        }
      >
        {!applied && <p>{s.body}</p>}
        {stale && (
          <p id={staleId} role="alert" className={styles.notice}>
            {opsStrings.common.stale('The rollout')}
          </p>
        )}
        {kind === 'promote' && !applied && (
          <>
            <p role="note" className={styles.notice}>
              {opsStrings.promote.warning}
            </p>
            {reasons.length > 0 && <p>{opsStrings.promote.refused}</p>}
            <h3>{opsStrings.promote.refusals}</h3>
            {reasons.length === 0 ? (
              <p>{opsStrings.promote.noRefusals}</p>
            ) : (
              <ul>
                {reasons.map((reason, index) => (
                  <li key={index}>
                    {reason.node_id ? (
                      <>
                        <UntrustedText value={reason.node_id} code />{' '}
                      </>
                    ) : null}
                    <UntrustedText value={reason.code} code />
                    {reason.pointer ? (
                      <>
                        {' '}
                        <UntrustedText value={reason.pointer} code />
                      </>
                    ) : null}
                  </li>
                ))}
              </ul>
            )}
            {!settled && <TypedConfirm name={set.name} value={typed} onChange={setTyped} reasonId={TYPED_REASON} />}
          </>
        )}
        {needStepUp && !settled && (
          <>
            <StepUpPanel />
            <p id={stepUpReasonId} className={styles.muted}>
              {s.needsStepUp}
            </p>
          </>
        )}
        <p role="status" aria-live="polite">
          {status}
        </p>
        {outcome && <OutcomeProblem outcome={outcome} text={refusedText} />}
      </OperationDialog>
    </>
  );
}
