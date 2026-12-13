import type { GatewayConfig } from '../contract/native-config';

/** GET /api/auth/session, POST /api/auth/login and POST /api/auth/password. */
export interface SessionInfo {
  user: string;
  must_change_password: boolean;
}

/** GET /api/console/context. */
export interface ConsoleContext {
  mode: 'local';
  source: 'file';
  runtime_connected: boolean;
  capabilities: { validate: boolean; explain: boolean; apply: boolean };
  user: string;
}

/** GET /api/console/draft. `version` is also the ETag. */
export interface DraftResponse {
  version: number;
  draft: GatewayConfig;
  base: GatewayConfig;
}

/** One error from the Rust compiler, same shape as the schema check's issues. */
export interface RustError {
  code: string;
  pointer: string;
  message: string;
}

/** POST /api/console/validate. */
export interface ValidationResult {
  version: number;
  valid: boolean;
  errors: RustError[];
}

export interface ExplainHeader {
  name: string;
  value: string;
}

/** POST /api/console/explain body. */
export interface ExplainRequest {
  host: string;
  method: string;
  path: string;
  headers: ExplainHeader[];
  listener?: string;
}

/** POST /api/console/explain on a valid draft: gatewayd's static routing answer. */
export interface ExplainMatch {
  version: number;
  valid: true;
  matched: boolean;
  evaluation_scope: string;
  listener_id: string | null;
  route_id: string | null;
  action: { type: 'forward'; backend_refs: Array<{ backend_id: string; weight: number }> } | null;
  policy_ids?: string[];
  plugin_ids?: string[];
}

/** An invalid draft cannot be explained; the answer is its validation result. */
export type ExplainResponse = ExplainMatch | (ValidationResult & { valid: false });
