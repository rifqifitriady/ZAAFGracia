import type { GatewayConfig } from '../contract/native-config';
import exampleJson from '../../../../examples/standalone/gateway.json';

/** The bundled example configuration. Always cloned before use; never mutated. */
export function loadExampleConfig(): GatewayConfig {
  return structuredClone(exampleJson as GatewayConfig);
}
