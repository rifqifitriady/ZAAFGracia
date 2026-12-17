/**
 * The words of the start-up page only: what it says while it looks at which console answers, and when it cannot
 * load. `bootstrap.tsx` is in the main chunk of every console (local, example and managed), so it imports this
 * small module and not `managed.ts`, whose words belong to the managed console's own, lazily loaded chunk.
 * `managed.ts` reuses these entries so the text has one home.
 */
export const bootStrings = {
  title: 'Opening the console',
  note: 'Checking which console answers on this address',
  checking: 'Loading the console…',
  failedTitle: 'The console could not load',
  loadFailed: (message: string) => `The console could not load: ${message}`,
  retry: 'Try again',
  chunkFailed: 'The console files could not be loaded.',
  noAnswer: 'The console server did not answer.',
  unknown: (code: string) => `The request failed (code ${code}).`,
} as const;
