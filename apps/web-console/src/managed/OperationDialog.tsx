import type { ReactNode } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import dialog from '../ui/ConfirmDialog.module.css';
import { DisabledWithReason } from './DisabledWithReason';
import type { Outcome } from './opsFlow';
import styles from './Managed.module.css';
import { ProblemCardBody } from './ui';

/** The frame of a dangerous operation: an alert dialog that cannot be dismissed while something is being sent. */
export function OperationDialog({ isOpen, title, busy, onClose, children, actions }: { isOpen: boolean; title: string; busy: boolean; onClose: () => void; children: ReactNode; actions: ReactNode }) {
  return (
    <ModalOverlay isOpen={isOpen} isDismissable={!busy} isKeyboardDismissDisabled={busy} onOpenChange={(next) => !next && !busy && onClose()} className={dialog.overlay}>
      <Modal className={dialog.modal}>
        <Dialog role="alertdialog" className={dialog.dialog}>
          <Heading slot="title" className={dialog.title}>
            {title}
          </Heading>
          <div className={styles.stack}>{children}</div>
          <div className={dialog.actions}>{actions}</div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}

/** Cancel gets the focus when the dialog opens (destructive dialogs focus Cancel first). While sending it cannot be pressed, and says why. */
export function CancelButton({ busy, onPress, label = opsStrings.common.cancel }: { busy: boolean; onPress: () => void; label?: string }) {
  return busy ? (
    <DisabledWithReason variant="secondary" reason={opsStrings.common.cannotCancel}>
      {label}
    </DisabledWithReason>
  ) : (
    <Button variant="secondary" onPress={onPress} autoFocus>
      {label}
    </Button>
  );
}

/**
 * What a settled outcome that is not a success looks like. `text` replaces the sentence the code would give. A request that was
 * turned away before it did anything also says how long the control plane asked to wait.
 */
export function OutcomeProblem({ outcome, text }: { outcome: Exclude<Outcome<unknown>, { kind: 'done' }>; text?: string }) {
  const calm = outcome.kind === 'not_applied' || outcome.kind === 'not_done';
  return (
    <div role="alert" className={calm ? styles.notice : styles.problem}>
      <ProblemCardBody problem={text === undefined ? outcome.problem : { ...outcome.problem, text }} />
      {outcome.kind === 'not_done' && outcome.problem.retryAfter !== null && outcome.problem.retryAfter > 0 && <p>{opsStrings.common.retryAfter(outcome.problem.retryAfter)}</p>}
    </div>
  );
}
