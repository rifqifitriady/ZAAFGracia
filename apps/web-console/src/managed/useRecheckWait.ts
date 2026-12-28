import { useCallback, useEffect, useRef } from 'react';

/**
 * The pause between the two reads of a write whose answer was lost. The timers are cleared when the component goes away,
 * so a page that was left does not go on reading and setting state: the flow simply stays where it was.
 */
export function useRecheckWait(): (ms: number) => Promise<void> {
  const timers = useRef(new Set<ReturnType<typeof setTimeout>>());
  useEffect(() => {
    const pending = timers.current;
    return () => {
      for (const timer of pending) clearTimeout(timer);
      pending.clear();
    };
  }, []);
  return useCallback(
    (ms: number) =>
      new Promise<void>((resolve) => {
        const timer = setTimeout(() => {
          timers.current.delete(timer);
          resolve();
        }, ms);
        timers.current.add(timer);
      }),
    [],
  );
}
