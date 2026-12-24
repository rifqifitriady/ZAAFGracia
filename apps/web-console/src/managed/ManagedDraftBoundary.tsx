import { useCallback, useEffect, useMemo, useRef, useState, type MutableRefObject, type ReactNode } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { DraftProvider, useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { publishStrings } from '../i18n/managedPublish';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { LocalSyncProvider, useLocalSync } from '../local/LocalSync';
import { DraftSourceProvider } from './DraftSource';
import { clearHeldDraft, holdDraft, readHeldDraft, type HoldResult } from './heldDraft';
import { HeldDraftPrompt } from './HeldDraftPrompt';
import type { ManagedSessionValue } from './ManagedContext';
import { editableConfig, managedDraftApi } from './managedDraftApi';
import { sameDocument } from './sameDocument';
import { failedPart, useBoundaryData } from './useBoundaryData';
import { Skeleton } from './ui';

type Holder = MutableRefObject<(() => HoldResult) | null>;

function Waiting({ children }: { children: ReactNode }) {
  return (
    <AuthLayout note="">
      <div className={authStyles.card} aria-busy="true">
        {children}
      </div>
    </AuthLayout>
  );
}

/** Keeps edits the control plane does not have for the sign-in redirect: `ManagedRoot` calls this when the session ends. */
function HolderRegistrar({ holder: holderRef, subject, setId }: { holder: Holder; subject: string; setId: string }) {
  const { draft } = useDraft();
  const sync = useLocalSync();
  const latest = useRef({ draft, version: 0, unsaved: false });
  useEffect(() => {
    latest.current = { draft, version: sync?.serverVersion ?? 0, unsaved: sync !== null && sync.saveStatus !== 'saved' };
  });
  useEffect(() => {
    holderRef.current = () => {
      const { draft: held, version, unsaved } = latest.current;
      return unsaved ? holdDraft({ setId, subject, baseVersion: version, savedAt: Date.now(), draft: held }) : 'none';
    };
    return () => {
      holderRef.current = null;
    };
  }, [holderRef, subject, setId]);
  return null;
}

/**
 * After Try again or a chosen start, the button that was pressed is gone with the card that held it: focus moves to the main
 * region when it would otherwise be lost. `arm` is called by the press, `changed` is what the press changes (null until it did).
 */
function useFocusMainAfterPress(changed: unknown): () => void {
  const armed = useRef(false);
  useEffect(() => {
    if (!armed.current || changed === null) return;
    armed.current = false;
    if (document.activeElement === null || document.activeElement === document.body) document.getElementById('main')?.focus();
  }, [changed]);
  return useCallback(() => void (armed.current = true), []);
}

function EditorBoundary({ session, holder, children }: { session: ManagedSessionValue; holder: Holder; children: ReactNode }) {
  const set = session.set!;
  const load = useBoundaryData(session.api, set.id, true);
  // Read once, here: reading removes an entry that is stale or someone else's.
  const [held] = useState(() => readHeldDraft({ subject: session.subject, setId: set.id }));
  const [heldAnswer, setHeldAnswer] = useState<'restore' | 'discard' | null>(null);
  const [chosen, setChosen] = useState<GatewayConfig | null>(null);
  const heldConfig = held ? editableConfig(held.draft) : null;
  // Offered only when it differs from what the control plane holds now; an identical or unusable entry is simply dropped.
  const prompting = held !== null && heldConfig !== null && load.data !== null && !sameDocument(held.draft, load.data.draft?.document);
  useEffect(() => {
    if (load.data && held && !prompting && heldAnswer === null) clearHeldDraft();
  }, [load.data, held, prompting, heldAnswer]);
  const baseConfig = editableConfig(load.data?.revision?.document) ?? null;
  const base = useMemo(() => baseConfig ?? loadExampleConfig(), [baseConfig]);
  const arm = useFocusMainAfterPress(load.data === null ? null : (chosen ?? load.data));
  const adapter = useMemo(() => managedDraftApi({ api: session.api, csrfToken: session.csrfToken, setId: set.id, base }), [session.api, session.csrfToken, set.id, base]);

  if (!load.data) {
    // The shell stays: the page area says why there is no draft, and the read-only pages keep working.
    if (load.error !== null) {
      const failed = { kind: 'failed', part: failedPart(load.error) ?? 'draft', error: load.error, retry: () => (arm(), void load.refresh()) } as const;
      return <DraftSourceProvider value={failed}>{children}</DraftSourceProvider>;
    }
    return (
      <Waiting>
        <Skeleton label={publishStrings.loading.draft} />
      </Waiting>
    );
  }
  const { draft, set: fresh } = load.data;
  const server = draft!;
  if (prompting && heldAnswer === null && held) {
    return (
      <HeldDraftPrompt
        held={held}
        serverDocument={server.document}
        onRestore={() => {
          clearHeldDraft();
          setHeldAnswer('restore');
        }}
        onDiscard={() => {
          clearHeldDraft();
          setHeldAnswer('discard');
        }}
      />
    );
  }

  let start: { config: GatewayConfig; version: number; serverJson: string | null | undefined } | null = null;
  if (heldAnswer === 'restore' && heldConfig && held) start = { config: heldConfig, version: held.baseVersion, serverJson: null };
  else if (chosen) start = { config: chosen, version: server.version, serverJson: null };
  else {
    const document = editableConfig(server.document);
    if (document) start = { config: document, version: server.version, serverJson: undefined };
  }
  if (!start) {
    const unopenable = { kind: 'unopenable', reason: server.document === null ? 'empty' : 'shape', example: loadExampleConfig(), revision: baseConfig, generation: fresh.generation, onStart: (config: GatewayConfig) => (arm(), setChosen(config)) } as const;
    return <DraftSourceProvider value={unopenable}>{children}</DraftSourceProvider>;
  }
  return (
    <DraftSourceProvider value={{ kind: 'draft' }}>
      <DraftProvider initialConfig={start.config} base={base}>
        <LocalSyncProvider api={adapter} initialVersion={start.version} initialServerJson={start.serverJson}>
          <HolderRegistrar holder={holder} subject={session.subject} setId={set.id} />
          {children}
        </LocalSyncProvider>
      </DraftProvider>
    </DraftSourceProvider>
  );
}

function ViewerBoundary({ session, children }: { session: ManagedSessionValue; children: ReactNode }) {
  const set = session.set!;
  const load = useBoundaryData(session.api, set.id, false);
  const arm = useFocusMainAfterPress(load.data);
  if (!load.data) {
    // A viewer who cannot have the revision still has the shell. The pages that draw it say it could not be read and offer Try
    // again; the read is also tried again by itself, soon and then at longer intervals, until one read answers.
    if (load.error !== null) {
      const none = { kind: 'none', failure: { error: load.error, retry: () => (arm(), void load.refresh()) } } as const;
      return <DraftSourceProvider value={none}>{children}</DraftSourceProvider>;
    }
    return (
      <Waiting>
        <Skeleton label={publishStrings.loading.revision} />
      </Waiting>
    );
  }
  const config = editableConfig(load.data.revision?.document);
  if (!config) return <DraftSourceProvider value={{ kind: 'none' }}>{children}</DraftSourceProvider>;
  return (
    <DraftSourceProvider value={{ kind: 'revision', generation: load.data.set.generation }}>
      <DraftProvider initialConfig={config}>{children}</DraftProvider>
    </DraftSourceProvider>
  );
}

/**
 * Inside a set, the shell and its pages sit under the draft (editors) or the current revision (viewers), so the
 * editors, the header badges, Overview and the traffic map read one document. Outside a set it renders what it is given.
 * `holder` is filled while an editor's draft is mounted, for the sign-in redirect (Task 8).
 */
export function ManagedDraftBoundary({ session, holder, children }: { session: ManagedSessionValue; holder: Holder; children: ReactNode }) {
  if (!session.set) return <>{children}</>;
  return session.canAtLeast('editor') ? (
    <EditorBoundary session={session} holder={holder} key={session.set.id}>
      {children}
    </EditorBoundary>
  ) : (
    <ViewerBoundary session={session} key={session.set.id}>
      {children}
    </ViewerBoundary>
  );
}
