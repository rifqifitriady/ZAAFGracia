import { ApiError } from '../api/client';
import { strings } from '../i18n/strings';

/** User-facing text for an Apply / Rollback / Adopt failure. Never shows server detail text. */
export function applyErrorMessage(error: unknown): string {
  if (error instanceof ApiError) return strings.apply.errors[error.code] ?? strings.apply.failed;
  return error instanceof Error ? error.message : strings.apply.failed;
}

/** True when the dialog should ask for the password and stay open (403 from the re-auth check). */
export function needsPassword(error: unknown): boolean {
  return error instanceof ApiError && (error.code === 'reauth_required' || error.code === 'reauth_failed');
}

/** Problems with pointers from a refused Apply (422 draft_invalid, 409 restart_required). */
export function refusalProblems(error: unknown): Array<{ code: string; pointer: string; message: string }> {
  if (!(error instanceof ApiError) || !Array.isArray(error.body.errors)) return [];
  return (error.body.errors as Array<Record<string, unknown>>).map((e) => ({
    code: String(e.code ?? ''),
    pointer: String(e.pointer ?? ''),
    message: String(e.message ?? ''),
  }));
}
