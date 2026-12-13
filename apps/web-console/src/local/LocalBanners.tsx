import { useId } from 'react';
import { strings } from '../i18n/strings';
import { Button } from '../ui/Button';
import styles from './LocalBanners.module.css';
import { useLocalSync } from './LocalSync';

/** Save conflict, save failure and current Rust validation errors, above every page in local mode. */
export function LocalBanners() {
  const local = useLocalSync();
  const headingId = useId();
  if (!local) return null;
  const { saveStatus, saveError, validation, validationIsCurrent } = local;
  const errors = validation.state === 'done' && validationIsCurrent ? validation.result.errors : [];

  return (
    <>
      {saveStatus === 'conflict' && (
        <div role="alert" className={styles.banner}>
          <p>
            <strong>{strings.sync.conflictTitle}</strong> {strings.sync.conflictBody}
          </p>
          <div className={styles.buttons}>
            <Button variant="secondary" onPress={() => void local.reloadServerDraft()}>
              {strings.sync.reload}
            </Button>
            <Button variant="primary" onPress={() => void local.overwriteServerDraft()}>
              {strings.sync.overwrite}
            </Button>
          </div>
        </div>
      )}
      {saveStatus === 'error' && (
        <div role="alert" className={styles.banner}>
          <p>{strings.sync.errorTitle(saveError ?? '')}</p>
          <Button variant="secondary" onPress={() => void local.flush()}>
            {strings.sync.retry}
          </Button>
        </div>
      )}
      {errors.length > 0 && (
        <section aria-labelledby={headingId} className={styles.results}>
          <h2 id={headingId}>{strings.validation.resultsHeading}</h2>
          <ul>
            {errors.map((error) => (
              <li key={`${error.pointer}-${error.code}`}>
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
