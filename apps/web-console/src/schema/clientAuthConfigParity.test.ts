import Ajv2020 from 'ajv/dist/2020';
import { describe, expect, it } from 'vitest';
import cases from '../../../../contracts/config/test-vectors/client-auth-config-parity-v1.json';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
import { checkSchema } from './schemaCheck';

// Schema-versus-Rust parity for the listener `client_auth` block and the `client_cert` policy. The
// same file is read by crates/gateway-config/tests/client_auth_config_parity.rs, which holds
// `parse_config` to the `rust` verdicts; this file holds the JSON Schema, through the console's own
// schema check, to the `schema` verdicts. A case whose two verdicts differ carries the reason.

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

describe('client certificate configuration parity cases', () => {
  it('is a version 1 file with unique ids', () => {
    expect(cases.version).toBe(1);
    expect(all.length).toBeGreaterThanOrEqual(40);
    expect(new Set(all.map((entry) => entry.id)).size).toBe(all.length);
  });

  it('gives every case the schema verdict, through the console schema check', () => {
    for (const entry of all) {
      const issues = checkSchema(documentOf(entry));
      if (entry.schema === 'accept') {
        expect({ id: entry.id, issues }).toEqual({ id: entry.id, issues: [] });
      } else {
        expect(issues.length, `${entry.id}: expected a refusal`).toBeGreaterThan(0);
      }
    }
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
    // The schema is stricter only where the gateway reads an explicit null as absent (an optional scalar or
    // object; a list set to null is refused by both).
    const stricter = all.filter((entry) => entry.schema === 'refuse' && entry.rust === 'accept').map((entry) => entry.id);
    expect(stricter).toEqual([
      'listener_null',
      'policy_allow_any_null',
      'policy_identity_null',
      'policy_forward_null',
      'policy_tenant_null',
    ]);
  });
});
