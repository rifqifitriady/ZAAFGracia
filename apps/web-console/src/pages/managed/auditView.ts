import { managedStrings } from '../../i18n/managed';
import { BackendUnavailable } from '../../api/client';
import { isRecord } from '../../managed/shape';
import type { Page } from '../../managed/types';
import { maskSecrets } from '../../managed/untrusted';

const t = managedStrings.activity;

export const KNOWN_ACTIONS = Object.keys(t.actions);
export const RESULTS = ['ok', 'denied', 'conflict', 'invalid', 'error'] as const;

/** A friendly label for a known action; an unknown one is shown raw (as text). */
export const actionLabel = (action: string): string => (Object.hasOwn(t.actions, action) ? t.actions[action]! : action);

export const detailLabel = (key: string): string => (Object.hasOwn(t.detailLabels, key) ? t.detailLabels[key]! : key);

export type DetailValue =
  | { kind: 'text'; text: string }
  | { kind: 'generation'; generation: number }
  | { kind: 'rollout'; id: string };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const plain = (value: unknown): string => {
  if (typeof value === 'boolean') return value ? t.yes : t.no;
  if (Array.isArray(value)) return value.map((v) => plain(v)).join(', ');
  if (value !== null && typeof value === 'object') {
    try {
      return JSON.stringify(value);
    } catch {
      return '';
    }
  }
  return String(value ?? '');
};

export interface DetailEntry {
  key: string;
  label: string;
  /** The key is one the console has a label for; any other is the server's own word and is shown as text. */
  known: boolean;
  value: DetailValue;
}

/**
 * The details of an audit row as labelled values. Generation and rollout ids become links in the page;
 * everything else is text. Values under secret-looking keys, and texts that look like a bearer token or a JWT under any key, are masked first (D21). Details that are not an
 * object have no entries.
 */
export function detailEntries(details: unknown): DetailEntry[] {
  if (!isRecord(details)) return [];
  const masked = maskSecrets(details, '', true) as Record<string, unknown>;
  return Object.entries(masked).map(([key, value]) => {
    let shown: DetailValue = { kind: 'text', text: plain(value) };
    if ((key === 'generation' || key === 'rollback_of') && typeof value === 'number' && Number.isSafeInteger(value) && value > 0) {
      shown = { kind: 'generation', generation: value };
    } else if ((key === 'rollout_id' || key === 'rollout') && typeof value === 'string' && UUID.test(value)) {
      shown = { kind: 'rollout', id: value };
    }
    return { key, label: detailLabel(key), known: Object.hasOwn(t.detailLabels, key), value: shown };
  });
}

/** One row of the audit trail as the page uses it: every field has the type it is shown with. */
export interface AuditRow {
  id: number;
  ts: string | null;
  actor: string;
  role: string | null;
  action: string;
  set_id: string | null;
  result: string;
  request_id: string;
  details: Record<string, unknown>;
}

const str = (value: unknown): string => (typeof value === 'string' ? value : '');
const strOrNull = (value: unknown): string | null => (typeof value === 'string' ? value : null);

/** A row of the answer, or null when it is not shaped like one (without a whole-number id it cannot be keyed). */
export function readAuditRow(raw: unknown): AuditRow | null {
  if (!isRecord(raw) || typeof raw.id !== 'number' || !Number.isSafeInteger(raw.id)) return null;
  return {
    id: raw.id,
    ts: strOrNull(raw.ts),
    actor: str(raw.actor),
    role: strOrNull(raw.role),
    action: str(raw.action),
    set_id: strOrNull(raw.set_id),
    result: str(raw.result),
    request_id: str(raw.request_id),
    details: isRecord(raw.details) ? raw.details : {},
  };
}

/**
 * A page of the audit trail from an answer of any shape. An answer that is not an object with a list of items
 * is not a page (the caller shows "could not be read"); a row that is not shaped like one is left out, and a
 * cursor that is not a positive whole number ends the list.
 */
export function readAuditPage(answer: unknown): Page<AuditRow> {
  if (!isRecord(answer) || !Array.isArray(answer.items)) throw new BackendUnavailable();
  const items = answer.items.map(readAuditRow).filter((row): row is AuditRow => row !== null);
  const next = answer.next_before;
  return { items, next_before: typeof next === 'number' && Number.isSafeInteger(next) && next > 0 ? next : null };
}
