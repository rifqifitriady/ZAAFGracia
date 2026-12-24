import type { GatewayConfig } from '../contract/native-config';
import demoJson from '../../../../examples/standalone/gateway-demo.json';

/**
 * The larger demonstration configuration (examples/standalone/gateway-demo.json): about 20 to 30 listeners,
 * routes, upstreams and policies, so the pages of example mode have something to show. Only the example-mode
 * root uses it, and the start-up imports this module on demand, so it stays out of the main chunk. Tests and
 * the other examples keep the small configuration (`loadExampleConfig`). Always cloned before use.
 */
export function loadDemoConfig(): GatewayConfig {
  return structuredClone(demoJson as GatewayConfig);
}
