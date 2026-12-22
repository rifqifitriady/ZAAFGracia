/**
 * Edits that were not saved when the session ended, kept in this tab's `sessionStorage` across the full-page
 * sign-in (plan decision 5). It holds the draft document, the set, the signed-in subject, the draft version the
 * edits were based on and the time. It never holds a token, is never sent anywhere, and lives only as long as the
 * tab does.
 */
export interface HeldDraft {
  setId: string;
  subject: string;
  baseVersion: number;
  savedAt: number;
  draft: unknown;
}

export type HoldResult = 'none' | 'held' | 'too_large' | 'unavailable';

export const HOLD_MAX_AGE_MS = 8 * 60 * 60 * 1000;
/** Browsers keep about 5 million characters per origin in sessionStorage; stay well under, or nothing else fits. */
export const HOLD_MAX_CHARS = 2_000_000;

const KEY = 'zaaf.managed.heldDraft';
const VERSION = 1;

const defaultStorage = (): Storage => window.sessionStorage;

export function clearHeldDraft(storage?: Storage): void {
  try {
    (storage ?? defaultStorage()).removeItem(KEY);
  } catch {
    // Storage that cannot be reached holds nothing we could leave behind.
  }
}

const isObject = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);
const isVersion = (value: unknown): value is number => typeof value === 'number' && Number.isInteger(value) && value >= 0;

export function holdDraft(entry: HeldDraft, storage?: Storage): HoldResult {
  try {
    const target = storage ?? defaultStorage();
    // An older entry is dropped first: after a failed write it must not be offered in place of this one.
    target.removeItem(KEY);
    // No draft document, nothing to keep.
    if (!isObject(entry.draft)) return 'none';
    // What could not be read back is not reported as kept.
    if (!isVersion(entry.baseVersion) || !Number.isFinite(entry.savedAt)) return 'unavailable';
    const text = JSON.stringify({ v: VERSION, set_id: entry.setId, subject: entry.subject, base_version: entry.baseVersion, saved_at: entry.savedAt, draft: entry.draft });
    if (text.length > HOLD_MAX_CHARS) return 'too_large';
    target.setItem(KEY, text);
    return 'held';
  } catch {
    return 'unavailable';
  }
}

/** The stored entry, or null when it is absent, not valid, of another person, or not from the past 8 hours. */
function readEntry(target: Storage, subject: string, now: number): HeldDraft | null {
  const text = target.getItem(KEY);
  if (text === null) return null;
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return null;
  }
  if (!isObject(value)) return null;
  const { v, set_id, subject: owner, base_version, saved_at, draft } = value;
  if (v !== VERSION || typeof set_id !== 'string' || typeof owner !== 'string' || !isVersion(base_version) || typeof saved_at !== 'number' || !isObject(draft)) return null;
  // A time in the future (a clock that moved, or an entry written by hand) would never expire.
  if (owner !== subject || saved_at > now || now - saved_at >= HOLD_MAX_AGE_MS) return null;
  return { setId: set_id, subject: owner, baseVersion: base_version, savedAt: saved_at, draft };
}

/**
 * The entry for this person and this set, or null. An entry of another person, an expired one and anything that
 * does not look like an entry are removed; an entry of another set stays.
 */
export function readHeldDraft({ subject, setId, now = Date.now() }: { subject: string; setId: string; now?: number }, storage?: Storage): HeldDraft | null {
  try {
    const target = storage ?? defaultStorage();
    const entry = readEntry(target, subject, now);
    if (entry === null) {
      target.removeItem(KEY);
      return null;
    }
    return entry.setId === setId ? entry : null;
  } catch {
    return null;
  }
}

/**
 * Called when a session becomes ready: removes whatever is not this person's and still valid, whichever set it
 * belongs to, so another person's edits do not stay in the tab until a set page happens to read them.
 */
export function purgeHeldDraft({ subject, now = Date.now() }: { subject: string; now?: number }, storage?: Storage): void {
  try {
    const target = storage ?? defaultStorage();
    if (readEntry(target, subject, now) === null) target.removeItem(KEY);
  } catch {
    // Storage that cannot be reached holds nothing to purge.
  }
}
