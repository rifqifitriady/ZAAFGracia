import { describe, expect, it } from 'vitest';
import { allowed, canAtLeast, CAPABILITY_ROLE, ROLE_ORDER, type Capability } from './roles';
import type { ManagedRole } from './types';

const ROLES: (ManagedRole | null)[] = [null, 'viewer', 'editor', 'publisher', 'admin'];
const ORDER: ManagedRole[] = ['viewer', 'editor', 'publisher', 'admin'];

/** Section 7 of the spec, row by row: the lowest role that may do each thing. */
const MATRIX: Record<Capability, ManagedRole> = {
  readDraft: 'editor',
  editDraft: 'editor',
  publish: 'publisher',
  haltRollout: 'publisher',
  skipCanary: 'admin',
  rollback: 'admin',
  forcePromote: 'admin',
  editPolicy: 'admin',
};

describe('role gates', () => {
  it('orders the four roles from the least to the most', () => {
    expect([...ROLE_ORDER]).toEqual(ORDER);
  });

  it('has the lowest role of section 7 for every capability', () => {
    expect(CAPABILITY_ROLE).toEqual(MATRIX);
  });

  it.each(Object.entries(MATRIX) as [Capability, ManagedRole][])('%s needs %s and everything above', (capability, lowest) => {
    for (const role of ROLES) {
      const expected = role !== null && ORDER.indexOf(role) >= ORDER.indexOf(lowest);
      expect(allowed(role, capability)).toBe(expected);
    }
  });

  it('compares every pair of roles by order', () => {
    for (const role of ORDER) {
      for (const required of ORDER) expect(canAtLeast(role, required)).toBe(ORDER.indexOf(role) >= ORDER.indexOf(required));
    }
    expect(canAtLeast('publisher', 'editor')).toBe(true);
    expect(canAtLeast('editor', 'publisher')).toBe(false);
    expect(canAtLeast('admin', 'viewer')).toBe(true);
    expect(canAtLeast('viewer', 'admin')).toBe(false);
  });

  it('never lets a missing role through', () => {
    expect(canAtLeast(null, 'viewer')).toBe(false);
    expect(canAtLeast(undefined, 'viewer')).toBe(false);
    expect(canAtLeast('viewer', 'viewer')).toBe(true);
    expect(allowed(undefined, 'readDraft')).toBe(false);
  });

  it('does not accept a role it does not know', () => {
    expect(canAtLeast('root' as ManagedRole, 'viewer')).toBe(false);
  });
});
