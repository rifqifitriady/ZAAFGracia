import { describe, expect, it } from 'vitest';
import { createLimiter } from './limiter';

describe('createLimiter', () => {
  it('runs at most N tasks at once, in order, and keeps going after a failure', async () => {
    const limiter = createLimiter(2);
    let running = 0;
    let peak = 0;
    const order: number[] = [];
    const task = (n: number, fail = false) => () =>
      new Promise<number>((resolve, reject) => {
        running += 1;
        peak = Math.max(peak, running);
        order.push(n);
        setTimeout(() => {
          running -= 1;
          if (fail) reject(new Error('x'));
          else resolve(n);
        }, 5);
      });
    const results = await Promise.allSettled([1, 2, 3, 4, 5].map((n) => limiter.run(task(n, n === 2))));
    expect(peak).toBe(2);
    expect(order).toEqual([1, 2, 3, 4, 5]);
    expect(results.map((r) => r.status)).toEqual(['fulfilled', 'rejected', 'fulfilled', 'fulfilled', 'fulfilled']);
  });
});
