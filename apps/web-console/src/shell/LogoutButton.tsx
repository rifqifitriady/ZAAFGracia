import { LogOut } from 'lucide-react';
import { useState } from 'react';
import { Button as AriaButton } from 'react-aria-components';
import { strings } from '../i18n/strings';
import { useLocalSync } from '../local/LocalSync';
import { useLocalSession } from '../local/session';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { useUnsavedForms } from '../ui/unsavedForms';

/**
 * Local mode only. Saves waiting edits first; if they cannot be saved (conflict, error) or a form is
 * still open with edits, asks before throwing them away.
 */
export function LogoutButton({ className, iconClassName }: { className?: string; iconClassName?: string }) {
  const session = useLocalSession();
  const local = useLocalSync();
  const forms = useUnsavedForms();
  const [loggingOut, setLoggingOut] = useState(false);
  const [confirmLogout, setConfirmLogout] = useState(false);
  if (!session) return null;

  const logout = async () => {
    setLoggingOut(true);
    const saved = !local || local.saveStatus === 'saved' || (await local.flush()) !== null;
    setLoggingOut(false);
    if (saved && !forms?.any()) session.logout();
    else setConfirmLogout(true);
  };

  return (
    <>
      <AriaButton className={className} isDisabled={loggingOut} onPress={() => void logout()}>
        <LogOut aria-hidden="true" className={iconClassName} />
        <span>{strings.local.logout}</span>
      </AriaButton>
      <ConfirmDialog
        isOpen={confirmLogout}
        title={strings.local.logoutConfirmTitle}
        body={strings.local.logoutConfirmBody}
        confirmLabel={strings.local.logoutConfirm}
        cancelLabel={strings.local.logoutCancel}
        tone="danger"
        onCancel={() => setConfirmLogout(false)}
        onConfirm={() => {
          setConfirmLogout(false);
          session.logout();
        }}
      />
    </>
  );
}
