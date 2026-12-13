import { CircleCheck, Download, LogOut, Menu, RotateCcw, TriangleAlert, Unplug } from 'lucide-react';
import { useState } from 'react';
import { useNavigate } from 'react-router';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { useLocalSync, type LocalSync, type SaveStatus } from '../local/LocalSync';
import { useLocalSession } from '../local/session';
import { Badge, type BadgeTone } from '../ui/Badge';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { useUnsavedForms } from '../ui/unsavedForms';
import { downloadDraft } from './exportDraft';
import styles from './Header.module.css';

const disabledActions = [
  { id: 'validate', label: strings.actions.validate, reason: strings.actions.requiresLocalConsole },
  { id: 'explain', label: strings.actions.explain, reason: strings.actions.requiresLocalConsole },
  { id: 'apply', label: strings.actions.apply, reason: strings.actions.requiresRuntimeApply },
] as const;

const saveTone: Record<SaveStatus, BadgeTone> = {
  saved: 'success',
  pending: 'neutral',
  saving: 'neutral',
  error: 'danger',
  conflict: 'danger',
};

function SaveState({ local }: { local: LocalSync }) {
  return (
    <div className={styles.schemaStatus} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.schemaLabel}>{strings.sync.statusLabel}:</span>{' '}
      <Badge tone={saveTone[local.saveStatus]}>{strings.sync[local.saveStatus]}</Badge>
    </div>
  );
}

function ValidationState({ local }: { local: LocalSync }) {
  const { validation, validationIsCurrent } = local;
  let badge = <Badge tone="neutral">{strings.validation.notRun}</Badge>;
  if (validation.state === 'running') badge = <Badge tone="neutral">{strings.validation.running}</Badge>;
  if (validation.state === 'failed') badge = <Badge tone="danger">{strings.validation.failed(validation.message)}</Badge>;
  if (validation.state === 'done' && validationIsCurrent) {
    const count = validation.result.errors.length;
    badge = validation.result.valid ? (
      <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
        {strings.validation.ok}
      </Badge>
    ) : (
      <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
        {strings.validation.errors(count)}
      </Badge>
    );
  }
  return (
    <div className={styles.schemaStatus} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.schemaLabel}>{strings.validation.label}:</span> {badge}
    </div>
  );
}

export function Header({ onOpenMenu }: { onOpenMenu: () => void }) {
  const { draft, dirty, issues, dispatch } = useDraft();
  const session = useLocalSession();
  const local = useLocalSync();
  const navigate = useNavigate();
  const [confirmReset, setConfirmReset] = useState(false);
  const forms = useUnsavedForms();
  const [loggingOut, setLoggingOut] = useState(false);
  const [confirmLogout, setConfirmLogout] = useState(false);
  const reset = local
    ? { label: strings.local.resetToBase, title: strings.local.resetConfirmTitle, body: strings.local.resetConfirmBody }
    : { label: strings.actions.resetToExample, title: strings.actions.resetConfirmTitle, body: strings.actions.resetConfirmBody };

  // Save waiting edits first; if they cannot be saved (conflict, error) or a form is still open with
  // edits, ask before throwing them away.
  const logout = async () => {
    if (!session) return;
    setLoggingOut(true);
    const saved = !local || local.saveStatus === 'saved' || (await local.flush()) !== null;
    setLoggingOut(false);
    if (saved && !forms?.any()) session.logout();
    else setConfirmLogout(true);
  };

  return (
    <header className={styles.header}>
      <div className={styles.context}>
        <button type="button" className={styles.menuButton} onClick={onOpenMenu}>
          <Menu aria-hidden="true" />
          <span className="visually-hidden">{strings.nav.openMenu}</span>
        </button>
        <p className={styles.workspace}>{local ? strings.local.workspaceContext : strings.workspaceContext}</p>
        <div className={styles.badges}>
          <Badge tone="primary">{local ? strings.local.localDraft : strings.status.example}</Badge>
          <Badge tone="warning" icon={<Unplug aria-hidden="true" />}>
            {local ? strings.local.gatewayNotRunning : strings.status.notConnected}
          </Badge>
          <Badge tone={dirty ? 'primary' : 'neutral'}>
            {dirty ? strings.status.draftModified : local ? strings.local.draftUnchanged : strings.status.draftUnchanged}
          </Badge>
        </div>
        {session && (
          <div className={styles.session}>
            <span>{strings.local.signedInAs(session.user)}</span>
            <Button variant="quiet" isDisabled={loggingOut} onPress={() => void logout()}>
              <LogOut aria-hidden="true" />
              {strings.local.logout}
            </Button>
          </div>
        )}
      </div>

      <div className={styles.toolbar}>
        <div className={styles.statusGroup}>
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
          {local && <ValidationState local={local} />}
          {local && <SaveState local={local} />}
        </div>

        <div className={styles.actions}>
          {local ? (
            <>
              <Button
                variant="secondary"
                isDisabled={local.validation.state === 'running'}
                onPress={() => void local.validate()}
              >
                {strings.actions.validate}
              </Button>
              <Button variant="secondary" onPress={() => navigate('/explain')}>
                {strings.actions.explain}
              </Button>
              <div className={styles.disabledAction}>
                <Button variant="secondary" isDisabled aria-describedby="reason-apply">
                  {strings.actions.apply}
                </Button>
                <span id="reason-apply" className={styles.reason}>
                  {strings.actions.requiresRuntimeApply}
                </span>
              </div>
            </>
          ) : (
            disabledActions.map((action) => (
              <div key={action.id} className={styles.disabledAction}>
                <Button variant="secondary" isDisabled aria-describedby={`reason-${action.id}`}>
                  {action.label}
                </Button>
                <span id={`reason-${action.id}`} className={styles.reason}>
                  {action.reason}
                </span>
              </div>
            ))
          )}
          <Button variant="quiet" onPress={() => downloadDraft(draft)}>
            <Download aria-hidden="true" />
            {strings.actions.exportJson}
          </Button>
          <Button variant="quiet" isDisabled={!dirty} onPress={() => setConfirmReset(true)}>
            <RotateCcw aria-hidden="true" />
            {reset.label}
          </Button>
        </div>
      </div>

      <ConfirmDialog
        isOpen={confirmReset}
        title={reset.title}
        body={reset.body}
        confirmLabel={strings.actions.resetConfirm}
        cancelLabel={strings.actions.cancel}
        tone="danger"
        onCancel={() => setConfirmReset(false)}
        onConfirm={() => {
          dispatch({ type: 'reset' });
          setConfirmReset(false);
        }}
      />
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
          session?.logout();
        }}
      />
    </header>
  );
}
