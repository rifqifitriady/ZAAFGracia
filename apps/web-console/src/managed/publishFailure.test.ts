import { describe, expect, it } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { publishStrings, writeProblems } from '../i18n/managedPublish';
import { classifyPublishFailure } from './publishFailure';

const api = (status: number, code: string, body: Record<string, unknown> = {}) => new ApiError(status, code, 'title', { code, ...body });

describe('classifyPublishFailure', () => {
  it.each([
    [400, 'if_match_invalid'],
    [401, 'session_expired'],
    [403, 'forbidden'],
    [403, 'step_up_required'],
    [404, 'deployment_set_not_found'],
    [408, 'request_timeout'],
    [409, 'not_validated'],
    [409, 'no_changes'],
    [409, 'draft_empty'],
    [412, 'generation_conflict'],
    [412, 'version_conflict'],
    [413, 'payload_too_large'],
    [415, 'unsupported_media_type'],
    [422, 'request_invalid'],
    [422, 'admin_audience_reuse'],
    [422, 'secret_unavailable'],
    [422, 'secret_kind_mismatch'],
    [422, 'secrets_too_large'],
    [428, 'precondition_required'],
    [429, 'console_busy'],
  ])('%i %s was refused: nothing was published', (status, code) => {
    expect(classifyPublishFailure(api(status, code)).kind).toBe('refused');
  });

  it.each(['set_busy', 'validator_busy', 'idp_unavailable', 'secret_busy'])('503 %s is raised before the control plane writes anything', (code) => {
    expect(classifyPublishFailure(api(503, code, { request_id: 'r' })).kind).toBe('not_published');
  });

  it.each([
    ['no answer', new NoAnswer()],
    ['a timeout', new TimedOut()],
    ['an answer that is not JSON', new BackendUnavailable()],
    ['a 502 from the console', api(502, 'control_plane_unreachable')],
    ['a 504 from the console', api(504, 'control_plane_timeout')],
    ['a bad answer', api(502, 'control_plane_bad_response')],
    ['an internal error', api(500, 'internal')],
    ['a database that went away', api(503, 'database_unavailable')],
    ['a proxy page', api(502, 'http_error')],
  ])('%s leaves the outcome unknown', (_name, error) => {
    expect(classifyPublishFailure(error).kind).toBe('unknown');
  });

  it('treats anything that is not one of ours as unknown, never as refused', () => {
    expect(classifyPublishFailure(new Error('boom')).kind).toBe('unknown');
    expect(classifyPublishFailure('x').kind).toBe('unknown');
  });

  it('carries the problem view with our own sentence', () => {
    const { problem } = classifyPublishFailure(api(412, 'generation_conflict', { request_id: 'r-1' }));
    expect(problem).toMatchObject({ code: 'generation_conflict', requestId: 'r-1' });
    expect(problem.text).toContain('published');
  });

  it.each([
    ['a 502 from the console', api(502, 'control_plane_unreachable', { request_id: 'r-2' })],
    ['a 503 database_unavailable', api(503, 'database_unavailable', { request_id: 'r-3' })],
    ['a 504 from the console', api(504, 'control_plane_timeout')],
    ['an internal error', api(500, 'internal')],
    ['a gateway timeout of the check', api(504, 'gatewayd_timeout')],
    ['a proxy page', api(502, 'http_error')],
    ['a timeout', new TimedOut()],
    ['no answer', new NoAnswer()],
    ['an answer that is not JSON', new BackendUnavailable()],
    ['something unexpected', new Error('boom')],
  ])('says the outcome is unknown, never failed and never "try again", for %s', (_name, error) => {
    const { kind, problem } = classifyPublishFailure(error);
    expect(kind).toBe('unknown');
    expect(problem.text).toBe(publishStrings.outcomeUnknown);
    expect(problem.text).not.toMatch(/try again|failed|nothing was published/i);
    // No wait-and-retry hint is carried either.
    expect(problem.retryAfter).toBeNull();
  });

  it('keeps the code, the status and the request id of an unknown outcome for the support line', () => {
    const { problem } = classifyPublishFailure(api(503, 'database_unavailable', { request_id: 'r-3' }));
    expect(problem).toMatchObject({ code: 'database_unavailable', status: 503, requestId: 'r-3' });
  });

  it('does not carry a Retry-After for an unknown outcome even when the server sent one', () => {
    const error = new ApiError(503, 'database_unavailable', 'x', { code: 'database_unavailable' }, 5);
    expect(classifyPublishFailure(error).problem.retryAfter).toBeNull();
  });

  it('keeps its own sentence for a busy set and still lets the user wait', () => {
    const { kind, problem } = classifyPublishFailure(new ApiError(503, 'set_busy', 'x', { code: 'set_busy' }, 2));
    expect(kind).toBe('not_published');
    expect(problem.text).toBe(writeProblems.set_busy);
    expect(problem.retryAfter).toBe(2);
  });

  it('says the draft changed after it was reviewed for a version conflict on publish, not the save wording', () => {
    const { kind, problem } = classifyPublishFailure(api(412, 'version_conflict'));
    expect(kind).toBe('refused');
    expect(problem.text).toBe(publishStrings.draftChangedAfterReview);
    expect(problem.text).not.toBe(writeProblems.version_conflict);
  });
  describe('the errors of a refusal', () => {
    const entries = [
      { code: 'ADMIN_AUDIENCE_REUSE', pointer: '/spec/policies/2', message: 'use the API own audience' },
      { code: 'SECRET_UNAVAILABLE', pointer: '/spec/policies/3/secret', message: 'no such secret' },
    ];

    it('keeps the entries a 422 names, with pointer, code and message', () => {
      const { kind, errors } = classifyPublishFailure(api(422, 'admin_audience_reuse', { errors: entries }));
      expect(kind).toBe('refused');
      expect(errors).toEqual(entries);
    });

    it.each(['secret_unavailable', 'secret_kind_mismatch', 'credential_set_unknown'])('keeps the entries of a 422 %s', (code) => {
      expect(classifyPublishFailure(api(422, code, { errors: entries })).errors).toHaveLength(2);
    });

    it('carries an empty list for a 422 without errors, with an empty list or with something that is not a list', () => {
      expect(classifyPublishFailure(api(422, 'request_invalid')).errors).toEqual([]);
      expect(classifyPublishFailure(api(422, 'request_invalid', { errors: [] })).errors).toEqual([]);
      expect(classifyPublishFailure(api(422, 'request_invalid', { errors: 'nope' })).errors).toEqual([]);
    });

    it('skips entries that are not objects and keeps at most 50', () => {
      const many = Array.from({ length: 60 }, (_v, i) => ({ code: 'C', pointer: `/p/${i}`, message: 'm' }));
      expect(classifyPublishFailure(api(422, 'request_invalid', { errors: ['x', null, ...many] })).errors).toHaveLength(50);
    });

    it('carries no entries for an outcome that is not a refusal', () => {
      expect(classifyPublishFailure(api(503, 'set_busy', { errors: entries })).errors).toEqual([]);
      expect(classifyPublishFailure(api(500, 'internal', { errors: entries })).errors).toEqual([]);
      expect(classifyPublishFailure(new Error('boom')).errors).toEqual([]);
    });
  });
});
