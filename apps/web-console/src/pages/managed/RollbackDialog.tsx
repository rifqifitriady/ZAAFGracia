import { useId, useRef, useState } from 'react';
import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import { OperationDialog, CancelButton, OutcomeProblem } from '../../managed/OperationDialog';
import { rollBack, type Outcome } from '../../managed/opsFlow';
import { revisionsTabPath } from '../../managed/managedPaths';
import { describeProblem } from '../../managed/managedErrors';
import { pointerDiff } from '../../managed/pointerDiff';
import { allowed } from '../../managed/roles';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { stepUpFresh } from '../../managed/stepUp';
import { useRecheckWait } from '../../managed/useRecheckWait';
import type { Revision } from '../../managed/types';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import { ProblemCardBody } from '../../managed/ui';
import { Button } from '../../ui/Button';
import styles from '../../managed/Managed.module.css';
import { RollbackResultCard, type RollbackShown } from './RollbackResultCard';

const t = opsStrings.rollback;

interface Loaded {
  target: Revision;
  current: Revision;
  /** The version of the saved draft, or null when it could not be read. */
  draftVersion: number | null;
}

type Failed = Exclude<Outcome<unknown>, { kind: 'done' }>;
type Phase =
  | { name: 'reading' }
  | { name: 'unreadable'; error: unknown }
  | { name: 'ready' }
  | { name: 'sending' }
  | { name: 'checking' }
  | { name: 'failed'; outcome: Failed }
  | { name: 'done'; result: RollbackShown; recovered: boolean; resetDraft: boolean };

const counts = (changes: { op: string }[]) => ({
  add: changes.filter((c) => c.op === 'add').length,
  remove: changes.filter((c) => c.op === 'remove').length,
  replace: changes.filter((c) => c.op === 'replace').length,
});

/**
 * "Roll back to this revision" (admin, step-up). The dialog reads the revision, the newest revision and the draft when it
 * opens, says what will happen, and sends one request when the person confirms. Nothing here retries.
 */
export function RollbackAction({ generation, onRolledBack }: { generation: number; onRolledBack: () => void }) {
  const { session, set } = useManagedSet();
  const [open, setOpen] = useState(false);
  const [phase, setPhase] = useState<Phase>({ name: 'reading' });
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [reset, setReset] = useState(false);
  const [needStepUp, setNeedStepUp] = useState(false);
  // A read that was cancelled (the dialog closed, or opened again) must not fill in a dialog that moved on.
  const attempt = useRef(0);
  const stepUpReasonId = useId();
  const recheck = useRecheckWait();
  // One request at a time, even for two presses in the same tick (the button is only disabled on the next render).
  const sending = useRef(false);
  const label = cleanShort(String(generation), 20);
  const busy = phase.name === 'sending' || phase.name === 'checking';

  const read = async (mine: number) => {
    try {
      const newest = (await session.api.listRevisions(set.id, { limit: 1 })).items[0];
      if (!newest) throw new Error('no revision');
      const target = await session.api.getRevision(set.id, generation);
      const current = newest.generation === generation ? target : await session.api.getRevision(set.id, newest.generation);
      const draft = await session.api.getDraft(set.id).catch(() => null);
      if (attempt.current !== mine) return;
      setLoaded({ target, current, draftVersion: draft && typeof draft.version === 'number' ? draft.version : null });
      setPhase({ name: 'ready' });
    } catch (error) {
      if (attempt.current === mine) setPhase({ name: 'unreadable', error });
    }
  };

  const show = () => {
    const mine = ++attempt.current;
    setLoaded(null);
    setReset(false);
    setPhase({ name: 'reading' });
    setNeedStepUp(!stepUpFresh(session.stepUpUntil, Date.now()));
    setOpen(true);
    void read(mine);
  };
  const close = () => {
    attempt.current += 1;
    setOpen(false);
  };

  const send = async () => {
    if (!loaded || sending.current) return;
    sending.current = true;
    const resetDraft = reset && loaded.draftVersion !== null;
    setPhase({ name: 'sending' });
    let outcome: Awaited<ReturnType<typeof rollBack>>;
    try {
      outcome = await rollBack(
        {
          api: session.api,
          csrfToken: session.csrfToken,
          wait: (ms) => {
            setPhase({ name: 'checking' });
            return recheck(ms);
          },
        },
        {
          setId: set.id,
          targetGeneration: generation,
          currentGeneration: loaded.current.generation,
          contentSha256: loaded.target.content_sha256,
          draftVersion: resetDraft ? loaded.draftVersion : null,
          subject: session.subject,
        },
      );
    } finally {
      sending.current = false;
    }
    if (outcome.kind === 'done') {
      setPhase({ name: 'done', result: outcome.value, recovered: outcome.recovered, resetDraft });
      onRolledBack();
      return;
    }
    if (outcome.kind === 'refused' && outcome.next === 'step_up') {
      setNeedStepUp(true);
      setPhase({ name: 'ready' });
      return;
    }
    setPhase({ name: 'failed', outcome });
  };

  const next = loaded ? loaded.current.generation + 1 : null;
  const changes = loaded ? counts(pointerDiff(loaded.current.document, loaded.target.document)) : null;
  const sameContent = loaded !== null && loaded.current.content_sha256 === loaded.target.content_sha256;
  const failed = phase.name === 'failed' ? phase.outcome : null;
  const status = phase.name === 'reading' ? t.reading : phase.name === 'sending' ? t.sending : phase.name === 'checking' ? opsStrings.common.checking : '';
  const failedText =
    failed?.kind === 'refused'
      ? failed.problem.code === 'no_changes'
        ? t.noChanges
        : failed.problem.code === 'revision_invalid'
          ? t.invalidTitle
          : failed.problem.code === 'generation_conflict'
            ? t.moved
            : failed.problem.code === 'version_conflict'
              ? t.draftChanged
              : undefined
      : failed?.kind === 'not_done'
        ? t.retryable
        : undefined;
  const ready = phase.name === 'ready' && loaded !== null;
  const done = phase.name === 'done' ? phase : null;

  return (
    <>
      <Button variant="secondary" aria-label={t.buttonOf(label)} onPress={show}>
        {t.button}
      </Button>
      <OperationDialog
        isOpen={open}
        title={t.title(label)}
        busy={busy}
        onClose={close}
        actions={
          <>
            {failed && (failed.kind === 'not_done') && (
              <Button variant="primary" onPress={() => setPhase({ name: 'ready' })}>
                {opsStrings.common.tryAgain}
              </Button>
            )}
            {phase.name === 'unreadable' && (
              <Button variant="primary" onPress={show}>
                {opsStrings.common.tryAgain}
              </Button>
            )}
            <CancelButton busy={busy} onPress={close} label={done || failed || phase.name === 'unreadable' ? opsStrings.common.close : opsStrings.common.cancel} />
            {ready && (
              <Button variant="danger" isDisabled={needStepUp} aria-describedby={needStepUp ? stepUpReasonId : undefined} onPress={() => void send()}>
                {t.confirm}
              </Button>
            )}
          </>
        }
      >
        {phase.name === 'unreadable' && (
          <div role="alert" className={styles.problem}>
            <p>{t.unreadable}</p>
            <ProblemCardBody problem={describeProblem(phase.error)} />
          </div>
        )}
        {(ready || busy || failed) && loaded && next !== null && changes && (
          <>
            {failed?.kind !== 'refused' && (
              <>
                <p>{t.publishes(String(next), label)}</p>
                <p>{t.noCanary}</p>
                <p>{t.revalidated}</p>
              </>
            )}
            <h3>{t.diffTitle}</h3>
            <p>{sameContent ? t.sameContent : t.diff(changes.add, changes.remove, changes.replace)}</p>
            <div>
              <input
                id={`reset-${generation}`}
                type="checkbox"
                checked={reset && loaded.draftVersion !== null}
                disabled={loaded.draftVersion === null || busy}
                onChange={(event) => setReset(event.target.checked)}
                aria-describedby={`reset-help-${generation}`}
              />{' '}
              <label htmlFor={`reset-${generation}`}>{t.resetDraft}</label>
              <p id={`reset-help-${generation}`} className={styles.muted}>
                {loaded.draftVersion === null ? t.draftUnreadable : reset ? t.resetDraftOverwrites : t.resetDraftHelp}
              </p>
            </div>
            {needStepUp && (
              <>
                <StepUpPanel />
                <p id={stepUpReasonId} className={styles.muted}>
                  {t.needsStepUp}
                </p>
              </>
            )}
          </>
        )}
        <p role="status" aria-live="polite">
          {status}
        </p>
        {failed && (
          <>
            <OutcomeProblem outcome={failed} text={failedText} />
            {failed.kind === 'refused' && failed.problem.code === 'revision_invalid' && failed.errors.length > 0 && (
              <ul>
                {failed.errors.map((error, index) => (
                  <li key={index}>
                    <UntrustedText value={error.pointer} code /> <UntrustedText value={error.code} code /> <UntrustedText value={error.message} />
                  </li>
                ))}
              </ul>
            )}
            {(failed.kind === 'cannot_tell' || failed.kind === 'not_applied') && (
              <Link to={revisionsTabPath} onClick={close}>
                {t.openRevisions}
              </Link>
            )}
          </>
        )}
        {done && <RollbackResultCard result={done.result} recovered={done.recovered} resetDraft={done.resetDraft} onOpenRevisions={close} />}
      </OperationDialog>
    </>
  );
}

/** The trigger for a role that cannot roll back: shown, disabled, with the reason (spec §7). */
export function RollbackUnavailable({ role }: { role: string | null }) {
  return <DisabledWithReason reason={managedStrings.roles.requires('admin', role ?? 'none')}>{t.button}</DisabledWithReason>;
}

export const canRollBack = (role: Parameters<typeof allowed>[0]) => allowed(role, 'rollback');
