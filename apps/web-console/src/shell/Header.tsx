import { ArrowRight, CircleCheck, Download, Menu, RotateCcw, TriangleAlert, Unplug } from 'lucide-react';
import { lazy, Suspense, useState } from 'react';
import { useNavigate } from 'react-router';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { useLocalSync, type LocalSync, type SaveStatus } from '../local/LocalSync';
import { Badge, type BadgeTone } from '../ui/Badge';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import { downloadDraft } from './exportDraft';
import { FindPlaceholder } from './FindPlaceholder';
import { UserMenu } from './UserMenu';
import styles from './Header.module.css';

// The combobox brings React Aria's collection code (~130 kB); load it in its own chunk.
const FindInDraft = lazy(() => import('./FindInDraft').then((module) => ({ default: module.FindInDraft })));

const saveTone: Record<SaveStatus, BadgeTone> = {
  saved: 'success',
  pending: 'neutral',
  saving: 'neutral',
  error: 'danger',
  conflict: 'danger',
};

function SaveState({ local }: { local: LocalSync }) {
  return (
    <div className={styles.status} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.statusLabel}>{strings.sync.statusLabel}:</span>{' '}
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
    <div className={styles.status} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.statusLabel}>{strings.validation.label}:</span> {badge}
    </div>
  );
}

/** Today's date for the top bar; the console has no other clock. */
function Today() {
  const now = new Date();
  const iso = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  const label = new Intl.DateTimeFormat(strings.shell.locale, {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  }).format(now);
  return (
    <time className={styles.date} dateTime={iso}>
      {label}
    </time>
  );
}

export function Header({ onOpenMenu }: { onOpenMenu: () => void }) {
  const { draft, dirty, issues, dispatch } = useDraft();
  const local = useLocalSync();
  const navigate = useNavigate();
  const [confirmReset, setConfirmReset] = useState(false);
  const reset = local
    ? { label: strings.local.resetToBase, title: strings.local.resetConfirmTitle, body: strings.local.resetConfirmBody }
    : { label: strings.actions.resetToExample, title: strings.actions.resetConfirmTitle, body: strings.actions.resetConfirmBody };

  return (
    <header className={styles.header}>
      <div className={styles.topBar}>
        <button type="button" className={styles.menuButton} onClick={onOpenMenu}>
          <Menu aria-hidden="true" />
          <span className="visually-hidden">{strings.nav.openMenu}</span>
        </button>
        <div className={styles.context}>
          <p className={styles.workspace}>{local ? strings.local.workspaceContext : strings.workspaceContext}</p>
          <div className={styles.badges}>
            <Today />
            <Badge tone="primary">{local ? strings.local.localDraft : strings.status.example}</Badge>
            <Badge tone="warning" icon={<Unplug aria-hidden="true" />}>
              {local ? strings.local.gatewayNotRunning : strings.status.notConnected}
            </Badge>
            <Badge tone={dirty ? 'primary' : 'neutral'}>
              {dirty ? strings.status.draftModified : local ? strings.local.draftUnchanged : strings.status.draftUnchanged}
            </Badge>
          </div>
        </div>
        <div className={styles.find}>
          <Suspense fallback={<FindPlaceholder />}>
            <FindInDraft />
          </Suspense>
        </div>
        <div className={styles.user}>
          <UserMenu />
        </div>
      </div>

      <div className={styles.draftBar}>
        <div className={styles.statusGroup} role="group" aria-label={strings.shell.draftChecks}>
          <div className={styles.status} role="status" aria-live="polite" aria-atomic="true">
            <span className={styles.statusLabel}>{strings.schemaCheck.label}:</span>{' '}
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

        <div className={styles.actions} role="group" aria-label={strings.shell.draftActions}>
          {local ? (
            <div className={styles.actionGroup}>
              <div className={styles.buttons}>
                <Button
                  variant="secondary"
                  isDisabled={local.validation.state === 'running'}
                  onPress={() => void local.validate()}
                >
                  {strings.actions.validate}
                </Button>
                <Button variant="secondary" onPress={() => navigate('/explain')}>
                  {strings.actions.explain}
                  <ArrowRight aria-hidden="true" />
                </Button>
              </div>
            </div>
          ) : (
            // Validate and Explain share one written reason, read as each button's description.
            <div className={styles.actionGroup}>
              <div className={styles.buttons}>
                <Button variant="secondary" isDisabled aria-describedby="reason-local">
                  {strings.actions.validate}
                </Button>
                <Button variant="secondary" isDisabled aria-describedby="reason-local">
                  {strings.actions.explain}
                </Button>
              </div>
              <span id="reason-local" className={styles.reason}>
                {strings.actions.requiresLocalConsole}
              </span>
            </div>
          )}
          <div className={styles.actionGroup}>
            <div className={styles.buttons}>
              <Button variant="secondary" isDisabled aria-describedby="reason-apply">
                {strings.actions.apply}
              </Button>
            </div>
            <span id="reason-apply" className={styles.reason}>
              {strings.actions.requiresRuntimeApply}
            </span>
          </div>
          <div className={styles.buttons}>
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
    </header>
  );
}
