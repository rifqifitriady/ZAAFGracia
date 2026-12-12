import { CircleCheck, Download, Menu, RotateCcw, TriangleAlert, Unplug } from 'lucide-react';
import { useState } from 'react';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { downloadDraft } from './exportDraft';
import styles from './Header.module.css';

const disabledActions = [
  { id: 'validate', label: strings.actions.validate, reason: strings.actions.requiresLocalConsole },
  { id: 'explain', label: strings.actions.explain, reason: strings.actions.requiresLocalConsole },
  { id: 'apply', label: strings.actions.apply, reason: strings.actions.requiresRuntimeApply },
] as const;

export function Header({ onOpenMenu }: { onOpenMenu: () => void }) {
  const { draft, dirty, issues, dispatch } = useDraft();
  const [confirmReset, setConfirmReset] = useState(false);

  return (
    <header className={styles.header}>
      <div className={styles.context}>
        <button type="button" className={styles.menuButton} onClick={onOpenMenu}>
          <Menu aria-hidden="true" />
          <span className="visually-hidden">{strings.nav.openMenu}</span>
        </button>
        <p className={styles.workspace}>{strings.workspaceContext}</p>
        <div className={styles.badges}>
          <Badge tone="primary">{strings.status.example}</Badge>
          <Badge tone="warning" icon={<Unplug aria-hidden="true" />}>
            {strings.status.notConnected}
          </Badge>
          <Badge tone={dirty ? 'primary' : 'neutral'}>
            {dirty ? strings.status.draftModified : strings.status.draftUnchanged}
          </Badge>
        </div>
      </div>

      <div className={styles.toolbar}>
        <div className={styles.schemaStatus} role="status" aria-live="polite" aria-atomic="true">
          <span className={styles.schemaLabel}>{strings.schemaCheck.label}:</span>{' '}
          {issues.length === 0 ? (
            <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
              {strings.schemaCheck.ok}
            </Badge>
          ) : (
            <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
              {strings.schemaCheck.issues(issues.length)}
            </Badge>
          )}
        </div>

        <div className={styles.actions}>
          {disabledActions.map((action) => (
            <div key={action.id} className={styles.disabledAction}>
              <Button variant="secondary" isDisabled aria-describedby={`reason-${action.id}`}>
                {action.label}
              </Button>
              <span id={`reason-${action.id}`} className={styles.reason}>
                {action.reason}
              </span>
            </div>
          ))}
          <Button variant="quiet" onPress={() => downloadDraft(draft)}>
            <Download aria-hidden="true" />
            {strings.actions.exportJson}
          </Button>
          <Button variant="quiet" isDisabled={!dirty} onPress={() => setConfirmReset(true)}>
            <RotateCcw aria-hidden="true" />
            {strings.actions.resetToExample}
          </Button>
        </div>
      </div>

      <ConfirmDialog
        isOpen={confirmReset}
        title={strings.actions.resetConfirmTitle}
        body={strings.actions.resetConfirmBody}
        confirmLabel={strings.actions.resetConfirm}
        cancelLabel={strings.actions.cancel}
        tone="danger"
        onCancel={() => setConfirmReset(false)}
        onConfirm={() => {
          dispatch({ type: 'reset' });
          setConfirmReset(false);
        }}
      />
    </header>
  );
}
