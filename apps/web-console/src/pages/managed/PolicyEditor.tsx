import { useEffect, useId, useRef, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { OutcomeProblem } from '../../managed/OperationDialog';
import { savePolicy, type Outcome } from '../../managed/opsFlow';
import { parseLimit, parseSoak } from '../../managed/policyInput';
import { allowed } from '../../managed/roles';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { stepUpFresh } from '../../managed/stepUp';
import type { RolloutPolicy } from '../../managed/types';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import { humanDuration } from './format';

const t = opsStrings.policy;

/**
 * TO BE MOVED to `opsStrings.policy` in `i18n/managedOps.ts` (that file belongs to another change in progress).
 * `needsStepUp` is the reason Save gives while the sign-in again panel is shown; it follows the wording of the other dialogs.
 */
const local = {
  needsStepUp: 'Save stays disabled until you have signed in again.',
};

type Failed = Exclude<Outcome<RolloutPolicy>, { kind: 'done' }>;
type Values = { soak: number; limit: number | null };

/**
 * The edit control of the Policy tab. Admin only (disabled with the reason for the others). This part stays mounted, so what
 * is being sent, what came back and the sentence that says what happened survive the page reading the policy again; the form
 * is keyed by the policy version, so a policy someone else saved replaces the entries instead of being saved over by accident.
 */
export function PolicyEditor({ policy, onChanged }: { policy: RolloutPolicy; onChanged: () => void }) {
  const { session, set } = useManagedSet();
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState<{ text: string; n: number } | null>(null);
  const [needStepUp, setNeedStepUp] = useState(false);
  const [sending, setSending] = useState<'no' | 'sending' | 'checking'>('no');
  const [failed, setFailed] = useState<Failed | null>(null);
  const noteRef = useRef<HTMLParagraphElement>(null);
  const editRef = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef(false);
  const sendingRef = useRef(false);
  const say = (text: string) => setNote((previous) => ({ text, n: (previous?.n ?? 0) + 1 }));

  // The form that held the focus is gone after a save: the focus goes to the sentence that says what happened.
  useEffect(() => {
    if (note) noteRef.current?.focus();
  }, [note]);

  // After Cancel the form is gone: the focus goes back to the button that opened it.
  useEffect(() => {
    if (!open && returnFocus.current) {
      returnFocus.current = false;
      editRef.current?.focus();
    }
  }, [open]);

  if (!allowed(session.role, 'editPolicy')) {
    return <DisabledWithReason reason={managedStrings.roles.requires('admin', session.role ?? 'none')}>{t.edit}</DisabledWithReason>;
  }

  const close = () => {
    setOpen(false);
    setFailed(null);
    setNeedStepUp(false);
  };

  const save = async ({ soak, limit }: Values) => {
    if (sendingRef.current) return;
    if (!stepUpFresh(session.stepUpUntil, Date.now())) {
      setNeedStepUp(true);
      return;
    }
    sendingRef.current = true;
    setFailed(null);
    setSending('sending');
    const outcome = await savePolicy(
      {
        api: session.api,
        csrfToken: session.csrfToken,
        wait: (ms) => {
          setSending('checking');
          return new Promise((resolve) => setTimeout(resolve, ms));
        },
      },
      { setId: set.id, version: policy.version, canarySoakSeconds: soak, maxStaleSeconds: limit, subject: session.subject },
    );
    setSending('no');
    sendingRef.current = false;
    if (outcome.kind === 'done') {
      say(outcome.recovered ? t.otherSame : t.saved);
      close();
      onChanged();
    } else if (outcome.kind === 'refused' && outcome.next === 'step_up') {
      setNeedStepUp(true);
    } else if ((outcome.kind === 'refused' && outcome.next === 'read_again') || outcome.kind === 'changed_by_other') {
      // Read the policy again: the form then holds the values somebody else saved.
      say(t.changedElsewhere);
      onChanged();
    } else {
      setFailed(outcome);
    }
  };

  return (
    <div className={styles.stack}>
      {note && (
        <p ref={noteRef} tabIndex={-1} role="status" className={styles.notice}>
          {note.text}
        </p>
      )}
      {!open ? (
        <Button ref={editRef} variant="secondary" onPress={() => setOpen(true)}>
          {t.edit}
        </Button>
      ) : (
        <PolicyForm key={policy.version} policy={policy} sending={sending} failed={failed} needStepUp={needStepUp} onSave={(values) => void save(values)}
          onClose={() => {
            returnFocus.current = true;
            close();
          }}
        />
      )}
    </div>
  );
}

function PolicyForm({
  policy,
  sending,
  failed,
  needStepUp,
  onSave,
  onClose,
}: {
  policy: RolloutPolicy;
  sending: 'no' | 'sending' | 'checking';
  failed: Failed | null;
  needStepUp: boolean;
  onSave: (values: Values) => void;
  onClose: () => void;
}) {
  const ids = useId();
  const soakId = `${ids}-soak`;
  const soakHelpId = `${ids}-soak-help`;
  const limitId = `${ids}-limit`;
  const limitHelpId = `${ids}-limit-help`;
  const unchangedId = `${ids}-unchanged`;
  const stepUpReasonId = `${ids}-stepup`;
  const statusId = `${ids}-status`;
  const [soak, setSoak] = useState(String(policy.canary_soak_seconds));
  const [limited, setLimited] = useState(policy.max_stale_seconds !== null);
  const [limit, setLimit] = useState(policy.max_stale_seconds === null ? '' : String(policy.max_stale_seconds));

  const soakValue = parseSoak(soak);
  const limitValue = limited ? parseLimit(limit) : null;
  const valid = soakValue !== null && (!limited || limitValue !== null);
  const same = valid && soakValue === policy.canary_soak_seconds && limitValue === policy.max_stale_seconds;
  const busy = sending !== 'no';
  const status = sending === 'sending' ? t.saving : sending === 'checking' ? opsStrings.common.checking : '';
  // What Save points at while it is disabled: the text that says why.
  const reasonIds = [
    busy ? statusId : null,
    soakValue === null ? soakHelpId : null,
    limited && limitValue === null ? limitHelpId : null,
    same ? unchangedId : null,
    needStepUp ? stepUpReasonId : null,
  ].filter((id): id is string => id !== null);
  const saveDisabled = !valid || same || busy || needStepUp;

  return (
    <form
      className={styles.stack}
      aria-label={t.title}
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        if (!saveDisabled && soakValue !== null) onSave({ soak: soakValue, limit: limitValue });
      }}
    >
      <div className={styles.stack}>
        <label htmlFor={soakId}>{t.soak}</label>
        <input
          id={soakId}
          type="text"
          inputMode="numeric"
          autoComplete="off"
          autoFocus
          value={soak}
          readOnly={busy}
          aria-invalid={soakValue === null}
          aria-describedby={soakHelpId}
          onChange={(event) => setSoak(event.target.value)}
        />
        <div id={soakHelpId} className={styles.muted}>
          <p>{t.soakHelp}</p>
          {soakValue === null ? <p role="alert">{t.soakInvalid}</p> : <p>{humanDuration(soakValue)}</p>}
        </div>
      </div>
      <fieldset className={styles.stack}>
        <legend>{t.stale}</legend>
        <label>
          <input type="radio" name={`${ids}-stale`} checked={!limited} disabled={busy} onChange={() => setLimited(false)} /> {t.noLimit}
        </label>
        <label>
          <input type="radio" name={`${ids}-stale`} checked={limited} disabled={busy} onChange={() => setLimited(true)} /> {t.limit}
        </label>
        <label htmlFor={limitId} className="visually-hidden">
          {t.limit}
        </label>
        <input
          id={limitId}
          type="text"
          inputMode="numeric"
          autoComplete="off"
          value={limit}
          disabled={!limited}
          readOnly={busy}
          aria-invalid={limited && limitValue === null}
          aria-describedby={limitHelpId}
          onChange={(event) => setLimit(event.target.value)}
        />
        <div id={limitHelpId} className={styles.muted}>
          <p>{t.limitHelp}</p>
          {limited && (limitValue === null ? <p role="alert">{t.limitInvalid}</p> : <p>{humanDuration(limitValue)}</p>)}
        </div>
      </fieldset>
      <p className={styles.muted}>{t.takesEffect}</p>
      {same && (
        <p id={unchangedId} className={styles.muted}>
          {t.unchanged}
        </p>
      )}
      {needStepUp && (
        <>
          <StepUpPanel />
          <p id={stepUpReasonId} className={styles.muted}>
            {local.needsStepUp}
          </p>
        </>
      )}
      <p id={statusId} role="status" aria-live="polite">
        {status}
      </p>
      {failed && (
        <>
          <OutcomeProblem outcome={failed} />
          {failed.kind === 'refused' && failed.errors.length > 0 && (
            <ul>
              {failed.errors.map((error, index) => (
                <li key={index}>
                  <UntrustedText value={error.pointer} code /> <UntrustedText value={error.message} />
                </li>
              ))}
            </ul>
          )}
        </>
      )}
      <div className={styles.row}>
        <Button variant="primary" type="submit" isDisabled={saveDisabled} aria-describedby={reasonIds.length > 0 ? reasonIds.join(' ') : undefined}>
          {t.save}
        </Button>
        {busy ? (
          <DisabledWithReason reason={opsStrings.common.cannotCancel}>{opsStrings.common.cancel}</DisabledWithReason>
        ) : (
          <Button variant="secondary" onPress={onClose}>
            {opsStrings.common.cancel}
          </Button>
        )}
      </div>
    </form>
  );
}
