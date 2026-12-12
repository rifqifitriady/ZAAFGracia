import type { GatewayConfig } from '../contract/native-config';

/** Serialises the draft exactly as `gatewayd check --config FILE` expects it. */
export function draftToJson(config: GatewayConfig): string {
  return `${JSON.stringify(config, null, 2)}\n`;
}

export function downloadDraft(config: GatewayConfig, filename = 'gateway-draft.json'): void {
  const url = URL.createObjectURL(new Blob([draftToJson(config)], { type: 'application/json' }));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  URL.revokeObjectURL(url);
}
