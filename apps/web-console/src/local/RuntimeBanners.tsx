import { useEffect, useRef, useState } from 'react';
import type { RuntimeFlags } from '../api/types';
import { strings } from '../i18n/strings';
import { newOperationId, warningText } from '../pages/configuration/applyOutcome';
import { Button } from '../ui/Button';
import { adoptErrorMessage } from './applyErrors';
import styles from './LocalBanners.module.css';
import { useRuntime } from './Runtime';

const NO_FLAGS: RuntimeFlags = {
  drift: false,
  file_ahead_of_runtime: false,
  restart_pending: false,
  inconsistent: false,
  in_sync: false,
};

/**
 * Restart pending, file ahead of runtime, outside edit (with Adopt) and inconsistent: above every page.
 * Problems that need a decision (inconsistent, drift) are alerts; the two waiting states are polite status.
 */
export function RuntimeBanners() {
  const runtime = useRuntime();
  const [adopting, setAdopting] = useState(false);
  const [adoptError, setAdoptError] = useState<string | null>(null);
  // Warnings of a successful adopt (for example audit_write_failed), read out politely.
  const [adoptNotice, setAdoptNotice] = useState<string | null>(null);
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

  if (!runtime) return null;
  // Before the first answer the same tree renders with every flag off: the live region below already
  // exists, so a state present in the first answer is announced.
  const snapshot = runtime.response?.runtime ?? null;
  const flags = snapshot?.flags ?? NO_FLAGS;
  // While an operation runs the live file is briefly ahead of applied.json; that is not an outside edit.
  const running = flags.apply_in_progress === true;
  // applied.json cannot be read (no applied state, yet the readable live file counts as drift): Adopt
  // reads it too and would always fail, so it is not offered.
  const appliedUnreadable =
    runtime.response?.apply.reason === 'applied_state_invalid' ||
    (snapshot !== null && snapshot.applied === null && snapshot.live_sha256 !== null && flags.drift);

  const adopt = async () => {
    setAdopting(true);
    setAdoptError(null);
    setAdoptNotice(null);
    let ok = false;
    try {
      // newOperationId also works over plain http on a LAN address, where crypto.randomUUID is missing.
      const result = await runtime.api.adoptLive(snapshot?.applied?.seq ?? 0, newOperationId());
      const warnings = Array.isArray(result.warnings) ? result.warnings : [];
      if (warnings.length > 0) setAdoptNotice([strings.banners.adopted, ...warnings.map(warningText)].join(' '));
      await runtime.rebaseFromServer();
      // A poll that started before Adopt may still be running; its answer would bring the banner back.
      await runtime.refresh({ fresh: true });
      ok = true;
    } catch (error) {
      setAdoptError(adoptErrorMessage(error));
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
      {!running && appliedUnreadable && (
        <div role="alert" className={styles.banner}>
          <p>{strings.banners.appliedStateInvalid}</p>
        </div>
      )}
      {!running && !appliedUnreadable && flags.drift && (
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
        {adoptNotice && (
          <div className={styles.banner}>
            <p>{adoptNotice}</p>
          </div>
        )}
        {flags.restart_pending && (
          <div className={styles.banner}>
            <p>{strings.banners.restartPending}</p>
          </div>
        )}
        {!running && !flags.restart_pending && !flags.drift && flags.file_ahead_of_runtime && (
          <div className={styles.banner}>
            <p>{strings.banners.fileAhead}</p>
          </div>
        )}
      </div>
    </>
  );
}
