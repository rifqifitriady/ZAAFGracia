import type { ReactNode } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { strings } from '../../../i18n/strings';
import { Button } from '../../../ui/Button';
import styles from '../../../ui/ConfirmDialog.module.css';

/** A read-only dialog (details of a row). It has a title, content and a Close button, and changes nothing. */
export function InfoDialog({ isOpen, title, onClose, children }: { isOpen: boolean; title: string; onClose: () => void; children: ReactNode }) {
  return (
    <ModalOverlay isOpen={isOpen} isDismissable onOpenChange={(open) => !open && onClose()} className={styles.overlay}>
      <Modal className={styles.modal}>
        <Dialog className={styles.dialog}>
          <Heading slot="title" className={styles.title}>
            {title}
          </Heading>
          {children}
          <div className={styles.actions}>
            <Button variant="primary" onPress={onClose} autoFocus>
              {strings.gatewaysMenu.common.close}
            </Button>
          </div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}
