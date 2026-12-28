import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { actionLabel, detailEntries, readAuditPage } from './auditView';
import { auditItem, fakeManagedApi, meWith, OTHER_SET_ID, SET_ID } from '../../test/fakeManagedApi';
import { exampleDraftReads } from '../../test/exampleDraft';
import { renderManaged } from '../../test/renderManaged';

const ROLLOUT = '33333333-3333-4333-8333-333333333333';
const HOSTILE = '<img src=x onerror=alert(1)>';
/** An answer of the audit endpoint that is not shaped like one. */
const page = (items: unknown, next_before: unknown = null) => ({ items, next_before }) as never;

describe('audit view helpers', () => {
  it('labels known actions and shows unknown ones raw', () => {
    expect(actionLabel('revision.publish')).toBe('Revision published');
    expect(actionLabel('deployment_set.policy_update')).toBe('Rollout policy changed');
    expect(actionLabel('weird.thing')).toBe('weird.thing');
    expect(actionLabel('constructor')).toBe('constructor');
    expect(actionLabel('__proto__')).toBe('__proto__');
  });

  it('turns details into labelled values, links generations and rollouts, and masks secrets', () => {
    const entries = detailEntries({ generation: 5, rollout_id: ROLLOUT, forced: true, codes: ['A', 'B'], api_key: 'k', rollback_of: -1, odd: { a: 1 } });
    const byKey = Object.fromEntries(entries.map((e) => [e.key, e]));
    expect(byKey.generation).toMatchObject({ label: 'Generation', value: { kind: 'generation', generation: 5 } });
    expect(byKey.rollout_id!.value).toEqual({ kind: 'rollout', id: ROLLOUT });
    expect(byKey.forced!.value).toEqual({ kind: 'text', text: 'Yes' });
    expect(byKey.codes!.value).toEqual({ kind: 'text', text: 'A, B' });
    expect(byKey.api_key!.value).toEqual({ kind: 'text', text: '••• masked' });
    expect(byKey.rollback_of!.value.kind).toBe('text');
    expect(byKey.odd).toMatchObject({ label: 'odd', known: false, value: { kind: 'text', text: '{"a":1}' } });
  });

  it('masks a secret-looking key at any depth, and links only a real generation and a real rollout id', () => {
    const entries = detailEntries({ nested: { password: 'p', fine: 1 }, secret_list: ['a'], generation: '5', rollout_id: 'not-a-uuid', rollback_of: 4.5, rollout: ROLLOUT });
    const byKey = Object.fromEntries(entries.map((e) => [e.key, e.value]));
    expect(byKey.nested).toEqual({ kind: 'text', text: '{"password":"••• masked","fine":1}' });
    expect(byKey.secret_list).toEqual({ kind: 'text', text: '••• masked' });
    expect(byKey.generation).toEqual({ kind: 'text', text: '5' });
    expect(byKey.rollout_id).toEqual({ kind: 'text', text: 'not-a-uuid' });
    expect(byKey.rollback_of).toEqual({ kind: 'text', text: '4.5' });
    expect(byKey.rollout).toEqual({ kind: 'rollout', id: ROLLOUT });
  });

  it.each([null, undefined, 'x', 5, ['a']])('has no entries for details that are %j', (details) => {
    expect(detailEntries(details)).toEqual([]);
  });

  it('reads a page of rows of any shape: it drops what is not a row and ignores a cursor that is not a position', () => {
    const read = readAuditPage({ items: [null, 5, 'x', {}, { id: 'a' }, { id: 1.5 }, { id: 3, actor: 7, details: [], role: 4, request_id: null }, auditItem(2)], next_before: '9' });
    expect(read.items.map((r) => r.id)).toEqual([3, 2]);
    expect(read.items[0]).toMatchObject({ actor: '', role: null, details: {}, request_id: '', action: '', result: '', ts: null, set_id: null });
    expect(read.next_before).toBeNull();
    expect(readAuditPage({ items: [], next_before: 0 }).next_before).toBeNull();
    expect(readAuditPage({ items: [], next_before: 7 }).next_before).toBe(7);
  });

  it.each([null, 'x', 5, [], {}, { items: 'x' }, { items: { length: 1 } }])('does not take %j for a page', (answer) => {
    expect(() => readAuditPage(answer)).toThrow();
  });
});

describe('Activity', () => {
  it('lists the audit trail of this set with friendly labels, set names, results and request ids', async () => {
    const api = fakeManagedApi({
      listAudit: async () => ({ items: [auditItem(2, { result: 'denied' }), auditItem(1, { action: 'weird.thing', set_id: OTHER_SET_ID, result: 'ok' })], next_before: null }),
    });
    renderManaged('/sets/payments/activity', api);
    const table = await screen.findByRole('table', { name: 'Audit trail, newest first' });
    const rows = within(table).getAllByRole('row');
    expect(within(rows[1]!).getByText('Revision published')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('payments')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('Denied')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('Publisher')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('44444444')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('weird.thing')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('search')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('OK')).toBeInTheDocument();
    // The user's own read carries only the abort signal, so no poll mark.
    expect(api.listAudit.mock.calls).toEqual([[{ set_id: SET_ID, before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) }]]);
    expect(screen.getByText(/Sign-ins and sign-outs are in your identity provider/)).toBeInTheDocument();
  });

  it('widens to every visible set, applies filters with the query parameters, and pages with before', async () => {
    const api = fakeManagedApi({
      listAudit: async (query) => (query?.before === 2 ? { items: [auditItem(1)], next_before: null } : { items: [auditItem(3), auditItem(2)], next_before: 2 }),
    });
    const { user } = renderManaged('/sets/payments/activity', api);
    await screen.findByRole('table');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Show' }), 'all');
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) }));
    await user.selectOptions(screen.getByRole('combobox', { name: 'Action' }), 'revision.publish');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Result' }), 'ok');
    await user.type(screen.getByRole('textbox', { name: 'Actor' }), ' pat ');
    // Nothing is asked until the filters are applied.
    expect(api.listAudit).toHaveBeenLastCalledWith({ before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) });
    await user.click(screen.getByRole('button', { name: 'Apply filters' }));
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ action: 'revision.publish', actor: 'pat', result: 'ok', before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) }));
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ action: 'revision.publish', actor: 'pat', result: 'ok', before: 2, limit: 50 }, { signal: expect.any(AbortSignal) }));
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(4);
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) }));
    expect(screen.getByRole('textbox', { name: 'Actor' })).toHaveValue('');
    // Every read of the page is the user's own.
    expect(api.listAudit.mock.calls.every((call) => call.length === 2 && call[1].poll === undefined)).toBe(true);
  });

  it('goes back to this set when the scope is switched back', async () => {
    const api = fakeManagedApi();
    const { user } = renderManaged('/sets/payments/activity', api);
    await screen.findByRole('table');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Show' }), 'all');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Show' }), 'set');
    await waitFor(() => expect(api.listAudit).toHaveBeenLastCalledWith({ set_id: SET_ID, before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) }));
  });

  it('reads again on Refresh and on Try again, as the user, and keeps the rows it has when that fails', async () => {
    let down = false;
    const api = fakeManagedApi({
      listAudit: async () => {
        if (down) throw new ApiError(503, 'database_unavailable', 'x', { request_id: 'rq-8' });
        return { items: [auditItem(1)], next_before: null };
      },
    });
    const { user } = renderManaged('/activity', api);
    await screen.findByRole('table');
    down = true;
    await user.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('rq-8');
    // The rows of the last good read stay, marked as of that time.
    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(screen.getByText(/^As of/)).toBeInTheDocument();
    down = false;
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(api.listAudit).toHaveBeenCalledTimes(3);
    expect(api.listAudit.mock.calls.every((call) => call.length === 2 && call[1].poll === undefined)).toBe(true);
  });

  it('keeps the rows and says so when Load more fails', async () => {
    const api = fakeManagedApi({
      listAudit: async (query) => {
        if (query?.before) throw new ApiError(502, 'control_plane_unreachable', 'x', { request_id: 'rq-9' });
        return { items: [auditItem(3), auditItem(2)], next_before: 2 };
      },
    });
    const { user } = renderManaged('/activity', api);
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('rq-9');
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(3);
  });

  it('shows all visible sets at the root, without a scope switch', async () => {
    const api = fakeManagedApi();
    renderManaged('/activity', api);
    await screen.findByRole('table');
    expect(screen.queryByRole('combobox', { name: 'Show' })).toBeNull();
    expect(api.listAudit).toHaveBeenCalledWith({ before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) });
  });

  it('treats 403 forbidden as no access, not as an error', async () => {
    const api = fakeManagedApi({ listAudit: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', { required_role: 'viewer' })) });
    renderManaged('/activity', api);
    expect(await screen.findByText(/has no access to any deployment set, so there is no activity/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByRole('table')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Apply filters' })).toBeNull();
  });

  it('keeps a Refresh button in the no-access state, and shows the trail once a role has been granted', async () => {
    let granted = false;
    const api = fakeManagedApi({
      listAudit: async () => (granted ? { items: [auditItem(9)], next_before: null } : Promise.reject(new ApiError(403, 'forbidden', 'x', { required_role: 'viewer' }))),
    });
    const { user } = renderManaged('/activity', api);
    expect(await screen.findByText(/has no access to any deployment set, so there is no activity/)).toBeInTheDocument();
    const calls = api.listAudit.mock.calls.length;
    granted = true;
    await user.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByRole('table', { name: 'Audit trail, newest first' })).toBeInTheDocument();
    expect(api.listAudit.mock.calls.length).toBeGreaterThan(calls);
    expect(screen.queryByText(/has no access to any deployment set, so there is no activity/)).toBeNull();
  });

  it('shows a 403 with another code, and any other failure, as a problem card with the request id', async () => {
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => Promise.reject(new ApiError(403, 'step_up_required', 'x', { request_id: 'rq-4' })) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('rq-4');
    expect(screen.queryByText(/has no access to any deployment set/)).toBeNull();
    cleanup();
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => Promise.reject(new ApiError(503, 'database_unavailable', 'x', { request_id: 'rq-5' })) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('rq-5');
    expect(screen.queryByText(/has no access to any deployment set/)).toBeNull();
  });

  it('shows an empty result as no match', async () => {
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => ({ items: [], next_before: null }) }));
    expect(await screen.findByText('No activity matches.')).toBeInTheDocument();
    expect(screen.queryByRole('table')).toBeNull();
  });

  it.each([
    ['null', null],
    ['text', 'nope'],
    ['a list', []],
    ['items that are not a list', { items: 'x', next_before: null }],
  ])('says the answer cannot be read, and does not fail, for an answer that is %s', async (_name, answer) => {
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => answer as never }));
    expect(await screen.findByRole('alert')).toHaveTextContent('an answer the console cannot read');
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
    expect(screen.queryByText('No activity matches.')).toBeNull();
  });

  it('skips rows that are not rows and shows rows with fields of the wrong type as dashes, never as a failure', async () => {
    const broken = [null, 7, 'x', { id: 'a' }, { id: 5, ts: 12, actor: { a: 1 }, role: 3, action: null, set_id: 9, result: [], request_id: 4, details: 'x' }, auditItem(4)];
    const { user } = renderManaged('/activity', fakeManagedApi({ listAudit: async () => page(broken) }));
    const table = await screen.findByRole('table');
    expect(within(table).getAllByRole('row')).toHaveLength(3);
    const row = within(table).getAllByRole('row')[1]!;
    expect(within(row).getAllByText('—').length).toBeGreaterThanOrEqual(5);
    // Its drawer opens too, with no details.
    await user.click(within(row).getByRole('button', { name: /Details of/ }));
    expect(await within(await screen.findByRole('dialog')).findByText('No details were recorded.')).toBeInTheDocument();
  });

  it('does not offer "Load more" for a cursor that is not a position', async () => {
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => page([auditItem(1)], 'next') }));
    await screen.findByRole('table');
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });

  it('renders actors and unknown actions as text, never as markup', async () => {
    const api = fakeManagedApi({ listAudit: async () => ({ items: [auditItem(1, { actor: HOSTILE, action: HOSTILE, result: HOSTILE as never, role: HOSTILE })], next_before: null }) });
    const { container } = renderManaged('/activity', api);
    await screen.findByRole('table');
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(screen.getAllByText(HOSTILE).length).toBeGreaterThanOrEqual(3);
    // An unknown result is a neutral badge with the raw text.
    expect(within(screen.getByRole('table')).getByText(HOSTILE, { selector: 'span span' })).toBeInTheDocument();
  });

  it('replaces control and bidirectional characters in an actor and cuts a long one', async () => {
    const actor = `ev‮il${'x'.repeat(600)}`;
    renderManaged('/activity', fakeManagedApi({ listAudit: async () => ({ items: [auditItem(1, { actor })], next_before: null }) }));
    const table = await screen.findByRole('table');
    expect(table.textContent).not.toContain('‮');
    expect(table.textContent).toContain('ev�il');
    expect(within(table).getByRole('button', { name: 'Show all' })).toBeInTheDocument();
  });

  it('opens a drawer with labelled details, masked secrets and links to the revision and rollout', async () => {
    const row = auditItem(1, { details: { generation: 5, rollout_id: ROLLOUT, forced: true, token: 'sekrit' } });
    const { user } = renderManaged('/sets/payments/activity', fakeManagedApi({ listAudit: async () => ({ items: [row], next_before: null }) }));
    await user.click(await screen.findByRole('button', { name: 'Details of Revision published' }));
    const dialog = await screen.findByRole('dialog', { name: 'Audit entry' });
    expect(within(dialog).getByRole('link', { name: '5' })).toHaveAttribute('href', '/sets/payments/configuration/revisions/5');
    expect(within(dialog).getByRole('link', { name: ROLLOUT })).toHaveAttribute('href', `/sets/payments/configuration/rollouts/${ROLLOUT}`);
    expect(within(dialog).getByText('Forced')).toBeInTheDocument();
    expect(within(dialog).getByText('Yes')).toBeInTheDocument();
    expect(within(dialog).getByText('Generation')).toBeInTheDocument();
    expect(within(dialog).getByText('••• masked')).toBeInTheDocument();
    expect(dialog.textContent).not.toContain('sekrit');
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('closes the drawer with Escape and puts the focus back on the Details button that opened it', async () => {
    const { user } = renderManaged('/sets/payments/activity', fakeManagedApi());
    const button = await screen.findByRole('button', { name: 'Details of Revision published' });
    await user.click(button);
    const dialog = await screen.findByRole('dialog', { name: 'Audit entry' });
    // The drawer takes the focus when it opens: the Close button.
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Details of Revision published' })).toHaveFocus());
  });

  it('follows a link to a revision of this set inside the page, without leaving it', async () => {
    const row = auditItem(1, { details: { generation: 5 } });
    const { user, router } = renderManaged('/sets/payments/activity', fakeManagedApi({ listAudit: async () => ({ items: [row], next_before: null }) }));
    await user.click(await screen.findByRole('button', { name: /Details of/ }));
    await user.click(within(await screen.findByRole('dialog')).getByRole('link', { name: '5' }));
    expect(router.state.location.pathname).toBe('/sets/payments/configuration/revisions/5');
  });

  it('shows the key and value of a detail it has no label for as plain text, cleaned', async () => {
    const row = auditItem(1, { details: { [`odd‮name`]: HOSTILE, generation: 'not a number', password_hint: 'hunter2' } });
    const { user, container } = renderManaged('/activity', fakeManagedApi({ listAudit: async () => ({ items: [row], next_before: null }) }));
    await user.click(await screen.findByRole('button', { name: /Details of/ }));
    const dialog = await screen.findByRole('dialog');
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(within(dialog).getByText(HOSTILE)).toBeInTheDocument();
    expect(dialog.textContent).toContain('odd�name');
    expect(dialog.textContent).not.toContain('‮');
    expect(dialog.textContent).not.toContain('hunter2');
    expect(within(dialog).queryByRole('link')).toBeNull();
  });

  it('shows the request id of a row in full, copyable, in the drawer', async () => {
    const { user } = renderManaged('/activity', fakeManagedApi({ listAudit: async () => ({ items: [auditItem(1)], next_before: null }) }));
    await user.click(await screen.findByRole('button', { name: /Details of/ }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('44444444-4444-4444-8444-444444444444')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Copy request id' })).toBeInTheDocument();
  });

  it('links to another set with a full URL when the row belongs to a different set', async () => {
    const row = auditItem(1, { set_id: OTHER_SET_ID, details: { generation: 2 } });
    const { user } = renderManaged('/activity', fakeManagedApi({ listAudit: async () => ({ items: [row], next_before: null }) }));
    await user.click(await screen.findByRole('button', { name: /Details of/ }));
    expect(within(await screen.findByRole('dialog')).getByRole('link', { name: '2' })).toHaveAttribute('href', '/sets/search/configuration/revisions/2');
  });

  it('links to another set with a full URL also from inside a set, and not at all for a set it does not know', async () => {
    const rows = [auditItem(2, { set_id: OTHER_SET_ID, details: { generation: 2 } }), auditItem(1, { set_id: '99999999-9999-4999-8999-999999999999', details: { generation: 3 } }), auditItem(3, { set_id: null, details: { generation: 4 } })];
    const { user } = renderManaged('/sets/payments/activity', fakeManagedApi({ listAudit: async () => ({ items: rows, next_before: null }) }));
    const buttons = await screen.findAllByRole('button', { name: /Details of/ });
    await user.click(buttons[0]!);
    expect(within(await screen.findByRole('dialog')).getByRole('link', { name: '2' })).toHaveAttribute('href', '/sets/search/configuration/revisions/2');
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await user.click(buttons[1]!);
    const unknown = await screen.findByRole('dialog');
    expect(within(unknown).queryByRole('link')).toBeNull();
    expect(within(unknown).getByText('Another deployment set')).toBeInTheDocument();
    expect(within(unknown).getByText('3')).toBeInTheDocument();
    await user.click(within(unknown).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await user.click(buttons[2]!);
    const none = await screen.findByRole('dialog');
    expect(within(none).queryByRole('link')).toBeNull();
    expect(within(none).getByText('None')).toBeInTheDocument();
  });
});

describe('My access', () => {
  it('shows identity, global role and the role on each set, read-only', async () => {
    const api = fakeManagedApi({ ...exampleDraftReads, getMe: async () => meWith('editor', { global_role: 'admin' }) });
    renderManaged('/sets/payments/settings', api);
    expect(await screen.findByRole('heading', { name: 'My access' })).toBeInTheDocument();
    expect(within(screen.getByRole('main')).getByText('Vera Viewer')).toBeInTheDocument();
    expect(screen.getByText('https://idp.example')).toBeInTheDocument();
    expect(screen.getByText('Admin')).toBeInTheDocument();
    const table = screen.getByRole('table', { name: 'Your role on each deployment set' });
    expect(within(table).getByText('payments').closest('tr')).toHaveTextContent('Editor');
    expect(within(table).getByText('search').closest('tr')).toHaveTextContent('Viewer');
    expect(within(screen.getByRole('main')).queryByRole('combobox')).toBeNull();
    expect(within(screen.getByRole('main')).queryByRole('textbox')).toBeNull();
  });

  it('says when there is no global role and no role on any set', async () => {
    renderManaged('/settings', fakeManagedApi({ getMe: async () => meWith(null, { set_roles: [] }) }));
    expect(await screen.findByText('You have no role on any deployment set.')).toBeInTheDocument();
    expect(screen.getByText('None')).toBeInTheDocument();
    expect(screen.queryByRole('table')).toBeNull();
  });

  it('shows a role it does not know as text, and a set role list that is not a list as no role, without failing', async () => {
    renderManaged('/settings', fakeManagedApi({ getMe: async () => meWith('constructor' as never) }));
    const table = await screen.findByRole('table', { name: 'Your role on each deployment set' });
    expect(within(table).getByText('payments').closest('tr')).toHaveTextContent('constructor');
    cleanup();
    renderManaged('/settings', fakeManagedApi({ getMe: async () => meWith('viewer', { set_roles: 'x' as never }) }));
    expect(await screen.findByText('You have no role on any deployment set.')).toBeInTheDocument();
  });

  it('refreshes the roles on request, as the user, and says so', async () => {
    let role: 'viewer' | 'publisher' = 'viewer';
    const api = fakeManagedApi({ getMe: async () => meWith(role) });
    const { user } = renderManaged('/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    role = 'publisher';
    const before = api.getMe.mock.calls.length;
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    expect(await screen.findByText('Your access was refreshed.')).toBeInTheDocument();
    expect(within(screen.getByRole('table')).getByText('payments').closest('tr')).toHaveTextContent('Publisher');
    expect(api.getMe.mock.calls.length).toBe(before + 1);
    // No options at all: the console server counts it as the user's activity.
    expect(api.getMe.mock.calls.at(-1)).toHaveLength(0);
    expect(api.listSets.mock.calls.at(-1)).toHaveLength(0);
  });

  it('says when it could not refresh', async () => {
    let down = false;
    const api = fakeManagedApi({
      getMe: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    const { user } = renderManaged('/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    down = true;
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    expect(await screen.findByText(/could not be refreshed/)).toBeInTheDocument();
    expect(screen.queryByText('Your access was refreshed.')).toBeNull();
  });

  it('keeps the outcome of the click: a later background failure does not turn "refreshed" into "could not be refreshed"', async () => {
    let down = false;
    const api = fakeManagedApi({
      getMe: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    const { user } = renderManaged('/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    await user.click(screen.getByRole('button', { name: 'Refresh my access' }));
    expect(await screen.findByText('Your access was refreshed.')).toBeInTheDocument();
    // Five minutes later the window gets focus again and the roles are read in the background: this time it fails.
    down = true;
    const now = Date.now();
    const clock = vi.spyOn(Date, 'now');
    clock.mockReturnValue(now);
    act(() => void window.dispatchEvent(new Event('blur')));
    clock.mockReturnValue(now + 6 * 60_000);
    act(() => void window.dispatchEvent(new Event('focus')));
    expect(await screen.findByText('Your access information may be out of date. Retrying…')).toBeInTheDocument();
    expect(screen.getByText('Your access was refreshed.')).toBeInTheDocument();
    expect(screen.queryByText(/could not be refreshed/)).toBeNull();
    clock.mockRestore();
  });

  it('says it could not refresh when the click itself failed, and says refreshed after a later click that worked', async () => {
    let down = true;
    const api = fakeManagedApi({
      getMe: async () => {
        if (down && api.getMe.mock.calls.length > 1) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    const { user } = renderManaged('/settings', api);
    await screen.findByRole('heading', { name: 'My access' });
    await user.click(screen.getAllByRole('button', { name: 'Refresh my access' }).at(-1)!);
    expect(await screen.findByText(/could not be refreshed/)).toBeInTheDocument();
    down = false;
    await user.click(screen.getAllByRole('button', { name: 'Refresh my access' }).at(-1)!);
    expect(await screen.findByText('Your access was refreshed.')).toBeInTheDocument();
    expect(screen.queryByText(/could not be refreshed/)).toBeNull();
  });

  it('opens from the account menu, inside a set and outside one', async () => {
    const inside = renderManaged('/sets/payments/', fakeManagedApi());
    await inside.user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await inside.user.click(await screen.findByRole('menuitem', { name: 'My access' }));
    expect(inside.router.state.location.pathname).toBe('/sets/payments/settings');
    expect(await screen.findByRole('heading', { name: 'My access' })).toBeInTheDocument();
    cleanup();
    const root = renderManaged('/', fakeManagedApi());
    await root.user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await root.user.click(await screen.findByRole('menuitem', { name: 'My access' }));
    expect(root.router.state.location.pathname).toBe('/settings');
  });

  it('is reachable from the sidebar of the root and of a set, and so is Activity', async () => {
    renderManaged('/', fakeManagedApi());
    const nav = await screen.findByRole('navigation', { name: 'Main navigation' });
    expect(within(nav).getByRole('link', { name: 'Activity' })).toHaveAttribute('href', '/activity');
    expect(within(nav).getByRole('link', { name: 'Settings' })).toHaveAttribute('href', '/settings');
    cleanup();
    renderManaged('/sets/payments/', fakeManagedApi());
    const setNav = await screen.findByRole('navigation', { name: 'Main navigation' });
    expect(within(setNav).getByRole('link', { name: 'Activity' })).toHaveAttribute('href', '/sets/payments/activity');
    expect(within(setNav).getByRole('link', { name: 'Settings' })).toHaveAttribute('href', '/sets/payments/settings');
  });
});

describe('Activity: nothing here is polled', () => {
  beforeEach(() => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] }));
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('reads the audit trail on opening and on demand only, never by itself', async () => {
    const api = fakeManagedApi();
    renderManaged('/activity', api);
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(api.listAudit).toHaveBeenCalledTimes(1);
    await act(async () => void (await vi.advanceTimersByTimeAsync(10 * 60_000)));
    expect(api.listAudit).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(api.listAudit).toHaveBeenCalledTimes(2);
    expect(api.listAudit.mock.calls.every((call) => call.length === 2 && call[1].poll === undefined)).toBe(true);
  });
});

describe('audit details: values that look like credentials', () => {
  const JWT = 'eyJhbGciOiJFUzI1NiJ9.eyJzdWIiOiJ2ZXJhIn0.c2lnbmF0dXJlc2lnbmF0dXJl';
  const masked = (details: unknown) => Object.fromEntries(detailEntries(details).map((e) => [e.key, e.value]));

  it('masks a bearer string and a JWT under a harmless key, and keeps ordinary text', () => {
    const shown = masked({ note: 'Bearer abc', header: 'authorization: bearer xyz', session: JWT, host: 'gateway-internal.example.org', version: '1.2.3', reason: 'looks fine' });
    expect(shown.note).toEqual({ kind: 'text', text: '••• masked' });
    expect(shown.header).toEqual({ kind: 'text', text: '••• masked' });
    expect(shown.session).toEqual({ kind: 'text', text: '••• masked' });
    expect(shown.host).toEqual({ kind: 'text', text: 'gateway-internal.example.org' });
    expect(shown.version).toEqual({ kind: 'text', text: '1.2.3' });
    expect(shown.reason).toEqual({ kind: 'text', text: 'looks fine' });
  });

  it('masks them nested in objects and lists too, and unknown keys stay displayed', () => {
    const shown = masked({ request: { headers: ['accept', 'Bearer abc'], proof: { jwt: 'eyJhbGciOiJub25lIn0.eyJhIjoxfQ.' } }, unknown_detail: 'plain value' });
    expect(JSON.stringify(shown.request)).toContain('••• masked');
    expect(JSON.stringify(shown.request)).not.toMatch(/abc|eyJ/);
    expect(JSON.stringify(shown.request)).toContain('accept');
    expect(shown.unknown_detail).toEqual({ kind: 'text', text: 'plain value' });
    expect(detailEntries({ unknown_detail: 'x' })[0]).toMatchObject({ label: 'unknown_detail', known: false });
  });

  it('shows the masked marker, not the credential, in the drawer', async () => {
    const api = fakeManagedApi({ listAudit: async () => ({ items: [auditItem(7, { details: { note: 'Bearer abc.def', session: JWT } })], next_before: null }) });
    const { user } = renderManaged('/activity', api);
    await user.click(await screen.findByRole('button', { name: /Details of/ }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getAllByText('••• masked')).toHaveLength(2);
    expect(dialog).not.toHaveTextContent('abc.def');
    expect(dialog).not.toHaveTextContent('eyJ');
  });
});
