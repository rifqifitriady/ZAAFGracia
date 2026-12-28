import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { describeChanges, groupChanges, maskChange, pointerDiff } from '../../managed/pointerDiff';
import { ReviewDiff } from './ReviewDiff';

const groupsFor = (base: unknown, draft: unknown) =>
  groupChanges(describeChanges(pointerDiff(base, draft).map(maskChange), base, draft));

describe('ReviewDiff', () => {
  it('groups changes under headings and names the operation, the pointer and the values before and after', () => {
    const base = { spec: { routes: [{ id: 'api', hostnames: ['old.example'] }], backends: [] } };
    const draft = { spec: { routes: [{ id: 'api', hostnames: ['new.example'] }], backends: [{ id: 'b1' }] } };
    render(<ReviewDiff groups={groupsFor(base, draft)} />);
    const routes = screen.getByRole('region', { name: 'Routes' });
    expect(within(routes).getByText('Changed')).toBeInTheDocument();
    expect(within(routes).getByText('/spec/routes/0/hostnames/0')).toBeInTheDocument();
    expect(within(routes).getByText('"old.example"')).toBeInTheDocument();
    expect(within(routes).getByText('"new.example"')).toBeInTheDocument();
    expect(within(routes).getByText('api')).toBeInTheDocument();
    const upstreams = screen.getByRole('region', { name: 'Upstreams' });
    expect(within(upstreams).getByText('Added')).toBeInTheDocument();
  });

  it('masks a value under a secret-looking key and offers no way to reveal it', () => {
    const base = { spec: { plugins: [{ id: 'p', config: { api_key: 'value-old' } }] } };
    const draft = { spec: { plugins: [{ id: 'p', config: { api_key: 'value-new' } }] } };
    render(<ReviewDiff groups={groupsFor(base, draft)} />);
    expect(screen.getAllByText(/masked/).length).toBeGreaterThan(0);
    expect(screen.queryByText(/value-(old|new|added)/)).toBeNull();
    expect(screen.queryByRole('button', { name: /reveal|show secret/i })).toBeNull();
  });

  it('shows text that came from a person as text: control and direction characters cleaned, never markup', () => {
    const base = { spec: { routes: [{ id: 'r', note: 'a' }] } };
    const draft = { spec: { routes: [{ id: 'r', note: '<img src=x onerror=alert(1)>\u202eevil' }] } };
    const { container } = render(<ReviewDiff groups={groupsFor(base, draft)} />);
    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).not.toContain('\u202e');
    expect(container.textContent).toContain('<img src=x onerror=alert(1)>');
  });

  it('shows the first 200 changes of a group and the rest on request', async () => {
    const base = { spec: { routes: Array.from({ length: 300 }, (_, i) => ({ id: `r${i}`, p: 'a' })) } };
    const draft = { spec: { routes: Array.from({ length: 300 }, (_, i) => ({ id: `r${i}`, p: 'b' })) } };
    render(<ReviewDiff groups={groupsFor(base, draft)} />);
    const region = screen.getByRole('region', { name: 'Routes' });
    expect(within(region).getAllByRole('listitem')).toHaveLength(200);
    await userEvent.click(within(region).getByRole('button', { name: 'Show all 300 changes' }));
    expect(within(region).getAllByRole('listitem')).toHaveLength(300);
  });

  it('says there is nothing to show for no changes', () => {
    render(<ReviewDiff groups={[]} />);
    expect(screen.getByText('There are no changes.')).toBeInTheDocument();
  });
});
