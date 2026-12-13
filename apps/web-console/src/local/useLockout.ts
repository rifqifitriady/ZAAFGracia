import { useCallback, useEffect, useState } from 'react';

/** After a `login_locked` answer: true for the given number of seconds, so the form can wait it out. */
export function useLockout() {
  const [until, setUntil] = useState<number | null>(null);
  const start = useCallback((seconds: number) => setUntil(Date.now() + seconds * 1000), []);
  useEffect(() => {
    if (until === null) return;
    const timer = setTimeout(() => setUntil(null), Math.max(0, until - Date.now()));
    return () => clearTimeout(timer);
  }, [until]);
  return { locked: until !== null, start };
}
