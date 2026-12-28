import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { useLocalSync } from '../local/LocalSync';
import { draftRead, fakeManagedApi, revision, SET_ID, setSummary } from '../test/fakeManagedApi';
import { fakeSessionValue } from '../test/sessionValue';
import { useDraftSource } from './DraftSource';
import { WhenDraftReady } from './DraftUnavailable';
import { clearHeldDraft, holdDraft, readHeldDraft, type HoldResult } from './heldDraft';
import { ManagedDraftBoundary } from './ManagedDraftBoundary';

const example = loadExampleConfig();

function Probe() {
  const source = useDraftSource();
  const { draft, dispatch } = useDraft();
  const sync = useLocalSync();
  return (
    <div>
      <p data-testid="source">{source.kind}</p>
      <p data-testid="routes">{draft.spec.routes.length}</p>
      <p data-testid="status">{sync?.saveStatus ?? 'no sync'}</p>
      <button
        type="button"
        onClick={() => {
          const route = draft.spec.routes[0]!;
          dispatch({ type: 'upsertRoute', previousId: route.id, route: { ...route, hostnames: ['edited.example'] } });
        }}
      >
        edit
      </button>
    </div>
  );
}

function ViewerProbe() {
  const source = useDraftSource();
  return <p data-testid="source">{source.kind}</p>;
}

const revisionOf = (generation: number) => ({ ...revision(generation), document: example });

function mount(over: Parameters<typeof fakeManagedApi>[0] = {}, role: 'viewer' | 'editor' = 'editor', holder = { current: null as (() => HoldResult) | null }, set = setSummary()) {
  const api = fakeManagedApi({ getDraft: async () => draftRead({ document: example }), getRevision: async (_s, g) => revisionOf(g), getSet: async () => set, ...over }, role);
  const session = fakeSessionValue({ api, role, set });
  const view = render(
    <ManagedDraftBoundary session={session} holder={holder}>
      <WhenDraftReady>{role === 'viewer' ? <ViewerProbe /> : <Probe />}</WhenDraftReady>
    </ManagedDraftBoundary>,
  );
  return { api, holder, session, unmount: view.unmount };
}

beforeEach(() => clearHeldDraft());
afterEach(() => clearHeldDraft());

describe('ManagedDraftBoundary for an editor', () => {
  it('loads the draft and the set once, and mounts the editors on it without saving anything', async () => {
    const { api } = mount();
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
    expect(screen.getByTestId('routes')).toHaveTextContent(String(example.spec.routes.length));
    expect(screen.getByTestId('status')).toHaveTextContent('saved');
    expect(api.getDraft).toHaveBeenCalledTimes(1);
    expect(api.getDraft.mock.calls[0]![0]).toBe(SET_ID);
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 5, expect.anything());
    expect(api.putDraft).not.toHaveBeenCalled();
  });

  it('says why it cannot load, and tries again', async () => {
    const getDraft = vi.fn().mockRejectedValueOnce(new ApiError(502, 'control_plane_unreachable', 't', {})).mockResolvedValue(draftRead({ document: example }));
    mount({ getDraft });
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    expect(screen.getByText('The draft could not be read.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
  });

  it('says it is the current revision that could not be read when that is what failed, not the draft', async () => {
    mount({ getRevision: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 't', {})) });
    expect(await screen.findByText('The current revision could not be read.')).toBeInTheDocument();
    expect(screen.queryByText('The draft could not be read.')).toBeNull();
  });

  it('offers a set with no draft a choice, and saves the chosen start with version 0', async () => {
    const { api } = mount({ getDraft: async () => draftRead({ version: 0, document: null, content_sha256: null, validation: null }) }, 'editor', undefined, setSummary({ generation: 0, draft_version: 0 }));
    expect(await screen.findByRole('heading', { name: 'This deployment set has no draft yet' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /current revision/i })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Start from the example configuration' }));
    expect(await screen.findByTestId('status')).toHaveTextContent('pending');
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1));
    const [csrf, setId, document, version] = api.putDraft.mock.calls[0]!;
    expect([csrf, setId, version]).toEqual(['csrf-1', SET_ID, 0]);
    expect(document).toEqual(example);
    await waitFor(() => expect(screen.getByTestId('status')).toHaveTextContent('saved'));
  });

  it('does not open a draft that is not shaped like a configuration, and replaces it only after a confirmation', async () => {
    const { api } = mount({ getDraft: async () => draftRead({ version: 6, document: { spec: [] } }) });
    expect(await screen.findByText('The saved draft is not shaped like a gateway configuration, so the editors cannot open it.')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /Start from the current revision/ }));
    expect(api.putDraft).not.toHaveBeenCalled();
    await userEvent.click(await screen.findByRole('button', { name: 'Replace the draft' }));
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1));
    expect(api.putDraft.mock.calls[0]![3]).toBe(6);
  });

  it('keeps unsaved edits for the sign-in redirect through the holder, and reports nothing to keep when there are none', async () => {
    const { holder, session } = mount({ putDraft: () => new Promise<never>(() => undefined) });
    await screen.findByTestId('source');
    await waitFor(() => expect(holder.current).not.toBeNull());
    expect(holder.current!()).toBe('none');
    await userEvent.click(screen.getByRole('button', { name: 'edit' }));
    expect(holder.current!()).toBe('held');
    const held = readHeldDraft({ subject: session.subject, setId: SET_ID });
    expect(held).toMatchObject({ setId: SET_ID, subject: 'user-1', baseVersion: 3 });
    expect((held!.draft as typeof example).spec.routes[0]!.hostnames).toEqual(['edited.example']);
  });

  it('removes the holder when it goes away', async () => {
    const holder = { current: null as (() => HoldResult) | null };
    const { unmount } = mount({}, 'editor', holder);
    await screen.findByTestId('source');
    expect(holder.current).not.toBeNull();
    unmount();
    expect(holder.current).toBeNull();
  });
});

describe('ManagedDraftBoundary and edits kept across a sign-in', () => {
  const heldEdit = () => {
    const edited = structuredClone(example);
    edited.spec.routes[0]!.hostnames = ['held.example'];
    holdDraft({ setId: SET_ID, subject: 'user-1', baseVersion: 3, savedAt: Date.now(), draft: edited });
  };

  it('offers them before the editors open, and restores them with the old base version', async () => {
    heldEdit();
    const { api } = mount();
    expect(await screen.findByRole('heading', { name: /unsaved edits/i })).toBeInTheDocument();
    expect(screen.queryByTestId('source')).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Restore my edits' }));
    expect(await screen.findByTestId('status')).toHaveTextContent('pending');
    expect(readHeldDraft({ subject: 'user-1', setId: SET_ID })).toBeNull();
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1));
    expect(api.putDraft.mock.calls[0]![3]).toBe(3);
    expect((api.putDraft.mock.calls[0]![2] as typeof example).spec.routes[0]!.hostnames).toEqual(['held.example']);
  });

  it('discards them, and opens the editors on the server draft', async () => {
    heldEdit();
    const { api } = mount();
    await userEvent.click(await screen.findByRole('button', { name: 'Discard them' }));
    expect(await screen.findByTestId('status')).toHaveTextContent('saved');
    expect(readHeldDraft({ subject: 'user-1', setId: SET_ID })).toBeNull();
    expect(api.putDraft).not.toHaveBeenCalled();
  });

  it('shows nothing of another person, and drops it', async () => {
    holdDraft({ setId: SET_ID, subject: 'someone-else', baseVersion: 3, savedAt: Date.now(), draft: example });
    mount();
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
    expect(screen.queryByRole('heading', { name: /unsaved edits/i })).toBeNull();
    expect(readHeldDraft({ subject: 'someone-else', setId: SET_ID })).toBeNull();
  });

  it('does not ask when the kept draft is the same as the server draft', async () => {
    holdDraft({ setId: SET_ID, subject: 'user-1', baseVersion: 3, savedAt: Date.now(), draft: example });
    mount();
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
  });

  it('does not ask either when the same draft was written with its keys in another order', async () => {
    const reordered = JSON.parse(JSON.stringify(example, (_key, value: unknown) => (value && typeof value === 'object' && !Array.isArray(value) ? Object.fromEntries(Object.entries(value).reverse()) : value))) as typeof example;
    expect(JSON.stringify(reordered)).not.toBe(JSON.stringify(example));
    holdDraft({ setId: SET_ID, subject: 'user-1', baseVersion: 3, savedAt: Date.now(), draft: reordered });
    mount();
    expect(await screen.findByTestId('source')).toHaveTextContent('draft');
    expect(screen.queryByRole('heading', { name: /unsaved edits/i })).toBeNull();
    expect(readHeldDraft({ subject: 'user-1', setId: SET_ID })).toBeNull();
  });
});

describe('ManagedDraftBoundary for a viewer', () => {
  it('never reads the draft; it shows the current revision', async () => {
    const { api } = mount({}, 'viewer');
    expect(await screen.findByTestId('source')).toHaveTextContent('revision');
    expect(api.getDraft).not.toHaveBeenCalled();
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 5, expect.anything());
  });

  it('falls back to no configuration when the revision cannot be read, and says so with Try again', async () => {
    mount({ getRevision: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 't', {})) }, 'viewer');
    expect(await screen.findByText('The current revision could not be read.')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('says what it is loading while a viewer waits, not a draft', async () => {
    mount({ getSet: () => new Promise<never>(() => undefined) }, 'viewer');
    expect(await screen.findByText('Loading the current revision…')).toBeInTheDocument();
    expect(screen.queryByText('Loading the draft…')).toBeNull();
  });

  it('has nothing to show for a set that was never published, and reads no revision', async () => {
    const { api } = mount({ getSet: async () => setSummary({ generation: 0 }) }, 'viewer', undefined, setSummary({ generation: 0 }));
    expect(await screen.findByTestId('source')).toHaveTextContent('none');
    expect(api.getRevision).not.toHaveBeenCalled();
  });
});

describe('ManagedDraftBoundary outside a set', () => {
  it('renders its children as they are', () => {
    const session = fakeSessionValue({ set: null });
    render(
      <ManagedDraftBoundary session={session} holder={{ current: null }}>
        <p>the set list</p>
      </ManagedDraftBoundary>,
    );
    expect(screen.getByText('the set list')).toBeInTheDocument();
  });
});
