import { act, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fakeManagedApi, meWith, OTHER_SET_ID, SET_ID } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';
import type { ManagedRole } from '../../managed/types';
import { roleLabel, roleName } from './roleLabel';

/** A role string the server sent that is not one of ours: it must never reach an object lookup that finds a prototype member. */
const HOSTILE = ['__proto__', 'constructor', 'toString', 'hasOwnProperty', 'requires', 'none'];
const asRole = (text: string) => text as ManagedRole;

afterEach(() => vi.restoreAllMocks());

describe('role words of strings the server sent', () => {
  it.each(HOSTILE)('roleName shows %s as cleaned text, never a member of the word table', (text) => {
    expect(roleName(text)).toBe(text);
  });

  it('keeps our own word for the four known roles', () => {
    expect([roleName('viewer'), roleName('editor'), roleName('publisher'), roleName('admin')]).toEqual(['Viewer', 'Editor', 'Publisher', 'Admin']);
  });

  it.each(HOSTILE)('roleLabel of a set whose role is %s returns text', (text) => {
    const me = meWith(asRole(text));
    expect(typeof roleLabel(me, SET_ID)).toBe('string');
    expect(roleLabel(me, SET_ID)).toBe(text);
  });
});

describe('pages with a role the server named that is not ours', () => {
  it.each(['__proto__', 'constructor'])('the set list, the header and the overview render %s as text', async (text) => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const api = fakeManagedApi({ getMe: async () => meWith(asRole(text), { set_roles: [{ set_id: SET_ID, name: 'payments', role: asRole(text) }, { set_id: OTHER_SET_ID, name: 'search', role: 'viewer' }] }) });
    const list = renderManaged('/', api);
    const table = await screen.findByRole('table', { name: 'Deployment sets you can see' });
    expect(within(within(table).getAllByRole('row')[1]!).getByText(text)).toBeInTheDocument();
    list.unmount();
    renderManaged('/sets/payments/', api);
    expect(await screen.findByRole('heading', { name: 'payments' })).toBeInTheDocument();
    expect(await screen.findByText(`Your role: ${text}`)).toBeInTheDocument();
    expect(screen.getByText('Your role on this set').nextElementSibling).toHaveTextContent(text);
    expect(error).not.toHaveBeenCalled();
  });
});

describe('set overview with a polled set answer that is not a set', () => {
  it.each([
    ['an empty object', {}],
    ['plain text', 'upstream error'],
    ['a list', []],
    ['a record without a name', { id: SET_ID, generation: 9 }],
    ['a generation that is text', { id: SET_ID, name: 'payments', generation: '9', draft_version: 1 }],
  ])('keeps the set it started with when the answer is %s', async (_label, answer) => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const api = fakeManagedApi({ getSet: async () => answer as never });
    renderManaged('/sets/payments/', api);
    expect(await screen.findByRole('heading', { name: 'payments' })).toBeInTheDocument();
    // The polled answers set state; waiting for them inside act keeps those updates from landing outside it,
    // which React reports through console.error only when the machine is slow enough for them to arrive late.
    await act(async () => {
      await vi.waitFor(() => expect(api.getSet).toHaveBeenCalled());
      await vi.waitFor(() => expect(api.listNodes).toHaveBeenCalled());
    });
    await act(async () => undefined);
    expect(screen.getByText('Draft version').nextElementSibling).toHaveTextContent('3');
    expect(api.listNodes.mock.calls.every((call) => call[0] === SET_ID)).toBe(true);
    expect(document.body).not.toHaveTextContent('[object Object]');
    expect(error).not.toHaveBeenCalled();
  });
});
