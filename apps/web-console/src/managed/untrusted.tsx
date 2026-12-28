import { useState } from 'react';
import { managedStrings } from '../i18n/managed';
import styles from './Managed.module.css';

/**
 * Characters that never belong in a displayed value: C0/C1 controls (a tab and a newline are kept), the
 * bidirectional marks, embeddings, overrides and isolates (U+061C, U+200E/F, U+202A-E, U+2066-9) and the
 * line and paragraph separators (U+2028/9).
 */
// eslint-disable-next-line no-control-regex
const UNSAFE = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g;

export const MAX_UNTRUSTED = 512;

/** `cleanText` and cut at `max` characters (a short server value such as a state, a mode or a count). */
export function cleanShort(value: unknown, max = 32): string {
  const chars = [...cleanText(value)];
  return chars.length > max ? `${chars.slice(0, max).join('')}…` : chars.join('');
}

/**
 * Replaces control and bidirectional-override characters with U+FFFD. Tabs and newlines are kept. A value that cannot
 * be turned into text (an object whose `toString` is not a function or throws, one with no prototype) is empty text:
 * a broken answer must not throw while a page renders.
 */
export function cleanText(value: unknown): string {
  let text: string;
  try {
    text = String(value ?? '');
  } catch {
    text = '';
  }
  return text.replace(UNSAFE, '\ufffd');
}

/**
 * Text that did not come from the signed-in user (node messages, descriptions, actors, versions,
 * problem titles). It is always a React text child, cut at 512 characters with an expander, and never
 * an href, an id or a CSS value.
 */
export function UntrustedText({ value, code = false }: { value: unknown; code?: boolean }) {
  const [open, setOpen] = useState(false);
  const text = cleanText(value);
  const chars = [...text];
  const long = chars.length > MAX_UNTRUSTED;
  const shown = long && !open ? `${chars.slice(0, MAX_UNTRUSTED).join('')}…` : text;
  const body = code ? <code>{shown}</code> : <span>{shown}</span>;
  return (
    <>
      <bdi>{body}</bdi>
      {long && (
        <>
          {' '}
          <button type="button" className={styles.linkButton} onClick={() => setOpen(!open)} aria-expanded={open}>
            {open ? managedStrings.untrusted.showLess : managedStrings.untrusted.showMore}
          </button>
        </>
      )}
    </>
  );
}

const SECRET_KEY = /secret|token|password|passwd|api_?key|key|credential|authorization|private/i;

/** Marker that replaces a masked value; there is no reveal control (D21). */
export const MASKED = '••• masked';

/** The two values the native schema allows for the key of a rate limit (`policies[].key`): a choice, not a secret. */
const RATE_LIMIT_KEYS = new Set(['client_ip', 'jwt_subject']);

/**
 * A value that cannot be a secret whatever its key is called: a boolean (`allow_credentials` of a CORS policy is
 * one), and the schema's own choices for the key of a rate limit. Masking these only hides what a reviewer
 * must read (a policy that starts allowing credentials), so the name heuristic leaves them alone.
 */
export function neverSecret(value: unknown, key: string): boolean {
  return typeof value === 'boolean' || (key === 'key' && typeof value === 'string' && RATE_LIMIT_KEYS.has(value));
}

/** A credential by its shape: an `Authorization` style `Bearer <token>`, or a JWT (three dot-separated base64url segments). */
const BEARER = /\bbearer\s+\S/i;
const JWT_HEADER = /^eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*$/;
const THREE_SEGMENTS = /^[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}$/;

/** True when the text looks like a bearer credential or a JWT, whatever key it is under. */
export function looksLikeCredential(text: string): boolean {
  const trimmed = text.trim();
  return BEARER.test(trimmed) || JWT_HEADER.test(trimmed) || THREE_SEGMENTS.test(trimmed);
}

/**
 * A deep copy in which every value under a key that looks secret is replaced by MASKED (a null or
 * missing value has nothing to hide and stays). A heuristic: it masks by the key's name and, with
 * `byValue`, also a text that looks like a credential (`Bearer ...`, a JWT) under any key, nested too.
 */
export function maskSecrets(value: unknown, key = '', byValue = false): unknown {
  if (key && SECRET_KEY.test(key) && value !== null && value !== undefined && !neverSecret(value, key)) return MASKED;
  if (byValue && typeof value === 'string' && looksLikeCredential(value)) return MASKED;
  if (Array.isArray(value)) return value.map((entry) => maskSecrets(entry, '', byValue));
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value as Record<string, unknown>).map(([k, v]) => [k, maskSecrets(v, k, byValue)]));
  }
  return value;
}
