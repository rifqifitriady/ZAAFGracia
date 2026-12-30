import Ajv2020 from 'ajv/dist/2020';
import { describe, expect, it } from 'vitest';
import cases from '../../../../contracts/config/test-vectors/introspection-config-parity-v1.json';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
import { checkSchema } from './schemaCheck';

// Schema-versus-Rust parity for the `introspection` policy and the jwt `token_profile` and `required_claims`
// fields. The same file is read by crates/gateway-config/tests/introspection_config_parity.rs, which holds
// `parse_config` to the `rust` verdicts; this file holds the JSON Schema, through the console's own schema
// check, to the `schema` verdicts. A case whose two verdicts differ carries the reason.

interface Case {
  id: string;
  what: string;
  spec: Record<string, unknown>;
  schema: 'accept' | 'refuse';
  rust: 'accept' | 'refuse';
  rust_problem?: [string, string];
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

describe('introspection configuration parity cases', () => {
  it('is a version 1 file with unique ids', () => {
    expect(cases.version).toBe(1);
    // Pinned, not derived from the file: dropping a case is a deliberate edit of this file and of the Rust test.
    expect(all.length).toBe(102);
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
    // The Rust parser accepts 46 and refuses 56; the schema is stricter on the two explicit-null cases only.
    expect(accepted).toBe(44);
    expect(refused).toBe(58);
  });

  it('reports each refusal at the pointer the Rust parser reports, or below it', () => {
    // Where both refuse, the console check names the pointer of the parser's first problem or a pointer under
    // it, so a refusal for another reason (a typo in a case) is caught here too. The parser reports an unknown
    // key of a `client_auth` block at the block, not at the key; the schema reports it at the key, under the block.
    // The parser names the repeated entry of a list; the schema names the list.
    for (const entry of all.filter((candidate) => candidate.schema === 'refuse' && candidate.rust === 'refuse')) {
      const pointer = entry.rust_problem?.[1];
      expect(pointer, `${entry.id}: a refusal names its code and pointer`).toBeDefined();
      const pointers = checkSchema(documentOf(entry)).map((issue) => issue.pointer);
      const list = pointer!.replace(/\/\d+$/, '');
      const reported = pointers.some((found) => found === pointer || found.startsWith(`${pointer}/`) || found === list);
      expect(reported, `${entry.id}: expected an issue at ${pointer}, got ${pointers.join(', ')}`).toBe(true);
    }
  });

  it('agrees with the bare Ajv verdict, so the console filter hides no refusal', () => {
    for (const entry of all) {
      const doc = documentOf(entry);
      expect(checkSchema(doc).length === 0, entry.id).toBe(validate(doc));
    }
  });

  it('gives a case two different verdicts only with a reason, and only where the schema is stricter', () => {
    for (const entry of all) {
      expect(entry.schema !== entry.rust, `${entry.id}: divergence and verdicts disagree`).toBe(Boolean(entry.divergence));
    }
    // The schema is stricter only where the gateway reads an explicit null as absent.
    const stricter = all.filter((entry) => entry.schema === 'refuse' && entry.rust === 'accept').map((entry) => entry.id);
    expect([...stricter].sort()).toEqual(['intro_identity_null', 'jwt_profile_null']);
    expect(all.some((entry) => entry.schema === 'accept' && entry.rust === 'refuse')).toBe(false);
  });
});
