import { act, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { loadExampleConfig } from '../../draft/example';
import type { ManagedApi } from '../../managed/ManagedApi';
import { draftRead, fakeManagedApi, revision, SET_ID } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const example = loadExampleConfig();
const withHost = (host: string) => {
  const config = structuredClone(example);
  config.spec.routes[0]!.hostnames = [host];
  return config;
};
const OLDER = withHost('older.example');

/** Generation 5 is the current revision (what the boundary mounts as the base); every other generation is OLDER. */
function mount(over: Partial<ManagedApi> = {}, role: 'viewer' | 'editor' = 'editor', draft = example) {
  const api = fakeManagedApi(
    {
      getDraft: async () => draftRead({ document: draft }),
      getRevision: async (_set, generation) => ({ ...revision(generation), document: generation === 5 ? example : OLDER }),
      ...over,
    },
    role,
  );
  return { api, ...renderManaged('/sets/payments/configuration/revisions', api) };
}

const useButton = (generation: number) => screen.findByRole('button', { name: `Use as draft: generation ${generation}` });

describe('Revisions tab: use as draft', () => {
  it('gives an editor the action on every row, and a viewer a sentence that says why there is none', async () => {
    const view = mount({}, 'editor');
    expect(await useButton(5)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Use as draft: generation 4' })).toBeInTheDocument();
    expect(screen.getByRole('columnheader', { name: 'Actions' })).toBeInTheDocument();
    view.unmount();
    mount({}, 'viewer');
    await screen.findByRole('table');
    expect(screen.queryByRole('button', { name: /Use as draft/ })).toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'Actions' })).toBeNull();
    expect(screen.getByText('Using a revision as the draft needs the editor role on this set.')).toBeInTheDocument();
  });

  it('says nothing is lost when the draft already matches the current revision', async () => {
    const { user } = mount();
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog', { name: 'Use generation 4 as the draft?' });
    expect(within(dialog).getByText(/nothing of yours is lost/)).toBeInTheDocument();
  });

  it('warns that unpublished changes in the draft are replaced and cannot be brought back', async () => {
    const { user } = mount({}, 'editor', withHost('edited.example'));
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByText(/changes that are not published/)).toBeInTheDocument();
    expect(within(dialog).queryByText(/nothing of yours is lost/)).toBeNull();
  });

  it('replaces the draft with the revision, saves it through the normal autosave and says when it is saved', async () => {
    const { api, user } = mount();
    await user.click(await useButton(4));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Replace the draft' }));
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 4);
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1), { timeout: 4000 });
    // csrf token, set, the revision's document, and the draft version the page read (3): the same If-Match as every edit.
    expect(api.putDraft).toHaveBeenCalledWith(expect.any(String), SET_ID, OLDER, 3);
    expect(await screen.findByText('The draft now holds the content of generation 4 and is saved.', {}, { timeout: 4000 })).toBeInTheDocument();
    expect(screen.queryByRole('alertdialog')).toBeNull();
  }, 15_000);

  it('does not replace the draft when the answer comes after the person left the page', async () => {
    let answer: (value: Awaited<ReturnType<ManagedApi['getRevision']>>) => void = () => undefined;
    const late = new Promise<Awaited<ReturnType<ManagedApi['getRevision']>>>((resolve) => (answer = resolve));
    const { api, user, router } = mount({ getRevision: (_set, generation) => (generation === 4 ? late : Promise.resolve({ ...revision(generation), document: example })) });
    await user.click(await useButton(4));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Replace the draft' }));
    await waitFor(() => expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 4));
    await act(async () => {
      await router.navigate('/sets/payments/');
    });
    await act(async () => {
      answer({ ...revision(4), document: OLDER });
      await new Promise((resolve) => setTimeout(resolve, 1200)); // longer than the autosave wait
    });
    // The draft is as it was: not replaced, so nothing is waiting to be saved.
    const status = screen.getAllByRole('status').find((element) => /Draft:/.test(element.textContent ?? ''));
    expect(status).toHaveTextContent('Draft: Saved');
    expect(api.putDraft).not.toHaveBeenCalled();
  }, 15_000);

  it('leaves the draft alone when the person cancels', async () => {
    const { api, user } = mount();
    await user.click(await useButton(4));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(api.putDraft).not.toHaveBeenCalled();
    expect(api.getRevision).not.toHaveBeenCalledWith(SET_ID, 4);
  });

  it('does not replace the draft with a document the editors cannot open, and says so', async () => {
    const { api, user } = mount({ getRevision: async (_set, generation) => ({ ...revision(generation), document: generation === 5 ? example : { version: 1 } }) });
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: 'Replace the draft' }));
    expect(await within(dialog).findByText('The document of this revision cannot be opened in the editors, so it cannot become the draft.')).toBeInTheDocument();
    expect(api.putDraft).not.toHaveBeenCalled();
  });

  it('shows the problem and keeps the draft when the revision cannot be read', async () => {
    const { api, user } = mount({
      getRevision: async (_set, generation) => {
        if (generation === 4) throw new ApiError(503, 'database_unavailable', 'x', {});
        return { ...revision(generation), document: example };
      },
    });
    await user.click(await useButton(4));
    const dialog = await screen.findByRole('alertdialog');
    await user.click(within(dialog).getByRole('button', { name: 'Replace the draft' }));
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('database_unavailable');
    expect(api.putDraft).not.toHaveBeenCalled();
  });

  it('keeps the list for an editor whose draft cannot be read, says why, and offers no action', async () => {
    mount({
      getDraft: async () => {
        throw new ApiError(503, 'database_unavailable', 'x', {});
      },
    });
    expect(await screen.findByText('The draft could not be read.')).toBeInTheDocument();
    await screen.findByRole('table');
    expect(screen.queryByRole('button', { name: /Use as draft/ })).toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'Actions' })).toBeNull();
  });
});
