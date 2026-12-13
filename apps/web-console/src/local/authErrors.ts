import { ApiError } from '../api/client';
import { strings } from '../i18n/strings';

const t = strings.auth;

/** The server locks a username for this long after five failed attempts (used when it does not say). */
const DEFAULT_LOCK_SECONDS = 30;

/** What a sign-in or password-change page shows for a failure, and which of its fields is wrong. */
export interface AuthFailure<Field extends string> {
  message: string;
  /** The field to mark invalid and focus; null when no single field is at fault. */
  field: Field | null;
  /** Set on a lockout: how long the submit button stays disabled. */
  lockSeconds?: number;
}

/** Seconds until a lockout ends: Retry-After, else the body's `retry_after`, never NaN or negative. */
export function lockSeconds(error: ApiError): number {
  const candidates = [error.retryAfter, Number(error.body.retry_after)];
  const seconds = candidates.find((value): value is number => typeof value === 'number' && Number.isFinite(value) && value > 0);
  return seconds === undefined ? DEFAULT_LOCK_SECONDS : Math.ceil(seconds);
}

function unexpected(error: unknown): string {
  return t.unexpected(error instanceof Error ? error.message : String(error));
}

export function signInFailure(error: unknown): AuthFailure<'username'> {
  if (error instanceof ApiError && error.code === 'login_locked') {
    const seconds = lockSeconds(error);
    return { message: t.locked(seconds), field: null, lockSeconds: seconds };
  }
  // Never says which part was wrong, so both fields are marked; focus goes to the first.
  if (error instanceof ApiError && error.code === 'invalid_credentials') return { message: t.invalidCredentials, field: 'username' };
  if (error instanceof ApiError && error.code === 'invalid_request') return { message: t.invalidSignInRequest, field: 'username' };
  return { message: unexpected(error), field: null };
}

export type PasswordField = 'current' | 'new' | 'confirm';

export function changePasswordFailure(error: unknown): AuthFailure<PasswordField> {
  if (error instanceof ApiError && error.code === 'login_locked') {
    const seconds = lockSeconds(error);
    return { message: t.locked(seconds), field: 'current', lockSeconds: seconds };
  }
  if (error instanceof ApiError && error.code === 'invalid_current_password') return { message: t.wrongCurrent, field: 'current' };
  if (error instanceof ApiError && error.code === 'password_policy') return { message: error.message, field: 'new' };
  if (error instanceof ApiError && error.code === 'invalid_request') return { message: t.invalidPasswordRequest, field: 'new' };
  return { message: unexpected(error), field: null };
}
