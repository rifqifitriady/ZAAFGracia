import Ajv2020 from 'ajv/dist/2020';
import { describe, expect, it } from 'vitest';
import cases from '../../../../contracts/config/test-vectors/plugin-config-parity-v1.json';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
import { checkSchema } from './schemaCheck';

// Schema-versus-Rust parity for the plugin configuration shape (C4a). The same file is read by
// crates/gateway-config/tests/plugin_config_parity.rs, which holds `parse_config` to the `rust`
// verdicts; this file holds the JSON Schema, through the console's own schema check, to the `schema`
// verdicts. A case whose two verdicts differ carries the reason (JSON Schema cannot count bytes or
// measure a serialized object, and the gateway reads an explicit null as absent; the `*_null` cases pin it).

type Verdict = { verdict: 'accept' } | { verdict: 'refuse'; code: string; pointer: string };
interface Case {
  id: string;
  what: string;
  spec: Record<string, unknown>;
  schema: Verdict;
  rust: Verdict;
  divergence?: string;
}

/** `{"$repeat": {"prefix", "text", "times"}}` stands for `prefix + text * times`. */
function expand(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(expand);
  if (value !== null && typeof value === 'object') {
    const entries = Object.entries(value);
    const first = entries[0];
    if (entries.length === 1 && first && first[0] === '$repeat') {
      const { prefix, text, times } = first[1] as { prefix: string; text: string; times: number };
      return prefix + text.repeat(times);
    }
    return Object.fromEntries(entries.map(([key, item]) => [key, expand(item)]));
  }
  return value;
}

function documentOf(entry: Case): unknown {
  const doc = structuredClone(cases.base) as { spec: Record<string, unknown> };
  Object.assign(doc.spec, entry.spec);
  return expand(doc);
}

const all = cases.cases as Case[];
// The same engine and options as schemaCheck.ts: it is the check that decides, not the console's filter.
const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false });
const validate = ajv.compile(schema);

describe('plugin configuration parity cases', () => {
  it('is a version 1 file with enough cases and unique ids', () => {
    expect(cases.version).toBe(1);
    expect(all.length).toBeGreaterThanOrEqual(118);
    expect(new Set(all.map((entry) => entry.id)).size).toBe(all.length);
  });

  it('gives every case the schema verdict, through the console schema check', () => {
    let accepted = 0;
    let refused = 0;
    for (const entry of all) {
      const issues = checkSchema(documentOf(entry));
      if (entry.schema.verdict === 'accept') {
        expect({ id: entry.id, issues }).toEqual({ id: entry.id, issues: [] });
        accepted += 1;
      } else {
        const { code, pointer } = entry.schema;
        expect(issues.length, `${entry.id}: expected a refusal`).toBeGreaterThan(0);
        expect(
          issues.some((issue) => issue.code === code && issue.pointer === pointer),
          `${entry.id}: expected ${code} at ${pointer}, got ${JSON.stringify(issues)}`,
        ).toBe(true);
        refused += 1;
      }
    }
    // Every case ran: the two counts add up to the file, and neither side is empty.
    expect(accepted + refused).toBe(all.length);
    expect(accepted).toBeGreaterThanOrEqual(32);
    expect(refused).toBeGreaterThanOrEqual(86);
  });

  it('agrees with the bare Ajv verdict, so the console filter hides no refusal', () => {
    for (const entry of all) {
      const doc = documentOf(entry);
      expect(checkSchema(doc).length === 0, entry.id).toBe(validate(doc));
    }
  });

  it('gives a case two different verdicts only with a reason', () => {
    const divergent = all.filter((entry) => entry.schema.verdict !== entry.rust.verdict);
    for (const entry of all) {
      const differ = entry.schema.verdict !== entry.rust.verdict;
      expect(differ, `${entry.id}: divergence and verdicts disagree`).toBe(Boolean(entry.divergence));
    }
    expect(divergent.length).toBeGreaterThanOrEqual(13);
    const side = (id: string) => {
      const entry = all.find((candidate) => candidate.id === id);
      if (!entry) throw new Error(`case ${id} is missing`);
      return [entry.schema.verdict, entry.rust.verdict];
    };
    // The schema is the looser side where it cannot count bytes or measure a serialized object ...
    for (const id of [
      'socket_path_51_chars_101_bytes',
      'socket_path_51_chars_four_byte_emoji',
      'socket_path_100_chars_199_bytes',
      'config_8193_serialized_bytes',
    ]) {
      expect(side(id), id).toEqual(['accept', 'refuse']);
    }
    // ... and the stricter side where the gateway reads an explicit null as absent.
    for (const id of ['circuit_null', 'deadline_ms_null', 'peer_uid_null']) {
      expect(side(id), id).toEqual(['refuse', 'accept']);
    }
  });
});
