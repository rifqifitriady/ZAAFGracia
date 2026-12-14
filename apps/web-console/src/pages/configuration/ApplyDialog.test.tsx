import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Activity, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer } from '../../api/client';
import type { ApplyOptions, ApplyResult } from '../../api/types';
import { applyResult } from '../../test/fakeApi';
import { ApplyDialog, type ApplyDialogProps } from './ApplyDialog';
import { APPLY_REQUEST_TIMEOUT_MS } from '../../api/client';
import { RESULT_POLL_LIMIT_MS, RESULT_POLL_MS } from './applyOutcome';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const inProgress = () => new ApiError(409, 'apply_in_progress', 'busy', {});
const notKnown = () => new ApiError(404, 'operation_unknown', 'unknown', {});

/** Unmount while the clock is still fake, then let React Aria's pending focus frames run. */
function endFakeTimers() {
  cleanup();
  vi.runOnlyPendingTimers();
  vi.useRealTimers();
}

type Run = (operationId: string, options: ApplyOptions) => Promise<ApplyResult>;
type Recover = (operationId: string) => Promise<ApplyResult>;

function setup(props: Partial<ApplyDialogProps> = {}) {
  const run = vi.fn<Run>(async () => applyResult());
  const recover = vi.fn<Recover>(async () => applyResult());
  const onDone = vi.fn();
  const onCancel = vi.fn();
  const onUnresolved = vi.fn();
  const all: ApplyDialogProps = {
    isOpen: true,
    title: 'Apply to the live gateway?',
    body: '1 change will be written to the live file and the gateway will reload.',
    confirmLabel: 'Apply',
    restartPointers: [],
    run,
    recover,
    onDone,
    onCancel,
    onUnresolved,
    ...props,
  };
  render(<ApplyDialog {...all} />);
  const dialog = screen.getByRole('alertdialog', { name: all.title });
  const confirm = () => within(dialog).getByRole('button', { name: all.confirmLabel });
  // Fake timers: flush promises and advance the clock inside act.
  const wait = (ms = 0) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  const press = async (el: HTMLElement) => {
    fireEvent.click(el);
    await wait();
  };
  return { run: all.run as typeof run, recover: all.recover as typeof recover, onDone, onCancel, onUnresolved, dialog, confirm, wait, press };
}

describe('ApplyDialog with a lost answer (contract §6)', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(endFakeTimers);

  it.each([
    ['no answer', () => new NoAnswer()],
    ['a non-JSON 5xx', () => new ApiError(504, 'http_error', 'Server error (504).', {})],
    ['an unexpected JSON 5xx', () => new ApiError(500, 'internal', 'boom', {})],
    ['a non-API answer', () => new BackendUnavailable()],
  ])('after %s checks the stored result instead of reporting a failure', async (_name, failure) => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(failure())) });
    let answer: (result: ApplyResult) => void = () => {};
    s.recover.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('status')).toHaveTextContent('Checking the result…');
    expect(s.dialog).not.toHaveTextContent(/failed/i);
    const id = s.run.mock.calls[0]![0];
    expect(id).toMatch(UUID);
    expect(s.recover).toHaveBeenCalledWith(id);
    await act(async () => answer(applyResult({ state: 'rejected' })));
    expect(s.onDone).toHaveBeenCalledWith(expect.objectContaining({ state: 'rejected' }));
  });

  it('keeps polling every 2 s while the operation is still running (409, §2)', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new NoAnswer())) });
    s.recover.mockRejectedValueOnce(inProgress()).mockRejectedValueOnce(inProgress()).mockResolvedValueOnce(applyResult());
    await s.press(s.confirm());
    expect(s.recover).toHaveBeenCalledTimes(1);
    await s.wait(RESULT_POLL_MS - 1);
    expect(s.recover).toHaveBeenCalledTimes(1);
    await s.wait(1);
    expect(s.recover).toHaveBeenCalledTimes(2);
    expect(s.onDone).not.toHaveBeenCalled();
    await s.wait(RESULT_POLL_MS);
    expect(s.recover).toHaveBeenCalledTimes(3);
    expect(s.onDone).toHaveBeenCalledWith(expect.objectContaining({ state: 'active' }));
  });

  it('gives up after 60 s with "Outcome unknown — check Activity", never "failed"', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new NoAnswer())) });
    s.recover.mockRejectedValue(new NoAnswer());
    await s.press(s.confirm());
    await s.wait(RESULT_POLL_LIMIT_MS - 1);
    expect(screen.queryByText(/Outcome unknown — check Activity/)).not.toBeInTheDocument();
    await s.wait(1);
    expect(s.recover).toHaveBeenCalledTimes(RESULT_POLL_LIMIT_MS / RESULT_POLL_MS + 1);
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('Outcome unknown — check Activity');
    expect(s.dialog).not.toHaveTextContent(/failed/i);
    expect(within(s.dialog).getByRole('button', { name: 'Check again' })).toHaveFocus();
    await s.wait(RESULT_POLL_MS * 10);
    expect(s.recover).toHaveBeenCalledTimes(RESULT_POLL_LIMIT_MS / RESULT_POLL_MS + 1);

    await s.press(within(s.dialog).getByRole('button', { name: 'Close' }));
    expect(s.onUnresolved).toHaveBeenCalledWith(s.run.mock.calls[0]![0]);
    expect(s.onCancel).not.toHaveBeenCalled();
  });

  it('retries with the same operation id (§1) and keeps buttons off while checking', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(new NoAnswer());
    s.recover.mockRejectedValue(notKnown());
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('The console has no record of this request');
    expect(s.dialog).toHaveTextContent('Trying again is safe');
    await s.press(s.confirm());
    expect(s.run).toHaveBeenCalledTimes(2);
    expect(s.run.mock.calls[1]![0]).toBe(s.run.mock.calls[0]![0]);
    expect(s.onDone).toHaveBeenCalledTimes(1);
  });

  it('after a lost answer, a 409 on the retry is our own run: it polls instead of saying busy', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(new NoAnswer()).mockRejectedValueOnce(inProgress());
    s.recover.mockRejectedValueOnce(notKnown()).mockRejectedValueOnce(inProgress()).mockResolvedValueOnce(applyResult());
    await s.press(s.confirm());
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('status')).toHaveTextContent('Checking the result…');
    expect(within(s.dialog).getByRole('button', { name: 'Apply' })).toBeDisabled();
    // Checking can be left (Task 9 I1); the operation itself cannot be cancelled.
    expect(within(s.dialog).queryByRole('button', { name: 'Cancel' })).toBeNull();
    expect(within(s.dialog).getByRole('button', { name: 'Close' })).toBeEnabled();
    await s.wait(RESULT_POLL_MS);
    expect(s.onDone).toHaveBeenCalledTimes(1);
  });

  it('a POST that never answers turns into "Checking the result…" at its deadline (Task 9 I1)', async () => {
    const s = setup({ run: vi.fn<Run>(() => new Promise<ApplyResult>(() => undefined)) });
    let answer: (result: ApplyResult) => void = () => {};
    s.recover.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    await s.press(s.confirm());
    await s.wait(APPLY_REQUEST_TIMEOUT_MS - 1);
    expect(s.recover).not.toHaveBeenCalled();
    expect(within(s.dialog).getByRole('status')).toHaveTextContent('Apply in progress');
    await s.wait(1);
    expect(within(s.dialog).getByRole('status')).toHaveTextContent('Checking the result…');
    expect(s.recover).toHaveBeenCalledWith(s.run.mock.calls[0]![0]);
    expect(s.dialog).not.toHaveTextContent(/failed/i);
    await act(async () => answer(applyResult({ state: 'unknown' })));
    expect(s.onDone).toHaveBeenCalledWith(expect.objectContaining({ state: 'unknown' }));
  });

  it('a look-up that never answers still ends in "Outcome unknown" at 60 s by the clock (Task 9 I1)', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new NoAnswer())) });
    s.recover.mockImplementation(() => new Promise<ApplyResult>(() => undefined));
    await s.press(s.confirm());
    await s.wait(RESULT_POLL_LIMIT_MS - 1);
    expect(within(s.dialog).getByRole('status')).toHaveTextContent('Checking the result…');
    // The last look-up at 60 s gets what is left of the window: a millisecond.
    await s.wait(2);
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('Outcome unknown — check Activity');
    expect(s.recover.mock.calls.length).toBeLessThan(RESULT_POLL_LIMIT_MS / RESULT_POLL_MS);
    const calls = s.recover.mock.calls.length;
    await s.wait(RESULT_POLL_MS * 10);
    expect(s.recover).toHaveBeenCalledTimes(calls);
  });

  it('Close while checking stops polling and hands the operation id to the page (Task 9 I1)', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new NoAnswer())) });
    s.recover.mockRejectedValue(inProgress());
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('status')).toHaveTextContent('Checking the result…');
    await s.press(within(s.dialog).getByRole('button', { name: 'Close' }));
    expect(s.onUnresolved).toHaveBeenCalledWith(s.run.mock.calls[0]![0]);
    expect(s.onCancel).not.toHaveBeenCalled();
    const calls = s.recover.mock.calls.length;
    await s.wait(RESULT_POLL_MS * 5);
    expect(s.recover).toHaveBeenCalledTimes(calls);
  });

  it('Escape while checking also leaves with the operation id', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new NoAnswer())) });
    s.recover.mockRejectedValue(inProgress());
    await s.press(s.confirm());
    fireEvent.keyDown(s.dialog, { key: 'Escape' });
    await s.wait();
    expect(s.onUnresolved).toHaveBeenCalledWith(s.run.mock.calls[0]![0]);
  });

  it('unmounting while checking stops polling (Task 9 M9)', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new NoAnswer())) });
    s.recover.mockRejectedValue(inProgress());
    await s.press(s.confirm());
    const calls = s.recover.mock.calls.length;
    cleanup();
    await s.wait(RESULT_POLL_MS * 5);
    expect(s.recover).toHaveBeenCalledTimes(calls);
  });

  it('a second dialog gets a new operation id (Task 9 M9)', async () => {
    const first = setup();
    await first.press(first.confirm());
    cleanup();
    const second = setup();
    await second.press(second.confirm());
    expect(second.run.mock.calls[0]![0]).toMatch(UUID);
    expect(second.run.mock.calls[0]![0]).not.toBe(first.run.mock.calls[0]![0]);
  });

  it('a 409 on the retry whose look-up is 404 is someone else\'s operation (Task 9 M9)', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(new NoAnswer()).mockRejectedValueOnce(inProgress());
    s.recover.mockRejectedValue(notKnown());
    await s.press(s.confirm());
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('Another apply or rollback is running.');
    expect(s.onDone).not.toHaveBeenCalled();
  });

  it('a JSON 5xx whose look-up is 404 shows that refusal, not the generic "no record" (Task 9 M1)', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new ApiError(500, 'brand_new_failure', 'x', {}))) });
    s.recover.mockRejectedValue(notKnown());
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('The console refused the request (brand_new_failure). Nothing was written.');
    expect(s.dialog).toHaveTextContent('Trying again is safe');
  });
});

describe('ApplyDialog refusals', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(endFakeTimers);

  it('a first 409 is another operation: it says so and does not poll', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(inProgress())) });
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('Another apply or rollback is running.');
    expect(s.recover).not.toHaveBeenCalled();
    expect(s.confirm()).toBeEnabled();
  });

  it('a JSON 5xx refusal from the contract list says nothing was written and does not poll', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new ApiError(503, 'gateway_unreachable', 'x', {}))) });
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('Nothing was written.');
    expect(s.recover).not.toHaveBeenCalled();
  });

  it('a 429 lockout shows the wait, keeps the dialog open and Apply off until it is over (§3)', async () => {
    const s = setup();
    s.run
      .mockRejectedValueOnce(new ApiError(403, 'reauth_required', 'x', {}))
      .mockRejectedValueOnce(new ApiError(429, 'login_locked', 'x', {}, 30));
    await s.press(s.confirm());
    const password = within(s.dialog).getByLabelText('Password');
    fireEvent.change(password, { target: { value: 'wrong' } });
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('Too many failed attempts. Try again in 30 seconds.');
    expect(password).toHaveValue('');
    expect(password).toHaveFocus();
    fireEvent.change(password, { target: { value: 'right' } });
    expect(s.confirm()).toBeDisabled();
    await s.wait(30_000);
    expect(s.confirm()).toBeEnabled();
    expect(s.onCancel).not.toHaveBeenCalled();
  });

  it('a wrong password is cleared, marked invalid and focused again', async () => {
    const s = setup();
    s.run
      .mockRejectedValueOnce(new ApiError(403, 'reauth_required', 'x', {}))
      .mockRejectedValueOnce(new ApiError(403, 'reauth_failed', 'x', {}));
    await s.press(s.confirm());
    const password = within(s.dialog).getByLabelText('Password');
    expect(password).toHaveFocus();
    fireEvent.change(password, { target: { value: 'wrong' } });
    await s.press(s.confirm());
    expect(s.run.mock.calls[1]![1]).toEqual({ password: 'wrong' });
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('The password is incorrect.');
    expect(password).toHaveValue('');
    expect(password).toHaveAttribute('aria-invalid', 'true');
    expect(password).toHaveFocus();
  });

  it('a 409 RESTART_REQUIRED shows the pointers and the explicit write-only choice', async () => {
    const s = setup({ kind: 'rollback', confirmLabel: 'Roll back', title: 'Roll back the live gateway?' });
    s.run.mockRejectedValueOnce(
      new ApiError(409, 'RESTART_REQUIRED', 'x', {
        errors: [{ code: 'RESTART_REQUIRED', pointer: '/spec/listeners/0/address', message: 'm' }],
      }),
    );
    await s.press(s.confirm());
    expect(within(s.dialog).getByText('/spec/listeners/0/address')).toBeInTheDocument();
    expect(s.confirm()).toBeDisabled();
    fireEvent.click(within(s.dialog).getByRole('checkbox', { name: 'Write file, restart pending' }));
    await s.press(s.confirm());
    expect(s.run.mock.calls[1]![1]).toEqual({ acknowledgeRestart: true });
  });

  it('a refusal moves focus to the alert, so keyboard users stay in the dialog (Task 9 M7)', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'x', {}));
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveFocus();
  });

  it('a CONFIG_INVALID on Rollback says the revision, not the draft, is no longer valid (Task 9 M2)', async () => {
    const s = setup({ kind: 'rollback', confirmLabel: 'Roll back', title: 'Roll back the live gateway?' });
    s.run.mockRejectedValueOnce(new ApiError(422, 'CONFIG_INVALID', 'x', { errors: [] }));
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent(
      'This revision is no longer valid for the running gateway. Nothing was written.',
    );
    expect(s.dialog).not.toHaveTextContent('The draft is not valid');
  });

  it('a 412 on Rollback names the applied configuration, not the draft', async () => {
    const s = setup({ kind: 'rollback', confirmLabel: 'Roll back', title: 'Roll back the live gateway?' });
    s.run.mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'x', {}));
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('The applied configuration changed');
  });

  it('a 422 lists the problems with their pointers', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(
      new ApiError(422, 'CONFIG_INVALID', 'x', { errors: [{ code: 'TLS_UNAVAILABLE', pointer: '/spec/listeners/0/tls', message: 'cannot read' }] }),
    );
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('The draft is not valid.');
    expect(within(s.dialog).getByText('/spec/listeners/0/tls')).toBeInTheDocument();
  });

  it('a validator timeout (504 gatewayd_timeout) is a refusal: its own copy, no polling (Task 5 C1)', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new ApiError(504, 'gatewayd_timeout', 'x', {}))) });
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('The validator (gatewayd check) did not answer in time. Nothing was written.');
    expect(s.recover).not.toHaveBeenCalled();
  });

  it('lists invalid_request items without an empty code (Task 5 C4)', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(new ApiError(400, 'invalid_request', 'x', { errors: [{ pointer: '/operation_id', message: 'bad id' }] }));
    await s.press(s.confirm());
    const item = within(s.dialog).getByText('/operation_id').closest('li')!;
    expect(item).toHaveTextContent('/operation_id bad id');
    expect(item).not.toHaveTextContent('()');
  });

  it('a 409 operation_conflict after a lost answer is a refusal, not our run and not unknown (contract §7)', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(new NoAnswer()).mockRejectedValueOnce(new ApiError(409, 'operation_conflict', 'x', {}));
    s.recover.mockRejectedValueOnce(notKnown());
    await s.press(s.confirm());
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('This request id was already used for another kind of operation.');
    expect(s.recover).toHaveBeenCalledTimes(1);
    expect(s.onDone).not.toHaveBeenCalled();
  });

  it('an unmapped refusal names its code and that nothing was written', async () => {
    const s = setup();
    s.run.mockRejectedValueOnce(new ApiError(409, 'something_new', 'detail with a value', {}));
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('The console refused the request (something_new). Nothing was written.');
    expect(s.dialog).not.toHaveTextContent('detail with a value');
  });

  it('a lost session ends quietly: no message, no polling', async () => {
    const s = setup({ run: vi.fn<Run>(async () => Promise.reject(new ApiError(401, 'unauthorized', 'x', {}))) });
    await s.press(s.confirm());
    expect(within(s.dialog).getByRole('alert')).toHaveTextContent('');
    expect(s.recover).not.toHaveBeenCalled();
  });
});

describe('ApplyDialog focus', () => {
  function Host({ run }: { run: Run }) {
    const [open, setOpen] = useState(false);
    return (
      <>
        <button type="button" onClick={() => setOpen(true)}>
          Open
        </button>
        {open && (
          <ApplyDialog
            isOpen
            title="Apply to the live gateway?"
            body="b"
            confirmLabel="Apply"
            restartPointers={[]}
            run={run}
            recover={async () => applyResult()}
            onDone={() => setOpen(false)}
            onCancel={() => setOpen(false)}
          />
        )}
      </>
    );
  }

  it('starts on Cancel, traps Tab inside and returns focus to the opener on Escape', async () => {
    const user = userEvent.setup();
    render(<Host run={async () => applyResult()} />);
    const opener = screen.getByRole('button', { name: 'Open' });
    await user.click(opener);
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toHaveFocus();
    await user.tab();
    expect(within(dialog).getByRole('button', { name: 'Apply' })).toHaveFocus();
    await user.tab();
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    await vi.waitFor(() => expect(opener).toHaveFocus());
  });

  it('cannot be dismissed while the request runs', async () => {
    const user = userEvent.setup();
    let answer: (result: ApplyResult) => void = () => {};
    render(<Host run={() => new Promise((resolve) => (answer = resolve))} />);
    await user.click(screen.getByRole('button', { name: 'Open' }));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    expect(within(dialog).getByRole('status')).toHaveTextContent('Apply in progress: Validating → Writing → Reloading → Verifying');
    await user.keyboard('{Escape}');
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();
    await act(async () => answer(applyResult()));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  });
});

describe('ApplyDialog when the session ends (final review I2)', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(endFakeTimers);

  const wait = (ms = 0) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

  /** The dialog inside <Activity>, as ConsoleRoot holds the console while the user signs in again. */
  function held(props: Partial<ApplyDialogProps> = {}) {
    const all: ApplyDialogProps = {
      isOpen: true,
      title: 'Apply to the live gateway?',
      body: '1 change will be written to the live file and the gateway will reload.',
      confirmLabel: 'Apply',
      restartPointers: [],
      run: vi.fn<Run>(async () => applyResult()),
      recover: vi.fn<Recover>(async () => applyResult()),
      onDone: vi.fn(),
      onCancel: vi.fn(),
      onUnresolved: vi.fn(),
      ...props,
    };
    const ui = (shown: boolean) => (
      <Activity mode={shown ? 'visible' : 'hidden'}>
        <ApplyDialog {...all} />
      </Activity>
    );
    const view = render(ui(true));
    const dialog = screen.getByRole('alertdialog', { name: all.title });
    const button = (name: string) => within(dialog).getByRole('button', { name, hidden: true });
    return {
      ...all,
      run: all.run as ReturnType<typeof vi.fn<Run>>,
      recover: all.recover as ReturnType<typeof vi.fn<Recover>>,
      onDone: all.onDone as ReturnType<typeof vi.fn>,
      dialog,
      button,
      hide: () => act(async () => void view.rerender(ui(false))),
      show: () => act(async () => void view.rerender(ui(true))),
    };
  }

  it('a POST answered 401 leaves the dialog usable: nothing ran, Cancel and Apply work again', async () => {
    const h = held({ run: vi.fn<Run>(async () => Promise.reject(new ApiError(401, 'unauthenticated', 'x', {}))) });
    fireEvent.click(h.button('Apply'));
    await wait();
    await h.hide();
    await h.show();
    expect(h.button('Cancel')).toBeEnabled();
    expect(h.button('Apply')).toBeEnabled();
    expect(within(h.dialog).getByRole('status', { hidden: true })).toHaveTextContent('');
    expect(h.recover).not.toHaveBeenCalled();
    fireEvent.click(h.button('Cancel'));
    expect(h.onCancel).toHaveBeenCalled();
  });

  it('a 401 that hides the console before the POST answer arrives still leaves the dialog usable', async () => {
    let reject: (error: unknown) => void = () => {};
    const h = held({ run: vi.fn<Run>(() => new Promise((_, no) => (reject = no))) });
    fireEvent.click(h.button('Apply'));
    await wait();
    await h.hide();
    await act(async () => reject(new ApiError(401, 'unauthenticated', 'x', {})));
    await h.show();
    expect(h.button('Cancel')).toBeEnabled();
    expect(h.recover).not.toHaveBeenCalled();
  });

  it('an answer that arrives while the console is hidden is not lost: shown again, it looks up the stored result', async () => {
    let answer: (result: ApplyResult) => void = () => {};
    const h = held({ run: vi.fn<Run>(() => new Promise((resolve) => (answer = resolve))) });
    fireEvent.click(h.button('Apply'));
    await wait();
    const id = h.run.mock.calls[0]![0];
    await h.hide();
    await act(async () => answer(applyResult({ state: 'active' })));
    expect(h.onDone).not.toHaveBeenCalled();
    h.recover.mockResolvedValueOnce(applyResult({ state: 'active', operation_id: id }));
    await h.show();
    await wait();
    expect(h.recover).toHaveBeenCalledWith(id);
    expect(h.onDone).toHaveBeenCalledTimes(1);
    expect(h.onDone).toHaveBeenCalledWith(expect.objectContaining({ state: 'active' }));
  });

  it('shown again while the POST still runs, it polls (409) until the stored result is there, and reports it once', async () => {
    let answer: (result: ApplyResult) => void = () => {};
    const h = held({ run: vi.fn<Run>(() => new Promise((resolve) => (answer = resolve))) });
    fireEvent.click(h.button('Apply'));
    await wait();
    await h.hide();
    h.recover.mockRejectedValueOnce(inProgress()).mockResolvedValueOnce(applyResult({ state: 'rejected' }));
    await h.show();
    await wait();
    expect(within(h.dialog).getByRole('status', { hidden: true })).toHaveTextContent('Checking the result…');
    await act(async () => answer(applyResult({ state: 'rejected' })));
    expect(h.onDone).not.toHaveBeenCalled();
    await wait(RESULT_POLL_MS);
    expect(h.onDone).toHaveBeenCalledTimes(1);
  });

  it('a look-up answered 401 says the outcome is unknown, and looks again once the console is shown', async () => {
    const h = held({ run: vi.fn<Run>(async () => Promise.reject(new NoAnswer())) });
    h.recover.mockRejectedValueOnce(new ApiError(401, 'unauthenticated', 'x', {}));
    fireEvent.click(h.button('Apply'));
    await wait();
    expect(within(h.dialog).getByRole('alert', { hidden: true })).toHaveTextContent('Outcome unknown — check Activity');
    expect(within(h.dialog).getByRole('status', { hidden: true })).not.toHaveTextContent('Checking the result…');
    await h.hide();
    h.recover.mockResolvedValueOnce(applyResult({ state: 'active' }));
    await h.show();
    await wait();
    expect(h.recover).toHaveBeenCalledTimes(2);
    expect(h.onDone).toHaveBeenCalledWith(expect.objectContaining({ state: 'active' }));
  });
});
