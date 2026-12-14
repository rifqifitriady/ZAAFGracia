import { ArrowRight, CircleCheck, Download, Menu, RotateCcw, TriangleAlert, Unplug } from 'lucide-react';
import { lazy, Suspense, useState } from 'react';
import { useNavigate } from 'react-router';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { applyBlockedReason, applyReasonText } from '../local/applyReadiness';
import { useLocalSync, type LocalSync, type SaveStatus } from '../local/LocalSync';
import { useRuntime } from '../local/Runtime';
import { useLocalSession } from '../local/session';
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

/**
 * Gateway state in local mode: from the admin socket when Apply is configured, else "not running".
 * It never claims a state it does not have: before the first answer it says it is checking (or, when
 * that request failed, that the state is unknown), and a stale answer loses its colour.
 */
/**
 * True when zaaf-console runs with --admin-socket: the runtime answer has a snapshot, or before that
 * answer, the console did not say "not configured" at start.
 */
function useApplyMode(): boolean {
  const runtime = useRuntime();
  const session = useLocalSession();
  if (!runtime || !session) return false;
  if (runtime.response) return runtime.response.runtime !== null;
  return session.context.capabilities.apply.reason !== 'not_configured';
}

/** Without --admin-socket, the U2 line (VERBATIM); in apply mode the gateway may well be running. */
function LocalWorkspaceContext() {
  return <>{useApplyMode() ? strings.local.workspaceContextApply : strings.local.workspaceContext}</>;
}

function RuntimeBadge() {
  const runtime = useRuntime();
  const session = useLocalSession();
  const r = strings.runtime;
  const notRunning = (
    <Badge tone="warning" icon={<Unplug aria-hidden="true" />}>
      {strings.local.gatewayNotRunning}
    </Badge>
  );
  if (!runtime?.response) {
    // Without --admin-socket (as the console said at start) U2 behaviour is unchanged.
    if (!runtime || session?.context.capabilities.apply.reason === 'not_configured') return notRunning;
    return <Badge tone="neutral">{runtime.error ? r.badgeUnknown : r.badgeChecking}</Badge>;
  }
  const snapshot = runtime.response.runtime;
  if (!snapshot) return notRunning;
  let tone: BadgeTone = 'success';
  let text: string = r.badgeReady;
  if (!snapshot.reachable) [tone, text] = ['danger', r.badgeUnreachable];
  else if (snapshot.restarted || runtime.restarted) [tone, text] = ['warning', r.badgeRestarted];
  else if (!snapshot.ready) [tone, text] = ['warning', r.badgeNotReady];
  return (
    <>
      <Badge tone={runtime.stale ? 'neutral' : tone}>{text}</Badge>
      {runtime.stale && <Badge tone="neutral">{runtime.error ? r.unavailable : r.stale}</Badge>}
    </>
  );
}

export function Header({ onOpenMenu }: { onOpenMenu: () => void }) {
  const { draft, dirty, issues, dispatch } = useDraft();
  const local = useLocalSync();
  const session = useLocalSession();
  const runtime = useRuntime();
  const navigate = useNavigate();
  // Server answer first; until the first runtime answer arrives, what the console reported at start.
  const applyBlocked = local
    ? applyBlockedReason(runtime?.response?.apply ?? session?.context.capabilities.apply ?? null, local, dirty)
    : 'not_configured';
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
          <p className={styles.workspace}>{local ? <LocalWorkspaceContext /> : strings.workspaceContext}</p>
          <div className={styles.badges}>
            <Today />
            <Badge tone="primary">{local ? strings.local.localDraft : strings.status.example}</Badge>
            {local ? (
              <RuntimeBadge />
            ) : (
              <Badge tone="warning" icon={<Unplug aria-hidden="true" />}>
                {strings.status.notConnected}
              </Badge>
            )}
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
              {/* Opens Configuration, where the changes are reviewed before anything is written. */}
              <Button
                variant={applyBlocked === null ? 'primary' : 'secondary'}
                isDisabled={applyBlocked !== null}
                aria-describedby={applyBlocked !== null ? 'reason-apply' : undefined}
                onPress={() => navigate('/configuration')}
              >
                {strings.actions.apply}
              </Button>
            </div>
            {applyBlocked !== null && (
              <span id="reason-apply" className={styles.reason}>
                {local ? applyReasonText(applyBlocked) : strings.actions.requiresRuntimeApply}
              </span>
            )}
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
