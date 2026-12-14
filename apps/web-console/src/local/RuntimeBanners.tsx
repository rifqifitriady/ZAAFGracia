import { useEffect, useRef, useState } from 'react';
import { strings } from '../i18n/strings';
import { Button } from '../ui/Button';
import { applyErrorMessage } from './applyErrors';
import styles from './LocalBanners.module.css';
import { useRuntime } from './Runtime';

/**
 * Restart pending, file ahead of runtime, outside edit (with Adopt) and inconsistent: above every page.
 * Problems that need a decision (inconsistent, drift) are alerts; the two waiting states are polite status.
 */
export function RuntimeBanners() {
  const runtime = useRuntime();
  const [adopting, setAdopting] = useState(false);
  const [adoptError, setAdoptError] = useState<string | null>(null);
  // After Adopt: where focus goes once the result is on screen.
  const [settled, setSettled] = useState({ count: 0, ok: false });
  const adoptButton = useRef<HTMLButtonElement>(null);

  // The banner that held the button is gone after a success, so focus moves to the main region
  // instead of falling to <body>. After a failure it returns to the button (disabled while Adopt ran).
  useEffect(() => {
    if (settled.count === 0) return;
    const button = adoptButton.current;
    if (!settled.ok && button?.isConnected) button.focus();
    else document.getElementById('main')?.focus();
  }, [settled]);

  const snapshot = runtime?.response?.runtime;
  if (!runtime || !snapshot) return null;
  const { flags } = snapshot;

  const adopt = async () => {
    setAdopting(true);
    setAdoptError(null);
    let ok = false;
    try {
      await runtime.api.adoptLive(snapshot.applied?.seq ?? 0, crypto.randomUUID());
      await runtime.rebaseFromServer();
      await runtime.refresh();
      ok = true;
    } catch (error) {
      setAdoptError(applyErrorMessage(error));
    } finally {
      setAdopting(false);
      setSettled((s) => ({ count: s.count + 1, ok }));
    }
  };

  return (
    <>
      {flags.inconsistent && (
        <div role="alert" className={styles.banner}>
          <p>{strings.banners.inconsistent}</p>
        </div>
      )}
      {flags.drift && (
        <div role="alert" className={styles.banner}>
          <p>{strings.banners.drift}</p>
          {adoptError && <p className={styles.failure}>{adoptError}</p>}
          <Button ref={adoptButton} variant="secondary" isDisabled={adopting} onPress={() => void adopt()}>
            {strings.banners.adopt}
          </Button>
        </div>
      )}
      {/* One live region that stays mounted, so a waiting state appearing later is announced. */}
      <div role="status" aria-live="polite">
        {flags.restart_pending && (
          <div className={styles.banner}>
            <p>{strings.banners.restartPending}</p>
          </div>
        )}
        {!flags.restart_pending && !flags.drift && flags.file_ahead_of_runtime && (
          <div className={styles.banner}>
            <p>{strings.banners.fileAhead}</p>
          </div>
        )}
      </div>
    </>
  );
}
