/** A queued task whose owner went away before its turn: it was not run. */
export class Skipped extends Error {
  constructor() {
    super('skipped');
    this.name = 'Skipped';
  }
}

/**
 * Runs at most `limit` tasks at a time, in the order they were queued. The console server allows 6 calls in
 * flight per session, so a table whose rows each load their own status must queue the calls instead of
 * firing them all at once. A task that fails does not stop the queue. `wanted` is asked when a task's turn
 * comes: when it says no the task is not run (its owner went away while it waited) and the promise rejects
 * with `Skipped`.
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
    run<T>(task: () => Promise<T>, wanted: () => boolean = () => true): Promise<T> {
      return new Promise<T>((resolve, reject) => {
        queue.push(() => {
          // A task that throws before it returns a promise counts as a failed task.
          Promise.resolve()
            .then(() => {
              if (!wanted()) throw new Skipped();
              return task();
            })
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
