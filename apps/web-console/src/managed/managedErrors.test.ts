import { describe, expect, it } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { describeProblem, isRetryable, isSessionEnded, isUnreachable, problemText } from './managedErrors';

const problem = (status: number, code: string, extra: Record<string, unknown> = {}) =>
  new ApiError(status, code, 'server title', { code, request_id: 'req-1', ...extra });

describe('describeProblem', () => {
  it('uses our own sentence, never the server title, and carries the request id', () => {
    const view = describeProblem(problem(404, 'revision_not_found'));
    expect(view).toMatchObject({ code: 'revision_not_found', text: 'That revision does not exist.', requestId: 'req-1', status: 404 });
    expect(view.text).not.toContain('server title');
  });

  it('shows the role a 403 needs', () => {
    const view = describeProblem(problem(403, 'forbidden', { required_role: 'publisher' }));
    expect(view.text).toBe('Your role does not allow this. It needs the publisher role.');
    expect(view.requiredRole).toBe('publisher');
    expect(problemText('forbidden')).toBe('Your role does not allow this.');
    expect(problemText('forbidden', null)).toBe('Your role does not allow this.');
  });

  it('names an unknown code neutrally and cleans hostile text', () => {
    expect(problemText('weird_code')).toBe('The request failed (code weird_code).');
    expect(describeProblem(problem(500, 'bad\u202ecode')).code).toBe('bad\ufffdcode');
    expect(describeProblem(problem(500, 'bad\u202ecode')).text).toBe('The request failed (code bad\ufffdcode).');
  });

  it('cleans a hostile request id and required role, and ignores values that are not strings', () => {
    const view = describeProblem(problem(403, 'forbidden', { request_id: 'r\u0000x', required_role: 'adm\u202ein' }));
    expect(view.requestId).toBe('r\ufffdx');
    expect(view.requiredRole).toBe('adm\ufffdin');
    expect(view.text).toBe('Your role does not allow this. It needs the adm\ufffdin role.');
    const odd = describeProblem(problem(403, 'forbidden', { request_id: 7, required_role: { a: 1 } }));
    expect(odd.requestId).toBeNull();
    expect(odd.requiredRole).toBeNull();
  });

  it('has copy for every code the console server and the read routes can answer', () => {
    const known: [string, string][] = [
      ['unauthenticated', 'You are not signed in.'],
      ['session_expired', 'Your session ended. Sign in again.'],
      ['not_found', 'That does not exist, or you cannot see it.'],
      ['deployment_set_not_found', 'That deployment set does not exist, or you cannot see it.'],
      ['rollout_not_found', 'That rollout does not exist.'],
      ['request_invalid', 'The control plane refused the request as invalid.'],
      ['control_plane_unreachable', 'The control plane is not reachable.'],
      ['control_plane_timeout', 'The control plane did not answer in time.'],
      ['control_plane_bad_response', 'The control plane sent an answer the console cannot read.'],
      ['console_busy', 'The console is busy. Try again in a moment.'],
      ['idp_unavailable', 'Your identity provider is not reachable. You stay signed in until your access expires.'],
      ['database_unavailable', 'The control plane database is not available.'],
      ['database_timeout', 'The control plane database did not answer in time.'],
      ['internal', 'The control plane failed on its own. Try again.'],
      ['csrf_invalid', 'The page is out of date. Reload it and try again.'],
      ['forbidden_origin', 'The request came from an origin the console does not accept.'],
      ['forbidden_host', 'The console does not accept this address. Ask your administrator.'],
      ['method_not_allowed', 'The console does not accept that kind of request.'],
    ];
    for (const [code, text] of known) expect(problemText(code)).toBe(text);
  });

  it('does not give the codes that never reach the browser a sentence of their own', () => {
    expect(problemText('authentication_required')).toBe('The request failed (code authentication_required).');
    expect(problemText('invalid_token')).toBe('The request failed (code invalid_token).');
    expect(problemText('__proto__')).toBe('The request failed (code __proto__).');
    expect(problemText('toString')).toBe('The request failed (code toString).');
  });

  it('describes a missing answer, a page that is not JSON and an unexpected error', () => {
    expect(describeProblem(new TimedOut()).code).toBe('no_answer');
    expect(describeProblem(new NoAnswer())).toMatchObject({ code: 'no_answer', text: 'The console server did not answer.', status: null, requestId: null });
    expect(describeProblem(new BackendUnavailable())).toMatchObject({ code: 'bad_answer', text: 'The console server sent an answer the console cannot read.' });
    expect(describeProblem(new Error('boom')).code).toBe('unexpected');
    expect(describeProblem('x').code).toBe('unexpected');
  });

  it('keeps the Retry-After seconds a problem carried', () => {
    expect(describeProblem(new ApiError(503, 'idp_unavailable', 't', {}, 5)).retryAfter).toBe(5);
    expect(describeProblem(problem(404, 'not_found')).retryAfter).toBeNull();
    expect(describeProblem(new NoAnswer()).retryAfter).toBeNull();
  });
});

describe('classification', () => {
  it('ends the session only for a 401', () => {
    expect(isSessionEnded(problem(401, 'session_expired'))).toBe(true);
    expect(isSessionEnded(problem(401, 'unauthenticated'))).toBe(true);
    expect(isSessionEnded(problem(403, 'forbidden'))).toBe(false);
    expect(isSessionEnded(problem(503, 'idp_unavailable'))).toBe(false);
    expect(isSessionEnded(new NoAnswer())).toBe(false);
    expect(isSessionEnded('401')).toBe(false);
    expect(isSessionEnded(null)).toBe(false);
    expect(isSessionEnded(undefined)).toBe(false);
    expect(isSessionEnded({ status: 401 })).toBe(false);
  });

  it('treats an unreachable control plane and a missing answer as stale data', () => {
    expect(isUnreachable(problem(502, 'control_plane_unreachable'))).toBe(true);
    expect(isUnreachable(problem(504, 'control_plane_timeout'))).toBe(true);
    expect(isUnreachable(problem(502, 'control_plane_bad_response'))).toBe(true);
    expect(isUnreachable(new NoAnswer())).toBe(true);
    expect(isUnreachable(new TimedOut())).toBe(true);
    expect(isUnreachable(new BackendUnavailable())).toBe(true);
    expect(isUnreachable(problem(502, 'http_error'))).toBe(true);
    expect(isUnreachable(problem(500, 'http_error'))).toBe(true);
    expect(isUnreachable(null)).toBe(false);
    expect(isUnreachable(problem(404, 'not_found'))).toBe(false);
    expect(isUnreachable(problem(403, 'forbidden'))).toBe(false);
    expect(isUnreachable(problem(404, 'http_error'))).toBe(false);
    expect(isUnreachable(problem(503, 'idp_unavailable'))).toBe(false);
  });

  it('asks the page to try again for the waits, and never for a refusal or a missing thing', () => {
    expect(isRetryable(problem(503, 'idp_unavailable'))).toBe(true);
    expect(isRetryable(problem(429, 'console_busy'))).toBe(true);
    expect(isRetryable(problem(408, 'request_invalid'))).toBe(true);
    expect(isRetryable(problem(502, 'control_plane_unreachable'))).toBe(true);
    expect(isRetryable(problem(504, 'control_plane_timeout'))).toBe(true);
    expect(isRetryable(new NoAnswer())).toBe(true);
    expect(isRetryable(problem(503, 'database_unavailable'))).toBe(true);
    expect(isRetryable(problem(502, 'bad_gateway'))).toBe(true);
    expect(isRetryable(problem(504, 'gateway_timeout'))).toBe(true);
    expect(isRetryable(problem(500, 'internal'))).toBe(false);
    expect(isRetryable(problem(400, 'request_invalid'))).toBe(false);
    expect(isRetryable(problem(422, 'request_invalid'))).toBe(false);
    expect(isRetryable(problem(401, 'session_expired'))).toBe(false);
    expect(isRetryable(problem(403, 'forbidden'))).toBe(false);
    expect(isRetryable(problem(404, 'not_found'))).toBe(false);
    expect(isRetryable(new Error('x'))).toBe(false);
    expect(isRetryable(null)).toBe(false);
    expect(isRetryable({ status: 503 })).toBe(false);
  });
});

describe('write problem copy', () => {
  const WRITE_CODES = [
    'version_conflict',
    'generation_conflict',
    'not_validated',
    'no_changes',
    'draft_empty',
    'precondition_required',
    'if_match_invalid',
    'document_too_large',
    'revision_invalid',
    'set_busy',
    'validator_busy',
    'gatewayd_timeout',
    'gatewayd_output_too_large',
    'gatewayd_failed',
    'deployment_set_exists',
    'step_up_required',
    'rollout_not_open',
    'admin_audience_reuse',
    'secret_unavailable',
    'secret_kind_mismatch',
    'secrets_too_large',
    'secret_busy',
    'credential_set_unknown',
  ];

  it.each(WRITE_CODES)('has a sentence for %s that is not the neutral unknown one', (code) => {
    const text = problemText(code);
    expect(text).not.toContain('The request failed (code');
    expect(text.length).toBeGreaterThan(20);
    expect(text).not.toMatch(/[A-Z]{3,}_[A-Z]/);
  });

  it('says what to change for each code the publish and the rollback answer because of a secret or an audience', () => {
    expect(problemText('admin_audience_reuse')).toMatch(/issuer and audience/);
    expect(problemText('admin_audience_reuse')).toMatch(/audience of your own API/);
    expect(problemText('secret_unavailable')).toMatch(/revoked|does not exist/);
    expect(problemText('secret_unavailable')).toMatch(/cannot be rolled back to/);
    expect(problemText('secret_unavailable')).toMatch(/current version/);
    expect(problemText('secret_kind_mismatch')).toMatch(/another kind/);
    expect(problemText('secrets_too_large')).toMatch(/64 secrets/);
    expect(problemText('secrets_too_large')).toMatch(/3 MiB/);
    expect(problemText('secrets_too_large')).not.toMatch(/snapshot/i);
    expect(problemText('credential_set_unknown')).toMatch(/key set/);
    expect(problemText('secret_busy').match(/try again/gi)).toHaveLength(1);
    expect(problemText('secret_busy')).not.toMatch(/nothing was/i);
  });

  it('has no entry for the codes the console server never lets through: it answers request_invalid for them', () => {
    for (const code of ['payload_too_large', 'unsupported_media_type']) expect(problemText(code)).toContain('The request failed (code');
  });

  it('keeps the read copy as it was', () => {
    expect(problemText('revision_not_found')).toBe('That revision does not exist.');
  });
});
