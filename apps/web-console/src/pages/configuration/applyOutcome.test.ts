import { describe, expect, it } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { strings } from '../../i18n/strings';
import { outcomeUnknown, problemText, refusalErrors, refusalMessage, restartRefusalPointers, resultCodeText, warningText } from './applyOutcome';

const problem = (status: number, code: string, body: Record<string, unknown> = {}) =>
  new ApiError(status, code, 'server detail that must never be shown', body);

describe('outcomeUnknown (contract §6)', () => {
  it.each([
    ['gatewayd_failed', 502],
    ['gatewayd_output_too_large', 502],
    ['gatewayd_timeout', 504],
    ['audit_unavailable', 500],
    ['applied_state_invalid', 500],
    ['live_file_unreadable', 500],
    ['live_file_not_regular', 500],
    ['history_corrupt', 500],
    ['file_write_failed', 500],
    ['live_dir_unavailable', 503],
  ])('treats the pre-write refusal %s (%i) as a refusal, not an unknown outcome (Task 5 C1)', (code, status) => {
    expect(outcomeUnknown(problem(status, code))).toBe(false);
  });

  it('keeps an unhandled 500, a non-JSON 5xx and no answer unknown', () => {
    expect(outcomeUnknown(problem(500, 'internal_error'))).toBe(true);
    expect(outcomeUnknown(problem(502, 'http_error'))).toBe(true);
    expect(outcomeUnknown(new NoAnswer())).toBe(true);
  });
});

describe('refusalMessage', () => {
  it('maps the server codes CONFIG_INVALID and RESTART_REQUIRED, not the old draft_invalid / restart_required (Task 5 C3)', () => {
    expect(refusalMessage(problem(422, 'CONFIG_INVALID'), 'apply')).toBe('The draft is not valid. Fix the errors and validate again.');
    expect(refusalMessage(problem(409, 'RESTART_REQUIRED'), 'apply')).toBe('These changes need a gateway restart.');
    expect(Object.hasOwn(strings.apply.errors, 'draft_invalid')).toBe(false);
    expect(Object.hasOwn(strings.apply.errors, 'restart_required')).toBe(false);
  });

  it.each([
    [428, 'precondition_required'],
    [400, 'invalid_request'],
    [413, 'request_too_large'],
    [413, 'config_too_large'],
    [409, 'live_file_invalid'],
    [404, 'history_not_found'],
    [409, 'live_file_bind_mounted'],
    [504, 'gatewayd_timeout'],
    [500, 'history_corrupt'],
  ])('has copy for %i %s instead of the raw code (Task 5 C1, C2)', (status, code) => {
    const text = refusalMessage(problem(status, code), 'rollback');
    expect(text).not.toContain(code);
    expect(text).not.toContain('server detail');
  });

  it('gives 409 live_file_mismatch the §8 recovery steps, and says nothing was written', () => {
    const text = refusalMessage(problem(409, 'live_file_mismatch'), 'apply');
    expect(text).toBe(
      'The gateway runs a configuration other than the live file. Nothing was written. Reload or restart gatewayd so it loads the live file, or restore the revision it runs and adopt it. Adopting alone does not fix this.',
    );
    expect(refusalMessage(problem(409, 'live_file_mismatch'), 'rollback')).toBe(text);
    expect(outcomeUnknown(problem(409, 'live_file_mismatch'))).toBe(false);
  });

  it('reads the restart pointers only from RESTART_REQUIRED', () => {
    const body = { errors: [{ code: 'RESTART_REQUIRED', pointer: '/spec/listeners/0', message: 'm' }] };
    expect(restartRefusalPointers(problem(409, 'RESTART_REQUIRED', body))).toEqual(['/spec/listeners/0']);
    expect(restartRefusalPointers(problem(409, 'restart_required', body))).toEqual([]);
  });

  it('reads invalid_request items that have no code (Task 5 C4)', () => {
    expect(refusalErrors(problem(400, 'invalid_request', { errors: [{ pointer: '/operation_id', message: 'bad' }] }))).toEqual([
      { code: '', pointer: '/operation_id', message: 'bad' },
    ]);
  });
});

describe('result and problem text', () => {
  it('has copy for interrupted and for write-time refusal codes replayed as results (Task 5 A5)', () => {
    for (const code of ['interrupted', 'file_write_failed', 'live_file_bind_mounted', 'live_config_drift', 'config_too_large']) {
      expect(resultCodeText(code)).not.toContain(code);
    }
    expect(resultCodeText('brand_new')).toBe('Result code: brand_new.');
  });

  it('uses the message, else the code copy, else nothing (Task 5 A6)', () => {
    expect(problemText({ code: 'X', pointer: '/a', message: 'm' })).toBe('m');
    expect(problemText({ code: 'RESTART_REQUIRED', pointer: '/a', message: '' })).toBe(resultCodeText('RESTART_REQUIRED'));
    expect(problemText({ code: 'X', pointer: '/a', message: '' })).toBe('');
  });

  it('gives the console warning codes their own copy (Task 5 A3)', () => {
    expect(warningText({ code: 'live_write_not_durable', pointer: '', message: 'srv' })).toMatch(/power loss/);
    expect(warningText({ code: 'applied_state_not_saved', pointer: '', message: 'srv' })).toMatch(/Check Gateways/);
    expect(warningText({ code: 'W', pointer: '', message: 'gatewayd text' })).toBe('gatewayd text');
    expect(warningText({ code: 'W', pointer: '', message: '' })).toBe('Result code: W.');
  });
});
