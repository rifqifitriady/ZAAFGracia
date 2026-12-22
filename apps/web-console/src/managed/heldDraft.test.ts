import { describe, expect, it } from 'vitest';
import { clearHeldDraft, HOLD_MAX_AGE_MS, HOLD_MAX_CHARS, holdDraft, readHeldDraft, type HeldDraft } from './heldDraft';

class MemoryStorage implements Storage {
  private data = new Map<string, string>();
  get length() {
    return this.data.size;
  }
  clear() {
    this.data.clear();
  }
  getItem(key: string) {
    return this.data.get(key) ?? null;
  }
  key(index: number) {
    return [...this.data.keys()][index] ?? null;
  }
  removeItem(key: string) {
    this.data.delete(key);
  }
  setItem(key: string, value: string) {
    this.data.set(key, value);
  }
}

const NOW = Date.parse('2026-12-21T10:00:00Z');
const entry = (over: Partial<HeldDraft> = {}): HeldDraft => ({ setId: 'S1', subject: 'user-1', baseVersion: 4, savedAt: NOW, draft: { spec: { routes: [] } }, ...over });

describe('the held draft', () => {
  it('keeps the draft, the set, the subject, the base version and the time, and nothing else', () => {
    const storage = new MemoryStorage();
    expect(holdDraft(entry(), storage)).toBe('held');
    expect(storage.length).toBe(1);
    const stored = JSON.parse(storage.getItem(storage.key(0)!)!) as Record<string, unknown>;
    expect(Object.keys(stored).sort()).toEqual(['base_version', 'draft', 'saved_at', 'set_id', 'subject', 'v']);
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW + 1000 }, storage)).toEqual(entry());
  });

  it('keeps one entry per tab: a second set replaces the first', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    holdDraft(entry({ setId: 'S2' }), storage);
    expect(storage.length).toBe(1);
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW }, storage)).toBeNull();
    expect(readHeldDraft({ subject: 'user-1', setId: 'S2', now: NOW }, storage)).not.toBeNull();
  });

  it('does not offer an entry of another set, and keeps it for when its own set is opened', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(readHeldDraft({ subject: 'user-1', setId: 'other', now: NOW }, storage)).toBeNull();
    expect(storage.length).toBe(1);
  });

  it('removes an entry of another person without showing it', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(readHeldDraft({ subject: 'someone-else', setId: 'S1', now: NOW }, storage)).toBeNull();
    expect(storage.length).toBe(0);
  });

  it('removes an entry older than 8 hours and accepts one just under', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW + HOLD_MAX_AGE_MS - 1 }, storage)).not.toBeNull();
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW + HOLD_MAX_AGE_MS }, storage)).toBeNull();
    expect(storage.length).toBe(0);
  });

  it('removes anything that is not an entry of this version', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    const key = storage.key(0)!;
    for (const bad of ['not json', '[]', 'null', '{"v":2}', JSON.stringify({ v: 1, set_id: 'S1', subject: 'user-1', base_version: 'x', saved_at: NOW, draft: {} })]) {
      storage.setItem(key, bad);
      expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW }, storage)).toBeNull();
      expect(storage.length).toBe(0);
      storage.setItem(key, bad);
    }
  });

  it('refuses a draft that is too large for the tab, and drops the older entry so it is not restored by mistake', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    expect(holdDraft(entry({ draft: { text: 'x'.repeat(HOLD_MAX_CHARS) } }), storage)).toBe('too_large');
    expect(storage.length).toBe(0);
  });

  it('says so when the browser will not store it, and does not throw', () => {
    const broken = new MemoryStorage();
    broken.setItem = () => {
      throw new DOMException('quota', 'QuotaExceededError');
    };
    expect(holdDraft(entry(), broken)).toBe('unavailable');
    const denied = {
      get length(): number {
        throw new DOMException('denied', 'SecurityError');
      },
    } as unknown as Storage;
    expect(holdDraft(entry(), denied)).toBe('unavailable');
    expect(readHeldDraft({ subject: 'user-1', setId: 'S1', now: NOW }, denied)).toBeNull();
    expect(() => clearHeldDraft(denied)).not.toThrow();
  });

  it('clears', () => {
    const storage = new MemoryStorage();
    holdDraft(entry(), storage);
    clearHeldDraft(storage);
    expect(storage.length).toBe(0);
  });
});
