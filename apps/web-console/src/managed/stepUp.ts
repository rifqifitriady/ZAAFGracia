/** The step-up round trip, as the browser sees it (spec D5): where to go, what came back, and whether to ask at all. */

export const STEP_UP_PATH = '/auth/step-up';

export const STEP_UP_RESULTS = ['ok', 'step_up_failed', 'idp_unavailable', 'login_cancelled', 'access_denied'] as const;
export type StepUpResult = (typeof STEP_UP_RESULTS)[number];

/** The address that starts a step-up and comes back to `location`, without any earlier result in its query. */
export function stepUpHref(location: { pathname: string; search: string; hash: string }): string {
  const back = `${location.pathname}${withoutStepUpResult(location.search)}${location.hash}`;
  return `${STEP_UP_PATH}?return=${encodeURIComponent(back)}`;
}

/** The result the console server put in the address, when it is one the page has copy for. */
export function readStepUpResult(search: string): StepUpResult | null {
  const value = new URLSearchParams(search).get('stepup');
  return (STEP_UP_RESULTS as readonly string[]).includes(value ?? '') ? (value as StepUpResult) : null;
}

/** The query without `stepup` (empty string when nothing else is left). */
export function withoutStepUpResult(search: string): string {
  const params = new URLSearchParams(search);
  params.delete('stepup');
  const text = params.toString();
  return text === '' ? '' : `?${text}`;
}

/** Five seconds before the end counts as the end: a request sent now could arrive after it. */
const MARGIN_MS = 5_000;

/**
 * Whether a dangerous action can be sent without asking for a step-up first. A time that cannot be read says "fresh": the
 * console server decides, and its 403 `step_up_required` opens the same panel.
 */
export function stepUpFresh(until: string | null | undefined, now: number): boolean {
  const end = Date.parse(until ?? '');
  return Number.isNaN(end) ? true : now < end - MARGIN_MS;
}
