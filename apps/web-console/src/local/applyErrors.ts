import { ApiError } from '../api/client';
import { strings } from '../i18n/strings';

/** User-facing text for an Apply / Rollback / Adopt failure. Never shows server detail text. */
export function applyErrorMessage(error: unknown): string {
  if (error instanceof ApiError) return strings.apply.errors[error.code] ?? strings.apply.failed;
  return error instanceof Error ? error.message : strings.apply.failed;
}

/**
 * User-facing text for an Adopt failure. Adopt has its own copy: its 412 is about the applied seq, not
 * the draft, and its refusals (an unreadable or invalid live file, applied.json) need their own advice.
 * An unmapped code is named, with the fact that nothing changed.
 */
export function adoptErrorMessage(error: unknown): string {
  const map = strings.banners.adoptErrors;
  if (error instanceof ApiError) {
    return Object.hasOwn(map, error.code) ? map[error.code]! : strings.banners.adoptFailed(error.code);
  }
  return applyErrorMessage(error);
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
