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

export function holdDraft(entry: HeldDraft, storage?: Storage): HoldResult {
  try {
    const target = storage ?? defaultStorage();
    // An older entry is dropped first: after a failed write it must not be offered in place of this one.
    target.removeItem(KEY);
    const text = JSON.stringify({ v: VERSION, set_id: entry.setId, subject: entry.subject, base_version: entry.baseVersion, saved_at: entry.savedAt, draft: entry.draft });
    if (text.length > HOLD_MAX_CHARS) return 'too_large';
    target.setItem(KEY, text);
    return 'held';
  } catch {
    return 'unavailable';
  }
}

/**
 * The entry for this person and this set, or null. An entry of another person, an entry older than
 * `HOLD_MAX_AGE_MS` and anything that does not look like an entry are removed; an entry of another set stays.
 */
export function readHeldDraft({ subject, setId, now = Date.now() }: { subject: string; setId: string; now?: number }, storage?: Storage): HeldDraft | null {
  try {
    const target = storage ?? defaultStorage();
    const text = target.getItem(KEY);
    if (text === null) return null;
    const drop = () => {
      target.removeItem(KEY);
      return null;
    };
    let value: unknown;
    try {
      value = JSON.parse(text);
    } catch {
      return drop();
    }
    if (typeof value !== 'object' || value === null || Array.isArray(value)) return drop();
    const record = value as Record<string, unknown>;
    if (record.v !== VERSION || typeof record.set_id !== 'string' || typeof record.subject !== 'string' || typeof record.base_version !== 'number' || typeof record.saved_at !== 'number' || !('draft' in record)) {
      return drop();
    }
    if (record.subject !== subject || now - record.saved_at >= HOLD_MAX_AGE_MS) return drop();
    if (record.set_id !== setId) return null;
    return { setId: record.set_id, subject: record.subject, baseVersion: record.base_version, savedAt: record.saved_at, draft: record.draft };
  } catch {
    return null;
  }
}
