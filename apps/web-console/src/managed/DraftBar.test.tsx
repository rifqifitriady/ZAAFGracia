import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { DraftProvider } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { LocalSyncProvider } from '../local/LocalSync';
import { fakeApi } from '../test/fakeApi';
import { DraftBar } from './DraftBar';
import { DraftSourceProvider, type DraftSource } from './DraftSource';

const mount = (over: Parameters<typeof fakeApi>[0] = {}, config = loadExampleConfig(), source: DraftSource = { kind: 'draft' }) => {
  const api = fakeApi(over);
  render(
    <DraftSourceProvider value={source}>
      <DraftProvider initialConfig={config}>
        <LocalSyncProvider api={api} initialVersion={1}>
          <DraftBar />
        </LocalSyncProvider>
      </DraftProvider>
    </DraftSourceProvider>,
  );
  return api;
};

describe('DraftBar', () => {
  it('shows the three states in plain words, as two status regions and a group', () => {
    mount();
    expect(screen.getByRole('group', { name: 'Draft checks' })).toBeInTheDocument();
    expect(screen.getByText('No structural issues')).toBeInTheDocument();
    expect(screen.getByText('Not run for this version')).toBeInTheDocument();
    expect(screen.getByText('Saved')).toBeInTheDocument();
  });

  it('validates on request and shows the result for the saved version', async () => {
    const api = mount();
    await act(async () => void (await userEvent.click(screen.getByRole('button', { name: 'Validate' }))));
    expect(api.validate).toHaveBeenCalledTimes(1);
    expect(await screen.findByText('No errors')).toBeInTheDocument();
  });

  it('counts the structural issues of a draft that has some', () => {
    const config = loadExampleConfig();
    config.spec.routes[0]!.id = '';
    mount({}, config);
    expect(screen.queryByText('No structural issues')).toBeNull();
    expect(screen.getByText(/structural issue/)).toBeInTheDocument();
  });

  it('disables Validate while a validation runs, and turns it back on when it ends', async () => {
    let finish!: () => void;
    const api = fakeApi({
      validate: () => new Promise((resolve) => (finish = () => resolve({ version: 1, valid: true, errors: [] }))),
    });
    render(
      <DraftSourceProvider value={{ kind: 'draft' }}>
        <DraftProvider initialConfig={loadExampleConfig()}>
          <LocalSyncProvider api={api} initialVersion={1}>
            <DraftBar />
          </LocalSyncProvider>
        </DraftProvider>
      </DraftSourceProvider>,
    );
    const validate = screen.getByRole('button', { name: 'Validate' });
    await userEvent.click(validate);
    expect(await screen.findByText('Validating…')).toBeInTheDocument();
    expect(validate).toBeDisabled();
    await act(async () => finish());
    expect(await screen.findByText('No errors')).toBeInTheDocument();
    expect(validate).toBeEnabled();
  });

  it('draws nothing while there is no draft', () => {
    mount({}, loadExampleConfig(), { kind: 'none' });
    expect(screen.queryByRole('group', { name: 'Draft checks' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Validate' })).toBeNull();
  });
});
