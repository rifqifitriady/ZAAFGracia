import Ajv2020, { type ErrorObject } from 'ajv/dist/2020';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';

/** Same shape as the Rust compiler's errors so U2 can map both onto the same fields. */
export interface SchemaIssue {
  code: string;
  /** RFC 6901 JSON pointer into the draft document. */
  pointer: string;
  message: string;
  /** Set to 'rust' for errors from the Rust compiler (local console validation). */
  source?: 'rust';
}

// strictRequired is off: the schema's if/then blocks require properties declared on the parent.
const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false });
const validate = ajv.compile(schema);

// `$defs/policy` refers to `$defs/cidr` and `$defs/headerName` (E1a), so Ajv compiles it as its own
// function and reports its paths from that schema's root (`#/oneOf/N/...`); `#/$defs/policy/oneOf/N/...`
// is the form of an inlined policy schema.
const POLICY_BRANCH = /^#(?:\/\$defs\/policy)?\/oneOf\/(\d+)\//;
export const POLICY_KINDS = ['local_rate_limit', 'jwt', 'ip_access', 'cors'] as const;
/** The `ip_access` branch's "allow, deny or both" anyOf: its clauses are reported once, as the anyOf. */
const IP_ACCESS_ANY_OF = /^#(?:\/\$defs\/policy)?\/oneOf\/2\/anyOf(\/|$)/;
/** Address list entries (`$defs/cidr`) and header-name list entries (`$defs/headerName`). */
const CIDR_ENTRY = /\/(allow|deny|trusted_proxies)\/\d+$/;
const HEADER_ENTRY = /\/(allow_headers|expose_headers|input_headers|owned_headers)\/\d+$/;

// `$defs/plugin` is a oneOf as well (C4a): the Lua form first, the Python form second. Ajv reports
// its paths from the schema's root too (`#/oneOf/N/...`), the same shape as a policy's, so the
// instance path tells the two apart.
const PLUGIN_ENTRY = /^\/spec\/plugins\/\d+(\/|$)/;
export const PLUGIN_KINDS = ['lua', 'python'] as const;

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

/** A plugin without `kind` is a Lua plugin; any other value of `kind` matches no branch. */
function pluginBranch(kind: unknown): number {
  return kind === undefined ? 0 : PLUGIN_KINDS.indexOf(kind as (typeof PLUGIN_KINDS)[number]);
}

/** Policies and plugins are a oneOf; keep only errors from the branch that matches the entry's `kind`. */
function relevant(error: ErrorObject, document: unknown): boolean {
  const branch = POLICY_BRANCH.exec(error.schemaPath);
  if (!branch) return true;
  if (PLUGIN_ENTRY.test(error.instancePath)) {
    const pluginPointer = error.instancePath.split('/').slice(0, 4).join('/');
    const kind = (valueAt(document, pluginPointer) as { kind?: unknown } | undefined)?.kind;
    const index = pluginBranch(kind);
    return index === -1 || index === Number(branch[1]);
  }
  const policyPointer = error.instancePath.split('/').slice(0, 4).join('/');
  const kind = (valueAt(document, policyPointer) as { kind?: unknown } | undefined)?.kind;
  const index = POLICY_KINDS.indexOf(kind as (typeof POLICY_KINDS)[number]);
  return index === -1 || index === Number(branch[1]);
}

function describe(error: ErrorObject): SchemaIssue {
  const { keyword, params, instancePath } = error;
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
    case 'anyOf':
      return IP_ACCESS_ANY_OF.test(error.schemaPath)
        ? { code: 'schema.anyOf', pointer: instancePath, message: 'Add at least one range to Allow or Deny.' }
        : { code: 'schema.anyOf', pointer: instancePath, message: `Value ${error.message ?? 'is invalid'}.` };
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
  if (validate(document)) return [];
  const seen = new Set<string>();
  const issues: SchemaIssue[] = [];
  for (const error of validate.errors ?? []) {
    if (error.keyword === 'oneOf' || error.keyword === 'if' || !relevant(error, document)) continue;
    if (error.keyword !== 'anyOf' && IP_ACCESS_ANY_OF.test(error.schemaPath)) continue;
    const issue = describe(error);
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
