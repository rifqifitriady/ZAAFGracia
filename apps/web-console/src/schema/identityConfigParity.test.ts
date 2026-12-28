import Ajv2020 from 'ajv/dist/2020';
import { describe, expect, it } from 'vitest';
import cases from '../../../../contracts/config/test-vectors/identity-config-parity-v1.json';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
import { checkSchema } from './schemaCheck';

// Schema-versus-Rust parity for the E2b1 shapes. The same file is read by
// crates/gateway-config/tests/identity_config_parity.rs, which holds `parse_config` to the `rust`
// verdicts; this file holds the JSON Schema, through the console's own schema check, to the `schema`
// verdicts. A case whose two verdicts differ carries the reason.

interface Case {
  id: string;
  what: string;
  spec: Record<string, unknown>;
  schema: 'accept' | 'refuse';
  rust: 'accept' | 'refuse';
  divergence?: string;
}

function documentOf(entry: Case): unknown {
  const doc = structuredClone(cases.base) as { spec: Record<string, unknown> };
  Object.assign(doc.spec, entry.spec);
  return doc;
}

const all = cases.cases as Case[];
// The same engine and options as schemaCheck.ts: it is the check that decides, not the console's filter.
const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false });
const validate = ajv.compile(schema);

describe('identity configuration parity cases', () => {
  it('is a version 1 file with enough cases and unique ids', () => {
    expect(cases.version).toBe(1);
    // The exact count: a case dropped, or a schema field added without one, is a deliberate edit of this file.
    expect(all.length).toBe(94);
    expect(new Set(all.map((entry) => entry.id)).size).toBe(all.length);
  });

  it('gives every case the schema verdict, through the console schema check', () => {
    let accepted = 0;
    let refused = 0;
    for (const entry of all) {
      const issues = checkSchema(documentOf(entry));
      if (entry.schema === 'accept') {
        expect({ id: entry.id, issues }).toEqual({ id: entry.id, issues: [] });
        accepted += 1;
      } else {
        expect(issues.length, `${entry.id}: expected a refusal`).toBeGreaterThan(0);
        refused += 1;
      }
    }
    expect(accepted + refused).toBe(all.length);
    expect(accepted).toBe(30);
    expect(refused).toBe(64);
  });

  it('agrees with the bare Ajv verdict, so the console filter hides no refusal', () => {
    for (const entry of all) {
      const doc = documentOf(entry);
      expect(checkSchema(doc).length === 0, entry.id).toBe(validate(doc));
    }
  });

  it('gives a case two different verdicts only with a reason', () => {
    for (const entry of all) {
      const differ = entry.schema !== entry.rust;
      expect(differ, `${entry.id}: divergence and verdicts disagree`).toBe(Boolean(entry.divergence));
    }
    // The schema is stricter where the compile step, not the parser, refuses a value, or where an explicit null is refused.
    const stricter = all.filter((entry) => entry.schema === 'refuse' && entry.rust === 'accept').map((entry) => entry.id);
    expect(stricter.sort()).toEqual([
      'authz_consumer_64_characters',
      'authz_consumer_64_characters_require',
      'authz_consumer_leading_hyphen',
      'authz_consumer_leading_hyphen_require',
      'authz_consumer_underscore',
      'authz_consumer_underscore_require',
      'authz_consumer_unknown_method',
      'authz_consumer_unknown_method_require',
      'authz_consumer_uppercase_slug',
      'authz_consumer_uppercase_slug_require',
      'authz_consumer_uppercase_uuid',
      'authz_consumer_uppercase_uuid_require',
      'authz_consumer_without_method',
      'authz_consumer_without_method_require',
      'authz_tenant_leading_digit',
      'authz_tenant_leading_digit_deny',
      'authz_tenant_not_slug',
      'authz_tenant_not_slug_deny',
      'jwt_identity_null',
    ]);
    expect(all.some((entry) => entry.schema === 'accept' && entry.rust === 'refuse')).toBe(false);
  });
});
