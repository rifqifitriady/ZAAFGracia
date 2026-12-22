import type { GatewayConfig } from '../contract/native-config';
import exampleJson from '../../../../examples/standalone/gateway.json';
import demoJson from '../../../../examples/standalone/gateway-demo.json';

/** The bundled example configuration. Always cloned before use; never mutated. */
export function loadExampleConfig(): GatewayConfig {
  return structuredClone(exampleJson as GatewayConfig);
}

/**
 * The larger demonstration configuration (examples/standalone/gateway-demo.json): about 20 to 30 listeners,
 * routes, upstreams and policies, so the pages of example mode have something to show. Only the example-mode
 * root uses it; tests and the other examples keep the small configuration above. Always cloned before use.
 */
export function loadDemoConfig(): GatewayConfig {
  return structuredClone(demoJson as GatewayConfig);
}
