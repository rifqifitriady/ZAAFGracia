import { describe, expect, it } from 'vitest';
import { ApiError } from '../api/client';
import { changePasswordFailure, lockSeconds, signInFailure } from './authErrors';

const locked = (body: Record<string, unknown>, retryAfter: number | null = null) =>
  new ApiError(429, 'login_locked', 'Try again later.', body, retryAfter);

describe('auth error mapping', () => {
  it('takes the lockout time from Retry-After, then the body, and never shows NaN', () => {
    expect(lockSeconds(locked({ retry_after: 30 }, 12))).toBe(12);
    expect(lockSeconds(locked({ retry_after: 9 }))).toBe(9);
    expect(lockSeconds(locked({ retry_after: 'soon' }))).toBe(30);
    expect(lockSeconds(locked({}))).toBe(30);
    expect(signInFailure(locked({ retry_after: 1 }))).toEqual({
      message: 'Too many failed attempts. Try again in 1 second.',
      field: null,
      lockSeconds: 1,
    });
    expect(signInFailure(locked({ retry_after: Number.NaN })).message).toBe(
      'Too many failed attempts. Try again in 30 seconds.',
    );
  });

  it('points each failure at the field to fix', () => {
    expect(signInFailure(new ApiError(401, 'invalid_credentials', 'x', {})).field).toBe('username');
    expect(signInFailure(new ApiError(400, 'invalid_request', 'x', {}))).toEqual({
      message: 'Enter a username of at most 128 characters and a password of at most 1024 characters.',
      field: 'username',
    });
    expect(changePasswordFailure(new ApiError(400, 'invalid_current_password', 'x', {})).field).toBe('current');
    expect(changePasswordFailure(new ApiError(400, 'password_policy', 'Too similar.', {}))).toEqual({
      message: 'Too similar.',
      field: 'new',
    });
    expect(changePasswordFailure(new ApiError(400, 'invalid_request', 'x', {})).message).toBe(
      'Fill in all three passwords; each can be at most 1024 characters long.',
    );
    expect(changePasswordFailure(new Error('boom'))).toEqual({ message: 'Something went wrong: boom', field: null });
  });
});
