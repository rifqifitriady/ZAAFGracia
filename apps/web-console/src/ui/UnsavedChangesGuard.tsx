import { useEffect } from 'react';
import { useBlocker } from 'react-router';
import { strings } from '../i18n/strings';
import { ConfirmDialog } from './ConfirmDialog';

/**
 * Blocks in-app navigation (and warns on tab close) while a form has unsaved edits.
 * Requires a data router (createBrowserRouter / createMemoryRouter).
 */
export function UnsavedChangesGuard({ when }: { when: boolean }) {
  const blocker = useBlocker(
    ({ currentLocation, nextLocation }) => when && currentLocation.pathname !== nextLocation.pathname,
  );

  useEffect(() => {
    if (!when) return;
    const onBeforeUnload = (event: BeforeUnloadEvent) => event.preventDefault();
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, [when]);

  return (
    <ConfirmDialog
      isOpen={blocker.state === 'blocked'}
      title={strings.routeEditor.unsavedTitle}
      body={strings.routeEditor.unsavedBody}
      confirmLabel={strings.routeEditor.discard}
      cancelLabel={strings.routeEditor.keepEditing}
      tone="danger"
      onConfirm={() => blocker.proceed?.()}
      onCancel={() => blocker.reset?.()}
    />
  );
}
