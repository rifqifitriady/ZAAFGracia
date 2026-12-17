import { describe, expect, it, vi } from 'vitest';
import { createLimiter, Skipped } from './limiter';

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

  it('counts a task that throws before it returns a promise as a failed task and frees its slot', async () => {
    const limiter = createLimiter(1);
    const throwing = limiter.run((() => {
      throw new Error('sync');
    }) as () => Promise<number>);
    const after = limiter.run(async () => 7);
    await expect(throwing).rejects.toThrow('sync');
    await expect(after).resolves.toBe(7);
  });

  it('does not run a task that its owner no longer wants when its turn comes, and does not lose the slot', async () => {
    const limiter = createLimiter(1);
    let release!: () => void;
    const first = limiter.run(() => new Promise<void>((resolve) => void (release = resolve)));
    let wanted = true;
    const ran = vi.fn(async () => 1);
    const skipped = limiter.run(ran, () => wanted);
    const last = limiter.run(async () => 3);
    wanted = false;
    await new Promise((r) => setTimeout(r, 0));
    release();
    await first;
    await expect(skipped).rejects.toBeInstanceOf(Skipped);
    await expect(last).resolves.toBe(3);
    expect(ran).not.toHaveBeenCalled();
  });
});
