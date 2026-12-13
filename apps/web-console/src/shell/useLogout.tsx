import { useState } from 'react';
import { strings } from '../i18n/strings';
import { useLocalSync } from '../local/LocalSync';
import { useLocalSession } from '../local/session';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { useUnsavedForms } from '../ui/unsavedForms';

/**
 * Local mode logout. Saves waiting edits first; if they cannot be saved (conflict, error) or a form
 * is still open with edits, asks before throwing them away. Render `dialog` once.
 */
export function useLogout() {
  const session = useLocalSession();
  const local = useLocalSync();
  const forms = useUnsavedForms();
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);

  const logout = async () => {
    if (!session) return;
    setBusy(true);
    const saved = !local || local.saveStatus === 'saved' || (await local.flush()) !== null;
    setBusy(false);
    if (saved && !forms?.any()) session.logout();
    else setConfirming(true);
  };

  const dialog = (
    <ConfirmDialog
      isOpen={confirming}
      title={strings.local.logoutConfirmTitle}
      body={strings.local.logoutConfirmBody}
      confirmLabel={strings.local.logoutConfirm}
      cancelLabel={strings.local.logoutCancel}
      tone="danger"
      onCancel={() => setConfirming(false)}
      onConfirm={() => {
        setConfirming(false);
        session?.logout();
      }}
    />
  );
  return { logout, busy, dialog };
}
