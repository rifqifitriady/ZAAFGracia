import { describe, expect, it } from 'vitest';
import { ApiError } from '../api/client';
import { strings } from '../i18n/strings';
import { applyErrorMessage, needsPassword, refusalProblems } from './applyErrors';

const api = (status: number, code: string, body: Record<string, unknown> = {}) =>
  new ApiError(status, code, 'server detail that must never be shown', body);

describe('applyErrorMessage', () => {
  it('maps a known code to its copy and never shows the server detail', () => {
    expect(applyErrorMessage(api(409, 'apply_in_progress'))).toBe(strings.apply.errors.apply_in_progress);
  });
  it('falls back to the generic text for an unknown code', () => {
    expect(applyErrorMessage(api(500, 'something_new'))).toBe(strings.apply.failed);
  });
  it('uses the message of a plain Error and the generic text for anything else', () => {
    expect(applyErrorMessage(new Error('boom'))).toBe('boom');
    expect(applyErrorMessage('x')).toBe(strings.apply.failed);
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
