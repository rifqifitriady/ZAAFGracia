import { screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import type { ManagedApi } from '../../managed/ManagedApi';
import { fakeManagedApi, meWith, setSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

function mount(over: Partial<ManagedApi> = {}) {
  const assign = vi.fn();
  const api = fakeManagedApi({ getMe: async () => meWith('viewer', { global_role: 'admin' }), ...over });
  return { api, assign, ...renderManaged('/', api, assign) };
}

async function openDialog(user: ReturnType<typeof mount>['user']) {
  await user.click(await screen.findByRole('button', { name: 'New deployment set' }));
  return screen.findByRole('alertdialog', { name: 'New deployment set' });
}

describe('New deployment set', () => {
  it('keeps Create off until the name is one the control plane accepts, and says what a name looks like', async () => {
    const { user } = mount();
    const dialog = await openDialog(user);
    const create = within(dialog).getByRole('button', { name: 'Create' });
    const input = within(dialog).getByRole('textbox', { name: 'Name' });
    expect(create).toBeDisabled();
    expect(input).toHaveAccessibleDescription(/lowercase letters, digits and hyphens/i);
    await user.type(input, 'Bad Name');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    expect(create).toBeDisabled();
    await user.clear(input);
    await user.type(input, 'edge-eu');
    expect(input).not.toHaveAttribute('aria-invalid', 'true');
    expect(create).toBeEnabled();
  });

  it('rejects a name that starts with a hyphen, a dot or a slash, and one longer than 63 characters', async () => {
    const { user } = mount();
    const dialog = await openDialog(user);
    const input = within(dialog).getByRole('textbox', { name: 'Name' });
    for (const name of ['-edge', '.', '..', 'a/b', 'a'.repeat(64)]) {
      await user.clear(input);
      await user.type(input, name);
      expect(within(dialog).getByRole('button', { name: 'Create' })).toBeDisabled();
    }
    await user.clear(input);
    await user.type(input, 'a'.repeat(63));
    expect(within(dialog).getByRole('button', { name: 'Create' })).toBeEnabled();
  });

  it('creates the set with the csrf token and opens it', async () => {
    const { api, assign, user } = mount({ createSet: async (_csrf, name) => setSummary({ name, generation: 0, draft_version: 0 }) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'edge-eu');
    await user.click(within(dialog).getByRole('button', { name: 'Create' }));
    expect(api.createSet).toHaveBeenCalledWith(expect.any(String), 'edge-eu');
    expect(assign).toHaveBeenCalledWith('/sets/edge-eu/');
    expect(await within(dialog).findByText('Created edge-eu. Opening it…')).toBeInTheDocument();
  });

  it('submits once, even when Enter is pressed twice', async () => {
    let finish: (set: ReturnType<typeof setSummary>) => void = () => undefined;
    const { api, user } = mount({ createSet: () => new Promise((resolve) => (finish = resolve)) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'edge-eu{Enter}{Enter}');
    expect(api.createSet).toHaveBeenCalledTimes(1);
    finish(setSummary({ name: 'edge-eu' }));
  });

  it('says plainly that the name is taken and keeps the dialog open for another name', async () => {
    const { assign, user } = mount({ createSet: async () => Promise.reject(new ApiError(409, 'deployment_set_exists', 'x', {})) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'payments');
    await user.click(within(dialog).getByRole('button', { name: 'Create' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('A deployment set with that name already exists.');
    expect(assign).not.toHaveBeenCalled();
    expect(within(dialog).getByRole('button', { name: 'Create' })).toBeEnabled();
  });

  it('says the set may exist when no answer came, and never retries by itself', async () => {
    const { api, user } = mount({ createSet: async () => Promise.reject(new NoAnswer()) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'edge-eu');
    await user.click(within(dialog).getByRole('button', { name: 'Create' }));
    expect(await within(dialog).findByText(/may have been created/)).toBeInTheDocument();
    expect(api.createSet).toHaveBeenCalledTimes(1);
  });

  it('says the set may exist after a server error too, and never retries by itself', async () => {
    const { api, user } = mount({ createSet: async () => Promise.reject(new ApiError(502, 'control_plane_bad_response', 'x', {})) });
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'edge-eu');
    await user.click(within(dialog).getByRole('button', { name: 'Create' }));
    expect(await within(dialog).findByText(/may have been created/)).toBeInTheDocument();
    expect(api.createSet).toHaveBeenCalledTimes(1);
  });

  it('closes with Cancel and starts empty the next time', async () => {
    const { user } = mount();
    const dialog = await openDialog(user);
    await user.type(within(dialog).getByRole('textbox', { name: 'Name' }), 'half');
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    const again = await openDialog(user);
    expect(within(again).getByRole('textbox', { name: 'Name' })).toHaveValue('');
  });
});
