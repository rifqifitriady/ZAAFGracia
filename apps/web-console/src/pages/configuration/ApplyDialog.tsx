import { useEffect, useEffectEvent, useId, useRef, useState } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { APPLY_REQUEST_TIMEOUT_MS, ApiError, endsSession, RUNTIME_REQUEST_TIMEOUT_MS, TimedOut } from '../../api/client';
import type { ApplyOptions, ApplyResult, Problem } from '../../api/types';
import { strings } from '../../i18n/strings';
import { needsPassword } from '../../local/applyErrors';
import { lockSeconds } from '../../local/authErrors';
import { useLockout } from '../../local/useLockout';
import { Button } from '../../ui/Button';
import dialog from '../../ui/ConfirmDialog.module.css';
import view from '../../ui/DataView.module.css';
import f from '../../ui/forms.module.css';
import {
  RESULT_POLL_LIMIT_MS,
  RESULT_POLL_MS,
  isCode,
  newOperationId,
  outcomeUnknown,
  refusalErrors,
  refusalMessage,
  restartRefusalPointers,
} from './applyOutcome';
import { ProblemLine } from './ApplyResultCard';

const t = strings.apply;
const o = strings.applyOutcome;

export interface ApplyDialogProps {
  isOpen: boolean;
  /** Rollback changes the 412 copy and the progress label. */
  kind?: 'apply' | 'rollback';
  title: string;
  body: string;
  confirmLabel: string;
  /** Pointers of changes that need a gateway restart; non-empty shows the "write only" choice. */
  restartPointers: string[];
  /** Runs the operation. `operationId` stays the same for every attempt from this dialog. */
  run: (operationId: string, options: ApplyOptions) => Promise<ApplyResult>;
  /** Looks up the stored result by operation id (GET /apply/{operation_id}). */
  recover: (operationId: string) => Promise<ApplyResult>;
  onDone: (result: ApplyResult) => void;
  onCancel: () => void;
  /** Closed while the outcome is still unknown; the page keeps saying so. Falls back to onCancel. */
  onUnresolved?: (operationId: string) => void;
}

/**
 * running: the POST is out. checking: its answer was lost, so the stored result is polled (§6).
 * unresolved: 60 s of polling gave no result. done: a result went to onDone.
 */
type Phase = 'idle' | 'running' | 'checking' | 'unresolved' | 'done';

/** Why the stored result is being looked up: the answer was lost, or our retry got a 409. */
type Cause = { kind: 'no_answer'; trigger: unknown } | { kind: 'in_progress' };

/**
 * Confirm, then run Apply or Rollback. Every attempt from one dialog reuses one operation id, so a
 * retry is never applied twice (§1). The password field appears when the server asks for re-auth
 * (403) and keeps focus; a lockout (429) shows the wait (§3). A lost answer is never reported as a
 * failure: the dialog polls the stored result (§6), treating 409 as still running (§2).
 */
export function ApplyDialog({
  isOpen,
  kind = 'apply',
  title,
  body,
  confirmLabel,
  restartPointers,
  run,
  recover,
  onDone,
  onCancel,
  onUnresolved,
}: ApplyDialogProps) {
  const [operationId] = useState(newOperationId);
  const [phase, setPhase] = useState<Phase>('idle');
  const [askPassword, setAskPassword] = useState(false);
  const [password, setPassword] = useState('');
  const [writeOnly, setWriteOnly] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [problems, setProblems] = useState<Problem[]>([]);
  // Restart pointers the server named in a 409 (for example on Rollback, where no diff is shown first).
  const [serverRestart, setServerRestart] = useState<string[]>([]);
  // True once an attempt may have reached the server without an answer: a later 409 may be our own run.
  const [uncertain, setUncertain] = useState(false);
  // Bumped each time the password is asked for again, so focus moves to the field.
  const [passwordAsks, setPasswordAsks] = useState(0);
  const [passwordInvalid, setPasswordInvalid] = useState(false);
  // Bumped by a refusal that does not ask for the password, so focus moves to the alert line.
  const [refusals, setRefusals] = useState(0);
  const lockout = useLockout();
  const passwordRef = useRef<HTMLInputElement>(null);
  const checkAgainRef = useRef<HTMLButtonElement>(null);
  const alertRef = useRef<HTMLParagraphElement>(null);
  // False while the dialog is hidden or gone. A session that ends sends the console to sign-in, which
  // hides it (React <Activity>) and runs this component's effect cleanups while its state is kept.
  const visible = useRef(true);
  // Each look-up loop holds a number; Close, hiding or a newer loop changes it, and the old loop stops.
  const loop = useRef(0);
  // Each POST holds a number; hiding changes it, so an answer that arrives while the console is hidden
  // is dropped. The look-up that runs when the dialog is shown again reads the stored result instead.
  const attempt = useRef(0);
  // A look-up ended by the session: the dialog looks again once it is shown after sign-in.
  const lookAgainOnShow = useRef(false);
  const timers = useRef(new Set<ReturnType<typeof setTimeout>>());
  const id = useId();

  const stopTimers = () => {
    for (const timer of timers.current) clearTimeout(timer);
    timers.current.clear();
  };

  /**
   * Shown again after sign-in with an operation that was running or being looked up: its answer was
   * dropped while hidden, so the stored result is looked up by the kept operation id (§2, §6).
   */
  const resumeOnShow = useEffectEvent(() => {
    const again = lookAgainOnShow.current;
    lookAgainOnShow.current = false;
    if (again || phase === 'running' || phase === 'checking') void check({ kind: 'no_answer', trigger: null });
  });

  // Runs on mount and every time the console is shown again; the cleanup runs on hide and on unmount.
  useEffect(() => {
    visible.current = true;
    const pending = timers.current;
    resumeOnShow();
    return () => {
      visible.current = false;
      loop.current += 1;
      attempt.current += 1;
      for (const timer of pending) clearTimeout(timer);
      pending.clear();
    };
  }, []);

  /** Resolves after `ms`; the timer is cleared on Close and on unmount. */
  const sleep = (ms: number) =>
    new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        timers.current.delete(timer);
        resolve();
      }, ms);
      timers.current.add(timer);
    });

  /** The promise, or TimedOut after `ms`: a hung request never holds the dialog. */
  const withDeadline = <T,>(promise: Promise<T>, ms: number) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        timers.current.delete(timer!);
        reject(new TimedOut());
      }, ms);
      timers.current.add(timer);
    });
    return Promise.race([promise, deadline]).finally(() => {
      clearTimeout(timer);
      timers.current.delete(timer!);
    });
  };

  useEffect(() => {
    if (passwordAsks > 0) passwordRef.current?.focus();
  }, [passwordAsks]);

  useEffect(() => {
    if (refusals > 0) alertRef.current?.focus();
  }, [refusals]);

  useEffect(() => {
    if (phase === 'unresolved') checkAgainRef.current?.focus();
  }, [phase]);

  const pointers = [...new Set([...restartPointers, ...serverRestart])];
  const needsRestart = pointers.length > 0;
  // The POST may be writing: the dialog stays until it answers (or its deadline passes). Checking
  // can be left at any time: Close stops the look-up and the page keeps the operation id.
  const busy = phase === 'running' || phase === 'done';
  const leaving = phase === 'checking' || phase === 'unresolved';

  const finish = (result: ApplyResult) => {
    if (!visible.current) return;
    setPhase('done');
    onDone(result);
  };

  /**
   * Polls the stored result 2 s apart for up to 60 s by the clock (§6). Each look-up gets the time
   * that is left (at most 10 s), so a hung look-up cannot stretch the window.
   */
  const check = async (cause: Cause) => {
    const mine = ++loop.current;
    const live = () => visible.current && loop.current === mine;
    setPhase('checking');
    setMessage(null);
    const deadline = Date.now() + RESULT_POLL_LIMIT_MS;
    for (;;) {
      if (!live()) return;
      const remaining = Math.max(1, deadline - Date.now());
      try {
        const result = await withDeadline(recover(operationId), Math.min(remaining, RUNTIME_REQUEST_TIMEOUT_MS));
        if (live()) finish(result);
        return;
      } catch (error) {
        if (!live()) return;
        if (endsSession(error)) {
          // The console goes to sign-in and hides; this look-up stops and runs again once it is shown.
          lookAgainOnShow.current = true;
          setPhase('unresolved');
          return;
        }
        if (error instanceof ApiError && error.status === 404) {
          // Not known: never received, or refused before anything was written. With a 409 on our
          // retry, the running operation is someone else's. A problem answer that started the
          // look-up was such a refusal, so its own copy is shown.
          setPhase('idle');
          if (cause.kind === 'in_progress') setMessage(t.errors.apply_in_progress ?? o.stillRunning);
          else if (cause.trigger instanceof ApiError && cause.trigger.code !== 'http_error') setMessage(refusalMessage(cause.trigger, kind));
          else setMessage(o.noRecord);
          return;
        }
        // 409 apply_in_progress: still running (§2). No answer, a timeout or a 5xx: not back yet.
      }
      const left = deadline - Date.now();
      if (left <= 0) break;
      await sleep(Math.min(RESULT_POLL_MS, left));
    }
    if (live()) setPhase('unresolved');
  };

  const refused = (error: unknown) => {
    setPhase('idle');
    const restart = restartRefusalPointers(error);
    if (restart.length > 0) setServerRestart(restart);
    else setProblems(refusalErrors(error));
    setMessage(refusalMessage(error, kind));
    if (needsPassword(error)) {
      setAskPassword(true);
      setPassword('');
      setPasswordAsks((n) => n + 1);
    } else if (isCode(error, 'login_locked')) {
      // §3: the wait is shown, the dialog stays open and Apply stays off until it is over.
      lockout.start(lockSeconds(error));
      setPassword('');
      if (askPassword) setPasswordAsks((n) => n + 1);
      else setRefusals((n) => n + 1);
    } else {
      // The pressed button went disabled while the request ran; focus must not fall to <body>.
      setRefusals((n) => n + 1);
    }
    setPasswordInvalid(isCode(error, 'reauth_failed'));
  };

  const confirm = async () => {
    const mine = ++attempt.current;
    const current = () => visible.current && attempt.current === mine;
    setPhase('running');
    setMessage(null);
    setProblems([]);
    setPasswordInvalid(false);
    const options: ApplyOptions = {
      ...(askPassword ? { password } : {}),
      ...(needsRestart && writeOnly ? { acknowledgeRestart: true } : {}),
    };
    let result: ApplyResult;
    try {
      // The deadline is above the server's worst case; reaching it means the outcome is unknown (§6).
      result = await withDeadline(run(operationId, options), APPLY_REQUEST_TIMEOUT_MS);
    } catch (error) {
      if (endsSession(error)) {
        // 401, or 403 password_change_required: refused before anything ran (§8 order), so the dialog
        // is usable again after sign-in. Unless a look-up already started after the console was shown.
        if (attempt.current === mine || !visible.current) {
          attempt.current += 1;
          setPhase('idle');
        }
        return;
      }
      if (!current()) return;
      if (outcomeUnknown(error)) {
        setUncertain(true);
        await check({ kind: 'no_answer', trigger: error });
        return;
      }
      // After a lost answer our own first attempt may still be running (§2); look before saying "busy".
      if (uncertain && isCode(error, 'apply_in_progress')) {
        await check({ kind: 'in_progress' });
        return;
      }
      refused(error);
      return;
    }
    if (current()) finish(result);
  };

  const close = () => {
    if (busy) return;
    if (leaving) {
      // Stop looking; the page shows "Outcome unknown" with this operation id and Check again.
      loop.current += 1;
      stopTimers();
      if (onUnresolved) onUnresolved(operationId);
      else onCancel();
      return;
    }
    onCancel();
  };

  const progress =
    phase === 'running'
      ? `${kind === 'rollback' ? o.rollbackProgress : t.progress}: ${t.steps.join(' → ')}`
      : phase === 'checking'
        ? o.checking
        : '';
  const alert = phase === 'unresolved' ? `${o.unresolved}. ${o.unresolvedDetail}` : message;
  const bodyId = `${id}-body`;
  const errorId = `${id}-error`;

  return (
    <ModalOverlay
      isOpen={isOpen}
      isDismissable={!busy}
      isKeyboardDismissDisabled={busy}
      onOpenChange={(open) => !open && close()}
      className={dialog.overlay}
    >
      <Modal className={dialog.modal}>
        <Dialog role="alertdialog" className={dialog.dialog} aria-describedby={alert ? `${bodyId} ${errorId}` : bodyId}>
          <Heading slot="title" className={dialog.title}>
            {title}
          </Heading>
          <p id={bodyId} className={dialog.body}>
            {body}
          </p>
          {needsRestart && (
            <div className={`${f.note} ${view.dialogSection}`}>
              <p>{t.restartNotice}</p>
              <ul className={view.list}>
                {pointers.map((pointer) => (
                  <li key={pointer}>
                    <code>{pointer}</code>
                  </li>
                ))}
              </ul>
              <label className={f.checkbox}>
                <input
                  type="checkbox"
                  checked={writeOnly}
                  disabled={busy || phase === 'checking'}
                  onChange={(e) => setWriteOnly(e.target.checked)}
                />
                {t.writeOnly}
              </label>
              <p className={f.help}>{t.writeOnlyHint}</p>
            </div>
          )}
          {askPassword && (
            <div className={`${f.field} ${view.dialogSection}`}>
              <label className={f.label} htmlFor={`${id}-password`}>
                {t.password}
              </label>
              <input
                ref={passwordRef}
                id={`${id}-password`}
                className={f.input}
                type="password"
                autoComplete="current-password"
                maxLength={1024}
                value={password}
                disabled={busy || phase === 'checking'}
                aria-invalid={passwordInvalid || undefined}
                aria-describedby={`${id}-password-hint`}
                onChange={(e) => setPassword(e.target.value)}
              />
              <p id={`${id}-password-hint`} className={f.help}>
                {t.passwordHint}
              </p>
            </div>
          )}
          {/* One polite line for progress; the outcome or refusal is the alert below. */}
          <p role="status" aria-live="polite" className={view.progress}>
            {progress}
          </p>
          <p ref={alertRef} role="alert" id={errorId} tabIndex={-1} className={view.error}>
            {alert ?? ''}
          </p>
          {problems.length > 0 && (
            <div className={view.dialogSection}>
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
          {uncertain && !busy && phase !== 'checking' && <p className={`${f.help} ${view.dialogSection}`}>{o.retrySafe}</p>}
          <div className={dialog.actions}>
            <Button variant="secondary" onPress={close} isDisabled={busy} autoFocus>
              {leaving ? o.close : t.cancel}
            </Button>
            {phase === 'unresolved' && (
              <Button ref={checkAgainRef} variant="secondary" onPress={() => void check({ kind: 'no_answer', trigger: null })}>
                {o.checkAgain}
              </Button>
            )}
            <Button
              variant="primary"
              onPress={() => void confirm()}
              isDisabled={
                busy || phase === 'checking' || lockout.locked || (needsRestart && !writeOnly) || (askPassword && password === '')
              }
            >
              {confirmLabel}
            </Button>
          </div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}
