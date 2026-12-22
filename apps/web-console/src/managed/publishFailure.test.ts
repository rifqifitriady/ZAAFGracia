import { describe, expect, it } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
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
    [428, 'precondition_required'],
    [429, 'console_busy'],
  ])('%i %s was refused: nothing was published', (status, code) => {
    expect(classifyPublishFailure(api(status, code)).kind).toBe('refused');
  });

  it.each(['set_busy', 'validator_busy'])('503 %s is raised before the control plane writes anything', (code) => {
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
});
