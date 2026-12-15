import type { ClientIp, Listener } from '../../contract/native-config';
import { strings } from '../../i18n/strings';
import { listEntries } from '../../ui/listText';
import { isWholeNumber } from '../routes/routeForm';

export type ForwardedHeader = NonNullable<ClientIp['header']>;

/** The listener editor's state: only `client_ip` is editable (bind settings need a restart). */
export interface ListenerForm {
  /** Off writes no `client_ip` key. */
  trust: boolean;
  /** One range per line. */
  trustedProxies: string;
  header: ForwardedHeader;
  maxHops: string;
}

export function toForm(listener: Listener): ListenerForm {
  const clientIp = listener.client_ip;
  return {
    trust: clientIp !== undefined,
    trustedProxies: (clientIp?.trusted_proxies ?? []).join('\n'),
    header: clientIp?.header ?? 'x_forwarded_for',
    maxHops: String(clientIp?.max_hops ?? 1),
  };
}

/**
 * The `client_ip` the form describes, or `null` when trust is off. `header` and `max_hops` are
 * written only when they differ from the default or were written before, so an untouched listener
 * saves unchanged. A maximum that is not a whole number is never coerced: the original (or the
 * default 1) is kept and the editor blocks saving.
 */
export function fromForm(form: ListenerForm, original: Listener): ClientIp | null {
  if (!form.trust) return null;
  const before = original.client_ip;
  const maxHops = isWholeNumber(form.maxHops) ? Number(form.maxHops) : (before?.max_hops ?? 1);
  return {
    trusted_proxies: listEntries(form.trustedProxies),
    ...(form.header !== 'x_forwarded_for' || before?.header !== undefined ? { header: form.header } : {}),
    ...(maxHops !== 1 || before?.max_hops !== undefined ? { max_hops: maxHops } : {}),
  };
}

/** The "Client IP" fact of a listener card. */
export function clientIpSummary(listener: Listener): string {
  const t = strings.listeners;
  const clientIp = listener.client_ip;
  if (!clientIp) return t.connectionAddress;
  return t.clientIpSummary(
    t.headerName(clientIp.header ?? 'x_forwarded_for'),
    clientIp.trusted_proxies.length,
    clientIp.max_hops ?? 1,
  );
}
