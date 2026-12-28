import type { GatewayConfig } from '../../contract/native-config';
import { diffDraft, type DraftChange } from '../../draft/diff';
import { cleanShort, cleanText, maskSecrets } from '../../managed/untrusted';
import { managedStrings } from '../../i18n/managed';
import type { ManagedApi, ReadOptions } from '../../managed/ManagedApi';
import type { NodesResponse } from '../../managed/types';
import { humanDuration } from './format';

const LIST_KEYS = ['listeners', 'routes', 'backends', 'policies', 'plugins'] as const;

/** A resource of a list is an object (not null, not a list): the diff reads its `id`. */
const isResource = (value: unknown): boolean => typeof value === 'object' && value !== null && !Array.isArray(value);

/** The native configuration inside a revision, or null when the document is not shaped like one. */
export function asConfig(document: unknown): GatewayConfig | null {
  if (!isResource(document)) return null;
  const spec = (document as { spec?: unknown }).spec;
  if (!isResource(spec)) return null;
  const s = spec as Record<string, unknown>;
  const filled: Record<string, unknown> = { ...s };
  for (const key of LIST_KEYS) {
    const list = s[key];
    if (list === undefined) filled[key] = [];
    else if (!Array.isArray(list) || !list.every(isResource)) return null;
  }
  return { ...(document as object), spec: filled } as unknown as GatewayConfig;
}

export const SUMMARY_KEYS = LIST_KEYS;

export function summarize(config: GatewayConfig): Record<(typeof SUMMARY_KEYS)[number], number> {
  return Object.fromEntries(SUMMARY_KEYS.map((key) => [key, config.spec[key].length])) as Record<(typeof SUMMARY_KEYS)[number], number>;
}

/** What `revision` changes compared with `current`: the console's resource-level diff (the pointer-level view of the review and compare pages is `pointerDiff`). */
export function changesAgainst(current: GatewayConfig, revision: GatewayConfig): DraftChange[] {
  return diffDraft(current, revision);
}

/** The most characters of one text value that the document view shows. */
export const MAX_VALUE = 1000;
/** The most characters of the whole document view. */
export const MAX_DOCUMENT = 20_000;

/** Cleaned of control and bidirectional characters and cut; a value under a secret key is already the mask. */
function bounded(value: unknown): unknown {
  if (typeof value === 'string') {
    const text = cleanText(value);
    const chars = [...text];
    return chars.length > MAX_VALUE ? `${chars.slice(0, MAX_VALUE).join('')}… (${chars.length - MAX_VALUE} more characters)` : text;
  }
  if (Array.isArray(value)) return value.map(bounded);
  if (value && typeof value === 'object') {
    // Two keys that clean or cut to the same text stay two entries: the second is numbered, so no value drops out of the view.
    const used = new Set<string>();
    const entries = Object.entries(value).map(([k, v]): [string, unknown] => {
      const base = cleanShort(k, 200);
      let key = base;
      for (let n = 2; used.has(key); n += 1) key = `${base} (${n})`;
      used.add(key);
      return [key, bounded(v)];
    });
    return Object.fromEntries(entries);
  }
  return value;
}

/**
 * The document as text, with values under secret-looking keys masked (D21). The mask is applied first, so a
 * value that is masked is the short marker and is never what gets cut; every other text is cleaned, and
 * a long one is cut with the number of characters left out. The whole text is cut at `MAX_DOCUMENT`
 * characters, at the end of a line; `cut` says how many were left out. Null when the document cannot be written as JSON.
 */
export function maskedJson(document: unknown): { text: string; cut: number } | null {
  try {
    const text = JSON.stringify(bounded(maskSecrets(document)), null, 2);
    if (typeof text !== 'string') return null;
    const chars = [...text];
    if (chars.length <= MAX_DOCUMENT) return { text, cut: 0 };
    // Cut at the end of a line, so a cut never falls inside a masked marker or a key.
    const head = chars.slice(0, MAX_DOCUMENT).join('');
    const end = head.lastIndexOf('\n');
    const kept = end > 0 ? head.slice(0, end) : head;
    return { text: kept, cut: chars.length - [...kept].length };
  } catch {
    return null;
  }
}

/** What the control plane says about the set's newest revision, read together. */
export interface CurrentRead {
  /** The set summary's generation. */
  generation: number;
  /** `desired` of the nodes answer, or null when it could not be read. */
  desired: NodesResponse['desired'] | null;
}

/**
 * Whether `revision` is the revision the set is on now. The set summary, the desired revision of the nodes
 * answer and the revision itself must agree on the generation, and the content hash must be the desired
 * one, the same identity `deriveFleetState` uses for the target. A revision has no epoch of its own (the
 * epoch is a fence of the set), so only the desired revision carries it. `newestListed` is the newest generation
 * the list shows. The generation alone never counts:
 * with anything missing, or two reads that disagree, no revision is marked.
 */
export function isCurrentRevision(revision: { generation: number; content_sha256: string }, current: CurrentRead | null, newestListed?: number): boolean {
  const desired = current?.desired;
  if (!current || !desired) return false;
  // A list that holds a newer revision than the read says is newer than that read: nothing is current yet.
  if (newestListed !== undefined && newestListed > current.generation) return false;
  return (
    desired.content_sha256 !== null &&
    revision.generation === current.generation &&
    desired.generation === current.generation &&
    revision.content_sha256 === desired.content_sha256
  );
}

/**
 * Reads what decides "current": the set summary and, from one node's page, the `desired` revision of the answer.
 * A failed set read rejects (the caller shows the failure and retries); a failed nodes read leaves `desired`
 * null, so nothing is marked. `read` goes to both calls.
 */
export async function readCurrent(api: ManagedApi, setId: string, read: ReadOptions): Promise<CurrentRead> {
  const [set, nodes] = await Promise.all([api.getSet(setId, read), api.listNodes(setId, { limit: 1 }, read).catch(() => null)]);
  return { generation: set.generation, desired: nodes?.desired ?? null };
}

const t = managedStrings.revisions;

/** The first characters of a content hash, cleaned (a server value is never shown as it came). */
export const shortHash = (value: unknown): string => [...cleanText(value)].slice(0, 12).join('');
/** The hash to copy: cleaned and bounded. */
export const copyHash = (value: unknown): string => [...cleanText(value)].slice(0, 128).join('');

/** "Publish", "Rollback · Rollback of generation 3": only known kinds get our words, any other value is cleaned text. */
export function kindText(kind: unknown, rollbackOf: unknown): string {
  const known = typeof kind === 'string' && Object.hasOwn(t.kinds, kind);
  const label = kind === null || kind === undefined ? t.kinds.publish! : known ? t.kinds[kind]! : cleanShort(kind);
  return rollbackOf ? `${label} · ${t.rollbackOf(cleanShort(rollbackOf))}` : label;
}

/** The staleness limit: "No limit" for none, a human duration for a number, cleaned text for anything else. */
export function limitText(value: unknown): string {
  if (value === null || value === undefined || value === 0) return t.noLimit;
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? humanDuration(value) : cleanShort(value);
}
