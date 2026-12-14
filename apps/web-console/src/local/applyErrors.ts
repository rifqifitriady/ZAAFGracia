import { ApiError } from '../api/client';
import { strings } from '../i18n/strings';
import { outcomeUnknown } from '../pages/configuration/applyOutcome';
import { lockSeconds } from './authErrors';

/**
 * User-facing text for an Apply / Rollback / Adopt failure. Never shows server detail text, and never
 * calls a lost answer a failure: no answer, a timeout or an unexpected 5xx may follow the write
 * (contract §6), so the outcome is unknown. A refusal names its code and that nothing was written.
 */
export function applyErrorMessage(error: unknown): string {
  if (outcomeUnknown(error) || !(error instanceof ApiError)) return strings.apply.outcomeUnknown;
  if (error.code === 'login_locked') return strings.auth.locked(lockSeconds(error));
  const map = strings.apply.errors;
  return Object.hasOwn(map, error.code) ? map[error.code]! : strings.applyOutcome.refused(error.code);
}

/**
 * User-facing text for an Adopt failure. Adopt has its own copy: its 412 is about the applied seq, not
 * the draft, and its refusals (an unreadable or invalid live file, applied.json) need their own advice.
 * An unmapped code is named, with the fact that nothing changed.
 */
export function adoptErrorMessage(error: unknown): string {
  const map = strings.banners.adoptErrors;
  if (outcomeUnknown(error) || !(error instanceof ApiError)) return strings.apply.outcomeUnknown;
  return Object.hasOwn(map, error.code) ? map[error.code]! : strings.banners.adoptFailed(error.code);
}

/** True when the dialog should ask for the password and stay open (403 from the re-auth check). */
export function needsPassword(error: unknown): boolean {
  return error instanceof ApiError && (error.code === 'reauth_required' || error.code === 'reauth_failed');
}

/** Problems with pointers from a refused Apply (422 CONFIG_INVALID, 409 RESTART_REQUIRED). */
export function refusalProblems(error: unknown): Array<{ code: string; pointer: string; message: string }> {
  if (!(error instanceof ApiError) || !Array.isArray(error.body.errors)) return [];
  return (error.body.errors as Array<Record<string, unknown>>).map((e) => ({
    code: String(e.code ?? ''),
    pointer: String(e.pointer ?? ''),
    message: String(e.message ?? ''),
  }));
}
