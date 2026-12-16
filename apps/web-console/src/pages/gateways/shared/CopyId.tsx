import { Copy } from 'lucide-react';
import { useEffect, useState } from 'react';
import { strings } from '../../../i18n/strings';
import { Button } from '../../../ui/Button';
import styles from './Shared.module.css';

const t = strings.gatewaysMenu.common;

/** An ID with a copy button. The outcome is announced; a missing clipboard says "Copy failed". */
export function CopyId({ value, label }: { value: string; label: string }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle');
  useEffect(() => {
    if (state === 'idle') return;
    const timer = setTimeout(() => setState('idle'), 2500);
    return () => clearTimeout(timer);
  }, [state]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setState('copied');
    } catch {
      setState('failed');
    }
  };
  return (
    <span className={styles.copy}>
      <code>{value}</code>
      <Button variant="quiet" aria-label={t.copy(label)} onPress={() => void copy()}>
        <Copy aria-hidden="true" />
      </Button>
      <span role="status" className={state === 'idle' ? 'visually-hidden' : styles.quiet}>
        {state === 'copied' ? t.copied : state === 'failed' ? t.copyFailed : ''}
      </span>
    </span>
  );
}
