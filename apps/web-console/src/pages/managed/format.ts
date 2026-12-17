import { strings } from '../../i18n/strings';

/** Local time for display; the UTC form goes in the `title` (spec section 16). */
export function localTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return new Intl.DateTimeFormat(strings.shell.locale, { dateStyle: 'medium', timeStyle: 'medium' }).format(date);
}

export function utcTime(iso: string | null | undefined): string {
  if (!iso) return '';
  const date = new Date(iso);
  // A value the server sent that is not a time has no UTC form (and `toISOString` would throw on it).
  return Number.isNaN(date.getTime()) ? '' : date.toISOString().replace('T', ' ').replace(/\.\d+Z$/, ' UTC');
}

/** "about 5 minutes", "1 h 30 min": a human reading of a duration in seconds. */
export function humanDuration(seconds: number): string {
  if (seconds <= 0) return '0 s';
  const d = Math.floor(seconds / 86400);
  const h = Math.floor((seconds % 86400) / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.floor(seconds % 60);
  const parts = [d && `${d} d`, h && `${h} h`, m && `${m} min`, s && !d && !h && `${s} s`].filter(Boolean);
  return parts.join(' ');
}
