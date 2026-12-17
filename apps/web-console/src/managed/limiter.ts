/**
 * Runs at most `limit` tasks at a time, in the order they were queued. The console server allows 6 calls in
 * flight per session, so a table whose rows each load their own status must queue the calls instead of
 * firing them all at once. A task that fails does not stop the queue.
 */
export function createLimiter(limit: number) {
  let running = 0;
  const queue: (() => void)[] = [];
  const next = () => {
    if (running >= limit) return;
    const start = queue.shift();
    if (start) {
      running += 1;
      start();
    }
  };
  return {
    run<T>(task: () => Promise<T>): Promise<T> {
      return new Promise<T>((resolve, reject) => {
        queue.push(() => {
          // A task that throws before it returns a promise counts as a failed task.
          Promise.resolve()
            .then(task)
            .then(resolve, reject)
            .finally(() => {
              running -= 1;
              next();
            });
        });
        next();
      });
    },
  };
}

export type Limiter = ReturnType<typeof createLimiter>;
