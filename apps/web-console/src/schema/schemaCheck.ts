import type { ErrorObject } from 'ajv';
import { isReservedIdentityHeader } from './identityPrefix';

/** Same shape as the Rust compiler's errors so U2 can map both onto the same fields. */
export interface SchemaIssue {
  code: string;
  /** RFC 6901 JSON pointer into the draft document. */
  pointer: string;
  message: string;
  /** Set to 'rust' for errors from the Rust compiler (local console validation). */
  source?: 'rust';
}

// The validator is generated at build time (scripts/gen-validator.mjs, Ajv's standalone output): Ajv's compiler
// builds validators with `new Function`, which the managed console server's Content-Security-Policy forbids.
// schemaCheck.csp.test.ts imports and runs this module under a Function and an eval that throw.
//
// The generated code is about 150 kB once minified; in the main chunk it took that chunk past its 790 kB budget
// (scripts/check-chunks.mjs), so it is a chunk of its own. `checkSchema` stays synchronous, but the chunk has to
// be loaded first: bootstrap.tsx waits for `loadSchemaValidator()` before it renders anything, and the test
// setup does the same.
type Validate = typeof import('./generated/nativeValidator').default;
let validate: Validate | undefined;
let loading: Promise<void> | undefined;

/** Loads the generated validator (once; later calls return the same promise). Await it before the first `checkSchema`. */
export function loadSchemaValidator(): Promise<void> {
  loading ??= import('./generated/nativeValidator').then(
    (module) => {
      validate = module.default;
    },
    (error: unknown) => {
      loading = undefined; // a failed download can be tried again
      throw error;
    },
  );
  return loading;
}

// `$defs/policy` refers to `$defs/cidr` and `$defs/headerName` (E1a), and `$defs/routeFilter` to the
// header, query and change defs (E1b), so Ajv compiles each as its own function and reports its paths
// from that schema's root (`#/oneOf/N/...`); `#/$defs/policy/oneOf/N/...` is the form of an inlined
// schema. Both oneOf lists therefore look alike and `oneOfKind` tells them apart by the instance path.
const ONE_OF_BRANCH = /^#(?:\/\$defs\/(?:policy|routeFilter|plugin))?\/oneOf\/(\d+)\//;
export const POLICY_KINDS = [
  'local_rate_limit',
  'jwt',
  'ip_access',
  'cors',
  'authorization',
  'response_cache',
  'api_key',
  'client_cert',
  'introspection',
] as const;
export const FILTER_TYPES = [
  'url_rewrite',
  'request_header_modifier',
  'response_header_modifier',
  'request_query_modifier',
] as const;
/** The `anyOf` of "allow, deny or both" (ip_access) and "something to do" (filters): clauses are reported once, as the anyOf. */
const ANY_OF = /^#(?:\/\$defs\/(?:policy|routeFilter))?\/oneOf\/(\d+)\/anyOf(\/|$)/;
/** Address list entries (`$defs/cidr`) and header-name list entries (`$defs/headerName`). */
const CIDR_ENTRY = /\/(allow|deny|trusted_proxies)\/\d+$/;
const HEADER_ENTRY = /\/(allow_headers|expose_headers|input_headers|owned_headers)\/\d+$/;
/** Names in a filter: `/set/N/name`, `/add/N/name` and `/remove/N`; values: `/set/N/value`, `/add/N/value`. */
const FILTER_NAME = /^\/spec\/routes\/\d+\/filters\/\d+\/(?:(?:set|add)\/\d+\/name|remove\/\d+)$/;
const FILTER_VALUE = /^\/spec\/routes\/\d+\/filters\/\d+\/(?:set|add)\/\d+\/value$/;

// `$defs/plugin` is a oneOf as well (C4a): the Lua form first, the Python form second. Ajv reports
// its paths from the schema's root too (`#/oneOf/N/...`), the same shape as a policy's, so the
// instance path tells the lists apart.
export const PLUGIN_KINDS = ['lua', 'python'] as const;

type OneOfKind = { list: 'policy' | 'filter' | 'plugin'; resource: string };

/** Which oneOf an error belongs to, and the pointer of the policy, filter or plugin it is about. */
function oneOfKind(instancePath: string): OneOfKind | undefined {
  const parts = instancePath.split('/');
  if (parts[2] === 'policies') return { list: 'policy', resource: parts.slice(0, 4).join('/') };
  if (parts[2] === 'plugins' && parts.length >= 4) return { list: 'plugin', resource: parts.slice(0, 4).join('/') };
  if (parts[2] === 'routes' && parts[4] === 'filters') return { list: 'filter', resource: parts.slice(0, 6).join('/') };
  return undefined;
}

/** The value at an RFC 6901 pointer, or undefined when the path does not exist. */
export function valueAt(document: unknown, pointer: string): unknown {
  if (pointer === '') return document;
  return pointer
    .slice(1)
    .split('/')
    .map((part) => part.replace(/~1/g, '/').replace(/~0/g, '~'))
    .reduce<unknown>(
      (node, key) => (node !== null && typeof node === 'object' ? (node as Record<string, unknown>)[key] : undefined),
      document,
    );
}

/** The defs a filter's names and values are checked against, by filter type; every other filter def is noise. */
const FILTER_DEFS: Record<(typeof FILTER_TYPES)[number], readonly string[]> = {
  url_rewrite: [],
  request_header_modifier: ['requestHeaderName', 'headerValue'],
  response_header_modifier: ['responseHeaderName', 'headerValue'],
  request_query_modifier: ['queryName', 'queryValue'],
};
const FILTER_DEF = /^#\/\$defs\/(requestHeaderName|responseHeaderName|headerValue|queryName|queryValue)\//;

/** A plugin without `kind` is a Lua plugin (branch 0); any other value of `kind` matches no branch. */
function pluginBranch(kind: unknown): number {
  return kind === undefined ? 0 : PLUGIN_KINDS.indexOf(kind as (typeof PLUGIN_KINDS)[number]);
}

/**
 * Policies (by `kind`), plugins (by `kind`, Lua when missing) and route filters (by `type`) are oneOf
 * lists; keep only errors from the branch that matches the item's discriminator. A filter's name and value defs are compiled on
 * their own, so their errors carry no branch: they are kept when the filter's type uses the def.
 */
function relevant(error: ErrorObject, document: unknown): boolean {
  const where = oneOfKind(error.instancePath);
  const def = FILTER_DEF.exec(error.schemaPath);
  if (def && where?.list === 'filter') {
    const type = (valueAt(document, where.resource) as { type?: unknown } | undefined)?.type;
    return typeof type !== 'string' || !Object.hasOwn(FILTER_DEFS, type) || FILTER_DEFS[type as keyof typeof FILTER_DEFS].includes(def[1]!);
  }
  const branch = ONE_OF_BRANCH.exec(error.schemaPath);
  if (!branch || !where) return true;
  const item = valueAt(document, where.resource) as { kind?: unknown; type?: unknown } | undefined;
  const index =
    where.list === 'policy'
      ? POLICY_KINDS.indexOf(item?.kind as (typeof POLICY_KINDS)[number])
      : where.list === 'plugin'
        ? pluginBranch(item?.kind)
        : FILTER_TYPES.indexOf(item?.type as (typeof FILTER_TYPES)[number]);
  return index === -1 || index === Number(branch[1]);
}

const MANAGED = 'This header is managed by the gateway and cannot be changed here.';

function describe(error: ErrorObject, document: unknown): SchemaIssue {
  const { keyword, params, instancePath } = error;
  if (FILTER_NAME.test(instancePath) && (keyword === 'pattern' || keyword === 'not')) {
    const value = String(valueAt(document, instancePath));
    const filterType = (valueAt(document, instancePath.split('/').slice(0, 6).join('/')) as { type?: string }).type;
    const query = filterType === 'request_query_modifier';
    const owned =
      keyword === 'not' ||
      value.startsWith('x-forwarded-') ||
      value.startsWith('access-control-') ||
      isReservedIdentityHeader(value);
    return {
      code: `schema.${keyword}`,
      pointer: instancePath,
      message: query
        ? 'Must be visible ASCII without &, =, #, ", < or >.'
        : owned
          ? MANAGED
          : 'Must be a lowercase HTTP header name.',
    };
  }
  if (FILTER_VALUE.test(instancePath) && keyword === 'pattern') {
    const filterType = (valueAt(document, instancePath.split('/').slice(0, 6).join('/')) as { type?: string }).type;
    return {
      code: 'schema.pattern',
      pointer: instancePath,
      message:
        filterType === 'request_query_modifier'
          ? 'Must be visible ASCII without &, #, ", < or >.'
          : 'Must be visible ASCII, space or tab, without spaces at either end.',
    };
  }
  if (CIDR_ENTRY.test(instancePath) && ['pattern', 'minLength', 'maxLength'].includes(keyword)) {
    return {
      code: `schema.${keyword}`,
      pointer: instancePath,
      message: 'Must be an IPv4 or IPv6 address or CIDR range, such as 10.0.0.0/8 or 2001:db8::/32.',
    };
  }
  if (HEADER_ENTRY.test(instancePath) && (keyword === 'pattern' || keyword === 'not')) {
    return {
      code: `schema.${keyword}`,
      pointer: instancePath,
      message: keyword === 'not' ? '* is not supported. List the header names.' : 'Must be a lowercase HTTP header name.',
    };
  }
  switch (keyword) {
    case 'required': {
      const property = (params as { missingProperty: string }).missingProperty;
      return { code: 'schema.required', pointer: `${instancePath}/${property}`, message: 'This field is required.' };
    }
    case 'additionalProperties': {
      const property = (params as { additionalProperty: string }).additionalProperty;
      return {
        code: 'schema.unknown_field',
        pointer: `${instancePath}/${property}`,
        message: `Unknown field "${property}".`,
      };
    }
    case 'minItems': {
      const limit = (params as { limit: number }).limit;
      return {
        code: 'schema.min_items',
        pointer: instancePath,
        message: `Add at least ${limit} item${limit === 1 ? '' : 's'}.`,
      };
    }
    case 'maxItems': {
      const limit = (params as { limit: number }).limit;
      return { code: 'schema.max_items', pointer: instancePath, message: `Remove items: at most ${limit}.` };
    }
    case 'anyOf': {
      const branch = ANY_OF.exec(error.schemaPath);
      const list = oneOfKind(instancePath)?.list;
      if (branch && list === 'policy') {
        return { code: 'schema.anyOf', pointer: instancePath, message: 'Add at least one range to Allow or Deny.' };
      }
      if (branch && list === 'filter') {
        return {
          code: 'schema.anyOf',
          pointer: instancePath,
          message: branch[1] === '0' ? 'Set the upstream host, the path or both.' : 'Add at least one change.',
        };
      }
      return { code: 'schema.anyOf', pointer: instancePath, message: `Value ${error.message ?? 'is invalid'}.` };
    }
    case 'pattern':
      return {
        code: 'schema.pattern',
        pointer: instancePath,
        message: instancePath.endsWith('/value')
          ? 'Must start with "/".'
          : instancePath.endsWith('/jwks_url')
            ? 'Must be an https:// URL.'
            : 'Use lowercase letters, digits and hyphens, starting with a letter (max 63).',
      };
    default:
      return { code: `schema.${keyword}`, pointer: instancePath, message: `Value ${error.message ?? 'is invalid'}.` };
  }
}

/** Structure-only check against the shared JSON Schema. Semantic validation belongs to the Rust compiler (U2). */
export function checkSchema(document: unknown): SchemaIssue[] {
  if (!validate) throw new Error('The schema validator is not loaded: await loadSchemaValidator() first.');
  if (validate(document)) return [];
  const seen = new Set<string>();
  const issues: SchemaIssue[] = [];
  for (const error of validate.errors ?? []) {
    if (error.keyword === 'oneOf' || error.keyword === 'if' || !relevant(error, document)) continue;
    if (error.keyword !== 'anyOf' && ANY_OF.test(error.schemaPath) && oneOfKind(error.instancePath)) continue;
    const issue = describe(error, document);
    const key = `${issue.pointer}|${issue.code}`;
    if (!seen.has(key)) {
      seen.add(key);
      issues.push(issue);
    }
  }
  return issues;
}

/**
 * Issues found in `checked` that still apply to `edited`: those whose value at the pointer is the
 * same in both. An editor uses it for Rust compiler errors, which describe the saved draft and must
 * not stay on a field whose value the user has changed since.
 */
export function unchangedIssues(issues: SchemaIssue[], checked: unknown, edited: unknown): SchemaIssue[] {
  return issues.filter(
    (issue) => JSON.stringify(valueAt(checked, issue.pointer)) === JSON.stringify(valueAt(edited, issue.pointer)),
  );
}

/** Issues at `pointer` or below it, e.g. issuesUnder(issues, '/spec/routes/0'). */
export function issuesUnder(issues: SchemaIssue[], pointer: string): SchemaIssue[] {
  return issues.filter((issue) => issue.pointer === pointer || issue.pointer.startsWith(`${pointer}/`));
}
