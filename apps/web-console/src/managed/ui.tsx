import { CircleCheck, CircleHelp, Copy, Info, OctagonX, TriangleAlert, type LucideIcon } from 'lucide-react';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { managedStrings } from '../i18n/managed';
import { Badge, type BadgeTone } from '../ui/Badge';
import { Button } from '../ui/Button';
import buttons from '../ui/Button.module.css';
import type { FleetState } from './fleet';
import { describeProblem, type ProblemItem, type ProblemView } from './managedErrors';
import styles from './Managed.module.css';
import { UntrustedText } from './untrusted';

const ICONS: Record<BadgeTone, LucideIcon> = {
  success: CircleCheck,
  danger: OctagonX,
  warning: TriangleAlert,
  primary: Info,
  neutral: CircleHelp,
};

/** A status pill with an icon: colour is never the only signal. */
export function StatusBadge({ tone, children }: { tone: BadgeTone; children: ReactNode }) {
  const Icon = ICONS[tone];
  return (
    <Badge tone={tone} icon={<Icon aria-hidden="true" />}>
      {children}
    </Badge>
  );
}

/**
 * The derived fleet state as a badge; `asOf` marks a stale view ("as of T"). A view that is out of date does not keep
 * the success tone (nothing is confirmed now); a warning, an error or a state in progress keeps its tone.
 */
export function FleetBadge({ fleet, asOf }: { fleet: FleetState; asOf?: string | null }) {
  return (
    <StatusBadge tone={asOf && fleet.tone === 'success' ? 'neutral' : fleet.tone}>
      {fleet.label}
      {asOf ? ` · ${managedStrings.fleet.asOf(asOf)}` : ''}
    </StatusBadge>
  );
}

/**
 * Calls `onChange(text)` when `text` goes from one non-empty value to another. The first value is a starting
 * point, not a change, and an empty text means "not known right now" (a view that restarts): it is skipped,
 * so the next value is compared with the last one that was known. A poll that brings the same text says nothing.
 * With `enabled` false the text is still followed but never announced: only what is on screen is spoken.
 */
export function useAnnounceChange(text: string, onChange: (text: string) => void, enabled = true): void {
  const known = useRef<string | null>(null);
  useEffect(() => {
    if (text === '') return;
    // Not shown (a row a search hides): the change is not spoken, and it is not spoken later either.
    if (enabled && known.current !== null && known.current !== text) onChange(text);
    known.current = text;
  }, [text, onChange, enabled]);
}

interface Announcement {
  id: number;
  text: string;
}

/** The messages of one polite status region. Only the last few are kept. */
export function useAnnouncements(): { messages: Announcement[]; announce: (text: string) => void } {
  const [messages, setMessages] = useState<Announcement[]>([]);
  const counter = useRef(0);
  const announce = useCallback((text: string) => {
    counter.current += 1;
    const id = counter.current;
    setMessages((previous) => [...previous.slice(-4), { id, text }]);
  }, []);
  return { messages, announce };
}

/** The one polite `role="status"` region of a page (spec section 15). Empty until something changes. */
export function AnnouncementRegion({ messages }: { messages: Announcement[] }) {
  return (
    <div role="status" className="visually-hidden">
      {messages.map((message) => (
        <p key={message.id}>{message.text}</p>
      ))}
    </div>
  );
}

/**
 * Announces a change of `text` once, politely, and nothing on first render, when it stays the same or when it
 * is empty (spec section 15: a badge transition is announced, the polling tick is not).
 */
export function Announcer({ text }: { text: string }) {
  const { messages, announce } = useAnnouncements();
  useAnnounceChange(text, announce);
  return <AnnouncementRegion messages={messages} />;
}

/** The body of a problem: our sentence, the code and the request id. Callers wrap it in their own alert. */
export function ProblemCardBody({ problem }: { problem: ProblemView }) {
  const p = managedStrings.problems;
  return (
    <>
      <p>{problem.text}</p>
      <p className={styles.muted}>
        <code>{problem.code}</code>
        {problem.requestId && (
          <>
            {' · '}
            {p.requestId}: <UntrustedText value={problem.requestId} code />
          </>
        )}
      </p>
    </>
  );
}

/** The entries a 422 names, one line each: where (pointer), what (code) and the server's message, always as text. Nothing when there are none. */
export function ProblemErrorList({ errors }: { errors: ProblemItem[] }) {
  if (errors.length === 0) return null;
  return (
    <ul>
      {errors.map((error, index) => (
        <li key={index}>
          <UntrustedText value={error.pointer} code /> <UntrustedText value={error.code} code /> <UntrustedText value={error.message} />
        </li>
      ))}
    </ul>
  );
}

/** A problem from the console server or the control plane: our text, the code, the request id and Try again. */
export function ProblemCard({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  return (
    <div role="alert" className={styles.problem}>
      <ProblemCardBody problem={describeProblem(error)} />
      {onRetry && (
        <Button variant="secondary" onPress={onRetry}>
          {managedStrings.problems.tryAgain}
        </Button>
      )}
    </div>
  );
}

/** "Status may be out of date. Retrying…" above the page when the view is stale (spec section 14). */
export function StaleBanner({ stale }: { stale: boolean }) {
  if (!stale) return null;
  return (
    <div role="status" className={styles.banner}>
      <TriangleAlert aria-hidden="true" width={18} height={18} />
      <span>{managedStrings.polling.mayBeOutOfDate}</span>
    </div>
  );
}

/** Placeholder text while the first answer is on its way. */
export function Skeleton({ label }: { label: string }) {
  return (
    <p role="status" aria-busy="true" className={styles.muted}>
      {label}
    </p>
  );
}

/** "Updated N s ago": plain text, not a live region, so the tick is never announced (spec section 15). */
export function UpdatedAgo({ at }: { at: number | null }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  if (at === null) return null;
  return <p className={styles.muted}>{managedStrings.polling.updatedAgo(Math.max(0, Math.floor((now - at) / 1000)))}</p>;
}

/** A value shown shortened with a button that copies the whole of it. The outcome is announced. */
export function CopyValue({ value, shown, label }: { value: string; shown?: string; label: string }) {
  const [state, setState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const t = managedStrings.common;
  const copy = async () => {
    // Empty first, so a second copy is announced again.
    setState('idle');
    try {
      await navigator.clipboard.writeText(value);
      setState('copied');
    } catch {
      setState('failed');
    }
  };
  return (
    <span className={styles.row}>
      <code title={value}>{shown ?? value}</code>
      <Button variant="quiet" aria-label={t.copy(label)} onPress={() => void copy()}>
        <Copy aria-hidden="true" />
      </Button>
      <span role="status" className="visually-hidden">
        {state === 'copied' ? t.copied : state === 'failed' ? t.copyFailed : ''}
      </span>
    </span>
  );
}

/**
 * "Load more" below a paged table; a failure keeps the rows and says so. While a page is on its way the
 * button stays focusable (`aria-disabled`, not `disabled`), so focus is not lost, and does nothing. When the
 * page arrives a polite status says how many rows it added.
 */
export function LoadMore({ paged }: { paged: { next: number | null; loadingMore: boolean; moreError: unknown; loadMore: () => Promise<void>; items: unknown[] } }) {
  const { loadingMore } = paged;
  const count = paged.items.length;
  // The message is worked out while rendering from what changed since the last render: when a page arrives
  // (loading ends) it says how many rows came with it. Rows added to the list keep its first row; a refresh
  // that ended the read brings a new first page (new rows), and its count is not "more rows loaded".
  const first = paged.items[0];
  const [seen, setSeen] = useState({ loading: false, start: count, first, message: '' });
  if (seen.loading !== loadingMore) {
    setSeen(
      loadingMore
        ? { loading: true, start: count, first, message: '' }
        : { loading: false, start: count, first, message: first === seen.first && count > seen.start ? managedStrings.common.moreLoaded(count - seen.start) : '' },
    );
  }
  const message = seen.message;
  return (
    <>
      <div role="status" className="visually-hidden">
        {message}
      </div>
      {(paged.next !== null || paged.moreError !== null) && (
        <div className={styles.stack}>
          {paged.moreError !== null && <ProblemCard error={paged.moreError} />}
          {paged.next !== null && (
            <button
              type="button"
              className={`${buttons.button} ${buttons.secondary}`}
              aria-disabled={loadingMore ? 'true' : undefined}
              onClick={() => {
                if (!loadingMore) void paged.loadMore();
              }}
            >
              {loadingMore ? managedStrings.common.loadingMore : managedStrings.common.loadMore}
            </button>
          )}
        </div>
      )}
    </>
  );
}
