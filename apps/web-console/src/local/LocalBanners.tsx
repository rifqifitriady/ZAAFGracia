import { useEffect, useId, useRef, useState } from 'react';
import { publishStrings } from '../i18n/managedPublish';
import { strings } from '../i18n/strings';
import { Button } from '../ui/Button';
import styles from './LocalBanners.module.css';
import { useLocalSync } from './LocalSync';

/** Save conflict, save failure and current Rust validation errors, above every page in local mode. */
export function LocalBanners() {
  const local = useLocalSync();
  const headingId = useId();
  const [retrying, setRetrying] = useState(false);
  // Only with an unreadable server draft: the user pressed "Replace my changes ..." and has not confirmed yet.
  const [confirming, setConfirming] = useState(false);
  // After a banner action: where focus goes once the result is on screen.
  const [settled, setSettled] = useState({ count: 0, ok: false });
  const pressed = useRef<HTMLElement | null>(null);

  // The banner that held the pressed button is gone after a success, so focus moves to the main
  // region instead of falling to <body>. After a failure it returns to the button (disabled while
  // the action ran), or to the main region when that banner is gone too.
  useEffect(() => {
    if (settled.count === 0) return;
    const button = pressed.current;
    if (!settled.ok && button?.isConnected) button.focus();
    else document.getElementById('main')?.focus();
  }, [settled]);

  if (!local) return null;
  const { saveStatus, saveError, validation, validationIsCurrent, resolving, resolveError, unreadableServerDraft } = local;
  const errors = validation.state === 'done' && validationIsCurrent ? validation.result.errors : [];

  const run = async (action: () => Promise<boolean>) => {
    pressed.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const ok = await action();
    setSettled((s) => ({ count: s.count + 1, ok }));
  };
  const retry = () =>
    run(async () => {
      setRetrying(true);
      try {
        return (await local.flush()) !== null;
      } finally {
        setRetrying(false);
      }
    });

  return (
    <>
      {saveStatus === 'conflict' && (
        <div role="alert" className={styles.banner}>
          <p>
            <strong>{strings.sync.conflictTitle}</strong> {strings.sync.conflictBody}
          </p>
          {resolveError && <p className={styles.failure}>{strings.sync.resolveFailed(resolveError)}</p>}
          {unreadableServerDraft && <p className={styles.failure}>{unreadableServerDraft}</p>}
          {unreadableServerDraft && confirming && <p>{publishStrings.draft.startFromBaseWarning}</p>}
          <div className={styles.buttons}>
            {!unreadableServerDraft && (
              <Button variant="secondary" isDisabled={resolving} onPress={() => void run(local.reloadServerDraft)}>
                {strings.sync.reload}
              </Button>
            )}
            {unreadableServerDraft && !confirming && (
              <Button variant="secondary" onPress={() => setConfirming(true)}>
                {publishStrings.draft.startFromBase}
              </Button>
            )}
            {unreadableServerDraft && confirming && (
              <>
                <Button
                  variant="secondary"
                  onPress={() => {
                    setConfirming(false);
                    void run(async () => local.startFromBase());
                  }}
                >
                  {publishStrings.draft.startFromBaseConfirm}
                </Button>
                <Button variant="secondary" onPress={() => setConfirming(false)}>
                  {publishStrings.draft.keepMyEdits}
                </Button>
              </>
            )}
            <Button variant="primary" isDisabled={resolving} onPress={() => void run(local.overwriteServerDraft)}>
              {strings.sync.overwrite}
            </Button>
          </div>
        </div>
      )}
      {saveStatus === 'error' && (
        <div role="alert" className={styles.banner}>
          <p>{strings.sync.errorTitle(saveError ?? '')}</p>
          <Button variant="secondary" isDisabled={retrying} onPress={() => void retry()}>
            {strings.sync.retry}
          </Button>
        </div>
      )}
      {errors.length > 0 && (
        <section aria-labelledby={headingId} className={styles.results}>
          <h2 id={headingId}>{strings.validation.resultsHeading}</h2>
          <ul>
            {errors.map((error, index) => (
              <li key={`${index}-${error.pointer}-${error.code}`}>
                <span className={styles.pointer}>{error.pointer || strings.validation.documentLevel}</span>{' '}
                {error.message} <span className={styles.code}>({error.code})</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}
