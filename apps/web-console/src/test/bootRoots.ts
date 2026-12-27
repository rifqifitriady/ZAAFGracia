import { act } from '@testing-library/react';
import type { Root } from 'react-dom/client';
import { vi } from 'vitest';
import { mountConsole, type BootDeps } from '../bootstrap';

/**
 * Tests that start the whole console through `mountConsole` use this instead of calling it directly, and call
 * `unmountMounted` in afterEach. Emptying the document does not stop a React root: its polls, retry timers and
 * lazily loaded pages go on, and the last of them can fire after the test environment is gone ("window is not
 * defined" in React's scheduler). Unmounting runs the effects' cleanups, which stop that work.
 */
const mounts = new Set<Promise<Root>>();

/**
 * The managed console is a chunk of its own, and the first time a test file loads it the transform of the whole
 * managed page tree runs inside whichever test comes first. On a slow runner that alone can use up the ten
 * seconds a `findBy` query waits. A file that starts a managed console for real loads it once in beforeAll
 * instead, where the hook's own, longer limit applies.
 */
export const warmManagedChunk = () =>
  Promise.all([import('../managed/ManagedApi'), import('../managed/ManagedContext'), import('../managed/managedRoutes')]).then(() => undefined);
export const WARM_LIMIT_MS = 90_000;

export function mountTracked(container: HTMLElement, deps?: BootDeps): Promise<Root> {
  const mounting = mountConsole(container, deps);
  mounts.add(mounting);
  return mounting;
}

const tick = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

/** Unmounts every root started by `mountTracked`, then waits for what was already under way to finish. */
export async function unmountMounted(): Promise<void> {
  const started = await Promise.allSettled([...mounts]);
  mounts.clear();
  for (const mounted of started) {
    if (mounted.status === 'fulfilled') await act(async () => mounted.value.unmount());
  }
  // Chunks that were being loaded, and answers that were already on their way, are let through now, while the
  // environment is still there: with the root gone they change nothing.
  await vi.dynamicImportSettled();
  await tick();
  await tick();
}
