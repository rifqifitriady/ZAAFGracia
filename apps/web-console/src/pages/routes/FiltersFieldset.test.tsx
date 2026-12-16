import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { FiltersFieldset } from './FiltersFieldset';
import { blankFiltersForm } from './filtersForm';

describe('FiltersFieldset', () => {
  it('shows an issue on the filters as a whole above the inputs', () => {
    render(
      <FiltersFieldset
        form={blankFiltersForm()}
        onChange={() => undefined}
        match={{ type: 'PathPrefix', value: '/api' }}
        anyExact={false}
        placed={[
          { target: { field: 'form' }, issue: { code: 'INVALID_VALUE', pointer: '/spec/routes/0/filters/0/type', message: 'unknown filter type' } },
        ]}
      />,
    );
    expect(screen.getByText('unknown filter type')).toBeInTheDocument();
  });
});
