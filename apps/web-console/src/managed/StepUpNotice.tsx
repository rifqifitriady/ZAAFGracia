import { useEffect, useState } from 'react';
import { useLocation, useNavigate } from 'react-router';
import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import styles from './Managed.module.css';
import { readStepUpResult, withoutStepUpResult, type StepUpResult } from './stepUp';

const t = opsStrings.stepUp;

/**
 * The banner after the person comes back from the identity provider. The result is in the address (`?stepup=`); the notice
 * keeps it, takes it out of the address (so a reload does not show it again) and stays until it is dismissed.
 */
export function StepUpNotice() {
  const location = useLocation();
  const navigate = useNavigate();
  const [result, setResult] = useState<StepUpResult | null>(null);
  const found = readStepUpResult(location.search);
  // Taken into state while rendering, so the sentence is there before the address is cleaned (the next render has no result in it).
  if (found !== null && found !== result) setResult(found);
  useEffect(() => {
    if (found === null) return;
    void navigate({ pathname: location.pathname, search: withoutStepUpResult(location.search), hash: location.hash }, { replace: true });
  }, [found, location.pathname, location.search, location.hash, navigate]);
  if (result === null) return null;
  const dismiss = () => {
    setResult(null);
    // The button that was pressed goes away with the notice: focus moves to the page rather than to nothing.
    document.getElementById('main')?.focus();
  };
  return (
    // A step-up that did not work is announced at once; the one that did is a polite note.
    <div role={result === 'ok' ? 'status' : 'alert'} aria-label={t.noticeLabel} className={result === 'ok' ? styles.notice : styles.problem}>
      <p>{t.results[result]}</p>
      <Button variant="quiet" onPress={dismiss}>
        {t.dismiss}
      </Button>
    </div>
  );
}
