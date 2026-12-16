/**
 * Which console is behind this origin? The managed console server answers `GET /api/auth/session` with
 * 200 and a `csrf_token`, or with 401 and `mode: "managed"`. Anything else is the local console or, with no
 * JSON answer at all (`pnpm dev` alone), example mode. A network failure, a server error and a busy answer
 * (429) are reported as `unreachable` so the page can offer Try again instead of silently falling back to
 * example mode or deciding on the wrong console.
 */
export type Discovered = { mode: 'managed' | 'local' | 'example' | 'unreachable' };

export async function discoverMode(fetchImpl: typeof fetch = (...args) => fetch(...args)): Promise<Discovered> {
  let response: Response;
  try {
    response = await fetchImpl('/api/auth/session', { credentials: 'same-origin', headers: { Accept: 'application/json' } });
  } catch {
    return { mode: 'unreachable' };
  }
  if (response.status >= 500 || response.status === 429) return { mode: 'unreachable' };
  if (!/^application\/(problem\+)?json\b/i.test(response.headers.get('content-type') ?? '')) return { mode: 'example' };
  let body: unknown;
  try {
    body = await response.json();
  } catch {
    return { mode: 'unreachable' };
  }
  const record = body && typeof body === 'object' ? (body as Record<string, unknown>) : {};
  if (record.mode === 'managed' || typeof record.csrf_token === 'string') return { mode: 'managed' };
  return { mode: 'local' };
}

/** `/sets/<name>/...` is a deployment set's console; the router's basename is `/sets/<name>`. */
export function basenameFor(pathname: string): string {
  const match = /^\/sets\/([^/]+)(?:\/|$)/.exec(pathname);
  return match ? `/sets/${match[1]}` : '';
}

/** The set name in a basename, decoded; null at the root. */
export function setNameOf(basename: string): string | null {
  const match = /^\/sets\/([^/]+)$/.exec(basename);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]!);
  } catch {
    return null;
  }
}
