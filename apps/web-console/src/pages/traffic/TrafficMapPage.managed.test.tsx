import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { renderWithDraft } from '../../test/renderWithDraft';
import TrafficMapPage from './TrafficMapPage';

describe('TrafficMapPage in the managed console', () => {
  it('names where the map comes from and says what is not measured, instead of the local console wording', () => {
    renderWithDraft(
      <TrafficMapPage managed fromLabel="From the current revision" notice="The managed console draws the configuration only. Live traffic is not shown." />,
      loadExampleConfig(),
    );
    expect(screen.getByText('From the current revision')).toBeInTheDocument();
    expect(screen.getByText('The managed console draws the configuration only. Live traffic is not shown.')).toBeInTheDocument();
    expect(screen.queryByText(/V7 \+ U3/)).toBeNull();
    expect(screen.queryByText('From the draft')).toBeNull();
    expect(screen.queryByRole('region', { name: 'Traffic load' })).toBeNull();
  });
});
