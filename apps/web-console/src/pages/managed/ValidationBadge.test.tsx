import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { SHA } from '../../test/fakeManagedApi';
import { ValidationBadge } from './ValidationBadge';

describe('ValidationBadge', () => {
  it('says the draft has not been validated for the running gateway when there is no result', () => {
    render(<ValidationBadge validation={null} sha={SHA} version={3} />);
    expect(screen.getByText('Not validated for the running gateway')).toBeInTheDocument();
  });

  it('says valid, with the short hash, the draft version and what the check does not cover', () => {
    render(<ValidationBadge validation={{ valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-21T10:00:00Z' }} sha={SHA} version={3} />);
    expect(screen.getByText('Valid')).toBeInTheDocument();
    expect(screen.getByText(SHA.slice(0, 12))).toBeInTheDocument();
    expect(screen.getByText(/Draft version 3/)).toBeInTheDocument();
    expect(screen.getByText(/does not see certificate, CA or plugin files on nodes/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy content hash' })).toBeInTheDocument();
  });

  it('lists the errors with their pointers as text', () => {
    render(
      <ValidationBadge
        validation={{ valid: false, validation_scope: 'static', errors: [{ code: 'bad_value', pointer: '/spec/routes/0', message: '<b>no</b>' }], checked_at: 't' }}
        sha={SHA}
        version={3}
      />,
    );
    expect(screen.getByText('1 error')).toBeInTheDocument();
    expect(screen.getByText('/spec/routes/0')).toBeInTheDocument();
    expect(screen.getByText('<b>no</b>')).toBeInTheDocument();
  });

  it('does not show an error text that has the shape of a credential', () => {
    render(
      <ValidationBadge
        validation={{ valid: false, validation_scope: 'static', errors: [{ code: 'bad_value', pointer: '/spec/plugins/0', message: 'Bearer abcdef0123456789' }], checked_at: 't' }}
        sha={SHA}
        version={3}
      />,
    );
    expect(screen.queryByText(/abcdef0123456789/)).toBeNull();
    expect(screen.getByText('••• masked')).toBeInTheDocument();
  });

  it('puts only the badge line in the live region, not the hash or the error list', () => {
    render(<ValidationBadge validation={{ valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-21T10:00:00Z' }} sha={SHA} version={3} />);
    const live = screen.getAllByRole('status').find((el) => el.textContent === 'Valid');
    expect(live).toBeDefined();
    expect(screen.getByText(SHA.slice(0, 12)).closest('[aria-live]')).toBeNull();
  });
});
