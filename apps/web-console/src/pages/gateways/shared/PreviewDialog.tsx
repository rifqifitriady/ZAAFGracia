import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { strings } from '../../../i18n/strings';
import { Button } from '../../../ui/Button';
import styles from '../../../ui/ConfirmDialog.module.css';

const t = strings.gatewaysMenu.common;

/** What a mutating control of a sample page opens: it says plainly that nothing happened. */
export function PreviewDialog({ isOpen, action, onClose }: { isOpen: boolean; action: string; onClose: () => void }) {
  return (
    <ModalOverlay isOpen={isOpen} isDismissable onOpenChange={(open) => !open && onClose()} className={styles.overlay}>
      <Modal className={styles.modal}>
        <Dialog className={styles.dialog}>
          <Heading slot="title" className={styles.title}>
            {t.previewTitle}
          </Heading>
          <p className={styles.body}>{t.previewBody(action)}</p>
          <div className={styles.actions}>
            <Button variant="primary" onPress={onClose} autoFocus>
              {t.close}
            </Button>
          </div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}
