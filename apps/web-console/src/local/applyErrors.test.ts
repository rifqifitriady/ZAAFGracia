import { describe, expect, it } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import { strings } from '../i18n/strings';
import { adoptErrorMessage, applyErrorMessage, needsPassword, refusalProblems } from './applyErrors';

const api = (status: number, code: string, body: Record<string, unknown> = {}) =>
  new ApiError(status, code, 'server detail that must never be shown', body);

describe('applyErrorMessage', () => {
  it('maps a known code to its copy and never shows the server detail', () => {
    expect(applyErrorMessage(api(409, 'apply_in_progress'))).toBe(strings.apply.errors.apply_in_progress);
  });
  it('names an unknown refusal code and that nothing was written', () => {
    expect(applyErrorMessage(api(409, 'something_new'))).toBe('The console refused the request (something_new). Nothing was written.');
  });
  it('never says "Apply failed." when the outcome is unknown (Task 7 I1)', () => {
    for (const error of [new NoAnswer(), api(504, 'http_error'), api(500, 'internal_error'), new Error('boom')]) {
      expect(applyErrorMessage(error)).toBe(strings.apply.outcomeUnknown);
    }
    expect(strings.apply.outcomeUnknown).not.toMatch(/failed/i);
  });
  it('shows the wait of a password lockout and the bind-mount refusal (Task 7 I2)', () => {
    expect(applyErrorMessage(new ApiError(429, 'login_locked', 'x', {}, 30))).toBe('Too many failed attempts. Try again in 30 seconds.');
    expect(applyErrorMessage(api(409, 'live_file_bind_mounted'))).toBe(strings.apply.errors.live_file_bind_mounted);
  });
  it('does not read codes off the object prototype (Task 7 M3)', () => {
    expect(applyErrorMessage(api(409, 'constructor'))).toBe('The console refused the request (constructor). Nothing was written.');
    expect(applyErrorMessage(api(409, 'toString'))).toBe('The console refused the request (toString). Nothing was written.');
  });
  it('uses the generic text for anything that is not an error', () => {
    expect(applyErrorMessage('x')).toBe(strings.apply.outcomeUnknown);
  });
});

describe('adoptErrorMessage', () => {
  it('reports a lost answer as an unknown outcome, not a refusal (Task 7 I1)', () => {
    expect(adoptErrorMessage(new NoAnswer())).toBe(strings.apply.outcomeUnknown);
    expect(adoptErrorMessage(api(502, 'http_error'))).toBe(strings.apply.outcomeUnknown);
  });
});

describe('needsPassword', () => {
  it('is true only for the two re-auth codes', () => {
    expect(needsPassword(api(403, 'reauth_required'))).toBe(true);
    expect(needsPassword(api(403, 'reauth_failed'))).toBe(true);
    expect(needsPassword(api(403, 'forbidden'))).toBe(false);
    expect(needsPassword(new Error('x'))).toBe(false);
  });
});

describe('refusalProblems', () => {
  it('reads the errors array and fills missing fields with empty strings', () => {
    const error = api(422, 'CONFIG_INVALID', { errors: [{ code: 'X', pointer: '/a', message: 'm' }, { code: 'Y' }] });
    expect(refusalProblems(error)).toEqual([
      { code: 'X', pointer: '/a', message: 'm' },
      { code: 'Y', pointer: '', message: '' },
    ]);
  });
  it('is empty without an errors array or for a non-ApiError', () => {
    expect(refusalProblems(api(409, 'RESTART_REQUIRED'))).toEqual([]);
    expect(refusalProblems(new Error('x'))).toEqual([]);
  });
});
