import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { DraftProvider } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { LocalSyncProvider } from '../local/LocalSync';
import { fakeApi } from '../test/fakeApi';
import { DraftBar } from './DraftBar';

const mount = () => {
  const api = fakeApi();
  render(
    <DraftProvider initialConfig={loadExampleConfig()}>
      <LocalSyncProvider api={api} initialVersion={1}>
        <DraftBar />
      </LocalSyncProvider>
    </DraftProvider>,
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
});
