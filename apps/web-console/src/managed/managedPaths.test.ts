import { describe, expect, it } from 'vitest';
import { rolloutPath, rolloutsTabPath, setUrl } from './managedPaths';

describe('managedPaths', () => {
  it('encodes an id into one segment', () => {
    expect(rolloutPath('a/b c')).toBe('/configuration/rollouts/a%2Fb%20c');
    expect(setUrl('pay ments', '/configuration')).toBe('/sets/pay%20ments/configuration');
  });

  it('sends a dot segment or an empty id to the list, never up a level', () => {
    for (const id of ['', '.', '..']) expect(rolloutPath(id)).toBe(rolloutsTabPath);
    for (const name of ['', '.', '..']) expect(setUrl(name)).toBe('/');
  });

  it('has the review tab path and no constant nobody uses', async () => {
    const paths = await import('./managedPaths');
    expect(paths.reviewTabPath).toBe('/configuration/review');
    for (const gone of ['setHomePath', 'policyTabPath', 'apiGatewayManagedPath', 'activityPath', 'settingsPath']) {
      expect(Object.keys(paths)).not.toContain(gone);
    }
  });
});
