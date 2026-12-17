/**
 * Addresses the console server hands the page. The page never navigates to one it has not checked here:
 * a compromised or mistaken answer must not be able to send the browser anywhere else.
 */

/** The only sign-in address the console server has (spec section 5.2); `login_url` must be this. */
export const LOGIN_PATH = '/auth/login';

/** An address that is not text, or holds a space, a control character, a backslash or is over-long, is never used. */
const MAX_ADDRESS = 2048;
// eslint-disable-next-line no-control-regex
const UNSAFE_CHARACTER = /[\u0000- \u007f-\u009f\\]/;
const LOOPBACK = new Set(['localhost', '127.0.0.1', '[::1]']);

const plain = (value: unknown): value is string => typeof value === 'string' && value.length > 0 && value.length <= MAX_ADDRESS && !UNSAFE_CHARACTER.test(value);

/**
 * The sign-in path to link to: `/auth/login` itself, or the same address spelled with this origin. No server
 * answer for it (the field is missing) means the default. Anything else, a query and a fragment included, is
 * refused with null.
 */
export function safeLoginUrl(value: unknown, origin: string): string | null {
  if (value === undefined) return LOGIN_PATH;
  if (!plain(value)) return null;
  return value === LOGIN_PATH || value === `${origin}${LOGIN_PATH}` ? LOGIN_PATH : null;
}

export type LogoutTarget = { ok: true; url: string | null } | { ok: false };

/**
 * Where to go after the console server ended the session: nowhere (`null`), a path of this origin, or the
 * identity provider's own sign-out page, an absolute `https` address (`http` only for a loopback host in
 * development) without credentials. The identity provider's host is not known to the page, so it is not
 * compared; the scheme, the shape of the address and the absence of credentials are. The address is returned
 * as it was given.
 */
export function safeLogoutUrl(value: unknown): LogoutTarget {
  if (value === null || value === undefined) return { ok: true, url: null };
  if (!plain(value)) return { ok: false };
  if (value.startsWith('/')) return value.startsWith('//') ? { ok: false } : { ok: true, url: value };
  // The browser would read `https:///x` and `https:/x` as `https://x/`: only the plain form `scheme://host` is taken.
  if (!/^https?:\/\/[^/?#]/i.test(value)) return { ok: false };
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return { ok: false };
  }
  if (parsed.username !== '' || parsed.password !== '' || parsed.hostname === '') return { ok: false };
  if (parsed.protocol === 'https:') return { ok: true, url: value };
  if (parsed.protocol === 'http:' && LOOPBACK.has(parsed.hostname)) return { ok: true, url: value };
  return { ok: false };
}

/** The address of a deployment set's console. A name that would read as a dot segment goes to the set list. */
export function setHref(name: string): string {
  return name === '' || name === '.' || name === '..' ? '/' : `/sets/${encodeURIComponent(name)}/`;
}
