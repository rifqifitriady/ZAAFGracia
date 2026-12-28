import { describe, expect, it } from 'vitest';
import { readStepUpResult, STEP_UP_PATH, stepUpFresh, stepUpHref, withoutStepUpResult } from './stepUp';

describe('stepUpHref', () => {
  it('returns to the page the person is on, with its query and fragment, encoded', () => {
    const href = stepUpHref({ pathname: '/sets/prod/configuration/policy', search: '?a=1', hash: '#x' });
    expect(href).toBe(`${STEP_UP_PATH}?return=${encodeURIComponent('/sets/prod/configuration/policy?a=1#x')}`);
  });

  it('drops an earlier step-up result so that it is not shown twice', () => {
    const href = stepUpHref({ pathname: '/sets/prod/configuration/policy', search: '?stepup=ok&a=1', hash: '' });
    expect(decodeURIComponent(href.split('return=')[1]!)).toBe('/sets/prod/configuration/policy?a=1');
  });

  it('keeps the fixed address of this origin, whatever the page address looks like', () => {
    // The console server is what refuses an unsafe return path; here the path only ever follows the fixed address, encoded, so
    // slashes and a scheme cannot become the start of another address.
    expect(stepUpHref({ pathname: '//evil.example/x', search: '', hash: '' })).toBe('/auth/step-up?return=%2F%2Fevil.example%2Fx');
    expect(stepUpHref({ pathname: '/x', search: '?next=https://evil.example', hash: '' })).toBe(
      `/auth/step-up?return=${encodeURIComponent('/x?next=https%3A%2F%2Fevil.example')}`,
    );
  });
});

describe('the result in the address', () => {
  it.each(['ok', 'step_up_failed', 'idp_unavailable', 'login_cancelled', 'access_denied'])('reads %s', (code) => {
    expect(readStepUpResult(`?x=1&stepup=${code}`)).toBe(code);
  });

  it('ignores a value it has no copy for and an absent one', () => {
    expect(readStepUpResult('?stepup=<script>')).toBeNull();
    expect(readStepUpResult('?stepup=')).toBeNull();
    expect(readStepUpResult('')).toBeNull();
  });

  it('removes only the result from the query', () => {
    expect(withoutStepUpResult('?a=1&stepup=ok&b=2')).toBe('?a=1&b=2');
    expect(withoutStepUpResult('?stepup=ok')).toBe('');
    expect(withoutStepUpResult('')).toBe('');
  });
});

describe('stepUpFresh', () => {
  const now = Date.parse('2026-12-16T12:00:00Z');
  it('is fresh until five seconds before the end, so a request does not race the window', () => {
    expect(stepUpFresh('2026-12-16T12:10:00Z', now)).toBe(true);
    expect(stepUpFresh('2026-12-16T12:00:04Z', now)).toBe(false);
    expect(stepUpFresh('2026-12-16T11:59:00Z', now)).toBe(false);
  });
  it('leaves the decision to the server when the time cannot be read', () => {
    expect(stepUpFresh('soon', now)).toBe(true);
    expect(stepUpFresh(null, now)).toBe(true);
  });
});
