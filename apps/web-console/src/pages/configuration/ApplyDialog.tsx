import { useEffect, useId, useRef, useState } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { ApiError, endsSession } from '../../api/client';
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
  const lockout = useLockout();
  const passwordRef = useRef<HTMLInputElement>(null);
  const checkAgainRef = useRef<HTMLButtonElement>(null);
  const alive = useRef(true);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const id = useId();

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      clearTimeout(timer.current);
    };
  }, []);

  useEffect(() => {
    if (passwordAsks > 0) passwordRef.current?.focus();
  }, [passwordAsks]);

  useEffect(() => {
    if (phase === 'unresolved') checkAgainRef.current?.focus();
  }, [phase]);

  const pointers = [...new Set([...restartPointers, ...serverRestart])];
  const needsRestart = pointers.length > 0;
  const busy = phase === 'running' || phase === 'checking' || phase === 'done';

  const finish = (result: ApplyResult) => {
    if (!alive.current) return;
    setPhase('done');
    onDone(result);
  };

  /** Polls the stored result: 2 s apart, for up to 60 s (§6). */
  const check = async (cause: 'no_answer' | 'in_progress') => {
    setPhase('checking');
    setMessage(null);
    for (let waited = 0; ; waited += RESULT_POLL_MS) {
      if (!alive.current) return;
      try {
        finish(await recover(operationId));
        return;
      } catch (error) {
        if (!alive.current || endsSession(error)) return;
        if (error instanceof ApiError && error.status === 404) {
          // Not known: never received, or refused before anything was written. With a 409 on our
          // retry, the running operation is someone else's.
          setPhase('idle');
          setMessage(cause === 'in_progress' ? (t.errors.apply_in_progress ?? o.stillRunning) : o.noRecord);
          return;
        }
        // 409 apply_in_progress: still running (§2). No answer or a 5xx: the console is not back yet.
      }
      if (waited >= RESULT_POLL_LIMIT_MS) break;
      await new Promise<void>((resolve) => {
        timer.current = setTimeout(resolve, RESULT_POLL_MS);
      });
    }
    if (alive.current) setPhase('unresolved');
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
    }
    setPasswordInvalid(isCode(error, 'reauth_failed'));
  };

  const confirm = async () => {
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
      result = await run(operationId, options);
    } catch (error) {
      if (!alive.current || endsSession(error)) return;
      if (outcomeUnknown(error)) {
        setUncertain(true);
        await check('no_answer');
        return;
      }
      // After a lost answer our own first attempt may still be running (§2); look before saying "busy".
      if (uncertain && isCode(error, 'apply_in_progress')) {
        await check('in_progress');
        return;
      }
      refused(error);
      return;
    }
    finish(result);
  };

  const close = () => {
    if (busy) return;
    if (phase === 'unresolved' && onUnresolved) onUnresolved(operationId);
    else onCancel();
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
                  disabled={busy}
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
                disabled={busy}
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
          <p role="alert" id={errorId} className={view.error}>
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
          {uncertain && !busy && <p className={`${f.help} ${view.dialogSection}`}>{o.retrySafe}</p>}
          <div className={dialog.actions}>
            <Button variant="secondary" onPress={close} isDisabled={busy} autoFocus>
              {phase === 'unresolved' ? o.close : t.cancel}
            </Button>
            {phase === 'unresolved' && (
              <Button ref={checkAgainRef} variant="secondary" onPress={() => void check('no_answer')}>
                {o.checkAgain}
              </Button>
            )}
            <Button
              variant="primary"
              onPress={() => void confirm()}
              isDisabled={busy || lockout.locked || (needsRestart && !writeOnly) || (askPassword && password === '')}
            >
              {confirmLabel}
            </Button>
          </div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}
